"""
Creates the FOLIO records for a confirmed draft.

Two stages. The second is optional (draft["createInvoice"]); without it the load
creates the orders and instances only.

  0. preflight          reads only; stops here if anything is missing
  1. ORDERS             per kept line
                        POST  /orders/composite-orders      PO (Pending)
                        POST  /orders/order-lines           its one PO line
                        PUT   /orders/composite-orders/{id} workflowStatus Open,
                                                            which makes the instance,
                                                            holdings and item
                        GET, PUT /inventory/instances/{id}  the new instance: fills
                                                            place, year, pages and
                                                            languages if still empty,
                                                            adds the statistical code
                                                            and administrative notes
  2. INVOICE (optional) POST  /invoice/invoices
                        POST  /invoice/invoice-lines        per line, linked to its PO line

Safe to run again after a failure: every record has an id computed from the draft
(payloads.make_id), and each step looks the record up before creating it. Progress is
saved to the draft once per book (and when the load stops), so the confirm page can show
where it is.
Nothing is rolled back on failure. Records already created stay in FOLIO.
"""

import logging
import re

from folioclient.exceptions import FolioResourceNotFoundError

from libsys_airflow.plugins.invoice_loader_approvals import drafts
from libsys_airflow.plugins.invoice_loader_approvals.drafts import (
    STATE_DONE,
    STATE_FAILED,
    STATE_RUNNING,
    new_load_state,
)
from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults as d
from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
    build_invoice,
    build_invoice_line,
    build_po,
    build_pol,
    fund_code_for,
    instance_with_details,
    make_id,
    statistical_code_id,
)

logger = logging.getLogger(__name__)


class LoadError(Exception):
    """The message is shown to the user as-is."""


