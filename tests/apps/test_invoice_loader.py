"""
Invoice Loader: reading Claude's answer, matching lines to FOLIO PO lines, the invoice
made from them, and the Upload -> Review -> Create screens. FOLIO and Claude are faked.
"""

import json
import re

import httpx
import pytest
from folioclient.exceptions import FolioResourceNotFoundError

from auth_helpers import authenticated_app_fixture  # noqa
from csrf_helpers import csrf_test_client  # noqa

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader import matching, reader, readers
from libsys_airflow.plugins.invoice_loader.invoice_loader_view import app

MODULE = "libsys_airflow.plugins.invoice_loader.invoice_loader_view"

authenticated = authenticated_app_fixture(app)
client = csrf_test_client(app, follow_redirects=False)

GANNANDO = {"id": "v-gan", "code": "GANNANDO-9999-SUL", "paymentMethod": "EFT"}
SERBICA = {"id": "v-ser", "code": "SERBICA-SUL", "paymentMethod": "EFT"}


def _pol(number, po_id, title, status="Awaiting Payment"):
    return {
        "id": f"pol-{number}",
        "poLineNumber": number,
        "purchaseOrderId": po_id,
        "titleOrPackage": title,
        "paymentStatus": status,
        "fundDistribution": [
            {
                "code": "EASTASIA-SUL",
                "fundId": "fund-1",
                "distributionType": "percentage",
                "value": 100,
                "encumbrance": f"enc-{number}",
            }
        ],
    }


class FakeFolio:
    """Just the endpoints matching.py uses."""

    def __init__(self):
        self.vendors = {v["id"]: v for v in (GANNANDO, SERBICA)}
        self.pos = {"po-1": "v-gan", "po-2": "v-gan", "po-3": "v-ser"}
        self.pols = {
            p["poLineNumber"]: p
            for p in (
                _pol("409716-1", "po-1", "Nihon no rekishi"),
                _pol("318842-1", "po-2", "Kyoto zukan", status="Fully Paid"),
                _pol("245207-1", "po-3", "Srpska istorija"),
                _pol("512983F16-1", "po-1", "Dongfang kaogu"),
            )
        }
        self.store: dict[str, dict] = {}
        self.posts: list[str] = []

    def folio_get(self, path, key=None, query_params=None, **kwargs):
        query = (query_params or {}).get("query", "")
        values = re.findall(r'=="([^"]*)"', query)
        if path == "/finance/funds":
            return [
                {"id": "fund-1", "code": "EASTASIA-SUL"},
                {"id": "fund-2", "code": "KOREA-SUL"},
            ]
        if path == "/organizations/organizations":
            return [v for v in self.vendors.values() if v["code"] in values]
        if path.startswith("/organizations/organizations/"):
            return self.vendors[path.rsplit("/", 1)[1]]
        if path == "/orders/order-lines":
            return [self.pols[v] for v in values if v in self.pols]
        if path.startswith("/orders/order-lines/"):
            pol_id = path.rsplit("/", 1)[1]
            return next(p for p in self.pols.values() if p["id"] == pol_id)
        if path == "/orders/composite-orders":
            return [{"id": i, "vendor": self.pos[i]} for i in values if i in self.pos]
        if path in self.store:
            return self.store[path]
        request = httpx.Request("GET", "http://folio.test")
        raise FolioResourceNotFoundError(
            "fake", request=request, response=httpx.Response(404, request=request)
        )

    def folio_post(self, path, payload, **kwargs):
        self.posts.append(path)
        record = {**payload}
        if path == "/invoice/invoices":
            record["folioInvoiceNo"] = "10042"
        self.store[f"{path}/{payload['id']}"] = record
        return record

    def created(self, path):
        return [v for k, v in self.store.items() if k.startswith(path + "/")]


def _line(ref, price=1200.0, **extra):
    return {
        "orderRef": ref,
        "title": "A book",
        "quantity": 1,
        "price": price,
        **extra,
    }


# ---- reading -------------------------------------------------------------------------------


