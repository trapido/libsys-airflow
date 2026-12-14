"""
Reads a PDF invoice with Claude. Used for scans (Clarke's) and for any vendor that has no
parser of its own. A person reviews everything it returns on the next screen, exactly as
for a spreadsheet: the same fields, the same clean-ups and the same checks (checks.py).

How a request goes, so you can follow it by hand:

  1. The PDF goes to the Claude API as a document, with the prompt below and SCHEMA as
     the required answer format (structured outputs: output_config.format). The API
     makes the answer follow SCHEMA, so it is always the same JSON structure.
  2. One request per PDF. The answer is cleaned up the way the spreadsheet readers clean
     their cells (clean_answer): "n/a" is empty, "504 s." is 504 pages, language names
     become MARC codes, each author is one person. Anything odd becomes a warning that
     staff see on the review screen; nothing is sent back to Claude.
  3. Everything sent and received is returned as result.debug, and the upload page saves
     it as <draft id>.parse.json. Open that file to see what happened.

The structure is fixed; the values can still differ slightly between two runs on the same
PDF (a hard-to-read digit, say), which is why every line is reviewed.

To try it without the web app:
    python -m libsys_airflow.plugins.invoice_loader_approvals.parsers invoice.pdf --show-request
    python -m libsys_airflow.plugins.invoice_loader_approvals.parsers invoice.pdf

Deliberately avoided: thinking settings, sampling settings (temperature etc.), forced
tool choice and assistant prefill, which the current models reject.
"""

import base64
import copy
import json
import logging

from datetime import date

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import (
    DEFAULT_CURRENCY,
    ParseError,
    Parser,
    ParseResult,
    make_charge,
    make_line,
    new_header,
    optional_text,
    page_count,
    text,
)
from libsys_airflow.plugins.invoice_loader_approvals.parsers.languages import (
    language_codes,
)
from libsys_airflow.plugins.invoice_loader_approvals.settings import get_setting

logger = logging.getLogger(__name__)

# ---- what Claude is asked ----------------------------------------------------------

SYSTEM_PROMPT = (
    "You extract data from vendor invoices for a university library's acquisitions "
    "department. Accuracy matters more than completeness: copy what is printed, never "
    "guess, and say when you are unsure."
)

# One line per vendor whose invoices need a rule. Claude applies a note when it
# recognizes the vendor on the invoice. To add a vendor, add a line here.
VENDOR_NOTES = [
    "Clarke's Bookshop (Cape Town): the columns are Qty, Price, VAT and Total, where "
    "Price includes VAT and Total equals Price minus VAT. Use the Total column as both "
    "'price' and 'lineTotal'. Ignore the handwritten check marks. Dates are printed "
    "day/month/year (04/03/2026 is 4 March 2026). The invoice number is printed as "
    "CIV58213 but the library records only the digits, so give '58213'.",
]

PROMPT = """\
This is a vendor invoice (a PDF, possibly a paper scan) received by a university library.
Extract it in the required format.

Rules:
- One entry in "lines" for each book (or other item ordered), in the order printed.
- "authors": one entry per person, each written "Surname, Given names" when you can tell
  which is the surname, otherwise as printed. Never put two people in one entry. Leave
  out editor marks such as "(Ed.)" and "et al.". An organization printed as the author
  is one entry. [] if none is printed.
- "language": only if the invoice prints the language of the book; otherwise "". Never
  infer it from the title.
- "place", "year", "pages": as printed for that book (the place of publication, the
  year of publication, the number of pages), otherwise "".
- "price" is the price of ONE copy that the library pays: after any discount, and
  excluding VAT or sales tax when the invoice shows it separately.
- "lineTotal" is the amount the invoice prints for the whole line on that same basis,
  or null if it prints none.
- Shipping, postage, handling, freight, bank or wire fees and similar go in "charges",
  never in "lines". Use the amount shown. Do not list taxes as charges.
- "printedSubtotal" is the invoice's own subtotal of its item lines, before shipping and
  tax, or null if not printed.
- Copy ISBNs digit by digit and never guess. If a digit is hard to read, give your best
  reading and explain in that line's "warning". Leave "warning" empty otherwise.
- Handwriting, check marks and stamps were added by staff: ignore them, unless a
  handwritten note changes the meaning of a line (for example a volume number), in which
  case mention it in that line's "warning".
- Use "" for text you cannot find and null for numbers you cannot find. Never invent.
- The invoice may run over several pages. Include every page. If pages seem to be
  missing (for example no totals), say so in "notes".
{vendor_notes}"""


