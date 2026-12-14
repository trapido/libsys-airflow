"""
Process COUNTER 5 and 5.1 reports from the FOLIO eUsage app (JSON) into Postgres.

COUNTER format support:
    - COUNTER 5:   tabular  (Performance -> Instance), Item_ID is a list
    - COUNTER 5.1: columnar (Attribute_Performance),   Item_ID is a dict

Main pieces:
    - JSONParser:              parse a COUNTER 5/5.1 'report' dict into a DataFrame
    - dedupe_and_log:          collapse within-report key-duplicate rows (sum usage)
    - DatabaseOperations:      delete-then-COPY loads into Metadb, plus the log table
    - CounterReportsProcessor: FOLIO fetch + orchestration (Airflow entry points)

Write path notes:
    Inserts use PostgreSQL COPY (not pandas to_sql). COPY is ~12-25x faster on
    realistic volumes and, unlike to_sql(method='multi'), has no bind-parameter
    limit. Empty identifier/attribute values are written as '' (never NULL) so the
    unique constraint treats blanks as equal; see plugins/eusage/sql/schema.sql.
"""

import csv
import io
import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import pandas as pd

logger = logging.getLogger(__name__)


# ============================================================================
# COLUMN DEFINITIONS
# ============================================================================

# Columns written to eusage_reports_data, in COPY order.
DATA_COLUMNS = [
    "provider_id", "report_id", "report_name", "report_release", "report_month",
    "title", "publisher", "publisher_id", "platform",
    "doi", "proprietary_id", "isbn", "print_issn", "online_issn", "uri",
    "data_type", "yop", "access_type", "access_method",
    "metric_type", "usage_count", "downloaded_at",
]

# The columns of the unique_eusage_record constraint. Rows identical across all
# of these cannot coexist in the table.
KEY_COLUMNS = [
    "provider_id", "report_id", "report_release", "report_month",
    "title", "doi", "print_issn", "online_issn", "proprietary_id",
    "data_type", "yop", "access_type", "access_method", "metric_type",
]

# String columns that must be '' rather than NULL (everything except the audit
# timestamp and the integer count).
STRING_COLUMNS = [c for c in DATA_COLUMNS if c not in ("usage_count", "downloaded_at")]


@dataclass
class ProcessingResult:
    """Container for processing results."""

    total_processed: int = 0
    failed_reports: List[Dict] = field(default_factory=list)


# ============================================================================
# JSON PARSER FOR COUNTER 5 / 5.1
# ============================================================================


