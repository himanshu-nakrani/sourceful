"""Critical API, middleware, feedback, and enqueue concurrency contracts."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel

import backend.database as database_module
import backend.middleware as middleware_module
from backend.database import close_db, execute, fetch_all, fetch_one
from backend.main import (
    global_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)
from backend.middleware import RateLimitMiddleware, RequestIdMiddleware
from backend.services import jobs as jobs_service
from backend.tests.critical_helpers import (
    EMBEDDING_MODEL,
    anonymous_owner,
    run,
    seed_document,
    session_headers,
)


class _ValidationPayload(BaseModel):
    value: int


@pytest.fixture
def error_client():
    """Exercise the production handlers without production global middleware."""
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, global_exception_handler)

    @app.post("/validate")
    async def validate(body: _ValidationPayload):
        return {"value": body.value}

    @app.get("/errors/{status_code}")
    async def raise_error(status_code: int):
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": f"Error {status_code}.",
                "code": f"ERROR_{status_code}",
                "details": {"status": status_code},
            },
            headers={"Retry-After": "7"} if status_code == 429 else None,
        )

    @app.get("/explode")
    async def explode():
        raise RuntimeError("internal-error-sentinel")

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.contract
@pytest.mark.parametrize(
    "status_code",
    [
        pytest.param(400, marks=pytest.mark.p1),
        pytest.param(401, marks=pytest.mark.p0),
        pytest.param(403, marks=pytest.mark.p0),
        pytest.param(404, marks=pytest.mark.p1),
        pytest.param(413, marks=pytest.mark.p0),
        pytest.param(429, marks=pytest.mark.p0),
    ],
)
def test_http_errors_use_canonical_envelope_and_request_id(error_client, status_code):
    response = error_client.get(
        f"/errors/{status_code}", headers={"X-Request-ID": "req-canonical"}
    )

    assert response.status_code == status_code
    assert response.headers["X-Request-ID"] == "req-canonical"
    assert response.json() == {
        "error": f"Error {status_code}.",
        "code": f"ERROR_{status_code}",
        "request_id": "req-canonical",
        "details": {"status": status_code},
    }
    if status_code == 429:
        assert response.headers["Retry-After"] == "7"


@pytest.mark.contract
@pytest.mark.p1
def test_request_validation_uses_canonical_envelope(error_client):
    response = error_client.post(
        "/validate",
        json={"value": "not-an-integer"},
        headers={"X-Request-ID": "req-validation"},
    )

    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "req-validation"
    payload = response.json()
    assert payload["error"] == "Request validation failed."
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["request_id"] == "req-validation"
    assert payload["details"][0]["loc"] == ["body", "value"]


@pytest.mark.contract
@pytest.mark.p1
def test_malformed_json_uses_validation_envelope_and_request_id(error_client):
    response = error_client.post(
        "/validate",
        content='{"value":',
        headers={"Content-Type": "application/json", "X-Request-ID": "req-malformed"},
    )

    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "req-malformed"
    payload = response.json()
    assert payload["error"] == "Request validation failed."
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["request_id"] == "req-malformed"
    assert payload["details"][0]["type"] == "json_invalid"


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-023: unhandled exceptions bypass RequestIdMiddleware response post-processing", strict=True)
def test_unhandled_error_is_generic_and_preserves_request_id(error_client):
    response = error_client.get("/explode", headers={"X-Request-ID": "req-500"})

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "req-500"
    assert response.json() == {
        "error": "Internal server error.",
        "code": "INTERNAL_ERROR",
        "request_id": "req-500",
    }
    assert "internal-error-sentinel" not in response.text


@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-023: router-generated 404s bypass the canonical HTTP exception envelope", strict=True)
def test_generated_request_id_is_returned_on_canonical_404(error_client):
    response = error_client.get("/does-not-exist")

    assert response.status_code == 404
    payload = response.json()
    assert payload["error"] == "Not Found"
    assert payload["code"] == "HTTP_ERROR"
    assert payload["request_id"]
    assert response.headers["X-Request-ID"] == payload["request_id"]


def _chat_body(**overrides):
    body = {
        "provider": "openai",
        "model": "test-chat-model",
        "document_id": "missing-document",
        "question": "Where is the answer?",
    }
    body.update(overrides)
    return body


def _chat_headers(request_id: str) -> dict[str, str]:
    return {
        **session_headers("api-critical-chat"),
        "X-Request-ID": request_id,
    }


@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("top_k", 1),
        ("top_k", 20),
        ("similarity_threshold", 0.0),
        ("similarity_threshold", 1.0),
    ],
)
def test_chat_accepts_retrieval_boundaries(client, field, value):
    response = client.post(
        "/api/chat",
        json=_chat_body(**{field: value}),
        headers=_chat_headers("req-chat-valid"),
    )

    # Reaching document lookup proves the request schema accepted the boundary.
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"


@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("top_k", 0),
        ("top_k", 21),
        ("top_k", -1),
        ("similarity_threshold", -0.01),
        ("similarity_threshold", 1.01),
        ("mode", "summarize"),
    ],
)
def test_chat_rejects_invalid_retrieval_boundaries(client, field, value):
    response = client.post(
        "/api/chat",
        json=_chat_body(**{field: value}),
        headers=_chat_headers("req-chat-invalid"),
    )

    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "req-chat-invalid"
    payload = response.json()
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["request_id"] == "req-chat-invalid"


def _rate_limited_app(rpm: int) -> FastAPI:
    """Build an isolated app; never mutate production settings or middleware."""
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, rpm=rpm)
    app.add_middleware(RequestIdMiddleware)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        return {"status": "ready"}

    @app.get("/metrics")
    async def metrics():
        return {"metrics": "ok"}

    @app.get("/limited")
    async def limited():
        return {"status": "ok"}

    return app


@pytest.fixture
def frozen_clock(monkeypatch):
    current = [120.0]
    monkeypatch.setattr(
        middleware_module, "time", SimpleNamespace(time=lambda: current[0])
    )
    return current


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_rate_limit_allows_exact_rpm_then_returns_canonical_429(frozen_clock):
    app = _rate_limited_app(rpm=2)
    with TestClient(app, client=("192.0.2.10", 50000)) as client:
        first = client.get("/limited", headers={"X-Request-ID": "rate-1"})
        second = client.get("/limited", headers={"X-Request-ID": "rate-2"})
        blocked = client.get("/limited", headers={"X-Request-ID": "rate-3"})

    assert [first.status_code, second.status_code, blocked.status_code] == [200, 200, 429]
    assert blocked.headers["Retry-After"] == "60"
    assert blocked.headers["X-Request-ID"] == "rate-3"
    assert blocked.json() == {
        "error": "Rate limit exceeded. Try again later.",
        "code": "RATE_LIMIT_EXCEEDED",
        "request_id": "rate-3",
    }


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_rate_limit_exempts_health_ready_and_metrics(frozen_clock):
    app = _rate_limited_app(rpm=1)
    with TestClient(app, client=("192.0.2.11", 50000)) as client:
        for path in ("/health", "/ready", "/metrics"):
            for _ in range(2):
                assert client.get(path).status_code == 200
        assert client.get("/limited").status_code == 200
        assert client.get("/limited").status_code == 429


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_rate_limit_buckets_by_ip_not_authorization_header(frozen_clock):
    async def scenario():
        app = _rate_limited_app(rpm=1)
        transport_a = httpx.ASGITransport(
            app=app, client=("192.0.2.20", 50000)
        )
        transport_b = httpx.ASGITransport(
            app=app, client=("192.0.2.21", 50000)
        )
        async with httpx.AsyncClient(
            transport=transport_a, base_url="http://testserver"
        ) as client_a, httpx.AsyncClient(
            transport=transport_b, base_url="http://testserver"
        ) as client_b:
            first_a = await client_a.get(
                "/limited", headers={"Authorization": "Bearer first"}
            )
            second_a = await client_a.get(
                "/limited", headers={"Authorization": "Bearer second"}
            )
            first_b = await client_b.get(
                "/limited", headers={"Authorization": "Bearer first"}
            )
        return [first_a.status_code, second_a.status_code, first_b.status_code]

    assert run(scenario()) == [200, 429, 200]


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
def test_rate_limit_rolls_over_at_fixed_window_boundary(frozen_clock):
    frozen_clock[0] = 59.0
    app = _rate_limited_app(rpm=1)
    with TestClient(app, client=("192.0.2.12", 50000)) as client:
        assert client.get("/limited").status_code == 200
        assert client.get("/limited").status_code == 429
        frozen_clock[0] = 60.0
        assert client.get("/limited").status_code == 200
        assert client.get("/limited").status_code == 429


@pytest.mark.integration
@pytest.mark.p0
def test_concurrent_rate_limit_increments_are_atomic(frozen_clock):
    request_total = 12

    async def scenario():
        app = _rate_limited_app(rpm=request_total)
        transport = httpx.ASGITransport(
            app=app, client=("192.0.2.30", 50000)
        )
        barrier = asyncio.Barrier(request_total)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:

            async def hit(index: int):
                await barrier.wait()
                return await client.get(
                    "/limited", headers={"X-Request-ID": f"atomic-{index}"}
                )

            responses = await asyncio.gather(
                *(hit(index) for index in range(request_total))
            )
            row = await fetch_one(
                """
                SELECT request_count FROM rate_limit_windows
                WHERE bucket_id = ? AND window_start = ?
                """,
                ("192.0.2.30", int(frozen_clock[0] // 60)),
            )
        return [response.status_code for response in responses], row

    statuses, row = run(scenario())
    assert statuses == [200] * request_total
    assert row == {"request_count": request_total}


_FEEDBACK_SESSION = "api-critical-feedback"
_FEEDBACK_HEADERS = {"X-Client-Session": _FEEDBACK_SESSION}


@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.parametrize("limit", [0, -1, 201])
def test_feedback_summary_rejects_out_of_range_limit(client, limit):
    response = client.get(
        "/api/feedback/summary",
        params={"limit": limit},
        headers={**_FEEDBACK_HEADERS, "X-Request-ID": "req-feedback-limit"},
    )

    assert response.status_code == 422
    payload = response.json()
    assert payload["code"] == "VALIDATION_ERROR"
    assert payload["request_id"] == "req-feedback-limit"


@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.parametrize("limit", [1, 200])
def test_feedback_summary_accepts_limit_bounds(client, limit):
    response = client.get(
        "/api/feedback/summary",
        params={"limit": limit},
        headers=_FEEDBACK_HEADERS,
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"total": 0, "up": 0, "down": 0, "recent": []}


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-014: feedback up/down aggregates are computed only from the limited rows", strict=True)
def test_feedback_aggregates_are_global_while_recent_is_truncated(client):
    async def seed():
        owner_id = anonymous_owner(_FEEDBACK_SESSION)
        await seed_document(
            owner_id=owner_id,
            document_id="feedback-document",
            checksum="feedback-checksum",
            with_source=False,
        )
        await execute(
            """
            INSERT INTO conversations (id, owner_id, document_id, title)
            VALUES (?, ?, ?, ?)
            """,
            (
                "feedback-conversation",
                owner_id,
                "feedback-document",
                "Feedback aggregates",
            ),
        )
        rows = [
            ("feedback-old-up", "message-old-up", 1, "2026-01-01T00:00:00+00:00"),
            ("feedback-middle-up", "message-middle-up", 1, "2026-01-01T00:00:01+00:00"),
            ("feedback-new-down", "message-new-down", -1, "2026-01-01T00:00:02+00:00"),
        ]
        for feedback_id, message_id, rating, created_at in rows:
            await execute(
                """
                INSERT INTO messages (id, owner_id, conversation_id, role, content)
                VALUES (?, ?, ?, 'assistant', ?)
                """,
                (message_id, owner_id, "feedback-conversation", "seeded answer"),
            )
            await execute(
                """
                INSERT INTO feedback
                    (id, owner_id, conversation_id, message_id, rating, comment, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    feedback_id,
                    owner_id,
                    "feedback-conversation",
                    message_id,
                    rating,
                    created_at,
                ),
            )

    run(seed())
    response = client.get(
        "/api/feedback/summary",
        params={"limit": 1},
        headers=_FEEDBACK_HEADERS,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 3
    assert payload["up"] == 2
    assert payload["down"] == 1
    assert payload["up"] + payload["down"] == payload["total"]
    assert [row["id"] for row in payload["recent"]] == ["feedback-new-down"]


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-012: concurrent first-time dedup losers receive a unique-key exception", strict=True)
def test_concurrent_first_time_duplicate_enqueue_has_one_document_and_job(monkeypatch):
    owner_id = "anon:api-critical-duplicate-race"
    checksum = "a" * 64
    real_fetch_one = jobs_service.fetch_one

    async def run_scenario():
        barrier = asyncio.Barrier(2)

        async def controlled_fetch_one(query, params=()):
            row = await real_fetch_one(query, params)
            if "FROM documents" in query and "AND checksum = ?" in query:
                # Both callers must observe the same first-time empty lookup.
                await barrier.wait()
            return row

        monkeypatch.setattr(jobs_service, "fetch_one", controlled_fetch_one)

        async def enqueue():
            return await jobs_service.enqueue_ingest_job(
                owner_id=owner_id,
                provider="openai",
                embedding_model=EMBEDDING_MODEL,
                provider_api_key="test-provider-key",
                filename="race.txt",
                mime_type="text/plain",
                checksum=checksum,
                raw=b"identical bytes",
            )

        results = await asyncio.gather(enqueue(), enqueue(), return_exceptions=True)
        documents = await fetch_all(
            "SELECT id FROM documents WHERE owner_id = ? AND checksum = ?",
            (owner_id, checksum),
        )
        document_jobs = await fetch_all(
            "SELECT id FROM document_jobs WHERE owner_id = ?", (owner_id,)
        )
        return results, documents, document_jobs

    async def scenario():
        try:
            return await run_scenario()
        finally:
            await close_db()

    # The shared runner also isolates the production loop-affine init lock.
    results, documents, document_jobs = run(scenario())
    errors = [result for result in results if isinstance(result, BaseException)]
    assert not errors, f"concurrent enqueue failed: {errors!r}"
    assert len(documents) == 1
    assert len(document_jobs) == 1
    assert len(results) == 2
    assert {result[0]["id"] for result in results} == {documents[0]["id"]}
    assert sorted(result[2] for result in results) == [False, True]


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-024: database init lock remains bound to a closed event loop", strict=True)
def test_init_lock_does_not_leak_across_event_loops():
    async def contend_and_close():
        database_module._init_lock = asyncio.Lock()
        await database_module.init_db()
        lock = database_module._init_lock
        await lock.acquire()
        started = asyncio.Event()

        async def waiter():
            started.set()
            await lock.acquire()

        task = asyncio.create_task(waiter())
        await started.wait()
        lock.release()
        await task
        await close_db()

    async def concurrent_reads():
        return await asyncio.gather(
            database_module.fetch_one("SELECT 1 AS ok"),
            database_module.fetch_one("SELECT 1 AS ok"),
            return_exceptions=True,
        )

    try:
        asyncio.run(contend_and_close())
        results = asyncio.run(concurrent_reads())
        errors = [result for result in results if isinstance(result, BaseException)]
        assert not errors, f"cross-loop init failed: {errors!r}"
    finally:
        # Keep this reproduction from contaminating subsequent tests.
        database_module._init_lock = asyncio.Lock()
