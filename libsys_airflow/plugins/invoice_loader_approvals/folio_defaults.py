"""
Library-wide FOLIO settings used for every order and invoice this plugin creates.

Every value below was identical in all eight sample order/invoice sets (BALI, Clarkes,
Hogarth, Kemco, Kenny's, Reprag, Gaia). They are UUIDs copied from those production
records. UUIDs differ between FOLIO environments, so the loader checks that each one
exists before it creates anything (see folio_load.preflight). If the checks fail on a
test tenant, change the values here.
"""

import uuid

# Fixed namespace for deterministic ids, so a retry finds what an earlier attempt created.
NAMESPACE = uuid.UUID("5c8e6a52-3b4f-4f0e-9a37-0d3a6d1c2b11")

TAG = "invoice-loader-approvals"  # lets staff find and audit what this system created

# Checked in preflight: (label, FOLIO path prefix, id)
ACQUISITION_METHOD_ID = "796596c4-62b5-4b64-a2ce-524c747afaa2"
MATERIAL_TYPE_ID = "1a54b431-2e4f-452d-9cae-9cee66c9a892"
LOCATION_ID = "1146c4fa-5798-40e1-9b8e-92ee4c9f2ee2"  # SAL3-STACKS, "SAL3 Stacks"
# Shown when a line has no location of its own. A line's own location is a FOLIO
# location code (e.g. "GRE-STACKS"), looked up in FOLIO in preflight.
DEFAULT_LOCATION_CODE = "SAL3-STACKS"
ACQUISITIONS_UNIT_ID = "bd6c5f05-9ab3-41f7-8361-1c1e847196d3"
BATCH_GROUP_ID = "2a2cb998-1437-41d1-88ad-01930aaeadd5"
# Put on every instance this plugin creates (from the sample BALI instances).
STATISTICAL_CODE_ID = "8193f218-5499-4a08-aa1d-3a2b79e338c3"
# Shown for the default on the review screen when the list of codes has not loaded yet.
# Staff can choose another code there; this one is pre-selected.
STATISTICAL_CODE_LABEL = "SULACQ - VR (SULACQ - vendor record)"

# Checked in preflight. Orders need the first group; the invoice needs the second.
ORDER_CHECKED_IDS = (
    ("acquisition method", "/orders/acquisition-methods", ACQUISITION_METHOD_ID),
    ("material type", "/material-types", MATERIAL_TYPE_ID),
    ("location", "/locations", LOCATION_ID),
    ("acquisitions unit", "/acquisitions-units/units", ACQUISITIONS_UNIT_ID),
    ("statistical code", "/statistical-codes", STATISTICAL_CODE_ID),
)
INVOICE_CHECKED_IDS = (("batch group", "/batch-groups", BATCH_GROUP_ID),)
CHECKED_IDS = ORDER_CHECKED_IDS + INVOICE_CHECKED_IDS

# Not checked: address ids from mod-configuration, optional on the order.
BILL_TO_ID = "c16a3270-0ffe-4532-a486-6f4f456f4aff"
SHIP_TO_ID = "c16a3270-0ffe-4532-a486-6f4f456f4aff"

# FOLIO reference data that is the same in every tenant.
ISBN_IDENTIFIER_TYPE_ID = "8261054f-be78-422d-bd51-4ed9f33c3422"
PERSONAL_NAME_TYPE_ID = "2b94c631-fca9-4892-a730-03ee529ffe2a"

INVENTORY_TO_CREATE = "Instance, Holding, Item"
VENDOR_REFERENCE_TYPE = "Vendor internal number"  # vendor code + invoice number
VENDOR_TITLE_NUMBER_TYPE = "Vendor title number"  # vendor code (no -SUL) + PO number
