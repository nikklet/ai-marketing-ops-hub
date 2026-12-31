"""End-to-end tests covering OpsHubService and the live stdlib HTTP server."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from app.core import OpsHubService
from app.demo_server import create_server


class TestOpsHubCore(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = OpsHubService(db_path=":memory:", seed_demo_runs=False)

    def tearDown(self) -> None:
        self.svc.close()

    def test_reporting_reconciliation_and_anomaly(self) -> None:
        report = self.svc.generate_report(week="2026-W52", include_ai_brief=True)
        self.assertEqual(len(report["weekly_report"]), 16)
        self.assertEqual(report["quality_summary"]["error_count"], 1)
        self.assertEqual(report["quality_summary"]["warning_count"], 2)
        self.assertEqual(len(report["anomalies"]), 1)
        self.assertEqual(report["anomalies"][0]["channel"], "meta_ads")
        self.assertEqual(report["anomalies"][0]["week"], "2026-W52")
        self.assertGreater(report["anomalies"][0]["cpa_multiple"], 5.0)
        self.assertIn("meta_ads", report["ai_brief"])
        self.assertEqual(report["brief_mode"], "demo_rule_engine")

        clean_total = sum(r["total_clean_leads"] for r in report["regional_reconciliation"])
        self.assertEqual(clean_total, 22)

    def test_all_sample_webhook_scenarios(self) -> None:
        events = self.svc.list_sample_webhook_events()
        self.assertEqual(len(events), 7)
        for ev in events:
            code, res = self.svc.ingest_webhook(
                payload=ev["payload"],
                api_key=ev["api_key_header"],
                simulate_upstream_error=bool(ev.get("simulate_upstream_error", False)),
            )
            self.assertEqual(code, ev["expected_http_status"], f"Scenario {ev['scenario']} failed: {res}")

    def test_fix_and_retry_422_and_504_runs(self) -> None:
        code_422, res_422 = self.svc.ingest_webhook(
            payload={"idempotency_key": "evt-fix-1", "company": "Broken Co", "channel": "meta_ads"},
            api_key="demo-key-valid",
        )
        self.assertEqual(code_422, 422)
        self.assertEqual({d["field"] for d in res_422["details"]}, {"email", "source"})
        self.assertIn("[INFO] What:", res_422["slack_alert"])

        code_fix, res_fix = self.svc.retry_run(
            res_422["run_id"],
            patched_payload={
                "idempotency_key": "evt-fix-1",
                "email": "fixed@brokenco.io",
                "source": "hubspot_form",
                "company": "Broken Co",
                "region": "EMEA",
                "channel": "meta_ads",
                "message": "Need help automating CRM pipeline reporting.",
            },
        )
        self.assertEqual(code_fix, 201)
        self.assertEqual(res_fix["status"], "retried_accepted")
        self.assertEqual(res_fix["triage"]["routed_team"], "#revops-sales")
        self.assertEqual(self.svc.get_run(res_422["run_id"])["status_label"], "resolved_by_retry")

        code_504, res_504 = self.svc.ingest_webhook(
            payload={
                "idempotency_key": "evt-timeout-1",
                "email": "retry@example.com",
                "source": "webinar",
                "region": "APAC",
            },
            api_key="demo-key-valid",
            simulate_upstream_error=True,
        )
        self.assertEqual(code_504, 504)
        self.assertTrue(res_504["retryable"])

        code_replay, res_replay = self.svc.retry_run(res_504["run_id"])
        self.assertEqual(code_replay, 201)
        self.assertEqual(res_replay["run"]["attempt_count"], 2)


class TestDemoHttpServer(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:", seed_demo_runs=True)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server.service.close()  # type: ignore[attr-defined]

    def _req(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Any]:
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=req_headers, method=method)
        # Bypass HTTP(S)_PROXY env vars so loopback test calls hit the local server directly
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw) if "application/json" in ctype else raw)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, raw

    def test_dashboard_and_api_endpoints(self) -> None:
        status, html = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("AI Marketing Ops Hub", html)

        status, health = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, overview = self._req("GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(overview["kpis"]["webhook_total_runs"], 7)
        self.assertEqual(overview["kpis"]["active_anomalies"], 1)
        self.assertEqual(len(overview["workflows"]), 2)

        status, res_401 = self._req(
            "POST",
            "/api/webhooks/lead",
            body={"idempotency_key": "http-401", "email": "a@b.com", "source": "hubspot_form"},
            headers={"X-API-Key": "bad-key"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(res_401["error"], "unauthorized")

        status, res_422 = self._req(
            "POST",
            "/api/webhooks/lead",
            body={"idempotency_key": "http-422", "email": "not-an-email", "source": "tally_form"},
            headers={"X-API-Key": "demo-key-valid"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(res_422["details"][0]["reason"], "invalid_email_format")

        status, res_ok = self._req(
            "POST",
            f"/api/runs/{res_422['run_id']}/retry",
            body={
                "payload": {
                    "idempotency_key": "http-422",
                    "email": "valid@b.com",
                    "source": "tally_form",
                    "region": "North America",
                    "message": "Our webhook keeps returning HTTP 422",
                }
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(res_ok["triage"]["category"], "technical_support")

        status, report = self._req("POST", "/api/reports/generate", body={"week": "2026-W52", "include_ai_brief": True})
        self.assertEqual(status, 200)
        self.assertIn("Weekly Marketing Ops Brief", report["ai_brief"])


if __name__ == "__main__":
    unittest.main()
