"""
Invoice Loader, for the payments team: the orders and instances already exist in
FOLIO. Upload a vendor's PDF invoice; each item line is matched to its FOLIO order by the
PO or PO line number printed on it; staff fix or remove lines that do not match; then an
Open FOLIO invoice is created with each line linked to its PO line.

Routes
    GET  /         upload page
    POST /read     reads the PDF (a vendor reader, or Claude), matches the lines, shows the
                   review screen
    POST /review   the review screen sent back: check again, remove a line, or create

No state is kept between requests: the review page carries the invoice that was read
(so Claude is asked once per upload) and every submit matches the lines against FOLIO
again, the last time just before anything is created. FOLIO is this Airflow's own.
"""

import json
import logging
import pathlib
import re
import uuid

from airflow.sdk import Variable
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    ParseError,
    number,
)
from libsys_airflow.plugins.invoice_loader import matching, readers
from libsys_airflow.plugins.invoice_loader.reader import (
    CURRENCIES,
    read_invoice,
    vendor_hint,
)
from libsys_airflow.plugins.shared.auth import require_view_access
from libsys_airflow.plugins.shared.csrf import CSRFCookieMiddleware, csrf_protect
from libsys_airflow.plugins.shared.folio_client import folio_client
from libsys_airflow.plugins.shared.login_redirect import install_login_redirect
from libsys_airflow.plugins.shared.utils import plugin_templates

app = FastAPI(
    openapi_url=None,
    dependencies=[Depends(require_view_access("Invoice Loader"))],
)
install_login_redirect(app)
app.add_middleware(CSRFCookieMiddleware)

logger = logging.getLogger(__name__)

templates = plugin_templates(pathlib.Path(__file__).resolve().parent, "invoice_loader")
templates.env.globals.update(  # for the shared templates/wizard_base.html
    wizard_title="Invoice Loader",
    wizard_background='#00003c url("background.jpg") center / cover fixed no-repeat',
    wizard_gradient="linear-gradient(135deg, #00106e 0%, #0018d0 100%)",
    wizard_accent="#0014a8",
)
BACKGROUND_IMAGE = pathlib.Path(__file__).resolve().parent / "static" / "background.jpg"

MAX_BYTES = 30 * 1024 * 1024  # under the Claude API's 32 MB request limit
CLAUDE = "claude"
# The upload page's reader choice: each vendor with a reader, then Claude
READER_CHOICES = [
    (code, f"{code} ({label})") for code, (label, _) in readers.READERS.items()
]
READER_CHOICES.append((CLAUDE, "Another vendor, or a scan: read by Claude"))


def _folio_url() -> str:
    return (Variable.get("FOLIO_URL", "") or "").rstrip("/")


