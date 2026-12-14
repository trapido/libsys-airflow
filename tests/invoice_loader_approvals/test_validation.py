from libsys_airflow.plugins.invoice_loader_approvals import drafts
from libsys_airflow.plugins.invoice_loader_approvals.validation import (
    reconcile,
    summarize,
    validate_details,
    validate_lines,
)


def _line(title="A", qty="1", price="10", fund=""):
    return {
        "isbn": "9786253968090",
        "title": title,
        "quantity": qty,
        "price": price,
        "fundCode": fund,
    }


def _invoice(**overrides):
    invoice = {
        "vendorInvoiceNo": "INV-1",
        "invoiceDate": "2026-05-29",
        "currency": "USD",
        "vendorCode": "BALI",
        "fundCode": "MIDEAST-SUL",
        "selector": "",
    }
    invoice.update(overrides)
    return invoice


def _draft(lines, **invoice):
    return {"invoice": _invoice(**invoice), "lines": lines}


def test_clean_lines_have_no_errors():
    assert validate_lines(_draft([_line(), _line("B", "2", "5.5")])) == []


def test_line_errors_name_the_line():
    errors = validate_lines(_draft([_line(), _line(title="", qty="0", price="abc")]))
    assert "Line 2: title is required." in errors
    assert "Line 2: quantity must be a whole number, 1 or more." in errors
    assert "Line 2: price must be a number." in errors
    assert not any("Line 1" in e for e in errors)


def test_clean_details_have_no_errors():
    assert validate_details(_draft([])) == []
    assert validate_details(_draft([], selector="")) == []


def test_each_missing_detail_is_reported():
    errors = validate_details(
        _draft(
            [],
            vendorInvoiceNo="",
            invoiceDate="",
            currency="",
            vendorCode="",
            fundCode="",
        )
    )
    assert errors == [  # the order's settings first, then the invoice's
        "Vendor code is required.",
        "Fund code is required.",
        "Currency is required.",
        "Vendor invoice number is required.",
        "Invoice date is required.",
    ]


def test_an_impossible_date_is_rejected():
    assert validate_details(_draft([], invoiceDate="2026-02-31")) == [
        "Invoice date is required."
    ]


def test_summary_totals_and_counts():
    lines = [
        _line(price="10", qty="2"),
        _line(price="5.50", fund="ASHENR-SUL"),
        _line(price="4.50"),
    ]
    summary = summarize(_draft(lines))

    assert summary["lineCount"] == 3
    assert summary["subtotal"] == 30.0
    assert summary["funds"] == [("ASHENR-SUL", 1), ("MIDEAST-SUL", 2)]


def test_summary_subtotal_does_not_drift_like_floats():
    lines = [_line(price="0.1"), _line(price="0.2")]  # 0.1 + 0.2 != 0.3 in floats
    assert summarize(_draft(lines))["subtotal"] == 0.3


def test_a_new_draft_is_not_locked():
    assert drafts.is_locked(drafts.new_draft("x.xlsx", _invoice(), [_line()])) is False


def test_lock_rules():
    draft = drafts.new_draft("x.xlsx", _invoice(), [_line()])

    draft["load"]["state"] = "failed"  # failed before creating anything: still editable
    assert drafts.is_locked(draft) is False

    draft["lines"][0]["folio"] = {"poId": "po-1"}  # something now exists in FOLIO
    assert drafts.is_locked(draft) is True

    clean = drafts.new_draft("x.xlsx", _invoice(), [_line()])
    for state in ("running", "done"):
        clean["load"]["state"] = state
        assert drafts.is_locked(clean) is True


def test_save_leaves_no_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "DRAFTS_BASE", tmp_path)
    draft = drafts.new_draft("x.xlsx", _invoice(), [_line()])
    drafts.save_draft(draft)
    drafts.save_draft(draft)
    assert [p.name for p in tmp_path.iterdir()] == [f"{draft['id']}.json"]


