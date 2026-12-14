"""
Reads a spreadsheet whose header row has plain columns named Title and Price. ISBN,
Author (or Author(s)), Publisher, Place, Year, Pages, Language and Quantity (or Qty) are
optional; without a Quantity column every line is for one copy. This is the layout of
the BALI lists.
COLUMNS below is the full list; the upload page shows it to staff, so it is the one
place to change.

Place, Year, Pages and Language describe the book for its new instance: folio_load
fills them into instances it creates (see payloads.py). Language names such as
"Turkish, English" become MARC codes: ["tur", "eng"]. Cells reading "n/a" count as empty.

It is deliberately strict. A layout that merely resembles this one is refused instead of
read wrongly, because half-right data is easy to trust:
  * a header that appears twice (Hogarth's two ISBN columns): which one is meant?
  * a column that mentions ISBN without being plainly "ISBN" (Kenny's combined
    "ISBN / Author / Publisher" cell): reading the file would silently drop the ISBNs
  * prices under another name (Reprag's discounted-price columns)
Those vendors need their own parser: see README.md in this folder.
"""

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
    text,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.languages import (
    language_codes,
)

# Every column this parser reads, in the order the upload page shows them:
#   (field, headers staff are told to use, other headers also accepted, required,
#    where the value goes in FOLIO). Headers are compared lowercased.
COLUMNS = (
    (
        "title",
        ("Title",),
        (),
        True,
        "PO line title. FOLIO copies it to a new instance.",
    ),
    ("price", ("Price",), (), True, "Price of one copy."),
    (
        "isbn",
        ("ISBN",),
        (),
        False,
        "PO line product id. Can be left empty.",
    ),
    ("author", ("Author", "Author(s)"), ("authors",), False, "PO line contributor."),
    (
        "publisher",
        ("Publisher",),
        (),
        False,
        "PO line publisher, and a new instance's publication.",
    ),
    (
        "place",
        ("Place",),
        ("location", "place of publication"),  # BALI writes "Location"
        False,
        "New instance: place of publication.",
    ),
    (
        "year",
        ("Year",),
        ("publication year",),
        False,
        "PO line publication date, and a new instance's date of publication.",
    ),
    (
        "pages",
        ("Pages",),
        (),
        False,
        'New instance: physical description, e.g. "476 pages".',
    ),
    (
        "language",
        ("Language",),
        ("languages",),
        False,
        'New instance: languages. Names such as "Turkish, English".',
    ),
    (
        "quantity",
        ("Quantity", "Qty"),
        (),
        False,
        "Copies to order. 1 when there is no such column.",
    ),
)
REQUIRED = {field for field, _, _, required, _ in COLUMNS if required}
_FIELD_FOR_HEADER = {
    name.lower(): field
    for field, shown, also, _, _ in COLUMNS
    for name in (*shown, *also)
}


def column_guide() -> list[dict]:
    """For the upload page: each column as staff should write it."""
    return [
        {"headers": list(shown), "required": required}
        for _, shown, _, required, _ in COLUMNS
    ]


def _expected_headers() -> str:
    def names(required):
        return ", ".join(
            " or ".join(shown) for _, shown, _, r, _ in COLUMNS if r == required
        )

    return f"Required: {names(True)}. Optional: {names(False)}."


def _column_map(header_cells) -> tuple[dict[str, int], str]:
    """
    Maps our field names to column indexes, from the header row's text, and says why
    the row cannot be used ("" when it can).
    """
    columns: dict[str, int] = {}
    repeated: list[str] = []
    unclear_isbn = ""
    for index, value in enumerate(header_cells):
        name = text(value).lower()
        field = _FIELD_FOR_HEADER.get(name)
        if field is None:
            if "isbn" in name:
                unclear_isbn = text(value)
            continue
        if field in columns:
            repeated.append(text(value))
        columns[field] = index
    if not REQUIRED <= columns.keys():
        return columns, "missing"
    if repeated:
        return columns, (
            f"The header {repeated[0]!r} appears more than once, so it is not clear "
            "which column to read."
        )
    if unclear_isbn and "isbn" not in columns:
        return columns, (
            f"The column {unclear_isbn!r} holds ISBNs but is not a plain ISBN column, so "
            "the ISBNs would be lost."
        )
    return columns, ""


# Columns that describe the book for its new instance. Each is added to the line only
# when the spreadsheet has that column.
INSTANCE_COLUMNS = ("place", "year", "pages")


def _cell(row, columns: dict[str, int], field: str):
    return cell(row, columns.get(field))


def _find_header(sheets) -> tuple:
    """(rows below the header, column map), or None; and why a near miss was refused."""
    reasons: list[str] = []

    def read_header(row):
        columns, problem = _column_map(row)
        if problem and problem != "missing":
            reasons.append(problem)  # it has Title and Price, but cannot be read
        return None if problem else columns

    found = find_header(sheets, read_header)
    return (found[1:] if found else None), (reasons[0] if reasons else "")


class XlsxColumns(Parser):
    name = "xlsx-columns"
    label = "Spreadsheet with standard columns"
    file_type = ".xlsx"

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        found, reason = _find_header(read_sheets(filename, contents))
        if found is None:
            raise ParseError(
                "This spreadsheet's headers are not recognised. "
                + (reason + " " if reason else "It needs a Title and a Price column. ")
                + "Rename the headers to the ones listed under \u201cColumn headers this "
                "reader expects\u201d and upload again, or ask a developer to add a "
                f"reader for this vendor (parsers/README.md). {_expected_headers()}"
            )
        rows, columns = found

        lines: list[dict] = []
        unknown_languages: dict[str, list[int]] = {}
        for row in rows:
            isbn = optional_text(_cell(row, columns, "isbn"))
            title = text(_cell(row, columns, "title"))
            if not isbn and not title:
                continue  # blank spacer row
            quantity = number(_cell(row, columns, "quantity"))
            extra: dict[str, str | list[str]] = {
                field: optional_text(_cell(row, columns, field))
                for field in INSTANCE_COLUMNS
                if field in columns
            }
            if "language" in columns:
                codes, unknown = language_codes(
                    optional_text(_cell(row, columns, "language"))
                )
                extra["languages"] = codes
                extra["languagesUnknown"] = unknown
                for name in unknown:
                    unknown_languages.setdefault(name, []).append(len(lines) + 1)
            lines.append(
                make_line(
                    isbn=isbn,
                    title=title,
                    author=optional_text(_cell(row, columns, "author")),
                    publisher=optional_text(_cell(row, columns, "publisher")),
                    quantity=int(quantity) if quantity else 1,
                    price=number(_cell(row, columns, "price")),
                    **extra,
                )
            )
        if not lines:
            raise ParseError("Found the header row, but no invoice lines under it.")

        warnings = [
            f"Line(s) {', '.join(map(str, numbers))}: language {name!r} is not one this "
            "system knows, so it is not added to the new instance. Add it in FOLIO."
            for name, numbers in unknown_languages.items()
        ]
        # This layout has no invoice number, date or charges: the user fills those in.
        return ParseResult(
            parser=self.name, invoice=new_header(), lines=lines, warnings=warnings
        )
