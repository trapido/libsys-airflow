"""
Write-path tests for DatabaseOperations against a real Postgres.

These exercise COPY, the empty-string standardization, delete-then-insert
idempotency, and the unique constraint. They require a Postgres reachable via
the EUSAGE_TEST_DSN env var (libpq DSN), e.g.:

    EUSAGE_TEST_DSN="host=localhost port=5432 user=u password=p dbname=metadb"

If EUSAGE_TEST_DSN is unset the module is skipped, so unit CI stays DB-free.
"""

import json
import os
from pathlib import Path

import pandas as pd
import psycopg2
import pytest
from sqlalchemy import create_engine, text

from libsys_airflow.plugins.eusage.eusage_utils import (
    DatabaseOperations,
    JSONParser,
)

DSN = os.environ.get("EUSAGE_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="EUSAGE_TEST_DSN not set")

FIXTURES = Path(__file__).parent / "eusage_file_fixtures"
SCHEMA_SQL = (
    Path(__file__).parents[2]
    / "libsys_airflow"
    / "plugins"
    / "eusage"
    / "sql"
    / "schema.sql"
)


def _sqlalchemy_url(dsn: str) -> str:
    parts = dict(kv.split("=", 1) for kv in dsn.split())
    return (
        f"postgresql+psycopg2://{parts['user']}:{parts['password']}"
        f"@{parts['host']}:{parts.get('port', '5432')}/{parts['dbname']}"
    )


class _Hook:
    """Minimal stand-in for PostgresHook exposing only what DatabaseOperations uses."""

    def __init__(self, dsn):
        self._dsn = dsn
        self._url = _sqlalchemy_url(dsn)

    def get_sqlalchemy_engine(self):
        return create_engine(self._url)

    def get_conn(self):
        return psycopg2.connect(self._dsn)


@pytest.fixture(scope="module")
def db():
    hook = _Hook(DSN)
    # Create the tables inside app_tableau. We do NOT create the schema itself:
    # in the real Metadb setup the account owns its schema but not the database,
    # so CREATE SCHEMA would (correctly) be denied. The schema is assumed to exist.
    with psycopg2.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SET search_path TO app_tableau")
        cur.execute(SCHEMA_SQL.read_text())
        conn.commit()
    return DatabaseOperations(hook)


@pytest.fixture(autouse=True)
def _clean(db):
    with db.pg_hook.get_conn() as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE app_tableau.eusage_reports_data RESTART IDENTITY")
        conn.commit()
    yield


def _count(db):
    with db.engine.connect() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM app_tableau.eusage_reports_data")
        ).scalar()


def _parse_fixture(name, release):
    full = json.loads((FIXTURES / name).read_text())
    df = JSONParser().parse(
        report_json=full["report"],
        provider_id=full["providerId"],
        provider_label="Test",
        report_type="TR",
        report_release=release,
        year_month=full["yearMonth"],
        download_time=full["downloadTime"],
    )
    return full, df


def test_copy_inserts_expected_rows(db):
    _, df = _parse_fixture("sample_r51.json", "5.1")
    assert db.insert_data(df) == 10
    assert _count(db) == 10


def test_blanks_stored_as_empty_string_not_null(db):
    _, df = _parse_fixture("sample_r5.json", "5")  # Silverchair: no DOI/ISSN
    db.insert_data(df)
    with db.engine.connect() as conn:
        nulls = conn.execute(
            text(
                "SELECT COUNT(*) FROM app_tableau.eusage_reports_data WHERE doi IS NULL"
            )
        ).scalar()
        empties = conn.execute(
            text("SELECT COUNT(*) FROM app_tableau.eusage_reports_data WHERE doi = ''")
        ).scalar()
    assert nulls == 0
    assert empties == 6


def test_delete_then_insert_is_idempotent(db):
    full, df = _parse_fixture("sample_r51.json", "5.1")
    db.insert_data(df)
    db.delete_existing_data(full["providerId"], "TR", "5.1", "2025-01")
    db.insert_data(df)
    assert _count(db) == 10  # not 20


def test_same_title_different_issn_both_survive(db):
    # The "Annual Report" collision the widened key is designed to separate.
    base = {c: "" for c in JSONParser().ID_FIELDS} | {}
    rows = [
        {
            "provider_id": "09577a26-710d-4f7f-950d-ba2406e9285d",
            "report_id": "TR",
            "report_name": "TR",
            "report_release": "5",
            "report_month": "2025-01",
            "title": "Annual Report",
            "publisher": "",
            "publisher_id": "",
            "platform": "",
            "doi": "",
            "proprietary_id": "",
            "isbn": "",
            "print_issn": "",
            "online_issn": issn,
            "uri": "",
            "data_type": "Journal",
            "yop": "2023",
            "access_type": "Controlled",
            "access_method": "Regular",
            "metric_type": "Total_Item_Requests",
            "usage_count": count,
            "downloaded_at": pd.Timestamp("2025-01-01"),
        }
        for issn, count in [("1111-1111", 40), ("2222-2222", 7)]
    ]
    assert db.insert_data(pd.DataFrame(rows)) == 2
    assert _count(db) == 2
