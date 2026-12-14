"""
The readers staff choose between on the upload page, and running the chosen one.

    parse_invoice(filename, contents, parser="xlsx-columns")

Staff always choose how a file is read, so a PDF is never sent to Claude unless someone
chose that. There are three kinds of reader:

  SPREADSHEET     any vendor's .xlsx with the standard column headers (xlsx_columns.py)
  VENDOR_PARSERS  a vendor's own layout (hogarth_xlsx.py, ...)
  CLAUDE          any PDF, read by Claude (claude_pdf.py)

A reader given the wrong kind of file is refused with a message that says which to choose.

Whatever the reader, every result gets the same rules (ISBNs without hyphens, one
person per author name, names with capitals) and the same checks (checks.py).

TO ADD A VENDOR: write a parser (copy _template.py), import it here, and add it to
VENDOR_PARSERS. That is all. See README.md in this folder.
"""

import logging
import pathlib

from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
    isbn_without_hyphens,
    split_authors,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    Parser,
    ParseResult,
    split_by_invoice,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.checks import (
    parse_warnings,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.claude_pdf import ClaudePdf
from libsys_airflow.plugins.invoice_loader_approvals.parsers.hogarth_xlsx import (
    HogarthXlsx,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.kennys_xlsx import (
    KennysXlsx,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.oissa_xlsx import OissaXlsx
from libsys_airflow.plugins.invoice_loader_approvals.parsers.reprag_xlsx import (
    RepragXlsx,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.xlsx_columns import (
    XlsxColumns,
)

logger = logging.getLogger(__name__)

SPREADSHEET: Parser = XlsxColumns()

# A vendor's own layout. Listed on the upload page in this order.
VENDOR_PARSERS: list[Parser] = [
    HogarthXlsx(),
    KennysXlsx(),
    OissaXlsx(),
    RepragXlsx(),
]

CLAUDE: Parser = ClaudePdf()

__all__ = [
    "CLAUDE",
    "ParseError",
    "ParseResult",
    "SPREADSHEET",
    "VENDOR_PARSERS",
    "all_parsers",
    "parse_invoice",
    "reader_choices",
]


def all_parsers() -> list[Parser]:
    return [*VENDOR_PARSERS, SPREADSHEET, CLAUDE]


def reader_choices() -> dict:
    """For the upload page. Vendors show their file type: "Kenny's (.xlsx)"."""

    def choice(parser: Parser, label: str | None = None) -> dict:
        return {
            "name": parser.name,
            "label": label or parser.label,
            "fileType": parser.file_type,
        }

    return {
        "spreadsheet": choice(SPREADSHEET),
        "vendors": [choice(p, f"{p.label} ({p.file_type})") for p in VENDOR_PARSERS],
        "claude": choice(CLAUDE),
    }


def _by_name(name: str) -> Parser:
    for parser in all_parsers():
        if parser.name == name:
            return parser
    raise ParseError(f"Unknown reader {name!r}.")


def _kind(file_type: str) -> str:
    return {".pdf": "a PDF", ".xlsx": "a spreadsheet (.xlsx)"}.get(
        file_type, f"a {file_type or 'file without an extension'}"
    )


def check_file_type(filename: str, parser: Parser) -> None:
    """Refuses a file the chosen reader cannot read, saying what to do instead."""
    file_type = pathlib.Path(filename).suffix.lower()
    if file_type == parser.file_type:
        return
    if file_type not in (".pdf", ".xlsx"):
        raise ParseError(
            f"This file is {_kind(file_type)}. Upload a spreadsheet (.xlsx) or a PDF "
            "invoice."
        )
    if parser is SPREADSHEET:
        instead = (
            f"Choose \u201c{CLAUDE.label}\u201d, or upload the spreadsheet instead."
        )
    elif parser is CLAUDE:
        instead = (
            f"Claude reads PDF invoices only. Choose \u201c{SPREADSHEET.label}\u201d, "
            "or upload the PDF instead."
        )
    else:
        instead = f"The {parser.label} reader reads {parser.file_type} files only."
    raise ParseError(f"This file is {_kind(file_type)}. {instead}")


def _vendor_hint(filename: str, chosen: Parser) -> list[str]:
    """Suggests a vendor's own reader when the file's name looks like that vendor's."""
    name, file_type = filename.upper(), pathlib.Path(filename).suffix.lower()
    hints = []
    for vendor in VENDOR_PARSERS:
        if vendor is chosen or vendor.file_type != file_type:
            continue
        prefix = next(
            (x for x in vendor.filename_prefixes if name.startswith(x.upper())), None
        )
        if prefix:
            hints.append(
                f"This file's name starts with {prefix.upper()}, and {vendor.label} has "
                f"its own reader. If this is a {vendor.label} file, go back and choose "
                f"\u201c{vendor.label} ({vendor.file_type})\u201d."
            )
    return hints


def parse_invoice(filename: str, contents: bytes, parser: str) -> ParseResult:
    chosen = _by_name(parser)
    check_file_type(filename, chosen)
    logger.info(f"Reading {filename} with parser {chosen.name}")
    hint = _vendor_hint(filename, chosen)
    parts = split_by_invoice(chosen.parse(filename, contents))
    for part in parts:  # the checks number lines within each invoice
        for line in part.lines:  # the rules for every reader
            line["isbn"] = isbn_without_hyphens(line.get("isbn"))
            line["author"] = "; ".join(split_authors(line.get("author")))
        part.warnings = [*hint, *part.warnings, *parse_warnings(part)]
    if len(parts) > 1:
        parts[0].parts = parts  # several invoices: the caller makes a draft for each
    return parts[0]
