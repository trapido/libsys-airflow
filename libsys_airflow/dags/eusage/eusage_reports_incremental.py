"""
Incremental load of COUNTER 5/5.1 e-usage reports from FOLIO into Metadb.

Manual trigger only. Runtime params let you scope a run to a single provider,
a month range, and/or report type -- useful for a dry run against one
provider/month before loading everything. Leave a param empty to not filter on it.

For a single month, set start_month and end_month to the same value.
"""

import logging
from datetime import datetime

from airflow.sdk import dag, task, Param

from libsys_airflow.plugins.eusage.eusage_utils import CounterReportsProcessor

logger = logging.getLogger(__name__)


@dag(
    dag_id="eusage_reports_incremental",
    schedule=None,  # manual trigger only for now
    start_date=datetime(2025, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["eusage", "counter", "metadb"],
    params={
        "provider_id": Param(
            None,
            type=["null", "string"],
            description="Optional FOLIO provider UUID. Empty = all providers.",
        ),
        "start_month": Param(
            None,
            type=["null", "string"],
            description="Optional start month as YYYY-MM (inclusive). Empty = no lower bound. "
            "Set equal to end_month to scope a run to a single month.",
        ),
        "end_month": Param(
            None,
            type=["null", "string"],
            description="Optional end month as YYYY-MM (inclusive). Empty = no upper bound.",
        ),
        "report_type": Param(
            None,
            type=["null", "string"],
            enum=[None, "TR", "PR", "DR", "IR"],
            description="Optional report type. Empty = all types.",
        ),
    },
)
def eusage_reports_incremental():
    @task
    def process(**context) -> dict:
        params = context["params"]
        provider_id = params.get("provider_id") or None
        start_month = params.get("start_month") or None
        end_month = params.get("end_month") or None
        report_type = params.get("report_type") or None

        logger.info(
            "Incremental run scoped to provider=%s start=%s end=%s type=%s",
            provider_id, start_month, end_month, report_type,
        )

        processor = CounterReportsProcessor()
        result = processor.run(
            provider_id=provider_id,
            report_type=report_type,
            start_month=start_month,
            end_month=end_month,
        )

        # Alert only if something failed; no-op otherwise.
        processor.send_alert_email(result)

        summary = {
            "total_processed": result.total_processed,
            "failed": len(result.failed_reports),
        }
        logger.info("Incremental run complete: %s", summary)
        return summary

    process()


eusage_reports_incremental()