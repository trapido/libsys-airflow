"""Parser and dedupe tests. These need no database."""

import json
from pathlib import Path

import pandas as pd
import pytest

from libsys_airflow.plugins.eusage.eusage_utils import (
    DatabaseOperations,
    JSONParser,
    KEY_COLUMNS,
    STRING_COLUMNS,
    dedupe_and_log,
)

FIXTURES = Path(__file__).parent / "eusage_file_fixtures"


@pytest.fixture(scope="module")
def r5_report():
    return json.loads((FIXTURES / "sample_r5.json").read_text())


@pytest.fixture(scope="module")
def r51_report():
    return json.loads((FIXTURES / "sample_r51.json").read_text())


def _parse(full, release):
    return JSONParser().parse(
        report_json=full["report"],
        provider_id=full["providerId"],
        provider_label="Test Provider",
        report_type="TR",
        report_release=release,
        year_month=full["yearMonth"],
        download_time=full["downloadTime"],
    )


# -- COUNTER 5 -----------------------------------------------------------------


def test_r5_row_count(r5_report):
    # item 1: 4 metric instances, item 2: 2 -> 6 rows
    assert len(_parse(r5_report, "5")) == 6


def test_r5_item_level_attributes(r5_report):
    df = _parse(r5_report, "5")
    row = df[df["title"].str.startswith("17th")].iloc[0]
    assert row["yop"] == "2010"
    assert row["data_type"] == "Journal"
    assert row["access_type"] == "Controlled"
    assert row["access_method"] == "Regular"


def test_r5_item_id_list_becomes_proprietary(r5_report):
    df = _parse(r5_report, "5")
    row = df[df["title"].str.startswith("17th")].iloc[0]
    assert row["proprietary_id"] == "Silverchair:1063"
    # No DOI/ISSN in this provider's data -> empty string, never NaN/None.
    assert row["doi"] == ""
    assert row["online_issn"] == ""


# -- COUNTER 5.1 ---------------------------------------------------------------


def test_r51_row_count(r51_report):
    # item 1: 1 block x 4 metrics = 4; item 2: (4 + 2) = 6 -> 10 rows
    assert len(_parse(r51_report, "5.1")) == 10


def test_r51_block_level_attributes_not_merged(r51_report):
    df = _parse(r51_report, "5.1")
    surveys = df[df["title"] == "ACM Computing Surveys"]
    # Two attribute blocks (YOP 1991/Controlled and 2013/Open) stay distinct.
    assert set(surveys["yop"]) == {"1991", "2013"}
    assert set(surveys["access_type"]) == {"Controlled", "Open"}


def test_r51_item_id_dict(r51_report):
    df = _parse(r51_report, "5.1")
    row = df[df["title"].str.startswith("ACM / IMS")].iloc[0]
    assert row["doi"] == "10.1145/jds"
    assert row["online_issn"] == "2831-3194"
    assert row["proprietary_id"] == "acm:jds"


# -- shared normalization ------------------------------------------------------


def test_usage_count_is_integer(r51_report):
    df = _parse(r51_report, "5.1")
    assert df["usage_count"].dtype == "int64"


def test_timestamp_is_tz_naive(r51_report):
    df = _parse(r51_report, "5.1")
    assert df["downloaded_at"].dt.tz is None


def test_string_columns_never_null(r5_report):
    df = _parse(r5_report, "5")
    for col in STRING_COLUMNS:
        assert df[col].notna().all(), f"{col} has nulls"


def test_empty_report_items_returns_empty_df():
    df = JSONParser().parse(
        report_json={"Report_Items": []},
        provider_id="p",
        provider_label="l",
        report_type="TR",
        report_release="5",
        year_month="2025-01",
        download_time="",
    )
    assert df.empty


# -- dedupe (residual within-report collision) ---------------------------------


def _row(**over):
    row = {c: "" for c in STRING_COLUMNS}
    row.update(
        {
            "provider_id": "p",
            "report_id": "TR",
            "report_release": "5",
            "report_month": "2025-01",
            "data_type": "Journal",
            "yop": "2023",
            "access_type": "Controlled",
            "access_method": "Regular",
            "metric_type": "Total_Item_Requests",
            "usage_count": 0,
            "downloaded_at": pd.Timestamp("2025-01-01"),
        }
    )
    row.update(over)
    return row


def test_dedupe_sums_identical_key_rows():
    df = pd.DataFrame(
        [
            _row(title="Proceedings", usage_count=15),
            _row(title="Proceedings", usage_count=3),
        ]
    )
    out = dedupe_and_log(df)
    assert len(out) == 1
    assert out.iloc[0]["usage_count"] == 18


def test_dedupe_leaves_distinct_rows_untouched():
    df = pd.DataFrame(
        [
            _row(title="A", online_issn="1111-1111", usage_count=5),
            _row(title="A", online_issn="2222-2222", usage_count=6),
        ]
    )
    out = dedupe_and_log(df)
    assert len(out) == 2
    assert set(out["usage_count"]) == {5, 6}


def test_dedupe_no_collision_is_noop(r51_report):
    df = _parse(r51_report, "5.1")
    assert len(dedupe_and_log(df)) == len(df)


def test_dedupe_logs_collision(caplog):
    df = pd.DataFrame(
        [
            _row(title="Proceedings", usage_count=15),
            _row(title="Proceedings", usage_count=3),
        ]
    )
    with caplog.at_level("WARNING"):
        dedupe_and_log(df)
    assert any("collision" in r.message.lower() for r in caplog.records)


def test_key_columns_are_subset_of_string_columns():
    # Every key column except none should be a plain string column we standardize.
    assert set(KEY_COLUMNS).issubset(set(STRING_COLUMNS))


"""Tests for the purge cutoff-month validation guard. No database required."""


@pytest.mark.parametrize("month", ["2021-01", "2019-12", "2026-06", "9999-99"])
def test_validate_month_accepts_valid_yyyy_mm(month):
    # A well-formed YYYY-MM passes silently (returns None, raises nothing).
    assert DatabaseOperations._validate_month(month) is None


@pytest.mark.parametrize(
    "bad",
    [
        "2021",  # missing month
        "2021-1",  # month not zero-padded
        "21-01",  # two-digit year
        "2021/01",  # wrong separator
        "2021-01-01",  # a full date, not a month
        "not-a-month",  # not a date at all
        "",  # empty
        " 2021-01",  # leading space
    ],
)
def test_validate_month_rejects_malformed(bad):
    with pytest.raises(ValueError):
        DatabaseOperations._validate_month(bad)


@pytest.mark.parametrize("bad", [None, 202101, 2021.0, ["2021-01"]])
def test_validate_month_rejects_non_strings(bad):
    # A non-string cutoff must be rejected, not coerced.
    with pytest.raises(ValueError):
        DatabaseOperations._validate_month(bad)
