"""
Creating the invoice is optional: with draft["createInvoice"] False the load creates the
orders and instances only. These tests cover that mode in every layer that changed:
the draft, the order line, validation, the summary numbers, and the loader.
"""

import pytest

from fake_folio import VENDOR, FakeFolio
from libsys_airflow.plugins.invoice_loader_approvals import drafts, folio_defaults as d
from libsys_airflow.plugins.invoice_loader_approvals.folio_load import (
    preflight,
    run_load,
)
from libsys_airflow.plugins.invoice_loader_approvals.payloads import build_pol
from libsys_airflow.plugins.invoice_loader_approvals.validation import (
    summarize,
    validate_details,
)

INVOICE = {
    "vendorInvoiceNo": "",  # an order list has no invoice number
    "invoiceDate": "",
    "currency": "USD",
    "vendorCode": "BALI",
    "fundCode": "MIDEAST-SUL",
    "selector": "",
}


def _line(title):
    return {
        "isbn": "9786253968090",
        "title": title,
        "author": "",
        "publisher": "",
        "quantity": "1",
        "price": "15",
    }


def _draft(create_invoice, charges=(), **invoice):
    """`charges` are only what a PDF listed: a reminder, never created in FOLIO."""
    return drafts.new_draft(
        "list.xlsx",
        {**INVOICE, **invoice},
        [_line("A"), _line("B")],
        [{"description": c, "amount": a} for c, a in charges],
        create_invoice=create_invoice,
    )


@pytest.fixture(autouse=True)
def draft_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "DRAFTS_BASE", tmp_path)


def _load(draft, folio=None):
    drafts.save_draft(draft)
    folio = folio or FakeFolio()
    run_load(draft["id"], folio)
    return drafts.load_draft(draft["id"]), folio


# ---- the draft ----------------------------------------------------------------------


def test_a_new_draft_creates_an_invoice_unless_told_not_to():
    assert drafts.new_draft("x.xlsx", {}, [])["createInvoice"] is True
    assert (
        drafts.new_draft("x.xlsx", {}, [], create_invoice=False)["createInvoice"]
        is False
    )


def test_a_draft_saved_before_the_option_existed_still_creates_an_invoice():
    old = {"invoice": {}, "lines": []}  # no createInvoice key at all
    assert drafts.wants_invoice(old) is True


# ---- the order line -----------------------------------------------------------------


def test_an_order_line_needs_no_invoice_number():
    pol = build_pol("pol-1", "po-1", _line("A"), INVOICE, VENDOR, "fund-1")
    assert "vendorDetail" not in pol  # nothing to build a vendor reference from


def test_an_order_line_still_carries_the_vendor_reference_when_there_is_an_invoice_number():
    pol = build_pol(
        "pol-1",
        "po-1",
        _line("A"),
        {**INVOICE, "vendorInvoiceNo": "2026918"},
        VENDOR,
        "f",
    )
    assert pol["vendorDetail"]["referenceNumbers"][0]["refNumber"] == "BALI2026918"


# ---- validation and the summary -----------------------------------------------------


def test_without_an_invoice_the_invoice_number_and_date_are_not_required():
    assert validate_details(_draft(False)) == []


def test_with_an_invoice_they_are_required():
    assert validate_details(_draft(True)) == [
        "Vendor invoice number is required.",
        "Invoice date is required.",
    ]


def test_the_order_settings_are_required_either_way():
    for create_invoice in (True, False):
        errors = validate_details(
            _draft(create_invoice, vendorCode="", fundCode="", currency="")
        )
        assert errors[:3] == [
            "Vendor code is required.",
            "Fund code is required.",
            "Currency is required.",
        ]


def test_the_summary_is_the_same_with_or_without_the_pdfs_charges():
    charges = [("Shipping", "10")]
    for create_invoice in (True, False):
        summary = summarize(_draft(create_invoice, charges))
        assert summary["createInvoice"] is create_invoice
        assert summary["subtotal"] == 30.0  # the two books
        assert [code for code, _ in summary["funds"]] == ["MIDEAST-SUL"]


# ---- the loader ---------------------------------------------------------------------


def test_the_load_creates_orders_and_instances_and_no_invoice():
    draft, folio = _load(_draft(False))

    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert len(folio.created("/orders/composite-orders")) == 2
    assert len(folio.created("/orders/order-lines")) == 2
    assert folio.posts("/invoice") == []
    assert "folioInvoiceNo" not in draft["load"]
    for line in draft["lines"]:
        assert line["folio"]["opened"] and line["folio"]["poNumber"]
        assert "invoiceLineId" not in line["folio"]
    assert draft["lines"][0]["folio"]["instanceId"].startswith("new-instance-for-")
    assert draft["lines"][1]["folio"]["instanceId"].startswith("new-instance-for-")


def test_nothing_is_created_for_the_charges_with_or_without_an_invoice():
    draft, folio = _load(_draft(False, [("Shipping", "10"), ("bank", "5")]))
    assert draft["load"]["state"] == "done"
    assert folio.posts("/invoice") == []
    assert all("invoiceLineId" not in c for c in draft["charges"])


def test_the_same_draft_with_an_invoice_still_creates_everything():
    draft, folio = _load(
        _draft(
            True,
            [("Shipping", "10")],
            vendorInvoiceNo="2026918",
            invoiceDate="2026-04-14",
        )
    )
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert len(folio.created("/orders/composite-orders")) == 2
    assert len(folio.created("/invoice/invoices")) == 1
    assert len(folio.created("/invoice/invoice-lines")) == 2  # one per order


def test_orders_alone_need_no_payment_method_but_an_invoice_does():
    no_payment = {**VENDOR, "paymentMethod": ""}
    draft, _ = _load(_draft(False), FakeFolio(vendors=(no_payment,)))
    assert draft["load"]["state"] == "done", draft["load"]["error"]

    draft, _ = _load(
        _draft(True, vendorInvoiceNo="1", invoiceDate="2026-04-14"),
        FakeFolio(vendors=(no_payment,)),
    )
    assert draft["load"]["state"] == "failed"
    assert "no payment method" in draft["load"]["error"]


def test_orders_alone_need_no_invoice_batch_group_but_an_invoice_does():
    folio_args = {"missing_defaults": (d.BATCH_GROUP_ID,)}
    draft, _ = _load(_draft(False), FakeFolio(**folio_args))
    assert draft["load"]["state"] == "done", draft["load"]["error"]

    draft, _ = _load(
        _draft(True, vendorInvoiceNo="1", invoiceDate="2026-04-14"),
        FakeFolio(**folio_args),
    )
    assert (
        draft["load"]["state"] == "failed" and "batch group" in draft["load"]["error"]
    )


def test_preflight_only_looks_up_what_the_chosen_stages_need():
    lines = [_line("A")]
    orders_only = FakeFolio()
    preflight(INVOICE, lines, orders_only, create_invoice=False)
    assert not any("/batch-groups" in path for _, path in orders_only.calls)

    with_invoice = FakeFolio()
    preflight(INVOICE, lines, with_invoice, create_invoice=True)
    assert any("/batch-groups" in path for _, path in with_invoice.calls)


def test_running_an_orders_only_load_again_creates_nothing_new():
    draft = _draft(False)
    drafts.save_draft(draft)
    folio = FakeFolio()
    run_load(draft["id"], folio)
    before = len(folio.posts(""))
    run_load(draft["id"], folio)  # a retry, e.g. after a browser refresh
    assert len(folio.posts("")) == before
    assert drafts.load_draft(draft["id"])["load"]["state"] == "done"
