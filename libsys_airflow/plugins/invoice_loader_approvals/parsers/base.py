"""
Building blocks shared by every invoice parser.

A parser reads an uploaded file and returns a ParseResult. Everything after that (the
review screens, loading into FOLIO) only ever sees the ParseResult, so a new
vendor parser never has to touch anything else. See parsers/README.md.
"""

import io
import re
from dataclasses import dataclass, field, replace

from openpyxl import load_workbook

DEFAULT_CURRENCY = "USD"


class ParseError(Exception):
    """
    The message is shown to the user as-is, so make it say what to do next.
    `debug` (optional dict) is saved beside the draft for whoever debugs it later.
    """

    def __init__(self, message: str, debug: dict | None = None):
        super().__init__(message)
        self.debug = debug


@dataclass
class ParseResult:
    parser: str  # the parser's name, saved in the draft
    invoice: dict  # header fields: see new_header()
    lines: list[dict]  # book lines: see make_line()
    charges: list[dict] = field(default_factory=list)  # shipping etc: see make_charge()
    warnings: list[str] = field(default_factory=list)  # shown on the review screen
    vendor_name: str = ""  # as printed on the invoice, shown as a hint
    printed_subtotal: float | None = (
        None  # the invoice's own subtotal of its book lines
    )
    meta: dict = field(
        default_factory=dict
    )  # small facts kept in the draft (model, tokens)
    debug: dict | None = None  # large facts, saved to <draft id>.parse.json
    # A file holding several invoices: one result per invoice, each its own draft.
    # Empty for a file with one invoice. Made by split_by_invoice.
    parts: list["ParseResult"] = field(default_factory=list)


class Parser:
    """
    Base class for parsers. Copy parsers/_template.py to start a new one.

    name       short id, no spaces. Saved in the draft.
    label      what staff see on the upload page. For a vendor parser, the vendor's name
               ("Kenny's"); the page adds the file type.
    file_type  ".xlsx" or ".pdf": the only kind of file it reads. A file of another type
               is refused with a message saying which reader to choose instead.
    filename_prefixes  (vendor parsers) file names that look like this vendor's, such as
               ("KENNYS",). When staff choose another reader for such a file, the review
               screen suggests this one. Compared without regard to case.
    """

    name = ""
    label = ""
    file_type = ""
    filename_prefixes: tuple[str, ...] = ()

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        """Read the file. Raise ParseError (with a helpful message) if you cannot."""
        raise NotImplementedError


# ---- the shapes every parser must produce ------------------------------------------


def new_header(**overrides) -> dict:
    """
    Invoice header. Leave a field blank when the invoice does not say. The user fills in
    what is missing on the review screen. vendorCode is the FOLIO organization code, which invoices
    never print, so parsers normally leave it blank.
    """
    header = {
        "vendorInvoiceNo": "",
        "invoiceDate": "",  # YYYY-MM-DD
        "currency": DEFAULT_CURRENCY,
        "vendorCode": "",
        "fundCode": "",
        "selector": "",
    }
    header.update(overrides)
    return header


def make_line(
    isbn="",
    title="",
    author="",
    publisher="",
    quantity=1,
    price=None,
    **extra,
) -> dict:
    """
    One book. price is the price of ONE copy. Optional extras that other code understands:
      lineTotal  the amount the invoice prints for the whole line, used for a cross-check
      warning    something the parser noticed, shown beside the line
    """
    return {
        "isbn": isbn,
        "title": title,
        "author": author,
        "publisher": publisher,
        "quantity": quantity,
        "price": price,
        **extra,
    }


def make_charge(description: str, amount: float, **extra) -> dict:
    """
    A charge with no order behind it: shipping, postage, bank fees. Becomes an invoice
    line with no PO line. A "fundCode" extra overrides the default charges fund.
    """
    return {"description": description, "amount": amount, **extra}


# ---- small cell/value helpers ------------------------------------------------------


# Spaces that look like a normal space but would be sent to FOLIO as different characters.
_ODD_SPACES = str.maketrans({"\xa0": " ", "\u2007": " ", "\u202f": " "})

# What vendors type in a cell that has no value. Compared lowercased.
NOT_AVAILABLE = {"n/a", "n.a.", "na", "-", "--"}


