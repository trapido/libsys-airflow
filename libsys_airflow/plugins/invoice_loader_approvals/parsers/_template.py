"""
TEMPLATE for a vendor parser. Copy this file, rename it (for example acme_xlsx.py),
change the class, then register it in parsers/__init__.py. Not imported anywhere as is.

Rules of thumb:
  * Read the sheet with the shared helpers in base.py (read_sheets, find_header, cell),
    so a file that is not a workbook, or has no header row, is reported like all others.
  * parse() should raise ParseError with a message that tells the user what to do.
  * Return a price per COPY. Put shipping and fees in charges, not in lines.
  * Leave header fields blank when the file does not have them.
  * Don't clean ISBN hyphens or authors' capitals: parse_invoice does that for every
    reader. Put several authors in one cell separated by "; ".
Try it on a real file with:
    python -m libsys_airflow.plugins.invoice_loader_approvals.parsers FILE --parser <name>
"""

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

# The vendor's header (lowercased) -> our field
COLUMNS = {"isbn": "isbn", "title": "title", "author": "author", "price": "price"}
REQUIRED = {"title", "price"}


def _read_header(row) -> dict[str, int] | None:
    """The column per field, if this row is the vendor's header."""
    names = [text(value).lower() for value in row]
    columns = {COLUMNS[n]: i for i, n in enumerate(names) if n in COLUMNS}
    return columns if REQUIRED <= columns.keys() else None


class ExampleVendor(Parser):
    name = "example-vendor"
    label = "Example Vendor"  # the vendor's name; the upload page adds " (.xlsx)"
    file_type = ".xlsx"  # or ".pdf": the only kind of file this reads
    filename_prefixes = ("EXAMPLE_",)  # suggests this reader for files named like this

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        found = find_header(read_sheets(filename, contents), _read_header)
        if found is None:
            raise ParseError(
                "This is not Example Vendor's layout: the sheet needs Title and Price "
                "columns. Choose another reader."
            )
        _, rows, columns = found

        def get(row, field):
            return cell(row, columns.get(field))

        lines = [
            make_line(
                isbn=optional_text(get(row, "isbn")),
                title=text(get(row, "title")),
                author=optional_text(get(row, "author")),
                price=number(get(row, "price")),
            )
            for row in rows
            if text(get(row, "title"))
        ]
        if not lines:
            raise ParseError("Found the header row, but no books under it.")
        return ParseResult(
            parser=self.name,
            invoice=new_header(vendorInvoiceNo="", invoiceDate=""),
            lines=lines,
            charges=[make_charge("Shipping", 10.0)],
        )
