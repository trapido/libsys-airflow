"""
The vendor and fund lists behind the search-as-you-type boxes on the review screen.

Both come from FOLIO (read-only):
  GET /organizations/organizations   vendors: code, name, isVendor, status
  GET /finance/funds                 funds:   code, name, fundStatus

Only active vendors and funds with a code ending in CODE_SUFFIX (-SUL, any capitalisation)
are offered. Any code can also be typed in full: it is checked in FOLIO when the user
clicks Next step.

Pages NEVER wait for these lists. Reading every vendor can take a long time, so:
  * warm_choices() starts loading in a background thread (the upload page does this, so
    the lists are usually ready by the time the review screen opens);
  * load_choices() returns at once with what is known: the lists, even if a little old,
    or empty lists and a note saying why, which the pages show as plain text boxes;
  * a good answer is reused for CACHE_SECONDS and refreshed in the background after that;
  * after a failure nothing is retried for RETRY_AFTER seconds, so a FOLIO problem never
    slows every page;
  * a load still running after FETCH_TIMEOUT seconds no longer blocks a new one, but its
    answer is still used when it arrives, unless a newer answer is already in. (Reading every
    vendor can take longer than FETCH_TIMEOUT. Throwing slow answers away meant the lists
    never appeared, since each retry was overtaken in turn);
  * filtering happens here in Python, not in a CQL query, so there is no query syntax to
    get wrong.
Nothing here raises.

Neither list is ever put into a page: there are thousands of vendors and hundreds of
funds, far too many for a dropdown. The boxes search them instead (search()), and the
vendor box can suggest a vendor from the file's name (suggest_vendors()).
"""

import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

CODE_SUFFIX = "-SUL"
INSTANCE_CODE_TYPE = "Instance"  # the only statistical code type offered
PAGE_SIZE = 500
FETCH_TIMEOUT = (
    25  # seconds before a loading attempt that has not finished is given up on
)
CACHE_SECONDS = 600
RETRY_AFTER = 60  # seconds to leave FOLIO alone after a failed attempt

_lock = threading.Lock()
# "attempt" numbers each load; "stored" is the attempt whose answer is in "value". A load
# that finishes late is kept only if no newer answer is stored, so it can never overwrite
# newer state. "generation" changes on clear_cache(): loads started before it are dropped.
_state: dict = {
    "value": None,
    "at": 0.0,
    "started": 0.0,
    "failed_at": 0.0,
    "problem": "",
    "attempt": 0,
    "stored": 0,
    "generation": 0,
}


def clear_cache() -> None:
    with _lock:
        _state.update(
            value=None,
            at=0.0,
            started=0.0,
            failed_at=0.0,
            problem="",
            attempt=_state["attempt"] + 1,
            stored=0,
            generation=_state["generation"]
            + 1,  # anything still loading is now out of date
        )


def _wanted(code: str) -> bool:
    return code.upper().endswith(CODE_SUFFIX)


def _fetch(client) -> dict:
    vendors = [
        {"code": org["code"], "name": org.get("name", "")}
        for org in client.folio_get_all(
            "/organizations/organizations", "organizations", limit=PAGE_SIZE
        )
        if org.get("code")
        and _wanted(org["code"])
        and org.get("isVendor") is not False
        and org.get("status", "Active") == "Active"
    ]
    funds = [
        {"code": fund["code"], "name": fund.get("name", "")}
        for fund in client.folio_get_all("/finance/funds", "funds", limit=PAGE_SIZE)
        if fund.get("code")
        and _wanted(fund["code"])
        and fund.get("fundStatus", "Active") == "Active"
    ]
    # The instance statistical codes (type "Instance"), for the review screen's dropdown:
    # the code goes on each new instance. A problem here only empties that dropdown: the
    # default code is still offered.
    try:
        types = {
            t["id"]: t.get("name", "")
            for t in client.folio_get_all(
                "/statistical-code-types", "statisticalCodeTypes", limit=PAGE_SIZE
            )
        }
        codes = [
            {
                "id": code["id"],
                "code": code.get("code", ""),
                "name": code.get("name", ""),
                "type": types.get(code.get("statisticalCodeTypeId"), ""),
            }
            for code in client.folio_get_all(
                "/statistical-codes", "statisticalCodes", limit=PAGE_SIZE
            )
            if code.get("id")
            and types.get(code.get("statisticalCodeTypeId"), "").lower()
            == INSTANCE_CODE_TYPE.lower()
        ]
    except Exception as error:
        logger.error(f"Loading statistical codes from FOLIO failed: {error}")
        codes = []
    return {
        "vendors": sorted(vendors, key=lambda x: x["code"].lower()),
        "funds": sorted(funds, key=lambda x: x["code"].lower()),
        "statisticalCodes": sorted(codes, key=lambda x: x["code"].lower()),
    }


