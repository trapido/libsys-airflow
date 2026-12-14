# Adding a parser for a new vendor

A parser turns one kind of file into a `ParseResult` (header, book lines, charges). The rest
of the system only sees that result, so adding a vendor never means touching the screens or
the loader.

## Three steps

**1. Copy `_template.py`** to a new file named for the vendor, for example `kennys_xlsx.py`,
and rename the class, `name`, `label`, `file_type` and `filename_prefixes`.

* `name`: short id, no spaces. Saved in drafts.
* `label`: the vendor's name ("Kenny's"). The upload page lists it as "Kenny's (.xlsx)".
* `file_type`: `".xlsx"` or `".pdf"`, the only kind of file it reads. Another kind is
  refused with a message saying which reader to choose. A vendor with both a spreadsheet
  and a PDF layout gets two parsers.
* `filename_prefixes`: how this vendor's file names start, such as `("KENNYS",)`. When
  staff choose another reader for such a file, the review screen suggests this one.
* `parse(filename, contents)`: read the file and return a `ParseResult`. Raise `ParseError`
  with a message that tells the user what to do. For a spreadsheet, use the helpers in
  `base.py`: `read_sheets()` opens the workbook (and reports a file that is not one),
  `find_header()` finds the header row in the first 30 rows of each sheet, and `cell()`
  reads a column safely. The template shows all three.
* Leave ISBN hyphens and authors' capitals alone: `parse_invoice()` applies those rules,
  and one person per author name (several separated by "; "), to every reader.

**2. Register it** in `__init__.py`: import it and add it to `VENDOR_PARSERS`. The
upload page then shows "A vendor's own format" with the vendor in its list, in this order.

```python
from libsys_airflow.plugins.invoice_loader_approvals.parsers.kennys_xlsx import KennysXlsx

VENDOR_PARSERS: list[Parser] = [
    KennysXlsx(),
]
```

**3. Try it** on a real file, with no web app:

```
python -m libsys_airflow.plugins.invoice_loader_approvals.parsers kennys.xlsx --parser kennys-xlsx
```

It prints the lines, charges, header and warnings. Compare with what staff entered in FOLIO.

## What to return

| | |
|---|---|
| `make_line(isbn, title, author, publisher, quantity, price, lineTotal=, warning=)` | One book. `price` is for **one copy**. `lineTotal` (the invoice's own total for the line) lets the checks catch a wrong price column. |
| `make_charge(description, amount)` | Shipping, postage, bank fees. Shown to the user as a reminder to add by hand in FOLIO; nothing is created from them. Never put them in `lines`. |
| `new_header(vendorInvoiceNo=, invoiceDate=, currency=)` | Leave a field blank if the file does not have it: the user fills it in on the review screen. `invoiceDate` is `YYYY-MM-DD`. |
| `ParseResult(..., printed_subtotal=)` | The invoice's own subtotal of its books, if it prints one. Enables the "lines do not add up" check. |
| `ParseResult(..., warnings=[...])` | Anything a reviewer should know. They appear on the review screen. |

You do not need to validate ISBNs or look for duplicates: `checks.py` does that for every parser.

## A test for it

Copy the pattern in `tests/invoice_loader_approvals/test_xlsx_columns.py` (build a small workbook
in the test, assert on the lines) and `test_parser_registry.py::test_a_new_vendor_parser_is_offered_with_its_file_type`
(shows a parser being registered).

## The Claude reader

`claude_pdf.py` reads any PDF staff send to it. To change what it does for one vendor, add a
line to `VENDOR_NOTES`, for example which price column to use. It is plain text and goes into
the prompt. `python -m ... --show-request` prints exactly what would be sent.