def _cql(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def describe(error: Exception) -> str:
    """Error text for the user, including FOLIO's own explanation when it sent one."""
    response = getattr(error, "response", None)
    detail = getattr(response, "text", "") if response is not None else ""
    message = str(error)
    if detail and detail[:200] in message:
        detail = ""  # folioclient already put FOLIO's answer in the message
    return f"{message} {detail[:500]}".strip()


# ---- preflight ---------------------------------------------------------------------


def _find_one(client, path: str, key: str, code: str, label: str, problems: list):
    found = client.folio_get(
        path, key=key, query_params={"query": f'code=="{_cql(code)}"'}
    )
    if len(found) != 1:
        problems.append(f'{label} "{code}": found {len(found)} in FOLIO, expected 1.')
        return None
    return found[0]


def preflight(invoice: dict, lines: list[dict], client, create_invoice=True) -> dict:
    """
    Looks up everything the load needs. Raises one LoadError listing every problem, so
    the user can fix them all before anything is created.
    Returns {"vendor": organization record, "funds": {fund code: fund id}}.

    Without an invoice, only what orders need is checked: no payment method on the
    vendor and no invoice batch group.
    """
    problems: list[str] = []

    vendor = _find_one(
        client,
        "/organizations/organizations",
        "organizations",
        invoice["vendorCode"],
        "Vendor code",
        problems,
    )
    if create_invoice and vendor and not vendor.get("paymentMethod"):
        problems.append(f"Vendor {vendor.get('code')} has no payment method in FOLIO.")

    funds: dict[str, str] = {}
    codes = {fund_code_for(line, invoice) for line in lines if not line.get("removed")}
    for code in sorted(codes):
        fund = _find_one(client, "/finance/funds", "funds", code, "Fund code", problems)
        if fund:
            funds[code] = fund["id"]

    # Searched for (path?query=id=="..."), not fetched by id (path/id): FOLIO grants
    # these separately, and staff accounts often only have the search, which is what the
    # FOLIO UI uses. On folio-stage, GET /statistical-codes/{id} is denied while the
    # search works.
    checked = d.ORDER_CHECKED_IDS + (d.INVOICE_CHECKED_IDS if create_invoice else ())
    chosen_code = statistical_code_id(invoice)  # the one picked on the review screen
    checked = tuple(
        (label, path, chosen_code if record_id == d.STATISTICAL_CODE_ID else record_id)
        for label, path, record_id in checked
    )
    for label, path, record_id in checked:
        found = client.folio_get(
            path, query_params={"query": f'id=="{_cql(record_id)}"', "limit": 1}
        )
        if not (found or {}).get("totalRecords"):
            problems.append(
                f"Configured {label} {record_id} does not exist in this FOLIO "
                "(see folio_defaults.py)."
            )

    locations: dict[str, str] = {}  # a line's own location code -> its FOLIO id
    wanted = {
        x["location"] for x in lines if not x.get("removed") and x.get("location")
    }
    for code in sorted(wanted):
        found = _find_one(
            client, "/locations", "locations", code, "Location code", problems
        )
        if found:
            locations[code] = found["id"]

    if problems:
        raise LoadError(" | ".join(problems))
    return {"vendor": vendor, "funds": funds, "locations": locations}


# ---- steps -------------------------------------------------------------------------


def _get_or_create(client, collection_path: str, record_id: str, payload: dict) -> dict:
    """Returns the record, creating it first if FOLIO does not have it yet."""
    try:
        return client.folio_get(f"{collection_path}/{record_id}")
    except FolioResourceNotFoundError:
        return client.folio_post(collection_path, payload) or {}


def _create_order(draft: dict, i: int, ctx: dict, client) -> None:
    """One book: its PO and PO line, opened, then the new instance filled in."""
    line = draft["lines"][i]
    invoice = draft["invoice"]
    record = line.setdefault("folio", {})
    fund_id = ctx["funds"][fund_code_for(line, invoice)]
    po_id, pol_id = make_id(draft["id"], "po", i), make_id(draft["id"], "pol", i)

    po = _get_or_create(
        client, "/orders/composite-orders", po_id, build_po(po_id, ctx["vendor"]["id"])
    )
    if not po.get("poNumber"):  # the vendor title number is built from it
        raise LoadError(f"FOLIO created order {po_id} without a PO number. Retry.")
    _get_or_create(
        client,
        "/orders/order-lines",
        pol_id,
        build_pol(
            pol_id,
            po_id,
            line,
            invoice,
            ctx["vendor"],
            fund_id,
            ctx.get("locations", {}).get(line.get("location") or "", d.LOCATION_ID),
            po_number=po["poNumber"],
        ),
    )
    order = client.folio_get(f"/orders/composite-orders/{po_id}")
    if order.get("workflowStatus") != "Open":
        order["workflowStatus"] = "Open"  # opening is what creates the inventory
        client.folio_put(f"/orders/composite-orders/{po_id}", order)

    pol = client.folio_get(f"/orders/order-lines/{pol_id}")
    instance_id = pol.get("instanceId")
    if not instance_id:
        raise LoadError(
            f"FOLIO opened order {po.get('poNumber', po_id)} but made no instance for "
            "it yet. Retry in a minute."
        )
    path = f"/inventory/instances/{instance_id}"
    instance = client.folio_get(path)
    updated = instance_with_details(instance, line, invoice)
    if updated is not None:
        client.folio_put(path, updated)

    record.update(
        poId=po_id,
        poNumber=po.get("poNumber", ""),
        poLineId=pol_id,
        poLineNumber=pol.get("poLineNumber", ""),
        instanceId=instance_id,
        instanceHrid=instance.get("hrid", ""),
        opened=True,
    )


def _create_invoice(draft: dict, ctx: dict, client, save) -> None:
    invoice_id = make_id(draft["id"], "invoice")
    created = _get_or_create(
        client,
        "/invoice/invoices",
        invoice_id,
        build_invoice(invoice_id, draft["invoice"], ctx["vendor"]),
    )
    draft["load"].update(
        invoiceId=invoice_id, folioInvoiceNo=created.get("folioInvoiceNo", "")
    )
    save(draft)


def _create_invoice_line(draft: dict, i: int, ctx: dict, client) -> None:
    line = draft["lines"][i]
    invoice = draft["invoice"]
    line_id = make_id(draft["id"], "invoice-line", i)
    payload = build_invoice_line(
        line_id,
        draft["load"]["invoiceId"],
        line["folio"]["poLineId"],
        line,
        invoice,
        ctx["funds"][fund_code_for(line, invoice)],
    )
    _get_or_create(client, "/invoice/invoice-lines", line_id, payload)
    line["folio"]["invoiceLineId"] = line_id


# ---- the two stages ----------------------------------------------------------------


def _run_orders_stage(draft: dict, kept: list[int], ctx: dict, client, step) -> None:
    """Stage 1: a PO and PO line per kept line, opened so FOLIO makes the instances."""
    for n, i in enumerate(kept, start=1):
        if not draft["lines"][i].get("folio", {}).get("opened"):
            step(f"Creating order {n} of {len(kept)}")  # also saves the last book's ids
            _create_order(draft, i, ctx, client)


def _run_invoice_stage(draft: dict, kept: list[int], ctx: dict, client, step) -> None:
    """Stage 2 (optional): the invoice, and a line for each order."""
    step("Creating invoice")
    _create_invoice(draft, ctx, client, drafts.save_draft)

    for n, i in enumerate(kept, start=1):
        if not draft["lines"][i]["folio"].get("invoiceLineId"):
            step(f"Creating invoice line {n} of {len(kept)}")
            _create_invoice_line(draft, i, ctx, client)


# ---- entry point -------------------------------------------------------------------


def run_load(draft_id: str, client=None) -> None:
    """
    Runs the whole load for one confirmed draft. Meant for a background thread, so it
    never raises: success or failure is written to draft["load"] for the page to show.
    """
    draft = drafts.load_draft(draft_id)
    load = draft.setdefault("load", new_load_state())
    create_invoice = drafts.wants_invoice(draft)
    # Removed lines are skipped, but every kept line keeps its position in the draft:
    # FOLIO record ids are computed from that position, so a retry stays safe.
    kept = [i for i, x in enumerate(draft["lines"]) if not x.get("removed")]

    def step(text: str) -> None:
        logger.info(f"[{draft_id}] {text}")  # also visible in the Airflow logs
        load["step"] = text
        drafts.save_draft(draft)

    try:
        if client is None:
            from libsys_airflow.plugins.shared.folio_client import folio_client

            client = folio_client()

        load.update(state=STATE_RUNNING, error="")
        step("Checking FOLIO settings")
        ctx = preflight(
            draft["invoice"],
            draft["lines"],
            client,
            create_invoice=create_invoice,
        )

        _run_orders_stage(draft, kept, ctx, client, step)
        if create_invoice:
            _run_invoice_stage(draft, kept, ctx, client, step)

        load.update(state=STATE_DONE, step="Done")
    except (
        Exception
    ) as error:  # background thread: record the failure instead of raising
        logger.exception(f"Loading draft {draft_id} into FOLIO failed")
        load.update(state=STATE_FAILED, error=re.sub(r"\s+", " ", describe(error)))
    finally:
        drafts.save_draft(draft)
