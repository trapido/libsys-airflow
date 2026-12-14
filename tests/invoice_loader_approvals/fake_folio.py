"""
A small in-memory stand-in for FOLIO, shaped like folioclient's get/post/put.

Not a faithful FOLIO: it only knows the endpoints folio_load.py uses. What it does
reproduce is what the loader depends on: 404s for unknown ids, PO numbers handed out on
create, and opening an order giving its PO line an instance.
"""

import re

import httpx

from folioclient.exceptions import FolioResourceNotFoundError, FolioValidationError

from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults as d

VENDOR = {
    "id": "vendor-1",
    "code": "BALI",
    "paymentMethod": "Other",
    "exportToAccounting": False,
}
FUNDS = {"MIDEAST-SUL": "fund-1", "ASHENR-SUL": "fund-2"}
LOCATIONS = {"SAL3-STACKS": d.LOCATION_ID, "GRE-STACKS": "loc-green"}


def _http_error(cls, status: int, text: str = ""):
    request = httpx.Request("GET", "http://folio.test")
    return cls(
        "fake",
        request=request,
        response=httpx.Response(status, text=text, request=request),
    )


def _instance_from_pol(pol: dict) -> dict:
    """Roughly what mod-orders puts in the instance it creates from a PO line."""
    publication = {}
    if pol.get("publisher"):
        publication["publisher"] = pol["publisher"]
    if pol.get("publicationDate"):
        publication["dateOfPublication"] = pol["publicationDate"]
    return {
        "id": f"new-instance-for-{pol['id']}",
        "hrid": f"in{pol['id'][:8]}",
        "_version": 1,
        "source": "FOLIO",
        "title": pol["titleOrPackage"],
        "publication": [publication] if publication else [],
        "physicalDescriptions": [],
        "languages": [],
    }


class FakeFolio:
    def __init__(self, vendors=(VENDOR,), funds=None, missing_defaults=()):
        self.vendors = list(vendors)
        self.funds = dict(FUNDS if funds is None else funds)
        self.store: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_post_once: str | None = None  # path prefix whose next POST fails
        for _, path, record_id in d.CHECKED_IDS:
            if record_id not in missing_defaults:
                self.store[f"{path}/{record_id}"] = {"id": record_id}
        self._po_counter = 0

    # -- folioclient-shaped API --------------------------------------------------

    def folio_get(self, path, key=None, query="", query_params=None, **kwargs):
        self.calls.append(("GET", path))
        if path == "/organizations/organizations":
            code = re.search(r'code=="(.*)"', query_params["query"]).group(1)
            return [v for v in self.vendors if v["code"] == code]
        if path == "/locations" and 'code=="' in (query_params or {}).get("query", ""):
            code = re.search(r'code=="(.*)"', query_params["query"]).group(1)
            return [{"id": LOCATIONS[code], "code": code}] if code in LOCATIONS else []
        if path == "/finance/funds":
            code = re.search(r'code=="(.*)"', query_params["query"]).group(1)
            return (
                [{"id": self.funds[code], "code": code}] if code in self.funds else []
            )
        if query_params and query_params.get("query", "").startswith("id=="):
            record_id = re.search(r'id=="(.*)"', query_params["query"]).group(1)
            hits = (
                [self.store[f"{path}/{record_id}"]]
                if f"{path}/{record_id}" in self.store
                else []
            )
            return {"records": hits, "totalRecords": len(hits)}
        if path not in self.store:
            raise _http_error(FolioResourceNotFoundError, 404)
        return dict(self.store[path])

    def folio_post(self, path, payload, **kwargs):
        self.calls.append(("POST", path))
        if self.fail_post_once and path.startswith(self.fail_post_once):
            self.fail_post_once = None
            raise _http_error(
                FolioValidationError,
                422,
                '{"errors":[{"message":"Fund has no budget"}]}',
            )
        record = dict(payload)
        if path == "/orders/composite-orders":
            self._po_counter += 1
            record["poNumber"] = f"2500{self._po_counter:02d}"
            record["workflowStatus"] = "Pending"
        if path == "/orders/order-lines":
            record["poLineNumber"] = f"{self._po_number(record['purchaseOrderId'])}-1"
        if path == "/invoice/invoices":
            record["folioInvoiceNo"] = "39999"
        self.store[f"{path}/{record['id']}"] = record
        return dict(record)

    def folio_put(self, path, payload, **kwargs):
        self.calls.append(("PUT", path))
        self.store[path] = dict(payload)
        if payload.get("workflowStatus") == "Open":  # opening creates the instance
            for key, record in list(self.store.items()):
                if (
                    key.startswith("/orders/order-lines/")
                    and record["purchaseOrderId"] == payload["id"]
                    and "instanceId" not in record
                ):
                    record["instanceId"] = f"new-instance-for-{record['id']}"
                    self.store[f"/inventory/instances/{record['instanceId']}"] = (
                        _instance_from_pol(record)
                    )

    # -- helpers for assertions --------------------------------------------------

    def _po_number(self, po_id):
        return self.store[f"/orders/composite-orders/{po_id}"]["poNumber"]

    def posts(self, prefix: str) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] == "POST" and c[1].startswith(prefix)]

    def created(self, path: str) -> list[dict]:
        return [v for k, v in self.store.items() if k.startswith(path + "/")]
