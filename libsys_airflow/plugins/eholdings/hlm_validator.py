"""
EBSCO HLM connection validation.

Checks whether the EBSCO package or title linked to each FOLIO agreement line
still exists in eHoldings, and reports the missing ones via email (production)
or a text file (non-production).

Main pieces:
    - fetch_agreement_lines: external agreement lines from Metadb
    - create_batches:        split lines into batches for dynamic task mapping
    - validate_batch:        look up each line in eHoldings via FolioClient
    - send_report:           email (production) or file (non-production)
"""

import logging
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from airflow.exceptions import AirflowException
from airflow.sdk import Variable
from folioclient import (
    FolioConnectionError,
    FolioRateLimitError,
    FolioResourceNotFoundError,
)
from jinja2 import Template

from libsys_airflow.plugins.shared.folio_client import folio_client
from libsys_airflow.plugins.shared.utils import (
    dag_run_url,
    is_production,
    send_email_with_server_name,
)

logger = logging.getLogger(__name__)

POSTGRES_CONN_ID = "metadb"
RATE_LIMIT_DELAY = 4.0
BATCH_SIZE = 50
REPORT_DIR = Path("/opt/airflow/logs/validation_reports")

pacific_timezone = ZoneInfo("America/Los_Angeles")

AGREEMENT_LINES_SQL = """
    SELECT
        agr.sa_id AS agreement_id,
        agl.ent_id AS agreement_line_id,
        agl.ent_description AS description,
        agl.ent_authority AS connection_type,
        agl.ent_reference AS package_id
    FROM folio_agreements.subscription_agreement AS agr
    JOIN folio_agreements.entitlement AS agl
        ON agl.ent_owner_fk = agr.sa_id
    WHERE agl.ent_type = 'external'
        AND agl.ent_reference IS NOT NULL
    ORDER BY agr.sa_id, agl.ent_id
"""


def fetch_agreement_lines(pg_hook=None) -> list[dict]:
    """Get external agreement lines from Metadb."""
    if pg_hook is None:
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        pg_hook = PostgresHook(postgres_conn_id=POSTGRES_CONN_ID)

    agreement_lines = [
        {
            "agreement_id": r[0],
            "agreement_line_id": r[1],
            "description": r[2],
            "connection_type": r[3],
            "package_id": r[4],
        }
        for r in pg_hook.get_records(AGREEMENT_LINES_SQL)
    ]

    logger.info(f"Found {len(agreement_lines)} agreement lines to validate")
    logger.info(
        f"Estimated runtime: {len(agreement_lines) * RATE_LIMIT_DELAY / 3600:.1f} hours"
    )
    return agreement_lines


def create_batches(
    agreement_lines: list[dict], batch_size: int = BATCH_SIZE
) -> list[dict]:
    """Split agreement lines into batches for processing."""
    total_batches = math.ceil(len(agreement_lines) / batch_size)
    batches = [
        {
            "batch_num": i // batch_size + 1,
            "total_batches": total_batches,
            "agreement_lines": agreement_lines[i : i + batch_size],
        }
        for i in range(0, len(agreement_lines), batch_size)
    ]
    logger.info(f"Created {len(batches)} batches of ~{batch_size} agreement lines each")
    return batches


def eholdings_endpoint(connection_type: str, package_id: str) -> Optional[str]:
    """eHoldings endpoint for an agreement line, or None for an unknown type."""
    if connection_type == "EKB-PACKAGE":
        return f"/eholdings/packages/{package_id}"
    if connection_type == "EKB-TITLE":
        return f"/eholdings/titles/{package_id.split('-')[-1]}"
    return None


def validate_batch(
    batch: dict,
    client=None,
    folio_ui_url: Optional[str] = None,
    delay: float = RATE_LIMIT_DELAY,
) -> list[dict]:
    """
    Look up one batch of agreement lines in eHoldings.

    Returns the lines that eHoldings reports as not found (HTTP 404). Network
    errors and rate limiting raise AirflowException so the task retries; any
    other error is logged and the line is skipped.
    """
    folio_ui_url = folio_ui_url or Variable.get("FOLIO_URL")
    agreement_lines = batch["agreement_lines"]
    batch_num = batch["batch_num"]
    total_batches = batch["total_batches"]
    failures = []

    logger.info(
        f"Starting batch {batch_num}/{total_batches} with {len(agreement_lines)} agreement lines"
    )

    with folio_client(client=client) as fc:
        for idx, ent in enumerate(agreement_lines):
            package_id = ent["package_id"]
            connection_type = ent["connection_type"]

            endpoint = eholdings_endpoint(connection_type, package_id)
            if endpoint is None:
                logger.warning(
                    f"Unknown connection type '{connection_type}' for {package_id}, skipping"
                )
                continue

            try:
                fc.folio_get(endpoint, key=None)
                logger.info(f"  Package found: {package_id}")
            except FolioResourceNotFoundError:
                failures.append(
                    {
                        "description": ent["description"],
                        "package_id": package_id,
                        "connection_type": connection_type,
                        "url": f"{folio_ui_url}/erm/agreements/{ent['agreement_id']}"
                        f"/line/{ent['agreement_line_id']}",
                    }
                )
                logger.warning(f"  Package not found: {package_id}")
            except (FolioConnectionError, FolioRateLimitError) as e:
                logger.error(f"  Network error checking {package_id}: {e}")
                raise AirflowException(f"Network error - will retry: {e}")
            except Exception as e:
                logger.error(f"  Unexpected error checking {package_id}: {e}")

            # Sleep between requests to respect rate limits
            if idx < len(agreement_lines) - 1:
                time.sleep(delay)

    logger.info(
        f"Batch {batch_num}/{total_batches} complete: {len(failures)} failures found"
    )
    return failures