def test_charges_the_pdf_listed_never_reach_the_summary():
    draft = _draft([_line(price="10")])
    draft["charges"] = [  # a reminder for the user only: nothing is created from them
        {"description": "Shipping", "amount": "178.01"},
        {"description": "bank", "amount": "25"},
    ]
    summary = summarize(draft)
    assert summary["subtotal"] == 10.0
    assert summary["funds"] == [("MIDEAST-SUL", 1)]  # no charges fund
    assert not {"chargeCount", "charges", "invoiceTotal"} & set(summary)


def _with_printed(lines, printed):
    draft = _draft(lines)
    draft["parse"] = {"printedSubtotal": printed}
    return draft


def test_there_is_nothing_to_check_when_the_invoice_prints_no_subtotal():
    assert reconcile(_draft([_line()])) is None
    assert reconcile({"lines": [], "parse": {}}) is None
    assert reconcile({"lines": []}) is None  # a draft made before the check existed


def test_lines_that_add_up_to_the_printed_subtotal_match():
    check = reconcile(
        _with_printed([_line(price="10"), _line(price="5.50", qty="2")], 21)
    )
    assert check["matches"] is True and check["difference"] == 0.0
    assert check["allLines"] == 21.0 and check["printed"] == 21.0
    assert check["removed"] == 0.0 and check["kept"] == 21.0


def test_lines_that_do_not_add_up_are_reported_with_the_difference():
    check = reconcile(_with_printed([_line(price="10"), _line(price="5.50")], 16.0))
    assert check["matches"] is False and check["difference"] == -0.5


def test_a_price_the_user_fixes_changes_the_check_at_once():
    draft = _with_printed([_line(price="10"), _line(price="5.50")], 16.0)
    assert reconcile(draft)["matches"] is False
    draft["lines"][1]["price"] = "6.00"  # the user corrected a misread price
    assert reconcile(draft)["matches"] is True


def test_removed_lines_are_shown_apart_and_the_vendors_subtotal_still_matches_all_lines():
    lines = [
        _line(price="10"),
        _removed(_line(price="4.50", qty="2")),
        _line(price="5"),
    ]
    check = reconcile(_with_printed(lines, 24.0))
    assert check["matches"] is True  # the invoice did bill the duplicate
    assert check["removed"] == 9.0 and check["kept"] == 15.0  # but it is not ordered


def test_a_line_with_a_bad_price_does_not_break_the_check():
    check = reconcile(_with_printed([_line(price="10"), _line(price="oops")], 10.0))
    assert (
        check["matches"] is True
    )  # the bad price counts as nothing; validation flags it


def _removed(line):
    return {**line, "removed": True}


def test_a_removed_line_is_not_validated():
    bad = _removed(_line(title="", qty="0", price="free"))
    assert validate_lines(_draft([_line(), bad])) == []


def test_errors_keep_the_invoice_line_number_when_an_earlier_line_is_removed():
    lines = [_removed(_line()), _line(), _line(title="")]
    assert validate_lines(_draft(lines)) == ["Line 3: title is required."]


def test_removing_every_line_is_an_error():
    errors = validate_lines(_draft([_removed(_line()), _removed(_line())]))
    assert any("Every line is removed" in e for e in errors)


def test_summary_leaves_out_removed_lines_and_reports_them():
    lines = [
        _line(price="10"),
        _removed(_line(price="4.50", qty="2", fund="OTHER-SUL")),
        _line(price="5"),
    ]
    summary = summarize(_draft(lines))
    assert summary["lineCount"] == 2
    assert summary["subtotal"] == 15.0
    assert summary["removedCount"] == 1
    assert summary["removedTotal"] == 9.0
    assert [code for code, _ in summary["funds"]] == ["MIDEAST-SUL"]  # not OTHER-SUL


def test_summary_copes_with_a_removed_line_that_has_a_bad_price():
    summary = summarize(_draft([_line(), _removed(_line(price="oops"))]))
    assert summary["removedCount"] == 1 and summary["removedTotal"] == 0.0
