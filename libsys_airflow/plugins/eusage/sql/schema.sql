-- ============================================================================
-- E-Usage Reports Database Schema (COUNTER 5/5.1)
--
-- Two conventions to know when reading this file:
--   * Columns in the uniqueness key are NOT NULL DEFAULT '' (not nullable).
--     In a UNIQUE constraint SQL NULL never equals NULL, so blank identifiers
--     would wrongly read as distinct. Storing '' makes blanks compare equal.
--   * The uniqueness key includes title AND the four identifiers, so that
--     generic titles ("Annual Report") on different works do not collide.
-- ============================================================================

CREATE TABLE IF NOT EXISTS eusage_reports_data (
    id SERIAL PRIMARY KEY,

    -- Report metadata
    provider_id UUID NOT NULL,
    report_id VARCHAR(10) NOT NULL,
    report_name VARCHAR(100),
    report_release VARCHAR(10) NOT NULL,
    report_month VARCHAR(7) NOT NULL,

    -- Title information
    title TEXT NOT NULL,
    publisher TEXT NOT NULL DEFAULT '',
    publisher_id TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',

    -- Identifiers
    doi TEXT NOT NULL DEFAULT '',
    proprietary_id TEXT NOT NULL DEFAULT '',
    isbn VARCHAR(17) NOT NULL DEFAULT '',
    print_issn VARCHAR(9) NOT NULL DEFAULT '',
    online_issn VARCHAR(9) NOT NULL DEFAULT '',
    uri TEXT NOT NULL DEFAULT '',

    -- Attributes
    data_type VARCHAR(50) NOT NULL DEFAULT '',
    yop VARCHAR(4) NOT NULL DEFAULT '',
    access_type VARCHAR(20) NOT NULL DEFAULT '',
    access_method VARCHAR(20) NOT NULL DEFAULT '',

    -- Metric
    metric_type VARCHAR(50) NOT NULL,
    usage_count INTEGER DEFAULT 0 CHECK (usage_count >= 0),

    -- Audit
    downloaded_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

    -- Prevent duplicates (title + identifiers + attributes + metric)
    CONSTRAINT unique_eusage_record UNIQUE (
        provider_id, report_id, report_release, report_month,
        title, doi, print_issn, online_issn, proprietary_id,
        data_type, yop, access_type, access_method, metric_type
    )
);

CREATE TABLE IF NOT EXISTS eusage_reports_processing_log (
    id SERIAL PRIMARY KEY,
    counter_report_id UUID UNIQUE NOT NULL,
    provider_id UUID NOT NULL,
    report_id VARCHAR(10) NOT NULL,
    report_release VARCHAR(10) NOT NULL,
    report_month VARCHAR(7) NOT NULL,
    status VARCHAR(20) NOT NULL CHECK (status IN ('success', 'failed', 'skipped')),
    error_message TEXT,
    rows_processed INTEGER DEFAULT 0,
    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Indexes
CREATE INDEX IF NOT EXISTS idx_eusage_provider_month ON eusage_reports_data(provider_id, report_month);
CREATE INDEX IF NOT EXISTS idx_eusage_report_type ON eusage_reports_data(report_id, report_release);
CREATE INDEX IF NOT EXISTS idx_eusage_month ON eusage_reports_data(report_month);
CREATE INDEX IF NOT EXISTS idx_eusage_metric ON eusage_reports_data(metric_type);
CREATE INDEX IF NOT EXISTS idx_eusage_platform ON eusage_reports_data(platform) WHERE platform <> '';
CREATE INDEX IF NOT EXISTS idx_eusage_analytics ON eusage_reports_data(report_month, metric_type, data_type);

CREATE INDEX IF NOT EXISTS idx_eusage_log_counter_report ON eusage_reports_processing_log(counter_report_id);
CREATE INDEX IF NOT EXISTS idx_eusage_log_status ON eusage_reports_processing_log(status);
CREATE INDEX IF NOT EXISTS idx_eusage_log_provider ON eusage_reports_processing_log(provider_id);
CREATE INDEX IF NOT EXISTS idx_eusage_log_month ON eusage_reports_processing_log(report_month);

-- Diagnostic (run after loading a real batch)
-- Finds titles mapping to more than one identifier set within the same
-- report/month/attributes/metric. Zero rows => title collisions are not
-- happening in your data. Any rows => inspect them; they are exactly the
-- cases the widened key exists to separate.
--
--   SELECT provider_id, report_month, title, data_type, yop, access_type,
--          access_method, metric_type, COUNT(*) AS distinct_id_sets
--   FROM (
--       SELECT DISTINCT provider_id, report_month, title, data_type, yop,
--              access_type, access_method, metric_type,
--              doi, print_issn, online_issn, proprietary_id
--       FROM eusage_reports_data
--   ) s
--   GROUP BY provider_id, report_month, title, data_type, yop, access_type,
--            access_method, metric_type
--   HAVING COUNT(*) > 1;
