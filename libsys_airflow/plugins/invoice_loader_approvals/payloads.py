"""
Builds the JSON bodies sent to FOLIO. No network calls here, so every field can be read
and tested without a FOLIO.

One invoice line becomes one PO with one PO line (the pattern in the sample records),
then one invoice line that points at that PO line.

Input is the reviewed draft (see drafts.py). Fields that arrive as form text, such as
quantity and price, are converted here.
"""

import re
import uuid

from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults as d

TAGS = {"tagList": [d.TAG]}


# Same pattern used in plugins/data_exports/marc/transformer.py
ISBN_REGEX = re.compile(r"^(?=(?:\d){9}[\dX](?:(?:\D*\d){3})?$)(?:[\dX]{10}|\d{13})$")


def clean_isbn(raw: str | None) -> str:
    """'978-1-234 56789-7' -> '9781234567897'. Returns '' if not a valid ISBN shape."""
    value = re.sub(r"[\s-]", "", raw or "").upper()
    return value if ISBN_REGEX.match(value) else ""


def make_id(draft_id: str, kind: str, index: int = 0) -> str:
    """Same draft + kind + line always gives the same id, which makes retries safe."""
    return str(uuid.uuid5(d.NAMESPACE, f"{draft_id}:{kind}:{index}"))


def fund_code_for(line: dict, invoice: dict) -> str:
    return line.get("fundCode") or invoice["fundCode"]


def build_po(po_id: str, vendor_id: str) -> dict:
    """POST /orders/composite-orders. FOLIO assigns the PO number."""
    return {
        "id": po_id,
        "vendor": vendor_id,
        "orderType": "One-Time",
        "reEncumber": True,
        "acqUnitIds": [d.ACQUISITIONS_UNIT_ID],
        "billTo": d.BILL_TO_ID,
        "shipTo": d.SHIP_TO_ID,
        "tags": TAGS,
    }


def vendor_title_number(vendor: dict, po_number: str) -> str:
    """'BALI-SUL' and PO 256991 -> 'BALI256991'."""
    return re.sub(r"-SUL$", "", vendor["code"], flags=re.IGNORECASE) + str(po_number)


def build_pol(
    pol_id: str,
    po_id: str,
    line: dict,
    invoice: dict,
    vendor: dict,
    fund_id: str,
    location_id: str = d.LOCATION_ID,
    po_number: str = "",
) -> dict:
    """
    POST /orders/order-lines. No instanceId: FOLIO makes a new instance from this line
    when the order opens.

    Reference numbers: a "Vendor title number" on every order, the vendor code without
    "-SUL" and the order's PO number ("BALI256991"): unique, as FOLIO never reuses a PO
    number, and the same on a retry, which finds the same PO. And, when there is an
    invoice, a "Vendor internal number": the vendor code and the invoice number.
    """
    quantity = int(line["quantity"])
    price = float(line["price"])
    isbn = clean_isbn(line["isbn"])
    code = fund_code_for(line, invoice)

    pol = {
        "id": pol_id,
        "purchaseOrderId": po_id,
        "titleOrPackage": line["title"],
        "acquisitionMethod": d.ACQUISITION_METHOD_ID,
        "orderFormat": "Physical Resource",
        "source": "User",
        "cost": {
            "listUnitPrice": price,
            "currency": invoice["currency"],
            "quantityPhysical": quantity,
        },
        "physical": {
            "createInventory": d.INVENTORY_TO_CREATE,
            "materialType": d.MATERIAL_TYPE_ID,
            "volumes": [],  # required by the PO line schema, even when empty
        },
        "locations": [
            {
                "locationId": location_id,
                "quantity": quantity,
                "quantityPhysical": quantity,
            }
        ],
        "fundDistribution": [
            {
                "code": code,
                "fundId": fund_id,
                "distributionType": "percentage",
                "value": 100.0,
            }
        ],
        "tags": TAGS,
    }
    references = []
    if po_number:
        references.append(
            {
                "refNumber": vendor_title_number(vendor, po_number),
                "refNumberType": d.VENDOR_TITLE_NUMBER_TYPE,
            }
        )
    if invoice.get("vendorInvoiceNo"):  # an order made without an invoice has none
        references.append(
            {
                "refNumber": f"{vendor['code']}{invoice['vendorInvoiceNo']}",
                "refNumberType": d.VENDOR_REFERENCE_TYPE,
            }
        )
    if references:
        pol["vendorDetail"] = {"referenceNumbers": references}
    if isbn:
        pol["details"] = {
            "productIds": [
                {"productId": isbn, "productIdType": d.ISBN_IDENTIFIER_TYPE_ID}
            ]
        }
    authors = split_authors(line.get("author"))
    if authors:
        pol["contributors"] = [
            {"contributor": author, "contributorNameTypeId": d.PERSONAL_NAME_TYPE_ID}
            for author in authors
        ]
    if line.get("publisher"):
        pol["publisher"] = line["publisher"]
    if line.get("year"):
        pol["publicationDate"] = line["year"]
    if invoice.get("selector"):
        pol["selector"] = invoice["selector"]
    return pol


def statistical_code_id(invoice: dict) -> str:
    """The code chosen on the review screen; folio_defaults' code until one is chosen."""
    return (invoice.get("statisticalCodeId") or "").strip() or d.STATISTICAL_CODE_ID


# Not part of anyone's name: "(Ed.)", "(Eds.)", "et al." (Hogarth: "Eth al"), "a kol."
_NOT_A_NAME = re.compile(
    r"\(\s*eds?\.?\s*\)|,?\s*\b(?:et|eth)\.?\s+al\b\.?|\ba kol\b\.?", re.IGNORECASE
)


