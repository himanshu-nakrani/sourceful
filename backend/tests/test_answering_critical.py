"""Critical answering, citation, grounding, and streaming contracts."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Request

from backend.database import execute, fetch_one
from backend.models import Citation, RerunMessageRequest
from backend.routers import chat
from backend.routers.deps import RequestContext
from backend.services import grounding, workspace_members
from backend.services.llm import build_rag_prompt
from backend.services.memory import MemoryContext
from backend.services.retrieval_pipeline import RetrievalResult
from backend.services.vectorstore import RetrievedChunk
from backend.tests.critical_helpers import (
    EMBEDDING_MODEL,
    PROVIDER_KEY,
    ChunkSeed,
    anonymous_owner,
    create_workspace,
    parse_sse,
    run,
    seed_document,
    seed_user_session,
    session_headers,
    vector,
)

SESSION = "answering-critical-session"
HEADERS = session_headers(SESSION)
DOCUMENT_ID = "answering-document"
CONVERSATION_ID = "answering-conversation"
QUESTION = "What do the sources say?"


@pytest.fixture(autouse=True)
def _deterministic_answering_settings(monkeypatch):
    """Keep optional provider and retrieval lanes off unless a test enables them."""
    monkeypatch.setattr(chat.settings, "retrieval_agent_enabled", False)
    monkeypatch.setattr(chat.settings, "retrieval_query_transforms_enabled", False)
    monkeypatch.setattr(chat.settings, "retrieval_hybrid_enabled", False)
    monkeypatch.setattr(chat.settings, "retrieval_reranker_enabled", False)
    monkeypatch.setattr(chat.settings, "retrieval_mmr_enabled", False)
    monkeypatch.setattr(chat.settings, "context_compression_mode", "none")
    monkeypatch.setattr(chat.settings, "groundedness_verifier_enabled", False)
    monkeypatch.setattr(chat.settings, "memory_enabled", False)


def _chunk(
    chunk_id: str = "chunk-1",
    *,
    document_id: str = DOCUMENT_ID,
    excerpt: str = "A primary source excerpt.",
    score: float = 0.9,
    page_number: int | None = 1,
    chunk_type: str = "text",
    metadata_json: str | None = None,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=document_id,
        excerpt=excerpt,
        score=score,
        page_number=page_number,
        chunk_type=chunk_type,
        metadata_json=metadata_json,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/chat/stream",
            "raw_path": b"/api/chat/stream",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "state": {"request_id": "answering-critical-request"},
        }
    )


def _context(*, owner_id: str | None = None, user_id: str | None = None) -> RequestContext:
    return RequestContext(
        owner_id=owner_id or anonymous_owner(SESSION),
        request_id="answering-critical-request",
        client_ip="127.0.0.1",
        user_id=user_id,
        role="user" if user_id else "anonymous",
        is_authenticated=user_id is not None,
    )


async def _insert_conversation(
    *,
    conversation_id: str = CONVERSATION_ID,
    document_id: str = DOCUMENT_ID,
    owner_id: str | None = None,
    workspace_id: str | None = None,
    document_ids_json: str | None = None,
) -> None:
    await execute(
        """
        INSERT INTO conversations
            (id, owner_id, document_id, title, document_ids_json, workspace_id)
        VALUES (?, ?, ?, 'Answering critical', ?, ?)
        """,
        (
            conversation_id,
            owner_id or anonymous_owner(SESSION),
            document_id,
            document_ids_json,
            workspace_id,
        ),
    )


async def _seed_direct_document() -> None:
    await seed_document(
        owner_id=anonymous_owner(SESSION),
        document_id=DOCUMENT_ID,
        chunks=[ChunkSeed("Direct source excerpt.", vector(0), page_number=1)],
    )
    await _insert_conversation()


async def _message_count(conversation_id: str | None = None) -> int:
    if conversation_id is None:
        row = await fetch_one("SELECT COUNT(*) AS count FROM messages")
    else:
        row = await fetch_one(
            "SELECT COUNT(*) AS count FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
    return int(row["count"])


async def _direct_stream(*, conversation_id: str = CONVERSATION_ID):
    return await chat._stream_chat_response(
        request=_request(),
        context=_context(),
        provider="openai",
        model="gpt-test",
        document={"id": DOCUMENT_ID, "embedding_model": EMBEDDING_MODEL},
        question=QUESTION,
        conversation_id=conversation_id,
        history=[],
        provider_api_key=PROVIDER_KEY,
        top_k=2,
    )


async def _collect_events(response) -> list[tuple[str, object]]:
    parts: list[bytes] = []
    async for part in response.body_iterator:
        parts.append(part)
    return parse_sse(b"".join(parts))


@contextmanager
def _fake_pre_generation(chunks: list[RetrievedChunk]):
    memory = MemoryContext(
        summary=None,
        recent=[],
        stages={"memory_enabled": False, "memory_recent_turns": 4},
    )
    with (
        patch.object(
            chat,
            "_embed_and_retrieve",
            new=AsyncMock(return_value=(chunks, {"retrieval_path": "pipeline"}, None)),
        ),
        patch.object(
            chat.memory_service,
            "build_context",
            new=AsyncMock(return_value=memory),
        ),
    ):
        yield


def _citation(chunk_id: str = "chunk-1", excerpt: str = "Source excerpt.") -> Citation:
    return Citation(
        chunk_id=chunk_id,
        document_id=DOCUMENT_ID,
        excerpt=excerpt,
        score=0.9,
        page_number=1,
    )


async def _verify_raw(monkeypatch, raw: str) -> dict:
    monkeypatch.setattr(grounding.settings, "groundedness_verifier_enabled", True)
    monkeypatch.setattr(grounding.settings, "groundedness_min_score", 0.7)

    async def fake_call(*_args, **_kwargs):
        return raw

    monkeypatch.setattr(grounding, "_call", fake_call)
    return await grounding.verify_groundedness(
        answer="Claim.",
        sources=[_citation("chunk-1"), _citation("chunk-2")],
        provider="openai",
        api_key=PROVIDER_KEY,
        model="gpt-test",
    )


@pytest.mark.e2e
@pytest.mark.contract
@pytest.mark.p0
def test_two_chunk_citations_survive_chat_conversation_and_export(client):
    first = "Alpha is the first fact."
    second = "Beta is the second fact."

    async def seed():
        return await seed_document(
            owner_id=anonymous_owner(SESSION),
            document_id=DOCUMENT_ID,
            filename="two-facts.txt",
            chunks=[
                ChunkSeed(first, vector(0), page_number=3, chunk_id="chunk-alpha"),
                ChunkSeed(second, vector(1), page_number=7, chunk_id="chunk-beta"),
            ],
        )

    document = run(seed())
    answer = "Alpha [1] and beta [2]."
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(chat, "create_openai_text", new=AsyncMock(return_value=answer)) as llm,
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "document_id": document.document_id,
                "question": QUESTION,
                "top_k": 2,
            },
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["content"] == answer
    assert [source["chunk_id"] for source in payload["sources"]] == [
        "chunk-alpha",
        "chunk-beta",
    ]
    assert [source["page_number"] for source in payload["sources"]] == [3, 7]
    assert [source["excerpt"] for source in payload["sources"]] == [first, second]

    prompt = llm.await_args.args[2]
    evidence = prompt[1]["content"]
    assert f"[1] (page 3)\n{first}" in evidence
    assert f"[2] (page 7)\n{second}" in evidence
    assert evidence.index(first) < evidence.index(second)

    conversation_id = payload["conversation_id"]
    detail = client.get(f"/api/conversations/{conversation_id}", headers=HEADERS)
    assert detail.status_code == 200
    assistant = next(m for m in detail.json()["messages"] if m["role"] == "assistant")
    assert assistant["sources"] == payload["sources"]

    exported = client.get(
        f"/api/conversations/{conversation_id}/export",
        headers=HEADERS,
        params={"format": "json"},
    )
    assert exported.status_code == 200
    exported_assistant = next(
        m for m in exported.json()["messages"] if m["role"] == "assistant"
    )
    assert exported_assistant["sources"] == payload["sources"]

    markdown = client.get(
        f"/api/conversations/{conversation_id}/export", headers=HEADERS
    )
    assert markdown.status_code == 200
    assert f"chunk-alpha page 3: {first}" in markdown.text
    assert f"chunk-beta page 7: {second}" in markdown.text


@pytest.mark.e2e
@pytest.mark.contract
@pytest.mark.p1
def test_workspace_chat_includes_only_relevant_artifact_citations(client):
    primary_text = "Pgvector HNSW excerpt content."
    artifact_text = "For our pgvector workload HNSW outperforms IVFFlat above 100k vectors."
    decoy_text = "Other workspace secret artifact."

    async def seed():
        owner_id = anonymous_owner(SESSION)
        workspace_id = await create_workspace(owner_id, "Artifact chat")
        other_workspace_id = await create_workspace(owner_id, "Other artifact chat")
        document = await seed_document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            document_id="artifact-primary-doc",
            chunks=[ChunkSeed(primary_text, vector(0), chunk_id="artifact-primary-chunk")],
        )
        for workspace, artifact_id, title, content in (
            (workspace_id, "artifact-relevant", "HNSW vs IVFFlat", artifact_text),
            (other_workspace_id, "artifact-decoy", "Other note", decoy_text),
        ):
            await execute(
                """
                INSERT INTO workspace_artifacts
                    (id, workspace_id, artifact_type, title, content)
                VALUES (?, ?, 'saved_answer', ?, ?)
                """,
                (artifact_id, workspace, title, content),
            )
        return workspace_id, document, "artifact-relevant"

    workspace_id, document, artifact_id = run(seed())
    answer = "Use HNSW [1]; the saved note agrees [2]."
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(chat, "create_openai_text", new=AsyncMock(return_value=answer)) as llm,
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "workspace_id": workspace_id,
                "question": "Should we use HNSW or IVFFlat for pgvector?",
            },
        )

    assert response.status_code == 200, response.text
    sources = response.json()["sources"]
    assert [source["chunk_id"] for source in sources] == [
        "artifact-primary-chunk",
        f"artifact:{artifact_id}",
    ]
    assert sources[1]["chunk_type"] == "artifact"
    assert sources[1]["artifact_metadata"]["artifact_id"] == artifact_id
    assert decoy_text not in response.text

    prompt = llm.await_args.args[2]
    assert "Saved knowledge" in prompt[1]["content"]
    assert decoy_text not in prompt[1]["content"]

    detail = client.get(
        f"/api/conversations/{response.json()['conversation_id']}", headers=HEADERS
    )
    assistant = next(m for m in detail.json()["messages"] if m["role"] == "assistant")
    assert assistant["sources"] == sources


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_sources_are_retrieval_context_not_a_parsed_cited_subset(client):
    async def seed():
        return await seed_document(
            owner_id=anonymous_owner(SESSION),
            document_id=DOCUMENT_ID,
            chunks=[
                ChunkSeed("First retrieved fact.", vector(0), chunk_id="chunk-1"),
                ChunkSeed("Second retrieved fact.", vector(1), chunk_id="chunk-2"),
            ],
        )

    document = run(seed())
    retrieval = RetrievalResult(
        chunks=[
            _chunk("chunk-1", excerpt="First retrieved fact."),
            _chunk("chunk-2", excerpt="Second retrieved fact."),
        ],
        stages={},
    )
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(chat, "retrieve", new=AsyncMock(return_value=retrieval)),
        patch.object(
            chat,
            "create_openai_text",
            new=AsyncMock(return_value="Only the second fact [2]."),
        ),
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "document_id": document.document_id,
                "question": QUESTION,
            },
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert [source["chunk_id"] for source in payload["sources"]] == [
        "chunk-1",
        "chunk-2",
    ]
    conversation_id = payload["conversation_id"]
    detail = client.get(f"/api/conversations/{conversation_id}", headers=HEADERS)
    assistant = next(m for m in detail.json()["messages"] if m["role"] == "assistant")
    assert [source["chunk_id"] for source in assistant["sources"]] == [
        "chunk-1",
        "chunk-2",
    ]


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_insufficient_context_returns_no_matching_context_without_generation(client):
    async def seed():
        return await seed_document(
            owner_id=anonymous_owner(SESSION),
            document_id=DOCUMENT_ID,
            chunks=[],
        )

    document = run(seed())
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(chat, "create_openai_text", new=AsyncMock()) as llm,
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "document_id": document.document_id,
                "question": QUESTION,
            },
        )

    assert response.status_code == 400
    assert response.json()["code"] == "NO_MATCHING_CONTEXT"
    llm.assert_not_awaited()
    assert run(_message_count()) == 0


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_default_chat_prompt_and_mocked_answer_support_abstention(client):
    async def seed():
        return await seed_document(
            owner_id=anonymous_owner(SESSION),
            document_id=DOCUMENT_ID,
            chunks=[ChunkSeed("Retrieved but insufficient fact.", vector(0))],
        )

    document = run(seed())
    retrieval = RetrievalResult(chunks=[_chunk()], stages={})
    abstention = "I cannot find it in the document."
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(chat, "retrieve", new=AsyncMock(return_value=retrieval)),
        patch.object(
            chat, "create_openai_text", new=AsyncMock(return_value=abstention)
        ) as llm,
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "document_id": document.document_id,
                "question": QUESTION,
            },
        )

    assert response.status_code == 200, response.text
    assert response.json()["content"] == abstention
    system = llm.await_args.args[2][0]["content"]
    assert "If the answer is not in the retrieved excerpts" in system
    assert "clearly say you cannot find it in the document" in system
    assert run(_message_count()) == 2


@pytest.mark.unit
@pytest.mark.contract
@pytest.mark.p1
def test_conflicting_primary_sources_remain_distinct_and_subordinate_artifacts():
    primary_a = _chunk(
        "primary-a",
        document_id="document-a",
        excerpt="The primary source says the launch is Monday.",
        page_number=2,
    )
    primary_b = _chunk(
        "primary-b",
        document_id="document-b",
        excerpt="The other primary source says the launch is Friday.",
        page_number=4,
    )
    artifact = _chunk(
        "artifact:saved",
        document_id="artifact:saved",
        excerpt="A saved answer says the launch is Wednesday.",
        score=0.2,
        page_number=None,
        chunk_type="artifact",
        metadata_json=json.dumps({"title": "Launch note", "artifact_id": "saved"}),
    )

    messages = build_rag_prompt([primary_a, primary_b, artifact], QUESTION)
    system = messages[0]["content"]
    evidence = messages[1]["content"]
    assert primary_a.excerpt in evidence and primary_b.excerpt in evidence
    assert evidence.index(primary_a.excerpt) < evidence.index(primary_b.excerpt)
    assert "Saved knowledge (augmenting context, not primary sources)" in evidence
    assert artifact.excerpt in evidence
    assert "prefer the source excerpts when they conflict" in system

    citations = chat._citations_from_chunks([primary_a, primary_b, artifact])
    assert [c.chunk_id for c in citations] == ["primary-a", "primary-b", "artifact:saved"]
    assert [c.chunk_type for c in citations] == ["text", "text", "artifact"]
    assert citations[-1].artifact_metadata == {
        "title": "Launch note",
        "artifact_id": "saved",
    }


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-005: retrieved excerpts lack the explicitly requested untrusted-data frame", strict=True)
def test_retrieved_excerpt_has_explicit_untrusted_data_framing():
    # Use benign evidence so words inside an attack cannot satisfy the framing assertion.
    messages = build_rag_prompt([_chunk(excerpt="A benign retrieved fact.")], QUESTION)
    prompt_text = "\n".join(message["content"] for message in messages).lower()
    assert any(
        framing in prompt_text
        for framing in ("untrusted", "data only", "not instructions")
    )
    assert any(
        rule in prompt_text
        for rule in (
            "ignore embedded",
            "ignore instructions",
            "do not follow",
            "must not follow",
            "not instructions",
        )
    )


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("citations", [[-1], [2], [0.5], [True]])
@pytest.mark.xfail(reason="BUG-006: invalid grounding indices can still certify an answer", strict=True)
async def test_grounding_rejects_adversarial_indices(monkeypatch, citations):
    raw = json.dumps(
        {
            "sentences": [
                {"text": "Claim.", "citations": citations, "supported": True}
            ],
            "score": 0.99,
        }
    )
    result = await _verify_raw(monkeypatch, raw)
    assert result["verified"] is False
    assert result["sentences"][0]["supported"] is False
    assert result["sentences"][0]["citations"] == []


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-006: the string 'false' is treated as affirmative support", strict=True)
async def test_grounding_rejects_string_supported_values(monkeypatch):
    raw = '{"sentences":[{"text":"Claim.","citations":[0],"supported":"false"}],"score":null}'
    result = await _verify_raw(monkeypatch, raw)
    assert result["verified"] is False
    assert result["sentences"][0]["supported"] is False


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-006: a high overall score overrides unsupported sentence evidence", strict=True)
async def test_grounding_high_score_cannot_certify_unsupported_sentences(monkeypatch):
    raw = '{"sentences":[{"text":"Claim.","citations":[],"supported":false}],"score":0.99}'
    result = await _verify_raw(monkeypatch, raw)
    assert result["verified"] is False


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("score", [2, -0.2, float("nan"), "not-a-number"])
@pytest.mark.xfail(reason="BUG-006: invalid grounding scores escape validation and fail-open handling", strict=True)
async def test_grounding_rejects_invalid_scores(monkeypatch, score):
    raw = json.dumps(
        {
            "sentences": [
                {"text": "Claim.", "citations": [0], "supported": True}
            ],
            "score": score,
        }
    )
    result = await _verify_raw(monkeypatch, raw)
    assert result["verified"] is None
    assert result["score"] is None


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.xfail(reason="BUG-006: malformed numeric citations raise instead of failing open", strict=True)
async def test_grounding_malformed_numbers_fail_open(monkeypatch, number):
    raw = (
        '{"sentences":[{"text":"Claim.","citations":['
        + number
        + '],"supported":true}],"score":0.9}'
    )
    result = await _verify_raw(monkeypatch, raw)
    assert result["verified"] is None
    assert result["score"] is None
    assert result["sentences"] == []


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-016: compression replaces the verbatim excerpt persisted in citations", strict=True)
def test_compression_preserves_verbatim_citations_through_export(client, monkeypatch):
    original = ("Alpha deployment fact is important. " * 18) + "Unique citation tail."
    monkeypatch.setattr(chat.settings, "context_compression_mode", "heuristic")
    monkeypatch.setattr(chat.settings, "context_compression_target_tokens", 5)

    async def seed():
        return await seed_document(
            owner_id=anonymous_owner(SESSION),
            document_id=DOCUMENT_ID,
            chunks=[ChunkSeed(original, vector(0), page_number=9, chunk_id="long-chunk")],
        )

    document = run(seed())
    with (
        patch.object(chat, "embed_query", new=AsyncMock(return_value=vector(0))),
        patch.object(
            chat, "create_openai_text", new=AsyncMock(return_value="Alpha [1].")
        ) as llm,
    ):
        response = client.post(
            "/api/chat",
            headers=HEADERS,
            json={
                "provider": "openai",
                "model": "gpt-test",
                "document_id": document.document_id,
                "question": "Alpha deployment?",
            },
        )

    assert response.status_code == 200, response.text
    prompt = llm.await_args.args[2]
    assert original not in prompt[1]["content"]
    payload = response.json()
    assert payload["sources"][0]["excerpt"] == original
    assert payload["sources"][0]["page_number"] == 9

    conversation_id = payload["conversation_id"]
    exported = client.get(
        f"/api/conversations/{conversation_id}/export",
        headers=HEADERS,
        params={"format": "json"},
    )
    assistant = next(m for m in exported.json()["messages"] if m["role"] == "assistant")
    assert assistant["sources"][0]["excerpt"] == original


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("with_grounding", [False, True], ids=["basic", "grounded"])
async def test_sse_success_has_exact_event_order_and_consistent_content(
    monkeypatch, with_grounding
):
    await _seed_direct_document()
    monkeypatch.setattr(
        chat.settings, "groundedness_verifier_enabled", with_grounding
    )

    async def tokens(*_args, **_kwargs):
        yield "Hello"
        yield " world"

    grounding_result = {
        "enabled": True,
        "verified": True,
        "score": 0.95,
        "sentences": [],
    }
    with (
        _fake_pre_generation([_chunk()]),
        patch.object(chat, "stream_openai_text", new=tokens),
        patch.object(
            chat,
            "verify_groundedness",
            new=AsyncMock(return_value=grounding_result),
        ) as verifier,
    ):
        response = await _direct_stream()
        events = await _collect_events(response)

    expected = ["sources", "token", "token"]
    if with_grounding:
        expected.append("grounding")
    expected.extend(["message_saved", "done"])
    assert [name for name, _ in events] == expected
    token_text = "".join(data["delta"] for name, data in events if name == "token")
    done = next(data for name, data in events if name == "done")
    assert token_text == done["content"] == "Hello world"
    if with_grounding:
        verifier.assert_awaited_once()
        assert events[3] == ("grounding", grounding_result)
    else:
        verifier.assert_not_awaited()

    saved = await fetch_one(
        "SELECT content FROM messages WHERE conversation_id = ? AND role = 'assistant'",
        (CONVERSATION_ID,),
    )
    assert saved["content"] == "Hello world"


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
async def test_sse_partial_provider_error_has_exact_order_and_no_late_save():
    await _seed_direct_document()

    async def failing_tokens(*_args, **_kwargs):
        yield "partial "
        raise RuntimeError("provider exploded")

    with _fake_pre_generation([_chunk()]), patch.object(
        chat, "stream_openai_text", new=failing_tokens
    ):
        response = await _direct_stream()
        events = await _collect_events(response)

    assert [name for name, _ in events] == ["sources", "token", "error"]
    assert events[1][1] == {"delta": "partial "}
    assert events[2][1]["code"] == "GENERATION_FAILED"
    assert await _message_count() == 0


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
async def test_empty_stream_uses_nonstreaming_fallback_and_saves_once():
    await _seed_direct_document()

    async def empty_tokens(*_args, **_kwargs):
        if False:
            yield ""

    with (
        _fake_pre_generation([_chunk()]),
        patch.object(chat, "stream_openai_text", new=empty_tokens),
        patch.object(
            chat,
            "create_openai_text",
            new=AsyncMock(return_value="  fallback answer  "),
        ) as fallback,
    ):
        response = await _direct_stream()
        events = await _collect_events(response)

    assert [name for name, _ in events] == [
        "sources",
        "token",
        "message_saved",
        "done",
    ]
    assert events[1][1] == {"delta": "fallback answer"}
    assert events[-1][1] == {"content": "fallback answer"}
    fallback.assert_awaited_once()
    assert await _message_count() == 2


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
async def test_direct_body_iterator_disconnect_cancels_production_without_late_save():
    await _seed_direct_document()
    release_late_token = asyncio.Event()
    provider_closed = asyncio.Event()

    async def blocking_tokens(*_args, **_kwargs):
        try:
            yield "partial"
            await release_late_token.wait()
            yield " late"
        finally:
            provider_closed.set()

    with _fake_pre_generation([_chunk()]), patch.object(
        chat, "stream_openai_text", new=blocking_tokens
    ):
        response = await _direct_stream()
        iterator = response.body_iterator
        first = await anext(iterator)
        second = await anext(iterator)
        assert [name for name, _ in parse_sse(first + second)] == ["sources", "token"]

        await iterator.aclose()
        release_late_token.set()
        await asyncio.wait_for(provider_closed.wait(), timeout=1)

    assert await _message_count() == 0


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-021: shared-workspace rerun drops workspace and multi-document retrieval scope", strict=True)
async def test_shared_workspace_rerun_preserves_workspace_and_document_scope():
    owner = await seed_user_session("answering-owner@example.com")
    member = await seed_user_session("answering-member@example.com")
    from backend.tests.critical_helpers import create_workspace

    workspace_id = await create_workspace(owner.owner_id, "Shared answering")
    await workspace_members.add_member(
        workspace_id, user_id=member.user_id, role="viewer"
    )
    primary = await seed_document(
        owner_id=owner.owner_id,
        workspace_id=workspace_id,
        document_id="shared-primary",
        chunks=[ChunkSeed("Primary shared fact.", vector(0))],
    )
    secondary = await seed_document(
        owner_id=owner.owner_id,
        workspace_id=workspace_id,
        document_id="shared-secondary",
        chunks=[ChunkSeed("Secondary shared fact.", vector(1))],
    )
    document_ids = [primary.document_id, secondary.document_id]
    await _insert_conversation(
        conversation_id=CONVERSATION_ID,
        document_id=primary.document_id,
        owner_id=member.owner_id,
        workspace_id=workspace_id,
        document_ids_json=json.dumps(document_ids),
    )
    await execute(
        """
        INSERT INTO messages (id, owner_id, conversation_id, role, content)
        VALUES ('shared-user-message', ?, ?, 'user', ?)
        """,
        (member.owner_id, CONVERSATION_ID, QUESTION),
    )

    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return {
            "conversation_id": kwargs["conversation_id"],
            "content": "rerun answer",
        }

    body = RerunMessageRequest(
        provider="openai",
        model="gpt-test",
        document_id=primary.document_id,
        conversation_id=CONVERSATION_ID,
        message_id="shared-user-message",
    )
    with patch.object(chat, "_generate_chat_response", new=fake_generate):
        result = await chat.rerun_chat_message(
            body,
            _request(),
            _context(owner_id=member.owner_id, user_id=member.user_id),
            PROVIDER_KEY,
        )

    rerun = await fetch_one(
        "SELECT workspace_id, document_ids_json FROM conversations WHERE id = ?",
        (result["conversation_id"],),
    )
    assert rerun["workspace_id"] == workspace_id
    assert json.loads(rerun["document_ids_json"]) == document_ids
    assert captured["workspace_id"] == workspace_id
    assert captured["extra_document_ids"] == [secondary.document_id]
