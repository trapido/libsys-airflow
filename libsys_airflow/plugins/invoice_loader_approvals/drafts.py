"""
Draft storage. Everything is a plain file in DRAFTS_BASE, named by the draft's id, so you
can inspect or edit any of it by hand:

    <id>.json         the draft itself: what the user is reviewing, and load progress
    <id>.source.pdf   the file that was uploaded (or .xlsx), kept so it can be re-read
    <id>.parse.json   Claude's record: what was sent and received (Claude parses only)

Draft shape::

    {
      "id": "<32 hex chars>",
      "sourceFile": "CLARKES_58213.pdf",
      "parse": {"parser": "claude-pdf", "vendorName": "Clarke's Bookshop",
                "warnings": ["..."], "meta": {"model": "...", "inputTokens": 0}},
      "invoice": {"vendorInvoiceNo": "", "invoiceDate": "", "currency": "USD",
                  "vendorCode": "", "fundCode": "", "selector": "",
                  "adminNote1": "", "adminNote2": "", "statisticalCodeId": ""},
      "lines": [
        {"isbn": "", "title": "", "author": "", "publisher": "",
         "quantity": 1, "price": 0.0, "fundCode": "", "warning": "",
         "place": "", "year": "", "pages": "", "languages": ["tur"],
         "folio": {"poId": "", "poNumber": "", "poLineId": "", "poLineNumber": "",
                   "instanceId": "", "instanceHrid": "", "opened": true,
                   "invoiceLineId": ""}}
      ],
      "charges": [{"description": "Shipping", "amount": 178.01}],
      "load": {"state": "idle" | "running" | "failed" | "done", "step": "", "error": "",
               "invoiceId": "", "folioInvoiceNo": ""}
    }

"charges" are only what the PDF reader found (shipping and the like). They are shown to the
user as a reminder; nothing is ever created from them, because those lines are added by
hand in FOLIO. "parse" also keeps "printedSubtotal", for the live check against the books.
"invoice" fields vendorCode, fundCode, selector, the two administrative notes and
statisticalCodeId are filled in by the user on the review screen (an empty or missing
statisticalCodeId means folio_defaults.STATISTICAL_CODE_ID). Every line becomes a new FOLIO instance.
A line's own "fundCode" overrides the invoice fund. "folio" and "invoiceLineId" appear
only once loading has created them.
"""

import json
import os
import re
import uuid

from pathlib import Path

DRAFTS_BASE = Path("/opt/airflow/data-export-files/invoice_loader_approvals/drafts")

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_FAILED = "failed"
STATE_DONE = "done"

# Draft ids come from the URL, so only accept exactly what new_id generates.
# This keeps ../ and friends out of file paths.
_DRAFT_ID = re.compile(r"^[0-9a-f]{32}$")


def new_id() -> str:
    return uuid.uuid4().hex


def new_load_state() -> dict:
    return {"state": STATE_IDLE, "step": "", "error": ""}


def new_draft(
    source_file: str,
    invoice: dict,
    lines: list[dict],
    charges: list[dict] | None = None,
    parse: dict | None = None,
    draft_id: str | None = None,
    create_invoice: bool = True,
) -> dict:
    """
    `invoice` holds both the order settings (vendor, fund, currency, selector) and the
    invoice settings (number, date). `createInvoice` says whether the load also creates
    an invoice; with False it creates the orders and instances only.
    """
    return {
        "id": draft_id or new_id(),
        "sourceFile": source_file,
        "parse": parse or {},
        "invoice": invoice,
        "lines": lines,
        "charges": charges or [],
        "createInvoice": create_invoice,
        "load": new_load_state(),
    }


def wants_invoice(draft: dict) -> bool:
    """Whether the load also creates an invoice. Drafts saved before the option existed do."""
    return bool(draft.get("createInvoice", True))


def is_locked(draft: dict) -> bool:
    """
    True once the draft can no longer be edited: a load is running or finished, or an
    earlier attempt already created records in FOLIO. Retrying keeps the records that
    exist, so editing a line after its order was created would silently be ignored.
    A load that failed before creating anything (a wrong vendor code, say) is not locked.
    """
    state = (draft.get("load") or {}).get("state")
    created_something = any("folio" in line for line in draft["lines"])
    return state in (STATE_RUNNING, STATE_DONE) or created_something


def _write(path: Path, data: bytes | str) -> None:
    """Written to a temp file first, so a page reading it never sees half a file."""
    DRAFTS_BASE.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    if isinstance(data, bytes):
        temp.write_bytes(data)
    else:
        temp.write_text(data)
    os.replace(temp, path)


def save_draft(draft: dict) -> None:
    _write(
        DRAFTS_BASE / f"{draft['id']}.json",
        json.dumps(draft, indent=2, ensure_ascii=False),
    )


def load_draft(draft_id: str) -> dict | None:
    """Returns None for an unknown or malformed id."""
    if not _DRAFT_ID.match(draft_id):
        return None
    path = DRAFTS_BASE / f"{draft_id}.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def save_source(draft_id: str, filename: str, contents: bytes) -> None:
    """Keeps the uploaded file, so a parse can be re-run and a person can compare."""
    extension = re.sub(r"[^a-z0-9]", "", Path(filename).suffix.lower())[:5] or "bin"
    _write(DRAFTS_BASE / f"{draft_id}.source.{extension}", contents)


def source_path(draft_id: str) -> Path | None:
    if not _DRAFT_ID.match(draft_id):
        return None
    return next(iter(sorted(DRAFTS_BASE.glob(f"{draft_id}.source.*"))), None)


def save_debug(draft_id: str, debug: dict) -> None:
    _write(
        DRAFTS_BASE / f"{draft_id}.parse.json",
        json.dumps(debug, indent=2, ensure_ascii=False),
    )
