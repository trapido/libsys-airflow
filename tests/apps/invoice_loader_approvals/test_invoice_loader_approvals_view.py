"""
The three screens of the invoice loader (approvals) app: Upload, Review, Confirm.
No test here talks to FOLIO or to Claude: both are faked.
"""

import csv
import html
import io
import json
import re
import time

import pytest  # noqa

from auth_helpers import authenticated_app_fixture  # noqa
from csrf_helpers import csrf_test_client  # noqa
from fastapi.testclient import TestClient
from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals import (
    choices,
    drafts,
    folio_defaults,
)
from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
    instance_with_details,
)
from libsys_airflow.plugins.invoice_loader_approvals.apps.invoice_loader_approvals_view import (
    app,
)
from libsys_airflow.plugins.invoice_loader_approvals.folio_load import LoadError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    ParseResult,
    make_charge,
    make_line,
    new_header,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.checks import (
    subtotal_warning,
)

MODULE = (
    "libsys_airflow.plugins.invoice_loader_approvals.apps.invoice_loader_approvals_view"
)

authenticated = authenticated_app_fixture(app)
client = csrf_test_client(app, follow_redirects=False)


@pytest.fixture(autouse=True)
def draft_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "DRAFTS_BASE", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def no_background_loading(mocker):
    """The vendor and fund lists load in a background thread; page tests fake the lists."""
    choices.clear_cache()
    mocker.patch(f"{MODULE}.warm_choices")
    mocker.patch.object(choices, "warm_choices")
    yield
    choices.clear_cache()


@pytest.fixture(autouse=True)
def folio(mocker):
    """No test here talks to FOLIO. preflight passes unless a test says otherwise."""
    mocker.patch(f"{MODULE}.folio_client")
    return mocker.patch(f"{MODULE}.preflight", return_value={})


@pytest.fixture
def mock_run_load(mocker):
    return mocker.patch(f"{MODULE}.run_load")


CHOICES = {
    "vendors": [
        {"code": "BALI-SUL", "name": "Bali Books"},
        {"code": "CLARKES-SUL", "name": "Clarke's Bookshop"},
        {"code": "NEWVEND-SUL", "name": "A vendor never used here"},
    ],
    "funds": [
        {"code": "MIDEAST-SUL", "name": "Middle East"},
        {"code": "ASHENR-SUL", "name": "Asia"},
        {"code": "AFRICA-SUL", "name": "Africa"},
    ],
    "problem": "",
}


@pytest.fixture
def folio_lists(mocker):
    """The vendor and fund lists have loaded."""
    return mocker.patch(f"{MODULE}.load_choices", return_value=CHOICES)


def _xlsx_bytes():
    wb = Workbook()
    ws = wb.active
    ws.append(["Author(s)", "Title", "Publisher", "ISBN", "Price"])
    ws.append(["Sezer", "Esir Yunanlar", "Kriter", 9786258535112, 25])
    ws.append(["Karasu", "Cewlig", "Nas", 9789944221733, 50])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _reader_for(name):
    """The reader the page pre-selects for this file, as staff would leave it."""
    return "claude-pdf" if name.lower().endswith(".pdf") else "xlsx-columns"


def _upload(file_bytes=None, name="list.xlsx", parser=None):
    return client.post(
        "/upload",
        files={"invoice_file": (name, file_bytes or _xlsx_bytes())},
        data={"parser": parser if parser is not None else _reader_for(name)},
    )


def _draft_from_redirect(response):
    return drafts.load_draft(response.headers["location"].split("/")[-2])


# What the browser sends from the review screen: what applies to the whole order, then
# every line. The invoice box is ticked, so the browser sends createInvoice.
DEFAULTS = {
    "createInvoice": "1",
    "vendorInvoiceNo": "INV-1",
    "invoiceDate": "2026-05-29",
    "currency": "USD",
    "vendorCode": "BALI-SUL",
    "fundCode": "MIDEAST-SUL",
    "selector": "KG",
}


def _review_form(draft, action="next", **overrides):
    form = {"action": action, **DEFAULTS}
    for i, line in enumerate(draft["lines"]):
        form.update(
            {
                f"isbn_{i}": line["isbn"],
                f"title_{i}": line["title"],
                f"author_{i}": line["author"],
                f"publisher_{i}": line["publisher"],
                f"quantity_{i}": str(line["quantity"]),
                f"price_{i}": str(line["price"]),
                f"fund_{i}": line.get("fundCode", ""),
            }
        )
    form.update(overrides)
    return form


def _unticked(form):
    """The same form with "Also create an invoice" left unticked: the key is absent."""
    form = dict(form)
    del form["createInvoice"]
    return form


def _post_review(draft_id, action="next", **overrides):
    """Posts the review screen as it stands in the saved draft, with changes on top."""
    draft = drafts.load_draft(draft_id)
    return client.post(
        f"/draft/{draft_id}/review", data=_review_form(draft, action, **overrides)
    )


@pytest.fixture
def draft_id():
    """A fresh upload: two lines, nothing chosen yet."""
    return _draft_from_redirect(_upload())["id"]


@pytest.fixture
def ready_id(draft_id):
    """The review screen completed, so the confirm screen is clean."""
    response = _post_review(draft_id, fund_1="ASHENR-SUL")
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    return draft_id


def _set_load(draft_id, **load):
    draft = drafts.load_draft(draft_id)
    draft["load"].update(load)
    drafts.save_draft(draft)


def _step_navigation(page: str) -> str:
    """Just the row of steps along the top of the card."""
    return page.split('aria-label="Progress"')[1].split("</nav>")[0]


# ---- the upload screen ---------------------------------------------------------------


def test_home_shows_the_first_of_three_steps():
    response = client.get("/")
    assert response.status_code == 200
    assert 'name="invoice_file"' in response.text
    assert "STEP 1" in response.text and "STEP 3" in response.text
    assert "STEP 4" not in response.text
    assert 'aria-current="step"' in response.text
    assert 'class="plugin-nav"' in response.text


def test_upload_requires_csrf_token():
    response = TestClient(app, follow_redirects=False).post(
        "/upload", files={"invoice_file": ("list.xlsx", _xlsx_bytes())}
    )
    assert response.status_code in (400, 403)


def test_upload_parses_and_goes_to_the_review_screen_without_asking_folio(folio):
    response = _upload()
    assert response.status_code == 303
    assert response.headers["location"].endswith("/review")
    draft = _draft_from_redirect(response)
    assert len(draft["lines"]) == 2
    assert "match" not in draft["lines"][0]  # every line becomes a new instance


def test_upload_of_a_file_no_parser_reads_shows_error_and_keeps_nothing():
    response = _upload(b"PK", name="notes.docx")
    assert response.status_code == 200
    assert "This file is a .docx. Upload a spreadsheet (.xlsx) or a PDF" in (
        response.text
    )
    assert list(drafts.DRAFTS_BASE.glob("*")) == []


@pytest.mark.parametrize("screen", ["review", "confirm"])
def test_unknown_or_malformed_draft_is_404(screen):
    assert client.get(f"/draft/{'0' * 32}/{screen}").status_code == 404
    assert client.get(f"/draft/not-an-id/{screen}").status_code == 404
    assert client.get("/status/" + "0" * 32).status_code == 404


def test_the_old_four_screen_addresses_are_gone():
    # Two of the old screens are one now: nothing should still answer on their addresses.
    for old in ("lines", "details", "summary"):
        assert client.get(f"/draft/{'0' * 32}/{old}").status_code == 404


def test_the_upload_page_is_not_only_about_invoices():
    page = client.get("/").text
    assert "Upload File" in page
    assert "or a spreadsheet of titles to order" in page
    assert "on the next screen" in page


def test_the_upload_page_has_no_previous_step_because_nothing_comes_before_it():
    assert "Previous step" not in client.get("/").text


# ---- the review screen: the lines ----------------------------------------------------


def test_next_saves_a_fund_for_one_line(draft_id):
    response = _post_review(draft_id, fund_1="ASHENR-SUL")
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    saved = drafts.load_draft(draft_id)
    assert saved["lines"][1]["fundCode"] == "ASHENR-SUL"
    assert saved["lines"][0]["fundCode"] == ""  # empty: it will use the default fund


def test_a_big_invoice_is_accepted():
    """Starlette's default limit is 1000 form fields; 200 lines is 1800 of them."""
    lines = [
        {
            "isbn": f"97800000{i:05d}",
            "title": f"Book {i}",
            "author": "",
            "publisher": "",
            "quantity": 1,
            "price": 10.0,
        }
        for i in range(200)
    ]
    draft = drafts.new_draft("big.xlsx", {"vendorInvoiceNo": ""}, lines)
    drafts.save_draft(draft)

    form = _review_form(draft, action="save")
    assert len(form) > 1000
    response = client.post(f"/draft/{draft['id']}/review", data=form)

    assert response.status_code == 303
    assert len(drafts.load_draft(draft["id"])["lines"]) == 200


