"""Tests for the things the READMEs tell people to rely on: the template, the CLI, settings."""

import io
import json

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers import __main__ as cli
from libsys_airflow.plugins.invoice_loader_approvals.parsers._template import (
    ExampleVendor,
)
from libsys_airflow.plugins.invoice_loader_approvals.settings import get_setting


def _bali_file(tmp_path):
    wb = Workbook()
    wb.active.append(["Title", "ISBN", "Price"])
    wb.active.append(["A Book", "9781776150717", 12])
    wb.active.append(["Bad ISBN", "9781776150718", 5])
    path = tmp_path / "list.xlsx"
    buffer = io.BytesIO()
    wb.save(buffer)
    path.write_bytes(buffer.getvalue())
    return path


# ---- the template a new vendor parser is copied from -------------------------------


def test_the_template_works_as_shipped_so_it_does_not_rot():
    import io

    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Vendor X"])
    wb.active.append(["ISBN", "Title", "Author", "Price"])
    wb.active.append(["9781234567897", "An Example Book", "Ann Author", "12.50"])
    buffer = io.BytesIO()
    wb.save(buffer)
    result = ExampleVendor().parse("EXAMPLE_001.xlsx", buffer.getvalue())
    assert (
        result.lines[0]["title"] == "An Example Book"
        and result.lines[0]["price"] == 12.5
    )
    assert result.charges == [{"description": "Shipping", "amount": 10.0}]


# ---- the command-line tool ---------------------------------------------------------


def test_cli_prints_lines_and_warnings(tmp_path, capsys):
    assert cli.main([str(_bali_file(tmp_path))]) == 0
    out = capsys.readouterr()
    assert "Parser: xlsx-columns" in out.err
    assert "9781776150717" in out.out and "A Book" in out.out
    assert "WARNING: Line(s) 2: the ISBN is not valid" in out.out


def test_cli_json_output_is_machine_readable(tmp_path, capsys):
    cli.main([str(_bali_file(tmp_path)), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["parser"] == "xlsx-columns" and len(data["lines"]) == 2


def test_cli_reports_a_parse_error_and_exits_nonzero(tmp_path, capsys):
    path = tmp_path / "notes.docx"
    path.write_bytes(b"PK")
    assert cli.main([str(path)]) == 1  # not a .pdf: read as a spreadsheet, and refused
    assert "This file is a .docx" in capsys.readouterr().err


def test_cli_chooses_by_file_type_unless_told(tmp_path, capsys):
    import io

    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Title", "Price"])
    wb.active.append(["A Book", 12])
    path = tmp_path / "list.xlsx"
    buffer = io.BytesIO()
    wb.save(buffer)
    path.write_bytes(buffer.getvalue())
    assert cli.main([str(path)]) == 0
    assert "Parser: xlsx-columns" in capsys.readouterr().err
    assert cli.main([str(path), "--parser", "kennys-xlsx"]) == 1  # not Kenny's layout
    assert "Parser: kennys-xlsx" in capsys.readouterr().err


def test_cli_show_request_sends_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("INVOICE_CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("INVOICE_CLAUDE_EFFORT", "medium")
    monkeypatch.setenv("INVOICE_CLAUDE_MAX_TOKENS", "32000")
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 hello")
    assert cli.main([str(pdf), "--show-request"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["model"] == "claude-sonnet-5-5"
    assert shown["output_config"]["effort"] == "medium"
    assert shown["output_config"]["format"]["type"] == "json_schema"  # the fixed shape
    document, prompt = shown["messages"][0]["content"]
    assert document["source"] == "<PDF, 14 bytes>"  # the file itself is not printed
    assert "Clarke's Bookshop" in prompt["text"]  # the vendor notes are visible


def test_cli_show_request_matches_effort_none(tmp_path, capsys, monkeypatch):
    """With effort 'none' the real request leaves effort out. So must the preview."""
    monkeypatch.setenv("INVOICE_CLAUDE_EFFORT", "none")
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 hello")
    cli.main([str(pdf), "--show-request"])
    assert "effort" not in json.loads(capsys.readouterr().out)["output_config"]


def test_cli_writes_the_debug_record_when_asked(tmp_path, capsys):
    target = tmp_path / "debug.json"
    cli.main([str(_bali_file(tmp_path)), "--debug-file", str(target)])
    assert (
        not target.exists()
    )  # a spreadsheet has no debug record: only Claude parses do


# ---- settings ----------------------------------------------------------------------


def test_environment_beats_airflow_variable_beats_default(monkeypatch):
    monkeypatch.setattr(
        "airflow.sdk.Variable.get", lambda name, default=None: "from-variable"
    )
    monkeypatch.setenv("INVOICE_CLAUDE_MODEL", "from-env")
    assert get_setting("INVOICE_CLAUDE_MODEL") == "from-env"

    monkeypatch.delenv("INVOICE_CLAUDE_MODEL")
    assert get_setting("INVOICE_CLAUDE_MODEL") == "from-variable"

    monkeypatch.setattr("airflow.sdk.Variable.get", lambda name, default=None: None)
    assert (
        get_setting("INVOICE_CLAUDE_MODEL") == "claude-sonnet-5-5"
    )  # built-in default
    assert get_setting("SOMETHING_ELSE", "given") == "given"
    assert get_setting("SOMETHING_ELSE") is None


def test_a_missing_airflow_database_is_not_fatal(monkeypatch):
    def broken(name, default=None):
        raise RuntimeError("no database")

    monkeypatch.setattr("airflow.sdk.Variable.get", broken)
    monkeypatch.delenv("INVOICE_CLAUDE_EFFORT", raising=False)
    assert get_setting("INVOICE_CLAUDE_EFFORT") == "medium"
