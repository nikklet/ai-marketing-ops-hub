# AI Marketing Ops Hub

A runnable multi-system **marketing reporting, AI triage, webhook reliability, and internal operations dashboard** built to showcase practical business automation engineering — pairing **Python (FastAPI + SQLite + zero-dependency demo server)** with **importable `n8n` workflows**, **SQL validation views**, and an **operational runbook**.

> **Author:** Onwukwe Tochukwu Chimere — [github.com/nikklet](https://github.com/nikklet) | [Portfolio](https://nikklet.github.io/Tohukwu-CV/)

---

## What It Demonstrates

| Pillar | What's Inside |
|---|---|
| **Automated Multi-System Reporting** | Consolidates CRM leads (`data/crm_leads.csv`), paid ad spend (`data/ad_spend.json`), and web analytics (`data/web_analytics.json`) through SQLite views (`sql/validate_and_aggregate.sql`) computing CPA, ROAS, regional rollups, and weekly anomalies. |
| **AI Agents & Briefs** | Classifies incoming leads/support requests and generates Slack-ready weekly executive briefs. Runs out of the box in **zero-key demo mode** and optionally switches to **live Claude** when `ANTHROPIC_API_KEY` + `ANTHROPIC_MODEL` are configured. |
| **Webhook & API Reliability** | Enforces `X-API-Key` auth (`401`), field-level validation (`422`), idempotency duplicate protection (`200`), and retryable downstream timeout handling (`504`) — logging every event in SQLite with **What / Where / When** Slack alerts. |
| **Internal Tool / Retry Console** | Browser dashboard (`static/index.html`) featuring KPI cards, an inline SVG **CPA Anomaly Chart**, live **Webhook Simulator**, and a **Failed-Run Retry Queue** where engineers inspect field errors, patch payloads, and replay runs live. |
| **Low-Code + Code Parity** | Includes two importable `n8n` workflow blueprints (`workflows/`) matching the Python API endpoints, plus a production troubleshooting SOP (`docs/RUNBOOK.md`). |

---

## Architecture

```
  [CRM / Ad Spend / Web Analytics]       [Incoming Webhook (HubSpot/Tally/Forms)]
                 │                                          │
                 ▼                                          ▼
  workflows/marketing_reporting_pipeline.json   workflows/webhook_intake_with_retry.json
                 │                                          │
                 └──────────────────┬───────────────────────┘
                                    ▼
             Python API (app/main.py [FastAPI] | app/demo_server.py [stdlib])
                                    │
                                    ▼
                 Shared Core Engine (app/core.py) + SQLite Views
                 ├── v_data_quality_audit  (missing fields, duplicates)
                 ├── v_weekly_marketing_report (CPA, ROAS, conversions)
                 ├── v_regional_reconciliation (NA / EMEA / APAC)
                 ├── v_anomalies           (CPA > 2x baseline, bounce >= 70%)
                 └── webhook_runs          (audit log & failed-run retry queue)
                                    │
                                    ▼
              Internal Ops Dashboard (static/index.html) + Slack Alerts
```

---

## Quick Start

### Option 1 — Zero-Install Demo Mode (Python 3.9+ standard library only)
```bash
python3 -m app.demo_server
```
Open **http://127.0.0.1:8000** to explore the full live dashboard, webhook simulator, SQL-reconciled reports, and failed-run retry queue immediately.

### Option 2 — FastAPI Mode (with interactive `/docs` OpenAPI UI)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```
- Internal dashboard: **http://127.0.0.1:8000**
- Interactive API docs: **http://127.0.0.1:8000/docs**

### Optional Live Claude & Slack Integration
Copy `.env.example` to `.env` (or export the variables in your shell):
```bash
export ANTHROPIC_API_KEY="your-key"
export ANTHROPIC_MODEL="your-active-claude-model-id"
export SLACK_WEBHOOK_URL="https://hooks.slack.com/services/..."
```
When unset, the app stays cleanly in zero-key demo mode and prints formatted Slack alerts in API responses and the dashboard.

---

## Sample Dataset Highlights (Synthetic Data)

The repo uses **synthetic data** designed to exercise real-world edge cases out of the box:
- **24 CRM leads → 22 clean leads** after SQL validation removes `LD-1019` (missing `region`) and deduplicates `LD-1024` (duplicate email with `LD-1007`).
- **Intentional Week 4 anomaly (`2026-W52`, `meta_ads`):** CPA spikes to **\$564.29** vs. **\$95.81** trailing baseline (**5.89×**) with a **74% bounce rate**.
- **7 webhook test scenarios** (`data/webhook_events.json`): valid sales inquiry (`201`), valid HTTP 422 bug ticket (`201`), duplicate replay (`200`), missing required fields (`422`), malformed email (`422`), invalid API key (`401`), and simulated downstream CRM timeout (`504`).

---

## Importing the `n8n` Workflows

1. Open **n8n** → **Workflows** → **Import from File**.
2. Import:
   - `workflows/marketing_reporting_pipeline.json` (11 nodes)
   - `workflows/webhook_intake_with_retry.json` (9 nodes)
3. Set `OPS_HUB_BASE_URL` (e.g., `http://host.docker.internal:8000` if n8n runs in Docker) and `OPS_WEBHOOK_API_KEY` (`demo-key-valid` by default).

---

## Running Tests

```bash
# Runs core logic, SQL views, webhook retry queue, and live stdlib HTTP server tests
python3 -m unittest discover -s tests -p "test_core_and_api.py" -v

# Optional FastAPI route test (after pip install -r requirements.txt)
pytest tests/test_fastapi.py -v
```

---

## Project Layout

```
ai-marketing-ops-hub/
├── app/
│   ├── core.py                 # Shared SQLite, validation, triage, brief & retry engine
│   ├── main.py                 # FastAPI app + OpenAPI docs
│   └── demo_server.py          # Zero-dependency stdlib server using app/core.py
├── data/
│   ├── crm_leads.csv           # 24 synthetic leads (1 missing region, 1 duplicate)
│   ├── ad_spend.json           # 4 weeks x 3 paid channels (W52 Meta anomaly)
│   ├── web_analytics.json      # 4 weeks x 4 channels including organic
│   └── webhook_events.json     # 7 test webhook payloads (201/200/401/422/504)
├── docs/RUNBOOK.md             # Retry matrix, What/Where/When alerts, HTTP 422 playbook
├── sql/validate_and_aggregate.sql
├── static/index.html           # Internal ops & failed-run retry web dashboard
├── tests/
│   ├── test_core_and_api.py    # Unittest suite (core + live HTTP server)
│   └── test_fastapi.py         # Pytest suite for FastAPI routes
├── workflows/
│   ├── marketing_reporting_pipeline.json
│   └── webhook_intake_with_retry.json
├── .env.example
└── requirements.txt
```

## Notes
- All metrics in `data/` are synthetic sample records for demonstration.
- Time-saved KPIs in the dashboard (`3.0h` manual vs. `10m` automated per weekly cycle) are **configurable benchmarks** set via `OPS_MANUAL_REPORT_HOURS` and `OPS_AUTO_REPORT_MINUTES` in `.env.example`.