def combine_results(batch_results: list[list[dict]]) -> list[dict]:
    """Combine all batch results into a single failure list."""
    all_failures = [failure for batch in batch_results for failure in batch]
    logger.info(f"Validation complete! Total failures: {len(all_failures)}")
    return all_failures


def _ebsco_validation_email_body(
    failures: list, dag_run_id: str, run_url: str, timestamp: str
) -> str:
    return Template(
        """
        <html>
        <head>
            <style>
                body { font-family: Arial, sans-serif; margin: 20px; }
                h2 { color: #8C1515; }
                .summary {
                    background-color: #f9f9f9;
                    padding: 15px;
                    border-left: 4px solid #8C1515;
                    margin: 20px 0;
                }
                table { border-collapse: collapse; width: 100%; margin-top: 20px; }
                th { background-color: #8C1515; color: white; padding: 12px; text-align: left; }
                td { border: 1px solid #ddd; padding: 10px; }
                tr:nth-child(even) { background-color: #f2f2f2; }
                a { color: #006CB8; text-decoration: none; }
                a:hover { text-decoration: underline; }
                .footer {
                    margin-top: 30px;
                    padding-top: 20px;
                    border-top: 1px solid #ddd;
                    color: #666;
                    font-size: 12px;
                }
            </style>
        </head>
        <body>
            <h2>EBSCO Package Validation Report</h2>

            <div class="summary">
                <strong>Summary:</strong> {{ failures|length }} missing package(s) found in EBSCO eholdings API<br>
                <strong>Date:</strong> {{ timestamp }}<br>
                <strong>DAG Run:</strong> <a href="{{ run_url }}">{{ dag_run_id }}</a><br>
                <strong>Action Required:</strong> Review and update or remove missing packages from FOLIO agreements
            </div>

            <table>
                <thead>
                    <tr>
                        <th>#</th>
                        <th>Description</th>
                        <th>Package ID</th>
                        <th>Type</th>
                        <th>FOLIO Link</th>
                    </tr>
                </thead>
                <tbody>
                {% for failure in failures %}
                    <tr>
                        <td>{{ loop.index }}</td>
                        <td>{{ failure.description }}</td>
                        <td>{{ failure.package_id }}</td>
                        <td>{{ failure.connection_type }}</td>
                        <td><a href="{{ failure.url }}" target="_blank">View in FOLIO</a></td>
                    </tr>
                {% endfor %}
                </tbody>
            </table>

            <div class="footer">
                <p>This is an automated report generated by Airflow.</p>
            </div>
        </body>
        </html>
        """
    ).render(
        failures=failures,
        dag_run_id=dag_run_id,
        run_url=run_url,
        timestamp=timestamp,
    )


def _report_text(failures: list, dag_run_id: str, timestamp: str) -> str:
    lines = [
        "EBSCO Package Validation Report",
        f"Generated: {timestamp}",
        f"DAG Run: {dag_run_id}",
        f"Total Missing Packages: {len(failures)}",
        "=" * 80,
        "",
    ]
    for idx, failure in enumerate(failures, 1):
        lines += [
            f"{idx}. {failure['description']}",
            f"   Package ID: {failure['package_id']}",
            f"   Type: {failure['connection_type']}",
            f"   FOLIO URL: {failure['url']}",
            "-" * 80,
        ]
    return "\n".join(lines) + "\n"


def eru_emails() -> list[str]:
    """
    The e-resources team's address(es), from the ERU_EMAIL Airflow Variable, which is
    set as AIRFLOW_VAR_ERU_EMAIL (in .env locally, by Puppet on the servers). Several
    addresses may be given, separated by commas. Empty when unset, so parsing the DAG
    still works without it.
    """
    value = Variable.get("ERU_EMAIL", "")
    return [address.strip() for address in value.split(",") if address.strip()]


def send_report(failures: list, dag_run, report_dir: Path = REPORT_DIR) -> int:
    """Email the report in production; otherwise write it to a file."""
    if not failures:
        logger.info("No failures found")
        return 0

    now = datetime.now(pacific_timezone)
    timestamp = now.strftime("%Y-%m-%d %H:%M:%S %Z")
    dag_run_id = dag_run.run_id

    logger.info(f"Found {len(failures)} missing packages")

    if is_production():
        recipients = eru_emails()
        if not recipients:
            raise AirflowException(
                "Set the ERU_EMAIL Airflow Variable (AIRFLOW_VAR_ERU_EMAIL) "
                "to email the EBSCO package validation report"
            )
        send_email_with_server_name(
            to=recipients,
            subject=f"EBSCO Package Validation Report - {len(failures)} Missing Packages",
            html_content=_ebsco_validation_email_body(
                failures=failures,
                dag_run_id=dag_run_id,
                run_url=dag_run_url(dag_run=dag_run),
                timestamp=timestamp,
            ),
        )
        logger.info("Email sent successfully")
    else:
        report_dir.mkdir(parents=True, exist_ok=True)
        report_file = (
            report_dir / f"ebsco_validation_{now.strftime('%Y-%m-%d_%H-%M-%S')}.txt"
        )
        report = _report_text(failures, dag_run_id, timestamp)
        report_file.write_text(report)
        logger.info(report)
        logger.info(f"Report written to: {report_file}")

    return len(failures)
