"""
Invoice Loader (Approvals), as three screens. Every screen is its own URL, and the draft is saved
at every step, so nothing depends on the browser holding state.

  1  /                       Upload File   parse the file, search FOLIO by ISBN
  2  /draft/{id}/review      Review        what applies to the whole order (vendor, default
                                           fund, selector, currency, optional invoice), then
                                           each line: fix it, choose its instance, own fund
  3  /draft/{id}/confirm     Confirm       exactly what will be created, then Create in FOLIO

Nothing is sent to FOLIO until the user clicks Create on screen 3.
Vendors and funds are far too many for a dropdown, so those boxes search as you type
(GET /suggest/vendors and /suggest/funds), see choices.py.
"""

import csv
import io
import logging
import re

from pathlib import Path

from fastapi.responses import FileResponse, Response
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)

from libsys_airflow.plugins.invoice_loader_approvals import drafts
from libsys_airflow.plugins.invoice_loader_approvals.choices import (
    load_choices,
    search,
    suggest_vendors,
    warm_choices,
)
from libsys_airflow.plugins.invoice_loader_approvals.drafts import (
    STATE_DONE,
    STATE_RUNNING,
    new_load_state,
)
from libsys_airflow.plugins.invoice_loader_approvals.folio_load import (
    LoadError,
    describe,
    preflight,
    run_load,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers import (
    ParseError,
    parse_invoice,
    reader_choices,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import optional_text
from libsys_airflow.plugins.invoice_loader_approvals.parsers.checks import (
    isbn_problem,
    subtotal_warning,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.languages import (
    language_codes,
    language_names,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.xlsx_columns import (
    column_guide,
)
from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults
from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
    isbn_without_hyphens,
    pages_as_sent,
    several_people,
    split_authors,
    statistical_code_id,
)
from libsys_airflow.plugins.invoice_loader_approvals.settings import get_setting
from libsys_airflow.plugins.invoice_loader_approvals.validation import (
    reconcile,
    summarize,
    validate_details,
    validate_lines,
)
from libsys_airflow.plugins.shared.auth import require_view_access
from libsys_airflow.plugins.shared.csrf import CSRFCookieMiddleware, csrf_protect
from libsys_airflow.plugins.shared.folio_client import folio_client
from libsys_airflow.plugins.shared.login_redirect import install_login_redirect
from libsys_airflow.plugins.shared.utils import (
    plugin_templates,
    redirect_with_query_params,
)

logger = logging.getLogger(__name__)

app = FastAPI(
    openapi_url=None,
    dependencies=[Depends(require_view_access("Invoice Loader (Approvals)"))],
)
install_login_redirect(app)
app.add_middleware(CSRFCookieMiddleware)

templates = plugin_templates(
    Path(__file__).resolve().parent.parent, "invoice_loader_approvals"
)
templates.env.filters["language_names"] = language_names
templates.env.filters["pages_as_sent"] = pages_as_sent
templates.env.filters["split_authors"] = split_authors
templates.env.globals["spreadsheet_columns"] = column_guide()
templates.env.globals["default_location"] = folio_defaults.DEFAULT_LOCATION_CODE

# (title, URL segment). Step 1 is the site root.
STEPS = (
    ("Upload File", None),
    ("Review", "review"),
    ("Confirm", "confirm"),
)


def _step_list(current: int, draft: dict | None) -> list[dict]:
    """Links are relative to /draft/{id}/<step>, where steps 2 and 3 live."""
    items = []
    for number, (label, segment) in enumerate(STEPS, start=1):
        state = (
            "current" if number == current else "done" if number < current else "todo"
        )
        # Earlier steps are links; step 1 is not, since it would abandon this draft.
        href = segment if (draft and state == "done" and number > 1) else None
        items.append({"number": number, "label": label, "state": state, "href": href})
    return items


def _isbn_problems(draft: dict | None) -> dict:
    """Live ISBN check for the review screen, so a corrected ISBN stops being flagged."""
    if not draft:
        return {}
    return {i: isbn_problem(line["isbn"]) for i, line in enumerate(draft["lines"])}


def _author_problems(draft: dict | None) -> dict:
    """Live check for the review screen: an author field that seems to hold several people."""
    if not draft:
        return {}
    return {
        i: "This seems to name more than one person. Put one person per name, "
        "separated by \u201c;\u201d."
        for i, line in enumerate(draft["lines"])
        if any(several_people(name) for name in split_authors(line.get("author")))
    }


def _render(request, template, current, draft=None, errors=None, **context):
    locked = bool(draft and drafts.is_locked(draft))
    return templates.TemplateResponse(
        request,
        template,
        {
            "steps": _step_list(current, draft),
            "draft": draft,
            "errors": errors or [],
            "locked": locked,
            "wants_invoice": drafts.wants_invoice(draft) if draft else True,
            "load": (draft.get("load") if draft else None) or new_load_state(),
            "parse": (draft.get("parse") if draft else None) or {},
            "isbn_problems": _isbn_problems(draft),
            "author_problems": _author_problems(draft),
            **context,
        },
    )


def _get_draft_or_404(draft_id: str) -> dict:
    draft = drafts.load_draft(draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    return draft


def _get_editable_draft(draft_id: str) -> dict:
    draft = _get_draft_or_404(draft_id)
    if drafts.is_locked(draft):
        raise HTTPException(
            status_code=409,
            detail="This draft was already sent to FOLIO and is read-only.",
        )
    return draft


# ---- step 1: upload ----------------------------------------------------------------


@app.get("/")
def home(request: Request):
    warm_choices(folio_client)  # background: the lists are ready by the review screen
    return _render(request, "upload.html", 1, readers=reader_choices(), chosen="")


@app.post("/upload", dependencies=[Depends(csrf_protect)])
def upload(
    request: Request,
    invoice_file: UploadFile | None = File(default=None),  # noqa: B008
    parser: str = Form(""),  # noqa: B008
    vendor_parser: str = Form(""),  # noqa: B008
):
    warm_choices(folio_client)  # background: runs while the file is read and searched

    def fail(message: str):
        return _render(
            request,
            "upload.html",
            1,
            errors=[message],
            readers=reader_choices(),
            chosen=parser,
            chosen_vendor=vendor_parser,
        )

    if not invoice_file or not invoice_file.filename:
        return fail("Choose an invoice file to upload.")
    # Staff always choose: a PDF must never go to Claude because nobody chose otherwise.
    if not parser:
        return fail("Choose how this file should be read.")
    if parser == "vendor" and not vendor_parser:
        return fail("Choose the vendor whose format this file is in.")
    reader = vendor_parser if parser == "vendor" else parser

    filename = invoice_file.filename
    contents = invoice_file.file.read()
    draft_id = drafts.new_id()

    try:
        result = parse_invoice(filename, contents, reader)
    except ParseError as error:
        if error.debug:  # a Claude failure: keep what was sent and received
            drafts.save_source(draft_id, filename, contents)
            drafts.save_debug(draft_id, error.debug)
            return fail(f"{error} (Details were saved as {draft_id}.parse.json.)")
        return fail(str(error))

    # A file with several invoices (Hogarth) makes one draft per invoice, linked together.
    parts = result.parts or [result]
    ids = [draft_id] + [drafts.new_id() for _ in parts[1:]]
    siblings = [
        {
            "id": i,
            "invoiceNo": part.invoice["vendorInvoiceNo"],
            "lines": len(part.lines),
        }
        for i, part in zip(ids, parts)
    ]
    for part_id, part in zip(ids, parts):
        drafts.save_source(part_id, filename, contents)
        if part.debug:
            drafts.save_debug(part_id, part.debug)
        draft = drafts.new_draft(
            filename,
            part.invoice,
            part.lines,
            part.charges,
            parse={
                "parser": part.parser,
                "vendorName": part.vendor_name,
                # The subtotal note made now would go stale after the first edit: the
                # review screen re-checks it live from "printedSubtotal" instead.
                "warnings": [w for w in part.warnings if w != subtotal_warning(part)],
                "printedSubtotal": part.printed_subtotal,
                "meta": part.meta,
            },
            draft_id=part_id,
        )
        if len(parts) > 1:
            draft["siblings"] = siblings
        drafts.save_draft(draft)
    return redirect_with_query_params(f"draft/{draft_id}/review")


@app.get("/draft/{draft_id}/source")
def source_file(draft_id: str):
    """The uploaded file, so a person can compare it with what was read from it."""
    draft = _get_draft_or_404(draft_id)
    path = drafts.source_path(draft_id)
    if path is None:
        raise HTTPException(status_code=404, detail="The original file was not kept.")
    media_types = {
        ".pdf": "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    return FileResponse(
        path,
        media_type=media_types.get(path.suffix, "application/octet-stream"),
        filename=draft["sourceFile"],
        content_disposition_type="inline",
    )


# ---- the review screen -------------------------------------------------------------

# Starlette refuses forms with more than 1000 fields by default, and this form has one
# field per column per line (isbn, title, author, publisher, quantity, price, fund,
# choice, and a restore box for a removed line). A 153-line invoice is over 1300 fields.
#
# The shared csrf_protect dependency is what parses the form first, with that default
# limit, and it runs before our handler. So this app parses the form itself first with a
# limit that fits an invoice. Starlette keeps the parsed form on the request, so the shared
# CSRF check then reuses it. The shared module is left alone, since the limit protects
# every other app.
MAX_LINES = 2000
FIELDS_PER_LINE = 9
MAX_FORM_FIELDS = MAX_LINES * FIELDS_PER_LINE + 50  # +50: action, csrf token, spare


async def csrf_protect_large_form(request: Request) -> None:
    if request.headers.get("content-type", "").startswith(
        "application/x-www-form-urlencoded"
    ):
        await request.form(max_fields=MAX_FORM_FIELDS)
    await csrf_protect(request)


# What applies to the whole order. "invoice" holds both the order's settings and the
# invoice's; the invoice number and date only matter when an invoice is wanted.
DEFAULT_FIELDS = (
    "vendorCode",
    "fundCode",
    "selector",
    "currency",
    "vendorInvoiceNo",
    "invoiceDate",
    "adminNote1",  # both go on every new instance
    "adminNote2",
    "statisticalCodeId",  # goes on every new instance; blank = folio_defaults' code
)


def _apply_defaults_form(draft: dict, form) -> None:
    for key in DEFAULT_FIELDS:
        draft["invoice"][key] = str(form.get(key, "")).strip()
    draft["createInvoice"] = "createInvoice" in form  # an unticked box is not sent


def _one_line(value) -> str:
    """A box that wraps can still hold a typed line break: FOLIO gets one line."""
    return " ".join(str(value or "").split())


def _apply_lines_form(draft: dict, form) -> None:
    """Copies what the user typed into the draft."""
    for i, line in enumerate(draft["lines"]):
        for key in ("isbn", "title", "author"):
            line[key] = _one_line(form.get(f"{key}_{i}", ""))
        # The same rules as at upload, so they still hold after an edit
        line["isbn"] = isbn_without_hyphens(line["isbn"])
        line["author"] = "; ".join(split_authors(line["author"]))
        line["quantity"] = str(form.get(f"quantity_{i}", "")).strip()
        line["price"] = str(form.get(f"price_{i}", "")).strip()
        line["fundCode"] = str(
            form.get(f"fund_{i}", "")
        ).strip()  # blank = the default fund
        _apply_details_form(line, form, i)


def _apply_details_form(line: dict, form, i: int) -> None:
    """
    The line's publication fields: publisher, place, year, pages and languages.
    A field the page did not send is left as it was.
    """
    for key in ("publisher", "place", "year", "pages"):
        if f"{key}_{i}" in form:
            line[key] = optional_text(_one_line(form.get(f"{key}_{i}")))
    if f"location_{i}" in form:  # a FOLIO location code; blank = the default location
        line["location"] = _one_line(form.get(f"location_{i}")).upper()
    if f"languages_{i}" in form:
        codes, unknown = language_codes(optional_text(form.get(f"languages_{i}")))
        line["languages"] = codes
        line["languagesUnknown"] = unknown


def _apply_removals(draft: dict, form) -> None:
    """
    The trash button posts action=remove_<line index>; a ticked "Restore" box posts
    restore_<line index>. A line is only ever marked, never deleted from the draft, so
    every other line keeps its position, its invoice number and its FOLIO record ids.
    """
    for i, line in enumerate(draft["lines"]):
        if f"restore_{i}" in form:
            line["removed"] = False
    match = re.fullmatch(r"remove_([0-9]+)", str(form.get("action", "")))
    if match and int(match.group(1)) < len(draft["lines"]):
        draft["lines"][int(match.group(1))]["removed"] = True


def _anchor_near(draft: dict, index: int) -> str:
    """
    The page address of the nearest line still showing, so that removing or restoring a
    line in a long list does not throw the user back to the top.
    """
    lines = draft["lines"]
    if index >= len(lines):  # a request for a line that does not exist
        return ""
    after = [j for j in range(index, len(lines)) if not lines[j].get("removed")]
    before = [j for j in range(index - 1, -1, -1) if not lines[j].get("removed")]
    nearest = (after or before or [None])[0]
    return "" if nearest is None else f"#line-{nearest + 1}"


def _review_errors(draft: dict) -> list[str]:
    return validate_details(draft) + validate_lines(draft)


def _folio_errors(draft: dict) -> list[str]:
    """Runs the loader's own read-only checks now, so problems show up before confirming."""
    try:
        preflight(
            draft["invoice"],
            draft["lines"],
            folio_client(),
            create_invoice=drafts.wants_invoice(draft),
        )
    except LoadError as error:
        return str(error).split(" | ")
    except Exception as error:
        logger.error(f"FOLIO preflight failed for draft {draft['id']}: {error}")
        return [f"Could not check the settings in FOLIO: {describe(error)}"]
    return []


def _statistical_code_choices(codes: list[dict], chosen: str) -> list[dict]:
    """
    The dropdown's options, [{"id", "label"}], in code order. The chosen code is always
    offered, even before FOLIO's list has loaded.
    """
    options = [
        {
            "id": code["id"],
            "label": (
                f"{code['code']} ({code['name']})" if code["name"] else code["code"]
            ),
        }
        for code in codes
    ]
    if not any(option["id"] == chosen for option in options):
        label = (
            folio_defaults.STATISTICAL_CODE_LABEL
            if chosen == folio_defaults.STATISTICAL_CODE_ID
            else chosen
        )
        options.insert(0, {"id": chosen, "label": label})
    return options


def _render_review(request: Request, draft: dict, errors: list[str] | None = None):
    lists_problem, suggestions, codes = "", [], []
    if not drafts.is_locked(draft):
        lists = load_choices(folio_client)  # never waits: see choices.py
        lists_problem = lists["problem"]
        codes = lists.get("statisticalCodes", [])
        if not draft["invoice"].get("vendorCode"):
            texts = [Path(draft["sourceFile"]).stem]
            texts.append((draft.get("parse") or {}).get("vendorName") or "")
            suggestions = suggest_vendors(texts, lists["vendors"])
    return _render(
        request,
        "review.html",
        2,
        draft,
        errors,
        lists_problem=lists_problem,
        statistical_code=statistical_code_id(draft["invoice"]),
        default_statistical_code=folio_defaults.STATISTICAL_CODE_ID,
        statistical_code_options=_statistical_code_choices(
            codes, statistical_code_id(draft["invoice"])
        ),
        vendor_suggestions=suggestions,
        reconcile=reconcile(draft),
        charges=draft.get("charges", []),
    )


@app.get("/draft/{draft_id}/review")
def review_page(request: Request, draft_id: str):
    return _render_review(request, _get_draft_or_404(draft_id))


@app.post("/draft/{draft_id}/review", dependencies=[Depends(csrf_protect_large_form)])
async def review_submit(request: Request, draft_id: str):
    draft = _get_editable_draft(draft_id)
    form = await request.form()  # already parsed by csrf_protect_large_form
    _apply_defaults_form(draft, form)
    _apply_lines_form(draft, form)

    _apply_removals(draft, form)
    action = str(form.get("action", ""))
    drafts.save_draft(draft)

    if action == "back":
        return redirect_with_query_params("../../")  # the upload screen
    if action == "next":
        errors = _review_errors(draft) or _folio_errors(draft)
        if errors:
            return _render_review(request, draft, errors)
        return redirect_with_query_params("confirm")

    anchor = ""
    removed = re.fullmatch(r"remove_([0-9]+)", action)
    if removed:
        anchor = _anchor_near(draft, int(removed.group(1)))
    restored = [i for i in range(len(draft["lines"])) if f"restore_{i}" in form]
    if restored:
        anchor = f"#line-{restored[0] + 1}"
    return redirect_with_query_params(f"review{anchor}")


@app.get("/suggest/{kind}")
def suggest(kind: str, q: str = ""):
    """What the vendor and fund boxes show as the user types: at most 15 matches."""
    if kind not in ("vendors", "funds"):
        raise HTTPException(status_code=404, detail="Unknown list")
    lists = load_choices(folio_client)  # never waits: see choices.py
    return {
        "matches": search(lists[kind], q),
        "ready": bool(lists[kind]),
        "problem": lists["problem"],
    }


# ---- the confirm screen and the load ----------------------------------------------


def _all_errors(draft: dict) -> list[str]:
    return validate_lines(draft) + validate_details(draft)


def _statistical_code_label(draft: dict) -> str:
    """'SULACQ - VR (SULACQ - vendor record)' for the confirm screen. Never waits."""
    chosen = statistical_code_id(draft["invoice"])
    for code in load_choices(folio_client).get("statisticalCodes", []):
        if code["id"] == chosen:
            return f"{code['code']} ({code['name']})" if code["name"] else code["code"]
    if chosen == folio_defaults.STATISTICAL_CODE_ID:
        return folio_defaults.STATISTICAL_CODE_LABEL
    return chosen


def _render_confirm(request: Request, draft: dict, errors: list[str] | None = None):
    errors = errors if errors is not None else _all_errors(draft)
    return _render(
        request,
        "confirm.html",
        3,
        draft,
        errors,
        summary=None if errors else summarize(draft),
        reconcile=reconcile(draft),
        charges=draft.get("charges", []),
        invoice_url=_folio_invoice_url(draft),
        folio_url=_folio_url(),
        statistical_code_label=_statistical_code_label(draft),
    )


def _folio_url() -> str:
    return (get_setting("FOLIO_URL") or "").rstrip("/")


def _folio_invoice_url(draft: dict) -> str:
    """The created invoice's page in FOLIO, or "" if there is none yet or FOLIO_URL is unset."""
    invoice_id = (draft.get("load") or {}).get("invoiceId")
    folio_url = _folio_url()
    if not invoice_id or not folio_url:
        return ""
    return f"{folio_url}/invoice/view/{invoice_id}"


REPORT_COLUMNS = (
    "Line",
    "Title",
    "ISBN",
    "PO number",
    "PO line number",
    "Instance HRID",
    "Instance link",
)


@app.get("/draft/{draft_id}/report.csv")
def load_report(draft_id: str):
    """After a load: one row per order, with its PO and its instance in FOLIO."""
    draft = _get_draft_or_404(draft_id)
    if (draft.get("load") or {}).get("state") != STATE_DONE:
        raise HTTPException(status_code=409, detail="The load has not finished yet.")
    folio_url = _folio_url()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(REPORT_COLUMNS)
    for number, line in enumerate(draft["lines"], start=1):
        if line.get("removed"):
            continue
        folio = line.get("folio", {})
        instance_id = folio.get("instanceId", "")
        writer.writerow(
            (
                number,
                line["title"],
                line["isbn"],
                folio.get("poNumber", ""),
                folio.get("poLineNumber", ""),
                folio.get("instanceHrid", ""),
                (
                    f"{folio_url}/inventory/view/{instance_id}"
                    if folio_url and instance_id
                    else ""
                ),
            )
        )
    name = re.sub(r"[^\w.-]+", "_", draft["invoice"].get("vendorInvoiceNo") or draft_id)
    return Response(
        # A byte order mark, so Excel opens Turkish and other accented titles correctly.
        "\ufeff" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="folio-report-{name}.csv"'
        },
    )


@app.get("/draft/{draft_id}/confirm")
def confirm_page(request: Request, draft_id: str):
    return _render_confirm(request, _get_draft_or_404(draft_id))


@app.post("/draft/{draft_id}/load", dependencies=[Depends(csrf_protect)])
def load_into_folio(request: Request, draft_id: str, background_tasks: BackgroundTasks):
    """The user's explicit go-ahead, and the only way a load starts."""
    draft = _get_draft_or_404(draft_id)
    load = draft.setdefault("load", new_load_state())
    if load["state"] in (STATE_RUNNING, STATE_DONE):
        raise HTTPException(status_code=409, detail=f"Load is already {load['state']}.")

    errors = _all_errors(draft)
    if errors:
        return _render_confirm(request, draft, errors)

    load.update(state=STATE_RUNNING, step="Starting", error="")
    drafts.save_draft(draft)  # saved before the response, so a double click is refused
    background_tasks.add_task(run_load, draft_id)
    return redirect_with_query_params("confirm")


@app.get("/status/{draft_id}")
def load_status(draft_id: str):
    """Polled by the confirm screen while a load runs."""
    draft = _get_draft_or_404(draft_id)
    load = draft.get("load") or new_load_state()
    return {"state": load["state"], "step": load["step"], "error": load["error"]}
