import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.oissa_xlsx import (
    OissaXlsx,
    split_citation,
)
from libsys_airflow.plugins.invoice_loader_approvals.payloads import pages_as_sent


def _xlsx(*books):
    wb = Workbook()
    ws = wb.active
    ws.append([])
    ws.append([None, "TO:", "FROM:"])
    ws.append([None, "Serials Dept.", "Olga Issaievitch"])
    ws.append([None, " Invoice  4861, September, 2026"])
    for n, (citation, price) in enumerate(books, 1):
        ws.append([n, citation, price])
    ws.append([])
    ws.append([None, "SUBTOTAL:", sum(p for _, p in books)])
    ws.append([None, "POSTAGE:", 205])
    ws.append([None, "TOTAL:", sum(p for _, p in books) + 205, "USD"])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


SAMPLE = _xlsx(
    (
        "Chekh A. Pisnia vidkrytoho shliakhu. -Chernivtsi: Merydian Chernovits, 2024. "
        "- 504 s.",
        74,
    ),
    ("Perestupy. / Antolohiia suchasnoї prozy. -Kyїv: Pabulum, 2024. - 268 s.", 43),
    ("No usual shape at all", 10),
)


def test_reads_the_invoice_number_and_leaves_the_date_to_staff():
    result = OissaXlsx().parse("OISSA_ST_4861.xlsx", SAMPLE)
    assert result.invoice["vendorInvoiceNo"] == "4861"
    assert result.invoice["invoiceDate"] == ""
    assert result.warnings[0] == (
        "Invoice 4861 is dated only “September, 2026”: enter the invoice date."
    )


def test_reads_the_subtotal_and_postage():
    result = OissaXlsx().parse("OISSA.xlsx", SAMPLE)
    assert result.printed_subtotal == 127.0
    assert result.charges == [{"description": "Postage", "amount": 205.0}]
    assert [x["price"] for x in result.lines] == [74.0, 43.0, 10.0]


def test_an_anthology_has_no_author():
    second = OissaXlsx().parse("OISSA.xlsx", SAMPLE).lines[1]
    assert second["author"] == "" and second["title"] == "Perestupy"


def test_a_citation_it_cannot_split_is_kept_whole_with_a_warning():
    result = OissaXlsx().parse("OISSA.xlsx", SAMPLE)
    third = result.lines[2]
    assert third["title"] == "No usual shape at all" and third["author"] == ""
    assert any(
        w.startswith("Line 3: the citation could not be split") for w in result.warnings
    )


@pytest.mark.parametrize(
    "citation, expected",
    [
        (
            "Chekh A. Pisnia vidkrytoho shliakhu. -Chernivtsi: Merydian Chernovits, "
            "2024. - 504 s.",
            (
                "Chekh, A.",
                "Pisnia vidkrytoho shliakhu",
                "Chernivtsi",
                "Merydian Chernovits",
                "2024",
                "504",
            ),
        ),
        # the description after " / " is removed
        (
            "Romaniv M. Rizdvo na Pokutti. / Tradytsiĭni zymovi zvychaї ta obriady. "
            "-L'viv: Lokal'na istoriia, 2025. - 272 s., il.",
            (
                "Romaniv, M.",
                "Rizdvo na Pokutti",
                "L'viv",
                "Lokal'na istoriia",
                "2025",
                "272",
            ),
        ),
        # only the first author; OISSA's two apostrophes become a double quote
        (
            "Hadz P.I., Masliĭ M.M. ''Chervonu troiandu'' daruiu ia vam. / Do "
            "100-richchia. -Chernivtsi: VD Bukrek, 2024. - 400 s., il.",
            (
                "Hadz, P.I.",
                '"Chervonu troiandu" daruiu ia vam',
                "Chernivtsi",
                "VD Bukrek",
                "2024",
                "400",
            ),
        ),
        (
            "Kovaliv IU. Istoriia. -Kyїv: VTs Akademiia, 2025. - 600 s.",
            ("Kovaliv, IU.", "Istoriia", "Kyїv", "VTs Akademiia", "2025", "600"),
        ),
        # " - " inside a title is not the place
        (
            "Tkach V.I. Chernivtsi - tse tekst. -Chernivtsi: Bukrek, 2025. - 528 s.",
            (
                "Tkach, V.I.",
                "Chernivtsi - tse tekst",
                "Chernivtsi",
                "Bukrek",
                "2025",
                "528",
            ),
        ),
        # compiled: no author, and the compiler is not part of the title
        (
            "Zhinky na viĭni: 2. : Uporiad. Kh.Parubiĭ ta I.Berliand. -Kyїv: Dukh i "
            "Litera, 2025. - 272 s.",
            ("", "Zhinky na viĭni: 2", "Kyїv", "Dukh i Litera", "2025", "272"),
        ),
        (
            "Kytsia O. Neskoreni. : Iliustrator V.Rebrov. / Poeziia i proza. Knyha 1. "
            "-Zhytomyr: Vydavnytstvr ''NOVOhrad'', 2023. - 372 s.",
            (
                "Kytsia, O.",
                "Neskoreni",
                "Zhytomyr",
                'Vydavnytstvr "NOVOhrad"',
                "2023",
                "372",
            ),
        ),
    ],
)
def test_split_citation(citation, expected):
    parts = split_citation(citation)
    assert (
        tuple(
            parts[k] for k in ("author", "title", "place", "publisher", "year", "pages")
        )
        == expected
    )


def test_pages_are_sent_as_a_number_of_pages_and_no_language_is_set():
    first = OissaXlsx().parse("OISSA.xlsx", SAMPLE).lines[0]
    assert pages_as_sent(first["pages"]) == "504 pages"
    assert "languages" not in first and first["isbn"] == ""


def test_another_layout_is_refused_with_a_reason():
    wb = Workbook()
    wb.active.append(["Title", "Price"])
    buffer = io.BytesIO()
    wb.save(buffer)
    parser = OissaXlsx()
    with pytest.raises(ParseError, match="This is not OISSA's layout"):
        parser.parse("OISSA.xlsx", buffer.getvalue())


def test_is_offered_as_a_vendor_reader():
    result = parse_invoice("OISSA_ST_4861.xlsx", SAMPLE, parser="oissa-xlsx")
    assert result.parser == "oissa-xlsx" and len(result.lines) == 3
