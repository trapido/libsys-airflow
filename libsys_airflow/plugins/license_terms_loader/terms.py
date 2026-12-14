"""
Reading the License Terms Checklist (one Google Sheets tab, downloaded as CSV) and turning
its rows into a FOLIO license's custom properties ("terms").

The tab, as the TEMPLATE tab lays it out:

    row 1   "← Back to TOC"
    row 2   empty
    row 3   TERM (Core) | (Y,S,N,N/A) | Internal note: (§) | Internal note:
    row 4+  one term per row, until "Licensing Notes:" (free text below it is ignored)

A term is matched to its FOLIO field by name (TERMS), ignoring case, spacing and the
style of quotes. Notes are kept exactly as typed. Each row gets a status, so the review
screen shows what will be saved and why anything will not be.
"""

import csv
import io
import re

# Sheet term -> FOLIO custom property name. Not listed here: every "Authorized User: <type>"
# row, which goes into the one multi-value property "authorizedUsers" as that user type
# (checked against FOLIO's own list of types when saving).
TERMS = {
    "Walk-In Access": "walkInAccess",
    "Course Packs": "coursePacks",
    "Course Reserves": "courseReserves",
    "Scholarly Sharing": "scholarlySharing",
    "Download, Print, Copy": "downloadPrintCopy",
    "ILL": "ILL",
    "Grant/Scope: Non-Excl & Non-Trans": "grantOfLicense",
    "Grant/Scope: Educational, Teach, Scol, Purpose,": "scope",
    "US Copyright Law": "usCopyrightLaw",
    "Confidentiality": "confidentiality",
    "Notice to Users": "effortsToProvideTC",
    "Termination (30/60 days notice)": "terminationNotice",
    "Renewal (Automatic)": "renewalAutomatic",
    "Text & Data Mining": "TDM",
    "Data Use Agreement (DUA):": "DUA",
    "Data Use Restrictions: Peer Review & Replication": "dataUseRestrictions",
    "Artificial Intelligence": "artificialIntelligence",
    "Perpetual Access: Vendor Platform": "perpetualAccessVendorPlatform",
    "Perpetual Access: 3rd Party Archiving (ie. CLOCKSS, Portico)": (
        "perpetualAccess3rdPartyArchiving"
    ),
    "Archival Right(s): (SDR)": "perpetualAccessSDR",
    "Post Cancellation Right(s): Req to Destroy Materials": (
        "postCancellationRightsReqToDestroy"
    ),
    "Post Cancellation Right(s): Archival Copy Provided by 3rd Party": (
        "postCancellationRightsArchivalCopyBy3rdParty"
    ),
    "Post Cancellation Right(s): Archival Copy hosted by Stanford (SDR Permission)": (
        "postCancellationsRightsByStanford"
    ),
    "Accessibility: (Including WCAG, ADA)": "accessibilityUSA",
    "Early Termination: Opt-Out (without cause)": "optOut",
    "Early Termination: Economic Hardship/Insolvency": "earlyTermination",
    "Governing Law and Jurisdiction: (CA, USA)": "governingLaw",
}
AUTHORIZED_USERS = "authorizedUsers"
AUTHORIZED_USER = "authorized user:"  # compared lowercased, see _key

# The sheet's letter -> the value FOLIO keeps for it (in the "Yes/No/Silent/NA" list)
VALUES = {"Y": "yes", "S": "silent", "N": "no", "N/A": "n/a"}

FIRST_TERM_ROW = 4
END_MARK = "licensing notes"

# Smart quotes and the like: only used to match a term's name, never changed in notes.
_PLAIN = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def _key(name: str) -> str:
    """How a term name is compared: case, spacing and quote style do not matter."""
    return " ".join(name.translate(_PLAIN).replace("\xa0", " ").split()).lower()


_TERMS_BY_KEY = {_key(name): name for name in TERMS}


def read_csv(contents: bytes) -> list[list[str]]:
    """The CSV's rows. Google Sheets writes UTF-8; Excel may have saved it as Windows text."""
    try:
        text = contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = contents.decode("cp1252", errors="replace")
    return list(csv.reader(io.StringIO(text)))