class JSONParser:
    """
    Parse the COUNTER 'report' dict into a tidy DataFrame (one row per metric).

    Format detection is per item:
      - 'Attribute_Performance' present -> COUNTER 5.1 (columnar)
      - 'Performance' present           -> COUNTER 5   (tabular)
    """

    REPORT_NAMES = {
        "TR": "Title Master Report",
        "DR": "Database Master Report",
        "PR": "Platform Master Report",
        "IR": "Item Master Report",
    }

    # Maps our column name to the COUNTER Item_ID 'Type' it comes from.
    ID_FIELDS = {
        "doi": "DOI",
        "proprietary_id": "Proprietary",
        "isbn": "ISBN",
        "print_issn": "Print_ISSN",
        "online_issn": "Online_ISSN",
        "uri": "URI",
    }

    def parse(
        self,
        report_json: dict,
        provider_id: str,
        provider_label: str,
        report_type: str,
        report_release: str,
        year_month: str,
        download_time: str,
    ) -> pd.DataFrame:
        """Parse a COUNTER report. Returns an empty DataFrame if there is nothing to load."""
        report_items = report_json.get("Report_Items")
        if not report_items:
            logger.warning("Report JSON missing or empty 'Report_Items'")
            return pd.DataFrame()

        rows = self._parse_report_items(report_items, year_month)
        if not rows:
            logger.warning("No usage rows parsed from report")
            return pd.DataFrame()

        df = pd.DataFrame(rows)

        metadata = {
            "provider_id": provider_id,
            "provider_label": provider_label,
            "report_id": report_type,
            "report_name": self.REPORT_NAMES.get(report_type, report_type),
            "report_release": report_release,
            "downloaded_at": download_time,
        }
        for key, value in metadata.items():
            df[key] = value

        return self._normalize_dataframe(df)

    def _normalize_dataframe(self, df: pd.DataFrame) -> pd.DataFrame:
        """Coerce dtypes and guarantee '' (never NaN/None) in string columns."""
        if df.empty:
            return df

        for col in STRING_COLUMNS:
            if col not in df.columns:
                df[col] = ""
            else:
                df[col] = df[col].fillna("").astype(str)

        if "usage_count" not in df.columns:
            df["usage_count"] = 0
        else:
            df["usage_count"] = (
                pd.to_numeric(df["usage_count"], errors="coerce")
                .fillna(0)
                .astype("int64")
            )

        # Column is TIMESTAMP (no tz). Make it tz-naive UTC explicitly so the
        # stored value does not depend on driver/server tz behaviour.
        if "downloaded_at" in df.columns:
            ts = pd.to_datetime(df["downloaded_at"], errors="coerce", utc=True)
            df["downloaded_at"] = ts.dt.tz_localize(None)

        return df

    def _parse_report_items(self, report_items: List[dict], year_month: str) -> List[dict]:
        rows: List[dict] = []
        for item in report_items:
            if "Attribute_Performance" in item:
                rows.extend(self._parse_r51(item))
            elif "Performance" in item:
                rows.extend(self._parse_r5(item, year_month))
            else:
                logger.warning(
                    "Item has neither Performance nor Attribute_Performance: %s",
                    item.get("Title", "Unknown"),
                )
        return rows

    def _parse_r5(self, item: dict, year_month: str) -> List[dict]:
        """COUNTER 5: attributes live on the item; metrics are Performance->Instance."""
        base = self._extract_base_data(item)
        return [
            {
                **base,
                "metric_type": instance.get("Metric_Type", ""),
                "usage_count": instance.get("Count", 0),
                "report_month": year_month,
            }
            for performance in item.get("Performance", [])
            for instance in performance.get("Instance", [])
        ]

    def _parse_r51(self, item: dict) -> List[dict]:
        """COUNTER 5.1: attributes live per Attribute_Performance block; Performance is columnar."""
        rows: List[dict] = []
        base = self._extract_base_data(item)

        for attr_perf in item.get("Attribute_Performance", []):
            attributes = {
                "yop": attr_perf.get("YOP", ""),
                "data_type": attr_perf.get("Data_Type", ""),
                "access_type": attr_perf.get("Access_Type", ""),
                "access_method": attr_perf.get("Access_Method", ""),
            }
            row_base = {**base, **attributes}

            for metric_type, monthly_data in attr_perf.get("Performance", {}).items():
                if isinstance(monthly_data, dict):
                    for month, count in monthly_data.items():
                        rows.append(
                            {
                                **row_base,
                                "metric_type": metric_type,
                                "usage_count": count,
                                "report_month": month,
                            }
                        )
        return rows

    def _extract_base_data(self, item: dict) -> dict:
        """Common per-item fields. R5 puts attributes here; R51 overrides them per block."""
        base = {
            "title": item.get("Title", ""),
            "publisher": item.get("Publisher", ""),
            "platform": item.get("Platform", ""),
            "data_type": item.get("Data_Type", ""),
            "yop": item.get("YOP", ""),
            "access_type": item.get("Access_Type", ""),
            "access_method": item.get("Access_Method", ""),
            "publisher_id": self._extract_publisher_id(item.get("Publisher_ID", {})),
        }

        # Item_ID is a list of {Type, Value} in R5, a {Type: Value} dict in R5.1.
        item_ids = item.get("Item_ID", {})
        if isinstance(item_ids, list):
            item_ids = {i.get("Type"): i.get("Value", "") for i in item_ids if i.get("Type")}
        if not isinstance(item_ids, dict):
            item_ids = {}

        for column, counter_type in self.ID_FIELDS.items():
            base[column] = item_ids.get(counter_type, "")

        return base

    @staticmethod
    def _extract_publisher_id(publisher_ids: dict) -> str:
        """Prefer ISNI, then Proprietary, then first available. Values may be str or list."""
        if not isinstance(publisher_ids, dict):
            return ""

        candidates = ["ISNI", "Proprietary", *publisher_ids.keys()]
        for id_type in candidates:
            value = publisher_ids.get(id_type, "")
            if isinstance(value, list) and value:
                return value[0]
            if isinstance(value, str) and value:
                return value
        return ""


