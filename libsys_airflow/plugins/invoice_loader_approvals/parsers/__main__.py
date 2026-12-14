"""
Command-line tool for trying a parser on a file, with no web app, Airflow or FOLIO.

    python -m libsys_airflow.plugins.invoice_loader_approvals.parsers FILE [options]

    --parser NAME     the reader to use; without it, Claude for a .pdf and the standard
                      spreadsheet reader for anything else
    --show-request    (Claude only) print the exact request that would be sent (the PDF
                      is shown as its size), and send nothing
    --json            print the whole result as JSON
    --debug-file P    write the debug record (what was sent and received) to P

Claude needs ANTHROPIC_API_KEY in the environment.
"""

import argparse
import json
import pathlib
import sys

from libsys_airflow.plugins.invoice_loader_approvals.parsers import (
    CLAUDE,
    SPREADSHEET,
    ParseError,
    all_parsers,
    parse_invoice,
)


def _money(value) -> str:
    return "" if value is None else f"{value:.2f}"


def main(argv=None) -> int:
    args = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    args.add_argument("file")
    args.add_argument(
        "--parser",
        help="one of: " + ", ".join(p.name for p in all_parsers()),
    )
    args.add_argument("--show-request", action="store_true")
    args.add_argument("--json", action="store_true")
    args.add_argument("--debug-file")
    options = args.parse_args(argv)

    path = pathlib.Path(options.file)
    contents = path.read_bytes()

    if options.show_request:
        summary = CLAUDE.request_summary(contents)  # type: ignore[attr-defined]
        print(json.dumps(summary, indent=2))
        return 0

    try:
        reader = options.parser or (
            CLAUDE.name if path.suffix.lower() == ".pdf" else SPREADSHEET.name
        )
        print(f"Parser: {reader}", file=sys.stderr)
        result = parse_invoice(path.name, contents, reader)
    except ParseError as error:
        print(f"PARSE ERROR: {error}", file=sys.stderr)
        if error.debug and options.debug_file:
            pathlib.Path(options.debug_file).write_text(
                json.dumps(error.debug, indent=2)
            )
            print(f"Debug record written to {options.debug_file}", file=sys.stderr)
        return 1

    if options.debug_file and result.debug:
        pathlib.Path(options.debug_file).write_text(json.dumps(result.debug, indent=2))
        print(f"Debug record written to {options.debug_file}", file=sys.stderr)

    if options.json:
        print(
            json.dumps(
                {k: v for k, v in result.__dict__.items() if k != "debug"}, indent=2
            )
        )
        return 0

    for part in result.parts or [result]:
        if result.parts:
            print(f"\n===== Invoice {part.invoice['vendorInvoiceNo']} =====")
        print(f"Vendor on invoice: {part.vendor_name or '(not read)'}")
        print(f"Header: {part.invoice}")
        print(f"Meta: {part.meta}")
        print(f"\n{'#':>3}  {'ISBN':<17} {'QTY':>3} {'PRICE':>8} {'TOTAL':>8}  TITLE")
        for n, line in enumerate(part.lines, 1):
            print(
                f"{n:>3}  {line['isbn']:<17} {line['quantity']:>3} {_money(line['price']):>8} "
                f"{_money(line.get('lineTotal')):>8}  {line['title'][:55]}"
                + (f"   !! {line['warning']}" if line.get("warning") else "")
            )
        for charge in part.charges:
            print(f"  charge: {charge['description']}  {_money(charge['amount'])}")
        print(f"\nPrinted subtotal: {_money(part.printed_subtotal) or '(none)'}")
        for warning in part.warnings:
            print(f"WARNING: {warning}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
