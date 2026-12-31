# Operations & Troubleshooting Runbook

**Owner:** Onwukwe Tochukwu Chimere
**Applies to:** `marketing_reporting_pipeline.json` & `webhook_intake_with_retry.json`

---

## 1. Alerting Format (What / Where / When Standard)

Every automated Slack alert sent to `#ops-alerts` uses a consistent 3-part format so on-call triage stays fast:

```
[<SEVERITY>] What: <exact error & status code> | Where: <workflow> -> <node> | When: <ISO-8601 timestamp>
```

| Severity | Trigger Condition | Action SLA |
|---|---|---|
| `CRITICAL` | Reporting workflow fails after all retries or > 10% CRM sync failure | Investigate within 30 min |
| `WARNING` | Data-quality audit flags missing region, duplicate email, or anomaly spike | Review before executive send |
| `INFO` | Single client-side HTTP 422 rejected & logged cleanly | Batch-fix upstream form schema weekly |

---

## 2. Standard Retry & Timeout Policy

| Integration Step | Timeout | Max Tries | Backoff | Retryable Statuses |
|---|---|---|---|---|
| Source API GET (CRM / Ads / Analytics) | `10s` | `3` | `2s` exponential | `429`, `500`, `502`, `503`, `504` |
| Reporting Aggregation POST | `15s` | `2` | `1.5s` | `502`, `503`, `504` |
| Webhook Downstream CRM Upsert | `10s` | `3` | `1.5s` | `429`, `502`, `503`, `504` |
| Auth / Schema Failures | — | **0 (never retry)** | — | `400`, `401`, `403`, `422` |

---

## 3. HTTP 422 Diagnostic & Resolution Playbook

A recurring **HTTP 422 (Unprocessable Entity)** means the request authenticated fine and reached the server, but **the payload failed schema validation** (missing field, wrong type, or malformed format). Never blindly retry 422 errors — fix the payload contract.

1. **Isolate the failing field:** Read the structured `details[]` array in the Ops Hub failed-run log (e.g., `[{"field": "email", "reason": "invalid_email_format"}]`).
2. **Diff expected vs. received JSON:** Compare the upstream webhook body against the required contract (`idempotency_key`, valid `email`, non-empty `source`).
3. **Check upstream form/CRM mapping:** Most recurring 422s come from renamed form fields, optional inputs sent as empty strings `""` instead of omitted/`null`, or unnormalized phone/email strings.
4. **Add defensive normalization + unit test:** Trim whitespace, coerce blank optional fields cleanly, add a regression test payload to `data/webhook_events.json`, and replay the fixed event from the Ops Hub Retry Queue.

---

## 4. Weekly Reporting Pre-Send Checklist

- [ ] Verify `v_data_quality_audit` returns `0` `ERROR` rows (or document overrides).
- [ ] Confirm regional totals in `v_regional_reconciliation` tie out to deduplicated CRM counts.
- [ ] Check `v_anomalies` for any CPA > 2x baseline or bounce rate >= 70% (e.g., `2026-W52` `meta_ads` spike).
- [ ] Verify Slack `#marketing-leadership` received the structured brief with concrete recommended actions.