def test_a_big_form_still_needs_a_csrf_token():
    lines = [
        {
            "isbn": "",
            "title": f"Book {i}",
            "author": "",
            "publisher": "",
            "quantity": 1,
            "price": 10.0,
        }
        for i in range(200)
    ]
    draft = drafts.new_draft("big.xlsx", {"vendorInvoiceNo": ""}, lines)
    drafts.save_draft(draft)

    response = TestClient(app, follow_redirects=False).post(
        f"/draft/{draft['id']}/review", data=_review_form(draft)
    )
    assert response.status_code in (400, 403)


# ---- the trash icon and restoring ----------------------------------------------------


def test_every_line_has_a_trash_button(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'value="remove_0"' in page and 'value="remove_1"' in page
    assert 'class="wz-trash"' in page and "<svg" in page


def test_clicking_the_trash_removes_the_line_at_once(draft_id):
    response = _post_review(
        draft_id,
        action="remove_0",
    )
    assert response.status_code == 303
    saved = drafts.load_draft(draft_id)
    assert saved["lines"][0]["removed"] is True
    assert not saved["lines"][1].get("removed")
    assert len(saved["lines"]) == 2  # marked, not deleted: positions never shift


def test_after_removing_a_line_the_page_scrolls_to_the_next_line_still_showing(
    draft_id,
):
    response = _post_review(draft_id, action="remove_0")
    assert response.headers["location"] == "review#line-2"


def test_removing_the_last_line_scrolls_to_the_one_before_it(draft_id):
    response = _post_review(draft_id, action="remove_1")
    assert response.headers["location"] == "review#line-1"


def test_removing_the_only_line_left_has_nowhere_to_scroll_to(draft_id):
    _post_review(draft_id, action="remove_1")
    response = _post_review(draft_id, action="remove_0")
    assert response.headers["location"] == "review"


def test_every_row_can_be_scrolled_to(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'id="line-1"' in page and 'id="line-2"' in page


def test_a_removed_line_disappears_and_the_others_keep_their_numbers(draft_id):
    _post_review(
        draft_id,
        action="remove_0",
    )
    page = client.get(f"/draft/{draft_id}/review").text
    assert "1 removed" in page
    assert '<td class="wz-line-no">2</td>' in page  # the kept line is still number 2
    assert "Removed (1), not ordered:" in page
    assert "Restore #1: Esir Yunanlar" in page
    assert 'name="restore_0"' in page
    # The row is hidden, not dropped: its fields are still posted, so nothing is lost.
    assert 'name="isbn_0"' in page and "display:none" in page


def test_saving_again_keeps_a_line_removed_and_its_data(draft_id):
    _post_review(
        draft_id,
        action="remove_0",
    )
    response = _post_review(draft_id, action="next")  # the hidden row is posted too
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    saved = drafts.load_draft(draft_id)["lines"][0]
    assert saved["removed"] is True
    assert saved["title"] == "Esir Yunanlar" and saved["isbn"] == "9786258535112"


def test_a_removed_line_can_be_restored(draft_id):
    _post_review(
        draft_id,
        action="remove_0",
    )
    response = _post_review(draft_id, action="save", restore_0="1")
    assert response.status_code == 303
    assert response.headers["location"] == "review#line-1"  # back at the restored line
    assert drafts.load_draft(draft_id)["lines"][0]["removed"] is False
    assert "Removed (" not in client.get(f"/draft/{draft_id}/review").text


@pytest.mark.parametrize("action", ["remove_99", "remove_x", "remove_-1", "remove_"])
def test_a_trash_click_for_a_line_that_does_not_exist_does_nothing(draft_id, action):
    response = _post_review(draft_id, action=action)
    assert response.status_code == 303
    assert not any(x.get("removed") for x in drafts.load_draft(draft_id)["lines"])


def test_removing_every_line_is_refused(draft_id):
    _post_review(draft_id, action="remove_0")
    _post_review(draft_id, action="remove_1")
    response = _post_review(draft_id, action="next")
    assert response.status_code == 200
    assert "Every line is removed" in response.text


def test_a_corrected_isbn_stops_being_flagged(mocker):
    mocker.patch(f"{MODULE}.parse_invoice", return_value=_claude_result())
    claude = _draft_from_redirect(_upload(b"%PDF-1.4", name="a.pdf"))
    assert "Not an ISBN." in client.get(f"/draft/{claude['id']}/review").text
    _post_review(claude["id"], action="save", isbn_1="978-1-77615-072-4")
    assert "Not an ISBN." not in client.get(f"/draft/{claude['id']}/review").text


# ---- the review screen: what applies to the whole order ------------------------------


def test_the_whole_order_panel_comes_before_the_lines(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    panel = page.index("For the whole order")
    table = page.index('<table class="wz-lines">')
    assert panel < table
    for field in ("vendorCode", "fundCode", "selector", "currency"):
        assert panel < page.index(f'id="{field}"') < table
    assert panel < page.index('id="createInvoice"') < table
    assert panel < page.index('id="vendorInvoiceNo"') < table
    assert page.index('id="invoiceDate"') < table


def test_the_saved_defaults_are_shown(draft_id):
    _post_review(draft_id, vendorCode="HOGARTH-SUL", selector="XYZ", currency="EUR")
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'id="vendorCode" name="vendorCode" value="HOGARTH-SUL"' in page
    assert 'id="fundCode" name="fundCode" value="MIDEAST-SUL"' in page
    assert 'id="selector" name="selector" value="XYZ"' in page
    assert 'id="currency" name="currency" value="EUR"' in page


def test_a_valid_review_checks_folio_then_goes_to_confirm(draft_id, folio):
    response = _post_review(
        draft_id,
    )
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    assert folio.call_args.kwargs["create_invoice"] is True
    invoice, lines, _client = folio.call_args.args
    assert invoice["vendorCode"] == "BALI-SUL" and len(lines) == 2


def test_missing_details_are_reported_without_calling_folio(draft_id, folio):
    response = _post_review(
        draft_id,
        vendorCode="",
        fundCode="",
        vendorInvoiceNo="",
    )
    assert response.status_code == 200
    assert "Vendor code is required." in response.text
    assert "Fund code is required." in response.text
    assert "Vendor invoice number is required." in response.text
    folio.assert_not_called()


def test_what_the_user_typed_is_kept_even_when_something_is_missing(draft_id):
    _post_review(draft_id, selector="ABC", vendorCode="", vendorInvoiceNo="")
    saved = drafts.load_draft(draft_id)["invoice"]
    assert saved["selector"] == "ABC" and saved["vendorCode"] == ""


def test_what_folio_could_not_find_is_listed(draft_id, folio):
    folio.side_effect = LoadError(
        'Vendor code "NOPE": found 0 | Fund code "XX-SUL": found 0'
    )
    response = _post_review(
        draft_id,
    )
    assert response.status_code == 200
    assert "Vendor code &#34;NOPE&#34;: found 0" in response.text  # quotes are escaped
    assert "Fund code &#34;XX-SUL&#34;: found 0" in response.text


def test_an_unreachable_folio_is_reported(draft_id, folio):
    folio.side_effect = RuntimeError("connection refused")
    response = _post_review(
        draft_id,
    )
    assert response.status_code == 200
    assert "Could not check the settings in FOLIO" in response.text


# ---- the invoice is optional ---------------------------------------------------------


def test_the_invoice_box_is_ticked_to_start_with_and_hides_its_fields_when_not(
    draft_id,
):
    page = client.get(f"/draft/{draft_id}/review").text
    assert " checked> Also create an invoice in FOLIO" in page
    assert (
        ".wz-invoice:not(:has(#createInvoice:checked)) .wz-invoice-fields { display: none; }"
        in page
    )
    assert page.index('class="wz-invoice-fields"') < page.index('id="vendorInvoiceNo"')


def test_unticking_the_box_needs_no_invoice_number_or_date(draft_id, folio):
    draft = drafts.load_draft(draft_id)
    form = _unticked(
        _review_form(
            draft,
            vendorInvoiceNo="",
            invoiceDate="",
        )
    )
    response = client.post(f"/draft/{draft_id}/review", data=form)
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    assert drafts.load_draft(draft_id)["createInvoice"] is False
    assert folio.call_args.kwargs["create_invoice"] is False  # FOLIO is asked less


def test_a_ticked_box_still_needs_them(draft_id, folio):
    response = _post_review(draft_id, vendorInvoiceNo="", invoiceDate="")
    assert response.status_code == 200
    assert "Vendor invoice number is required." in response.text
    assert "Invoice date is required." in response.text
    assert drafts.load_draft(draft_id)["createInvoice"] is True


def test_the_order_settings_are_still_required_when_unticked(draft_id, folio):
    draft = drafts.load_draft(draft_id)
    form = _unticked(_review_form(draft, vendorCode="", fundCode=""))
    response = client.post(f"/draft/{draft_id}/review", data=form)
    assert response.status_code == 200
    assert "Vendor code is required." in response.text
    assert "Fund code is required." in response.text
    folio.assert_not_called()


def test_unticking_and_ticking_again_keeps_the_invoice_number(draft_id):
    draft = drafts.load_draft(draft_id)
    client.post(
        f"/draft/{draft_id}/review",
        data=_unticked(_review_form(draft, action="save")),
    )
    page = client.get(f"/draft/{draft_id}/review").text
    assert " checked> Also create an invoice" not in page
    assert 'value="INV-1"' in page  # typed before unticking, still there


# ---- shipping and other charges are added by hand in FOLIO ---------------------------


def _claude_result(**overrides):
    result = ParseResult(
        parser="claude-pdf",
        invoice=new_header(vendorInvoiceNo="58213", invoiceDate="2026-03-04"),
        lines=[
            make_line(
                isbn="978-1-77615-071-7",
                title="Sisters",
                price=22.48,
                warning="Handwritten v1 nearby.",
            ),
            make_line(isbn="#49968", title="Gnossienne", price=22.48),
        ],
        charges=[make_charge("Shipping", 178.01)],
        warnings=["The page shows no totals."],
        vendor_name="Clarke's Bookshop",
        meta={"model": "claude-sonnet-5-5", "inputTokens": 11500, "outputTokens": 3000},
        debug={"parser": "claude-pdf", "attempts": [{"reply": "{}"}]},
    )
    for key, value in overrides.items():
        setattr(result, key, value)
    return result


PDF_BYTES = b"%PDF-1.4 the original scan"


@pytest.fixture
def claude_upload(mocker):
    mocker.patch(f"{MODULE}.parse_invoice", return_value=_claude_result())
    response = _upload(PDF_BYTES, name="CLARKES.pdf")
    return _draft_from_redirect(response)


def test_there_is_no_way_to_enter_charges_any_more(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert "charge_desc_" not in page and "charge_amount_" not in page
    assert "Add another charge" not in page
    assert "Shipping and other charges" not in page


def test_charges_the_pdf_listed_are_shown_as_a_reminder_to_add_by_hand(claude_upload):
    page = client.get(f"/draft/{claude_upload['id']}/review").text
    assert "Add by hand in FOLIO" in page
    assert "Shipping 178.01" in page
    assert "not created here" in page


def test_the_reminder_sits_with_the_invoice_fields_so_it_hides_with_them(claude_upload):
    page = client.get(f"/draft/{claude_upload['id']}/review").text
    assert page.index('class="wz-invoice-fields"') < page.index("Add by hand in FOLIO")


def test_no_reminder_when_the_file_listed_no_charges(draft_id):
    assert "Add by hand in FOLIO" not in client.get(f"/draft/{draft_id}/review").text


def test_old_charge_fields_in_a_posted_form_change_nothing(claude_upload):
    draft_id = claude_upload["id"]
    _post_review(
        draft_id,
        action="save",
        charge_desc_0="Something else",
        charge_amount_0="1",
    )
    assert drafts.load_draft(draft_id)["charges"] == [
        {"description": "Shipping", "amount": 178.01}
    ]


# ---- the subtotal check, live ---------------------------------------------------------


def _upload_pdf_with_subtotal(mocker, printed):
    result = _claude_result(printed_subtotal=printed)
    result.warnings = ["The page shows no totals.", subtotal_warning(result)]
    result.warnings = [w for w in result.warnings if w]
    mocker.patch(f"{MODULE}.parse_invoice", return_value=result)
    response = _upload(PDF_BYTES, name="A.pdf")
    return _draft_from_redirect(response)


def test_the_subtotal_the_invoice_prints_is_kept_for_the_live_check(
    mocker,
):
    draft = _upload_pdf_with_subtotal(mocker, 44.96)
    assert draft["parse"]["printedSubtotal"] == 44.96


def test_the_subtotal_note_made_at_upload_is_not_kept_because_it_would_go_stale(
    mocker,
):
    draft = _upload_pdf_with_subtotal(mocker, 100.0)  # does not match 44.96
    assert draft["parse"]["warnings"] == ["The page shows no totals."]
    assert "The lines add up to" not in client.get(f"/draft/{draft['id']}/review").text


def test_lines_that_match_the_printed_subtotal_say_so(mocker):
    draft = _upload_pdf_with_subtotal(mocker, 44.96)
    page = client.get(f"/draft/{draft['id']}/review").text
    assert "Subtotal check." in page and "(they match)." in page
    assert "44.96" in page


def test_lines_that_do_not_match_say_by_how_much(mocker):
    draft = _upload_pdf_with_subtotal(mocker, 50.0)
    page = client.get(f"/draft/{draft['id']}/review").text
    assert "difference -5.04" in page
    assert "A line may be missing, misread or rounded." in page


def test_fixing_a_price_updates_the_check_at_once(mocker):
    draft = _upload_pdf_with_subtotal(mocker, 50.0)
    assert "difference -5.04" in client.get(f"/draft/{draft['id']}/review").text
    _post_review(draft["id"], action="save", price_1="27.52")  # 22.48 + 27.52 = 50
    page = client.get(f"/draft/{draft['id']}/review").text
    assert "(they match)." in page and "difference" not in page


def test_removing_a_duplicate_shows_what_is_left_to_order(mocker):
    draft = _upload_pdf_with_subtotal(mocker, 44.96)
    _post_review(draft["id"], action="remove_0")
    page = client.get(f"/draft/{draft['id']}/review").text
    assert "(they match)." in page  # the vendor did bill both lines
    assert "Removed lines come to 22.48, so what is ordered comes to 22.48." in page


def test_no_check_when_the_invoice_printed_no_subtotal(draft_id):
    assert "Subtotal check." not in client.get(f"/draft/{draft_id}/review").text


# ---- the previous step button --------------------------------------------------------


def test_the_review_screen_has_a_previous_step_button_that_saves_and_goes_back(
    draft_id,
):
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'name="action" value="back"' in page and "Previous step" in page

    response = _post_review(draft_id, action="back", selector="KEEP-ME")
    assert response.status_code == 303 and response.headers["location"] == "../../"
    assert (
        drafts.load_draft(draft_id)["invoice"]["selector"] == "KEEP-ME"
    )  # saved first


def test_going_back_does_not_validate_or_ask_folio(draft_id, folio):
    response = _post_review(draft_id, action="back", vendorCode="", fundCode="")
    assert response.status_code == 303
    folio.assert_not_called()


def test_the_confirm_screen_has_a_previous_step_link_to_the_review_screen(ready_id):
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert 'href="review"' in page and "Previous step" in page


def test_the_previous_step_link_is_still_there_once_the_draft_is_read_only(ready_id):
    _set_load(ready_id, state="running", step="Creating order 1 of 2")
    draft = drafts.load_draft(ready_id)
    draft["lines"][0]["folio"] = {"poId": "po-1"}
    drafts.save_draft(draft)
    assert "Previous step" in client.get(f"/draft/{ready_id}/confirm").text
    review = client.get(f"/draft/{ready_id}/review").text
    assert 'href="../../"' in review and "Previous step" in review


# ---- the confirm screen --------------------------------------------------------------


def _card(page, title):
    """The summary card with this title, as text: "Label value Label value ..."."""
    section = page.split(f"<h3>{title}</h3>", 1)[1].split("</section>", 1)[0]
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", section)).split())


def _card_titles(page):
    summary = page.split('class="wz-summary"', 1)[1].split("</div>", 1)[0]
    return re.findall(r"<h3>(.*?)</h3>", summary)


def test_confirm_shows_three_summary_cards_in_order(ready_id):
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert _card_titles(page) == ["Created in FOLIO", "Invoice", "Amount and funds"]


def test_confirm_shows_counts_totals_and_funds(ready_id):
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert _card(page, "Created in FOLIO") == ("Orders 2 Invoices 1 Instances 2 new")
    invoice = _card(page, "Invoice")
    assert invoice.startswith("Invoice number INV-1 Date ")
    assert " Vendor " in invoice
    amounts = _card(page, "Amount and funds")
    assert amounts.startswith("Total amount USD 75.00 Funds ")
    # the default and the override
    assert "MIDEAST-SUL" in amounts and "ASHENR-SUL" in amounts
    assert "Create in FOLIO" in page
    assert "Load into FOLIO" not in page


def test_confirm_tells_the_user_shipping_and_tax_are_added_by_hand(ready_id):
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "Shipping, tax and other charges are not created here." in page
    assert "Add them to the invoice in FOLIO by hand." in page
    assert "holds the books only" not in page
    # a reminder below the summary, not one of its cards
    assert page.index('class="wz-summary"') < page.index("are not created here")
    assert "Add in FOLIO</strong>" not in page


def test_confirm_lists_the_charges_the_pdf_found(claude_upload):
    draft_id = claude_upload["id"]
    _post_review(draft_id, action="save")
    page = client.get(f"/draft/{draft_id}/confirm").text
    assert "The invoice lists Shipping 178.01." in page


def test_confirm_shows_the_vendor_chosen_and_the_name_the_invoice_printed(
    claude_upload,
):
    draft_id = claude_upload["id"]
    _post_review(draft_id, action="save")
    draft = drafts.load_draft(draft_id)
    page = client.get(f"/draft/{draft_id}/confirm").text
    vendor = _card(page, "Invoice").split(" Vendor ", 1)[1]
    assert (
        vendor == f'{draft["invoice"]["vendorCode"]} · {draft["parse"]["vendorName"]}'
    )


def test_confirm_for_an_unfinished_draft_lists_errors_and_disables_create(draft_id):
    page = client.get(f"/draft/{draft_id}/confirm").text
    assert "Vendor code is required." in page  # the review screen was never completed
    assert "Go back to the review screen" in page
    assert "Created in FOLIO" not in page  # no numbers for an incomplete draft
    assert "disabled" in page.split("Create in FOLIO")[0].rsplit("<button", 1)[1]


def test_confirm_for_an_orders_only_draft_mentions_no_invoice(ready_id):
    draft = drafts.load_draft(ready_id)
    client.post(
        f"/draft/{ready_id}/review",
        data=_unticked(_review_form(draft, vendorInvoiceNo="", invoiceDate="")),
    )
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "No invoice will be created." in page
    assert _card_titles(page) == ["Created in FOLIO", "Vendor", "Amount and funds"]
    assert "Invoices 0 · orders only" in _card(page, "Created in FOLIO")
    assert _card(page, "Vendor").startswith("Vendor ")
    assert "Invoice number" not in page
    assert "are not created here" not in page  # about the invoice


def test_confirm_for_a_draft_with_an_invoice_says_nothing_about_orders_only(ready_id):
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "<h3>Invoice</h3>" in page
    assert "orders only" not in page
    assert "No invoice will be created." not in page


def test_confirm_says_where_removed_lines_went(ready_id):
    _post_review(ready_id, action="remove_0")
    page = client.get(f"/draft/{ready_id}/confirm").text
    text = " ".join(page.split())
    warning = text.split("1 line(s) were removed", 1)[1].split("</div>", 1)[0]
    assert warning == " on the review screen (total USD 25.00): #1. "
    assert "They are not ordered" not in page
    assert "<td>2</td><td>9789944221733</td><td>Cewlig</td>" in page  # keeps its number
    assert "Esir Yunanlar" not in page


def test_the_subtotal_check_is_repeated_on_the_confirm_screen(mocker):
    result = _claude_result(printed_subtotal=44.96)
    mocker.patch(f"{MODULE}.parse_invoice", return_value=result)
    draft = _draft_from_redirect(_upload(PDF_BYTES, name="A.pdf"))
    _post_review(draft["id"], action="save")
    page = client.get(f"/draft/{draft['id']}/confirm").text
    assert "Subtotal check." in page and "(they match)." in page


# ---- creating in FOLIO ---------------------------------------------------------------


def test_creating_requires_a_csrf_token(ready_id, mock_run_load):
    response = TestClient(app, follow_redirects=False).post(f"/draft/{ready_id}/load")
    assert response.status_code in (400, 403)
    mock_run_load.assert_not_called()


def test_creating_refuses_an_unfinished_draft(draft_id, mock_run_load):
    response = client.post(f"/draft/{draft_id}/load")
    assert response.status_code == 200
    assert "Vendor code is required." in response.text
    mock_run_load.assert_not_called()


def test_creating_starts_in_the_background_and_marks_running(ready_id, mock_run_load):
    response = client.post(f"/draft/{ready_id}/load")
    assert response.status_code == 303 and response.headers["location"] == "confirm"
    mock_run_load.assert_called_once_with(ready_id)
    assert drafts.load_draft(ready_id)["load"]["state"] == "running"


def test_nothing_is_created_by_just_opening_the_screens(draft_id, mock_run_load):
    for url in ("/", f"/draft/{draft_id}/review", f"/draft/{draft_id}/confirm"):
        client.get(url)
    _post_review(
        draft_id,
    )  # even Next step
    mock_run_load.assert_not_called()  # only the Create button starts a load


def test_a_second_create_while_running_is_refused(ready_id, mock_run_load):
    client.post(f"/draft/{ready_id}/load")
    assert client.post(f"/draft/{ready_id}/load").status_code == 409
    mock_run_load.assert_called_once()


def test_status_endpoint(ready_id, mock_run_load):
    assert client.get(f"/status/{ready_id}").json() == {
        "state": "idle",
        "step": "",
        "error": "",
    }
    client.post(f"/draft/{ready_id}/load")
    assert client.get(f"/status/{ready_id}").json()["state"] == "running"


def test_confirm_shows_progress_while_running(ready_id):
    _set_load(ready_id, state="running", step="Creating order 2 of 2")
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "Creating order 2 of 2" in page
    assert "Create in FOLIO</button>" not in page
    assert "../../status/" in page  # the polling script


def _finish(draft_id):
    """What a finished load leaves on the draft."""
    draft = drafts.load_draft(draft_id)
    draft["load"].update(state="done", folioInvoiceNo="39999", invoiceId="inv-1")
    for i, line in enumerate(draft["lines"]):
        line["folio"] = {
            "poNumber": f"2500{i}",
            "poLineNumber": f"2500{i}-1",
            "instanceId": f"inst-{i}",
            "instanceHrid": f"in0000{i}",
        }
    drafts.save_draft(draft)


def test_confirm_lists_the_results_when_done(ready_id, monkeypatch):
    monkeypatch.setenv("FOLIO_URL", "https://folio.example.edu")
    _finish(ready_id)
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "FOLIO invoice" in page and "25000-1" in page
    assert (
        '<a href="https://folio.example.edu/inventory/view/inst-1" target="_blank"'
        ' rel="noopener">in00001</a>'
    ) in page
    assert 'href="report.csv"' in page


def test_the_report_lists_every_order_and_its_instance(ready_id, monkeypatch):
    monkeypatch.setenv("FOLIO_URL", "https://folio.example.edu/")
    _finish(ready_id)
    response = client.get(f"/draft/{ready_id}/report.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert (
        'filename="folio-report-INV-1.csv"' in response.headers["content-disposition"]
    )
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == [
        "Line",
        "Title",
        "ISBN",
        "PO number",
        "PO line number",
        "Instance HRID",
        "Instance link",
    ]
    assert rows[1][3:] == [
        "25000",
        "25000-1",
        "in00000",
        "https://folio.example.edu/inventory/view/inst-0",
    ]
    assert len(rows) == 3  # a header and the two orders


def test_there_is_no_report_before_the_load_has_finished(ready_id):
    assert client.get(f"/draft/{ready_id}/report.csv").status_code == 409


def _finish_with_invoice(draft_id):
    draft = drafts.load_draft(draft_id)
    draft["load"].update(state="done", folioInvoiceNo="39999", invoiceId="inv-uuid-1")
    for n, line in enumerate(draft["lines"], start=1):  # what a finished load leaves
        line["folio"] = {"poNumber": f"2500{n}", "poLineNumber": f"2500{n}-1"}
    drafts.save_draft(draft)


def test_the_done_message_links_to_the_invoice_in_folio(ready_id, monkeypatch):
    monkeypatch.setenv("FOLIO_URL", "https://folio.example.edu/")
    _finish_with_invoice(ready_id)
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert (
        'FOLIO invoice <a href="https://folio.example.edu/invoice/view/inv-uuid-1"'
        ' target="_blank" rel="noopener">39999</a> was created'
    ) in page


def test_without_folio_url_the_invoice_number_is_shown_without_a_link(
    ready_id, monkeypatch
):
    monkeypatch.delenv("FOLIO_URL", raising=False)
    monkeypatch.setattr(
        "libsys_airflow.plugins.invoice_loader_approvals.apps.invoice_loader_approvals_view."
        "get_setting",
        lambda name, default=None: None,
    )
    _finish_with_invoice(ready_id)
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "FOLIO invoice 39999 was created" in page
    assert "/invoice/view/" not in page


def test_the_done_message_says_no_invoice_was_created_when_none_was(ready_id):
    draft = drafts.load_draft(ready_id)
    client.post(
        f"/draft/{ready_id}/review",
        data=_unticked(_review_form(draft, vendorInvoiceNo="", invoiceDate="")),
    )
    finished = drafts.load_draft(ready_id)  # what a finished load leaves behind
    for n, line in enumerate(finished["lines"], start=1):
        line["folio"] = {"poNumber": f"2500{n}", "poLineNumber": f"2500{n}-1"}
    finished["load"].update(state="done", step="Done")
    drafts.save_draft(finished)

    page = client.get(f"/draft/{ready_id}/confirm").text
    assert (
        "2 order(s) and their instances were created. No invoice was created." in page
    )
    assert "FOLIO invoice" not in page


# ---- failures and locking ------------------------------------------------------------


def test_a_load_that_failed_before_creating_anything_can_be_fixed_and_retried(
    ready_id, mock_run_load
):
    _set_load(
        ready_id, state="failed", error='Vendor code "BALI-SUL": found 0 in FOLIO'
    )
    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "Nothing was created" in page and "Retry" in page

    # Still editable, so the user can correct the vendor and retry.
    assert _post_review(ready_id, vendorCode="BALI2-SUL").status_code == 303
    assert client.post(f"/draft/{ready_id}/load").status_code == 303
    mock_run_load.assert_called_once_with(ready_id)
    assert drafts.load_draft(ready_id)["invoice"]["vendorCode"] == "BALI2-SUL"


def test_a_load_that_failed_after_creating_records_locks_the_draft(
    ready_id, mock_run_load
):
    draft = drafts.load_draft(ready_id)
    draft["lines"][0]["folio"] = {"poId": "po-1", "poNumber": "250001"}
    draft["load"].update(state="failed", error="Fund has no budget")
    drafts.save_draft(draft)

    page = client.get(f"/draft/{ready_id}/confirm").text
    assert "can no longer be edited" in page and "Retry" in page
    assert "read-only" in client.get(f"/draft/{ready_id}/review").text
    assert (
        client.post(f"/draft/{ready_id}/review", data=_review_form(draft)).status_code
        == 409
    )
    assert client.post(f"/draft/{ready_id}/load").status_code == 303  # retry is allowed
    mock_run_load.assert_called_once_with(ready_id)


# ---- PDFs read by Claude: the parse record and the original file ---------------------


def test_upload_page_offers_the_parsers():
    page = client.get("/").text
    assert 'value="xlsx-columns"' in page and 'value="claude-pdf"' in page
    assert "sent to Claude" in page  # staff are told what happens to PDFs


def test_the_chosen_parser_is_passed_through(mocker):
    parse = mocker.patch(f"{MODULE}.parse_invoice", return_value=_claude_result())
    client.post(
        "/upload",
        files={"invoice_file": ("a.pdf", PDF_BYTES)},
        data={"parser": "claude-pdf"},
    )
    parse.assert_called_once_with("a.pdf", PDF_BYTES, "claude-pdf")


def test_a_pdf_upload_keeps_the_original_and_the_debug_record(claude_upload):
    draft_id = claude_upload["id"]
    assert (drafts.DRAFTS_BASE / f"{draft_id}.source.pdf").read_bytes() == PDF_BYTES
    assert (
        json.loads((drafts.DRAFTS_BASE / f"{draft_id}.parse.json").read_text())[
            "parser"
        ]
        == "claude-pdf"
    )
    assert claude_upload["parse"]["parser"] == "claude-pdf"
    assert claude_upload["charges"] == [{"description": "Shipping", "amount": 178.01}]
    assert "debug" not in claude_upload["parse"]  # the big record lives in its own file


def test_the_review_screen_says_who_read_the_file_and_shows_the_warnings(claude_upload):
    page = client.get(f"/draft/{claude_upload['id']}/review").text
    assert "Read by claude-pdf" in page and "claude-sonnet-5-5" in page
    assert 'href="source"' in page  # link to open the original beside the screen
    assert "Compare every line with the original" in page
    assert "The page shows no totals." in page  # the parser's own note
    assert "Handwritten v1 nearby." in page  # per-line note
    assert "Not an ISBN." in page  # live check on #49968


def test_the_original_file_can_be_opened(claude_upload):
    response = client.get(f"/draft/{claude_upload['id']}/source")
    assert response.status_code == 200
    assert response.content == PDF_BYTES
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline")
    assert client.get(f"/draft/{'0' * 32}/source").status_code == 404


def test_a_draft_without_a_kept_original_gives_404(draft_id):
    for path in drafts.DRAFTS_BASE.glob("*.source.*"):
        path.unlink()
    assert client.get(f"/draft/{draft_id}/source").status_code == 404


def test_a_claude_failure_saves_the_record_and_says_where(mocker):
    error = ParseError(
        "The answer could not be read.", debug={"attempts": [{"reply": "oops"}]}
    )
    mocker.patch(f"{MODULE}.parse_invoice", side_effect=error)
    response = _upload(PDF_BYTES, name="a.pdf")

    assert response.status_code == 200
    assert "The answer could not be read." in response.text
    assert ".parse.json" in response.text
    name = [p.name for p in drafts.DRAFTS_BASE.glob("*.parse.json")][0]
    assert (
        json.loads((drafts.DRAFTS_BASE / name).read_text())["attempts"][0]["reply"]
        == "oops"
    )
    assert list(drafts.DRAFTS_BASE.glob("*.source.pdf"))  # kept, so it can be re-read
    assert list(drafts.DRAFTS_BASE.glob("*.json")) == [drafts.DRAFTS_BASE / name]


# ---- searching vendors and funds as you type -----------------------------------------


def test_the_vendor_search_answers_with_matching_vendors(folio_lists):
    found = client.get("/suggest/vendors?q=bali").json()
    assert found["ready"] is True and found["problem"] == ""
    assert found["matches"] == [{"code": "BALI-SUL", "name": "Bali Books"}]


def test_the_fund_search_answers_with_matching_funds(folio_lists):
    found = client.get("/suggest/funds?q=mid").json()
    assert found["matches"] == [{"code": "MIDEAST-SUL", "name": "Middle East"}]


def test_a_search_matches_the_name_as_well_as_the_code(folio_lists):
    found = client.get("/suggest/vendors?q=bookshop").json()
    assert [m["code"] for m in found["matches"]] == ["CLARKES-SUL"]


def test_an_empty_search_gives_the_first_few(folio_lists):
    assert len(client.get("/suggest/vendors").json()["matches"]) == 3
    assert len(client.get("/suggest/vendors?q=").json()["matches"]) == 3


def test_a_search_over_thousands_of_vendors_gives_at_most_fifteen(mocker):
    thousands = {
        "vendors": [
            {"code": f"V{n:04d}-SUL", "name": f"Vendor {n}"} for n in range(2739)
        ],
        "funds": [{"code": f"F{n:03d}-SUL", "name": f"Fund {n}"} for n in range(457)],
        "problem": "",
    }
    mocker.patch(f"{MODULE}.load_choices", return_value=thousands)
    assert len(client.get("/suggest/vendors?q=vendor").json()["matches"]) == 15
    assert len(client.get("/suggest/funds?q=f").json()["matches"]) == 15
    assert client.get("/suggest/vendors?q=V2738").json()["matches"] == [
        {"code": "V2738-SUL", "name": "Vendor 2738"}
    ]


def test_only_vendors_and_funds_can_be_searched(folio_lists):
    assert client.get("/suggest/users?q=a").status_code == 404
    assert client.get("/suggest/anything").status_code == 404


def test_a_search_while_the_lists_are_still_loading_says_so_instead_of_waiting():
    started = time.time()
    found = client.get("/suggest/vendors?q=bali").json()  # nothing loaded yet
    assert time.time() - started < 2
    assert found["matches"] == [] and found["ready"] is False
    assert "still loading" in found["problem"]


def test_the_search_does_not_need_a_csrf_token_because_it_changes_nothing(folio_lists):
    assert (
        TestClient(app, follow_redirects=False)
        .get("/suggest/vendors?q=bali")
        .status_code
        == 200
    )


# ---- the vendor and fund boxes on the review screen ----------------------------------


def test_the_vendor_and_default_fund_are_search_boxes(draft_id, folio_lists):
    page = client.get(f"/draft/{draft_id}/review").text
    assert '<div class="wz-combo" data-kind="vendors">' in page
    assert '<div class="wz-combo" data-kind="funds">' in page
    assert 'placeholder="Type to search vendors"' in page
    assert 'placeholder="Type to search funds"' in page
    assert (
        "<select id=\"vendorCode\"" not in page
        and "<select id=\"fundCode\"" not in page
    )
    assert "<datalist" not in page  # nothing like a list of every vendor is in the page


def test_neither_list_is_ever_put_into_the_page(mocker, draft_id):
    thousands = {
        "vendors": [
            {"code": f"V{n:04d}-SUL", "name": f"Vendor {n}"} for n in range(2739)
        ],
        "funds": [{"code": f"F{n:03d}-SUL", "name": f"Fund {n}"} for n in range(457)],
        "problem": "",
    }
    mocker.patch(f"{MODULE}.load_choices", return_value=thousands)
    page = client.get(f"/draft/{draft_id}/review").text
    assert "V0100-SUL" not in page and "F100-SUL" not in page
    assert len(page) < 100_000  # a few hundred lines of HTML, not thousands of options


def test_every_lines_fund_box_searches_funds_too(draft_id, folio_lists):
    page = client.get(f"/draft/{draft_id}/review").text
    assert page.count('class="wz-line-fund"') == 2
    assert page.count('data-kind="funds"') == 3  # the default and the two lines


def test_each_line_shows_which_fund_it_gets_if_its_box_is_left_empty(draft_id):
    _post_review(draft_id, action="save", fundCode="MIDEAST-SUL", fund_1="ASHENR-SUL")
    page = client.get(f"/draft/{draft_id}/review").text
    assert (
        'name="fund_0" value="" autocomplete="off" placeholder="MIDEAST-SUL (default)"'
        in page
    )
    assert (
        'name="fund_1" value="ASHENR-SUL"' in page
    )  # its own fund, so no placeholder needed


def test_with_no_default_fund_the_line_boxes_say_so(draft_id):
    _post_review(draft_id, action="save", fundCode="")
    assert 'placeholder="default fund"' in client.get(f"/draft/{draft_id}/review").text


def test_a_code_typed_in_full_and_never_chosen_from_the_list_is_accepted(draft_id):
    response = _post_review(
        draft_id,
        vendorCode="NEWVEND-SUL",
        fundCode="AFRICA-SUL",
    )
    assert response.status_code == 303
    invoice = drafts.load_draft(draft_id)["invoice"]
    assert (
        invoice["vendorCode"] == "NEWVEND-SUL" and invoice["fundCode"] == "AFRICA-SUL"
    )


def test_the_script_asks_the_server_and_handles_the_keyboard(draft_id, folio_lists):
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'fetch("../../suggest/"' in page
    for key in ("ArrowDown", "ArrowUp", "Enter", "Escape"):
        assert f'event.key === "{key}"' in page
    assert 'role", "combobox"' in page and 'role", "listbox"' in page
    assert "choosing from the list must not also submit the form" in page


def test_the_list_of_matches_is_one_shared_element_not_one_per_line(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert page.count('document.createElement("ul")') == 1


def test_a_list_that_could_not_be_loaded_is_explained_and_the_boxes_still_work(
    draft_id, mocker
):
    problem = {"vendors": [], "funds": [], "problem": "FOLIO did not answer."}
    mocker.patch(f"{MODULE}.load_choices", return_value=problem)
    page = client.get(f"/draft/{draft_id}/review").text
    assert "FOLIO did not answer." in page
    assert 'id="vendorCode" name="vendorCode"' in page  # still ordinary text boxes


def test_a_read_only_draft_has_no_script_and_does_not_ask_folio_for_the_lists(
    ready_id, mocker
):
    locked = drafts.load_draft(ready_id)
    locked["lines"][0]["folio"] = {"opened": True}  # locks the draft
    drafts.save_draft(locked)
    spy = mocker.patch(f"{MODULE}.load_choices", return_value=CHOICES)
    page = client.get(f"/draft/{ready_id}/review")
    assert page.status_code == 200
    spy.assert_not_called()
    assert 'fetch("../../suggest/"' not in page.text


# ---- suggesting the vendor from the file ---------------------------------------------


def test_the_file_name_suggests_a_vendor_to_use(folio_lists):
    draft = _draft_from_redirect(_upload(name="BALI_2026917_2026918.xlsx"))
    page = client.get(f"/draft/{draft['id']}/review").text
    assert (
        'Looks like <button type="button" class="wz-chip" data-fill="vendorCode" data-value="BALI-SUL"'
        in page
    )


def test_the_vendor_the_pdf_names_suggests_a_vendor_to_use(claude_upload, folio_lists):
    page = client.get(f"/draft/{claude_upload['id']}/review").text
    assert 'data-fill="vendorCode" data-value="CLARKES-SUL"' in page
    assert "The invoice says the vendor is: Clarke&#39;s Bookshop" in page


def test_a_file_that_names_no_vendor_suggests_none(draft_id, folio_lists):
    page = client.get(f"/draft/{draft_id}/review").text  # "list.xlsx"
    assert 'data-fill="vendorCode"' not in page


def test_nothing_is_suggested_once_a_vendor_has_been_chosen(folio_lists):
    draft = _draft_from_redirect(_upload(name="BALI_2026917.xlsx"))
    _post_review(draft["id"], action="save", vendorCode="BALI-SUL")
    assert (
        'data-fill="vendorCode"' not in client.get(f"/draft/{draft['id']}/review").text
    )


def test_nothing_is_suggested_while_the_lists_are_still_loading():
    draft = _draft_from_redirect(_upload(name="BALI_2026917.xlsx"))
    page = client.get(f"/draft/{draft['id']}/review").text
    assert 'data-fill="vendorCode"' not in page
    assert "still loading from FOLIO" in page


# ---- the layout ----------------------------------------------------------------------


def test_the_page_is_a_card_with_the_title_then_the_steps_then_the_form(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert "<aside" not in page
    head = page.index('class="wz-head"')
    steps = page.index('aria-label="Progress"')
    form = page.index('class="wz-content"')
    assert head < steps < form
    assert "<h1>Review</h1>" in page[head:steps]


def test_there_are_three_steps_across_the_top_sharing_the_width(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert 'style="grid-template-columns: repeat(3, 1fr)"' in page
    assert "linear-gradient(170deg, var(--navy-deep), var(--navy))" in page


def test_every_screen_shows_all_three_steps_by_name(draft_id):
    for url in ("/", f"/draft/{draft_id}/review", f"/draft/{draft_id}/confirm"):
        steps = _step_navigation(client.get(url).text)
        for label in ("Upload File", "Review", "Confirm"):
            assert label in steps
        assert "STEP 4" not in steps


def test_the_current_step_is_marked_and_finished_steps_show_a_check(ready_id):
    check = 'points="20 6 9 17 4 12"'
    on_confirm = _step_navigation(client.get(f"/draft/{ready_id}/confirm").text)
    assert on_confirm.count('aria-current="step"') == 1
    assert on_confirm.count(check) == 2  # upload and review are done
    on_review = _step_navigation(client.get(f"/draft/{ready_id}/review").text)
    assert on_review.count(check) == 1  # only the upload
    assert on_review.count("<svg") == 3  # every step has an icon


def test_the_step_row_links_back_to_finished_steps_only(ready_id):
    steps = _step_navigation(client.get(f"/draft/{ready_id}/confirm").text)
    assert 'href="review"' in steps
    assert 'href="confirm"' not in steps  # the step you are on is not a link
    steps = _step_navigation(client.get(f"/draft/{ready_id}/review").text)
    assert 'href="confirm"' not in steps  # later steps are not links either


def test_the_buttons_can_stay_on_screen_beside_the_long_table(ready_id):
    # A pinned bar only sticks inside the box that holds it, so the form around the bar
    # must also hold the table. (Just having the class is not enough.)
    for screen, table in (
        ("review", '<table class="wz-lines">'),
        ("confirm", '<table class="wz-preview">'),
    ):
        page = client.get(f"/draft/{ready_id}/{screen}").text
        bar = page.index('class="wz-footer wz-sticky"')
        form = page.rindex("<form", 0, bar)
        assert form < page.index(table) < bar, screen
        assert page.index("</form>", bar) > bar
    assert ".wz-sticky { position: sticky; bottom: 0;" in client.get("/").text


def test_every_review_column_has_a_width(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    columns = page[page.index("<colgroup>") : page.index("</colgroup>")]
    assert "<col>" not in columns  # no unsized column left to be squeezed to nothing
    assert columns.count("<col ") == 14  # one per header, all on one row
    assert '<col style="width: 8.6rem">' in columns  # a 13-digit ISBN fits its box
    assert '<col style="width: 10rem">' in columns  # "MIDEAST-SUL (default)" in full
    assert "<th>FOLIO instance</th>" not in page  # every line is new: no choice


def test_the_order_fields_are_laid_out_selector_narrow_second_note_wide(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    order = page.split('<div class="wz-grid wz-order-row">', 1)[1].split(
        '<div class="wz-grid wz-notes-row">', 1
    )[0]
    for field in (
        "vendorCode",
        "fundCode",
        "selector",
        "currency",
        "statisticalCodeId",
    ):
        assert f'name="{field}"' in order
    notes = page.split('<div class="wz-grid wz-notes-row">', 1)[1].split(
        '<div class="wz-hint">Both notes', 1
    )[0]
    assert 'name="adminNote1"' in notes and 'name="adminNote2"' in notes
    assert 'maxlength="3" title="Optional, up to three letters"' in page
    assert (
        ".wz-order-row { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 5rem"
        in page
    )
    assert (
        ".wz-notes-row { grid-template-columns: minmax(0, 1fr) minmax(0, 3fr); }"
        in page
    )
    assert "max-width: 760px" not in page and "max-width: 1040px" not in page


def test_the_statistical_code_shows_the_default_selected(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    box = page.split('<select id="statisticalCodeId"', 1)[1].split("</select>", 1)[0]
    selected = re.search(r'<option value="([^"]+)" selected>([^<]+)</option>', box)
    assert selected.group(1) == folio_defaults.STATISTICAL_CODE_ID
    assert "SULACQ - VR" in selected.group(2) and "(default)" in selected.group(2)


def test_a_chosen_statistical_code_is_kept_and_goes_on_the_instance(draft_id):
    draft = drafts.load_draft(draft_id)
    draft["invoice"]["statisticalCodeId"] = "other-code-id"
    drafts.save_draft(draft)
    page = client.get(f"/draft/{draft_id}/review").text
    assert (
        '<option value="other-code-id" selected>' in page
    )  # offered even if not loaded
    updated = instance_with_details({"id": "i"}, {}, draft["invoice"])
    assert updated["statisticalCodeIds"] == ["other-code-id"]


def test_form_labels_use_the_stronger_label_colour(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    assert "--label:" in page
    assert ".wz-content label { color: var(--label)" in page


# ---- speed: pages never wait for the vendor and fund lists ---------------------------


def test_the_upload_page_starts_loading_the_lists_in_the_background(mocker):
    warm = mocker.patch(f"{MODULE}.warm_choices")
    assert client.get("/").status_code == 200
    warm.assert_called_once_with(mocker.ANY)  # given the FOLIO client factory


def test_uploading_a_file_starts_loading_the_lists_too(mocker):
    warm = mocker.patch(f"{MODULE}.warm_choices")
    assert _upload().status_code in (200, 303)
    warm.assert_called()


def test_the_review_screen_opens_at_once_even_while_the_lists_are_still_loading(
    draft_id,
):
    started = (
        time.time()
    )  # nothing has been loaded: the real load_choices answers at once
    page = client.get(f"/draft/{draft_id}/review")
    assert page.status_code == 200 and time.time() - started < 2
    assert "still loading from FOLIO" in page.text
    assert 'id="vendorCode" name="vendorCode"' in page.text  # typing works meanwhile


def test_enter_right_after_typing_waits_for_the_new_results(draft_id):
    # The behaviour itself needs a browser (it was checked in one); this only notices if
    # the logic that waits for the new list is taken out of the page.
    page = client.get(f"/draft/{draft_id}/review").text
    assert (
        "state.stale = true" in page
    )  # typing marks the list on screen as out of date
    assert "state.enterWhenReady = true" in page  # Enter then waits instead of picking
    assert "choose(input, state, 0)" in page  # and takes the first of the new results
    assert "html { background: var(--navy-deep); scroll-padding-bottom: 6rem; }" in page


# ---- column headers, "More details", and the preview of every value sent ------------


def test_the_upload_page_shows_the_column_headers_from_the_start():
    page = client.get("/").text
    assert "<details class=\"wz-columns\"" not in page  # nothing to click open
    guide = page.split('<section class="wz-columns"', 1)[1].split("</section>", 1)[0]
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", guide)).split())
    for expected in (
        "Title required",
        "Price required",
        "ISBN optional",
        "Author or Author(s) optional",
        "Publisher optional",
        "Place optional",
        "Year optional",
        "Pages optional",
        "Language optional",
        "Quantity or Qty optional",
    ):
        assert expected in text, expected
    assert "Goes into FOLIO as" not in text


def test_every_value_for_a_book_is_on_its_one_row(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    headers = re.findall(
        r"<th>(.*?)</th>",
        page.split('<table class="wz-lines">', 1)[1].split("</thead>")[0],
    )
    assert headers[headers.index("#") :] == [
        "#",
        "ISBN",
        "Title",
        "Author",
        "Publisher",
        "Place",
        "Year",
        "Pages",
        "Languages",
        "Qty",
        "Price",
        "Fund",
        "Location",
        '<span class="wz-visually-hidden">Remove</span>',
    ]
    row = page.split('id="line-2"', 1)[1].split("</tr>", 1)[0]
    for field in (
        "isbn",
        "title",
        "author",
        "publisher",
        "place",
        "year",
        "pages",
        "languages",
        "quantity",
        "price",
        "fund",
    ):
        assert f'name="{field}_1"' in row, field
    assert "wz-more" not in page  # no "More details" row any more
    # long text wraps in boxes that grow instead of being cut off
    assert '<textarea name="title_1" rows="1">Cewlig</textarea>' in row


def test_the_card_uses_the_whole_window_on_every_screen(draft_id):
    for screen in ("/", f"/draft/{draft_id}/review", f"/draft/{draft_id}/confirm"):
        assert "max-width: 1880px" in client.get(screen).text, screen


def test_a_line_break_typed_in_a_box_is_saved_as_a_space(draft_id):
    _post_review(
        draft_id, action="save", title_0="Esir\r\nYunanlar ", publisher_0="Kriter\n"
    )
    line = drafts.load_draft(draft_id)["lines"][0]
    assert line["title"] == "Esir Yunanlar" and line["publisher"] == "Kriter"


def test_place_year_pages_and_languages_can_be_edited(draft_id):
    _post_review(
        draft_id,
        action="save",
        place_1="Konya",
        year_1="2026",
        pages_1="62",
        languages_1="Turkish, english",
    )
    line = drafts.load_draft(draft_id)["lines"][1]
    assert (line["place"], line["year"], line["pages"]) == ("Konya", "2026", "62")
    assert line["languages"] == ["tur", "eng"]
    assert line["languagesUnknown"] == []

    page = client.get(f"/draft/{draft_id}/review").text
    assert (
        'name="place_1" value="Konya"' in page and 'name="year_1" value="2026"' in page
    )
    assert 'name="languages_1" value="Turkish, English"' in page


def test_an_unknown_language_is_named_in_its_cell(draft_id):
    _post_review(draft_id, action="save", languages_0="Turkish, Klingon")
    line = drafts.load_draft(draft_id)["lines"][0]
    assert line["languages"] == ["tur"] and line["languagesUnknown"] == ["Klingon"]
    page = client.get(f"/draft/{draft_id}/review").text
    cell = page.split('name="languages_0"', 1)[1].split("</td>", 1)[0]
    assert 'value="Turkish, Klingon"' in cell  # kept, to be fixed
    assert 'class="wz-invalid"' in cell and "Not known: Klingon" in cell


def test_n_a_typed_in_more_details_counts_as_empty(draft_id):
    _post_review(draft_id, action="save", pages_0="n/a", place_0="N/A")
    line = drafts.load_draft(draft_id)["lines"][0]
    assert line["pages"] == "" and line["place"] == ""


def test_confirm_previews_every_value_sent_to_folio(ready_id):
    _post_review(
        ready_id,
        fund_1="ASHENR-SUL",
        publisher_1="Kriter",
        place_1="Konya",
        year_1="2026",
        pages_1="62",
        languages_1="Turkish, English",
    )
    page = client.get(f"/draft/{ready_id}/confirm").text
    table = page.split('<table class="wz-preview">', 1)[1].split("</table>", 1)[0]
    headers = re.findall(r"<th[^>]*>(.*?)</th>", table)
    assert headers[headers.index("#") :] == [
        "#",
        "ISBN",
        "Title",
        "Author",
        "Publisher",
        "Place",
        "Year",
        "Pages",
        "Languages",
        "Qty",
        "Price",
        "Fund",
        "Location",
    ]
    rows = [
        " ".join(html.unescape(re.sub(r"<[^>]+>", " ", r)).split())
        for r in table.split("<tbody>", 1)[1].split("</tr>")[:-1]
    ]
    assert rows[1].endswith(
        "Kriter Konya 2026 62 pages tur, eng 1 50.0 ASHENR-SUL SAL3-STACKS"
    )  # no location of its own: the default
    assert "statistical code" in page


# ---- choosing how the file is read ---------------------------------------------------


def test_the_upload_page_offers_three_readers_and_none_is_chosen():
    page = html.unescape(client.get("/").text)
    radios = re.findall(
        r'<input type="radio" name="parser" value="([^"]+)"[^>]*>', page
    )
    assert radios == ["xlsx-columns", "vendor", "claude-pdf"]
    assert ">Hogarth (.xlsx)</option>" in page
    assert not re.search(
        r'<input type="radio" name="parser"[^>]*checked', page
    )  # nothing goes to Claude by default
    assert "Spreadsheet with standard columns" in page
    assert "PDF invoice, read by Claude" in page and "external service" in page
    assert "Choose automatically" not in page


def test_the_column_guide_is_beside_the_readers_not_hidden_inside_one():
    page = client.get("/").text
    readers_end = page.index("</fieldset>")
    assert readers_end < page.index('<section class="wz-columns"')
    assert (
        'class="wz-reader-more"'
        not in page.split('value="xlsx-columns"', 1)[1].split('class="wz-reader"', 1)[0]
    )


def test_uploading_without_choosing_a_reader_asks_for_one(mocker):
    parse = mocker.patch(f"{MODULE}.parse_invoice")
    response = _upload(PDF_BYTES, name="a.pdf", parser="")
    assert response.status_code == 200
    assert "Choose how this file should be read." in response.text
    parse.assert_not_called()  # nothing was read, so nothing went to Claude


def test_a_pdf_uploaded_as_a_spreadsheet_says_what_to_choose():
    response = _upload(PDF_BYTES, name="CLARKES.pdf", parser="xlsx-columns")
    assert response.status_code == 200
    assert "This file is a PDF." in html.unescape(response.text)
    # the choice is kept, so staff only change what is wrong
    assert re.search(
        r'<input type="radio" name="parser" value="xlsx-columns"[^>]*checked',
        response.text,
    )


def test_a_vendor_reader_must_name_the_vendor(mocker, monkeypatch):
    from libsys_airflow.plugins.invoice_loader_approvals import parsers

    class Kennys(parsers.Parser):
        name, label, file_type = "kennys-xlsx", "Kenny's", ".xlsx"

    monkeypatch.setattr(parsers, "VENDOR_PARSERS", [Kennys()])
    page = html.unescape(client.get("/").text)
    assert "A vendor's own format" in page and ">Kenny's (.xlsx)</option>" in page

    parse = mocker.patch(f"{MODULE}.parse_invoice", return_value=_claude_result())
    response = _upload(name="KENNYS.xlsx", parser="vendor")
    assert "Choose the vendor whose format this file is in." in response.text
    parse.assert_not_called()

    client.post(
        "/upload",
        files={"invoice_file": ("KENNYS.xlsx", b"xlsx")},
        data={"parser": "vendor", "vendor_parser": "kennys-xlsx"},
    )
    parse.assert_called_once_with("KENNYS.xlsx", b"xlsx", "kennys-xlsx")


# ---- publisher in More details, and the order's administrative notes ----------------


def test_publisher_is_read_from_the_file_and_can_be_edited(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    row = page.split('id="line-1"', 1)[1].split("</tr>", 1)[0]
    assert '<textarea name="publisher_0" rows="1">Kriter</textarea>' in row

    _post_review(draft_id, action="save", publisher_0="Kriter Yayınları")
    assert drafts.load_draft(draft_id)["lines"][0]["publisher"] == "Kriter Yayınları"


def test_the_two_administrative_notes_are_set_for_the_whole_order(draft_id):
    page = client.get(f"/draft/{draft_id}/review").text
    order = page.split("For the whole order", 1)[1].split('id="lines"', 1)[0]
    assert 'name="adminNote1"' in order and 'name="adminNote2"' in order

    _post_review(
        draft_id, adminNote1="Bali", adminNote2="SUL/Acquisitions/MONOREC/akoohbor"
    )
    invoice = drafts.load_draft(draft_id)["invoice"]
    assert invoice["adminNote1"] == "Bali"
    assert invoice["adminNote2"] == "SUL/Acquisitions/MONOREC/akoohbor"
    confirm = html.unescape(client.get(f"/draft/{draft_id}/confirm").text)
    assert (
        "the administrative notes “Bali” and “SUL/Acquisitions/MONOREC/akoohbor”"
        in (confirm)
    )


# ---- a file with several invoices (Hogarth) ------------------------------------------


def _hogarth_xlsx():
    wb = Workbook()
    ws = wb.active
    ws.append(
        [
            "ISBN",
            "ISBN",
            "Personal name (Surname, Given name)",
            "Corporate name",
            "Title",
            "Place of publication (city, country)",
            "Publisher",
            "Publication year",
            "Pages",
            "Language",
            "Invoice number",
            "Price in USD",
        ]
    )
    ws.append(
        [
            "9786258535112",
            None,
            "Aina, Tunde",
            None,
            "Oil is the Culprit",
            "Abuja(Nigeria)",
            "Grace",
            "2024",
            "230",
            "English",
            "809940",
            40.14,
        ]
    )
    ws.append(
        [
            None,
            None,
            None,
            None,
            "A Compendium",
            "(Nigeria)",
            "Tetfund",
            "2023",
            "157",
            "English",
            "809941",
            14.8,
        ]
    )
    ws.append(
        [
            "9789944221733",
            None,
            None,
            "Federal Republic of Nigeria",
            "Census",
            "Abuja",
            "NPC",
            "2023",
            "343",
            "English",
            "809941",
            33.42,
        ]
    )
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def test_a_file_with_two_invoices_makes_two_linked_drafts(mocker):
    response = _upload(_hogarth_xlsx(), name="HOGARTH_INVOICES.xlsx", parser="vendor")
    assert response.status_code == 200, "a vendor reader needs the vendor"
    response = client.post(
        "/upload",
        files={"invoice_file": ("HOGARTH_INVOICES.xlsx", _hogarth_xlsx())},
        data={"parser": "vendor", "vendor_parser": "hogarth-xlsx"},
    )
    assert response.status_code == 303
    first = _draft_from_redirect(response)
    assert first["invoice"]["vendorInvoiceNo"] == "809940"
    assert [s["invoiceNo"] for s in first["siblings"]] == ["809940", "809941"]
    second = drafts.load_draft(first["siblings"][1]["id"])
    assert second["invoice"]["vendorInvoiceNo"] == "809941"
    assert [x["title"] for x in second["lines"]] == ["A Compendium", "Census"]
    assert second["siblings"] == first["siblings"]
    assert drafts.source_path(second["id"])  # each draft keeps the original

    page = client.get(f"/draft/{first['id']}/review").text
    bar = page.split('class="wz-siblings"', 1)[1].split("</nav>", 1)[0]
    assert "Invoice 1 of 2" in bar
    assert f'href="../{second["id"]}/review">809941</a>' in bar
    confirm = client.get(f"/draft/{second['id']}/confirm").text
    assert "Invoice 2 of 2" in confirm and f'href="../{first["id"]}/confirm"' in confirm


def test_a_file_with_one_invoice_has_no_bar(draft_id):
    assert 'class="wz-siblings"' not in client.get(f"/draft/{draft_id}/review").text


# ---- a line's own location (Kenny's LOCATION column) ---------------------------------


def test_a_line_location_can_be_edited_and_is_shown_on_confirm(ready_id):
    _post_review(ready_id, fund_1="ASHENR-SUL", location_1=" gre-stacks ")
    line = drafts.load_draft(ready_id)["lines"][1]
    assert line["location"] == "GRE-STACKS"  # a FOLIO code: trimmed, upper case
    review = client.get(f"/draft/{ready_id}/review").text
    assert 'name="location_1" value="GRE-STACKS" placeholder="SAL3-STACKS"' in review
    confirm = client.get(f"/draft/{ready_id}/confirm").text
    body = confirm.split('<table class="wz-preview">', 1)[1].split("<tbody>", 1)[1]
    first, second = body.split("</tr>")[:2]
    assert "<td>SAL3-STACKS</td>" in first  # no location of its own: the default
    assert "<td>GRE-STACKS</td>" in second


# ---- one person per author name -------------------------------------------------------


def test_an_author_field_naming_several_people_is_flagged_on_review(draft_id):
    _post_review(draft_id, action="save", author_0="Smith, John & Doe, Jane")
    page = client.get(f"/draft/{draft_id}/review").text
    cell = page.split('name="author_0"', 1)[1].split("</td>", 1)[0]
    assert 'class="wz-invalid"' in cell
    assert "seems to name more than one person" in cell

    _post_review(draft_id, action="save", author_0="Smith, John; Doe, Jane")
    page = client.get(f"/draft/{draft_id}/review").text
    assert "seems to name more than one person" not in page  # fixed: two people


def test_every_reader_removes_editor_marks_from_authors():
    from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice

    wb = Workbook()
    wb.active.append(["Title", "Price", "Author(s)"])
    wb.active.append(
        ["A Book", 12, "Yeşilbursa, Behçet Kemal (Ed.); Aydın, Meltem et al."]
    )
    buffer = io.BytesIO()
    wb.save(buffer)
    (line,) = parse_invoice("list.xlsx", buffer.getvalue(), "xlsx-columns").lines
    assert line["author"] == "Yeşilbursa, Behçet Kemal; Aydın, Meltem"


def test_every_reader_removes_isbn_hyphens_and_capitalizes_authors():
    from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice

    wb = Workbook()
    wb.active.append(["Title", "Price", "ISBN", "Author"])
    wb.active.append(["A Book", 12, "978-80-7601-900-3", "van der Watt, Jan"])
    buffer = io.BytesIO()
    wb.save(buffer)
    (line,) = parse_invoice("list.xlsx", buffer.getvalue(), "xlsx-columns").lines
    assert line["isbn"] == "9788076019003"
    assert line["author"] == "Van der Watt, Jan"


def test_the_rules_still_hold_after_an_edit_on_review(draft_id):
    _post_review(
        draft_id, action="save", isbn_0="978-80-7601-900-3", author_0="van Dyke, Ann"
    )
    line = drafts.load_draft(draft_id)["lines"][0]
    assert line["isbn"] == "9788076019003" and line["author"] == "Van Dyke, Ann"


def test_confirm_shows_the_same_columns_in_the_same_order_as_review(ready_id):
    def columns(page, table):
        head = page.split(table, 1)[1].split("</thead>", 1)[0]
        names = re.findall(r"<th[^>]*>(.*?)</th>", head)
        return [n for n in names[names.index("#") :] if "Remove" not in n]

    review = client.get(f"/draft/{ready_id}/review").text
    confirm = client.get(f"/draft/{ready_id}/confirm").text
    assert columns(confirm, '<table class="wz-preview">') == columns(
        review, '<table class="wz-lines">'
    )
