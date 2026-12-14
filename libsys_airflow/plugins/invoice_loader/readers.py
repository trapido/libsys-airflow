"""
Vendor readers: PDF invoices with a text layer, read without AI. Each reader knows one
vendor's layout and returns the same invoice as the Claude reader:

    {"header": {"invoiceNumber", "invoiceDate", "currency", "vendorName"},
     "lines": [{"orderRef", "title", "quantity", "price"}],   # price = one copy
     "notes": [...]}

Only what matching needs is read: the order number, quantity and price of each item
line (the title is shown on the review screen only; FOLIO's own title is shown next to
it). Shipping, postage, handling and taxes are never read. A line whose order number is
not a FOLIO PO number (an old reference such as 627638F21) is still read, so the review
screen flags it.

Scanned invoices have no text: they are read by Claude (reader.py).
"""

import io
import re
from datetime import datetime

import pdfplumber

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError

DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%Y/%m/%d", "%B %d, %Y", "%B %d %Y", "%b %d %Y")


def pdf_lines(contents: bytes) -> list[str]:
    """The PDF's text, every page, laid out as printed (columns kept apart)."""
    try:
        with pdfplumber.open(io.BytesIO(contents)) as pdf:
            pages = [page.extract_text(layout=True) or "" for page in pdf.pages]
    except Exception as error:
        raise ParseError(f"The PDF could not be opened ({error}).") from error
    return [
        line.rstrip() for page in pages for line in page.splitlines() if line.strip()
    ]


def money(value: str) -> float:
    """'1,234.56' -> 1234.56; '17,65' (decimal comma) -> 17.65."""
    value = value.replace(" ", "")
    if re.fullmatch(r"\d+,\d{2}", value):
        value = value.replace(",", ".")
    return float(value.replace(",", ""))


def iso_date(value: str) -> str:
    value = " ".join(value.replace(".", " ").split())
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def find(pattern: str, lines: list[str], group: int = 1) -> str:
    """The first match of the pattern on any line, or ''."""
    for line in lines:
        found = re.search(pattern, line)
        if found:
            return found.group(group).strip()
    return ""


def _line(ref: str, title: str, quantity: str | int, total: float) -> dict:
    """An item line; the price is the line's amount over its quantity."""
    copies = max(int(quantity or 1), 1)
    return {
        "orderRef": ref.strip(),
        "title": " ".join(title.split()),
        "quantity": copies,
        "price": round(total / copies, 2),
    }


def _invoice(number: str, date: str, currency: str, vendor: str, lines: list[dict]):
    return {
        "header": {
            "invoiceNumber": number,
            "invoiceDate": date,
            "currency": currency,
            "vendorName": vendor,
        },
        "lines": lines,
        "notes": [],
    }


# ---- the vendors ---------------------------------------------------------------------------


def amazon(text: list[str]) -> dict:
    """#  date  PO #  Description  Qty  $unit  $subtotal  tax%"""
    item = re.compile(
        r"^\s*\d+\s+\d+/\d+/\d+\s+(\S+)\s+(.*?)\s+(\d+)\s+\$\s*([\d,.]+)\s+\$\s*([\d,.]+)"
        r"\s+[\d.]+%\s*$"
    )
    lines = [_line(m[1], m[2], m[3], money(m[5])) for m in map(item.match, text) if m]
    return _invoice(
        find(r"Invoice #\s*(\S+)", text),
        iso_date(find(r"Invoice #\s*\S+\s*\|\s*(\w+ \d+, \d{4})", text)),
        "USD",
        "Amazon Capital Services",
        lines,
    )


def _china_trade(text: list[str], net_usd: int, vendor: str) -> dict:
    """
    CNPIEC and CIBTC: [case] order-ref ISBN qty title, then the price columns. The case
    number is printed on its own line above a line whose title wraps.
    """
    item = re.compile(
        r"^\s*(?:\S+\s+)?(\d{4,7}(?:F\d\d)?(?:-\d+)?)\s+(?:(?:S/O\s+)?(\w{8,13})\s+)?(\d{1,4})\s+(.*)$"
    )
    only_price = re.compile(
        r"^\s*(\d{5,7}(?:F\d\d)?(?:-\d+)?)\s+([\d.]+)\s*$"
    )  # e-resources
    lines = []
    for raw in text:
        m = item.match(raw)
        if not m:
            e = only_price.match(raw)
            if e:
                lines.append(_line(e[1], "", 1, money(e[2])))
            continue
        numbers = re.findall(r"(?<!\S)\d+\.\d+(?!\S)", m[4])
        if not numbers:
            continue
        title = m[4].split(numbers[0])[0]
        lines.append(
            _line(m[1], title, m[3], money(numbers[min(net_usd, len(numbers) - 1)]))
        )
    date = find(r"DATE:\s*(\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})", text)
    return _invoice(
        find(r"INVOICE NO\.?\s*([A-Z0-9]{6,})", text)
        or find(r"\b(JGE\d{4}[A-Z]{2}\d{5}[A-Z]{2})\b", text),
        iso_date(date),
        "USD",
        vendor,
        lines,
    )


