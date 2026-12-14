"""
The License Terms Loader: reading a checklist tab (CSV), building the license's terms
from FOLIO's own definitions, and the Upload -> Review -> Save screens. FOLIO is faked.
"""

import base64
import csv
import io
import re

import pytest

from auth_helpers import authenticated_app_fixture  # noqa
from csrf_helpers import csrf_test_client  # noqa

from libsys_airflow.plugins.license_terms_loader import folio_licenses
from libsys_airflow.plugins.license_terms_loader.license_terms_loader_view import app
from libsys_airflow.plugins.license_terms_loader.terms import (
    build_properties,
    read_csv,
    read_terms,
    tab_name,
)

MODULE = "libsys_airflow.plugins.license_terms_loader.license_terms_loader_view"
LICENSE_ID = "0d8ef128-1111-2222-3333-444455556666"

authenticated = authenticated_app_fixture(app)
client = csrf_test_client(app, follow_redirects=False)


def _csv(*term_rows, notes=("Licensing Notes:", "2026", "Includes PPR")) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["← Back to TOC", "", "", ""])
    writer.writerow(["", "", "", ""])
    writer.writerow(
        ["TERM (Core)", "(Y,S,N,N/A)", "Internal note: (§)", "Internal note:"]
    )
    for row in term_rows:
        writer.writerow(row)
    for note in notes:
        writer.writerow([note, "", "", ""])
    return out.getvalue().encode("utf-8")


SAMPLE = _csv(
    ["Walk-In Access", "Y", "1.5", ""],
    ["Authorized User: Students", "Y", "1(C)", "on campus"],
    ["Authorized User: Alumni", "S", "", ""],
    ["Interlibrary  loan?", "N", "", ""],  # not a term this loader knows
    ["ILL", "maybe", "", ""],
    ["Course Packs", "", "", ""],
    ["Text & Data Mining", "n/a", "§ 3(d) — Málaga, Zürich", ""],
)

# ---- FOLIO's definitions, as GET /licenses/custprops returns them -------------------------

YES_NO = {
    "desc": "Yes/No/Silent/NA",
    "values": [
        {"id": "v-yes", "value": "yes", "label": "YES"},
        {"id": "v-silent", "value": "silent", "label": "SILENT"},
        {"id": "v-no", "value": "no", "label": "NO"},
        {"id": "v-na", "value": "n/a", "label": "N/A"},
    ],
}
USERS = {
    "desc": "AuthorizedUsers",
    "values": [
        {"id": "u-students", "value": "students", "label": "Students"},
        {"id": "u-alumni", "value": "alumni", "label": "Alumni"},
    ],
}
DEFINITIONS = {
    "walkInAccess": {"name": "walkInAccess", "category": YES_NO},
    "ILL": {"name": "ILL", "category": YES_NO},
    "coursePacks": {"name": "coursePacks", "category": YES_NO},
    "TDM": {"name": "TDM", "category": YES_NO},
    "authorizedUsers": {"name": "authorizedUsers", "category": USERS},
}


class FakeFolio:
    def __init__(self, existing=None):
        self.license = {
            "id": LICENSE_ID,
            "name": "Oxford University Press Journals",
            "customProperties": existing or {"governingLaw": [{"id": 7, "value": {}}]},
        }
        self.puts = []

    def folio_get(self, path, query_params=None, **kwargs):
        if path == "/licenses/custprops":
            return list(DEFINITIONS.values())
        if path == "/licenses/licenses":
            assert query_params["match"] == "name"
            return {
                "results": [
                    {
                        "id": LICENSE_ID,
                        "name": self.license["name"],
                        "status": {"label": "Active"},
                    }
                ]
            }
        if path == f"/licenses/licenses/{LICENSE_ID}":
            return dict(self.license)
        from folioclient.exceptions import FolioResourceNotFoundError
        import httpx

        request = httpx.Request("GET", "http://folio.test")
        raise FolioResourceNotFoundError(
            "not found", request=request, response=httpx.Response(404, request=request)
        )

    def folio_put(self, path, payload, **kwargs):
        self.puts.append((path, payload))


@pytest.fixture
def folio(mocker):
    fake = FakeFolio()
    mocker.patch(f"{MODULE}.folio_client", return_value=fake)
    mocker.patch(f"{MODULE}.Variable.get", return_value="https://folio.example.edu/")
    return fake


# ---- reading the tab ----------------------------------------------------------------


def test_every_term_row_gets_a_status_and_licensing_notes_are_ignored():
    terms = read_terms(read_csv(SAMPLE))
    assert [t["row"] for t in terms] == [4, 5, 6, 7, 8, 9, 10]  # notes below not read
    status = {t["term"]: (t["saved"], t["reason"]) for t in terms}
    assert status["Walk-In Access"] == (True, "")
    assert status["Authorized User: Alumni"] == (
        False,
        "Only Y adds an authorized user.",
    )
    assert status["Interlibrary  loan?"][1].startswith("Not a term this loader knows")
    assert status["ILL"] == (False, "“MAYBE” is not Y, S, N or N/A.")
    assert status["Course Packs"] == (False, "No value in the sheet.")
    assert status["Text & Data Mining"][0] is True  # "n/a" in any case