# ============================================================================
# WITHIN-REPORT DEDUPE (residual collision handling: sum + log)
# ============================================================================


def dedupe_and_log(df: pd.DataFrame) -> pd.DataFrame:
    """
    Collapse rows that are identical on the full unique key, summing usage_count.

    Such rows cannot coexist in the table (they violate unique_eusage_record), so
    a COPY containing both would abort the whole report. This happens only within
    a single report and only when two Report_Items share a title, all identifiers,
    all attributes, and the metric -- i.e. the residual case where the widened key
    still cannot tell two works apart (typically because neither has any identifier).

    We sum their usage (preserving the reporting-grain total) and log each merge so
    it can be investigated. Returns the deduped DataFrame; a no-op when there are
    no collisions.
    """
    if df.empty:
        return df

    dup_mask = df.duplicated(subset=KEY_COLUMNS, keep=False)
    if not dup_mask.any():
        return df

    collisions = df[dup_mask]
    grouped = collisions.groupby(KEY_COLUMNS, dropna=False)
    logger.warning(
        "Within-report key collision: %d rows in %d group(s) share an identical "
        "unique key; summing usage_count. Investigate if these are distinct works.",
        len(collisions),
        grouped.ngroups,
    )
    for keys, grp in grouped:
        logger.warning(
            "  collision: provider=%s month=%s title=%r metric=%s counts=%s -> %s",
            keys[0], keys[3], keys[4], keys[13],
            list(grp["usage_count"]),
            int(grp["usage_count"].sum()),
        )

    other_cols = [c for c in df.columns if c not in KEY_COLUMNS and c != "usage_count"]
    agg = {"usage_count": "sum", **{c: "first" for c in other_cols}}
    deduped = df.groupby(KEY_COLUMNS, dropna=False, as_index=False, sort=False).agg(agg)

    return deduped[df.columns.tolist()]


# ============================================================================
# DATABASE OPERATIONS
# ============================================================================