def read_terms(rows: list[list[str]]) -> list[dict]:
    """
    One entry per term row, in sheet order:
      {row, term, field, value, note, saved: bool, reason}
    "term" is the sheet's name for it (TERMS' spelling when recognised), "field" the FOLIO
    property, "reason" why a row is not saved ("" when it is).
    """
    terms = []
    for number, row in enumerate(rows[FIRST_TERM_ROW - 1 :], start=FIRST_TERM_ROW):
        cells = [*row, "", "", "", ""][:4]
        name, value, note_1, note_2 = (cell.strip() for cell in cells)
        if _key(name).startswith(END_MARK):
            break  # the free-text notes under the terms
        if not name:
            continue
        term, field = _TERMS_BY_KEY.get(_key(name)), ""
        if term:
            field = TERMS[term]
        elif _key(name).startswith(AUTHORIZED_USER):
            term, field = (
                " ".join(name.split()),
                AUTHORIZED_USERS,
            )  # the type is FOLIO's
        value = value.upper()
        entry = {
            "row": number,
            "term": term or name,
            "field": field,
            "value": value,
            "note": " | ".join(n for n in (note_1, note_2) if n),
            "saved": False,
            "reason": "",
        }
        if term is None:
            entry["reason"] = "Not a term this loader knows, so it is not saved."
        elif not value:
            entry["reason"] = "No value in the sheet."
        elif value not in VALUES:
            entry["reason"] = f"“{value}” is not Y, S, N or N/A."
        elif entry["field"] == AUTHORIZED_USERS and value != "Y":
            entry["reason"] = "Only Y adds an authorized user."
        else:
            entry["saved"] = True
        terms.append(entry)
    return terms


def tab_name(filename: str) -> str:
    """
    The tab a CSV came from, to search for its license: Google Sheets names the file
    "<spreadsheet> - <tab>.csv". 'License Terms Checklist - OUP Oxford (2026).csv'
    -> 'OUP Oxford'. The year in brackets is left out, as license names rarely have it.
    """
    stem = re.sub(r"\.csv$", "", filename, flags=re.IGNORECASE)
    tab = stem.rsplit(" - ", 1)[-1]
    return re.sub(r"\s*\(\d{4}\)\s*$", "", tab).strip()


# ---- the FOLIO side: building the license's custom properties --------------------------


def _option(definition: dict, field: str, wanted: str) -> dict | None:
    """The value in a custom property's list (its category) whose value or label it is."""
    for option in (definition.get("category") or {}).get("values", []):
        if _key(str(option.get(field, ""))) == _key(wanted):
            return {k: option[k] for k in ("id", "value", "label")}
    return None


def build_properties(
    terms: list[dict], definitions: dict[str, dict], existing: dict
) -> tuple[dict, list[str]]:
    """
    The license's new custom properties for the saved terms, and any problems (a FOLIO
    field or value that does not exist). Values are looked up in FOLIO's own definitions
    (GET /licenses/custprops), never hard-coded. A term the license already has keeps its
    id, so FOLIO updates it rather than adding a second one.
    """
    properties: dict = {}
    problems: list[str] = []
    users, user_notes = [], []

    def entry(field: str, value, note: str) -> dict:
        new = {"internal": True, "value": value}
        if note:
            new["note"] = note
        old = (existing.get(field) or [{}])[0]
        if old.get("id") is not None:
            new["id"] = old["id"]
        return new

    for term in terms:
        if not term["saved"]:
            continue
        field = term["field"]
        definition = definitions.get(field)
        if definition is None:
            problems.append(
                f"FOLIO has no license term “{field}” (for “{term['term']}”)."
            )
            continue
        if field == AUTHORIZED_USERS:
            label = term["term"].split(":", 1)[1].strip()
            option = _option(definition, "label", label)
            if option is None:
                problems.append(f"FOLIO has no authorized user type “{label}”.")
                continue
            users.append(option)
            if term["note"]:
                user_notes.append(f"{label}: {term['note']}")
            continue
        option = _option(definition, "value", VALUES[term["value"]])
        if option is None:
            problems.append(
                f"FOLIO's “{field}” has no value “{VALUES[term['value']]}”."
            )
            continue
        properties[field] = [entry(field, option, term["note"])]

    if users:
        properties[AUTHORIZED_USERS] = [
            entry(AUTHORIZED_USERS, users, " ; ".join(user_notes))
        ]
    return properties, problems
