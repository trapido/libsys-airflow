"""
Reprag (Regula Pragensis) spreadsheet invoice, as Reprag sends it:

    header row      #, "INVOICE # 02/2024 (7315)", USD, After discount, Title, Author,
                    Place, Date, Publisher, ISBN, Pages
    price           "After discount": what Stanford pays (USD is the list price)
    invoice number  "02/2024 (7315)" -> "220247315", as staff enter it
    invoice date    "In Prague, January 8, 2024" under the books
    under the books "Subtotal:" (the books after discount), "Postage:" (a reminder)

Author: only the first is kept. Reprag writes "Surname, Given"; an editor ("Ed. Veronika
Vejvodová", "Eds. René Nekuda, Petr Hašek") is written given name first, so the marker
is removed and the name turned around. Roles in brackets and "a kol." are removed.
Pages: "168 (nečísl.)" -> "168", sent as "168 pages". No language is read.
"""

import datetime
import re

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    Parser,
    ParseResult,
    cell,
    find_header,
    make_charge,
    make_line,
    new_header,
    number,
    optional_text,
    page_count,
    read_sheets,
    surname_first,
    text,
)


COLUMNS = {
    "after discount": "price",
    "title": "title",
    "author": "author",
    "place": "place",
    "date": "year",
    "publisher": "publisher",
    "isbn": "isbn",
    "pages": "pages",
}
REQUIRED = {"price", "title"}

_EDITOR = re.compile(r"^\s*eds?\.\s*", re.IGNORECASE)  # "Ed. ", "Eds. "
_NOT_A_NAME = re.compile(r"\([^)]*\)|\ba kol\.?", re.IGNORECASE)  # roles, "a kol."


def _read_header(row) -> tuple[dict[str, int], str] | None:
    """(column per field, the header's invoice cell), if this row is Reprag's header."""
    names = [text(value).lower() for value in row]
    columns = {COLUMNS[n]: i for i, n in enumerate(names) if n in COLUMNS}
    if not REQUIRED <= columns.keys():
        return None
    invoice = next((text(c) for c in row if text(c).lower().startswith("invoice")), "")
    return columns, invoice


def invoice_number(cell: str) -> str:
    """'INVOICE # 02/2024 (7315)' -> '220247315' (month without its 0, year, number)."""
    match = re.search(r"(\d{1,2})\s*/\s*(\d{4})\s*\(\s*(\d+)\s*\)", cell)
    if not match:
        return re.sub(r"(?i)^invoice\s*#?\s*", "", cell).strip()
    month, year, serial = match.groups()
    return f"{int(month)}{year}{serial}"


def first_author(value) -> str:
    """'Kreibich, Karel; Ed. Jakub Vrba' -> 'Kreibich, Karel'; 'Ed. Lenka Krátká' -> 'Krátká, Lenka'."""
    first = optional_text(value).split(";")[0]
    first = " ".join(_NOT_A_NAME.sub("", first).split()).strip(" ,")
    if not _EDITOR.match(first):
        return first  # already "Surname, Given"
    names = _EDITOR.sub("", first).split(
        ","
    )  # editors: given name first, comma between
    return surname_first(names[0].strip())


def _date(rows) -> str:
    """'In Prague, January 8, 2024' -> '2024-01-08'."""
    for row in rows:
        for value in row:
            match = re.search(r"\b([A-Z][a-z]+ \d{1,2}, \d{4})", text(value))
            if match:
                try:
                    return datetime.datetime.strptime(
                        match.group(1), "%B %d, %Y"
                    ).strftime("%Y-%m-%d")
                except ValueError:
                    continue
    return ""


class RepragXlsx(Parser):
    name = "reprag-xlsx"
    label = "Reprag"
    file_type = ".xlsx"
    filename_prefixes = ("REPRAG",)

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        found = find_header(read_sheets(filename, contents), _read_header)
        if found is None:
            raise ParseError(
                "This is not Reprag's layout: the sheet needs Title and “After "
                "discount” columns. Choose another reader, or ask a developer to "
                "update the Reprag reader."
            )
        _, rows, (columns, invoice_cell) = found

        def get(row, field):
            return cell(row, columns.get(field))

        lines: list[dict] = []
        charges: list[dict] = []
        subtotal = None
        for row in rows:
            label = " ".join(text(c) for c in row[:2]).lower()
            if "subtotal" in label:
                subtotal = number(get(row, "price"))
            elif "postage" in label:
                charges.append(make_charge("Postage", number(get(row, "price")) or 0.0))
            elif number(row[0] if row else None) is not None and text(
                get(row, "title")
            ):
                price = number(get(row, "price"))
                lines.append(
                    make_line(
                        isbn=optional_text(get(row, "isbn")).split(";")[0].strip(),
                        title=" ".join(text(get(row, "title")).split()),
                        author=first_author(get(row, "author")),
                        publisher=optional_text(get(row, "publisher")),
                        price=round(price, 2) if price is not None else None,
                        place=optional_text(get(row, "place")),
                        year=optional_text(get(row, "year")),
                        pages=page_count(get(row, "pages")),
                    )
                )
        if not lines:
            raise ParseError("Found Reprag's header row, but no books under it.")
        return ParseResult(
            parser=self.name,
            invoice=new_header(
                vendorInvoiceNo=invoice_number(invoice_cell),
                invoiceDate=_date(rows),
                currency="USD",
            ),
            lines=lines,
            charges=charges,
            vendor_name="Regula Pragensis",
            printed_subtotal=round(subtotal, 2) if subtotal is not None else None,
        )
