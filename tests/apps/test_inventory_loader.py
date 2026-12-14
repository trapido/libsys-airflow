"""
Tests for the inventory loader's logic: spreadsheet reading, record building and the
preflight check. These modules do not import Airflow, so no FOLIO or Airflow is needed.
"""

from io import BytesIO

import openpyxl
import pytest
from folioclient import FolioError

from libsys_airflow.plugins.inventory_loader import mappings as m
from libsys_airflow.plugins.inventory_loader.folio_data import (
    dropdown_options,
    load_reference_data,
    location_ids_by_name,
    preflight,
    reference_data,
)
from libsys_airflow.plugins.inventory_loader.records import (
    build_holdings,
    build_instance,
    build_item,
    split_languages,
)
from libsys_airflow.plugins.inventory_loader.spreadsheet import read_rows

HEADERS = [
    "Collection_Name*",
    "ISBN",
    "Author_Last_Name",
    "Author_First_Name",
    "Title*",
    "Edition*",
    "Place_of_Publication_City*",
    "Place_of_Publication_Country*",
    "Publisher*",
    "Publication_Year*",
    "Number_of_Pages*",
    "Language_Code*",
    "Permanent_Location_Name*",
    "Barcode*",
    "Instance_Administrative_Note1*",
    "Instance_Administrative_Note2",
    "Decision",  # columns Q onwards are ignored
]


def make_xlsx(rows, sheet="Questions"):
    """Write a workbook to memory. A row that is None is left blank."""
    workbook = openpyxl.Workbook()
    workbook.active.title = "Instructions"  # Questions is not the first sheet
    worksheet = workbook.create_sheet(sheet)
    for row_number, row in enumerate(rows, start=1):
        for column_number, value in enumerate(row or [], start=1):
            if value is not None:
                worksheet.cell(row=row_number, column=column_number, value=value)
    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)
    return stream


def workbook_bytes(rows, sheet="Questions", headers=HEADERS):
    return make_xlsx([headers, *rows], sheet=sheet)


GOOD_ROW = [
    "Mark Dean Johnson Collection",
    9781402894626.0,
    "Wang",
    "Lucy",
    "Some title",
    "1st edition",
    "Taipei",
    "Taiwan",
    "Council for Cultural Affairs",
    2000,
    "31 pages",
    "chi | eng",
    "SAL3 Stacks",
    36105230459104,
    "SUL/Acquisitions/x",
    None,
    "to gifts",
]


def row_with_ids(**overrides):
    row = {
        "collection_name": "Coll",
        "isbn": "9781402894626",
        "author_last": "Wang",
        "author_first": "Lucy",
        "title": "A title",
        "edition": "1st",
        "city": "Taipei",
        "country": "Taiwan",
        "publisher": "Pub",
        "year": "[2000]",
        "pages": "31 pages",
        "language": "chi | eng",
        "location_name": "SAL3 Stacks",
        "barcode": "123",
        "admin_note_1": "note one",
        "admin_note_2": "",
    }
    row.update({s.key: s.default_id for s in m.SELECTORS})
    row.update(overrides)
    return row


# --- spreadsheet -----------------------------------------------------------
def test_read_rows_converts_numbers_and_skips_empty_rows():
    rows = read_rows(workbook_bytes([GOOD_ROW, [None] * len(HEADERS)]))
    assert len(rows) == 1
    row = rows[0]
    assert row["barcode"] == "36105230459104"
    assert row["isbn"] == "9781402894626"
    assert row["year"] == "2000"
    assert row["pages"] == "31 pages"  # exactly as typed, including the word "pages"
    assert row["admin_note_2"] == ""
    assert row["row_number"] == 2
    assert "Decision" not in row


def test_pages_text_is_kept_exactly_and_a_bare_number_gets_no_extra_words():
    typed = list(GOOD_ROW)
    typed[10] = "xii, 310 p. : ill."
    bare = list(GOOD_ROW)
    bare[10] = 31
    rows = read_rows(workbook_bytes([typed, bare]))
    assert rows[0]["pages"] == "xii, 310 p. : ill."
    assert rows[1]["pages"] == "31"


