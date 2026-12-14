import pytest

from fake_folio import FUNDS, FakeFolio
from libsys_airflow.plugins.invoice_loader_approvals import drafts, folio_defaults as d
from libsys_airflow.plugins.invoice_loader_approvals.folio_load import run_load

INVOICE = {
    "vendorInvoiceNo": "2026918",
    "invoiceDate": "2026-04-14",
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


@pytest.fixture(autouse=True)
def draft_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "DRAFTS_BASE", tmp_path)


@pytest.fixture
def draft_id():
    draft = drafts.new_draft(
        "list.xlsx", dict(INVOICE), [_line("A"), _line("B"), _line("C")]
    )
    drafts.save_draft(draft)
    return draft["id"]


def test_full_load_creates_everything_in_order(draft_id):
    folio = FakeFolio()
    run_load(draft_id, folio)

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert len(folio.created("/orders/composite-orders")) == 3
    assert len(folio.created("/orders/order-lines")) == 3
    assert len(folio.created("/invoice/invoices")) == 1
    assert len(folio.created("/invoice/invoice-lines")) == 3

    # Every order is opened before the invoice exists, and invoice lines come last.
    methods = [(m, p) for m, p in folio.calls if m in ("POST", "PUT")]
    first_invoice = methods.index(("POST", "/invoice/invoices"))
    assert all(
        "/orders/" in p or "/inventory/instances/" in p
        for _, p in methods[:first_invoice]
    )
    assert [p for _, p in methods[first_invoice + 1 :]] == [
        "/invoice/invoice-lines"
    ] * 3
    # each order opened once, and each new instance filled in once
    puts = [p for m, p in methods if m == "PUT"]
    assert sum("/orders/composite-orders/" in p for p in puts) == 3
    assert sum("/inventory/instances/" in p for p in puts) == 3
    assert all(
        o["workflowStatus"] == "Open" for o in folio.created("/orders/composite-orders")
    )


def test_progress_is_recorded_on_the_draft(draft_id):
    run_load(draft_id, FakeFolio())
    draft = drafts.load_draft(draft_id)

    assert draft["load"]["folioInvoiceNo"] == "39999"
    first = draft["lines"][0]["folio"]
    assert first["poNumber"].startswith("2500") and first["poLineNumber"].endswith("-1")
    assert first["opened"] is True and first["invoiceLineId"]
    assert first["instanceId"].startswith("new-instance-for-")  # FOLIO made it on open
    assert first["instanceHrid"].startswith("in")  # for the report


def test_one_draft_write_per_book(draft_id, monkeypatch):
    writes = []
    real_save = drafts.save_draft
    monkeypatch.setattr(
        drafts, "save_draft", lambda draft: (writes.append(1), real_save(draft))
    )
    run_load(draft_id, FakeFolio())
    # 3 books + the invoice + 3 invoice lines, plus the settings check and the final save
    assert len(writes) <= 3 + 1 + 3 + 3


def test_running_twice_creates_nothing_new(draft_id):
    folio = FakeFolio()
    run_load(draft_id, folio)
    folio.calls.clear()
    run_load(draft_id, folio)

    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []
    assert drafts.load_draft(draft_id)["load"]["state"] == "done"


def test_failure_stops_and_a_retry_resumes_without_duplicates(draft_id):
    folio = FakeFolio()
    folio.fail_post_once = "/orders/order-lines"  # fails on the first PO line
    run_load(draft_id, folio)

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "failed"
    assert (
        "Fund has no budget" in draft["load"]["error"]
    )  # FOLIO's own message is shown
    assert len(folio.created("/invoice/invoices")) == 0

    run_load(draft_id, folio)  # same FOLIO, problem gone

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert (
        len(folio.created("/orders/composite-orders")) == 3
    )  # no duplicate PO for line 1
    assert len(folio.created("/orders/order-lines")) == 3
    assert len(folio.created("/invoice/invoice-lines")) == 3


def test_unknown_vendor_fails_before_creating_anything(draft_id):
    folio = FakeFolio(vendors=())
    run_load(draft_id, folio)

    load = drafts.load_draft(draft_id)["load"]
    assert load["state"] == "failed"
    assert 'Vendor code "BALI"' in load["error"]
    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []


def test_preflight_reports_every_problem_at_once(draft_id):
    folio = FakeFolio(funds={}, missing_defaults=(d.LOCATION_ID,))
    run_load(draft_id, folio)

    error = drafts.load_draft(draft_id)["load"]["error"]
    assert 'Fund code "MIDEAST-SUL"' in error
    assert "location" in error
    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []


def test_vendor_without_payment_method_is_reported(draft_id):
    folio = FakeFolio(vendors=({"id": "v", "code": "BALI"},))
    run_load(draft_id, folio)
    assert "no payment method" in drafts.load_draft(draft_id)["load"]["error"]