def _text(description: str) -> dict:
    return {"type": "string", "description": description}


def _number_or_null(description: str) -> dict:
    return {"anyOf": [{"type": "number"}, {"type": "null"}], "description": description}


def _object(properties: dict) -> dict:
    """Every field required and no others: the answer always has exactly this shape."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


# The answer's structure, enforced by the API. Change it here and in clean_answer.
SCHEMA = _object(
    {
        "vendorName": _text("The vendor's name as printed."),
        "invoiceNumber": _text('The vendor\'s invoice number, or "".'),
        "invoiceDate": _text('YYYY-MM-DD, or "" if not printed or unreadable.'),
        "currency": _text("Three-letter code such as USD."),
        "lines": {
            "type": "array",
            "items": _object(
                {
                    "isbn": _text(
                        "The ISBN as printed, or whatever identifier is in the ISBN "
                        'column, or "".'
                    ),
                    "title": _text("The title as printed."),
                    "authors": {
                        "type": "array",
                        "items": _text("One person (or one organization)."),
                    },
                    "publisher": _text('The publisher as printed, or "".'),
                    "place": _text('The place of publication as printed, or "".'),
                    "year": _text('The year of publication as printed, or "".'),
                    "pages": _text('The number of pages as printed, or "".'),
                    "language": _text('The language, only if printed, or "".'),
                    "quantity": {
                        "anyOf": [{"type": "integer"}, {"type": "null"}],
                        "description": "Copies ordered, or null if not printed.",
                    },
                    "price": _number_or_null("The price of one copy the library pays."),
                    "lineTotal": _number_or_null("The amount printed for the line."),
                    "warning": _text('Anything a reviewer should check, or "".'),
                }
            ),
        },
        "charges": {
            "type": "array",
            "items": _object(
                {
                    "description": _text("Shipping, postage, a bank fee, ..."),
                    "amount": {"type": "number"},
                }
            ),
        },
        "printedSubtotal": _number_or_null("The invoice's own subtotal of its items."),
        "notes": {"type": "array", "items": _text("Something a reviewer should know.")},
    }
)


def build_prompt() -> str:
    notes = ""
    if VENDOR_NOTES:
        notes = "\nNotes about specific vendors:\n" + "\n".join(
            f"- {n}" for n in VENDOR_NOTES
        )
    return PROMPT.replace("{vendor_notes}", notes)


# ---- turning Claude's answer into lines --------------------------------------------


def _amount(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _line(raw: dict) -> dict:
    """One line, cleaned exactly as a spreadsheet reader cleans its cells."""
    warnings = [text(raw["warning"])] if text(raw["warning"]) else []
    quantity = raw["quantity"]
    if quantity is None:
        quantity = 1
        warnings.append("Quantity not shown, assumed 1.")
    elif quantity < 1:
        warnings.append(f"Quantity read as {quantity}, set to 1: check it.")
        quantity = 1
    price = _amount(raw["price"])
    if price is None:
        warnings.append("Price not read.")
    codes, unknown = language_codes(optional_text(raw["language"]))
    return make_line(
        isbn=optional_text(raw["isbn"]),
        title=" ".join(text(raw["title"]).split()),
        author="; ".join(optional_text(a) for a in raw["authors"] if optional_text(a)),
        publisher=optional_text(raw["publisher"]),
        quantity=quantity,
        price=price,
        lineTotal=_amount(raw["lineTotal"]),
        place=optional_text(raw["place"]),
        year=optional_text(raw["year"]),
        pages=page_count(raw["pages"]),
        languages=codes,
        languagesUnknown=unknown,
        warning=" ".join(warnings),
    )


def clean_answer(data: dict) -> dict:
    """
    Claude's answer (already in SCHEMA's shape) as the parts of a ParseResult. Values the
    schema cannot check (a real date, a currency code) are cleaned here, with a note.
    """
    notes = [text(x) for x in data["notes"] if text(x)]
    invoice_date = text(data["invoiceDate"])
    try:
        date.fromisoformat(invoice_date)
    except ValueError:
        if invoice_date:
            notes.append(
                f"The invoice date could not be read reliably (got {invoice_date!r})."
            )
        invoice_date = ""
    currency = text(data["currency"]).upper()
    if len(currency) != 3 or not currency.isalpha():
        currency = DEFAULT_CURRENCY
    lines = [_line(raw) for raw in data["lines"]]
    if not lines:
        notes.append(
            "Claude found no item lines on this invoice. Compare with the PDF."
        )
    return {
        "vendorName": text(data["vendorName"]),
        "invoiceNumber": text(data["invoiceNumber"]),
        "invoiceDate": invoice_date,
        "currency": currency,
        "lines": lines,
        "charges": [
            make_charge(text(c["description"]) or "Charge", float(c["amount"]))
            for c in data["charges"]
        ],
        "printedSubtotal": _amount(data["printedSubtotal"]),
        "notes": notes,
    }


# ---- the parser --------------------------------------------------------------------


def _describe(messages: list[dict], pdf_size: int) -> list[dict]:
    """A copy of the messages that is readable: the PDF's base64 is replaced by its size."""
    shown = copy.deepcopy(messages)
    for message in shown:
        if isinstance(message["content"], list):
            for block in message["content"]:
                if block.get("type") == "document":
                    block["source"] = f"<PDF, {pdf_size} bytes>"
    return shown


