"""
Hogarth's spreadsheet, as Hogarth sends it: one sheet that can hold several invoices,
with an "Invoice number" on every row. Each invoice becomes its own draft
(base.split_by_invoice).

    ISBN, ISBN                              the first filled one is used
    Personal name (Surname, Given name)     the first author (see first_author()); a corporate
    Corporate name                          name is left out
    Title, Publisher, Pages, Language
    Place of publication (city, country)    "Abuja(Nigeria)" -> "Abuja"
    Publication year
    Price in USD                            one copy
    Invoice number, Invoice date

The invoice date is never filled in. Hogarth writes dates day first, and Excel can store
"07/04/2025" (7 April) as 4 July. The review screen says which date it probably is, and
staff enter it from the PDF invoice.
"""

import datetime
import re

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    Parser,
    ParseResult,
    cell,
    find_header,
    make_line,
    new_header,
    number,
    optional_text,
    read_sheets,
    surname_first,
    text,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.languages import (
    language_codes,
)


# Hogarth's header (lowercased) -> our field. "ISBN" is handled apart: it appears twice.
COLUMNS = {
    "title": "title",
    "price in usd": "price",
    "invoice number": "invoiceNo",
    "invoice date": "invoiceDate",
    "personal name (surname, given name)": "author",
    "corporate name": "corporate",
    "publisher": "publisher",
    "place of publication (city, country)": "place",
    "publication year": "year",
    "pages": "pages",
    "language": "language",
}
REQUIRED = {"title", "price", "invoiceNo"}


def _header(row) -> tuple[dict[str, int], list[int]] | None:
    """(column index per field, ISBN column indexes), or None if this is not the header."""
    names = [text(cell).lower() for cell in row]
    columns = {COLUMNS[n]: i for i, n in enumerate(names) if n in COLUMNS}
    if not REQUIRED <= columns.keys():
        return None
    return columns, [i for i, n in enumerate(names) if n == "isbn"]


def _place(value) -> str:
    """'Abuja(Nigeria)' -> 'Abuja'; '(Nigeria)' alone -> ''."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", optional_text(value)).strip()


def probable_date(value) -> str:
    """
    The date Excel stored, with day and month swapped back (Excel read Hogarth's
    day-first date month first), as YYYY-MM-DD. '' when the cell is not a date.
    """
    if not isinstance(value, datetime.date):
        return ""
    try:
        return value.replace(month=value.day, day=value.month).strftime("%Y-%m-%d")
    except ValueError:  # the day is over 12, so Excel cannot have swapped it
        return value.strftime("%Y-%m-%d")


# "(Eds)", "(Ed.)", "et al", and Hogarth's "Eth al": not part of anyone's name
_EDITORS = re.compile(r"\(\s*eds?\.?\s*\)|\b(?:et|eth)\.?\s+al\b\.?", re.IGNORECASE)


def first_author(person, corporate=None) -> str:
    """
    Hogarth's "Personal name" cell -> its first author, surname first. Only the first
    is kept when the cell names several.

      'Antonia T. Simbine & Louis N. Chete' -> 'Simbine, Antonia T.'

    The first name is what comes before the first '&' or 'and', and before the first
    comma if that is a whole name of two or more words ('Usman A Tar, Samuel' ->
    'Tar, Usman A'; in 'Godwin,O. Odeh' the comma is not between names, so it is kept
    as written). Editor markers are removed. A corporate name (the cell repeats
    Corporate name) is left out.
    """
    value = " ".join(optional_text(person).split())
    if not value or value == " ".join(optional_text(corporate).split()):
        return ""
    value = re.sub(r"-\s+", "-", _EDITORS.sub("", value))  # 'Dan- Azumi' -> 'Dan-Azumi'
    value = re.sub(r"(?<=\b[A-Za-z])\.(?=[A-Za-z]{2})", ". ", value)  # 'O.Fagbemi'
    first = re.split(r"\s*&\s*|\s+and\s+", value, flags=re.IGNORECASE)[0].strip(" ,;")
    before_comma = first.split(",")[0].strip()
    return surname_first(before_comma if len(before_comma.split()) >= 2 else first)


class HogarthXlsx(Parser):
    name = "hogarth-xlsx"
    label = "Hogarth"
    file_type = ".xlsx"
    filename_prefixes = ("HOGARTH",)

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        found = find_header(read_sheets(filename, contents), _header)
        if found is None:
            raise ParseError(
                "This is not Hogarth's layout: the first sheet needs Title, "
                "“Price in USD” and “Invoice number” columns. "
                "Choose another reader, or ask a developer to update the Hogarth reader."
            )
        _, rows, (columns, isbn_columns) = found

        lines = []
        for row in rows:

            def get(field, row=row):
                return cell(row, columns.get(field))

            title, invoice_no = text(get("title")), text(get("invoiceNo"))
            if not title and not invoice_no:
                continue  # blank row
            isbns = [optional_text(cell(row, i)) for i in isbn_columns]
            codes, unknown = language_codes(optional_text(get("language")))
            date = probable_date(get("invoiceDate"))
            lines.append(
                make_line(
                    isbn=next((x for x in isbns if x), ""),
                    title=title,
                    author=first_author(get("author"), get("corporate")),
                    publisher=optional_text(get("publisher")),
                    price=number(get("price")),
                    place=_place(get("place")),
                    year=optional_text(get("year")),
                    pages=optional_text(get("pages")),
                    languages=codes,
                    languagesUnknown=unknown,
                    invoiceNo=invoice_no,
                    invoiceNote=f"Invoice {invoice_no}: enter the invoice date from the "
                    "PDF"
                    + (f" (the spreadsheet's is probably {date})." if date else "."),
                )
            )
        if not lines:
            raise ParseError("Found Hogarth's header row, but no books under it.")
        return ParseResult(
            parser=self.name,
            invoice=new_header(currency="USD"),
            lines=lines,
            vendor_name="Hogarth",
        )