# The hyphen and the dashes vendors type in its place
_HYPHENS = str.maketrans("", "", "-\u2010\u2011\u2012\u2013\u2014\u2212")


def isbn_without_hyphens(value) -> str:
    """'978-80-7601-900-3' -> '9788076019003'. The rule for every reader."""
    return str(value or "").translate(_HYPHENS).strip()


def capitalize_first(name: str) -> str:
    """'van der Watt, Jan' -> 'Van der Watt, Jan': only the first letter is changed."""
    for i, char in enumerate(name):
        if char.lower() != char.upper():  # a letter with a capital ('ʻ' has none)
            return name[:i] + char.upper() + name[i + 1 :]
    return name


def clean_author(name) -> str:
    """
    One person's name as FOLIO gets it, for every reader: editor marks removed, and the
    first letter of the surname and of the first name a capital.
    'van der Watt, jan (Ed.)' -> 'Van der Watt, Jan'.
    """
    name = " ".join(_NOT_A_NAME.sub("", str(name or "")).split()).strip(" ,;")
    surname, comma, given = name.partition(",")
    # "Surname, Given": the first letter of each part ("Oluwafemi, ilesanmi B")
    return capitalize_first(surname) + comma + capitalize_first(given)


def split_authors(value) -> list[str]:
    """
    'Aydın, Meltem; Aydın, Lokman' -> ['Aydın, Meltem', 'Aydın, Lokman']: one FOLIO
    contributor each, one person each. Only a semicolon separates people; a comma is
    part of a name ('Surname, Forename'). Editor marks and "et al." are removed; blank
    parts and repeats are dropped.
    """
    authors: list[str] = []
    for part in str(value or "").split(";"):
        name = clean_author(part)
        if name and name not in authors:
            authors.append(name)
    return authors


def several_people(name: str) -> bool:
    """
    One name that probably holds more than one person: it has '&' or 'and', or more
    than one comma ('Surname, Given' has one). Shown on the review screen, not blocked:
    some organizations' names have "and" in them.
    """
    return bool(re.search(r"&|\band\b", name, re.IGNORECASE)) or name.count(",") >= 2


def pages_as_sent(value: str) -> str:
    """'476' -> '476 pages' (as staff write it); anything else is kept as written."""
    value = str(value or "").strip()
    return f"{value} pages" if value.isdigit() else value


def instance_with_details(instance: dict, line: dict, invoice: dict) -> dict | None:
    """
    PUT /inventory/instances/{id}, for the instance FOLIO made when the order opened.

    Fills only what is still empty, in the shape staff use (see the sample BALI instance):
      publication[0]         publisher, place, dateOfPublication, role "Publication"
      physicalDescriptions   ["476 pages"]
      languages              ["tur"], or ["tur", "eng"] for a book in two languages
    and adds what is missing from:
      statisticalCodeIds     the code chosen on the review screen (statistical_code_id)
      administrativeNotes    the order's two notes, from the review screen
    Never overwrites or repeats a value, so running it twice changes nothing. Returns
    None when there is nothing to change.
    """
    updated = {**instance}
    publication = [dict(p) for p in instance.get("publication") or []] or [{}]
    first = publication[0]
    for key, value in (
        ("publisher", line.get("publisher")),
        ("place", line.get("place")),
        ("dateOfPublication", line.get("year")),
    ):
        if value and not first.get(key):
            first[key] = value
    if any(first.get(k) for k in ("publisher", "place", "dateOfPublication")):
        first.setdefault("role", "Publication")
        updated["publication"] = publication
    if line.get("pages") and not instance.get("physicalDescriptions"):
        updated["physicalDescriptions"] = [pages_as_sent(line["pages"])]
    if line.get("languages") and not instance.get("languages"):
        updated["languages"] = list(line["languages"])

    def add(field: str, values) -> None:
        present = list(instance.get(field) or [])
        missing = [v for v in values if v and v not in present]
        if missing:
            updated[field] = present + missing

    add("statisticalCodeIds", [statistical_code_id(invoice)])
    add("administrativeNotes", [invoice.get("adminNote1"), invoice.get("adminNote2")])
    return None if updated == instance else updated


def build_invoice(invoice_id: str, invoice: dict, vendor: dict) -> dict:
    """
    POST /invoice/invoices. Payment method and export flag come from the vendor.
    No tax adjustment is added: staff add it to the invoice in FOLIO themselves.
    """
    body = {
        "id": invoice_id,
        "vendorId": vendor["id"],
        "vendorInvoiceNo": invoice["vendorInvoiceNo"],
        "invoiceDate": f"{invoice['invoiceDate']}T00:00:00.000+00:00",
        "currency": invoice["currency"],
        "paymentMethod": vendor["paymentMethod"],
        "exportToAccounting": vendor.get("exportToAccounting", False),
        "status": "Open",
        "source": "API",
        "batchGroupId": d.BATCH_GROUP_ID,
        "acqUnitIds": [d.ACQUISITIONS_UNIT_ID],
        "tags": TAGS,
    }
    return body


def build_invoice_line(
    line_id: str, invoice_id: str, pol_id: str, line: dict, invoice: dict, fund_id: str
) -> dict:
    """POST /invoice/invoice-lines."""
    quantity = int(line["quantity"])
    return {
        "id": line_id,
        "invoiceId": invoice_id,
        "poLineId": pol_id,
        "description": line["title"],
        "invoiceLineStatus": "Open",
        "quantity": quantity,
        "subTotal": round(float(line["price"]) * quantity, 2),
        "releaseEncumbrance": True,
        "fundDistributions": [
            {
                "code": fund_code_for(line, invoice),
                "fundId": fund_id,
                "distributionType": "percentage",
                "value": 100.0,
            }
        ],
    }
