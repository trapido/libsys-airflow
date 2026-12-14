"""
OISSA (Olga Issaievitch) spreadsheet invoice: a numbered list of citations and prices.

    " Invoice  4861, September, 2026"          the invoice number (the date has no day,
                                               so staff enter it)
    1 | Chekh A. Pisnia vidkrytoho shliakhu. -Chernivtsi: Merydian Chernovits, 2024. - 504 s. | 74
        [author]  [title]                     -[place]   : [publisher]       , [year]  [pages]
    SUBTOTAL:, POSTAGE:                        the books' subtotal, and a reminder

Author: the first one, already surname first ("Chekh A." -> "Chekh, A."). A work with
none named before its title (an anthology, or "Uporiad." for compiled) has none.
Title: without the description after " / " or the compiler after ". :".
Pages: "504 s." is sent as "504 pages". No language and no ISBN are given.
Two apostrophes, OISSA's double quote, become one: ''Dyskursus'' -> "Dyskursus".
"""

import re

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    Parser,
    ParseResult,
    make_charge,
    make_line,
    new_header,
    number,
    read_sheets,
    text,
)

_INVOICE = re.compile(r"^\s*Invoice\s+([^,\s]+)\s*,\s*(.*)$", re.IGNORECASE)

# "... -Kyїv: Ariĭ, 2023. - 384 s., il." The place follows a hyphen with no space after
# it; " - " with spaces can be part of a title ("Chernivtsi - tse tekst").
_CITATION = re.compile(
    r"^(?P<head>.*)\s-(?P<place>\S[^:]*?)\s*:\s*(?P<publisher>.+?),\s*(?P<year>\d{4})\b"
    r"(?P<rest>.*)$",
    re.S,
)
_PAGES = re.compile(r"-\s*(\d+)\s*s\.")

# "Chekh A.", "Kovaliv IU.", "Tkach V.I.", then any co-authors ", Masliĭ M.M."
_NAME = r"[^\W\d_][\w'’]*\s+(?:[A-Z][A-Z]?\.){1,3}"
_AUTHORS = re.compile(rf"^(?P<first>{_NAME})(?:\s*,\s*{_NAME})*\s+")


def split_citation(citation: str) -> dict | None:
    """The citation's parts, or None when it does not have the usual shape."""
    # OISSA types a double quote as two apostrophes: ''Dyskursus'' -> "Dyskursus"
    match = _CITATION.match(" ".join(citation.replace("''", '"').split()))
    if not match:
        return None
    head = match.group("head")
    authors = _AUTHORS.match(head)
    title = head[authors.end() :] if authors else head
    title = re.split(r"\s+/\s+|\.\s+:\s", title)[0]  # the description, the compiler
    pages = _PAGES.search(match.group("rest"))
    first = authors.group("first") if authors else ""
    return {
        "author": re.sub(r"\s+", ", ", first, count=1),  # "Chekh A." -> "Chekh, A."
        "title": title.strip(" ."),
        "place": match.group("place").strip(),
        "publisher": match.group("publisher").strip(),
        "year": match.group("year"),
        "pages": pages.group(1) if pages else "",
    }


class OissaXlsx(Parser):
    name = "oissa-xlsx"
    label = "OISSA"
    file_type = ".xlsx"
    filename_prefixes = ("OISSA",)

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        rows = [  # the first three columns are all OISSA uses
            [*row, None, None, None][:3]
            for sheet in read_sheets(filename, contents)
            for row in sheet
        ]

        invoice_no, dated = "", ""
        lines: list[dict] = []
        charges: list[dict] = []
        warnings: list[str] = []
        subtotal = None
        for first, second, third in rows:
            label = text(second)
            heading = _INVOICE.match(label)
            if heading:
                invoice_no, dated = heading.group(1), heading.group(2).strip(" ,.")
            elif label.upper().startswith("SUBTOTAL"):
                subtotal = number(third)
            elif label.upper().startswith("POSTAGE"):
                charges.append(make_charge("Postage", number(third) or 0.0))
            elif number(first) is not None and label:
                parts = split_citation(label)
                if parts is None:
                    parts = {"title": " ".join(label.split())}
                    warnings.append(
                        f"Line {len(lines) + 1}: the citation could not be split into "
                        "author, title, place and publisher. Check the line."
                    )
                lines.append(make_line(price=number(third), **parts))
        if not lines:
            raise ParseError(
                "This is not OISSA's layout: no numbered citations with prices were "
                "found. Choose another reader, or ask a developer to update the OISSA "
                "reader."
            )
        if invoice_no:
            warnings.insert(
                0,
                f"Invoice {invoice_no} is dated only “{dated}”: enter the "
                "invoice date.",
            )
        return ParseResult(
            parser=self.name,
            invoice=new_header(vendorInvoiceNo=invoice_no, currency="USD"),
            lines=lines,
            charges=charges,
            warnings=warnings,
            vendor_name="Olga Issaievitch",
            printed_subtotal=subtotal,
        )