def test_notes_keep_their_original_characters():
    tdm = next(t for t in read_terms(read_csv(SAMPLE)) if t["field"] == "TDM")
    assert tdm["note"] == "§ 3(d) — Málaga, Zürich"


def test_two_note_columns_are_joined():
    students = next(t for t in read_terms(read_csv(SAMPLE)) if "Students" in t["term"])
    assert students["note"] == "1(C) | on campus"


def test_names_match_whatever_the_case_spacing_or_quote_style():
    rows = read_terms(
        read_csv(
            _csv(
                ["walk-in   ACCESS", "Y", "", ""],
                [
                    "Perpetual Access: 3rd Party Archiving (ie. CLOCKSS, Portico)",
                    "N",
                    "",
                    "",
                ],
            )
        )
    )
    assert [(r["term"], r["field"]) for r in rows] == [
        ("Walk-In Access", "walkInAccess"),
        (
            "Perpetual Access: 3rd Party Archiving (ie. CLOCKSS, Portico)",
            "perpetualAccess3rdPartyArchiving",
        ),
    ]


def test_a_file_excel_saved_as_windows_text_is_read():
    contents = (
        _csv(["Walk-In Access", "Y", "café", ""])
        .decode("utf-8")
        .encode("cp1252", errors="replace")
    )
    (row,) = read_terms(read_csv(contents))
    assert row["note"] == "café"


@pytest.mark.parametrize(
    "filename, tab",
    [
        (
            "License Terms Checklist (re_ Folio Bulk Upload) - OUP Oxford Univ Press (2026).csv",
            "OUP Oxford Univ Press",
        ),
        ("License Terms Checklist - JSTOR (2024).CSV", "JSTOR"),
        ("my terms.csv", "my terms"),
    ],
)
def test_the_tab_name_comes_from_the_file_name(filename, tab):
    assert tab_name(filename) == tab


# ---- building the license's terms -------------------------------------------------------


def test_values_are_looked_up_in_folios_definitions():
    properties, problems = build_properties(
        read_terms(read_csv(SAMPLE)), DEFINITIONS, {}
    )
    assert problems == []
    assert properties["walkInAccess"] == [
        {
            "internal": True,
            "value": {"id": "v-yes", "value": "yes", "label": "YES"},
            "note": "1.5",
        }
    ]
    assert properties["TDM"][0]["value"]["id"] == "v-na"
    assert properties["authorizedUsers"] == [
        {
            "internal": True,
            "value": [{"id": "u-students", "value": "students", "label": "Students"}],
            "note": "Students: 1(C) | on campus",
        }
    ]
    assert set(properties) == {
        "walkInAccess",
        "TDM",
        "authorizedUsers",
    }  # only saved terms


def test_a_term_the_license_already_has_keeps_its_id_so_it_is_replaced():
    existing = {"walkInAccess": [{"id": 3672, "value": {"id": "v-no"}}]}
    properties, _ = build_properties(
        read_terms(read_csv(SAMPLE)), DEFINITIONS, existing
    )
    assert properties["walkInAccess"][0]["id"] == 3672
    assert "id" not in properties["TDM"][0]  # new to this license


def test_a_term_or_value_folio_does_not_have_is_a_problem_not_a_guess():
    definitions = {k: v for k, v in DEFINITIONS.items() if k != "TDM"}
    _, problems = build_properties(read_terms(read_csv(SAMPLE)), definitions, {})
    assert problems == ["FOLIO has no license term “TDM” (for “Text & Data Mining”)."]


def test_a_license_id_is_found_in_a_pasted_link_or_uuid():
    link = f"https://folio.example.edu/licenses/{LICENSE_ID.upper()}?filters=x"
    assert folio_licenses.license_id_in(link) == LICENSE_ID
    assert folio_licenses.license_id_in("Oxford") == ""


def test_saving_keeps_every_other_term_of_the_license():
    fake = FakeFolio()
    folio_licenses.save(fake, fake.license, {"walkInAccess": [{"internal": True}]})
    ((path, payload),) = fake.puts
    assert path == f"/licenses/licenses/{LICENSE_ID}"
    assert set(payload["customProperties"]) == {"governingLaw", "walkInAccess"}


# ---- the screens ----------------------------------------------------------------------


def _upload(
    contents=SAMPLE, name="License Terms Checklist - OUP Oxford Univ Press (2026).csv"
):
    return client.post("/review", files={"upload_file": (name, contents, "text/csv")})


def test_the_upload_page_asks_for_one_tab_as_csv():
    page = client.get("/").text
    assert "License Terms Loader" in page and 'accept=".csv,text/csv"' in page
    assert "File → Download → Comma-separated values (.csv)" in page


def test_a_file_that_is_not_csv_is_refused_with_how_to_download_one():
    page = _upload(b"PK...", name="checklist.xlsx").text
    assert "The file must be a CSV" in page


