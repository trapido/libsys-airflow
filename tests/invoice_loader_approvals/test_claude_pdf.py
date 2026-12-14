import base64
import json
import pathlib

import pytest

from fake_anthropic import FakeClaude
from libsys_airflow.plugins.invoice_loader_approvals import parsers
from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.claude_pdf import (
    SCHEMA,
    ClaudePdf,
    clean_answer,
)
from libsys_airflow.plugins.invoice_loader_approvals.payloads import pages_as_sent

PDF = b"%PDF-1.4 pretend this is a scan"
CLARKES_REPLY = (
    pathlib.Path(__file__).parent / "fixtures" / "clarkes_claude_reply.json"
).read_text()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """Settings come from the environment, so no test ever consults Airflow."""
    monkeypatch.setenv("INVOICE_CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("INVOICE_CLAUDE_EFFORT", "medium")
    monkeypatch.setenv("INVOICE_CLAUDE_MAX_TOKENS", "32000")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _parse(*replies, filename="CLARKES.pdf"):
    fake = FakeClaude(*replies)
    return fake, ClaudePdf(client=fake.client()).parse(filename, PDF)


def _line(**overrides):
    """One line exactly as SCHEMA requires it."""
    line = {
        "isbn": "978-1-77615-071-7",
        "title": "A",
        "authors": [],
        "publisher": "",
        "place": "",
        "year": "",
        "pages": "",
        "language": "",
        "quantity": 1,
        "price": 10.5,
        "lineTotal": 10.5,
        "warning": "",
    }
    line.update(overrides)
    return line


def _answer(*lines, **overrides):
    """A whole answer exactly as SCHEMA requires it."""
    answer = {
        "vendorName": "Kemco",
        "invoiceNumber": "K1",
        "invoiceDate": "2026-02-10",
        "currency": "USD",
        "lines": list(lines) or [_line()],
        "charges": [],
        "printedSubtotal": None,
        "notes": [],
    }
    answer.update(overrides)
    return answer


# ---- a good answer -----------------------------------------------------------------


def test_clarkes_reply_becomes_a_parse_result():
    _, result = _parse(CLARKES_REPLY)

    assert result.parser == "claude-pdf"
    assert result.vendor_name == "Clarke's Bookshop"
    assert result.invoice["vendorInvoiceNo"] == "58213"
    assert result.invoice["invoiceDate"] == "2026-03-04"
    assert result.invoice["vendorCode"] == ""  # invoices never print FOLIO's code
    assert len(result.lines) == 20
    first = result.lines[0]
    assert (first["isbn"], first["quantity"], first["price"], first["lineTotal"]) == (
        "978-1-77615-071-7",
        1,
        22.48,
        22.48,
    )
    assert "v1" in first["warning"]
    assert result.charges == []
    assert result.meta == {
        "model": "claude-sonnet-5-5",
        "inputTokens": 1200,
        "outputTokens": 300,
    }
    assert "no shipping charge" in result.warnings[0]


def test_charges_and_printed_subtotal_are_kept():
    answer = _answer(
        _line(quantity=2, price=10.5, lineTotal=21),
        currency="usd",
        charges=[
            {"description": "Shipping", "amount": 111.5},
            {"description": "", "amount": 25},
        ],
        printedSubtotal=21,
    )
    _, result = _parse(json.dumps(answer))
    assert result.charges == [
        {"description": "Shipping", "amount": 111.5},
        {"description": "Charge", "amount": 25.0},
    ]
    assert result.printed_subtotal == 21
    assert result.invoice["currency"] == "USD"
    assert result.lines[0]["quantity"] == 2


# ---- the same fields and clean-ups as the spreadsheet readers ----------------------


def test_lines_get_the_same_fields_as_a_spreadsheet_reader():
    line = clean_answer(
        _answer(
            _line(
                authors=["Simbine, Antonia T.", "Chete, Louis N."],
                publisher="Kriter",
                place="İstanbul",
                year="2026",
                pages="504 s.",
                language="Turkish, English",
            )
        )
    )["lines"][0]
    assert line["author"] == "Simbine, Antonia T.; Chete, Louis N."  # one person each
    assert (line["publisher"], line["place"], line["year"]) == (
        "Kriter",
        "İstanbul",
        "2026",
    )
    assert line["pages"] == "504" and pages_as_sent(line["pages"]) == "504 pages"
    assert line["languages"] == ["tur", "eng"] and line["languagesUnknown"] == []


def test_n_a_and_blanks_are_empty_and_a_language_is_never_invented():
    line = clean_answer(
        _answer(_line(authors=["n/a", ""], publisher="N/A", pages="n/a", language=""))
    )["lines"][0]
    assert line["author"] == "" and line["publisher"] == "" and line["pages"] == ""
    assert line["languages"] == []


def test_every_reader_cleans_claudes_authors_the_same_way(monkeypatch):
    """The registry applies the one-person-per-name rule to Claude's answer too."""
    fake = FakeClaude(json.dumps(_answer(_line(authors=["Meade, Declan (ed.)"]))))
    monkeypatch.setattr(parsers, "CLAUDE", ClaudePdf(client=fake.client()))
    (line,) = parse_invoice("A.pdf", PDF, "claude-pdf").lines
    assert line["author"] == "Meade, Declan"


def test_missing_quantity_and_price_are_warnings_for_the_reviewer():
    line = clean_answer(_answer(_line(quantity=None, price=None)))["lines"][0]
    assert line["quantity"] == 1 and line["price"] is None
    assert "Quantity not shown, assumed 1." in line["warning"]
    assert "Price not read." in line["warning"]


def test_a_quantity_below_one_is_set_to_one_with_a_warning():
    line = clean_answer(_answer(_line(quantity=0)))["lines"][0]
    assert line["quantity"] == 1 and "set to 1: check it" in line["warning"]


def test_an_unreadable_date_and_currency_fall_back_with_a_note():
    clean = clean_answer(_answer(invoiceDate="3rd of April", currency="dollars"))
    assert clean["invoiceDate"] == "" and clean["currency"] == "USD"
    assert any("3rd of April" in n for n in clean["notes"])


def test_an_invoice_with_no_lines_is_a_note_not_an_error():
    clean = clean_answer(_answer(lines=[]))
    assert clean["lines"] == []
    assert any("no item lines" in n for n in clean["notes"])


# ---- exactly what is sent ----------------------------------------------------------


def test_the_request_requires_the_schema_and_has_the_pdf_and_prompt():
    fake, _ = _parse(CLARKES_REPLY)
    request = fake.requests[0]

    assert request["model"] == "claude-sonnet-5-5"
    assert request["max_tokens"] == 32000
    assert request["stream"] is True
    assert request["output_config"] == {
        "format": {"type": "json_schema", "schema": SCHEMA},
        "effort": "medium",
    }
    document, prompt = request["messages"][0]["content"]
    assert document["type"] == "document"
    assert document["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(document["source"]["data"]) == PDF
    assert "Clarke's Bookshop" in prompt["text"]  # the vendor note
    words = " ".join(prompt["text"].split())
    assert "Never infer it from the title" in words
    assert "Never put two people in one entry" in words

    # Settings the current models reject.
    for risky in ("tool_choice", "tools", "temperature", "top_p", "top_k", "thinking"):
        assert risky not in request


def test_the_schema_fixes_every_field_and_allows_no_others():
    def objects(schema):
        if schema.get("type") == "object":
            yield schema
            for value in schema["properties"].values():
                yield from objects(value)
        if schema.get("type") == "array":
            yield from objects(schema["items"])

    for obj in objects(SCHEMA):
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])