def test_vendor_hint_comes_from_the_filename():
    assert reader.vendor_hint("GANNANDO-9999_5392.pdf") == "GANNANDO-9999-SUL"
    assert reader.vendor_hint("AMAZONCS-SUL_123.pdf") == "AMAZONCS-SUL"
    assert reader.vendor_hint("invoice.pdf") == ""


def test_claude_answer_is_cleaned():
    invoice = reader.clean(
        {
            "vendorName": "Gannando",
            "invoiceNumber": " 5392 ",
            "invoiceDate": "2026-13-40",
            "currency": "jpy",
            "lines": [
                {
                    "orderRef": "409716",
                    "title": "Nihon  no\nrekishi",
                    "quantity": None,
                    "price": 1200,
                },
                {
                    "orderRef": "",
                    "title": "X",
                    "quantity": 2,
                    "price": None,
                },
            ],
            "notes": ["", "Two pages are hard to read."],
        }
    )
    assert invoice["header"] == {
        "invoiceNumber": "5392",
        "invoiceDate": "",
        "currency": "JPY",
        "vendorName": "Gannando",
    }
    assert invoice["lines"][0]["title"] == "Nihon no rekishi"
    assert invoice["lines"][0]["quantity"] == 1
    assert invoice["lines"][1]["quantity"] == 2
    assert invoice["lines"][1]["price"] is None
    assert invoice["notes"] == ["Two pages are hard to read."]


def test_an_unknown_currency_is_left_for_staff():
    data = {
        "vendorName": "",
        "invoiceNumber": "",
        "invoiceDate": "",
        "currency": "RMB",
        "lines": [],
        "notes": [],
    }
    assert reader.clean(data)["header"]["currency"] == ""


def test_a_malformed_answer_is_a_parse_error():
    class Broken:
        def read(self, filename, contents):
            return {"lines": []}, {}

    with pytest.raises(ParseError):
        reader.read_invoice("x.pdf", b"%PDF", reader=Broken())


# ---- matching ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reference,expected",
    [
        ("409716", "409716-1"),
        ("318842-1", "318842-1"),
        (" 409 716 ", "409716-1"),
        ("512983F16", "512983F16-1"),
        ("512983f16-2", "512983F16-2"),
        ("SO/372099F09/2009", ""),
        ("", ""),
    ],
)
def test_po_line_number(reference, expected):
    assert matching.po_line_number(reference) == expected


def test_lines_are_matched_by_po_or_po_line_number():
    folio = FakeFolio()
    lines = [
        _line("409716"),
        _line("318842-1"),
        _line("260074"),
        _line(""),
        _line("245207"),
        _line("SO/123"),
        _line("999", removed=True),
        _line("512983F16"),
    ]
    matching.match_lines(folio, lines, GANNANDO)
    m = [x.get("match") for x in lines]
    assert m[0]["polNumber"] == "409716-1" and not m[0]["problem"]
    assert m[0]["funds"] == ["EASTASIA-SUL"] and m[0]["title"] == "Nihon no rekishi"
    assert not m[1]["problem"] and "already fully paid" in m[1]["warning"]
    assert m[2]["problem"] == "FOLIO has no PO line 260074-1."
    assert "No order number" in m[3]["problem"]
    assert m[4]["problem"] == (
        "PO line 245207-1 is another vendor's order, not GANNANDO-9999-SUL."
    )
    assert "is not a PO number" in m[5]["problem"]
    assert m[6] is None  # removed lines are not looked up
    assert m[7]["polNumber"] == "512983F16-1" and not m[7]["problem"]


