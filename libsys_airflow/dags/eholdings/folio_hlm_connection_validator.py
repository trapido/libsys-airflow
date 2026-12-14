"""
EBSCO Package Validation Report

Checks whether the package or the title linked to FOLIO agreement line still exists in EBSCO HLM.
Reports missing packages via email (production) or file (development).
"""

from datetime import datetime, timedelta

from airflow.sdk import dag, task, Variable
from airflow.timetables.interval import CronDataIntervalTimetable

from libsys_airflow.plugins.eholdings import hlm_validator

default_args = {
    "owner": "libsys",
    "depends_on_past": False,
    "email": hlm_validator.eru_emails(),
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
}


@dag(
    dag_id="folio_hlm_connection_validator",
    default_args=default_args,
    schedule=CronDataIntervalTimetable(
        cron=Variable.get("hlm_validator_schedule", "0 20 * * SUN"),
        timezone="America/Los_Angeles",
    ),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    tags=["folio", "erm", "ebsco", "validation"],
)
def folio_hlm_connection_validator():

    @task
    def fetch_agreement_lines():
        return hlm_validator.fetch_agreement_lines()

    @task
    def create_batches(agreement_lines):
        return hlm_validator.create_batches(agreement_lines)

    @task(
        retries=5,
        retry_delay=timedelta(minutes=2),
        retry_exponential_backoff=True,
        max_retry_delay=timedelta(minutes=30),
    )
    def validate_batch(batch):
        return hlm_validator.validate_batch(batch)

    @task
    def combine_results(batch_results):
        return hlm_validator.combine_results(batch_results)

    @task
    def send_report(failures, **kwargs):
        return hlm_validator.send_report(failures, dag_run=kwargs["dag_run"])

    agreement_lines = fetch_agreement_lines()
    batches = create_batches(agreement_lines)
    batch_results = validate_batch.expand(batch=batches)
    all_failures = combine_results(batch_results)
    send_report(all_failures)


folio_hlm_connection_validator()