def test_one_request_per_pdf():
    fake, _ = _parse(CLARKES_REPLY)
    assert len(fake.requests) == 1
    assert [m["role"] for m in fake.requests[0]["messages"]] == ["user"]


def test_effort_none_leaves_only_the_format(monkeypatch):
    monkeypatch.setenv("INVOICE_CLAUDE_EFFORT", "none")
    fake, _ = _parse(CLARKES_REPLY)
    assert fake.requests[0]["output_config"] == {
        "format": {"type": "json_schema", "schema": SCHEMA}
    }


@pytest.mark.parametrize("effort", ["medium", "low", "none"])
def test_show_request_is_exactly_what_is_sent(monkeypatch, effort):
    """--show-request exists so you can see what would be sent. It must not disagree."""
    monkeypatch.setenv("INVOICE_CLAUDE_EFFORT", effort)
    fake, _ = _parse(CLARKES_REPLY)
    shown = ClaudePdf().request_summary(PDF)

    sent = fake.requests[0]
    sent.pop("stream")  # added by the SDK when streaming, not part of our request
    sent["messages"][0]["content"][0]["source"] = f"<PDF, {len(PDF)} bytes>"
    assert shown == sent
    assert ("effort" in shown["output_config"]) == (effort != "none")


def test_the_model_is_configurable(monkeypatch):
    monkeypatch.setenv("INVOICE_CLAUDE_MODEL", "claude-sonnet-5")
    fake, result = _parse(CLARKES_REPLY)
    assert fake.requests[0]["model"] == "claude-sonnet-5"
    assert result.meta["model"] == "claude-sonnet-5"