def cnpiec(text: list[str]) -> dict:
    # PRICE(RMB) PRICE(USD) [DISC] NET(RMB) NET(USD): the fourth amount
    return _china_trade(text, 3, "China National Publications Import & Export")


def cibtc(text: list[str]) -> dict:
    # PRICE DISC.% NET AMOUNT HANDLING FEE: the third amount
    return _china_trade(text, 2, "China International Book Trading Corporation")


def japan(text: list[str]) -> dict:
    """[case] YOUR REF.  qty [volumes]  description  [SET]  yen  dollars  [dis]"""
    item = re.compile(
        r"^\s*(?:\S+\s+)?(?:SO/)?(\d{5,7}(?:F\d\d)?(?:-\d+)?)(?:/\S*)?\s+(\d+)\s+(?:\d+\s+)?(.*?)\s*"
        r"(?:SET\s+)?[\d,]+\s+([\d,]+\.\d{2})(?:\s+(?:\[dis\]|NET))?\s*$"
    )
    lines = []
    for m in map(item.match, text):
        if m and "*HC" not in m[3] and "*IP" not in m[3]:
            lines.append(_line(m[1], m[3], m[2], money(m[4])))
    month = find(r"T\s*O\s*K\s*Y\s*O\s+([A-Z][a-z]{2}\.?\s+\d{1,2}\s+\d{4})", text)
    return _invoice(
        find(r"N\s*O\s*\.\s*(\d{3}-\d{8})", text),
        iso_date(month),
        "USD",
        "Japan Publications Trading",
        lines,
    )


def panmun(text: list[str]) -> dict:
    """Order Number  [Set] Qty  Title  Publisher  Year  ISBN  Amount"""
    item = re.compile(
        r"^\s*(\d{5,7}(?:F\d\d)?(?:-\d+)?)\s+(?:Set\s+)?(\d+)\s+(.*?)\s+([\d,]+\.\d{2})\s*$"
    )
    lines = []
    for m in map(item.match, text):
        if m:
            title = re.split(r"\s+\d{4}\s+\d{10,13}\b", m[3])[0]
            lines.append(_line(m[1], title, m[2], money(m[4])))
    return _invoice(
        find(r"I\s*nvoice\s+No:\s*(\S+?)\s*\)", text),
        iso_date(find(r"I\s*nvoice\s+Date:\s*(\d{4}/\d{2}/\d{2})", text)),
        "USD",
        "Panmun",
        lines,
    )


def jifeng(text: list[str]) -> dict:
    """PO Number  Item  Qty  [ISBN]  $Price"""
    item = re.compile(
        r"^\s*(\d{5,7}(?:F\d\d)?(?:-\d+)?)\s+(.*?)\s+(\d{1,4})\s+(?:\d{9,13}X?\s+)?\$\s*([\d,.]+)\s*$"
    )
    lines = []
    for m in map(item.match, text):
        if m:
            copies = max(int(m[3]), 1)
            lines.append(_line(m[1], m[2], copies, money(m[4]) * copies))
    return _invoice(
        find(r"Invoice No\.\s*(\S+)", text),
        iso_date(find(r"Invoice Date:\s*(\w+ \d{1,2}, \d{4})", text)),
        "USD",
        "JF Books",
        lines,
    )