class DatabaseOperations:
    """Delete-then-COPY loads into Metadb, plus the processing-log table."""

    SCHEMA = "app_tableau"

    def __init__(self, pg_hook):
        self.pg_hook = pg_hook
        self._engine = None

    @property
    def engine(self):
        """Lazy-load and cache the SQLAlchemy engine."""
        if self._engine is None:
            self._engine = self.pg_hook.get_sqlalchemy_engine()
            logger.info("SQLAlchemy engine created and cached")
        return self._engine

    def get_processed_report_ids(self) -> Set[str]:
        """Return the set of counter_report_ids already loaded successfully."""
        query = f"""
            SELECT counter_report_id
            FROM {self.SCHEMA}.eusage_reports_processing_log
            WHERE status = 'success'
        """
        try:
            with self.pg_hook.get_conn() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    return {str(row[0]) for row in cursor.fetchall()}
        except Exception as e:
            logger.error("Error fetching processed report IDs: %s", e, exc_info=True)
            return set()

    def delete_existing_data(
        self, provider_id: str, report_id: str, report_release: str, report_month: str
    ) -> int:
        """Remove any prior rows for this provider/report/release/month (idempotent reload)."""
        query = f"""
            DELETE FROM {self.SCHEMA}.eusage_reports_data
            WHERE provider_id = %s
              AND report_id = %s
              AND report_release = %s
              AND report_month = %s
        """
        with self.pg_hook.get_conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, (provider_id, report_id, report_release, report_month))
                deleted = cursor.rowcount
            conn.commit()
        logger.info("Deleted %d existing rows", deleted)
        return deleted
    
    def purge_before(self, cutoff_month: str, dry_run: bool = True) -> dict:
        """
        Delete all rows for report months strictly before cutoff_month (YYYY-MM),
        from BOTH the data table and the processing-log table.

        cutoff_month is the first month to KEEP; everything earlier is removed.
        There is no automatic/rolling cutoff -- the caller supplies the boundary
        explicitly. Because months are YYYY-MM strings, a plain '<' comparison
        orders them correctly.

        dry_run=True (the default) counts what WOULD be deleted and commits
        nothing. Returns {'dry_run', 'data_rows', 'log_rows'}.

        Deleting the matching log rows (not just the data rows) keeps the log
        consistent with what is actually loaded, so a later full load could bring
        those months back if wanted.
        """
        self._validate_month(cutoff_month)

        count_data = (
            f"SELECT COUNT(*) FROM {self.SCHEMA}.eusage_reports_data "
            f"WHERE report_month < %s"
        )
        count_log = (
            f"SELECT COUNT(*) FROM {self.SCHEMA}.eusage_reports_processing_log "
            f"WHERE report_month < %s"
        )
        del_data = (
            f"DELETE FROM {self.SCHEMA}.eusage_reports_data WHERE report_month < %s"
        )
        del_log = (
            f"DELETE FROM {self.SCHEMA}.eusage_reports_processing_log "
            f"WHERE report_month < %s"
        )

        with self.pg_hook.get_conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute(count_data, (cutoff_month,))
                data_rows = cursor.fetchone()[0]
                cursor.execute(count_log, (cutoff_month,))
                log_rows = cursor.fetchone()[0]

                if dry_run:
                    logger.info(
                        "[dry-run] Would delete %d data rows and %d log rows for "
                        "months before %s. Nothing deleted.",
                        data_rows, log_rows, cutoff_month,
                    )
                    conn.rollback()
                    return {"dry_run": True, "data_rows": data_rows, "log_rows": log_rows}

                cursor.execute(del_data, (cutoff_month,))
                deleted_data = cursor.rowcount
                cursor.execute(del_log, (cutoff_month,))
                deleted_log = cursor.rowcount
            conn.commit()

        logger.info(
            "Purged %d data rows and %d log rows for months before %s",
            deleted_data, deleted_log, cutoff_month,
        )
        return {"dry_run": False, "data_rows": deleted_data, "log_rows": deleted_log}

    @staticmethod
    def _validate_month(month: str) -> None:
        """Guard a destructive cutoff: require exactly YYYY-MM."""
        import re

        if not isinstance(month, str) or not re.fullmatch(r"\d{4}-\d{2}", month):
            raise ValueError(f"cutoff_month must be YYYY-MM, got {month!r}")
    def insert_data(self, df: pd.DataFrame, max_retries: int = 3) -> int:
        """
        Bulk insert via PostgreSQL COPY. Returns the number of rows inserted.

        Rows are deduped on the unique key first (see dedupe_and_log). Each attempt
        runs in its own transaction so a mid-COPY failure rolls back cleanly rather
        than leaving partial rows that would trip the unique constraint on retry.
        """
        if df.empty:
            logger.warning("Empty DataFrame, nothing to insert")
            return 0

        df = dedupe_and_log(self._prepare(df))
        total_rows = len(df)

        for attempt in range(max_retries):
            try:
                self._copy(df)
                logger.info("Inserted %d rows", total_rows)
                return total_rows
            except Exception as e:
                if attempt < max_retries - 1:
                    wait = (attempt + 1) * 5
                    logger.warning(
                        "Insert failed (attempt %d/%d): %s. Retrying in %ds...",
                        attempt + 1, max_retries, e, wait,
                    )
                    time.sleep(wait)
                else:
                    logger.error("Insert failed after %d attempts: %s", max_retries, e)
                    raise
        return 0  # unreachable; keeps type checkers happy

    def _prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        """Select the DATA_COLUMNS in order, filling any missing with '' (strings) or 0."""
        df = df.copy()
        for col in STRING_COLUMNS:
            if col not in df.columns:
                df[col] = ""
            else:
                df[col] = df[col].fillna("").astype(str)
        if "usage_count" not in df.columns:
            df["usage_count"] = 0
        if "downloaded_at" not in df.columns:
            df["downloaded_at"] = pd.NaT
        return df[DATA_COLUMNS]

    def _copy(self, df: pd.DataFrame) -> None:
        """Stream the DataFrame into Postgres with COPY ... FROM STDIN (CSV)."""
        buf = io.StringIO()
        # QUOTE_ALL + FORCE_NOT_NULL keeps '' as an empty string rather than NULL.
        df.to_csv(buf, index=False, header=False, quoting=csv.QUOTE_ALL)
        buf.seek(0)

        cols = ", ".join(DATA_COLUMNS)
        force_not_null = ", ".join(STRING_COLUMNS)
        copy_sql = (
            f"COPY {self.SCHEMA}.eusage_reports_data ({cols}) "
            f"FROM STDIN WITH (FORMAT csv, FORCE_NOT_NULL ({force_not_null}))"
        )

        raw = self.engine.raw_connection()
        try:
            with raw.cursor() as cursor:
                cursor.copy_expert(copy_sql, buf)
            raw.commit()
        finally:
            raw.close()

    def log_processing_status(
        self,
        provider_id: str,
        report_id: str,
        report_release: str,
        report_month: str,
        counter_report_id: str,
        status: str,
        error_message: Optional[str] = None,
        rows_processed: int = 0,
    ) -> None:
        """Upsert a row into the processing-log table. Never raises (logging must not stop a load)."""
        query = f"""
            INSERT INTO {self.SCHEMA}.eusage_reports_processing_log
                (provider_id, report_id, report_release, report_month,
                 counter_report_id, status, error_message, rows_processed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (counter_report_id) DO UPDATE SET
                status = EXCLUDED.status,
                error_message = EXCLUDED.error_message,
                rows_processed = EXCLUDED.rows_processed,
                processed_at = CURRENT_TIMESTAMP
        """
        try:
            with self.pg_hook.get_conn() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        query,
                        (
                            provider_id, report_id, report_release, report_month,
                            counter_report_id, status, error_message, rows_processed,
                        ),
                    )
                conn.commit()
        except Exception as e:
            logger.error("Error logging processing status: %s", e, exc_info=True)


