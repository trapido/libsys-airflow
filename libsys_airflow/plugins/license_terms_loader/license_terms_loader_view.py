"""
License Terms Loader: upload one tab of the License Terms Checklist (downloaded as CSV),
review its terms, choose the FOLIO license, and save the terms into that license.

Routes
    GET  /                upload page
    POST /review          reads the CSV and shows every term, with what will be saved
    GET  /suggest?q=...   licenses whose name contains q (the review page's search box);
                          a pasted license UUID or FOLIO link finds that license
    POST /save            writes the terms into the chosen license, then shows the result

The app keeps no state between requests: the review page sends the CSV back with the
license chosen, and /save reads and checks it again. FOLIO is this Airflow's own (the
shared folio_client()), like every other plugin: test Airflow writes to test FOLIO.
"""

import base64
import logging
import pathlib

from airflow.sdk import Variable
from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from folioclient.exceptions import FolioResourceNotFoundError

from libsys_airflow.plugins.license_terms_loader import folio_licenses as folio
from libsys_airflow.plugins.license_terms_loader.terms import (
    build_properties,
    read_csv,
    read_terms,
    tab_name,
)
from libsys_airflow.plugins.shared.auth import require_view_access
from libsys_airflow.plugins.shared.csrf import CSRFCookieMiddleware, csrf_protect
from libsys_airflow.plugins.shared.folio_client import folio_client
from libsys_airflow.plugins.shared.login_redirect import install_login_redirect
from libsys_airflow.plugins.shared.utils import plugin_templates

app = FastAPI(
    openapi_url=None,
    dependencies=[Depends(require_view_access("License Terms Loader"))],
)
install_login_redirect(app)
app.add_middleware(CSRFCookieMiddleware)

logger = logging.getLogger(__name__)

templates = plugin_templates(
    pathlib.Path(__file__).resolve().parent, "license_terms_loader"
)
templates.env.globals["wizard_title"] = (
    "License Terms Loader"  # templates/wizard_base.html
)

MAX_BYTES = 5 * 1024 * 1024  # one tab is a few kilobytes


def _folio_link(license_id: str) -> str:
    base = (Variable.get("FOLIO_URL", "") or "").rstrip("/")
    return f"{base}/licenses/{license_id}" if base else ""


@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {})


def _review(request, filename: str, contents: bytes, terms: list[dict], **extra):
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "filename": filename,
            "csv": base64.b64encode(contents).decode("ascii"),
            "terms": terms,
            "saved_count": sum(t["saved"] for t in terms),
            "search_hint": tab_name(filename),
            **extra,
        },
    )


@app.post("/review", dependencies=[Depends(csrf_protect)])
def review(
    request: Request,
    upload_file: UploadFile | None = File(default=None),  # noqa: B008
):
    def back(message):
        return templates.TemplateResponse(request, "index.html", {"message": message})

    if upload_file is None or not upload_file.filename:
        return back("Choose the CSV file of one checklist tab.")
    if not upload_file.filename.lower().endswith(".csv"):
        return back(
            "The file must be a CSV: in Google Sheets, open the license's tab and use "
            "File → Download → Comma-separated values (.csv)."
        )
    contents = upload_file.file.read(MAX_BYTES + 1)
    if len(contents) > MAX_BYTES:
        return back("The file is larger than 5 MB, which is far more than one tab.")
    terms = read_terms(read_csv(contents))
    if not any(t["saved"] for t in terms):
        return back(
            "No terms with a Y, S, N or N/A value were found from row 4 on. Is this a "
            "License Terms Checklist tab, downloaded as CSV?"
        )
    return _review(request, upload_file.filename, contents, terms)


@app.get("/suggest")
def suggest(q: str = ""):
    """What the license box shows as staff type: at most 15 licenses, by name."""
    text = q.strip()
    if len(text) < 2:
        return {"matches": [], "problem": ""}
    try:
        client = folio_client()
        pasted = folio.license_id_in(text)
        if pasted:
            found = folio.get_license(client, pasted)
            return {
                "matches": [
                    {"id": found["id"], "name": found.get("name", ""), "status": ""}
                ],
                "problem": "",
            }
        return {"matches": folio.search(client, text), "problem": ""}
    except FolioResourceNotFoundError:
        return {"matches": [], "problem": "No license has that id."}
    except Exception as error:  # FOLIO unreachable, login failed, ...
        logger.warning("License search failed: %s", error)
        return {"matches": [], "problem": f"FOLIO could not be searched: {error}"}


@app.post("/save", dependencies=[Depends(csrf_protect)])
def save(
    request: Request,
    csv: str = Form(""),  # noqa: B008
    filename: str = Form(""),  # noqa: B008
    license_id: str = Form(""),  # noqa: B008
    license_search: str = Form(""),  # noqa: B008
):
    try:
        contents = base64.b64decode(csv, validate=True)
    except ValueError:  # includes base64's binascii.Error
        return templates.TemplateResponse(
            request, "index.html", {"message": "Please upload the CSV again."}
        )

    terms = read_terms(read_csv(contents))

    def again(message):
        return _review(
            request,
            filename,
            contents,
            terms,
            error=message,
            license_search=license_search,
        )

    chosen = folio.license_id_in(license_id) or folio.license_id_in(license_search)
    if not chosen:
        return again("Choose the license from the list (or paste its FOLIO link).")

    try:
        client = folio_client()
        license_data = folio.get_license(client, chosen)
        properties, problems = build_properties(
            terms, folio.definitions(client), license_data.get("customProperties") or {}
        )
        if problems:
            return again("Nothing was saved. " + " ".join(problems))
        if not properties:
            return again("There is nothing to save: no term has a value FOLIO takes.")
        folio.save(client, license_data, properties)
    except FolioResourceNotFoundError:
        return again("FOLIO has no license with that id. Choose it from the list.")
    except Exception as error:
        logger.error("Saving license terms to %s failed: %s", chosen, error)
        return again(f"FOLIO did not save the terms: {error}")

    logger.info(
        "License Terms Loader: saved %d term(s) to license %s from %s",
        len(properties),
        chosen,
        filename,
    )
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "license_name": license_data.get("name", chosen),
            "license_link": _folio_link(chosen),
            "saved": [t for t in terms if t["saved"]],
            "not_saved": [t for t in terms if not t["saved"]],
            "filename": filename,
        },
    )