def test_text_is_kept_exactly_as_typed():
    row = list(GOOD_ROW)
    row[1] = "0123456789"  # ISBN with a leading zero, stored as text
    row[11] = "nan"  # a real MARC language code that pandas would turn into "missing"
    row[3] = "  Lucy  "
    row[4] = "中国古代医学史 & <more> \"quoted\""
    row[13] = "00123"
    rows = read_rows(workbook_bytes([row]))
    assert rows[0]["isbn"] == "0123456789"
    assert rows[0]["language"] == "nan"
    assert rows[0]["author_first"] == "Lucy"  # outer spaces are trimmed
    assert rows[0]["title"] == '中国古代医学史 & <more> "quoted"'
    assert rows[0]["barcode"] == "00123"


def test_row_numbers_follow_excel_and_empty_rows_are_skipped():
    rows = read_rows(make_xlsx([HEADERS, GOOD_ROW, None, None, GOOD_ROW]))
    assert [row["row_number"] for row in rows] == [2, 5]


def test_numbers_become_plain_digits():
    row = list(GOOD_ROW)
    row[1], row[9], row[13] = 9781402894626.0, 2000.0, 36105230459104
    rows = read_rows(workbook_bytes([row]))
    assert (rows[0]["isbn"], rows[0]["year"], rows[0]["barcode"]) == (
        "9781402894626",
        "2000",
        "36105230459104",
    )


def test_read_rows_empty_header_row():
    with pytest.raises(ValueError, match="Missing columns"):
        read_rows(make_xlsx([None, GOOD_ROW]))


def test_read_rows_wrong_sheet():
    with pytest.raises(ValueError, match="Sheet 'Questions' not found"):
        read_rows(workbook_bytes([GOOD_ROW], sheet="Other"))


def test_read_rows_missing_column():
    with pytest.raises(ValueError, match="Missing columns"):
        read_rows(workbook_bytes([], headers=HEADERS[:5]))


def test_missing_column_error_names_the_spreadsheet_header():
    headers = [h for h in HEADERS if not h.startswith("Permanent_Location_Name")]
    row = [v for h, v in zip(HEADERS, GOOD_ROW) if h in headers]
    with pytest.raises(ValueError, match="Permanent_Location_Name") as error:
        read_rows(workbook_bytes([row], headers=headers))
    assert "Columns found" in str(error.value)


def test_read_rows_not_an_excel_file():
    with pytest.raises(ValueError, match="Could not open"):
        read_rows(BytesIO(b"not excel"))


# --- records ---------------------------------------------------------------
@pytest.mark.parametrize(
    "value,expected",
    [
        ("chi|eng", ["chi", "eng"]),
        ("chi | eng", ["chi", "eng"]),
        (" chi  |eng ", ["chi", "eng"]),
        ("eng", ["eng"]),
        ("eng|", ["eng"]),
    ],
)
def test_split_languages(value, expected):
    assert split_languages(value) == expected


def test_build_instance_maps_every_field():
    instance = build_instance(row_with_ids(), "inst-1")
    assert instance["id"] == "inst-1"
    assert instance["title"] == "A title"
    assert instance["editions"] == ["1st"]
    assert instance["languages"] == ["chi", "eng"]
    assert instance["physicalDescriptions"] == ["31 pages"]  # exactly as in the column
    assert instance["administrativeNotes"] == ["note one"]  # empty note 2 left out
    assert instance["publication"] == [
        {
            "publisher": "Pub",
            "place": "Taipei, Taiwan",
            "dateOfPublication": "[2000]",
            "role": "Publication",
        }
    ]
    assert instance["contributors"] == [
        {
            "name": "Wang, Lucy",
            "contributorNameTypeId": "2b94c631-fca9-4892-a730-03ee529ffe2a",
            "primary": False,
        }
    ]
    assert instance["identifiers"] == [
        {
            "identifierTypeId": "8261054f-be78-422d-bd51-4ed9f33c3422",
            "value": "9781402894626",
        }
    ]
    assert instance["notes"] == [
        {
            "instanceNoteTypeId": "fcf323dc-96d1-49a4-ae80-a9033a059cf9",
            "note": "Coll",
            "staffOnly": False,
        }
    ]
    assert instance["statusId"] == "26f5208e-110a-4394-be29-1569a8c84a65"
    assert instance["instanceTypeId"] == "6312d172-f0cf-40f6-b27d-9fa8feaf332f"
    assert instance["modeOfIssuanceId"] == "9d18a02f-5897-4c31-9106-c9abb5c7ae8b"
    assert instance["instanceFormatIds"] == ["8d511d33-5e85-4c5d-9bce-6e3c9cd0c324"]
    assert instance["statisticalCodeIds"] == ["3701f097-e147-4c4f-b671-d34f316cb1dc"]


