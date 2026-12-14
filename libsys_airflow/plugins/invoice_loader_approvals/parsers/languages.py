"""
Language names as vendors write them -> MARC language codes, which is what FOLIO keeps in
an instance's "languages" (for example "tur" in the sample BALI instance).

Only languages our vendors send are listed. To add one, add its name in lowercase and
its code from https://www.loc.gov/marc/languages/language_code.html. A name not listed
here is reported on the review screen and left off the instance, never guessed.
"""

import re

MARC_LANGUAGE_CODES = {
    "arabic": "ara",
    "armenian": "arm",
    "azerbaijani": "aze",
    "azeri": "aze",
    "bosnian": "bos",
    "bulgarian": "bul",
    "chinese": "chi",
    "croatian": "hrv",
    "dutch": "dut",
    "english": "eng",
    "french": "fre",
    "georgian": "geo",
    "german": "ger",
    "greek": "gre",
    "modern greek": "gre",
    "ancient greek": "grc",
    "hebrew": "heb",
    "hungarian": "hun",
    "italian": "ita",
    "japanese": "jpn",
    "kazakh": "kaz",
    "kurdish": "kur",
    "kyrgyz": "kir",
    "latin": "lat",
    "ottoman turkish": "ota",
    "persian": "per",
    "farsi": "per",
    "polish": "pol",
    "portuguese": "por",
    "romanian": "rum",
    "russian": "rus",
    "serbian": "srp",
    "spanish": "spa",
    "syriac": "syr",
    "tajik": "tgk",
    "tatar": "tat",
    "turkish": "tur",
    "turkmen": "tuk",
    "ukrainian": "ukr",
    "urdu": "urd",
    "uyghur": "uig",
    "uzbek": "uzb",
}

_CODES = set(MARC_LANGUAGE_CODES.values())
_SEPARATORS = re.compile(r"\s*(?:,|;|/|&|\band\b)\s*", re.IGNORECASE)


def language_code(name: str) -> str:
    """'Turkish' -> 'tur'. A code is accepted as is. '' when the name is not known."""
    value = (name or "").strip().lower()
    if value in _CODES:
        return value
    return MARC_LANGUAGE_CODES.get(value, "")


def language_codes(names: str) -> tuple[list[str], list[str]]:
    """
    'Turkish, English' -> (['tur', 'eng'], []). Also splits on ; / & and "and".
    Returns (codes, names that are not known), each without repeats, in the file's order.
    """
    codes: list[str] = []
    unknown: list[str] = []
    for name in _SEPARATORS.split(names or ""):
        if not name.strip():
            continue
        code = language_code(name)
        target, value = (codes, code) if code else (unknown, name.strip())
        if value not in target:
            target.append(value)
    return codes, unknown


# The name shown for each code: the first one listed above ("gre" -> "Greek").
_NAMES: dict[str, str] = {}
for _name, _code in MARC_LANGUAGE_CODES.items():
    _NAMES.setdefault(_code, _name.title())


def language_names(codes) -> str:
    """['tur', 'eng'] -> 'Turkish, English', for a box staff can edit. Unknown codes stay."""
    return ", ".join(_NAMES.get(code, code) for code in codes or [])
