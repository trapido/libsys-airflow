import pytest

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseResult,
    make_line,
    new_header,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.checks import (
    isbn_problem,
    parse_warnings,
)


@pytest.mark.parametrize(
    "isbn", ["9781776150717", "978-1-77615-071-7", "0-306-40615-2"]
)
def test_valid_isbns(isbn):
    assert isbn_problem(isbn) is None


def test_isbn_10_with_x_check_digit():
    assert isbn_problem("080442957X") is None


@pytest.mark.parametrize(
    "isbn, expected",
    [
        ("9781776150718", "check digit is wrong"),  # last digit off by one
        ("0306406153", "check digit is wrong"),
        ("#49968", "Not an ISBN."),
        ("12345", "Not an ISBN."),
        ("", "No ISBN."),
        (None, "No ISBN."),
    ],
)
def test_isbn_problems(isbn, expected):
    assert expected in isbn_problem(isbn)


def _result(lines, **kwargs):
    return ParseResult(parser="t", invoice=new_header(), lines=lines, **kwargs)


def _line(isbn="9781776150717", price=10.0, qty=1, **extra):
    return make_line(isbn=isbn, title="T", quantity=qty, price=price, **extra)


def test_clean_results_have_no_warnings():
    result = _result(
        [_line(lineTotal=10.0), _line("9780306406157", price=5, qty=2, lineTotal=10)],
        printed_subtotal=20,
    )
    assert parse_warnings(result) == []


def test_bad_and_repeated_isbns_are_called_out_but_a_missing_one_is_fine():
    warnings = parse_warnings(
        _result([_line("9781776150718"), _line(""), _line("#49968"), _line(), _line()])
    )
    assert any("Line(s) 1, 3: the ISBN is not valid" in w for w in warnings)
    assert not any("no ISBN" in w for w in warnings)  # nothing is looked up by ISBN
    assert any("Same ISBN on lines 4 and 5" in w for w in warnings)


def test_placeholder_values_are_not_repeated_isbns():
    # BALI prints "n/a" for books without an ISBN. Two different books are not a repeat.
    warnings = parse_warnings(_result([_line("n/a"), _line("n/a"), _line("#49968")]))
    assert not any("Same ISBN" in w for w in warnings)
    assert any("Line(s) 1, 2, 3: the ISBN is not valid" in w for w in warnings)


def test_a_repeated_isbn_with_a_wrong_check_digit_is_still_a_repeat():
    warnings = parse_warnings(_result([_line("9781776150718"), _line("9781776150718")]))
    assert any("Same ISBN on lines 1 and 2" in w for w in warnings)


def test_a_price_that_disagrees_with_the_line_total_is_flagged():
    warnings = parse_warnings(_result([_line(price=28.32, lineTotal=22.48)]))
    assert (
        warnings and "Line(s) 1" in warnings[0] and "wrong price column" in warnings[0]
    )


def test_lines_that_do_not_add_up_to_the_printed_subtotal():
    warnings = parse_warnings(
        _result(
            [_line(price=10), _line("9780306406157", price=5.5)], printed_subtotal=16.0
        )
    )
    assert warnings == [
        "The lines add up to 15.50 but the invoice prints a subtotal of 16.00 (difference -0.50). "
        "A line may be missing, merged, or rounded."
    ]


def test_missing_numbers_do_not_crash_the_checks():
    assert parse_warnings(_result([_line(price=None)], printed_subtotal=10.0)) == []