def test_edition_is_optional_and_only_sent_when_present():
    assert "edition" not in m.REQUIRED_FIELDS
    assert build_instance(row_with_ids(edition="1st"), "i")["editions"] == ["1st"]
    assert "editions" not in build_instance(row_with_ids(edition=""), "i")


def test_only_title_location_and_barcode_are_required():
    assert m.REQUIRED_FIELDS == ["title", "location_name", "barcode"]
    empty = {
        field: ""
        for field in m.COLUMNS.values()
        if field not in ("title", "location_name", "barcode")
    }
    instance = build_instance(row_with_ids(**empty), "i")
    for key in ("physicalDescriptions", "notes", "publication", "editions"):
        assert key not in instance
    assert instance["languages"] == [] and instance["administrativeNotes"] == []


def test_publication_sends_only_the_parts_given():
    row = row_with_ids(publisher="", city="", country="", year="2024")
    assert build_instance(row, "i")["publication"] == [
        {"dateOfPublication": "2024", "role": m.PUBLICATION_ROLE}
    ]


def test_a_row_without_an_edition_is_read_from_the_spreadsheet():
    row = list(GOOD_ROW)
    row[5] = None  # Edition left blank
    rows = read_rows(workbook_bytes([row]))
    assert rows[0]["edition"] == ""


def test_build_instance_without_isbn_or_author():
    instance = build_instance(
        row_with_ids(isbn="", author_last="", author_first=""), "i"
    )
    assert "identifiers" not in instance
    assert "contributors" not in instance


def test_author_with_only_last_name_has_no_trailing_comma():
    instance = build_instance(row_with_ids(author_first=""), "i")
    assert instance["contributors"][0]["name"] == "Wang"


def test_build_holdings_and_item():
    holdings = build_holdings(row_with_ids(), "hold-1", "inst-1")
    assert holdings == {
        "id": "hold-1",
        "instanceId": "inst-1",
        "permanentLocationId": "1146c4fa-5798-40e1-9b8e-92ee4c9f2ee2",
        "holdingsTypeId": "5684e4a3-9279-4463-b6ee-20ae21bbec07",
        "sourceId": m.HOLDINGS_SOURCE_FOLIO,
    }
    item = build_item(row_with_ids(), "hold-1")
    assert item["holdingsRecordId"] == "hold-1"
    assert item["barcode"] == "123"
    # POST /inventory/items reads nested objects, and ignores flat ...Id fields silently
    assert item["status"] == {"name": "Available"}
    assert item["materialType"] == {"id": "1a54b431-2e4f-452d-9cae-9cee66c9a892"}
    assert item["permanentLoanType"] == {"id": "2b94c631-fca9-4892-a730-03ee529ffe27"}
    assert item["temporaryLocation"] == {"id": "e99ac505-53ee-4db8-bf82-d9efcae6f5c9"}
    assert not {"materialTypeId", "permanentLoanTypeId", "temporaryLocationId"} & set(
        item
    )


# --- FOLIO reference data and preflight ------------------------------------
class FakeFolio:
    """Serves every reference list, containing exactly the ids the mappings need."""

    def __init__(self, skip_id=None, fail_path=None):
        self.skip_id, self.fail_path = skip_id, fail_path

    def folio_get(self, path, key=None, query_params=None):
        if path == self.fail_path:
            raise RuntimeError("boom")
        name = next(n for n, (p, _) in m.REFERENCE_LISTS.items() if p == path)
        ids = {u for _, ln, u in m.FIXED_ID_CHECKS if ln == name}
        ids |= {s.default_id for s in m.SELECTORS if s.reference_list == name}
        return [
            {
                "id": i,
                "name": f"name {i[:4]}",
                "code": f"CODE-{i[:4]}",
                "isActive": True,
            }
            for i in sorted(ids)
            if i != self.skip_id
        ]


def test_preflight_passes_when_everything_exists():
    data, errors = load_reference_data(FakeFolio())
    assert preflight(data, errors) == []


def test_preflight_reports_missing_uuid():
    data, errors = load_reference_data(FakeFolio(skip_id=m.NOTE_TYPE_COLLECTION_NAME))
    problems = preflight(data, errors)
    assert len(problems) == 1
    assert "Collection name note type" in problems[0]
    assert m.NOTE_TYPE_COLLECTION_NAME in problems[0]