def test_each_line_can_have_its_own_fund(tmp_path):
    lines = [_line("A"), _line("B")]
    lines[1]["fundCode"] = "ASHENR-SUL"
    draft = drafts.new_draft("x.xlsx", dict(INVOICE), lines)
    drafts.save_draft(draft)
    folio = FakeFolio()

    run_load(draft["id"], folio)

    funds = {
        p["titleOrPackage"]: p["fundDistribution"][0]["fundId"]
        for p in folio.created("/orders/order-lines")
    }
    assert funds == {"A": FUNDS["MIDEAST-SUL"], "B": FUNDS["ASHENR-SUL"]}


def _draft_with_charges(*charges):
    draft = drafts.new_draft(
        "x.pdf",
        dict(INVOICE),
        [_line("A"), _line("B")],
        [{"description": d, "amount": a, "fundCode": ""} for d, a in charges],
    )
    drafts.save_draft(draft)
    return draft["id"]


def test_charges_the_pdf_listed_are_never_created_in_folio():
    # Shipping and the like are added by hand in FOLIO, so they are only a reminder.
    draft_id = _draft_with_charges(("SHIPPING", "178.01"), ("bank", "25"))
    folio = FakeFolio()
    run_load(draft_id, folio)

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    lines = folio.created("/invoice/invoice-lines")
    assert len(lines) == 2  # one per book, nothing for the charges
    assert all(
        "poLineId" in x for x in lines
    )  # every invoice line has an order behind it
    assert all("invoiceLineId" not in c for c in draft["charges"])
    assert len(folio.created("/orders/composite-orders")) == 2


def test_a_fund_only_a_charge_would_have_used_is_not_looked_up():
    draft_id = _draft_with_charges(("SHIPPING", "178.01"))
    folio = FakeFolio(funds={"MIDEAST-SUL": "fund-1", "ASHENR-SUL": "fund-2"})
    run_load(draft_id, folio)
    assert drafts.load_draft(draft_id)["load"]["state"] == "done"
    assert not any("LMBSP" in str(call) for call in folio.calls)


def test_a_retry_creates_nothing_new():
    draft_id = _draft_with_charges(("SHIPPING", "178.01"))
    folio = FakeFolio()
    run_load(draft_id, folio)
    folio.calls.clear()
    run_load(draft_id, folio)
    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []
    assert len(folio.created("/invoice/invoice-lines")) == 2


def test_drafts_without_charges_still_load():
    draft = drafts.new_draft("x.xlsx", dict(INVOICE), [_line("A")])
    del draft["charges"]  # a draft saved before charges existed
    drafts.save_draft(draft)
    run_load(draft["id"], FakeFolio())
    assert drafts.load_draft(draft["id"])["load"]["state"] == "done"


def test_removed_lines_are_not_ordered_and_the_others_keep_their_ids():
    draft_id = drafts.new_id()

    def save(remove_middle):
        lines = [_line("A"), _line("B"), _line("C")]
        lines[1]["removed"] = remove_middle
        drafts.save_draft(
            drafts.new_draft("list.xlsx", dict(INVOICE), lines, draft_id=draft_id)
        )

    save(remove_middle=False)
    everything = FakeFolio()
    run_load(draft_id, everything)

    save(remove_middle=True)  # the same draft, loaded from scratch without line B
    without_b = FakeFolio()
    run_load(draft_id, without_b)

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert len(without_b.created("/orders/composite-orders")) == 2
    assert len(without_b.created("/orders/order-lines")) == 2
    assert len(without_b.created("/invoice/invoice-lines")) == 2
    assert "folio" not in draft["lines"][1]  # nothing was created for the removed line

    def order_ids(folio):
        return [o["id"] for o in folio.created("/orders/composite-orders")]

    assert order_ids(without_b) == [order_ids(everything)[0], order_ids(everything)[2]]


# ---- details from the spreadsheet, filled into the new instance -----------------------


DETAILS = {
    "publisher": "Çizgi Kitabevi",
    "place": "Konya",
    "year": "2026",
    "pages": "62",
    "languages": ["tur"],
}


def _draft_with_details(*lines):
    draft = drafts.new_draft("list.xlsx", dict(INVOICE), list(lines))
    drafts.save_draft(draft)
    return draft["id"]


def _instance_puts(folio):
    return [c for c in folio.calls if c[0] == "PUT" and "/inventory/instances/" in c[1]]


def test_a_new_instance_gets_the_details_from_the_file():
    draft_id = _draft_with_details({**_line("A"), **DETAILS})
    folio = FakeFolio()
    run_load(draft_id, folio)

    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    instance_id = draft["lines"][0]["folio"]["instanceId"]
    instance = folio.store[f"/inventory/instances/{instance_id}"]
    assert instance["publication"] == [
        {
            "publisher": "Çizgi Kitabevi",
            "dateOfPublication": "2026",
            "place": "Konya",
            "role": "Publication",
        }
    ]
    assert instance["physicalDescriptions"] == ["62 pages"]
    assert instance["languages"] == ["tur"]
    assert instance["title"] == "A"  # the rest of FOLIO's record is kept


