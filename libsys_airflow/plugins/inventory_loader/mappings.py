"""
Everything you are likely to change lives in this file: spreadsheet columns, FOLIO UUIDs,
dropdown defaults and fixed values. The other modules contain no UUIDs or column names.

All UUIDs below were checked against the FOLIO reference data in the project files
(Sunflower). The preflight step re-checks them against the live FOLIO tenant, so after the
move to Trillium a changed UUID shows up as a message on the upload page.
"""

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Spreadsheet
# ---------------------------------------------------------------------------
SHEET_NAME = "Questions"

# Header text in the spreadsheet (a trailing "*" is ignored) -> internal field name.
# Columns that are not listed here (Q onwards in the template) are ignored.
COLUMNS = {
    "Collection_Name": "collection_name",
    "ISBN": "isbn",
    "Author_Last_Name": "author_last",
    "Author_First_Name": "author_first",
    "Title": "title",
    "Edition": "edition",
    "Place_of_Publication_City": "city",
    "Place_of_Publication_Country": "country",
    "Publisher": "publisher",
    "Publication_Year": "year",
    "Number_of_Pages": "pages",
    "Language_Code": "language",
    "Permanent_Location_Name": "location_name",
    "Barcode": "barcode",
    "Instance_Administrative_Note1": "admin_note_1",
    "Instance_Administrative_Note2": "admin_note_2",
}

# The review screen will not submit if one of these is empty; every other field is
# optional (an empty one is left out of the FOLIO records).
REQUIRED_FIELDS = ["title", "location_name", "barcode"]

# ---------------------------------------------------------------------------
# Fixed values used when building records
# ---------------------------------------------------------------------------
NOTE_TYPE_COLLECTION_NAME = "fcf323dc-96d1-49a4-ae80-a9033a059cf9"
IDENTIFIER_TYPE_ISBN = "8261054f-be78-422d-bd51-4ed9f33c3422"
CONTRIBUTOR_NAME_TYPE_PERSONAL = "2b94c631-fca9-4892-a730-03ee529ffe2a"

# ASSUMPTION: the standard "FOLIO" holdings source. The API requires sourceId on holdings.
HOLDINGS_SOURCE_FOLIO = "f32d531e-df79-46b3-8932-cdd35f7a2264"
# ASSUMPTION: the API requires an item status; the spec does not name one.
ITEM_STATUS = "Available"
# ASSUMPTION: the API requires instance.source.
INSTANCE_SOURCE = "FOLIO"
PUBLICATION_ROLE = "Publication"

# Item temporary location: "SUL TS Processing" (fixed, no dropdown)
TEMP_LOCATION_ID = "e99ac505-53ee-4db8-bf82-d9efcae6f5c9"

# ---------------------------------------------------------------------------
# FOLIO reference lists: name -> (endpoint, key of the array in the response)
# ---------------------------------------------------------------------------
REFERENCE_LISTS = {
    "instance_note_types": ("/instance-note-types", "instanceNoteTypes"),
    "identifier_types": ("/identifier-types", "identifierTypes"),
    "contributor_name_types": ("/contributor-name-types", "contributorNameTypes"),
    "holdings_sources": ("/holdings-sources", "holdingsRecordsSources"),
    "instance_statuses": ("/instance-statuses", "instanceStatuses"),
    "instance_types": ("/instance-types", "instanceTypes"),
    "modes_of_issuance": ("/modes-of-issuance", "issuanceModes"),
    "instance_formats": ("/instance-formats", "instanceFormats"),
    "statistical_codes": ("/statistical-codes", "statisticalCodes"),
    "holdings_types": ("/holdings-types", "holdingsTypes"),
    "material_types": ("/material-types", "mtypes"),
    "loan_types": ("/loan-types", "loantypes"),
    "locations": ("/locations", "locations"),
}

# Page size used when reading a reference list, the same value the repo uses for
# reference data (circ_rules_tester_view). Locations is the biggest list, about 640 rows.
REFERENCE_LIST_LIMIT = 999