def test_preflight_reports_unreadable_list_once():
    data, errors = load_reference_data(FakeFolio(fail_path="/instance-types"))
    problems = preflight(data, errors)
    assert problems == ["Could not read /instance-types: boom"]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_reference_data_is_reused_until_it_expires():
    logins, cache, clock = [], {}, Clock()

    def factory():
        logins.append(1)
        return FakeFolio()

    data, problems = reference_data(factory, cache, 300, clock)
    assert problems == [] and data["locations"] and len(logins) == 1
    clock.now += 299  # still fresh: no login, no requests
    assert reference_data(factory, cache, 300, clock) == (data, [])
    assert len(logins) == 1
    clock.now += 2  # expired
    reference_data(factory, cache, 300, clock)
    assert len(logins) == 2


def test_reference_data_with_problems_is_not_kept():
    logins, cache = [], {}

    def factory():
        logins.append(1)
        return FakeFolio(skip_id=m.NOTE_TYPE_COLLECTION_NAME)

    _, problems = reference_data(factory, cache, 300, Clock())
    assert problems and cache == {}
    reference_data(factory, cache, 300, Clock())
    assert len(logins) == 2  # asked FOLIO again, so a fix there shows up at once


def test_reference_data_cache_can_be_switched_off():
    logins, cache = [], {}

    def factory():
        logins.append(1)
        return FakeFolio()

    for _ in range(3):
        reference_data(factory, cache, 0, Clock())
    assert len(logins) == 3


def test_reference_data_reports_a_failed_login():
    def factory():
        raise FolioError("bad credentials")

    data, problems = reference_data(factory, {}, 300, Clock())
    assert data == {}
    assert problems == ["Could not log in to FOLIO: bad credentials"]


def test_dropdown_options():
    data = {name: [] for name in m.REFERENCE_LISTS}
    data["locations"] = [
        {"id": "a", "name": "SAL3 Stacks", "code": "SAL3-STACKS", "isActive": True},
        {"id": "b", "name": "Old place", "code": "OLD", "isActive": False},
    ]
    options = dropdown_options(data)
    assert options["location_id"] == [{"id": "a", "label": "SAL3 Stacks (SAL3-STACKS)"}]


def test_locations_are_found_by_name_ignoring_case_and_stray_spaces():
    data = {name: [] for name in m.REFERENCE_LISTS}
    data["locations"] = [
        {"id": "a", "name": "Art Stacks", "code": "ART-STACKS", "isActive": True},
        {
            "id": "b",
            "name": "Media Microfiche ",
            "code": "MEDIA-MICRO",
            "isActive": True,
        },
        {"id": "c", "name": "Old place", "code": "OLD", "isActive": False},
    ]
    by_name = location_ids_by_name(data)
    # a curator types the name any way they like; FOLIO's own name may end in a space
    assert by_name["ART STACKS"] == "a"
    assert by_name["MEDIA MICROFICHE"] == "b"
    assert "OLD PLACE" not in by_name  # inactive locations are not offered
    assert "ART-STACKS" not in by_name  # the code no longer matches


def test_location_name_is_read_from_the_spreadsheet():
    row = list(GOOD_ROW)
    row[12] = "  Art Stacks "
    assert read_rows(workbook_bytes([row]))[0]["location_name"] == "Art Stacks"


# ---- the shared step-by-step layout (templates/wizard_base.html) ---------------------

from auth_helpers import authenticated_app_fixture  # noqa: E402
from csrf_helpers import csrf_test_client  # noqa: E402

from libsys_airflow.plugins.inventory_loader import inventory_loader_view  # noqa: E402

signed_in = authenticated_app_fixture(inventory_loader_view.app)


def test_the_upload_page_uses_the_shared_layout_with_its_own_title_and_photo(mocker):
    mocker.patch.object(inventory_loader_view, "_check_folio", return_value=({}, []))
    page = csrf_test_client(inventory_loader_view.app).get("/").text
    assert "<h1>Inventory Loader</h1>" in page
    assert 'url("background.jpg")' in page  # its photo, with the quotes intact


def test_the_upload_page_links_to_the_spreadsheet_template(mocker):
    mocker.patch.object(inventory_loader_view, "_check_folio", return_value=({}, []))
    page = csrf_test_client(inventory_loader_view.app).get("/").text
    assert (
        'href="https://docs.google.com/spreadsheets/d/'
        '1IEtd_10jsEObn4ISy6tyWMh1WupgsgSWmHvjIUVn_Kk/edit?usp=sharing"'
    ) in page