def text(value) -> str:
    """The cell as clean text. Non-breaking spaces become normal spaces."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # ISBNs stored as numbers: 9.786e12 -> 9786258713626
    return str(value).translate(_ODD_SPACES).strip()


def optional_text(value) -> str:
    """Like text(), but "n/a" and similar placeholders become "" (nothing to send)."""
    value = text(value)
    return "" if value.lower() in NOT_AVAILABLE else value


def number(value) -> float | None:
    """'$1,234.50' and 12.5 both work. Anything else is None."""
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def split_by_invoice(result: ParseResult) -> list[ParseResult]:
    """
    For a file with several invoices: the parser puts "invoiceNo" on every line (and may
    put "invoiceDate" and "invoiceNote", a reminder for that invoice's review screen).
    Returns one result per invoice number, in the order the file has them. A file whose
    lines have no "invoiceNo" comes back as it is.
    """
    if not any("invoiceNo" in line for line in result.lines):
        return [result]
    groups: dict[str, list[dict]] = {}
    dates: dict[str, str] = {}
    notes: dict[str, str] = {}
    for line in result.lines:
        number = line.pop("invoiceNo", "")
        date, note = line.pop("invoiceDate", ""), line.pop("invoiceNote", "")
        groups.setdefault(number, []).append(line)
        dates.setdefault(number, date)
        notes.setdefault(number, note)
    if len(groups) == 1:
        (number,) = groups
        result.invoice = {**result.invoice, "vendorInvoiceNo": number}
        result.warnings = [*result.warnings, *filter(None, [notes[number]])]
        return [result]
    return [
        replace(
            result,
            invoice={
                **result.invoice,
                "vendorInvoiceNo": number,
                "invoiceDate": dates[number] or result.invoice["invoiceDate"],
            },
            lines=lines,
            warnings=[*result.warnings, *filter(None, [notes[number]])],
            charges=[],  # a charge cannot be told apart by invoice
            printed_subtotal=None,
            debug=result.debug if first else None,
        )
        for first, (number, lines) in zip(
            [True] + [False] * len(groups), groups.items()
        )
    ]


_INITIAL = re.compile(r"^[A-Za-z](?:\.[A-Za-z])*\.?$")  # 'T', 'T.', 'J.K', 'E.O.'


def surname_first(name: str) -> str:
    """
    'Antonia T. Simbine' -> 'Simbine, Antonia T.'. Vendors mostly write the given name
    first, but some cells are already surname first and end with an initial
    ('Geri Tor G' -> 'Geri, Tor G'). A name with a comma, or of one word, stays as is.
    """
    words = name.split()
    if "," in name or len(words) < 2:
        return name
    if _INITIAL.match(words[-1]):
        return f"{words[0]}, {' '.join(words[1:])}"
    return f"{words[-1]}, {' '.join(words[:-1])}"


def page_count(value) -> str:
    """'168 (nečísl.)', '504 s.', '230 pp.' -> the leading number; else as written."""
    value = optional_text(value)
    match = re.match(r"\s*(\d+)", value)
    return match.group(1) if match else value


# ---- reading a spreadsheet, for every .xlsx reader -----------------------------------

HEADER_SCAN_ROWS = 30  # a header row is somewhere in the first rows of a sheet


def read_sheets(filename: str, contents: bytes) -> list[list[tuple]]:
    """Every sheet's rows (cell values). A file that is not a workbook is a ParseError."""
    try:
        workbook = load_workbook(io.BytesIO(contents), data_only=True, read_only=True)
        return [
            list(sheet.iter_rows(values_only=True)) for sheet in workbook.worksheets
        ]
    except (
        Exception
    ) as error:  # openpyxl raises many types for files that are not workbooks
        raise ParseError(
            f"Could not read {filename} as an Excel file: {error}"
        ) from error


def find_header(sheets: list[list[tuple]], read_header):
    """
    The first row, in the first HEADER_SCAN_ROWS rows of each sheet in turn, that
    read_header(row) accepts (returns something other than None):
    (rows above it, rows below it, what read_header returned). None when there is none.
    """
    for rows in sheets:
        for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
            found = read_header(row)
            if found is not None:
                return rows[:index], rows[index + 1 :], found
    return None


def cell(row, index):
    """The value in that column, or None when the row is shorter or there is no column."""
    return row[index] if index is not None and index < len(row) else None
