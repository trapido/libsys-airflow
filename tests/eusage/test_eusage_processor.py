"""
Unit tests for CounterReportsProcessor.run() and its date-range filtering.

These need no FOLIO connection or database: CounterReportsProcessor.__init__
pulls in real FOLIO/Postgres clients, so instances here are built with
__new__() and have their collaborators (folio_client, db_ops) replaced with
mocks/fakes.
"""

from unittest.mock import MagicMock

import pytest

from libsys_airflow.plugins.eusage.eusage_utils import (
    CounterReportsProcessor,
    ProcessingResult,
)


def _bare_processor() -> CounterReportsProcessor:
    processor = CounterReportsProcessor.__new__(CounterReportsProcessor)
    processor.folio_client = MagicMock()
    processor.db_ops = MagicMock()
    processor.db_ops.get_processed_report_ids.return_value = set()
    processor.failed_reports = []
    return processor


# -- _filter_by_date_range ------------------------------------------------------


@pytest.mark.parametrize(
    "year_month, start_month, end_month, expected",
    [
        ("2025-06", None, None, True),  # no bounds at all
        ("2025-06", "2025-01", None, True),  # only a lower bound, in range
        ("2025-06", "2025-07", None, False),  # only a lower bound, too early
        ("2025-06", "2025-06", None, True),  # lower bound is inclusive
        ("2025-06", None, "2025-12", True),  # only an upper bound, in range
        ("2025-06", None, "2025-01", False),  # only an upper bound, too late
        ("2025-06", None, "2025-06", True),  # upper bound is inclusive
        ("2025-06", "2025-01", "2025-12", True),  # inside a full range
        ("2025-06", "2025-07", "2025-12", False),  # before a full range
        ("2025-06", "2025-01", "2025-05", False),  # after a full range
    ],
)
def test_filter_by_date_range(year_month, start_month, end_month, expected):
    assert (
        CounterReportsProcessor._filter_by_date_range(
            year_month, start_month, end_month
        )
        is expected
    )


# -- run(): skip_processed ------------------------------------------------------


def test_run_defaults_to_skip_processed(mocker):
    processor = _bare_processor()
    mocker.patch.object(
        processor, "_get_providers_to_process", return_value=[{"id": "p1"}]
    )
    mocker.patch.object(processor, "_process_provider", return_value=0)

    processor.run()

    processor.db_ops.get_processed_report_ids.assert_called_once()


def test_run_skip_processed_false_does_not_look_up_processed_ids(mocker):
    processor = _bare_processor()
    mocker.patch.object(
        processor, "_get_providers_to_process", return_value=[{"id": "p1"}]
    )
    mocker.patch.object(processor, "_process_provider", return_value=0)

    processor.run(skip_processed=False)

    processor.db_ops.get_processed_report_ids.assert_not_called()


def test_run_no_providers_short_circuits(mocker):
    processor = _bare_processor()
    mocker.patch.object(processor, "_get_providers_to_process", return_value=[])
    process_provider = mocker.patch.object(processor, "_process_provider")

    result = processor.run()

    assert result == ProcessingResult()
    process_provider.assert_not_called()


# -- run(): filters are forwarded ------------------------------------------------


def test_run_forwards_provider_id_and_date_range_to_process_provider(mocker):
    processor = _bare_processor()
    mocker.patch.object(
        processor, "_get_providers_to_process", return_value=[{"id": "p1"}]
    )
    process_provider = mocker.patch.object(
        processor, "_process_provider", return_value=0
    )

    processor.run(
        provider_id="p1",
        report_type="TR",
        start_month="2025-01",
        end_month="2025-06",
    )

    process_provider.assert_called_once_with(
        {"id": "p1"},
        processed_ids=set(),
        specific_report_type="TR",
        start_month="2025-01",
        end_month="2025-06",
    )


def test_run_uses_provider_id_to_scope_providers(mocker):
    processor = _bare_processor()
    get_providers = mocker.patch.object(
        processor, "_get_providers_to_process", return_value=[]
    )

    processor.run(provider_id="p1")

    get_providers.assert_called_once_with("p1")


# -- run(): totals and failure handling ------------------------------------------


def test_run_sums_processed_across_providers(mocker):
    processor = _bare_processor()
    mocker.patch.object(
        processor,
        "_get_providers_to_process",
        return_value=[{"id": "p1"}, {"id": "p2"}],
    )
    mocker.patch.object(processor, "_process_provider", side_effect=[3, 2])

    result = processor.run()

    assert result.total_processed == 5
    assert result.failed_reports == []


def test_run_records_provider_failure_and_continues(mocker):
    processor = _bare_processor()
    mocker.patch.object(
        processor,
        "_get_providers_to_process",
        return_value=[{"id": "p1", "label": "Bad Provider"}, {"id": "p2"}],
    )
    mocker.patch.object(
        processor,
        "_process_provider",
        side_effect=[RuntimeError("boom"), 4],
    )

    result = processor.run()

    assert result.total_processed == 4
    assert len(result.failed_reports) == 1
    failure = result.failed_reports[0]
    assert failure["provider_id"] == "p1"
    assert failure["provider_label"] == "Bad Provider"
    assert "boom" in failure["error_message"]


# -- _process_provider: date range actually scopes which months load ------------


def test_process_provider_only_processes_months_in_range(mocker):
    processor = _bare_processor()
    processor._get_provider_reports = MagicMock(
        return_value=[
            {
                "reportsPerType": [
                    {
                        "reportType": "TR",
                        "counterReports": [
                            {"id": "r-2024-12", "yearMonth": "2024-12"},
                            {"id": "r-2025-01", "yearMonth": "2025-01"},
                            {"id": "r-2025-02", "yearMonth": "2025-02"},
                            {"id": "r-2025-03", "yearMonth": "2025-03"},
                        ],
                    }
                ]
            }
        ]
    )
    processed_months = []

    def fake_process_month(
        provider_id,
        provider_label,
        report_type,
        year_month,
        month_reports,
        processed_ids,
    ):
        processed_months.append(year_month)
        return True

    processor._process_month = MagicMock(side_effect=fake_process_month)

    processed = processor._process_provider(
        {"id": "p1", "label": "Test"},
        processed_ids=set(),
        start_month="2025-01",
        end_month="2025-02",
    )

    assert processed == 2
    assert sorted(processed_months) == ["2025-01", "2025-02"]


def test_process_provider_filters_by_report_type(mocker):
    processor = _bare_processor()
    processor._get_provider_reports = MagicMock(
        return_value=[
            {
                "reportsPerType": [
                    {
                        "reportType": "TR",
                        "counterReports": [{"id": "tr-1", "yearMonth": "2025-01"}],
                    },
                    {
                        "reportType": "PR",
                        "counterReports": [{"id": "pr-1", "yearMonth": "2025-01"}],
                    },
                ]
            }
        ]
    )
    seen_types = []

    def fake_process_month(
        provider_id,
        provider_label,
        report_type,
        year_month,
        month_reports,
        processed_ids,
    ):
        seen_types.append(report_type)
        return True

    processor._process_month = MagicMock(side_effect=fake_process_month)

    processed = processor._process_provider(
        {"id": "p1", "label": "Test"},
        processed_ids=set(),
        specific_report_type="PR",
    )

    assert processed == 1
    assert seen_types == ["PR"]