def test_the_invoice_is_open_in_its_currency_and_linked_to_the_po_lines():
    folio = FakeFolio()
    lines = [
        _line("409716", price=1200, quantity=2),
        _line("260074", removed=True),
        _line("318842-1", price=800),
    ]
    matching.match_lines(folio, lines, GANNANDO)
    header = {"invoiceNumber": "5392", "invoiceDate": "2026-10-01", "currency": "JPY"}
    invoice = matching.create_invoice(folio, "seed", header, GANNANDO, lines)

    created = folio.created("/invoice/invoices")
    assert len(created) == 1 and created[0]["id"] == invoice["id"]
    assert created[0]["status"] == "Open" and created[0]["currency"] == "JPY"
    assert created[0]["vendorId"] == "v-gan" and created[0]["paymentMethod"] == "EFT"
    assert created[0]["invoiceDate"] == "2026-10-01T00:00:00.000+00:00"
    invoice_lines = folio.created("/invoice/invoice-lines")
    assert [x["poLineId"] for x in invoice_lines] == ["pol-409716-1", "pol-318842-1"]
    assert invoice_lines[0]["subTotal"] == 2400 and invoice_lines[0]["quantity"] == 2
    assert invoice_lines[0]["fundDistributions"][0]["encumbrance"] == "enc-409716-1"
    assert all(x["invoiceId"] == invoice["id"] for x in invoice_lines)

    # Running it again for the same review creates nothing more
    before = len(folio.posts)
    matching.create_invoice(folio, "seed", header, GANNANDO, lines)
    assert len(folio.posts) == before


# ---- the screens ---------------------------------------------------------------------------


@pytest.fixture
def folio(monkeypatch):
    fake = FakeFolio()
    monkeypatch.setattr(f"{MODULE}.folio_client", lambda: fake)
    monkeypatch.setattr(f"{MODULE}.Variable.get", lambda *a, **k: "https://folio.test")
    return fake


@pytest.fixture
def claude(monkeypatch):
    invoice = {
        "header": {
            "invoiceNumber": "5392",
            "invoiceDate": "2026-10-01",
            "currency": "JPY",
            "vendorName": "Gannando",
        },
        "lines": [_line("409716"), _line("260074")],
        "notes": [],
    }
    monkeypatch.setattr(f"{MODULE}.read_invoice", lambda *a, **k: (invoice, {}))
    return invoice


def _state(html):
    value = re.search(r'name="state" value="([^"]*)"', html).group(1)
    return json.loads(
        value.replace("&#34;", '"')
        .replace("&quot;", '"')
        .replace("&amp;", "&")
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )


def _upload():
    return client.post(
        "/read",
        files={
            "upload_file": ("GANNANDO-9999_5392.pdf", b"%PDF-1.4", "application/pdf")
        },
        data={"reader": "claude"},
    )


def test_upload_page(authenticated):
    response = client.get("/")
    assert response.status_code == 200
    assert "Invoice Loader" in response.text


def test_only_pdfs_are_read(authenticated, folio, claude):
    response = client.post(
        "/read",
        files={"upload_file": ("x.xlsx", b"PK", "application/octet-stream")},
        data={"reader": "claude"},
    )
    assert "The invoice must be a PDF." in response.text


def test_review_flags_the_unmatched_line_and_blocks_creating(
    authenticated, folio, claude
):
    response = _upload()
    assert response.status_code == 200
    assert 'value="GANNANDO-9999-SUL"' in response.text
    assert "1 of 2 line(s) matched" in response.text
    assert "FOLIO has no PO line 260074-1." in response.text
    assert re.search(r'value="create" class="btn" disabled', response.text)


def test_staff_fix_a_line_then_create_the_invoice(authenticated, folio, claude):
    state = _state(_upload().text)
    form = {
        "state": json.dumps(state),
        "vendorCode": "GANNANDO-9999-SUL",
        "invoiceNumber": "5392",
        "invoiceDate": "2026-10-01",
        "currency": "JPY",
        "orderRef_0": "409716",
        "price_0": "1200",
        "orderRef_1": "318842-1",
        "price_1": "800",
    }

    checked = client.post("/review", data={**form, "action": "check"})
    assert "2 of 2 line(s) matched" in checked.text
    assert "already fully paid" in checked.text  # a warning, not a problem
    assert not re.search(r'value="create" class="btn" disabled', checked.text)

    created = client.post(
        "/review",
        data={**form, "state": json.dumps(_state(checked.text)), "action": "create"},
    )
    assert "FOLIO invoice 10042" in created.text
    assert "https://folio.test/invoice/view/" in created.text
    assert len(folio.created("/invoice/invoice-lines")) == 2