def test_the_debug_record_is_readable_and_has_no_pdf_data():
    _, result = _parse(CLARKES_REPLY)
    text = json.dumps(result.debug)

    assert base64.b64encode(PDF).decode() not in text
    assert "<PDF, 31 bytes>" in text
    assert result.debug["settings"]["model"] == "claude-sonnet-5-5"
    assert result.debug["stopReason"] == "end_turn"
    assert result.debug["usage"]["inputTokens"] == 1200
    assert result.debug["reply"] == CLARKES_REPLY  # exactly what Claude said
    assert len(result.debug["parsed"]["lines"]) == 20


# ---- failure -------------------------------------------------------------------------


def test_an_answer_that_is_not_the_invoice_shape_is_an_error_not_a_retry():
    fake = FakeClaude("not json")
    with pytest.raises(ParseError, match="could not be read as an invoice") as caught:
        ClaudePdf(client=fake.client()).parse("x.pdf", PDF)
    assert len(fake.requests) == 1
    assert caught.value.debug["reply"] == "not json"


def test_an_answer_cut_off_by_the_token_limit_is_reported():
    fake = FakeClaude(('{"lines": [', "max_tokens"))
    with pytest.raises(ParseError, match="cut off") as caught:
        ClaudePdf(client=fake.client()).parse("x.pdf", PDF)
    assert len(fake.requests) == 1
    assert caught.value.debug["stopReason"] == "max_tokens"


def test_a_refusal_is_reported():
    fake = FakeClaude(("", "refusal"))
    with pytest.raises(ParseError, match="declined"):
        ClaudePdf(client=fake.client()).parse("x.pdf", PDF)


def test_a_rejected_api_key_says_what_to_do():
    fake = FakeClaude(401)
    with pytest.raises(ParseError, match="was not accepted") as caught:
        ClaudePdf(client=fake.client()).parse("x.pdf", PDF)
    message = str(caught.value)
    assert "ANTHROPIC_API_KEY Airflow Variable" in message
    assert (
        "https://aiapi-prod.stanford.edu" in message and "invalid x-api-key" in message
    )
    assert "error" in caught.value.debug  # kept in the .parse.json record


def test_a_missing_api_key_says_what_to_set(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setattr("airflow.sdk.Variable.get", lambda *args, **kwargs: None)
    with pytest.raises(ParseError, match="ANTHROPIC_API_KEY"):
        ClaudePdf().parse("x.pdf", PDF)


# ---- where requests go: Stanford's gateway, or Anthropic directly ----------------------


def test_by_default_requests_go_to_stanfords_gateway_with_a_bearer_token():
    client = ClaudePdf()._make_client()
    assert str(client.base_url).rstrip("/") == "https://aiapi-prod.stanford.edu"
    assert client.auth_token == "test-key"
    assert client.api_key is None  # no X-Api-Key header: the gateway wants Bearer


def test_a_direct_anthropic_key_goes_to_anthropic_as_an_api_key(monkeypatch):
    monkeypatch.setenv("INVOICE_CLAUDE_BASE_URL", "https://api.anthropic.com")
    client = ClaudePdf()._make_client()
    assert str(client.base_url).rstrip("/") == "https://api.anthropic.com"
    assert client.api_key == "test-key" and client.auth_token is None