@app.get("/background.jpg")
def background():
    return FileResponse(
        BACKGROUND_IMAGE,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(request, "index.html", _upload_context())


def _upload_context(**extra) -> dict:
    return {"choices": READER_CHOICES, **extra}


def _header_problems(header: dict, vendor: dict | None) -> list[str]:
    problems = []
    if not header.get("vendorCode"):
        problems.append("Enter the vendor's FOLIO code.")
    elif vendor is None:
        problems.append(f"FOLIO has no vendor with the code {header['vendorCode']}.")
    elif not vendor.get("paymentMethod"):
        problems.append(f"Vendor {vendor['code']} has no payment method in FOLIO.")
    if not header.get("invoiceNumber"):
        problems.append("Enter the invoice number.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", header.get("invoiceDate") or ""):
        problems.append("Enter the invoice date.")
    if header.get("currency") not in CURRENCIES:
        problems.append("Choose the invoice's currency.")
    return problems


def _line_problems(lines: list[dict], fund_codes: set[str]) -> list[str]:
    problems = []
    for n, line in enumerate(lines, 1):
        if line.get("removed"):
            continue
        if line["match"]["problem"]:
            problems.append(f"Line {n}: {line['match']['problem']}")
        if line.get("fundCode") and line["fundCode"] not in fund_codes:
            problems.append(f"Line {n}: FOLIO has no active fund {line['fundCode']}.")
        if line.get("price") is None:
            problems.append(f"Line {n}: enter the price.")
    if not any(not x.get("removed") for x in lines):
        problems.append("Every line is removed: there is nothing to invoice.")
    return problems


def _review(request, state: dict, client, errors=None):
    """Matches the lines against FOLIO again and shows the review screen."""
    vendor = (
        matching.find_vendor(client, state["header"]["vendorCode"])
        if (state["header"].get("vendorCode"))
        else None
    )
    matching.match_lines(client, state["lines"], vendor)
    funds = [f["code"] for f in matching.active_funds(client)]
    problems = _header_problems(state["header"], vendor) + _line_problems(
        state["lines"], set(funds)
    )
    kept = [x for x in state["lines"] if not x.get("removed")]
    return (
        templates.TemplateResponse(
            request,
            "review.html",
            {
                "state": state,
                "state_json": json.dumps(state),
                "lines": state["lines"],
                "currencies": CURRENCIES,
                "funds": funds,
                "problems": problems,
                "errors": errors or [],
                "matched": sum(1 for x in kept if not x["match"]["problem"]),
                "kept": len(kept),
                "total": sum((x.get("price") or 0) * x["quantity"] for x in kept),
            },
        ),
        vendor,
        problems,
    )


@app.post("/read", dependencies=[Depends(csrf_protect)])
def read(
    request: Request,
    upload_file: UploadFile | None = File(default=None),  # noqa: B008
    reader: str = Form(default=""),  # noqa: B008
):
    def back(message):
        return templates.TemplateResponse(
            request, "index.html", _upload_context(message=message, reader=reader)
        )

    if upload_file is None or not upload_file.filename:
        return back("Choose the vendor's PDF invoice.")
    if reader != CLAUDE and reader not in readers.READERS:
        return back("Choose how the invoice should be read.")
    if not upload_file.filename.lower().endswith(".pdf"):
        return back("The invoice must be a PDF.")
    contents = upload_file.file.read(MAX_BYTES + 1)
    if len(contents) > MAX_BYTES:
        return back("The PDF is larger than 30 MB. Split it into parts.")
    try:
        if reader == CLAUDE:
            invoice, _ = read_invoice(upload_file.filename, contents)
            vendor_code = vendor_hint(upload_file.filename)
        else:
            invoice, vendor_code = readers.read_with(reader, contents), reader
    except ParseError as error:
        return back(str(error))
    if not invoice["lines"]:
        return back("No item lines were found on this invoice.")
    state = {
        "seed": uuid.uuid4().hex,
        "filename": upload_file.filename,
        "header": {
            **invoice["header"],
            "vendorCode": vendor_code,
        },
        "lines": invoice["lines"],
        "notes": invoice["notes"],
    }
    try:
        return _review(request, state, folio_client())[0]
    except Exception as error:
        logger.error("Matching %s failed: %s", upload_file.filename, error)
        return back(f"FOLIO could not be searched: {error}")


def _apply_form(state: dict, form) -> None:
    """What staff typed on the review screen, into the invoice."""
    header = state["header"]
    for key in ("vendorCode", "invoiceNumber", "invoiceDate", "currency"):
        if key in form:
            header[key] = " ".join(str(form[key]).split())
    header["vendorCode"] = header.get("vendorCode", "").upper()
    for i, line in enumerate(state["lines"]):
        if f"orderRef_{i}" in form:
            line["orderRef"] = str(form[f"orderRef_{i}"]).strip()
        if f"price_{i}" in form:
            line["price"] = number(form[f"price_{i}"])
        if f"fund_{i}" in form:  # "" keeps the PO line's own funds
            line["fundCode"] = str(form[f"fund_{i}"]).strip()
    action = str(form.get("action", ""))
    removed = re.fullmatch(r"remove_(\d+)", action)
    if removed and int(removed.group(1)) < len(state["lines"]):
        state["lines"][int(removed.group(1))]["removed"] = True


@app.post("/review", dependencies=[Depends(csrf_protect)])
async def review(request: Request):
    form = await request.form()
    try:
        state = json.loads(str(form.get("state", "")))
        assert isinstance(state.get("lines"), list) and isinstance(
            state.get("header"), dict
        )
    except (ValueError, AssertionError, AttributeError):
        return templates.TemplateResponse(
            request,
            "index.html",
            _upload_context(message="Please upload the invoice again."),
        )
    _apply_form(state, form)
    try:
        client = folio_client()
        page, vendor, problems = _review(request, state, client)
        if form.get("action") != "create" or problems:
            return page
        invoice = matching.create_invoice(
            client, state["seed"], state["header"], vendor, state["lines"]
        )
    except Exception as error:
        logger.error("Invoice Loader for %s failed: %s", state.get("filename"), error)
        return _review(request, state, folio_client(), [f"FOLIO: {error}"])[0]

    kept = [x for x in state["lines"] if not x.get("removed")]
    logger.info(
        "Invoice Loader: invoice %s for %s with %d line(s)",
        state["header"]["invoiceNumber"],
        state["header"]["vendorCode"],
        len(kept),
    )
    folio_url = _folio_url()
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "header": state["header"],
            "lines": kept,
            "invoice_link": (
                f"{folio_url}/invoice/view/{invoice['id']}" if folio_url else ""
            ),
            "folio_invoice_no": invoice.get("folioInvoiceNo", ""),
        },
    )
