"""
Inventory loader: upload a spreadsheet, review every row, then create the FOLIO
instance, holdings and item for each row.

Routes
    GET  /         upload page (runs the preflight check first)
    POST /review   reads the spreadsheet and shows the review screen
    POST /create   creates ONE row (instance -> holdings -> item); called once per row by
                   the review page, which shows progress and pauses after the first failed
                   row so a common cause does not leave a record behind for every row

The app keeps no state between requests: the review page holds the rows and sends them
back one at a time.

FOLIO access follows the rest of the repo: every request calls the shared
``folio_client()`` helper for its own client (as circ_rules_tester_view does). Login
problems are caught in folio_data.reference_data as ``FolioError`` / ``httpx.HTTPError``;
a failure while creating a row
is caught broadly and reported for that row (as sdr/helpers.py does). Endpoints: the
instance is created with POST /instance-storage/instances and the holdings with POST
/holdings-storage/holdings (mod-inventory has no way to create holdings); the item with
POST /inventory/items, which takes nested objects (see records.build_item).
"""

import logging
import pathlib
import time
import uuid
from typing import Any

from airflow.sdk import Variable
from fastapi import Depends, FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import create_model

from libsys_airflow.plugins.shared.auth import require_view_access
from libsys_airflow.plugins.shared.csrf import CSRFCookieMiddleware, csrf_protect
from libsys_airflow.plugins.shared.folio_client import folio_client
from libsys_airflow.plugins.shared.login_redirect import install_login_redirect
from libsys_airflow.plugins.shared.utils import plugin_templates

from libsys_airflow.plugins.inventory_loader import mappings as m
from libsys_airflow.plugins.inventory_loader.folio_data import (
    dropdown_options,
    location_ids_by_name,
    reference_data,
)
from libsys_airflow.plugins.inventory_loader.records import (
    build_holdings,
    build_instance,
    build_item,
)
from libsys_airflow.plugins.inventory_loader.spreadsheet import read_rows

app = FastAPI(
    openapi_url=None,
    dependencies=[Depends(require_view_access("Inventory Loader"))],
)
install_login_redirect(app)
app.add_middleware(CSRFCookieMiddleware)

logger = logging.getLogger(__name__)

templates = plugin_templates(
    pathlib.Path(__file__).resolve().parent, "inventory_loader"
)
templates.env.globals.update(  # for the shared templates/wizard_base.html
    wizard_title="Inventory Loader",
    wizard_background='#0a7f95 url("background.jpg") center / cover fixed no-repeat',
)

# One row as sent by the review page: the spreadsheet fields plus the selected ids.
_row_fields: dict[str, Any] = {
    name: (str, "") for name in [*m.COLUMNS.values(), *(s.key for s in m.SELECTORS)]
}
RowIn = create_model("RowIn", **_row_fields)

BACKGROUND_IMAGE = pathlib.Path(__file__).resolve().parent / "static" / "background.jpg"


_reference_cache: dict = {}  # see folio_data.reference_data; clear it in tests


def _check_folio():
    """Reference data from FOLIO (cached for a few minutes) and the preflight problems."""
    return reference_data(
        lambda: folio_client(), _reference_cache, m.REFERENCE_CACHE_SECONDS
    )