class ClaudePdf(Parser):
    """
    read() is the request itself (the PDF, a prompt, a schema; streaming; refusals and
    cut-off answers) and returns Claude's answer as a dict in the schema's shape. Another
    workflow that reads PDFs differently subclasses this and changes system, schema and
    prompt() (see invoice_loader/reader.py); parse() is this workflow's own use of it.
    """

    name = "claude-pdf"
    label = "PDF invoice, read by Claude"
    file_type = ".pdf"
    system = SYSTEM_PROMPT
    schema = SCHEMA

    def prompt(self) -> str:
        return build_prompt()

    def __init__(self, client=None):
        self._client = (
            client  # tests pass a client; normally it is built from the settings
        )

    def _settings(self) -> dict:
        """
        The settings in the form they are used. The real request and --show-request both
        start from this, so they cannot disagree.
        """
        effort = get_setting("INVOICE_CLAUDE_EFFORT")
        return {
            "baseUrl": get_setting("INVOICE_CLAUDE_BASE_URL"),
            "model": get_setting("INVOICE_CLAUDE_MODEL"),
            "effort": None if effort == "none" else effort,
            "max_tokens": int(get_setting("INVOICE_CLAUDE_MAX_TOKENS")),
        }

    def _user_message(self, contents: bytes) -> dict:
        """The PDF and the prompt, as one message."""
        return {
            "role": "user",
            "content": [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.standard_b64encode(contents).decode("ascii"),
                    },
                },
                {"type": "text", "text": self.prompt()},
            ],
        }

    def _build_request(self, settings: dict, messages: list[dict]) -> dict:
        """Exactly what is sent to Claude. The only place the request is assembled."""
        output_config: dict = {"format": {"type": "json_schema", "schema": self.schema}}
        if settings["effort"]:
            output_config["effort"] = settings["effort"]
        return {
            "model": settings["model"],
            "max_tokens": settings["max_tokens"],
            "system": self.system,
            "messages": messages,
            "output_config": output_config,
        }

    def request_summary(self, contents: bytes) -> dict:
        """
        What would be sent, without sending it: the real request, with the PDF's data
        replaced by its size. Used by the command-line tool's --show-request.
        """
        messages = _describe([self._user_message(contents)], len(contents))
        return self._build_request(self._settings(), messages)

    def _make_client(self):
        api_key = get_setting("ANTHROPIC_API_KEY")
        if not api_key:
            raise ParseError(
                "No Anthropic API key is set. Add the ANTHROPIC_API_KEY Airflow Variable "
                "(or environment variable), or upload a spreadsheet instead."
            )
        import anthropic

        base_url = get_setting("INVOICE_CLAUDE_BASE_URL")
        if "api.anthropic.com" in str(base_url):
            return anthropic.Anthropic(api_key=api_key, base_url=base_url)
        # Stanford's AI API Gateway (or another gateway): the key goes as a Bearer token
        return anthropic.Anthropic(auth_token=api_key, base_url=base_url)

    def _ask(self, client, request: dict):
        """One request. Returns (reply text, stop reason, token usage)."""
        import anthropic

        try:
            # Streaming, because a long invoice can take longer than a plain request allows.
            with client.messages.stream(**request) as stream:
                message = stream.get_final_message()
        except anthropic.AuthenticationError as error:
            raise ParseError(
                "The API key in the ANTHROPIC_API_KEY Airflow Variable was not accepted "
                f"by {get_setting('INVOICE_CLAUDE_BASE_URL')}. A Stanford AI API Gateway "
                "key works only with https://aiapi-prod.stanford.edu (the default "
                "INVOICE_CLAUDE_BASE_URL); a direct Anthropic key (sk-ant-api...) only "
                "with https://api.anthropic.com. Check the key and that setting, then "
                f"upload again. ({error.message})"
            ) from error
        except anthropic.APIError as error:
            raise ParseError(f"The Claude request failed: {error}") from error
        reply = "".join(block.text for block in message.content if block.type == "text")
        usage = {
            "inputTokens": message.usage.input_tokens,
            "outputTokens": message.usage.output_tokens,
        }
        return reply, message.stop_reason, usage

    def read(self, filename: str, contents: bytes) -> tuple[dict, dict]:
        """
        Claude's answer, in self.schema's shape, and the debug record (what was sent and
        received). A failed request, a refusal or a cut-off answer is a ParseError that
        carries the debug record.
        """
        settings = self._settings()
        client = self._client or self._make_client()
        messages = [self._user_message(contents)]
        debug: dict = {
            "parser": self.name,
            "file": filename,
            "settings": settings,
            "system": self.system,
            "messages": _describe(messages, len(contents)),
        }

        logger.info(f"Asking {settings['model']} to read {filename}")
        try:
            reply, stop_reason, usage = self._ask(
                client, self._build_request(settings, messages)
            )
        except ParseError as error:
            debug["error"] = str(error)
            error.debug = debug
            raise
        debug.update(reply=reply, stopReason=stop_reason, usage=usage)

        # A cut-off answer or a refusal need not follow the schema.
        if stop_reason == "max_tokens":
            raise ParseError(
                "Claude's answer was cut off, so this invoice may be too long for one "
                "request. Split the PDF into parts, or raise INVOICE_CLAUDE_MAX_TOKENS.",
                debug,
            )
        if stop_reason == "refusal":
            raise ParseError("Claude declined to read this document.", debug)
        try:
            return json.loads(reply), debug
        except ValueError as error:
            raise ParseError(
                f"Claude's answer could not be read as an invoice ({error}).", debug
            ) from error

    def parse(self, filename: str, contents: bytes) -> ParseResult:
        data, debug = self.read(filename, contents)
        try:
            clean = clean_answer(data)
        except (KeyError, TypeError) as error:
            raise ParseError(
                f"Claude's answer could not be read as an invoice ({error}).", debug
            ) from error

        debug["parsed"] = clean
        settings, usage = debug["settings"], debug["usage"]
        return ParseResult(
            parser=self.name,
            invoice=new_header(
                vendorInvoiceNo=clean["invoiceNumber"],
                invoiceDate=clean["invoiceDate"],
                currency=clean["currency"],
            ),
            lines=clean["lines"],
            charges=clean["charges"],
            warnings=clean["notes"],
            vendor_name=clean["vendorName"],
            printed_subtotal=clean["printedSubtotal"],
            meta={"model": settings["model"], **usage},
            debug=debug,
        )
