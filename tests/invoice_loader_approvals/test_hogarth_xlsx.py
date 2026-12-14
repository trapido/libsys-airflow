import datetime
import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.hogarth_xlsx import (
    HogarthXlsx,
    first_author,
    probable_date,
)

HEADER = [
    "Book ID from vendor (Optional)",
    "ISBN",
    "ISBN",
    "Personal name (Surname, Given name)",
    "Corporate name",
    "Editor (Surname, Given name)",
    "Editor (Surname, Given name)",
    "Title",
    "Alternative title",
    "Edition",
    "Place of publication (city, country)",
    "Publisher",
    "Publication year",
    "Pages",
    "Size (cm)",
    "Language",
    "Invoice number",
    "Price in USD",
    "Invoice date",
]
JULY_4 = datetime.datetime(2025, 7, 4)  # how Excel stored Hogarth's "07/04/2025"


def _row(isbn, person, corporate, title, place, invoice, price, isbn2=None):
    return [
        None,
        isbn,
        isbn2,
        person,
        corporate,
        None,
        None,
        title,
        None,
        None,
        place,
        "Grace",
        "2024",
        "230",
        None,
        "English",
        invoice,
        price,
        JULY_4,
    ]


def _xlsx(*rows):
    wb = Workbook()
    wb.active.append(HEADER)
    for row in rows:
        wb.active.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


SAMPLE = _xlsx(
    _row(
        "9789787826317",
        "Tunde D Aina",
        None,
        "Oil is the Culprit",
        "Abuja(Nigeria)",
        "809940",
        40.14,
    ),
    _row(
        None,
        None,
        "Federal Republic of Nigeria",
        "Census",
        "(Nigeria)",
        "809940",
        33.42,
        isbn2="9789944221733",
    ),
    [None] * len(HEADER),
    _row("9786258535112", "Usman A Tar", None, "Air Power", "Ilorin", "809941", 14.8),
)


def test_reads_hogarths_columns():
    lines = HogarthXlsx().parse("HOGARTH.xlsx", SAMPLE).lines
    assert len(lines) == 3  # the blank row is skipped
    first = lines[0]
    assert (first["isbn"], first["title"], first["author"]) == (
        "9789787826317",
        "Oil is the Culprit",
        "Aina, Tunde D",  # surname first, as staff write it
    )
    assert (first["place"], first["year"], first["pages"]) == ("Abuja", "2024", "230")
    assert first["languages"] == ["eng"] and first["price"] == 40.14
    assert first["quantity"] == 1


def test_the_second_isbn_column_is_used_and_a_corporate_name_is_left_out():
    second = HogarthXlsx().parse("HOGARTH.xlsx", SAMPLE).lines[1]
    assert second["isbn"] == "9789944221733"
    assert second["author"] == ""  # a corporate name is left out
    assert second["place"] == ""  # "(Nigeria)" names only the country


def test_each_invoice_becomes_its_own_result_with_its_own_checks():
    result = parse_invoice("HOGARTH.xlsx", SAMPLE, parser="hogarth-xlsx")
    assert [p.invoice["vendorInvoiceNo"] for p in result.parts] == ["809940", "809941"]
    assert [len(p.lines) for p in result.parts] == [2, 1]
    assert all("invoiceNo" not in x for p in result.parts for x in p.lines)
    for part in result.parts:
        assert part.invoice["invoiceDate"] == ""  # never trusted: entered from the PDF
        assert part.invoice["currency"] == "USD"
        assert part.warnings[0].startswith(
            f"Invoice {part.invoice['vendorInvoiceNo']}: enter the invoice date"
        )
        assert "(the spreadsheet's is probably 2025-04-07)." in part.warnings[0]


@pytest.mark.parametrize(
    "cell, date",
    [
        (datetime.datetime(2025, 7, 4), "2025-04-07"),  # Excel swapped day and month
        (datetime.datetime(2025, 7, 20), "2025-07-20"),  # day over 12: not swapped
        ("07/04/2025", ""),  # not an Excel date: staff enter it from the PDF
        (None, ""),
    ],
)
def test_the_invoice_date_is_read_day_first(cell, date):
    assert probable_date(cell) == date


def test_another_layout_is_refused_with_a_reason():
    wb = Workbook()
    wb.active.append(["Title", "Price"])
    buffer = io.BytesIO()
    wb.save(buffer)
    parser = HogarthXlsx()
    with pytest.raises(ParseError, match="This is not Hogarth's layout"):
        parser.parse("HOGARTH.xlsx", buffer.getvalue())


def test_a_hogarth_file_is_refused_by_the_standard_reader():
    with pytest.raises(ParseError):  # "Price in USD" is not "Price"
        parse_invoice("HOGARTH_INVOICES.xlsx", SAMPLE, parser="xlsx-columns")


@pytest.mark.parametrize(
    "cell, expected",
    [
        # several authors: only the first is kept
        ("Antonia T. Simbine & Louis N. Chete", "Simbine, Antonia T."),
        ("A O Alubo & J Barde", "Alubo, A O"),
        (
            "Andrew Asan Ate, David Umoru, Willfred Olley & Wilson Seiyefa Clifford",
            "Ate, Andrew Asan",
        ),
        ("Omotola Deji Afuye and Olaitan Olubiyi", "Afuye, Omotola Deji"),
        ("Josiah Bolarinwa and Charles A, F, Obasa", "Bolarinwa, Josiah"),
        # editor markers are removed
        ("Akanmu G. Adebayo & Olutayo C Adesina (Eds)", "Adebayo, Akanmu G."),
        ("Oba Rahaman Muhammed Kudu Ibrahim(Ed)", "Ibrahim, Oba Rahaman Muhammed Kudu"),
        ("Adejoh Sunday,Bashir Bello,Eth al(Eds)", "Sunday, Adejoh"),
        # already surname first, ending with an initial
        ("Geri Tor G, Gbaeran Felix T", "Geri, Tor G"),
        ("Odo Romanus c,", "Odo, Romanus c"),
        ("Ayantayo J.K, Ayantayo Gloria & Samuel E.O", "Ayantayo, J.K"),
        # spacing Hogarth left out
        ("Lateef O.Fagbemi, Olarewaju Akinsola", "Fagbemi, Lateef O."),
        ("Jake Dan- Azumi", "Dan-Azumi, Jake"),
        # a whole name before the comma is the first author
        ("Bashir Aliyu Umar, Muhammad", "Umar, Bashir Aliyu"),
        ("Usman A Tar, Samuel", "Tar, Usman A"),
        # a comma that is not between names: kept as written for staff
        ("Godwin,O.Odeh,Ejemheare J.Igbodalo", "Godwin,O. Odeh,Ejemheare J. Igbodalo"),
        ("Folashade", "Folashade"),
        ("", ""),
        (None, ""),
    ],
)
def test_the_first_author_is_kept_surname_first(cell, expected):
    assert first_author(cell) == expected


def test_a_corporate_name_is_not_an_author():
    assert first_author("Catholic Diocese of Yola", "Catholic Diocese of Yola") == ""
    assert first_author(None, "Federal Republic of Nigeria") == ""