# ============================================================================
# ORCHESTRATION (Airflow entry points)
# ============================================================================


class CounterReportsProcessor:
    """
    Fetch COUNTER reports from FOLIO and load them into Metadb.

    When both a release 5 and a release 5.1 report exist for the same
    provider/type/month, the 5.1 report is preferred and the 5 is ignored.
    """

    def __init__(self, **kwargs):
        from airflow.providers.postgres.hooks.postgres import PostgresHook
        from libsys_airflow.plugins.shared.folio_client import folio_client

        self.folio_client = folio_client(**kwargs)
        self.parser = JSONParser()
        self.db_ops = DatabaseOperations(PostgresHook(postgres_conn_id="metadb"))
        self.failed_reports: List[Dict] = []

    # -- public entry point ---------------------------------------------------

    def run(
        self,
        provider_id: Optional[str] = None,
        report_type: Optional[str] = None,
        start_month: Optional[str] = None,
        end_month: Optional[str] = None,
        skip_processed: bool = True,
    ) -> ProcessingResult:
        """Process reports in range. skip_processed=True (default) skips reports
        already loaded successfully; False reprocesses everything, ignoring the
        processed-log."""
        mode = "incremental" if skip_processed else "full load"
        logger.info(
            "Starting %s (provider=%s, type=%s, start=%s, end=%s)",
            mode, provider_id, report_type, start_month, end_month,
        )

        providers = self._get_providers_to_process(provider_id)
        if not providers:
            return ProcessingResult()

        processed_ids: Set[str] = set()
        if skip_processed:
            processed_ids = self.db_ops.get_processed_report_ids()
            logger.info("Found %d already processed reports", len(processed_ids))

        total = 0
        for provider in providers:
            try:
                total += self._process_provider(
                    provider,
                    processed_ids=processed_ids,
                    specific_report_type=report_type,
                    start_month=start_month,
                    end_month=end_month,
                )
            except Exception as e:
                logger.error("Error processing provider %s: %s", provider.get("id"), e, exc_info=True)
                self.failed_reports.append(
                    {
                        "provider_id": provider.get("id"),
                        "provider_label": provider.get("label"),
                        "error_message": str(e),
                    }
                )

        logger.info("%s complete: %d reports processed", mode.capitalize(), total)
        return ProcessingResult(total_processed=total, failed_reports=self.failed_reports)

    # -- per-provider / per-report -------------------------------------------

    def _get_providers_to_process(self, provider_id: Optional[str]) -> List[Dict]:
        if provider_id:
            provider = self._get_provider_by_id(provider_id)
            if not provider:
                logger.error("Provider %s not found", provider_id)
                return []
            return [provider]
        providers = self._get_all_providers()
        if not providers:
            logger.warning("No providers found")
        return providers

    @staticmethod
    def _filter_by_date_range(
        year_month: str, start_month: Optional[str], end_month: Optional[str]
    ) -> bool:
        if start_month and year_month < start_month:
            return False
        if end_month and year_month > end_month:
            return False
        return True

    def _process_provider(
        self,
        provider: Dict,
        processed_ids: Set[str],
        specific_report_type: Optional[str] = None,
        start_month: Optional[str] = None,
        end_month: Optional[str] = None,
    ) -> int:
        provider_id = provider.get("id")
        provider_label = provider.get("label", "Unknown")
        logger.info("Processing provider: %s (%s)", provider_label, provider_id)

        reports_by_year = self._get_provider_reports(provider_id)
        if not reports_by_year:
            logger.warning("No reports found for provider %s", provider_label)
            return 0

        processed = 0
        for year_data in reports_by_year:
            for type_data in year_data.get("reportsPerType", []):
                report_type = type_data.get("reportType")
                if specific_report_type and report_type != specific_report_type:
                    continue

                for year_month, month_reports in self._group_by_month(
                    type_data.get("counterReports", [])
                ).items():
                    if not self._filter_by_date_range(year_month, start_month, end_month):
                        continue
                    if self._process_month(
                        provider_id, provider_label, report_type,
                        year_month, month_reports, processed_ids,
                    ):
                        processed += 1

        logger.info("Processed %d reports for provider %s", processed, provider_label)
        return processed

    @staticmethod
    def _group_by_month(counter_reports: List[Dict]) -> Dict[str, List[Dict]]:
        grouped: Dict[str, List[Dict]] = {}
        for report in counter_reports:
            year_month = report.get("yearMonth")
            grouped.setdefault(year_month, []).append(report)
        return grouped

    def _process_month(
        self,
        provider_id: str,
        provider_label: str,
        report_type: str,
        year_month: str,
        month_reports: List[Dict],
        processed_ids: Set[str],
    ) -> bool:
        """Handle one provider/type/month. Returns True if a report was loaded."""
        selected = self._select_preferred_release(month_reports)
        if not selected:
            logger.warning("No valid report for %s/%s/%s", provider_label, report_type, year_month)
            return False

        counter_report_id = selected.get("id")
        release = selected.get("release", "5")

        if counter_report_id in processed_ids:
            logger.debug("Skipping already processed report %s", counter_report_id)
            return False

        if selected.get("failedReason"):
            logger.warning(
                "Skipping failed report %s: %s", counter_report_id, selected.get("failedReason")
            )
            self.failed_reports.append(
                {
                    "provider_id": provider_id,
                    "provider_label": provider_label,
                    "report_type": report_type,
                    "year_month": year_month,
                    "release": release,
                    "error_message": selected.get("failedReason"),
                }
            )
            self.db_ops.log_processing_status(
                provider_id, report_type, release, year_month,
                counter_report_id, "skipped", selected.get("failedReason"), 0,
            )
            return False

        try:
            self._process_single_report(
                provider_id=provider_id,
                provider_label=provider_label,
                report_type=report_type,
                year_month=year_month,
                release=release,
                counter_report_id=counter_report_id,
                download_time=selected.get("downloadTime", ""),
            )
            return True
        except Exception as e:
            logger.error("Error processing report %s: %s", counter_report_id, e, exc_info=True)
            self.failed_reports.append(
                {
                    "provider_id": provider_id,
                    "provider_label": provider_label,
                    "report_type": report_type,
                    "year_month": year_month,
                    "release": release,
                    "error_message": str(e),
                }
            )
            self.db_ops.log_processing_status(
                provider_id, report_type, release, year_month,
                counter_report_id, "failed", str(e), 0,
            )
            return False

    def _process_single_report(
        self,
        provider_id: str,
        provider_label: str,
        report_type: str,
        year_month: str,
        release: str,
        counter_report_id: str,
        download_time: str,
    ) -> None:
        logger.info("Processing %s/%s/%s (release %s)", provider_label, report_type, year_month, release)

        full_report = self._download_report_json(counter_report_id)
        if not full_report:
            raise ValueError(f"Failed to download report {counter_report_id}")

        report_json = full_report.get("report", {})
        if not report_json:
            raise ValueError(f"Report {counter_report_id} has empty 'report' field")

        df = self.parser.parse(
            report_json=report_json,
            provider_id=provider_id,
            provider_label=provider_label,
            report_type=report_type,
            report_release=release,
            year_month=year_month,
            download_time=download_time,
        )

        if df.empty:
            # An empty parse most likely means a malformed/incomplete report, not
            # that usage genuinely dropped to zero. Leave any existing data in
            # place rather than deleting it.
            logger.warning(
                "Report %s parsed to no rows; leaving existing data untouched", counter_report_id
            )
            self.db_ops.log_processing_status(
                provider_id, report_type, release, year_month,
                counter_report_id, "success", "No usage data found", 0,
            )
            return

        deleted = self.db_ops.delete_existing_data(provider_id, report_type, release, year_month)
        inserted = self.db_ops.insert_data(df)
        self.db_ops.log_processing_status(
            provider_id, report_type, release, year_month,
            counter_report_id, "success", None, inserted,
        )
        logger.info(
            "Loaded %s: %d rows inserted (deleted %d existing)",
            counter_report_id, inserted, deleted,
        )

    @staticmethod
    def _select_preferred_release(reports: List[Dict]) -> Optional[Dict]:
        """Prefer release 5.1 over 5; within a release, the most recent download."""
        if not reports:
            return None

        by_release: Dict[str, List[Dict]] = {}
        for report in reports:
            by_release.setdefault(report.get("release", "5"), []).append(report)

        candidates: List[Dict] = []
        for preferred in ("5.1", "5"):
            if preferred in by_release:
                candidates = by_release[preferred]
                break
        if not candidates:
            candidates = reports

        with_download = [r for r in candidates if r.get("downloadTime")]
        if with_download:
            return max(with_download, key=lambda r: r.get("downloadTime", ""))
        return candidates[0]

    # -- FOLIO API -----------------------------------------------------------

    def _get_all_providers(self) -> List[Dict]:
        logger.info("Fetching all providers from FOLIO")
        try:
            return self.folio_client.folio_get(
                "/usage-data-providers",
                key="usageDataProviders",
                query_params={"limit": 1000},
            )
        except Exception as e:
            logger.error("Error fetching providers: %s", e, exc_info=True)
            return []

    def _get_provider_by_id(self, provider_id: str) -> Optional[Dict]:
        try:
            logger.info("Fetching provider %s", provider_id)
            return self.folio_client.folio_get(f"/usage-data-providers/{provider_id}")
        except Exception as e:
            logger.error("Error fetching provider %s: %s", provider_id, e, exc_info=True)
            return None

    def _get_provider_reports(self, provider_id: str) -> List[Dict]:
        logger.info("Fetching reports for provider %s", provider_id)
        try:
            return self.folio_client.folio_get(
                f"/counter-reports/sorted/{provider_id}",
                key="counterReportsPerYear",
                query_params={"limit": 10000},
            )
        except Exception as e:
            logger.error("Error fetching reports for provider %s: %s", provider_id, e, exc_info=True)
            return []

    def _download_report_json(self, report_id: str) -> Optional[Dict]:
        try:
            logger.info("Downloading report %s", report_id)
            return self.folio_client.folio_get(f"/counter-reports/{report_id}")
        except Exception as e:
            logger.error("Failed to download report %s: %s", report_id, e, exc_info=True)
            return None

    # -- email notifications -------------------------------------------------

    def send_alert_email(self, result: ProcessingResult) -> None:
        """Email an alert listing failed/missing reports. No-op if there were none."""
        failed_reports = result.failed_reports
        if not failed_reports:
            logger.info("No issues found, skipping alert email")
            return

        try:
            from airflow.models import Variable
            from libsys_airflow.plugins.shared.utils import send_email_with_server_name

            html_content = self._build_email_html(
                title="E-Usage Reports Processing Alert",
                total_processed=result.total_processed,
                failed_reports=failed_reports,
                is_summary=False,
            )
            subject = f"E-Usage Reports Alert: {len(failed_reports)} Failed"
            email_to = Variable.get("EMAIL_EUSAGE", Variable.get("EMAIL_DEVS"))

            send_email_with_server_name(to=email_to, subject=subject, html_content=html_content)
            logger.info("Alert email sent to %s", email_to)
        except Exception as e:
            logger.error("Error sending alert email: %s", e, exc_info=True)

    def send_summary_email(self, result: ProcessingResult) -> None:
        """Email a summary after a full load."""
        try:
            from airflow.models import Variable
            from libsys_airflow.plugins.shared.utils import send_email_with_server_name

            html_content = self._build_email_html(
                title="E-Usage Reports Full Load Complete",
                total_processed=result.total_processed,
                failed_reports=result.failed_reports,
                is_summary=True,
            )
            subject = (
                f"E-Usage Reports Full Load Complete: "
                f"{result.total_processed} reports processed"
            )
            email_to = Variable.get("EMAIL_EUSAGE", Variable.get("EMAIL_DEVS"))

            send_email_with_server_name(to=email_to, subject=subject, html_content=html_content)
            logger.info("Summary email sent to %s", email_to)
        except Exception as e:
            logger.error("Error sending summary email: %s", e, exc_info=True)

    @staticmethod
    def _build_email_html(
        title: str,
        total_processed: int,
        failed_reports: List[Dict],
        is_summary: bool = False,
    ) -> str:
        """Build the HTML body for an alert or summary email."""
        failed_count = len(failed_reports)

        success_rate = 0.0
        if is_summary and total_processed > 0:
            success_rate = (total_processed - failed_count) / total_processed * 100

        failed_rows = ""
        for report in failed_reports:
            error_msg = report.get("error_message", "") or ""
            max_len = 100 if is_summary else 200
            if len(error_msg) > max_len:
                error_msg = error_msg[:max_len] + "..."
            failed_rows += f"""
            <tr>
                <td>{report.get('provider_label', 'Unknown')}</td>
                <td>{report.get('report_type', 'Unknown')}</td>
                <td>{report.get('year_month', 'Unknown')}</td>
                <td>{report.get('release', 'N/A')}</td>
                <td class="error">{error_msg}</td>
            </tr>
            """

        if is_summary:
            failed_line = (
                f'<span class="warning">{failed_count}</span>'
                if failed_count > 0
                else str(failed_count)
            )
            summary_content = f"""
            <div class="summary">
                <h3>Processing Summary</h3>
                <ul>
                    <li>Total reports processed: <strong>{total_processed}</strong></li>
                    <li>Failed reports: {failed_line}</li>
                    <li class="success">Success rate: {success_rate:.1f}%</li>
                </ul>
            </div>
            <p>The full historical load has completed successfully.</p>
            """
        else:
            summary_content = f"""
            <div class="summary">
                <h3>Summary</h3>
                <ul>
                    <li>Total reports processed: {total_processed}</li>
                    <li>Failed reports: {failed_count}</li>
                </ul>
            </div>
            """

        failed_table = (
            f"""
            <h3>Failed Reports</h3>
            <table>
                <tr>
                    <th>Provider</th>
                    <th>Report Type</th>
                    <th>Month</th>
                    <th>Release</th>
                    <th>Error Message</th>
                </tr>
                {failed_rows}
            </table>
            """
            if failed_reports
            else ""
        )

        return f"""
        <html>
        <head>
            <style>
                table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
                th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
                th {{ background-color: #4CAF50; color: white; }}
                .error {{ color: red; font-weight: bold; }}
                .success {{ color: green; font-weight: bold; }}
                .warning {{ color: orange; font-weight: bold; }}
                .summary {{ background-color: #f9f9f9; padding: 15px; margin: 20px 0;
                           border-left: 4px solid #4CAF50; }}
            </style>
        </head>
        <body>
            <h2>{title}</h2>
            {summary_content}
            {failed_table}
            <p><em>Processing COUNTER Release 5 and 5.1 reports.</em></p>
        </body>
        </html>
        """
