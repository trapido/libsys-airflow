import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals import parsers
from libsys_airflow.plugins.invoice_loader_approvals.parsers import (
    ParseError,
    parse_invoice,
    reader_choices,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    Parser,
    ParseResult,
    make_charge,
    make_line,
    new_header,
)

PDF = b"%PDF-1.4 pretend"


def _bali_xlsx() -> bytes:
    wb = Workbook()
    wb.active.append(["Title", "ISBN", "Price"])
    wb.active.append(["A Book", "9781776150717", 12])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


class StubClaude(Parser):
    """Stands in for the Claude reader, so no test talks to the network."""

    name = "claude-pdf"
    label = "PDF invoice, read by Claude"
    file_type = ".pdf"

    def __init__(self):
        self.calls = []

    def parse(self, filename, contents):
        self.calls.append(filename)
        return ParseResult(
            parser=self.name,
            invoice=new_header(),
            lines=[make_line(isbn="9781776150717", title="T", price=1)],
        )


@pytest.fixture
def stub_claude(monkeypatch):
    stub = StubClaude()
    monkeypatch.setattr(parsers, "CLAUDE", stub)
    return stub


# ---- what the upload page does: staff choose the reader -----------------------------


def test_the_chosen_spreadsheet_reader_reads_a_spreadsheet(stub_claude):
    result = parse_invoice("list.xlsx", _bali_xlsx(), parser="xlsx-columns")
    assert result.parser == "xlsx-columns"
    assert stub_claude.calls == []


def test_the_chosen_claude_reader_reads_a_pdf(stub_claude):
    result = parse_invoice("CLARKES.pdf", PDF, parser="claude-pdf")
    assert result.parser == "claude-pdf"
    assert stub_claude.calls == ["CLARKES.pdf"]


def test_a_pdf_given_to_the_spreadsheet_reader_says_what_to_choose(stub_claude):
    with pytest.raises(ParseError) as refused:
        parse_invoice("CLARKES.pdf", PDF, parser="xlsx-columns")
    assert str(refused.value) == (
        "This file is a PDF. Choose \u201cPDF invoice, read by Claude\u201d, or upload "
        "the spreadsheet instead."
    )
    assert stub_claude.calls == []


def test_a_spreadsheet_is_never_sent_to_claude(stub_claude):
    with pytest.raises(ParseError, match="Claude reads PDF invoices only"):
        parse_invoice("list.xlsx", _bali_xlsx(), parser="claude-pdf")
    assert stub_claude.calls == []


def test_other_file_types_are_refused_by_every_reader(stub_claude):
    for reader in ("xlsx-columns", "claude-pdf"):
        with pytest.raises(ParseError, match="This file is a .docx. Upload a"):
            parse_invoice("notes.docx", b"PK...", parser=reader)
    assert stub_claude.calls == []


def test_a_spreadsheet_with_other_headers_says_why_and_lists_the_headers(stub_claude):
    wb = Workbook()
    wb.active.append(["something", "else"])
    buffer = io.BytesIO()
    wb.save(buffer)
    with pytest.raises(ParseError) as refused:
        parse_invoice("kennys.xlsx", buffer.getvalue(), parser="xlsx-columns")
    message = str(refused.value)
    assert message.startswith("This spreadsheet's headers are not recognised.")
    assert "Required: Title, Price." in message
    assert stub_claude.calls == []


def test_an_unknown_reader_is_an_error(stub_claude):
    with pytest.raises(ParseError, match="Unknown reader 'nope'"):
        parse_invoice("x.pdf", PDF, parser="nope")


def test_standard_checks_run_on_every_parse(stub_claude):
    result = parse_invoice("list.xlsx", _bali_xlsx(), parser="xlsx-columns")
    assert result.warnings == []  # the one ISBN is valid

    class Sloppy(StubClaude):
        def parse(self, filename, contents):
            return ParseResult(
                parser="sloppy",
                invoice=new_header(),
                lines=[make_line(isbn="9781776150718", title="T", price=1)],
            )

    parsers.CLAUDE = Sloppy()
    warnings = parse_invoice("x.pdf", PDF, parser="claude-pdf").warnings
    assert any("ISBN is not valid" in w for w in warnings)


def test_the_upload_page_offers_spreadsheet_vendors_and_claude():
    choices = reader_choices()
    assert choices["spreadsheet"] == {
        "name": "xlsx-columns",
        "label": "Spreadsheet with standard columns",
        "fileType": ".xlsx",
    }
    assert choices["vendors"] == [
        {"name": "hogarth-xlsx", "label": "Hogarth (.xlsx)", "fileType": ".xlsx"},
        {"name": "kennys-xlsx", "label": "Kenny's (.xlsx)", "fileType": ".xlsx"},
        {"name": "oissa-xlsx", "label": "OISSA (.xlsx)", "fileType": ".xlsx"},
        {
            "name": "reprag-xlsx",
            "label": "Reprag (.xlsx)",
            "fileType": ".xlsx",
        },
    ]
    assert choices["claude"]["label"] == "PDF invoice, read by Claude"


# ---- the point of the design: adding a vendor is one class and one line ------------


class KennysParser(Parser):
    name = "kennys-xlsx"
    label = "Kenny's"
    file_type = ".xlsx"
    filename_prefixes = ("KENNYS",)

    def parse(self, filename, contents):
        return ParseResult(
            parser=self.name,
            invoice=new_header(vendorInvoiceNo="INV-1067"),
            lines=[make_line(isbn="9781776150717", title="From Kenny's", price=9.99)],
            charges=[make_charge("Shipping", 5.0)],
        )


@pytest.fixture
def kennys(monkeypatch):
    parser = KennysParser()
    monkeypatch.setattr(parsers, "VENDOR_PARSERS", [parser])
    return parser


def test_a_new_vendor_parser_is_offered_with_its_file_type(kennys):
    assert reader_choices()["vendors"] == [
        {"name": "kennys-xlsx", "label": "Kenny's (.xlsx)", "fileType": ".xlsx"}
    ]
    result = parse_invoice("KENNYS_INV-1067.xlsx", b"", parser="kennys-xlsx")
    assert result.parser == "kennys-xlsx" and result.charges[0]["amount"] == 5.0


def test_a_vendor_reader_refuses_the_wrong_file_type(kennys):
    with pytest.raises(ParseError, match="The Kenny's reader reads .xlsx files only"):
        parse_invoice("KENNYS_INV-1067.pdf", PDF, parser="kennys-xlsx")


def test_a_file_named_like_a_vendor_suggests_its_reader(kennys, stub_claude):
    wb = Workbook()
    wb.active.append(["Title", "Price"])
    wb.active.append(["A Book", 12])
    buffer = io.BytesIO()
    wb.save(buffer)
    result = parse_invoice("kennys_inv.xlsx", buffer.getvalue(), parser="xlsx-columns")
    assert result.warnings[0] == (
        "This file's name starts with KENNYS, and Kenny's has its own reader. If this "
        "is a Kenny's file, go back and choose \u201cKenny's (.xlsx)\u201d."
    )
    # no hint when the vendor's reader was chosen, or for another kind of file
    assert not parse_invoice("KENNYS_1.xlsx", b"", parser="kennys-xlsx").warnings
    assert not parse_invoice("KENNYS_1.pdf", PDF, parser="claude-pdf").warnings
