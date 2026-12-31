"""Core business logic for AI Marketing Ops Hub.

Uses Python standard library only so the exact same validation, SQLite
reconciliation, AI triage, Slack alerting, and retry-queue logic powers
both the FastAPI server (app/main.py) and the zero-dependency local
demo server (app/demo_server.py).
"""

import csv
import json
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
SQL_PATH = REPO_ROOT / "sql" / "validate_and_aggregate.sql"
WORKFLOWS_DIR = REPO_ROOT / "workflows"

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
REQUIRED_WEBHOOK_FIELDS = ("idempotency_key", "email", "source")

OPERATIONAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS webhook_runs (
    run_id TEXT PRIMARY KEY,
    idempotency_key TEXT,
    http_status INTEGER NOT NULL,
    status_label TEXT NOT NULL,
    source_channel TEXT,
    payload_json TEXT NOT NULL,
    errors_json TEXT NOT NULL DEFAULT '[]',
    triage_json TEXT NOT NULL DEFAULT '{}',
    slack_alert TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    retried_from_run_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_history (
    report_id TEXT PRIMARY KEY,
    week TEXT NOT NULL,
    error_count INTEGER NOT NULL,
    warning_count INTEGER NOT NULL,
    anomaly_count INTEGER NOT NULL,
    brief_mode TEXT NOT NULL,
    ai_brief TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_slack_alert(severity: str, what: str, where: str, when: Optional[str] = None) -> str:
    ts = when or utc_now_iso()
    return f"[{severity}] What: {what} | Where: {where} | When: {ts}"


def _post_json(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: int = 12) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def _maybe_send_slack(message: str) -> bool:
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return False
    try:
        _post_json(webhook_url, {"text": message}, {"Content-Type": "application/json"}, timeout=5)
        return True
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False


def _maybe_call_claude(system_prompt: str, user_prompt: str) -> Optional[str]:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    model = os.getenv("ANTHROPIC_MODEL", "").strip()
    if not api_key or not model:
        return None
    try:
        res = _post_json(
            "https://api.anthropic.com/v1/messages",
            {
                "model": model,
                "max_tokens": 500,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
            {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            timeout=12,
        )
        blocks = res.get("content", [])
        text_parts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        text = "\n".join(p for p in text_parts if p).strip()
        return text or None
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        return None


class OpsHubService:
    """Thread-safe service encapsulating reporting, validation, triage, and retry queue."""

    def __init__(self, db_path: Optional[str] = None, seed_demo_runs: bool = True) -> None:
        self.db_path = db_path or os.getenv("OPS_DB_PATH") or str(DATA_DIR / "ops_hub.db")
        self.api_key = os.getenv("OPS_WEBHOOK_API_KEY", "demo-key-valid")
        self.manual_report_hours = float(os.getenv("OPS_MANUAL_REPORT_HOURS", "3.0"))
        self.auto_report_minutes = float(os.getenv("OPS_AUTO_REPORT_MINUTES", "10.0"))
        self._lock = threading.RLock()

        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row

        with self._lock:
            self._init_schema()
            self._seed_source_data()
            if seed_demo_runs:
                self._seed_demo_webhook_runs_if_empty()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(SQL_PATH.read_text(encoding="utf-8"))
        self._conn.executescript(OPERATIONAL_SCHEMA_SQL)
        self._conn.commit()

    def _seed_source_data(self) -> None:
        cur = self._conn.cursor()
        if cur.execute("SELECT COUNT(*) FROM raw_crm_leads").fetchone()[0] == 0:
            with (DATA_DIR / "crm_leads.csv").open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            cur.executemany(
                """
                INSERT OR IGNORE INTO raw_crm_leads
                (lead_id, idempotency_key, email, company, region, source, channel,
                 stage, deal_value_usd, created_week, created_at)
                VALUES (:lead_id, :idempotency_key, :email, :company, :region, :source,
                        :channel, :stage, :deal_value_usd, :created_week, :created_at)
                """,
                rows,
            )

        if cur.execute("SELECT COUNT(*) FROM raw_ad_spend").fetchone()[0] == 0:
            ad_rows = json.loads((DATA_DIR / "ad_spend.json").read_text(encoding="utf-8"))
            cur.executemany(
                """
                INSERT OR IGNORE INTO raw_ad_spend
                (week, channel, region, spend_usd, impressions, clicks, reported_conversions)
                VALUES (:week, :channel, :region, :spend_usd, :impressions, :clicks, :reported_conversions)
                """,
                ad_rows,
            )

        if cur.execute("SELECT COUNT(*) FROM raw_web_analytics").fetchone()[0] == 0:
            web_rows = json.loads((DATA_DIR / "web_analytics.json").read_text(encoding="utf-8"))
            cur.executemany(
                """
                INSERT OR IGNORE INTO raw_web_analytics
                (week, channel, sessions, bounce_rate, form_starts, form_submits)
                VALUES (:week, :channel, :sessions, :bounce_rate, :form_starts, :form_submits)
                """,
                web_rows,
            )
        self._conn.commit()

    def _seed_demo_webhook_runs_if_empty(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM webhook_runs").fetchone()[0]
        if count > 0:
            return
        for event in self.list_sample_webhook_events():
            self.ingest_webhook(
                payload=event["payload"],
                api_key=event["api_key_header"],
                simulate_upstream_error=bool(event.get("simulate_upstream_error", False)),
            )

    def _rows_to_dicts(self, query: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(query, params).fetchall()]

    # ---- Source APIs (called by workflows/marketing_reporting_pipeline.json) ----

    def get_source_crm(self) -> List[Dict[str, Any]]:
        return self._rows_to_dicts("SELECT * FROM raw_crm_leads ORDER BY created_at ASC, lead_id ASC")

    def get_source_ad_spend(self) -> List[Dict[str, Any]]:
        return self._rows_to_dicts("SELECT * FROM raw_ad_spend ORDER BY week ASC, channel ASC")

    def get_source_web_analytics(self) -> List[Dict[str, Any]]:
        return self._rows_to_dicts("SELECT * FROM raw_web_analytics ORDER BY week ASC, channel ASC")

    def list_sample_webhook_events(self) -> List[Dict[str, Any]]:
        return json.loads((DATA_DIR / "webhook_events.json").read_text(encoding="utf-8"))

    # ---- Validation, AI Triage & Webhook Processing ----

    def validate_webhook_payload(self, payload: Any) -> List[Dict[str, str]]:
        if not isinstance(payload, dict):
            return [
                {
                    "field": "body",
                    "reason": "invalid_json_object",
                    "hint": "Send a JSON object containing idempotency_key, email, and source.",
                }
            ]
        errors: List[Dict[str, str]] = []
        hints = {
            "idempotency_key": "Provide a unique event key from the upstream form/CRM to prevent duplicates.",
            "email": "Include a non-empty contact email address.",
            "source": "Specify the intake source (e.g. hubspot_form, tally_form, google_forms, webinar).",
        }
        for field in REQUIRED_WEBHOOK_FIELDS:
            val = payload.get(field)
            if val is None or str(val).strip() == "":
                errors.append(
                    {
                        "field": field,
                        "reason": "missing_required_field",
                        "hint": hints[field],
                    }
                )
        email = str(payload.get("email") or "").strip()
        if email and not EMAIL_RE.match(email):
            errors.append(
                {
                    "field": "email",
                    "reason": "invalid_email_format",
                    "hint": "Normalize whitespace and confirm the address matches name@domain.tld.",
                }
            )
        return errors

    def _classify_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        message = str(payload.get("message") or "").strip()
        msg_low = message.lower()

        # Optional live Claude path (gracefully falls back to deterministic demo mode)
        if os.getenv("ANTHROPIC_API_KEY", "").strip() and os.getenv("ANTHROPIC_MODEL", "").strip():
            raw = _maybe_call_claude(
                (
                    "Classify incoming marketing/ops webhook messages. Return compact JSON with keys: "
                    "category (sales_automation|technical_support|general_inquiry), "
                    "priority (high|medium|low), routed_team, summary, draft_reply."
                ),
                f"Company: {payload.get('company', '')}\nSource: {payload.get('source', '')}\nMessage: {message}",
            )
            if raw:
                cleaned = raw.strip().strip("`")
                if cleaned.startswith("json"):
                    cleaned = cleaned[4:].strip()
                try:
                    parsed = json.loads(cleaned)
                    parsed["mode"] = "claude_live"
                    return parsed
                except ValueError:
                    pass

        if any(k in msg_low for k in ("422", "error", "broken", "bug", "timeout", "webhook", "fail")):
            category = "technical_support"
            priority = "high"
            routed_team = "#ops-alerts"
            summary = "Integration or payload validation issue reported; route to Automation Ops."
            draft_reply = (
                "Thanks for flagging this. Our automation team is inspecting the payload contract "
                "and run logs and will follow up with a fix shortly."
            )
        elif any(k in msg_low for k in ("automate", "reporting", "hubspot", "crm", "pipeline", "quote")):
            category = "sales_automation"
            priority = "high"
            routed_team = "#revops-sales"
            summary = "High-intent automation/reporting inquiry ready for RevOps discovery."
            draft_reply = (
                "Thanks for reaching out! I'd be glad to walk through your HubSpot and reporting setup "
                "and map out quick-win automations."
            )
        else:
            category = "general_inquiry"
            priority = "medium"
            routed_team = "#marketing-ops"
            summary = "Standard inbound lead captured and logged for scheduled follow-up."
            draft_reply = "Thanks for getting in touch — our team has logged your request and will reply shortly."

        return {
            "category": category,
            "priority": priority,
            "routed_team": routed_team,
            "summary": summary,
            "draft_reply": draft_reply,
            "mode": "demo_rule_engine",
        }

    def _is_duplicate_key(self, idempotency_key: str) -> bool:
        crm_hit = self._conn.execute(
            "SELECT 1 FROM raw_crm_leads WHERE idempotency_key = ? LIMIT 1", (idempotency_key,)
        ).fetchone()
        if crm_hit:
            return True
        run_hit = self._conn.execute(
            "SELECT 1 FROM webhook_runs WHERE idempotency_key = ? AND http_status = 201 LIMIT 1",
            (idempotency_key,),
        ).fetchone()
        return run_hit is not None

    def _record_run(
        self,
        *,
        run_id: str,
        idempotency_key: Optional[str],
        http_status: int,
        status_label: str,
        source_channel: Optional[str],
        payload: Any,
        errors: List[Dict[str, str]],
        triage: Dict[str, Any],
        slack_alert: Optional[str],
        attempt_count: int = 1,
        retried_from_run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO webhook_runs
                (run_id, idempotency_key, http_status, status_label, source_channel,
                 payload_json, errors_json, triage_json, slack_alert, attempt_count,
                 retried_from_run_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    idempotency_key,
                    http_status,
                    status_label,
                    source_channel,
                    json.dumps(payload),
                    json.dumps(errors),
                    json.dumps(triage),
                    slack_alert,
                    attempt_count,
                    retried_from_run_id,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_run(run_id)  # type: ignore[return-value]

    def _insert_lead_from_payload(self, payload: Dict[str, Any], idempotency_key: str) -> str:
        lead_id = f"LD-WH-{uuid.uuid4().hex[:6].upper()}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO raw_crm_leads
                (lead_id, idempotency_key, email, company, region, source, channel,
                 stage, deal_value_usd, created_week, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead_id,
                    idempotency_key,
                    str(payload.get("email", "")).strip().lower(),
                    str(payload.get("company") or "Unknown").strip(),
                    str(payload.get("region") or "").strip(),
                    str(payload.get("source", "")).strip(),
                    str(payload.get("channel") or "organic").strip(),
                    "new",
                    float(payload.get("deal_value_usd") or 0.0),
                    str(payload.get("created_week") or "2026-W52"),
                    utc_now_iso(),
                ),
            )
            self._conn.commit()
        return lead_id

    def ingest_webhook(
        self,
        payload: Any,
        api_key: Optional[str],
        simulate_upstream_error: bool = False,
        attempt_count: int = 1,
        retried_from_run_id: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        safe_payload = payload if isinstance(payload, dict) else {"raw": payload}
        idem_key = str(safe_payload.get("idempotency_key") or "").strip() or None
        source = str(safe_payload.get("source") or "").strip() or None

        if not api_key or api_key != self.api_key:
            alert = format_slack_alert(
                "WARNING",
                "HTTP 401 unauthorized webhook request blocked",
                "Webhook Intake -> Verify API Key",
            )
            _maybe_send_slack(alert)
            run = self._record_run(
                run_id=run_id,
                idempotency_key=idem_key,
                http_status=401,
                status_label="unauthorized",
                source_channel=source,
                payload=safe_payload,
                errors=[{"field": "x-api-key", "reason": "invalid_api_key", "hint": "Supply a matching X-API-Key header."}],
                triage={},
                slack_alert=alert,
                attempt_count=attempt_count,
                retried_from_run_id=retried_from_run_id,
            )
            return 401, {
                "error": "unauthorized",
                "message": "Missing or invalid X-API-Key header",
                "run_id": run_id,
                "slack_alert": alert,
                "run": run,
            }

        errors = self.validate_webhook_payload(payload)
        if errors:
            summary_fields = ", ".join(f"{e['field']} ({e['reason']})" for e in errors)
            alert = format_slack_alert(
                "INFO",
                f"HTTP 422 payload validation failed: {summary_fields}",
                "Webhook Intake -> Validate Required Fields",
            )
            _maybe_send_slack(alert)
            run = self._record_run(
                run_id=run_id,
                idempotency_key=idem_key,
                http_status=422,
                status_label="validation_error",
                source_channel=source,
                payload=safe_payload,
                errors=errors,
                triage={},
                slack_alert=alert,
                attempt_count=attempt_count,
                retried_from_run_id=retried_from_run_id,
            )
            return 422, {
                "error": "unprocessable_entity",
                "details": errors,
                "run_id": run_id,
                "slack_alert": alert,
                "run": run,
            }

        assert idem_key is not None
        with self._lock:
            is_dup = self._is_duplicate_key(idem_key)
        if is_dup:
            run = self._record_run(
                run_id=run_id,
                idempotency_key=idem_key,
                http_status=200,
                status_label="duplicate_ignored",
                source_channel=source,
                payload=safe_payload,
                errors=[],
                triage={"summary": "Idempotency key already processed; skipped duplicate write.", "mode": "idempotency_guard"},
                slack_alert=None,
                attempt_count=attempt_count,
                retried_from_run_id=retried_from_run_id,
            )
            return 200, {
                "status": "duplicate_ignored",
                "idempotency_key": idem_key,
                "run_id": run_id,
                "run": run,
            }

        if simulate_upstream_error:
            alert = format_slack_alert(
                "CRITICAL",
                "HTTP 504 downstream CRM timeout — queued for manual/auto retry",
                "Webhook Intake -> CRM Upsert",
            )
            _maybe_send_slack(alert)
            run = self._record_run(
                run_id=run_id,
                idempotency_key=idem_key,
                http_status=504,
                status_label="retryable_timeout",
                source_channel=source,
                payload=safe_payload,
                errors=[
                    {
                        "field": "upstream_crm",
                        "reason": "timeout_504",
                        "hint": "Transient timeout — safe to retry with exponential backoff.",
                    }
                ],
                triage={},
                slack_alert=alert,
                attempt_count=attempt_count,
                retried_from_run_id=retried_from_run_id,
            )
            return 504, {
                "error": "gateway_timeout",
                "retryable": True,
                "run_id": run_id,
                "slack_alert": alert,
                "run": run,
            }

        triage = self._classify_request(safe_payload)
        lead_id = self._insert_lead_from_payload(safe_payload, idem_key)
        status_label = "retried_accepted" if retried_from_run_id else "accepted"
        run = self._record_run(
            run_id=run_id,
            idempotency_key=idem_key,
            http_status=201,
            status_label=status_label,
            source_channel=source,
            payload=safe_payload,
            errors=[],
            triage=triage,
            slack_alert=None,
            attempt_count=attempt_count,
            retried_from_run_id=retried_from_run_id,
        )
        return 201, {
            "status": status_label,
            "lead_id": lead_id,
            "idempotency_key": idem_key,
            "run_id": run_id,
            "triage": triage,
            "run": run,
        }

    # ---- Retry Queue & Run Logs ----

    def _deserialize_run(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "idempotency_key": row["idempotency_key"],
            "http_status": row["http_status"],
            "status_label": row["status_label"],
            "source_channel": row["source_channel"],
            "payload": json.loads(row["payload_json"]),
            "errors": json.loads(row["errors_json"]),
            "triage": json.loads(row["triage_json"]),
            "slack_alert": row["slack_alert"],
            "attempt_count": row["attempt_count"],
            "retried_from_run_id": row["retried_from_run_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_runs(self, status: Optional[int] = None) -> List[Dict[str, Any]]:
        if status is not None:
            rows = self._rows_to_dicts(
                "SELECT * FROM webhook_runs WHERE http_status = ? ORDER BY created_at DESC, rowid DESC",
                (status,),
            )
        else:
            rows = self._rows_to_dicts(
                "SELECT * FROM webhook_runs ORDER BY created_at DESC, rowid DESC"
            )
        return [self._deserialize_run(r) for r in rows]

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        rows = self._rows_to_dicts("SELECT * FROM webhook_runs WHERE run_id = ?", (run_id,))
        return self._deserialize_run(rows[0]) if rows else None

    def retry_run(
        self,
        run_id: str,
        patched_payload: Optional[Dict[str, Any]] = None,
        api_key_override: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        original = self.get_run(run_id)
        if not original:
            return 404, {"error": "not_found", "message": f"Run {run_id} not found"}

        payload = patched_payload if patched_payload is not None else original["payload"]
        use_key = api_key_override if api_key_override is not None else self.api_key
        code, result = self.ingest_webhook(
            payload=payload,
            api_key=use_key,
            simulate_upstream_error=False,
            attempt_count=int(original["attempt_count"]) + 1,
            retried_from_run_id=run_id,
        )
        if code in (200, 201):
            with self._lock:
                self._conn.execute(
                    "UPDATE webhook_runs SET status_label = 'resolved_by_retry', updated_at = ? WHERE run_id = ?",
                    (utc_now_iso(), run_id),
                )
                self._conn.commit()
            result["original_run_id"] = run_id
            result["original_status"] = "resolved_by_retry"
        return code, result

    # ---- Reporting, SQL Reconciliation & AI Executive Brief ----

    def _build_executive_brief(
        self,
        week: str,
        weekly_rows: List[Dict[str, Any]],
        regional_rows: List[Dict[str, Any]],
        quality_issues: List[Dict[str, Any]],
        anomalies: List[Dict[str, Any]],
    ) -> Tuple[str, str]:
        week_rows = [r for r in weekly_rows if r["week"] == week]
        total_spend = round(sum(float(r["spend_usd"] or 0) for r in week_rows), 2)
        total_won = round(sum(float(r["won_revenue_usd"] or 0) for r in week_rows), 2)
        total_leads = sum(int(r["crm_leads"] or 0) for r in week_rows)
        err_count = sum(1 for q in quality_issues if q["severity"] == "ERROR")
        warn_count = sum(1 for q in quality_issues if q["severity"] == "WARNING")
        top_region = regional_rows[0]["region"] if regional_rows else "N/A"

        context_json = json.dumps(
            {
                "week": week,
                "total_spend_usd": total_spend,
                "total_won_revenue_usd": total_won,
                "total_crm_leads": total_leads,
                "top_region": top_region,
                "data_quality_errors": err_count,
                "data_quality_warnings": warn_count,
                "anomalies": anomalies,
            },
            indent=2,
        )

        live_text = _maybe_call_claude(
            (
                "Write a concise Slack-ready weekly marketing operations brief (max 180 words). "
                "Include headline metrics, anomaly root-cause check, data-quality status, and 2 concrete actions."
            ),
            context_json,
        )
        if live_text:
            return live_text, "claude_live"

        lines = [
            f"*Weekly Marketing Ops Brief — {week}*",
            f"• Paid Spend: ${total_spend:,.2f} | Won Revenue: ${total_won:,.2f} | Clean CRM Leads: {total_leads}",
            f"• Top Pipeline Region: {top_region} (${regional_rows[0]['total_pipeline_usd']:,.2f})" if regional_rows else "• Top Pipeline Region: N/A",
            f"• Data Quality Audit: {err_count} error(s), {warn_count} warning(s)",
        ]
        if anomalies:
            lines.append("*Anomalies Flagged:*")
            for a in anomalies:
                lines.append(
                    f"  - `{a['channel']}` ({a['week']}): CPA ${a['cpa_usd']:,.2f} vs. "
                    f"${a['baseline_cpa_usd']:,.2f} baseline ({a['cpa_multiple']}x) | Bounce {round(a['bounce_rate'] * 100)}%"
                )
            lines.append("*Recommended Actions:*")
            lines.append("  1. Pause or cap underperforming `meta_ads` ad sets and inspect landing-page load/targeting for the 74% bounce spike.")
            lines.append("  2. Backfill missing `region` on flagged CRM lead `LD-1019` and confirm dedupe rule cleared `LD-1024`.")
        else:
            lines.append("• Anomalies: None above threshold.")
            lines.append("*Recommended Actions:* Continue current channel pacing and clear open data-quality warnings.")
        return "\n".join(lines), "demo_rule_engine"

    def generate_report(self, week: str = "2026-W52", include_ai_brief: bool = True) -> Dict[str, Any]:
        weekly_rows = self._rows_to_dicts("SELECT * FROM v_weekly_marketing_report")
        regional_rows = self._rows_to_dicts("SELECT * FROM v_regional_reconciliation")
        quality_issues = self._rows_to_dicts("SELECT * FROM v_data_quality_audit")
        anomalies = self._rows_to_dicts("SELECT * FROM v_anomalies")

        error_count = sum(1 for q in quality_issues if q["severity"] == "ERROR")
        warning_count = sum(1 for q in quality_issues if q["severity"] == "WARNING")
        ai_brief = ""
        brief_mode = "disabled"
        if include_ai_brief:
            ai_brief, brief_mode = self._build_executive_brief(
                week, weekly_rows, regional_rows, quality_issues, anomalies
            )
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO report_history
                    (report_id, week, error_count, warning_count, anomaly_count, brief_mode, ai_brief, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"rpt-{uuid.uuid4().hex[:8]}",
                        week,
                        error_count,
                        warning_count,
                        len(anomalies),
                        brief_mode,
                        ai_brief,
                        utc_now_iso(),
                    ),
                )
                self._conn.commit()

        return {
            "week": week,
            "generated_at": utc_now_iso(),
            "quality_summary": {
                "error_count": error_count,
                "warning_count": warning_count,
                "issues": quality_issues,
            },
            "anomalies": anomalies,
            "regional_reconciliation": regional_rows,
            "weekly_report": weekly_rows,
            "ai_brief": ai_brief,
            "brief_mode": brief_mode,
        }

    def get_dashboard_overview(self) -> Dict[str, Any]:
        report = self.generate_report(week="2026-W52", include_ai_brief=False)
        runs = self.list_runs()
        total_runs = len(runs)
        accepted = sum(1 for r in runs if r["http_status"] in (200, 201))
        open_failed = sum(
            1
            for r in runs
            if r["http_status"] in (401, 422, 504) and r["status_label"] != "resolved_by_retry"
        )
        total_pipeline = round(sum(float(r["total_pipeline_usd"]) for r in report["regional_reconciliation"]), 2)
        total_won = round(sum(float(r["won_revenue_usd"]) for r in report["regional_reconciliation"]), 2)
        clean_leads = sum(int(r["total_clean_leads"]) for r in report["regional_reconciliation"])
        auto_hours = round(self.auto_report_minutes / 60.0, 2)
        hours_saved_per_cycle = round(max(self.manual_report_hours - auto_hours, 0.0), 2)
        recent_reports = self._rows_to_dicts(
            "SELECT * FROM report_history ORDER BY created_at DESC LIMIT 5"
        )
        workflows = []
        for wf_path in sorted(WORKFLOWS_DIR.glob("*.json")):
            wf = json.loads(wf_path.read_text(encoding="utf-8"))
            workflows.append(
                {
                    "filename": wf_path.name,
                    "name": wf.get("name"),
                    "node_count": len(wf.get("nodes", [])),
                    "description": wf.get("meta", {}).get("description", ""),
                }
            )

        return {
            "kpis": {
                "clean_leads": clean_leads,
                "total_pipeline_usd": total_pipeline,
                "won_revenue_usd": total_won,
                "data_quality_errors": report["quality_summary"]["error_count"],
                "data_quality_warnings": report["quality_summary"]["warning_count"],
                "active_anomalies": len(report["anomalies"]),
                "webhook_total_runs": total_runs,
                "webhook_success_rate_pct": round((accepted / total_runs) * 100.0, 1) if total_runs else 100.0,
                "open_failed_runs": open_failed,
                "hours_saved_per_report": hours_saved_per_cycle,
                "hours_saved_annualized_52wk": round(hours_saved_per_cycle * 52, 1),
                "benchmark_note": (
                    f"Configurable estimate: {self.manual_report_hours:.1f}h manual vs. "
                    f"{self.auto_report_minutes:.0f}m automated per weekly cycle"
                ),
            },
            "llm_mode": "claude_live"
            if (os.getenv("ANTHROPIC_API_KEY", "").strip() and os.getenv("ANTHROPIC_MODEL", "").strip())
            else "demo_rule_engine",
            "report": report,
            "recent_reports": recent_reports,
            "workflows": workflows,
            "runs": runs,
            "sample_events": self.list_sample_webhook_events(),
        }
