"""Build the FOLIO instance, holdings and item payloads. No FOLIO calls happen here."""

import re

from libsys_airflow.plugins.inventory_loader import mappings as m


def split_languages(value: str) -> list[str]:
    """'chi | eng' -> ['chi', 'eng']"""
    return [code.strip() for code in re.split(r"\|", value) if code.strip()]


def join_nonempty(separator: str, *parts: str) -> str:
    return separator.join(part.strip() for part in parts if part and part.strip())


def build_instance(row: dict, instance_id: str) -> dict:
    """`row` holds the spreadsheet fields plus the selected ids (see mappings.SELECTORS)."""
    instance = {
        "id": instance_id,
        "source": m.INSTANCE_SOURCE,
        "title": row["title"],
        "instanceTypeId": row["instance_type_id"],
        "statusId": row["status_id"],
        "modeOfIssuanceId": row["mode_of_issuance_id"],
        "instanceFormatIds": [row["format_id"]],
        "statisticalCodeIds": [row["stat_code_id"]],
        "administrativeNotes": [
            n for n in (row["admin_note_1"], row["admin_note_2"]) if n
        ],
        "languages": split_languages(row["language"]),
    }
    # Optional fields: an empty one is left out
    if row["pages"]:
        instance["physicalDescriptions"] = [row["pages"]]
    if row["collection_name"]:
        instance["notes"] = [
            {
                "instanceNoteTypeId": m.NOTE_TYPE_COLLECTION_NAME,
                "note": row["collection_name"],
                "staffOnly": False,
            }
        ]
    publication = {
        "publisher": row["publisher"],
        "place": join_nonempty(", ", row["city"], row["country"]),
        "dateOfPublication": row["year"],
    }
    if any(publication.values()):
        instance["publication"] = [
            {
                **{k: v for k, v in publication.items() if v},
                "role": m.PUBLICATION_ROLE,
            }
        ]
    if row["edition"]:
        instance["editions"] = [row["edition"]]
    if row["isbn"]:
        instance["identifiers"] = [
            {"identifierTypeId": m.IDENTIFIER_TYPE_ISBN, "value": row["isbn"]}
        ]
    author = join_nonempty(", ", row["author_last"], row["author_first"])
    if author:
        instance["contributors"] = [
            {
                "name": author,
                "contributorNameTypeId": m.CONTRIBUTOR_NAME_TYPE_PERSONAL,
                "primary": False,
            }
        ]
    return instance


def build_holdings(row: dict, holdings_id: str, instance_id: str) -> dict:
    return {
        "id": holdings_id,
        "instanceId": instance_id,
        "permanentLocationId": row["location_id"],
        "holdingsTypeId": row["holdings_type_id"],
        "sourceId": m.HOLDINGS_SOURCE_FOLIO,
    }


def build_item(row: dict, holdings_id: str) -> dict:
    """
    The body of POST /inventory/items (mod-inventory). It reads material type, loan type and
    locations only from nested {"id": ...} objects (ItemUtil.jsonToItem); flat fields such as
    temporaryLocationId are ignored without any error, so never use them here.
    """
    return {
        "holdingsRecordId": holdings_id,
        "barcode": row["barcode"],
        "status": {"name": m.ITEM_STATUS},
        "materialType": {"id": row["material_type_id"]},
        "permanentLoanType": {"id": row["loan_type_id"]},
        "temporaryLocation": {"id": m.TEMP_LOCATION_ID},
    }