def _refresh(
    get_client, attempt: int | None = None, generation: int | None = None
) -> None:
    """
    Loads both lists and remembers the result. Runs in a background thread.
    A result is dropped if the cache was cleared since, or if a newer attempt has already
    stored its answer (attempt=None: always kept). A slow result is otherwise kept.
    """
    try:
        found = _fetch(get_client())
    except Exception as error:
        logger.error(f"Loading vendors and funds from FOLIO failed: {error}")
        _failed(
            "The vendor and fund lists could not be loaded from FOLIO.",
            attempt,
            generation,
        )
        return
    if not found["vendors"] and not found["funds"]:
        _failed(
            f"FOLIO has no vendors or funds with a code ending in {CODE_SUFFIX}.",
            attempt,
            generation,
        )
        return
    # One list can still be used when the other is empty; only that box falls back.
    empty = [name for name in ("vendors", "funds") if not found[name]]
    problem = (
        f"No {empty[0]} with a code ending in {CODE_SUFFIX} were found in FOLIO. "
        "Type the code instead; it is checked when you continue."
        if empty
        else ""
    )
    with _lock:
        if attempt is not None and (
            generation != _state["generation"] or attempt < _state["stored"]
        ):
            return  # the cache was cleared, or a newer answer is already in
        latest = attempt is None or attempt == _state["attempt"]
        _state.update(
            value={**found, "problem": problem},
            at=time.time(),
            stored=attempt or _state["attempt"],
            failed_at=0.0,
            problem="",
        )
        if latest:
            _state["started"] = 0.0  # a newer load, if any, is still running


def _failed(
    problem: str, attempt: int | None = None, generation: int | None = None
) -> None:
    with _lock:
        # Only the latest load may report a failure: an older one failing says nothing
        # about the load still running.
        if attempt is not None and (
            attempt != _state["attempt"] or generation != _state["generation"]
        ):
            return
        _state.update(started=0.0, failed_at=time.time(), problem=problem)


def warm_choices(get_client):
    """
    Starts loading the lists in the background if they are missing or old. Never waits.
    Returns the thread when one was started (so a test can wait for it), else None.
    """
    now = time.time()
    with _lock:
        fresh = _state["value"] is not None and now - _state["at"] < CACHE_SECONDS
        running = _state["started"] and now - _state["started"] < FETCH_TIMEOUT
        resting = _state["failed_at"] and now - _state["failed_at"] < RETRY_AFTER
        if fresh or running or resting:
            return None
        _state["started"] = now
        _state["attempt"] += 1
        attempt, generation = _state["attempt"], _state["generation"]
    thread = threading.Thread(
        target=_refresh, args=(get_client, attempt, generation), daemon=True
    )
    thread.start()
    return thread


def load_choices(get_client) -> dict:
    """
    {"vendors": [{"code", "name"}...], "funds": [...], "problem": ""}, returned at once.
    An empty list means "show a plain text box instead"; `problem` says why.
    """
    warm_choices(get_client)
    with _lock:
        value, problem = _state["value"], _state["problem"]
        resting = (
            _state["failed_at"] and time.time() - _state["failed_at"] < RETRY_AFTER
        )
    if value is not None:
        return value  # possibly a little old: a refresh is already under way
    if problem and resting:
        return _empty(problem)
    return _empty(
        "The vendor and fund lists are still loading from FOLIO; reload this page in a few seconds."
    )


def _empty(problem: str) -> dict:
    return {
        "vendors": [],
        "funds": [],
        "statisticalCodes": [],
        "problem": f"{problem} Type the code instead; it is checked when you continue.",
    }


# ---- searching the lists -----------------------------------------------------------

MAX_MATCHES = 15


def search(items: list[dict], query: str, limit: int = MAX_MATCHES) -> list[dict]:
    """
    The items whose code or name contains every word typed, best first: a code that is
    exactly the word, then codes starting with it, then codes containing it, then names.
    With nothing typed, the first `limit` items.
    """
    words = query.lower().split()
    if not words:
        return items[:limit]
    ranked = []
    for item in items:
        code, name = item["code"].lower(), item["name"].lower()
        if not all(word in code or word in name for word in words):
            continue
        first = words[0]
        base = code.removesuffix(CODE_SUFFIX.lower())
        rank = (
            0
            if first in (code, base)
            else (
                1
                if code.startswith(first)
                else 2 if first in code else 3 if name.startswith(first) else 4
            )
        )
        ranked.append((rank, code, item))
    ranked.sort(key=lambda entry: entry[:2])
    return [item for _, _, item in ranked[:limit]]


# Words in a file name or vendor name that say nothing about which vendor it is.
_NOT_A_VENDOR = frozenset(
    "invoice invoices inv list books book bookshop bookstore booksellers ltd inc llc the "
    "and for sul approval approvals plan details detail blanket stanford order orders "
    "final copy scan new pdf xlsx statement".split()
)


def _words(text: str) -> list[str]:
    seen: list[str] = []
    for word in re.findall(r"[a-z]+", text.lower()):
        if len(word) >= 3 and word not in _NOT_A_VENDOR and word not in seen:
            seen.append(word)
    return seen


def suggest_vendors(
    texts: list[str], vendors: list[dict], limit: int = 3
) -> list[dict]:
    """
    Vendors the file looks like it came from, for a "use this?" suggestion: a vendor
    whose code (without -SUL) equals, starts, or is started by a word in the file name or
    in the vendor name the PDF reader found. A suggestion only; the user decides.
    BALI_2026917.xlsx suggests BALI-SUL; "Clarke's Bookshop" suggests CLARKES-SUL.
    """
    words = [w for text in texts for w in _words(text)]
    found = []
    for vendor in vendors:
        base = vendor["code"].lower().removesuffix(CODE_SUFFIX.lower())
        if len(base) < 3:
            continue
        for word in words:
            if word == base:
                found.append((0, vendor))
                break
            if word.startswith(base) or base.startswith(word):
                found.append((1, vendor))
                break
    found.sort(key=lambda entry: (entry[0], entry[1]["code"].lower()))
    return [vendor for _, vendor in found[:limit]]
