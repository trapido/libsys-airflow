"""
Matching invoice lines to the FOLIO orders they pay for, and the FOLIO invoice made from
the matched lines. The orders and instances already exist; nothing here creates them.

A line's order reference is a PO line number ("318842-1", "512983F16-2") or a PO
number ("409716", "512983F16": letters and digits, as FOLIO allows), which means that
PO's first line ("409716-1"). Nothing else is tried: a reference FOLIO
does not have is flagged for staff to correct or remove.

    GET  /organizations/organizations?query=code==...   the vendor
    GET  /orders/order-lines?query=poLineNumber==...    the PO lines, many per request
    GET  /orders/composite-orders?query=id==...         their POs, for the vendor check
    GET  /finance/funds?query=fundStatus=="Active"      the fund dropdown
    POST /invoice/invoices, /invoice/invoice-lines      the invoice, left Open
"""

import re
import uuid

from folioclient.exceptions import FolioResourceNotFoundError

from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults as d

TAGS = {"tagList": ["invoice-loader"]}  # lets staff find what this tool created
BATCH = 25  # PO line numbers per FOLIO query
PAID = {"Fully Paid": "already fully paid", "Partially Paid": "already partly paid"}


def _cql(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def po_line_number(reference: str) -> str:
    """
    '409716' -> '409716-1'; '512983F16' -> '512983F16-1'; '318842-1' kept; '' for anything
    that cannot be a FOLIO PO number (1-22 letters and digits), so nothing is looked up.
    """
    value = re.sub(r"\s+", "", reference or "").upper()
    if re.fullmatch(r"[A-Z0-9]{1,22}-\d+", value):
        return value
    if re.fullmatch(r"[A-Z0-9]{1,22}", value):
        return f"{value}-1"
    return ""


def find_vendor(client, code: str) -> dict | None:
    found = client.folio_get(
        "/organizations/organizations",
        key="organizations",
        query_params={"query": f'code=="{_cql(code)}"', "limit": 2},
    )
    return found[0] if len(found or []) == 1 else None


def _many(client, path: str, key: str, field: str, values: list[str]) -> list[dict]:
    """Records whose field is one of the values, BATCH values per request."""
    records: list[dict] = []
    for start in range(0, len(values), BATCH):
        chunk = values[start : start + BATCH]
        query = " or ".join(f'{field}=="{_cql(v)}"' for v in chunk)
        records += (
            client.folio_get(
                path, key=key, query_params={"query": query, "limit": len(chunk) * 2}
            )
            or []
        )
    return records


def match_lines(client, lines: list[dict], vendor: dict | None) -> None:
    """
    Sets line["match"] on every line that is not removed:
      {"polNumber", "polId", "title", "funds", "problem", "warning"}
    "problem" (the line cannot go on the invoice) when the reference is missing or FOLIO
    has no such PO line, or the order is another vendor's; "warning" (it can) when the PO
    line is already paid.
    """
    kept = [line for line in lines if not line.get("removed")]
    numbers = sorted({po_line_number(x.get("orderRef", "")) for x in kept} - {""})
    pols = {
        p["poLineNumber"]: p
        for p in _many(
            client, "/orders/order-lines", "poLines", "poLineNumber", numbers
        )
    }
    po_ids = sorted({p["purchaseOrderId"] for p in pols.values()})
    vendors = {
        po["id"]: po.get("vendor")
        for po in _many(
            client, "/orders/composite-orders", "purchaseOrders", "id", po_ids
        )
    }

    for line in kept:
        reference = (line.get("orderRef") or "").strip()
        number = po_line_number(reference)
        pol = pols.get(number)
        result = {"polNumber": number, "polId": "", "title": "", "funds": []}
        result.update(problem="", warning="")
        if not reference:
            result["problem"] = "No order number: enter the PO or PO line number."
        elif not number:
            result["problem"] = (
                f"“{reference}” is not a PO number (409716, 512983F16) or PO line "
                "number (409716-1)."
            )
        elif pol is None:
            result["problem"] = f"FOLIO has no PO line {number}."
        else:
            order_vendor = vendors.get(pol["purchaseOrderId"])
            result.update(
                polId=pol["id"],
                title=pol.get("titleOrPackage", ""),
                funds=[f.get("code", "") for f in pol.get("fundDistribution", [])],
            )
            if vendor and order_vendor and order_vendor != vendor["id"]:
                result["problem"] = (
                    f"PO line {number} is another vendor's order, not {vendor['code']}."
                )
            if pol.get("paymentStatus") in PAID:
                result["warning"] = (
                    f"PO line {number} is {PAID[pol['paymentStatus']]} in FOLIO."
                )
        line["match"] = result


def active_funds(client) -> list[dict]:
    """Every active fund, by code: the choices of the review screen's fund dropdown."""
    funds = client.folio_get(
        "/finance/funds",
        key="funds",
        query_params={"query": 'fundStatus=="Active" sortBy code', "limit": 5000},
    )
    return [{"id": f["id"], "code": f["code"]} for f in funds or [] if f.get("code")]


# ---- the invoice --------------------------------------------------------------------------


def make_id(seed: str, kind: str, index: int = 0) -> str:
    """The same review (seed) always makes the same ids, so a retry adds nothing twice."""
    return str(uuid.uuid5(d.NAMESPACE, f"matching:{seed}:{kind}:{index}"))


def build_invoice(invoice_id: str, header: dict, vendor: dict) -> dict:
    """POST /invoice/invoices: Open, in the invoice's own currency (FOLIO converts)."""
    return {
        "id": invoice_id,
        "vendorId": vendor["id"],
        "vendorInvoiceNo": header["invoiceNumber"],
        "invoiceDate": f"{header['invoiceDate']}T00:00:00.000+00:00",
        "currency": header["currency"],
        "paymentMethod": vendor["paymentMethod"],
        "exportToAccounting": vendor.get("exportToAccounting", False),
        "status": "Open",
        "source": "API",
        "batchGroupId": d.BATCH_GROUP_ID,
        "acqUnitIds": [d.ACQUISITIONS_UNIT_ID],
        "tags": TAGS,
    }


FUND_FIELDS = (
    "code",
    "fundId",
    "distributionType",
    "value",
    "encumbrance",
    "expenseClassId",
)


def build_invoice_line(
    line_id: str, invoice_id: str, line: dict, pol: dict, fund: dict | None = None
) -> dict:
    """
    POST /invoice/invoice-lines, linked to the PO line. Paid from the PO line's own funds
    (its fund distribution, encumbrance included, so FOLIO releases it), or all from the
    fund staff chose on the review screen.
    """
    if fund:
        distributions = [
            {
                "code": fund["code"],
                "fundId": fund["id"],
                "distributionType": "percentage",
                "value": 100,
            }
        ]
    else:
        distributions = [
            {k: f[k] for k in FUND_FIELDS if f.get(k) is not None}
            for f in pol.get("fundDistribution", [])
        ]
    quantity = int(line.get("quantity") or 1)
    return {
        "id": line_id,
        "invoiceId": invoice_id,
        "poLineId": pol["id"],
        "description": pol.get("titleOrPackage") or line.get("title", ""),
        "invoiceLineStatus": "Open",
        "quantity": quantity,
        "subTotal": round(float(line["price"]) * quantity, 2),
        "releaseEncumbrance": True,
        "fundDistributions": distributions,
    }


def _get_or_create(client, path: str, record_id: str, payload: dict) -> dict:
    try:
        return client.folio_get(f"{path}/{record_id}")
    except FolioResourceNotFoundError:
        return client.folio_post(path, payload) or {}


def create_invoice(client, seed: str, header: dict, vendor: dict, lines: list[dict]):
    """
    The invoice and a line for each kept line, all matched (checked by the caller). Safe
    to run again for the same review: every id comes from the seed. Returns the invoice.
    """
    chosen = any(x.get("fundCode") for x in lines if not x.get("removed"))
    funds = {f["code"]: f for f in active_funds(client)} if chosen else {}
    invoice_id = make_id(seed, "invoice")
    invoice = _get_or_create(
        client,
        "/invoice/invoices",
        invoice_id,
        build_invoice(invoice_id, header, vendor),
    )
    for index, line in enumerate(lines):
        if line.get("removed"):
            continue
        pol = client.folio_get(f"/orders/order-lines/{line['match']['polId']}")
        line_id = make_id(seed, "invoice-line", index)
        _get_or_create(
            client,
            "/invoice/invoice-lines",
            line_id,
            build_invoice_line(
                line_id, invoice_id, line, pol, funds.get(line.get("fundCode") or "")
            ),
        )
    return {**invoice, "id": invoice_id}
