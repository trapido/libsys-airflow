"""
Sanity checks that run on every parse result, whichever parser produced it.

They never block anything. They only add notes for the person reviewing, because a
parser that quietly returns wrong data is worse than one that says it is unsure.
"""

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseResult,
    number,
)

MONEY_TOLERANCE = 0.005


def isbn_problem(value: str | None) -> str | None:
    """
    None if `value` is a valid ISBN-10 or ISBN-13, otherwise a short reason.
    Also used live on the review screen, so a corrected ISBN stops being flagged.
    """
    raw = (value or "").strip()
    if not raw:
        return "No ISBN."
    digits = raw.replace("-", "").replace(" ", "").upper()
    if len(digits) == 13 and digits.isdigit():
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(digits))
        return (
            None
            if total % 10 == 0
            else "ISBN-13 check digit is wrong: a digit may be misread."
        )
    if (
        len(digits) == 10
        and digits[:9].isdigit()
        and (digits[9].isdigit() or digits[9] == "X")
    ):
        total = sum(
            (10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(digits)
        )
        return (
            None
            if total % 11 == 0
            else "ISBN-10 check digit is wrong: a digit may be misread."
        )
    return "Not an ISBN."


def _line_numbers(numbers: list[int]) -> str:
    return ", ".join(str(n) for n in numbers)


def subtotal_warning(result: ParseResult) -> str | None:
    """
    The note for lines that do not add up to the subtotal the invoice prints, or None.
    Its own function so the review screen can drop this note: made once at upload, it
    would go stale as soon as the user edits a line, and the review screen re-checks the
    subtotal live instead (validation.reconcile).
    """
    if result.printed_subtotal is None:
        return None
    prices = [(number(x["price"]), number(x["quantity"])) for x in result.lines]
    if not all(p is not None and q is not None for p, q in prices):
        return None
    added_up = round(sum(p * q for p, q in prices), 2)
    difference = round(added_up - result.printed_subtotal, 2)
    if abs(difference) <= MONEY_TOLERANCE:
        return None
    return (
        f"The lines add up to {added_up:.2f} but the invoice prints a subtotal of "
        f"{result.printed_subtotal:.2f} (difference {difference:+.2f}). A line may be "
        "missing, merged, or rounded."
    )


def parse_warnings(result: ParseResult) -> list[str]:
    """Notes about the parse as a whole. Per-line ISBN detail is shown live instead."""
    warnings: list[str] = []
    lines = result.lines

    bad_isbn = [
        n
        for n, x in enumerate(lines, 1)
        if isbn_problem(x["isbn"]) not in (None, "No ISBN.")
    ]
    if bad_isbn:
        warnings.append(
            f"Line(s) {_line_numbers(bad_isbn)}: the ISBN is not valid. Compare with the original."
        )
    # A line without an ISBN is fine: every line creates a new instance, so nothing is
    # looked up by ISBN.

    seen: dict[str, int] = {}
    duplicates = []
    for n, x in enumerate(lines, 1):
        if isbn_problem(x["isbn"]) in ("No ISBN.", "Not an ISBN."):
            continue  # "n/a" on two different books is not a repeated ISBN
        key = x["isbn"].replace("-", "").replace(" ", "")
        if key and key in seen:
            duplicates.append(f"{seen[key]} and {n}")
        seen.setdefault(key, n)
    if duplicates:
        warnings.append(
            f"Same ISBN on lines {'; '.join(duplicates)}. Possibly a repeated line."
        )

    mismatched = []
    for n, x in enumerate(lines, 1):
        total, price, qty = (
            number(x.get("lineTotal")),
            number(x["price"]),
            number(x["quantity"]),
        )
        if (
            None not in (total, price, qty)
            and abs(price * qty - total) > MONEY_TOLERANCE
        ):
            mismatched.append(n)
    if mismatched:
        warnings.append(
            f"Line(s) {_line_numbers(mismatched)}: quantity x price does not equal the line total "
            "the invoice prints. A wrong price column may have been read."
        )

    note = subtotal_warning(result)
    if note:
        warnings.append(note)
    return warnings
