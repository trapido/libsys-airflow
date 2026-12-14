"""
Deliberate purge of old COUNTER e-usage data from Metadb.

Manual trigger only. Deletes all rows whose report_month is strictly before the
cutoff you supply, from BOTH the data table and the processing-log table (so the
log stays consistent and those months could be reloaded later if wanted).

There is NO automatic/rolling cutoff: you state the boundary explicitly every
time you run it. dry_run defaults to True -- the first run reports what it would
delete without deleting.
The cutoff_month is required, and must be in YYYY-MM format.
Enter the first month/year you want to KEEP; everything earlier is deleted.
"""

import logging
from datetime import datetime

from airflow.sdk import dag, task, Param

from libsys_airflow.plugins.eusage.eusage_utils import DatabaseOperations

logger = logging.getLogger(__name__)


@dag(
    dag_id="eusage_reports_purge",
    schedule=None,  # manual trigger only -- destructive, never scheduled
    start_date=datetime(2025, 1, 1),
    catchup=False,
    max_active_runs=1,
    tags=["eusage", "counter", "metadb", "purge"],
    params={
        "cutoff_month": Param(
            None,
            type="string",
            description="First month to KEEP, as YYYY-MM. Everything earlier is "
            "deleted. Required.",
        ),
        "dry_run": Param(
            True,
            type="boolean",
            description="If true (default), only report what would be deleted. "
            "Set false to actually delete.",
        ),
    },
)
def eusage_reports_purge():
    @task
    def purge(**context) -> dict:
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        params = context["params"]
        cutoff_month = params.get("cutoff_month")
        dry_run = params.get("dry_run", True)

        if not cutoff_month:
            raise ValueError("cutoff_month is required (format YYYY-MM)")

        db_ops = DatabaseOperations(PostgresHook(postgres_conn_id="metadb"))
        result = db_ops.purge_before(cutoff_month, dry_run=dry_run)

        logger.info(
            "Purge %s for months before %s: %d data rows, %d log rows",
            "preview" if result["dry_run"] else "complete",
            cutoff_month, result["data_rows"], result["log_rows"],
        )
        return result

    purge()


eusage_reports_purge()