"""Integration tests for query logging middleware.

Verifies that API route calls produce query_logs entries via the
QueryLoggingMiddleware + QueryLogger pipeline.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app import app
from routes import leaderboard as leaderboard_routes
from services.query_logger import query_logger


# ── Helper: capture logger output ────────────────────────────────


class CaptureSupabase:
    """Mock Supabase client that captures inserts."""

    def __init__(self) -> None:
        self.rows: List[Dict[str, Any]] = []

    def table(self, name: str) -> "CaptureSupabase":
        return self

    def insert(self, rows: List[Dict[str, Any]]) -> "CaptureSupabase":
        self.rows.extend(rows)
        return self

    async def execute(self) -> None:
        pass


@pytest.fixture
def capture_client(monkeypatch):
    """Patch the global query_logger with a capturing Supabase mock."""
    capture = CaptureSupabase()
    query_logger.reset()
    query_logger._supabase = capture

    async def fake_supabase_fetch(path: str):
        stripe_service = {
            "slug": "stripe",
            "name": "Stripe",
            "category": "payments",
            "description": "Payments API",
            "official_docs": "https://docs.stripe.com",
        }
        stripe_score = {
            "service_slug": "stripe",
            "aggregate_recommendation_score": 8.9,
            "execution_score": 9.1,
            "access_readiness_score": 8.4,
            "tier": "L4",
            "tier_label": "Agent Native",
            "confidence": 0.98,
            "probe_metadata": {"freshness": "12 minutes ago"},
            "calculated_at": "2026-03-13T00:00:00Z",
        }

        if path.startswith("services?or=("):
            return [stripe_service]
        if "stripe" in path and path.startswith("scores?service_slug="):
            return [stripe_score]
        if path.startswith("services?category=eq.payments&select=slug,name"):
            return [{"slug": "stripe", "name": "Stripe"}]
        if path == "services?select=category":
            return [{"category": "payments"}, {"category": "auth"}]
        if "stripe" in path and path.startswith("services?slug="):
            if "official_docs" in path:
                return [
                    {
                        "slug": "stripe",
                        "official_docs": stripe_service["official_docs"],
                    }
                ]
            if "description" in path:
                return [
                    {
                        "slug": "stripe",
                        "name": "Stripe",
                        "category": "payments",
                        "description": "Payments API",
                    }
                ]
            return [{"slug": "stripe", "name": "Stripe", "category": "payments"}]
        if "stripe" in path and path.startswith("failure_modes?service_slug="):
            return []
        return []

    monkeypatch.setattr("routes.search.supabase_fetch", fake_supabase_fetch)
    monkeypatch.setattr("routes.leaderboard.supabase_fetch", fake_supabase_fetch)
    monkeypatch.setattr("routes.services.supabase_fetch", fake_supabase_fetch)

    client = TestClient(app)
    yield client, capture

    # Cleanup
    query_logger.reset()


def _flush_sync() -> None:
    """Synchronously flush the query logger."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as pool:
                pool.submit(lambda: asyncio.run(query_logger.flush())).result()
        else:
            loop.run_until_complete(query_logger.flush())
    except RuntimeError:
        asyncio.run(query_logger.flush())


# ── Test: Search route logs queries ──────────────────────────────


def test_search_route_logs_query(capture_client: tuple) -> None:
    """GET /v1/search?q=stripe should produce a query_logs entry."""
    client, capture = capture_client

    response = client.get("/v1/search?q=stripe")
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1, f"Expected at least 1 log entry, got {len(capture.rows)}"

    entry = capture.rows[0]
    assert entry["source"] == "web"
    assert entry["query_type"] == "search"
    assert entry["query_text"] == "stripe"
    assert entry["query_params"]["query"] == "stripe"
    assert entry["result_status"] == "success"
    assert isinstance(entry["latency_ms"], int)
    assert entry["latency_ms"] >= 0


# ── Test: Leaderboard route logs queries ─────────────────────────


