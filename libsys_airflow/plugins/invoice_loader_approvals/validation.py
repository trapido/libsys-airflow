"""
What the review screen checks before it lets the user move on, plus the numbers shown on
the confirmation screen. Pure functions over the draft, so they are easy to test and debug.

Fund codes and vendor codes are only checked for being present here. Whether they exist
in FOLIO is checked by folio_load.preflight.
"""

from collections import Counter
from datetime import date
from decimal import Decimal

from libsys_airflow.plugins.invoice_loader_approvals.drafts import wants_invoice
from libsys_airflow.plugins.invoice_loader_approvals.payloads import fund_code_for


def validate_lines(draft: dict) -> list[str]:
    """The lines on the review screen."""
    errors = []
    for number, line in enumerate(draft["lines"], start=1):
        if line.get("removed"):
            continue  # left out of the order, so nothing about it needs to be valid
        if not line["title"]:
            errors.append(f"Line {number}: title is required.")
        if not str(line["quantity"]).isdigit() or int(line["quantity"]) < 1:
            errors.append(f"Line {number}: quantity must be a whole number, 1 or more.")
        try:
            float(line["price"])
        except (TypeError, ValueError):
            errors.append(f"Line {number}: price must be a number.")
    if all(x.get("removed") for x in draft["lines"]):
        errors.append("Every line is removed. Keep at least one line to order.")
    return errors


def validate_order_details(draft: dict) -> list[str]:
    """Review screen, always: what the orders need."""
    invoice = draft["invoice"]
    errors = []
    if not invoice["vendorCode"]:
        errors.append("Vendor code is required.")
    if not invoice["fundCode"]:
        errors.append("Fund code is required.")
    if not invoice["currency"]:
        errors.append("Currency is required.")
    return errors


def validate_invoice_details(draft: dict) -> list[str]:
    """Review screen, only when an invoice is being created."""
    invoice = draft["invoice"]
    errors = []
    if not invoice["vendorInvoiceNo"]:
        errors.append("Vendor invoice number is required.")
    try:
        date.fromisoformat(invoice["invoiceDate"])
    except ValueError:
        errors.append("Invoice date is required.")
    return errors


def validate_details(draft: dict) -> list[str]:
    """Review screen. The invoice fields only matter when an invoice is being created."""
    errors = validate_order_details(draft)
    if wants_invoice(draft):
        errors += validate_invoice_details(draft)
    return errors


def _amount(line: dict) -> Decimal:
    """price x quantity of a line, or 0 if either is not a number (a removed line is not validated)."""
    try:
        return Decimal(str(line["price"])) * int(line["quantity"])
    except (ArithmeticError, TypeError, ValueError):
        return Decimal(0)


def reconcile(draft: dict) -> dict | None:
    """
    The books against the subtotal the invoice itself prints (PDFs only; None when the
    invoice printed none). Worked out from the lines as they stand now, so it stays right
    after a price is fixed or a duplicate is removed, which the check made at upload time
    could not.
    """
    printed = (draft.get("parse") or {}).get("printedSubtotal")
    if printed is None:
        return None
    all_lines = sum((_amount(x) for x in draft["lines"]), Decimal(0))
    removed = sum((_amount(x) for x in draft["lines"] if x.get("removed")), Decimal(0))
    difference = (all_lines - Decimal(str(printed))).quantize(Decimal("0.01"))
    return {
        "printed": float(printed),
        "allLines": float(all_lines),
        "removed": float(removed),
        "kept": float(all_lines - removed),
        "difference": float(difference),
        "matches": difference == 0,
    }


def summarize(draft: dict) -> dict:
    """The confirmation screen. Only call this once validate_lines and validate_details are clean."""
    invoice = draft["invoice"]
    lines = [x for x in draft["lines"] if not x.get("removed")]
    removed = [x for x in draft["lines"] if x.get("removed")]
    # Decimal, so that sums of prices like 10.15 do not drift the way floats do.
    subtotal = sum(
        (Decimal(str(x["price"])) * int(x["quantity"]) for x in lines), Decimal(0)
    )
    return {
        "lineCount": len(lines),
        "removedCount": len(removed),
        "removedTotal": float(sum((_amount(x) for x in removed), Decimal(0))),
        "subtotal": float(subtotal),
        "createInvoice": wants_invoice(draft),
        "funds": sorted(Counter(fund_code_for(x, invoice) for x in lines).items()),
    }
