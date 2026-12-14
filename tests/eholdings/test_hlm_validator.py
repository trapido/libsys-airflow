"""
Unit tests for the EBSCO HLM connection validator.

No FOLIO or Metadb connection is needed: the FolioClient, Postgres hook and
email sender are replaced with mocks.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from airflow.exceptions import AirflowException
from folioclient import FolioConnectionError, FolioResourceNotFoundError

from libsys_airflow.plugins.eholdings import hlm_validator
from libsys_airflow.plugins.eholdings.hlm_validator import (
    combine_results,
    create_batches,
    eholdings_endpoint,
    fetch_agreement_lines,
    send_report,
    validate_batch,
)

FOLIO_UI = "https://folio.example.edu"


def _line(n, connection_type="EKB-PACKAGE", package_id=None):
    return {
        "agreement_id": f"agr-{n}",
        "agreement_line_id": f"line-{n}",
        "description": f"Package {n}",
        "connection_type": connection_type,
        "package_id": package_id or f"19-{n}",
    }


def _not_found():
    request = httpx.Request("GET", "https://okapi.example.edu/eholdings/packages/x")
    return FolioResourceNotFoundError(
        request=request, response=httpx.Response(404, request=request)
    )


def _client(side_effect=None):
    fc = MagicMock()
    fc.__enter__.return_value = fc
    fc.folio_get.side_effect = side_effect
    return fc


def _batch(lines):
    return {"batch_num": 1, "total_batches": 1, "agreement_lines": lines}


@pytest.mark.parametrize(
    "connection_type, package_id, expected",
    [
        ("EKB-PACKAGE", "19-123", "/eholdings/packages/19-123"),
        ("EKB-TITLE", "19-123-456", "/eholdings/titles/456"),
        ("OTHER", "19-123", None),
    ],
)
def test_eholdings_endpoint(connection_type, package_id, expected):
    assert eholdings_endpoint(connection_type, package_id) == expected


def test_fetch_agreement_lines():
    hook = MagicMock()
    hook.get_records.return_value = [("a1", "l1", "Desc", "EKB-PACKAGE", "19-1")]

    assert fetch_agreement_lines(pg_hook=hook) == [
        {
            "agreement_id": "a1",
            "agreement_line_id": "l1",
            "description": "Desc",
            "connection_type": "EKB-PACKAGE",
            "package_id": "19-1",
        }
    ]


def test_create_batches():
    batches = create_batches([_line(n) for n in range(5)], batch_size=2)

    assert [len(b["agreement_lines"]) for b in batches] == [2, 2, 1]
    assert [b["batch_num"] for b in batches] == [1, 2, 3]
    assert all(b["total_batches"] == 3 for b in batches)


def test_create_batches_empty():
    assert create_batches([]) == []


def test_validate_batch_reports_only_not_found():
    lines = [_line(1), _line(2), _line(3, connection_type="OTHER")]
    fc = _client(side_effect=[{"id": "19-1"}, _not_found()])

    failures = validate_batch(_batch(lines), client=fc, folio_ui_url=FOLIO_UI, delay=0)

    assert failures == [
        {
            "description": "Package 2",
            "package_id": "19-2",
            "connection_type": "EKB-PACKAGE",
            "url": f"{FOLIO_UI}/erm/agreements/agr-2/line/line-2",
        }
    ]
    # The unknown connection type is skipped without a lookup
    assert fc.folio_get.call_count == 2


def test_validate_batch_retries_on_network_error():
    request = httpx.Request("GET", "https://okapi.example.edu")
    fc = _client(side_effect=FolioConnectionError("down", request=request))

    with pytest.raises(AirflowException, match="will retry"):
        validate_batch(_batch([_line(1)]), client=fc, folio_ui_url=FOLIO_UI, delay=0)


def test_validate_batch_skips_unexpected_error():
    fc = _client(side_effect=[ValueError("bad json"), _not_found()])

    failures = validate_batch(
        _batch([_line(1), _line(2)]), client=fc, folio_ui_url=FOLIO_UI, delay=0
    )

    assert [f["package_id"] for f in failures] == ["19-2"]


def test_combine_results():
    assert combine_results([[{"a": 1}], [], [{"b": 2}]]) == [{"a": 1}, {"b": 2}]


@pytest.fixture
def dag_run():
    return SimpleNamespace(
        run_id="scheduled__2026-01-01", dag_id="folio_hlm_connection_validator"
    )


def _failure():
    return {
        "description": "Package 2",
        "package_id": "19-2",
        "connection_type": "EKB-PACKAGE",
        "url": f"{FOLIO_UI}/erm/agreements/agr-2/line/line-2",
    }


def test_send_report_no_failures(mocker, dag_run, tmp_path):
    send_email = mocker.patch.object(hlm_validator, "send_email_with_server_name")

    assert send_report([], dag_run=dag_run, report_dir=tmp_path) == 0
    send_email.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_send_report_production_emails(mocker, dag_run, tmp_path):
    mocker.patch.object(hlm_validator, "is_production", return_value=True)
    mocker.patch.object(
        hlm_validator, "dag_run_url", return_value="https://airflow/run"
    )
    mocker.patch.object(
        hlm_validator, "eru_emails", return_value=["eresources@example.edu"]
    )
    send_email = mocker.patch.object(hlm_validator, "send_email_with_server_name")

    assert send_report([_failure()], dag_run=dag_run, report_dir=tmp_path) == 1

    kwargs = send_email.call_args.kwargs
    assert kwargs["to"] == ["eresources@example.edu"]
    assert kwargs["subject"] == "EBSCO Package Validation Report - 1 Missing Packages"
    assert "19-2" in kwargs["html_content"]
    assert "https://airflow/run" in kwargs["html_content"]
    assert list(tmp_path.iterdir()) == []


def test_send_report_production_needs_the_eru_email(mocker, dag_run, tmp_path):
    mocker.patch.object(hlm_validator, "is_production", return_value=True)
    mocker.patch.object(hlm_validator, "eru_emails", return_value=[])
    send_email = mocker.patch.object(hlm_validator, "send_email_with_server_name")

    with pytest.raises(AirflowException, match="AIRFLOW_VAR_ERU_EMAIL"):
        send_report([_failure()], dag_run=dag_run, report_dir=tmp_path)
    send_email.assert_not_called()


def test_eru_emails_reads_the_variable(mocker):
    mocker.patch.object(
        hlm_validator.Variable, "get", return_value=" a@example.edu, b@example.edu ,"
    )
    assert hlm_validator.eru_emails() == ["a@example.edu", "b@example.edu"]


def test_eru_emails_empty_when_unset(mocker):
    mocker.patch.object(hlm_validator.Variable, "get", return_value="")
    assert hlm_validator.eru_emails() == []


def test_send_report_non_production_writes_file(mocker, dag_run, tmp_path):
    mocker.patch.object(hlm_validator, "is_production", return_value=False)
    send_email = mocker.patch.object(hlm_validator, "send_email_with_server_name")

    assert send_report([_failure()], dag_run=dag_run, report_dir=tmp_path) == 1

    send_email.assert_not_called()
    (report_file,) = tmp_path.iterdir()
    text = report_file.read_text()
    assert "Total Missing Packages: 1" in text
    assert f"{FOLIO_UI}/erm/agreements/agr-2/line/line-2" in text