@app.get("/background.jpg")
def background():
    return FileResponse(
        BACKGROUND_IMAGE,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.get("/")
def home(request: Request):
    _, problems = _check_folio()
    return templates.TemplateResponse(request, "index.html", {"problems": problems})


@app.post("/review", dependencies=[Depends(csrf_protect)])
def review(
    request: Request,
    upload_file: UploadFile | None = File(default=None),  # noqa: B008
):
    def back_to_upload(message):
        return templates.TemplateResponse(
            request, "index.html", {"problems": [], "message": message}
        )

    if upload_file is None or not upload_file.filename:
        return back_to_upload("Please choose an Excel file")

    started = time.monotonic()
    data, problems = _check_folio()
    if problems:
        return templates.TemplateResponse(request, "index.html", {"problems": problems})

    try:
        rows = read_rows(upload_file.file)
    except ValueError as error:
        return back_to_upload(str(error))
    if not rows:
        return back_to_upload("No data rows found in the spreadsheet")

    # The collection name at the top starts as the first row's value. A row whose own value
    # differs is "locked": editing the default at the top will not overwrite it.
    collection_default = rows[0]["collection_name"]

    # The location name from the spreadsheet wins over the default at the top of the page.
    location_ids = location_ids_by_name(data)
    for row in rows:
        row["collection_locked"] = row["collection_name"] != collection_default
        for selector in m.SELECTORS:
            if selector.per_row:
                row[selector.key] = selector.default_id
        sheet_location = location_ids.get(row["location_name"].strip().upper())
        row["location_locked"] = bool(sheet_location)
        if sheet_location:
            row["location_id"] = sheet_location
        elif row["location_name"]:
            row["location_warning"] = (
                f"Location name '{row['location_name']}' was not found in FOLIO; "
                "the default location is selected."
            )

    options = dropdown_options(data)
    selectors = [
        {
            "key": s.key,
            "label": s.label,
            "per_row": s.per_row,
            "default_id": s.default_id,
            "options": options[s.key],
        }
        for s in m.SELECTORS
    ]
    # The per-row dropdowns hold only their selected option when the page loads, and get the
    # full list from `row_options` when someone opens them. Sending ~700 options with every
    # row made the page about 100 KB per row.
    row_options = {s.key: options[s.key] for s in m.SELECTORS if s.per_row}
    labels = {
        key: {option["id"]: option["label"] for option in choices}
        for key, choices in row_options.items()
    }
    response = templates.TemplateResponse(
        request,
        "review.html",
        {
            "rows": rows,
            "row_options": row_options,
            "labels": labels,
            "collection_default": collection_default,
            "location_warnings": [
                r["row_number"] for r in rows if r.get("location_warning")
            ],
            "location_header": next(
                h for h, f in m.COLUMNS.items() if f == "location_name"
            ),
            "selectors": selectors,
            "text_fields": m.ROW_TEXT_FIELDS,
            "required": m.REQUIRED_FIELDS,
            "folio_url": Variable.get("FOLIO_URL", "").rstrip("/"),
            "filename": upload_file.filename,
        },
    )
    logger.info(
        "Inventory loader: review page for %d rows, %.2f MB, ready in %.1fs",
        len(rows),
        len(response.body) / 1e6,
        time.monotonic() - started,
    )
    return response


@app.post("/create", dependencies=[Depends(csrf_protect)])
def create_row(row: RowIn):  # type: ignore[valid-type]
    """Create the instance, holdings and item for one row. Nothing is rolled back on failure."""
    data = row.model_dump()  # type: ignore[attr-defined]
    instance_id, holdings_id = str(uuid.uuid4()), str(uuid.uuid4())
    result = {
        "title": data["title"],
        "barcode": data["barcode"],
        "instance_id": None,
        "hrid": None,
        "status": "created",
        "error": None,
    }
    stage = "FOLIO login"
    try:
        client = folio_client()
        stage = "instance"
        client.folio_post(
            "/instance-storage/instances", build_instance(data, instance_id)
        )
        result["instance_id"] = instance_id
        stage = "instance hrid lookup"
        result["hrid"] = client.folio_get(f"/instance-storage/instances/{instance_id}")[
            "hrid"
        ]
        stage = "holdings"
        client.folio_post(
            "/holdings-storage/holdings", build_holdings(data, holdings_id, instance_id)
        )
        stage = "item"
        client.folio_post("/inventory/items", build_item(data, holdings_id))
    except Exception as error:  # report this row and carry on, as sdr/helpers.py does
        result["status"] = "failed"
        result["error"] = f"{stage} step failed: {error}"
    return result
