import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.reprag_xlsx import (
    RepragXlsx,
    first_author,
    invoice_number,
)
from libsys_airflow.plugins.invoice_loader_approvals.payloads import pages_as_sent

HEADER = [
    "#",
    "INVOICE # 02/2024 (7315)",
    "USD",
    "After discount",
    None,
    "Title",
    "Author",
    "Place",
    "Date",
    "Publisher",
    " ISBN",
    "Pages",
]


def _book(n, title, author, usd, after, isbn, pages):
    return [
        n,
        f"{author}: {title}",
        usd,
        after,
        None,
        title,
        author,
        "Praha",
        2023,
        "Argo",
        isbn,
        pages,
    ]


def _xlsx():
    wb = Workbook()
    ws = wb.active
    ws.append(["REGULA PRAGENSIS z.s."])
    ws.append([None, "Approval Plan"])
    ws.append(HEADER)
    ws.append(
        _book(
            1,
            "Posvícení a hody ",
            "Večerková, Eva",
            27.9,
            25.1,
            "978-80-7601-900-3",
            287,
        )
    )
    ws.append(
        _book(
            2,
            "Rváčov, díl 2",
            "Fischer, Richard (ilustrace); Baban, Džian",
            48.9,
            44,
            "978-80-257-4318-8",
            "168 (nečísl.)",
        )
    )
    ws.append(
        _book(
            3,
            "Těsný domov",
            "Kreibich, Karel; Ed. Jakub Vrba",
            40.5,
            36.5,
            "978-80-7422-913-8; 978-80-88304-89-0",
            485,
        )
    )
    ws.append([None, "Subtotal:", 117.3, 105.60000000000001])
    ws.append([None, "Discount 10 %:", -11.7])
    ws.append([None, "Postage:", 60, 60])
    ws.append([None, "Total: ", 165.6, 165.6])
    ws.append([None, "In Prague, January 8, 2024"])
    ws.append([None, "Richard Borovský", "of books: 3"])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


SAMPLE = _xlsx()


def test_reads_the_invoice_number_date_and_subtotal():
    result = RepragXlsx().parse("REPRAG_220247315.xlsx", SAMPLE)
    assert result.invoice["vendorInvoiceNo"] == "220247315"  # as staff enter it
    assert result.invoice["invoiceDate"] == "2024-01-08"
    assert result.printed_subtotal == 105.6
    assert result.charges == [{"description": "Postage", "amount": 60.0}]
    assert len(result.lines) == 3  # nothing read from the totals or the signature


def test_the_price_is_the_one_after_discount():
    lines = RepragXlsx().parse("REPRAG.xlsx", SAMPLE).lines
    assert [x["price"] for x in lines] == [25.1, 44.0, 36.5]


def test_reads_each_book():
    first, second, third = RepragXlsx().parse("REPRAG.xlsx", SAMPLE).lines
    assert first["title"] == "Posvícení a hody"  # the clean Title column, trimmed
    assert (first["place"], first["year"], first["publisher"]) == (
        "Praha",
        "2023",
        "Argo",
    )
    assert first["isbn"] == "978-80-7601-900-3"
    assert third["isbn"] == "978-80-7422-913-8"  # the first of two
    assert "languages" not in first  # Reprag lists no language


def test_pages_with_a_note_are_sent_as_a_number_of_pages():
    second = RepragXlsx().parse("REPRAG.xlsx", SAMPLE).lines[1]
    assert second["pages"] == "168"
    assert pages_as_sent(second["pages"]) == "168 pages"


@pytest.mark.parametrize(
    "cell, author",
    [
        ("Večerková, Eva", "Večerková, Eva"),  # already surname first
        ("Bambušek Krejzková, Zuzana", "Bambušek Krejzková, Zuzana"),
        ("Fischer, Richard (ilustrace); Baban, Džian (scénář)", "Fischer, Richard"),
        ("Kreibich, Karel; Ed. Jakub Vrba", "Kreibich, Karel"),
        ("Sozanský, Jiří a kol.", "Sozanský, Jiří"),
        # editors are written given name first: marker removed, name turned around
        ("Ed. Veronika Vejvodová", "Vejvodová, Veronika"),
        ("Eds. René Nekuda, Petr Hašek ", "Nekuda, René"),
        ("Eds. Jan Kober, Stanislav Holubec", "Kober, Jan"),
        ("", ""),
        (None, ""),
    ],
)
def test_the_first_author_surname_first(cell, author):
    assert first_author(cell) == author


@pytest.mark.parametrize(
    "cell, number",
    [
        ("INVOICE # 02/2024 (7315)", "220247315"),
        ("INVOICE # 11/2025 (4120)", "1120254120"),
        ("INVOICE # 4101", "4101"),  # another form: kept as printed
    ],
)
def test_invoice_number(cell, number):
    assert invoice_number(cell) == number


def test_another_layout_is_refused_with_a_reason():
    wb = Workbook()
    wb.active.append(["Title", "Price"])
    buffer = io.BytesIO()
    wb.save(buffer)
    with pytest.raises(ParseError, match="This is not Reprag's layout"):
        RepragXlsx().parse("REPRAG.xlsx", buffer.getvalue())


def test_is_offered_as_a_vendor_reader():
    result = parse_invoice("REPRAG_220247315.xlsx", SAMPLE, parser="reprag-xlsx")
    assert result.parser == "reprag-xlsx" and not result.parts
