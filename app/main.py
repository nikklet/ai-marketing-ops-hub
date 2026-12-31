"""FastAPI entry point for AI Marketing Ops Hub.

Install requirements.txt and run with:
    uvicorn app.main:app --reload --port 8000

Interactive OpenAPI docs are served at /docs and the internal ops dashboard at /.
"""

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.core import OpsHubService

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class ReportRequest(BaseModel):
    week: str = Field(default="2026-W52", examples=["2026-W52"])
    include_ai_brief: bool = Field(default=True)


class RetryRequest(BaseModel):
    payload: Optional[Dict[str, Any]] = None
    api_key_override: Optional[str] = None


def create_app(db_path: Optional[str] = None, seed_demo_runs: bool = True) -> FastAPI:
    app = FastAPI(
        title="AI Marketing Ops Hub",
        description=(
            "Multi-system marketing reporting, SQL data-quality validation, "
            "authenticated webhook intake (HTTP 422/401/504 handling), AI triage, "
            "and an internal failed-run retry dashboard."
        ),
        version="1.0.0",
    )
    service = OpsHubService(db_path=db_path, seed_demo_runs=seed_demo_runs)
    app.state.service = service

    @app.get("/health")
    def health() -> Dict[str, str]:
        return {"status": "ok"}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/overview")
    def overview() -> Dict[str, Any]:
        return service.get_dashboard_overview()

    @app.get("/api/sources/crm")
    def source_crm() -> Any:
        return service.get_source_crm()

    @app.get("/api/sources/ad-spend")
    def source_ad_spend() -> Any:
        return service.get_source_ad_spend()

    @app.get("/api/sources/web-analytics")
    def source_web_analytics() -> Any:
        return service.get_source_web_analytics()

    @app.get("/api/reports/latest")
    def latest_report(week: str = Query(default="2026-W52")) -> Dict[str, Any]:
        return service.generate_report(week=week, include_ai_brief=True)

    @app.post("/api/reports/generate")
    def generate_report(body: ReportRequest) -> Dict[str, Any]:
        return service.generate_report(week=body.week, include_ai_brief=body.include_ai_brief)

    @app.post("/api/webhooks/lead")
    async def ingest_webhook(
        request: Request,
        x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
        simulate_upstream_error: bool = Query(default=False),
    ) -> JSONResponse:
        # Parse raw JSON so malformed payloads are still logged in the retry queue as HTTP 422
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        code, result = service.ingest_webhook(
            payload=payload,
            api_key=x_api_key,
            simulate_upstream_error=simulate_upstream_error,
        )
        return JSONResponse(status_code=code, content=result)

    @app.get("/api/runs")
    def list_runs(status: Optional[int] = Query(default=None)) -> Any:
        return service.list_runs(status=status)

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> JSONResponse:
        run = service.get_run(run_id)
        if not run:
            return JSONResponse(status_code=404, content={"error": "not_found"})
        return JSONResponse(status_code=200, content=run)

    @app.post("/api/runs/{run_id}/retry")
    def retry_run(run_id: str, body: RetryRequest = Body(default=RetryRequest())) -> JSONResponse:
        code, result = service.retry_run(
            run_id=run_id,
            patched_payload=body.payload,
            api_key_override=body.api_key_override,
        )
        return JSONResponse(status_code=code, content=result)

    return app


app = create_app()