def ferdosi(text: list[str]) -> dict:
    """
    Item No. (ISBN)  Designation ... order no.  Quantity  St  PPU  Total. The order number
    ends the designation, sometimes run into it or wrapped onto the next line.
    """
    item = re.compile(
        r"^\s*(\d{9,13}X?)?\s*(.*?)\s*(?:(?<!\d)(\d{1,3})\s+)?(?:st\s+)?\d{1,3}(?: \d{3})*[.,]\d{2}\s+"
        r"(\d{1,3}(?: \d{3})*,\d{2})\s*$",
        re.I,
    )
    ref_at_end = re.compile(r"(\d{5,7}(?:F\d\d)?(?:-\d+)?)\s*$")
    lines: list[dict] = []
    for raw in text:
        m = item.match(raw)
        if m:
            ref = ref_at_end.search(m[2])
            title = m[2][: ref.start()] if ref else m[2]
            lines.append(_line(ref[1] if ref else "", title, m[3], money(m[4])))
        elif (
            lines and not lines[-1]["orderRef"] and (wrapped := ref_at_end.search(raw))
        ):
            # The designation wrapped: the order number is on the next line.
            lines[-1]["orderRef"] = wrapped[1]
    currency = find(r"\b([A-Z]{3})\s+[\d\s]*\d,\d{2}\s*$", text) or "USD"
    return _invoice(
        find(r"(?i)Invoice No\.?\s*(\d+)", text),
        iso_date(find(r"Invoice date\s+(\d{4}-\d{2}-\d{2})", text)),
        currency,
        "Ferdosi Media",
        lines,
    )


def asian_culture(text: list[str]) -> dict:
    """
    ORDER NO  TITLE  Q'TY  $ AMOUNT. Q'TY counts volumes ("(98 vols)"), so each line is
    one copy at its amount. BOX and POSTAGE lines are skipped.
    """
    item = re.compile(r"^\s*(\S*\d\S*)\s+(.*?)\s+\d+\s+\$\s*([\d,]*\.?\d+)\s*$")
    lines = []
    for m in map(item.match, text):
        if m and not re.match(r"(BOX|POSTAGE)", m[1], re.I) and money(m[3]) > 0:
            lines.append(_line(m[1], m[2], 1, money(m[3])))
    date = find(r"DATE\s+(\w+ \d{1,2} \d{4})", text)
    return _invoice(
        find(r"INVOICE NO\s+(\S+)", text),
        iso_date(date),
        "USD",
        "Asian Culture Press",
        lines,
    )


def beijing(text: list[str]) -> dict:
    """Box#  order no.[/note]title  qty本  price  [disc%off]sale price (USD)"""
    item = re.compile(
        r"^\s*\S*#\s+(\d+(?:F\d\d)?)(\S*)\s*(.*?)\s+(?:(\d+)[本套册]\s+)?[\d.]+\s+(?:\d+%off\s*)?([\d.]+)\s*$"
    )
    lines = []
    for m in map(item.match, text):
        if m:
            title = re.sub(r"^[/\w]*?(?=[^\x00-\x7f])", "", m[2] + m[3]) or m[3]
            lines.append(_line(m[1], title, m[4], money(m[5]) * max(int(m[4] or 1), 1)))
    found = re.search(
        r"(\d{1,2})(?:ST|ND|RD|TH)\.([A-Za-z]{3})\.(\d{4})",
        find(r"DATE:\s*(\S+)", text),
    )
    date = iso_date(f"{found[2]} {found[1]} {found[3]}") if found else ""
    return _invoice(
        find(r"INVOICE NO:\s*(\S+)", text),
        date,
        "USD",
        "Beijing Zhenben Technology",
        lines,
    )


# Vendor code -> (label, reader). Vendors not here (GANNANDO, CHINACLASSICS: their
# invoices are images) are read by Claude.
READERS = {
    "AMAZONCS-SUL": ("Amazon", amazon),
    "ASIANCULTURE-SUL": ("Asian Culture Press", asian_culture),
    "BEIJING-SUL": ("Beijing Zhenben (PDF)", beijing),
    "CIBTC-9999-SUL": ("CIBTC", cibtc),
    "CNPBEIJING-9999-SUL": ("CNPIEC", cnpiec),
    "FERDOSI-9999-SUL": ("Ferdosi Media", ferdosi),
    "JAPAN-SUL": ("Japan Publications Trading", japan),
    "JIFENGBOOKS-SUL": ("JF Books", jifeng),
    "PANMUN-9999-SUL": ("Panmun", panmun),
}


def read_with(code: str, contents: bytes) -> dict:
    label, reader = READERS[code]
    text = pdf_lines(contents)
    if not text:
        raise ParseError(
            "This PDF has no text (it is probably a scan). Choose “Read by Claude”."
        )
    invoice = reader(text)
    if not invoice["lines"]:
        raise ParseError(
            f"No item lines were found: this does not look like a {label} invoice. "
            "Choose the right vendor, or “Read by Claude”."
        )
    return invoice
