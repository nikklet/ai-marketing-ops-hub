-- SQLite schema, data-quality validation checks, and consolidated reporting views
-- Mirrors production multi-system reconciliation (CRM + Ad Spend + Web Analytics)

CREATE TABLE IF NOT EXISTS raw_crm_leads (
    lead_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    email TEXT,
    company TEXT,
    region TEXT,
    source TEXT,
    channel TEXT,
    stage TEXT,
    deal_value_usd REAL DEFAULT 0,
    created_week TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS raw_ad_spend (
    week TEXT NOT NULL,
    channel TEXT NOT NULL,
    region TEXT NOT NULL,
    spend_usd REAL NOT NULL,
    impressions INTEGER NOT NULL,
    clicks INTEGER NOT NULL,
    reported_conversions INTEGER NOT NULL,
    PRIMARY KEY (week, channel)
);

CREATE TABLE IF NOT EXISTS raw_web_analytics (
    week TEXT NOT NULL,
    channel TEXT NOT NULL,
    sessions INTEGER NOT NULL,
    bounce_rate REAL NOT NULL,
    form_starts INTEGER NOT NULL,
    form_submits INTEGER NOT NULL,
    PRIMARY KEY (week, channel)
);

-- 1. Data-quality audit: flags missing fields, invalid emails, duplicates, and negative spend
CREATE VIEW IF NOT EXISTS v_data_quality_audit AS
SELECT 'missing_required_region' AS check_name,
       'ERROR' AS severity,
       lead_id AS record_ref,
       'Lead is missing required region field' AS detail
FROM raw_crm_leads
WHERE region IS NULL OR TRIM(region) = ''

UNION ALL
SELECT 'invalid_email_format',
       'ERROR',
       lead_id,
       'Email is blank or missing @ sign: ' || COALESCE(email, 'NULL')
FROM raw_crm_leads
WHERE email IS NULL OR TRIM(email) = '' OR email NOT LIKE '%_@_%._%'

UNION ALL
SELECT 'duplicate_lead_email',
       'WARNING',
       lead_id,
       'Duplicate email detected: ' || LOWER(TRIM(email))
FROM raw_crm_leads
WHERE LOWER(TRIM(email)) IN (
    SELECT LOWER(TRIM(email))
    FROM raw_crm_leads
    WHERE email IS NOT NULL AND TRIM(email) <> ''
    GROUP BY LOWER(TRIM(email))
    HAVING COUNT(*) > 1
)

UNION ALL
SELECT 'negative_ad_spend',
       'ERROR',
       week || ':' || channel,
       'Ad spend cannot be negative: ' || spend_usd
FROM raw_ad_spend
WHERE spend_usd < 0;

-- 2. Deduplicated CRM view (keeps earliest record per email, excludes missing region)
CREATE VIEW IF NOT EXISTS v_clean_crm_leads AS
SELECT *
FROM (
    SELECT *,
           ROW_NUMBER() OVER (
               PARTITION BY LOWER(TRIM(email))
               ORDER BY created_at ASC, lead_id ASC
           ) AS rn
    FROM raw_crm_leads
    WHERE email IS NOT NULL
      AND TRIM(email) <> ''
      AND region IS NOT NULL
      AND TRIM(region) <> ''
)
WHERE rn = 1;

-- 3. Consolidated weekly multi-system marketing report
CREATE VIEW IF NOT EXISTS v_weekly_marketing_report AS
WITH crm_agg AS (
    SELECT created_week AS week,
           channel,
           COUNT(*) AS crm_leads,
           SUM(CASE WHEN stage IN ('mql', 'qualified', 'closed_won') THEN 1 ELSE 0 END) AS mql_or_better,
           SUM(CASE WHEN stage = 'closed_won' THEN 1 ELSE 0 END) AS closed_won,
           ROUND(SUM(CASE WHEN stage = 'closed_won' THEN deal_value_usd ELSE 0 END), 2) AS won_revenue_usd,
           ROUND(SUM(deal_value_usd), 2) AS pipeline_value_usd
    FROM v_clean_crm_leads
    GROUP BY created_week, channel
)
SELECT wa.week,
       wa.channel,
       COALESCE(ad.spend_usd, 0) AS spend_usd,
       COALESCE(ad.impressions, 0) AS impressions,
       COALESCE(ad.clicks, 0) AS clicks,
       COALESCE(ad.reported_conversions, 0) AS ad_conversions,
       wa.sessions,
       wa.bounce_rate,
       wa.form_submits,
       COALESCE(c.crm_leads, 0) AS crm_leads,
       COALESCE(c.closed_won, 0) AS closed_won,
       COALESCE(c.pipeline_value_usd, 0) AS pipeline_value_usd,
       COALESCE(c.won_revenue_usd, 0) AS won_revenue_usd,
       CASE
           WHEN COALESCE(ad.reported_conversions, 0) > 0
           THEN ROUND(ad.spend_usd * 1.0 / ad.reported_conversions, 2)
           ELSE NULL
       END AS cpa_usd,
       CASE
           WHEN COALESCE(ad.spend_usd, 0) > 0
           THEN ROUND(COALESCE(c.won_revenue_usd, 0) * 1.0 / ad.spend_usd, 2)
           ELSE NULL
       END AS roas
FROM raw_web_analytics wa
LEFT JOIN raw_ad_spend ad
  ON wa.week = ad.week AND wa.channel = ad.channel
LEFT JOIN crm_agg c
  ON wa.week = c.week AND wa.channel = c.channel
ORDER BY wa.week ASC, wa.channel ASC;

-- 4. Regional reconciliation summary (clean leads + pipeline + won revenue)
CREATE VIEW IF NOT EXISTS v_regional_reconciliation AS
SELECT region,
       COUNT(*) AS total_clean_leads,
       SUM(CASE WHEN stage = 'closed_won' THEN 1 ELSE 0 END) AS closed_won_count,
       ROUND(SUM(deal_value_usd), 2) AS total_pipeline_usd,
       ROUND(SUM(CASE WHEN stage = 'closed_won' THEN deal_value_usd ELSE 0 END), 2) AS won_revenue_usd
FROM v_clean_crm_leads
GROUP BY region
ORDER BY total_pipeline_usd DESC;

-- 5. Automated anomaly detection (flags CPA > 2x trailing channel baseline or bounce spike >= 0.70)
CREATE VIEW IF NOT EXISTS v_anomalies AS
WITH channel_baseline AS (
    SELECT channel,
           AVG(cpa_usd) AS avg_cpa_usd,
           AVG(bounce_rate) AS avg_bounce_rate
    FROM v_weekly_marketing_report
    WHERE cpa_usd IS NOT NULL AND week <> '2026-W52'
    GROUP BY channel
)
SELECT r.week,
       r.channel,
       r.spend_usd,
       r.ad_conversions,
       r.cpa_usd,
       ROUND(b.avg_cpa_usd, 2) AS baseline_cpa_usd,
       r.bounce_rate,
       ROUND(r.cpa_usd / b.avg_cpa_usd, 2) AS cpa_multiple,
       CASE
           WHEN r.cpa_usd >= b.avg_cpa_usd * 2.0 THEN 'HIGH: CPA spike > 2x baseline'
           WHEN r.bounce_rate >= 0.70 THEN 'MEDIUM: Bounce rate spike >= 70%'
           ELSE 'OK'
       END AS anomaly_flag
FROM v_weekly_marketing_report r
JOIN channel_baseline b ON r.channel = b.channel
WHERE r.cpa_usd >= b.avg_cpa_usd * 2.0
   OR r.bounce_rate >= 0.70;
