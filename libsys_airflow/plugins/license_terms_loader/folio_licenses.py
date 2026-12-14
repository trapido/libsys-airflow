"""
The FOLIO calls this loader makes, all on mod-licenses:

    GET /licenses/licenses?match=name&term=...   search licenses by name
    GET /licenses/licenses/{id}                  one license, with its custom properties
    GET /licenses/custprops                      the custom property definitions: each
                                                 term's FOLIO name and its list of values
    PUT /licenses/licenses/{id}                  the license with its updated terms
"""

import re

UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
SEARCH_LIMIT = 15


def license_id_in(text: str) -> str:
    """A license UUID typed or pasted (a FOLIO link to the license works too), or ''."""
    match = UUID.search(text or "")
    return match.group(0).lower() if match else ""


def search(client, text: str) -> list[dict]:
    """Licenses whose name contains the text: [{id, name, status}], at most SEARCH_LIMIT."""
    found = client.folio_get(
        "/licenses/licenses",
        query_params={
            "match": "name",
            "term": text,
            "perPage": SEARCH_LIMIT,
            "stats": "true",
            "sort": "name;asc",
        },
    )
    return [
        {
            "id": item["id"],
            "name": item.get("name", ""),
            "status": (item.get("status") or {}).get("label", ""),
        }
        for item in (found or {}).get("results", [])
    ]


def get_license(client, license_id: str) -> dict:
    return client.folio_get(f"/licenses/licenses/{license_id}")


def definitions(client) -> dict[str, dict]:
    """The custom property definitions by FOLIO name ("walkInAccess", ...)."""
    found = client.folio_get("/licenses/custprops", query_params={"perPage": 1000})
    items = found if isinstance(found, list) else (found or {}).get("results", [])
    return {item["name"]: item for item in items}


def save(client, license_data: dict, properties: dict) -> None:
    """The license with these terms replaced; every other term is kept as it is."""
    updated = {**license_data}
    updated["customProperties"] = {
        **(license_data.get("customProperties") or {}),
        **properties,
    }
    client.folio_put(f"/licenses/licenses/{license_data['id']}", updated)
