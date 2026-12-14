"""
Kenny's spreadsheet invoice, as Kenny's sends it:

    top block           "Invoice Date: 29 May 2026" and "Invoice Number: INV-1067"
    ISBN / Author / Publisher   one cell: "9780993172670, Boran, Pat - Orange Crate Books"
    Title               a second line is a note ("Sweeney as a Girl\\nReplacement copy")
    Quantity, Unit Price (USD)
    FUND                "ASHENR" -> the line's fund "ASHENR-SUL"
    LOCATION            "SAL3" / "GREEN STACKS" -> a FOLIO location code (LOCATIONS)
    under the books     "Postage & packaging:" (a reminder) and "Total due (USD):"

The column after LOCATION holds notes ("Note: new edition"); it is ignored. A line at no
charge (a replacement copy) is kept with a warning, so staff decide on the review screen.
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
    read_sheets,
    text,
)

FUND_SUFFIX = "-SUL"  # Kenny's "ASHENR" is FOLIO's "ASHENR-SUL"

# Kenny's LOCATION -> FOLIO location code (looked up in FOLIO before anything is created)
LOCATIONS = {
    "SAL3": "SAL3-STACKS",
    "GREEN STACKS": "GRE-STACKS",
}

COLUMNS = {
    "isbn / author / publisher": "combined",
    "title": "title",
    "quantity": "quantity",
    "unit price (usd)": "price",
    "fund": "fund",
    "location": "location",
}
REQUIRED = {"combined", "title", "price"}


def _read_header(row) -> dict[str, int] | None:
    """The column per field, if this row is Kenny's header."""
    names = [text(value).lower() for value in row]
    columns = {COLUMNS[n]: i for i, n in enumerate(names) if n in COLUMNS}
    return columns if REQUIRED <= columns.keys() else None


def split_combined(value) -> tuple[str, str, str]:
    """'9780993172670, Boran, Pat - Orange Crate Books' -> (isbn, author, publisher)."""
    match = re.match(r"\s*([0-9Xx-]{10,17})\s*,\s*(.*)", text(value), re.S)
    isbn, rest = (match.group(1), match.group(2)) if match else ("", text(value))
    author, _, publisher = rest.rpartition(" - ")
    if not author:  # no " - ": all of it is the author
        author, publisher = publisher, ""
    return isbn, " ".join(author.split()), " ".join(publisher.split())


def _header_facts(rows) -> tuple[str, str]:
    """The invoice number and date (YYYY-MM-DD) from the block above the table."""
    block = "\n".join(text(cell) for row in rows for cell in row)
    number_ = re.search(r"Invoice Number:\s*(\S+)", block)
    date = re.search(r"Invoice Date:\s*(\d{1,2} [A-Za-z]+ \d{4})", block)
    iso = ""
    if date:
        try:
            iso = (
                datetime.datetime.strptime(date.group(1), "%d %B %Y").date().isoformat()
            )
        except ValueError:
            iso = ""
    return (number_.group(1) if number_ else ""), iso


class KennysXlsx(Parser):
    name = "kennys-xlsx"
    label = "Kenny's"
    file_type = ".xlsx"
    filename_prefixes = ("KENNYS", "KENNY'S", "KENNY")

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        found = find_header(read_sheets(filename, contents), _read_header)
        if found is None:
            raise ParseError(
                "This is not Kenny's layout: the sheet needs “ISBN / Author / "
                "Publisher”, Title and “Unit Price (USD)” columns. Choose "
                "another reader, or ask a developer to update the Kenny's reader."
            )
        above, rows, columns = found
        invoice_no, invoice_date = _header_facts(above)

        lines: list[dict] = []
        charges: list[dict] = []
        warnings: list[str] = []
        total_due = None
        for row in rows:
            first = text(cell(row, columns["combined"]))
            label = first.lower()
            if label.startswith("postage"):
                charges.append(
                    make_charge(
                        "Postage & packaging",
                        number(cell(row, columns["price"])) or 0.0,
                    )
                )
                continue
            if label.startswith("total due"):
                total_due = number(cell(row, columns["price"]))
                continue
            if label.startswith("total items") or label.startswith("bank details"):
                break  # the rest of the sheet is totals and bank details
            title_cell = text(cell(row, columns["title"]))
            if not first and not title_cell:
                continue  # blank row
            title, _, note = title_cell.partition("\n")
            isbn, author, publisher = split_combined(first)
            price = number(cell(row, columns["price"]))
            quantity = number(cell(row, columns.get("quantity")))
            fund = optional_text(cell(row, columns.get("fund")))
            where = optional_text(cell(row, columns.get("location")))
            extra = {}
            if where:
                code = LOCATIONS.get(where.upper())
                if code:
                    extra["location"] = code
                else:
                    warnings.append(
                        f"Line {len(lines) + 1}: Kenny's location {where!r} is not one "
                        "this system knows, so the default location is used. Change it "
                        "on the line if needed."
                    )
            if price == 0 or "replacement" in note.lower():
                extra["warning"] = (
                    f"At no charge{f' ({note.strip()})' if note.strip() else ''}. "
                    "Remove the line if it should not be ordered."
                )
            lines.append(
                make_line(
                    isbn=isbn,
                    title=" ".join(title.split()),
                    author=author,
                    publisher=publisher,
                    quantity=int(quantity) if quantity else 1,
                    price=price,
                    fundCode=f"{fund.upper()}{FUND_SUFFIX}" if fund else "",
                    **extra,
                )
            )
        if not lines:
            raise ParseError("Found Kenny's header row, but no books under it.")

        postage = sum(c["amount"] for c in charges)
        return ParseResult(
            parser=self.name,
            invoice=new_header(
                vendorInvoiceNo=invoice_no, invoiceDate=invoice_date, currency="USD"
            ),
            lines=lines,
            charges=charges,
            warnings=warnings,
            vendor_name="Kennys Bookshop",
            # "Total due" includes the postage; the books alone are what the lines add to
            printed_subtotal=(
                round(total_due - postage, 2) if total_due is not None else None
            ),
        )
