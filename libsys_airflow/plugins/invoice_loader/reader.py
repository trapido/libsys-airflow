"""
Reading a vendor's PDF invoice with Claude for matching to existing orders: the invoice's
number, date and currency, and for each item line its order reference, title,
quantity and price. Shipping, postage and other charges are never read: the payments
team adds them in FOLIO. The request itself is the Invoice Loader (Approvals) reader's
(ClaudePdf.read: the same settings, gateway, streaming and fixed answer format).
"""

from datetime import date

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    number,
    optional_text,
    text,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.claude_pdf import (
    ClaudePdf,
    _number_or_null,
    _object,
    _text,
)

# The currencies the payments team pays in. The invoice is created in its own currency
# and FOLIO converts.
CURRENCIES = ["USD", "AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD"]

PROMPT = """\
This is a vendor invoice (a PDF) for books or other items a university library ordered.
Extract it in the required format.

Rules:
- One entry in "lines" for each item ordered, in the order printed.
- "orderRef" is the library's order number printed for that line, under a heading such
  as "PO #", "PO no.", "Your ref.", "Order ref." or "Order ID". It is usually six digits,
  sometimes with a suffix such as "-1": copy it exactly. Never use the vendor's own
  invoice, case, customer or account numbers, or phone numbers. "" if the line has none.
- "price" is the price of ONE copy charged on that line, in the invoice's currency,
  after any discount. null if not printed.
- Never list shipping, postage, handling, freight, bank or service fees, or taxes.
- "currency" is the three-letter code of the currency the invoice is billed in (its
  amount due), such as USD, EUR, GBP or JPY.
- Use "" for text and null for numbers you cannot find. Never invent."""

SCHEMA = _object(
    {
        "vendorName": _text("The vendor's name as printed."),
        "invoiceNumber": _text('The vendor\'s invoice number, or "".'),
        "invoiceDate": _text('YYYY-MM-DD, or "" if not printed or unreadable.'),
        "currency": _text("Three-letter code of the currency billed."),
        "lines": {
            "type": "array",
            "items": _object(
                {
                    "orderRef": _text(
                        'The library\'s order number for the line, or "".'
                    ),
                    "title": _text("The title as printed."),
                    "quantity": {
                        "anyOf": [{"type": "integer"}, {"type": "null"}],
                        "description": "Copies, or null if not printed.",
                    },
                    "price": _number_or_null("The price of one copy."),
                }
            ),
        },
        "notes": {"type": "array", "items": _text("Something a reviewer should know.")},
    }
)


class MatchingPdf(ClaudePdf):
    name = "claude-matching"
    label = "PDF invoice, read by Claude, for matching to existing orders"
    system = (
        "You extract data from vendor invoices for a university library's payments team. "
        "Accuracy matters more than completeness: copy what is printed and never guess."
    )
    schema = SCHEMA

    def prompt(self) -> str:
        return PROMPT


def clean(data: dict) -> dict:
    """Claude's answer as the review screen's invoice: {header, lines, notes}."""
    invoice_date = text(data["invoiceDate"])
    try:
        date.fromisoformat(invoice_date)
    except ValueError:
        invoice_date = ""
    currency = text(data["currency"]).upper()
    lines = []
    for raw in data["lines"]:
        quantity = raw["quantity"] if isinstance(raw["quantity"], int) else None
        lines.append(
            {
                "orderRef": optional_text(raw["orderRef"]),
                "title": " ".join(text(raw["title"]).split()),
                "quantity": quantity if quantity and quantity > 0 else 1,
                "price": number(raw["price"]),
            }
        )
    return {
        "header": {
            "invoiceNumber": text(data["invoiceNumber"]),
            "invoiceDate": invoice_date,
            "currency": currency if currency in CURRENCIES else "",
            "vendorName": text(data["vendorName"]),
        },
        "lines": lines,
        "notes": [text(n) for n in data["notes"] if text(n)],
    }


def read_invoice(filename: str, contents: bytes, reader=None) -> tuple[dict, dict]:
    """(the invoice for the review screen, the debug record of the Claude request)."""
    data, debug = (reader or MatchingPdf()).read(filename, contents)
    try:
        return clean(data), debug
    except (KeyError, TypeError) as error:
        raise ParseError(
            f"Claude's answer could not be read as an invoice ({error}).", debug
        ) from error


def vendor_hint(filename: str) -> str:
    """'GANNANDO-9999_5392.pdf' -> 'GANNANDO-9999-SUL', the FOLIO vendor code."""
    prefix = filename.rsplit("/", 1)[-1].split("_", 1)[0].strip().upper()
    if not prefix or "." in prefix:
        return ""
    return prefix if prefix.endswith("-SUL") else f"{prefix}-SUL"