def test_staff_remove_a_line(authenticated, folio, claude):
    state = _state(_upload().text)
    response = client.post(
        "/review", data={"state": json.dumps(state), "action": "remove_1"}
    )
    assert "1 of 1 line(s) matched" in response.text
    assert "1 line(s) removed" in response.text
    assert (
        "260074-1"
        not in response.text.split("1 line(s) removed")[0].split("<tbody>")[1]
    )

    created = client.post(
        "/review", data={"state": json.dumps(_state(response.text)), "action": "create"}
    )
    assert "with 1 line(s)" in created.text


def test_creating_is_refused_while_a_line_has_a_problem(authenticated, folio, claude):
    state = _state(_upload().text)
    response = client.post(
        "/review", data={"state": json.dumps(state), "action": "create"}
    )
    assert "Before the invoice can be created" in response.text
    assert folio.posts == []


def test_an_unknown_vendor_is_flagged(authenticated, folio, claude):
    state = _state(_upload().text)
    response = client.post(
        "/review",
        data={
            "state": json.dumps(state),
            "vendorCode": "nobody-sul",
            "action": "check",
        },
    )
    assert "FOLIO has no vendor with the code NOBODY-SUL." in response.text


def test_a_lost_review_asks_for_the_upload_again(authenticated, folio):
    response = client.post("/review", data={"state": "not json", "action": "create"})
    assert "Please upload the invoice again." in response.text


def test_a_vendor_reader_reads_the_pdf_without_claude(
    authenticated, folio, monkeypatch
):
    def claude(*args, **kwargs):
        raise AssertionError("Claude was asked")

    monkeypatch.setattr(f"{MODULE}.read_invoice", claude)
    monkeypatch.setattr(
        f"{MODULE}.readers.pdf_lines",
        lambda contents: [
            "   1 5/20/26 409716-1 Carmelina                1 $16.95  $16.95  9.750%"
        ],
    )
    response = client.post(
        "/read",
        files={"upload_file": ("AMAZONCS_13R1.pdf", b"%PDF-1.4", "application/pdf")},
        data={"reader": "AMAZONCS-SUL"},
    )
    assert 'value="AMAZONCS-SUL"' in response.text
    assert "1 of 1 line(s) matched" in response.text
    assert "USD 16.95" in response.text


def test_a_scan_asks_for_claude(authenticated, folio, monkeypatch):
    monkeypatch.setattr(f"{MODULE}.readers.pdf_lines", lambda contents: [])
    response = client.post(
        "/read",
        files={"upload_file": ("JAPAN_1.pdf", b"%PDF-1.4", "application/pdf")},
        data={"reader": "JAPAN-SUL"},
    )
    assert "probably a scan" in response.text


def test_the_upload_page_offers_each_vendor_reader_and_claude(authenticated):
    response = client.get("/")
    for code in readers.READERS:
        assert f'value="{code}"' in response.text
    assert 'value="claude"' in response.text


def test_the_background_image_and_colors(authenticated):
    image = client.get("/background.jpg")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    page = client.get("/").text
    assert 'url("background.jpg")' in page
    assert "--accent: #0014a8" in page


def test_staff_choose_another_fund_for_a_line(authenticated, folio, claude):
    state = _state(_upload().text)
    page = client.post(
        "/review", data={"state": json.dumps(state), "action": "remove_1"}
    )
    assert "PO line: EASTASIA-SUL" in page.text and ">KOREA-SUL</option>" in page.text

    state = _state(page.text)
    created = client.post(
        "/review",
        data={"state": json.dumps(state), "fund_0": "KOREA-SUL", "action": "create"},
    )
    assert "KOREA-SUL" in created.text
    (line,) = folio.created("/invoice/invoice-lines")
    assert line["fundDistributions"] == [
        {
            "code": "KOREA-SUL",
            "fundId": "fund-2",
            "distributionType": "percentage",
            "value": 100,
        }
    ]


def test_an_inactive_fund_blocks_creating(authenticated, folio, claude):
    state = _state(_upload().text)
    state["lines"][0]["fundCode"] = "GONE-SUL"
    response = client.post(
        "/review", data={"state": json.dumps(state), "action": "remove_1"}
    )
    assert "FOLIO has no active fund GONE-SUL." in response.text