def test_leaderboard_route_logs_query(capture_client: tuple) -> None:
    """GET /v1/leaderboard/payments should log a list_by_category query."""
    client, capture = capture_client

    response = client.get("/v1/leaderboard/payments")
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1

    entry = capture.rows[0]
    assert entry["source"] == "web"
    assert entry["query_type"] == "list_by_category"
    assert entry["query_text"] == "payments"
    assert entry["query_params"]["category"] == "payments"


# ── Test: Service detail route logs queries ──────────────────────


def test_service_route_logs_query(capture_client: tuple) -> None:
    """GET /v1/services/stripe should log a score_lookup query."""
    client, capture = capture_client

    response = client.get("/v1/services/stripe")
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1

    entry = capture.rows[0]
    assert entry["source"] == "web"
    assert entry["query_type"] == "score_lookup"
    assert entry["query_text"] == "stripe"
    assert entry["query_params"]["slug"] == "stripe"


# ── Test: Non-instrumented routes are NOT logged ─────────────────


def test_healthz_not_logged(capture_client: tuple) -> None:
    """GET /healthz should NOT produce a query_logs entry."""
    client, capture = capture_client

    response = client.get("/healthz")
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) == 0


# ── Test: Agent ID extraction from User-Agent header ─────────────


def test_agent_id_extracted_from_user_agent(capture_client: tuple) -> None:
    """Requests with Claude in User-Agent should populate agent_id."""
    client, capture = capture_client

    response = client.get(
        "/v1/search?q=test",
        headers={"User-Agent": "Claude-Web/1.0 (rhumb-discovery)"},
    )
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["agent_id"] == "claude"


def test_no_agent_id_for_plain_browser(capture_client: tuple) -> None:
    """Regular browser User-Agent should have agent_id=None."""
    client, capture = capture_client

    response = client.get(
        "/v1/search?q=test",
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    )
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["agent_id"] is None


def test_explicit_client_header_is_logged_as_mcp(capture_client: tuple) -> None:
    """Requests with X-Rhumb-Client=mcp should preserve that source."""
    client, capture = capture_client

    response = client.get(
        "/v1/search?q=test",
        headers={
            "User-Agent": "rhumb-mcp/0.0.1",
            "X-Rhumb-Client": "mcp",
        },
    )
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["source"] == "mcp"


# ── Test: Latency is recorded correctly ──────────────────────────


def test_latency_recorded_correctly(capture_client: tuple) -> None:
    """Latency should be a non-negative integer in milliseconds."""
    client, capture = capture_client

    response = client.get("/v1/search?q=email")
    assert response.status_code == 200

    _flush_sync()

    assert len(capture.rows) >= 1
    latency = capture.rows[0]["latency_ms"]
    assert isinstance(latency, int)
    assert latency >= 0
    assert latency < 5000


# ── Test: Result count is extracted ──────────────────────────────


def test_search_result_count_extracted(capture_client: tuple) -> None:
    """Search results count should be extracted from response body."""
    client, capture = capture_client

    response = client.get("/v1/search?q=stripe")
    assert response.status_code == 200

    resp_data = response.json()
    expected_count = len(resp_data.get("data", {}).get("results", []))

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["result_count"] == expected_count


# ── Test: Not-found and rejected statuses ─────────────────────────


def test_unknown_service_logs_not_found_status(capture_client: tuple) -> None:
    """A lookup for a service that does not exist logs result_status='not_found'."""
    client, capture = capture_client

    response = client.get("/v1/services/nonexistent-service-xyz")
    assert response.status_code == 404

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["result_status"] == "not_found"


def test_leaderboard_unknown_category_logs_error_status(
    capture_client: tuple,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported category is rejected and logged with result_status='error'."""
    client, capture = capture_client

    # Categories come from scored services, so at least one score must exist.
    fixture_fetch = leaderboard_routes.supabase_fetch

    async def fetch_with_scored_service(path: str):
        if path == "scores?select=service_slug":
            return [{"service_slug": "stripe"}]
        return await fixture_fetch(path)

    monkeypatch.setattr(leaderboard_routes, "supabase_fetch", fetch_with_scored_service)

    response = client.get("/v1/leaderboard/nonexistent-category-xyz")
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid 'category' filter."

    _flush_sync()

    assert len(capture.rows) >= 1
    assert capture.rows[0]["result_status"] == "error"
