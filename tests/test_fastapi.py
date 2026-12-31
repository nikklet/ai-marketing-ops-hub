"""Optional FastAPI route tests (run after installing requirements.txt: pytest tests/test_fastapi.py)."""

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


def test_fastapi_routes_end_to_end() -> None:
    app = create_app(db_path=":memory:", seed_demo_runs=True)
    client = TestClient(app)

    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200

    overview = client.get("/api/overview")
    assert overview.status_code == 200
    assert overview.json()["kpis"]["active_anomalies"] == 1

    bad_key = client.post(
        "/api/webhooks/lead",
        json={"idempotency_key": "fa-401", "email": "x@y.com", "source": "hubspot_form"},
        headers={"X-API-Key": "wrong"},
    )
    assert bad_key.status_code == 401

    bad_email = client.post(
        "/api/webhooks/lead",
        json={"idempotency_key": "fa-422", "email": "bad-email", "source": "hubspot_form"},
        headers={"X-API-Key": "demo-key-valid"},
    )
    assert bad_email.status_code == 422
    run_id = bad_email.json()["run_id"]

    retried = client.post(
        f"/api/runs/{run_id}/retry",
        json={"payload": {"idempotency_key": "fa-422", "email": "good@y.com", "source": "hubspot_form", "region": "EMEA"}},
    )
    assert retried.status_code == 201
    assert retried.json()["status"] == "retried_accepted"
