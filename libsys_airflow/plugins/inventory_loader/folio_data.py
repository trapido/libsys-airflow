"""Read FOLIO reference data (for the dropdowns) and run the preflight check."""

import logging
import time

import httpx
from folioclient import FolioError

from libsys_airflow.plugins.inventory_loader import mappings as m

logger = logging.getLogger(__name__)


def load_reference_data(client) -> tuple[dict, dict]:
    """
    Returns ({list name: [records]}, {list name: error message}). A list that cannot be
    read is reported rather than raised, so the preflight can show every problem at once.
    """
    data, errors = {}, {}
    for name, (path, key) in m.REFERENCE_LISTS.items():
        try:
            data[name] = client.folio_get(
                path, key=key, query_params={"limit": m.REFERENCE_LIST_LIMIT}
            )
        except Exception as error:
            data[name] = []
            errors[name] = f"Could not read {path}: {error}"
    return data, errors


def preflight(data: dict, load_errors: dict) -> list[str]:
    """Every configured UUID must exist in FOLIO. Returns problems; empty means all good."""
    problems = list(load_errors.values())

    def exists(list_name, uuid):
        return any(record["id"] == uuid for record in data[list_name])

    checks = [(label, list_name, uuid) for label, list_name, uuid in m.FIXED_ID_CHECKS]
    checks += [
        (f"Default for '{s.label}'", s.reference_list, s.default_id)
        for s in m.SELECTORS
    ]
    for label, list_name, uuid in checks:
        if list_name in load_errors:
            continue  # already reported above
        if not exists(list_name, uuid):
            problems.append(
                f"{label}: {uuid} not found in {m.REFERENCE_LISTS[list_name][0]}"
            )
    return problems


def reference_data(client_factory, cache: dict, ttl: float, clock=time.monotonic):
    """
    Returns (reference data, preflight problems). A clean result is kept in `cache` for `ttl`
    seconds, and while it is fresh nothing is fetched and nobody logs in to FOLIO. A result
    with problems is never kept, so a fix in FOLIO shows up on the next page load.
    """
    entry = cache.get("entry")
    if entry and clock() - entry[0] < ttl:
        return entry[1], []

    started = clock()
    try:
        client = client_factory()  # logs in
    except (
        FolioError,
        httpx.HTTPError,
    ) as error:  # wrong URL, bad password, FOLIO down
        return {}, [f"Could not log in to FOLIO: {error}"]
    data, load_errors = load_reference_data(client)
    problems = preflight(data, load_errors)
    logger.info(
        "Inventory loader: read FOLIO reference data in %.1fs", clock() - started
    )
    if not problems:
        cache["entry"] = (clock(), data)
    return data, problems


def dropdown_options(data: dict) -> dict:
    """{selector key: [{'id', 'label'}...]} sorted by label, locations limited to active ones."""
    options = {}
    for s in m.SELECTORS:
        items = []
        for record in data[s.reference_list]:
            if s.reference_list == "locations" and not record.get("isActive", True):
                continue
            label = record["name"]
            if s.show_code and record.get("code"):
                label = f"{label} ({record['code']})"
            items.append({"id": record["id"], "label": label})
        options[s.key] = sorted(items, key=lambda item: item["label"].lower())
    return options


def location_ids_by_name(data: dict) -> dict:
    """
    {'ART STACKS': uuid, ...} for the location column of the spreadsheet. Names are trimmed and
    upper-cased on both sides: a few FOLIO names end in a stray space, and curators should
    not have to match capitals. (All names in FOLIO are unique, so nothing is lost.)
    """
    return {
        record["name"].strip().upper(): record["id"]
        for record in data["locations"]
        if record.get("name") and record.get("isActive", True)
    }
