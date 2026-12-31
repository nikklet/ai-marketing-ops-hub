"""Zero-dependency local HTTP server for AI Marketing Ops Hub.

Runs with Python standard library only (Python 3.9+):
    python3 -m app.demo_server

Shares the exact same OpsHubService business logic as FastAPI (app/main.py).
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from app.core import OpsHubService

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def make_handler(service: OpsHubService) -> Any:
    class OpsHubHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, path: Path) -> None:
            raw = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Optional[Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length == 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            try:
                return json.loads(raw)
            except ValueError:
                return None

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.getenv("OPS_QUIET_LOGS") == "1":
                return
            super().log_message(format, *args)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_html(STATIC_DIR / "index.html")
                return
            if path == "/health":
                self._send_json(200, {"status": "ok"})
                return
            if path == "/api/overview":
                self._send_json(200, service.get_dashboard_overview())
                return
            if path == "/api/sources/crm":
                self._send_json(200, service.get_source_crm())
                return
            if path == "/api/sources/ad-spend":
                self._send_json(200, service.get_source_ad_spend())
                return
            if path == "/api/sources/web-analytics":
                self._send_json(200, service.get_source_web_analytics())
                return
            if path == "/api/reports/latest":
                week = (qs.get("week") or ["2026-W52"])[0]
                self._send_json(200, service.generate_report(week=week, include_ai_brief=True))
                return
            if path == "/api/runs":
                status_raw = (qs.get("status") or [None])[0]
                status_filter = None
                if status_raw:
                    try:
                        status_filter = int(status_raw)
                    except ValueError:
                        self._send_json(422, {"error": "status must be an integer"})
                        return
                self._send_json(200, service.list_runs(status=status_filter))
                return
            if path.startswith("/api/runs/"):
                run_id = path.removeprefix("/api/runs/").strip("/")
                run = service.get_run(run_id)
                if not run:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, run)
                return

            self._send_json(404, {"error": "not_found", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/reports/generate":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    self._send_json(422, {"error": "invalid_json"})
                    return
                week = str(body.get("week") or "2026-W52")
                include_brief = bool(body.get("include_ai_brief", True))
                self._send_json(200, service.generate_report(week=week, include_ai_brief=include_brief))
                return

            if path == "/api/webhooks/lead":
                payload = self._read_json_body()
                api_key = self.headers.get("X-API-Key")
                sim_err = (qs.get("simulate_upstream_error") or ["false"])[0].lower() in ("1", "true", "yes")
                code, result = service.ingest_webhook(
                    payload=payload,
                    api_key=api_key,
                    simulate_upstream_error=sim_err,
                )
                self._send_json(code, result)
                return

            if path.startswith("/api/runs/") and path.endswith("/retry"):
                run_id = path.removeprefix("/api/runs/").removesuffix("/retry").strip("/")
                body = self._read_json_body()
                if not isinstance(body, dict):
                    body = {}
                patched = body.get("payload")
                key_override = body.get("api_key_override")
                code, result = service.retry_run(
                    run_id=run_id,
                    patched_payload=patched if isinstance(patched, dict) else None,
                    api_key_override=str(key_override) if key_override is not None else None,
                )
                self._send_json(code, result)
                return

            self._send_json(404, {"error": "not_found", "path": path})

    return OpsHubHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Optional[str] = None,
    seed_demo_runs: bool = True,
) -> ThreadingHTTPServer:
    service = OpsHubService(db_path=db_path, seed_demo_runs=seed_demo_runs)
    server = ThreadingHTTPServer((host, port), make_handler(service))
    server.service = service  # type: ignore[attr-defined]
    return server


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    server = create_server(host=host, port=port)
    print(f"AI Marketing Ops Hub running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()
        server.service.close()  # type: ignore[attr-defined]


if __name__ == "__main__":
    main()