def test_a_csv_without_terms_is_refused():
    page = _upload(_csv(notes=()), name="x.csv").text
    assert "No terms with a Y, S, N or N/A value were found" in page


def test_review_shows_every_term_and_prefills_the_license_search(folio):
    page = _upload().text
    assert 'value="OUP Oxford Univ Press"' in page  # from the file name
    assert "3 of 7 will be saved" in page
    assert "not saved: Only Y adds an authorized user." in page
    assert "§ 3(d) — Málaga, Zürich" in page
    assert folio.puts == []  # nothing saved by reviewing


def test_the_license_search_finds_licenses_by_name_or_pasted_link(folio):
    found = client.get("/suggest?q=Oxford").json()
    assert found["matches"] == [
        {
            "id": LICENSE_ID,
            "name": "Oxford University Press Journals",
            "status": "Active",
        }
    ]
    pasted = client.get(f"/suggest?q=https://folio/licenses/{LICENSE_ID}").json()
    assert pasted["matches"][0]["id"] == LICENSE_ID
    assert client.get("/suggest?q=O").json() == {"matches": [], "problem": ""}


def _review_form(page, **overrides):
    form = {
        "csv": re.search(r'name="csv" value="([^"]*)"', page).group(1),
        "filename": re.search(r'name="filename" value="([^"]*)"', page).group(1),
        "license_id": "",
        "license_search": "",
    }
    form.update(overrides)
    return form


def test_saving_writes_the_terms_and_shows_what_was_written(folio):
    page = _upload().text
    result = client.post("/save", data=_review_form(page, license_id=LICENSE_ID)).text

    ((path, payload),) = folio.puts
    assert path == f"/licenses/licenses/{LICENSE_ID}"
    assert set(payload["customProperties"]) == {
        "governingLaw",  # kept
        "walkInAccess",
        "TDM",
        "authorizedUsers",
    }
    assert "Saved 3 term(s) in Oxford University Press Journals." in " ".join(
        result.split()
    )
    assert f'href="https://folio.example.edu/licenses/{LICENSE_ID}"' in result
    assert "Only Y adds an authorized user." in result  # what was not saved, and why


def test_a_pasted_link_is_enough_to_choose_the_license(folio):
    page = _upload().text
    client.post(
        "/save",
        data=_review_form(page, license_search=f"https://f/licenses/{LICENSE_ID}"),
    )
    assert len(folio.puts) == 1


def test_saving_without_a_license_asks_for_one_and_saves_nothing(folio):
    page = _upload().text
    result = client.post("/save", data=_review_form(page)).text
    assert "Choose the license from the list" in result
    assert folio.puts == []


def test_a_term_folio_does_not_have_stops_the_save(folio, mocker):
    mocker.patch(
        f"{MODULE}.folio.definitions",
        return_value={k: v for k, v in DEFINITIONS.items() if k != "TDM"},
    )
    page = _upload().text
    result = client.post("/save", data=_review_form(page, license_id=LICENSE_ID)).text
    assert "Nothing was saved." in result and "TDM" in result
    assert folio.puts == []


def test_a_csv_altered_in_the_page_is_rejected_cleanly(folio):
    page = _upload().text
    result = client.post(
        "/save", data=_review_form(page, csv="not base64!", license_id=LICENSE_ID)
    ).text
    assert "Please upload the CSV again." in result
    assert folio.puts == []


def test_the_review_page_carries_the_csv_unchanged():
    page = _upload().text
    sent = re.search(r'name="csv" value="([^"]*)"', page).group(1)
    assert base64.b64decode(sent) == SAMPLE


def test_the_pages_use_the_shared_layout_with_their_own_title():
    page = client.get("/").text
    assert "<h1>License Terms Loader</h1>" in page
    assert "linear-gradient(135deg, #0a5ca8 0%, #009a78 100%) fixed" in page  # no photo
    assert 'class="stepper" data-step="1"' in page


# ---- authorized users by rule: any "Authorized User: <type>" row --------------------------


def test_any_authorized_user_type_folio_knows_is_taken_without_a_code_change():
    definitions = {
        "authorizedUsers": {
            "name": "authorizedUsers",
            "category": {
                "values": [
                    *USERS["values"],
                    {"id": "u-walkin", "value": "walkIn", "label": "Walk-In Users"},
                ]
            },
        }
    }
    rows = read_terms(read_csv(_csv(["authorized user:  walk-in users", "Y", "", ""])))
    assert rows[0]["field"] == "authorizedUsers" and rows[0]["saved"]
    properties, problems = build_properties(rows, definitions, {})
    assert problems == []
    assert properties["authorizedUsers"][0]["value"] == [
        {"id": "u-walkin", "value": "walkIn", "label": "Walk-In Users"}
    ]


def test_a_misspelled_authorized_user_type_stops_the_save_and_says_which():
    rows = read_terms(read_csv(_csv(["Authorized User: Studnets", "Y", "", ""])))
    _, problems = build_properties(rows, DEFINITIONS, {})
    assert problems == ["FOLIO has no authorized user type “Studnets”."]