def test_every_new_instance_gets_the_statistical_code_and_the_order_notes():
    invoice = {**INVOICE, "adminNote1": "Bali", "adminNote2": "SUL/Acquisitions/X"}
    draft = drafts.new_draft("list.xlsx", invoice, [_line("A"), _line("B")])
    drafts.save_draft(draft)
    folio = FakeFolio()
    run_load(draft["id"], folio)

    assert drafts.load_draft(draft["id"])["load"]["state"] == "done"
    for instance in folio.created("/inventory/instances"):
        assert instance["statisticalCodeIds"] == [d.STATISTICAL_CODE_ID]
        assert instance["administrativeNotes"] == ["Bali", "SUL/Acquisitions/X"]


def test_a_missing_statistical_code_stops_the_load_before_anything_is_created(
    draft_id,
):
    folio = FakeFolio(missing_defaults=(d.STATISTICAL_CODE_ID,))
    run_load(draft_id, folio)
    load = drafts.load_draft(draft_id)["load"]
    assert load["state"] == "failed" and "statistical code" in load["error"]
    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []


def test_the_year_also_goes_on_the_po_line():
    draft_id = _draft_with_details({**_line("A"), "year": "2026"})
    folio = FakeFolio()
    run_load(draft_id, folio)
    (pol,) = folio.created("/orders/order-lines")
    assert pol["publicationDate"] == "2026"


def test_a_failed_instance_update_is_retried_without_new_orders(monkeypatch):
    draft_id = _draft_with_details({**_line("A"), **DETAILS})
    folio = FakeFolio()
    real_put = folio.folio_put
    failed = []

    def put_failing_once(path, payload, **kwargs):
        if "/inventory/instances/" in path and not failed:
            failed.append(path)
            raise RuntimeError("Inventory is down")
        return real_put(path, payload, **kwargs)

    monkeypatch.setattr(folio, "folio_put", put_failing_once)
    run_load(draft_id, folio)
    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "failed"
    assert "Inventory is down" in draft["load"]["error"]

    run_load(draft_id, folio)
    draft = drafts.load_draft(draft_id)
    assert draft["load"]["state"] == "done", draft["load"]["error"]
    assert len(folio.created("/orders/composite-orders")) == 1
    assert len(_instance_puts(folio)) == 1
    instance_id = draft["lines"][0]["folio"]["instanceId"]
    assert folio.store[f"/inventory/instances/{instance_id}"]["languages"] == ["tur"]

    run_load(draft_id, folio)  # a third run changes nothing
    assert len(_instance_puts(folio)) == 1


# ---- a line's own location -----------------------------------------------------------


def test_a_line_with_its_own_location_is_ordered_there():
    lines = [{**_line("A"), "location": "GRE-STACKS"}, _line("B")]
    draft = drafts.new_draft("KENNYS.xlsx", dict(INVOICE), lines)
    drafts.save_draft(draft)
    folio = FakeFolio()
    run_load(draft["id"], folio)

    assert drafts.load_draft(draft["id"])["load"]["state"] == "done"
    pols = {p["titleOrPackage"]: p for p in folio.created("/orders/order-lines")}
    assert pols["A"]["locations"][0]["locationId"] == "loc-green"
    assert pols["B"]["locations"][0]["locationId"] == d.LOCATION_ID  # the default


def test_an_unknown_location_code_stops_the_load_before_anything_is_created():
    draft = drafts.new_draft(
        "KENNYS.xlsx", dict(INVOICE), [{**_line("A"), "location": "NOWHERE"}]
    )
    drafts.save_draft(draft)
    folio = FakeFolio()
    run_load(draft["id"], folio)

    load = drafts.load_draft(draft["id"])["load"]
    assert load["state"] == "failed" and 'Location code "NOWHERE"' in load["error"]
    assert [c for c in folio.calls if c[0] in ("POST", "PUT")] == []


# ---- the vendor title number on every order ---------------------------------------------


def _title_numbers(folio):
    return {
        pol["titleOrPackage"]: [
            r["refNumber"]
            for r in pol["vendorDetail"]["referenceNumbers"]
            if r["refNumberType"] == "Vendor title number"
        ]
        for pol in folio.created("/orders/order-lines")
    }


def test_every_order_gets_its_vendor_code_and_po_number_as_vendor_title_number(
    draft_id,
):
    folio = FakeFolio()
    run_load(draft_id, folio)
    draft = drafts.load_draft(draft_id)
    po_numbers = {x["title"]: x["folio"]["poNumber"] for x in draft["lines"]}
    assert _title_numbers(folio) == {
        title: [f"BALI{number}"] for title, number in po_numbers.items()
    }
    assert len({n for numbers in _title_numbers(folio).values() for n in numbers}) == 3


def test_a_retry_sends_the_same_vendor_title_number(draft_id):
    folio = FakeFolio()
    folio.fail_post_once = "/orders/order-lines"  # the first PO line fails
    run_load(draft_id, folio)
    run_load(draft_id, folio)  # the retry finds the PO made the first time
    first = drafts.load_draft(draft_id)["lines"][0]
    assert _title_numbers(folio)["A"] == [f"BALI{first['folio']['poNumber']}"]
    assert (
        len(folio.created("/orders/composite-orders")) == 3
    )  # no second PO for line 1