# How long a clean copy of the reference lists is reused (seconds), so the upload page and the
# review step do not each log in and fetch 13 lists. 0 turns the cache off.
REFERENCE_CACHE_SECONDS = 300

# IDs that are not offered in a dropdown but must exist in FOLIO.
# (label shown in the preflight message, reference list, id)
FIXED_ID_CHECKS = [
    ("Collection name note type", "instance_note_types", NOTE_TYPE_COLLECTION_NAME),
    ("ISBN identifier type", "identifier_types", IDENTIFIER_TYPE_ISBN),
    (
        "Personal name contributor type",
        "contributor_name_types",
        CONTRIBUTOR_NAME_TYPE_PERSONAL,
    ),
    ("FOLIO holdings source", "holdings_sources", HOLDINGS_SOURCE_FOLIO),
    ("SUL TS Processing location", "locations", TEMP_LOCATION_ID),
]


# ---------------------------------------------------------------------------
# Dropdowns on the review screen
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Selector:
    key: str  # name of the field in the form and in the submitted JSON
    label: str
    reference_list: str  # key of REFERENCE_LISTS
    default_id: str
    per_row: bool  # True: a default at the top plus a dropdown on every row
    show_code: bool = False  # label the options "name (code)"


SELECTORS = [
    # Instance, fixed for the whole batch
    Selector(
        "status_id",
        "Instance status",
        "instance_statuses",
        "26f5208e-110a-4394-be29-1569a8c84a65",
        per_row=False,
    ),  # Uncataloged
    Selector(
        "instance_type_id",
        "Instance type",
        "instance_types",
        "6312d172-f0cf-40f6-b27d-9fa8feaf332f",
        per_row=False,
    ),  # text
    Selector(
        "format_id",
        "Instance format",
        "instance_formats",
        "8d511d33-5e85-4c5d-9bce-6e3c9cd0c324",
        per_row=False,
    ),  # unmediated -- volume
    Selector(
        "stat_code_id",
        "Statistical code",
        "statistical_codes",
        "3701f097-e147-4c4f-b671-d34f316cb1dc",
        per_row=False,
    ),  # preliminary cataloging
    # Default at the top, overridable on each row
    Selector(
        "mode_of_issuance_id",
        "Mode of issuance",
        "modes_of_issuance",
        "9d18a02f-5897-4c31-9106-c9abb5c7ae8b",
        per_row=True,
    ),  # single unit
    Selector(
        "location_id",
        "Permanent location",
        "locations",
        "1146c4fa-5798-40e1-9b8e-92ee4c9f2ee2",
        per_row=True,
        show_code=True,
    ),  # SAL3-STACKS
    Selector(
        "holdings_type_id",
        "Holdings type",
        "holdings_types",
        "5684e4a3-9279-4463-b6ee-20ae21bbec07",
        per_row=True,
    ),  # Book
    Selector(
        "material_type_id",
        "Material type",
        "material_types",
        "1a54b431-2e4f-452d-9cae-9cee66c9a892",
        per_row=True,
    ),  # book
    Selector(
        "loan_type_id",
        "Permanent loan type",
        "loan_types",
        "2b94c631-fca9-4892-a730-03ee529ffe27",
        per_row=True,
    ),  # Can circulate
]

# Text fields shown (and editable) on each row of the review screen: (field, label)
ROW_TEXT_FIELDS = [
    ("title", "Title"),
    ("author_last", "Author last name"),
    ("author_first", "Author first name"),
    ("edition", "Edition"),
    ("publisher", "Publisher"),
    ("city", "Place: city"),
    ("country", "Place: country"),
    ("year", "Publication year"),
    ("pages", "Number of pages"),
    ("language", "Language code(s), separated by |"),
    ("isbn", "ISBN"),
    ("barcode", "Barcode"),
    ("collection_name", "Collection name"),
    ("admin_note_1", "Administrative note 1"),
    ("admin_note_2", "Administrative note 2"),
]
