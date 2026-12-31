"""Critical deterministic tests for chunking, retrieval, and retrieval RBAC."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request

from backend.models import ChatRequest
from backend.routers import chat as chat_router
from backend.routers.deps import RequestContext
from backend.services import (
    agent_tools,
    embeddings,
    reranker,
    retrieval_pipeline,
    vectorstore,
    workspace_members,
)
from backend.services.chunking import chunk_sections, chunk_sections_parent_child
from backend.services.extract import ExtractedSection
from backend.services.hybrid import reciprocal_rank_fusion
from backend.services.retrieval_pipeline import RetrievalRequest, RetrievalResult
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


def _retrieved(
    chunk_id: str,
    *,
    document_id: str = "doc",
    excerpt: str | None = None,
    score: float = 0.0,
    page_number: int | None = None,
    chunk_type: str = "text",
    metadata_json: str | None = None,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=chunk_id,
        document_id=document_id,
        excerpt=excerpt or f"excerpt-{chunk_id}",
        score=score,
        page_number=page_number,
        chunk_type=chunk_type,
        metadata_json=metadata_json,
    )


def _request() -> Request:
    request = MagicMock(spec=Request)
    request.state = MagicMock()
    request.state.request_id = "retrieval-critical"
    return request


def _context(owner_id: str, *, user_id: str | None = None) -> RequestContext:
    return RequestContext(
        owner_id=owner_id,
        request_id="retrieval-critical",
        client_ip="127.0.0.1",
        user_id=user_id,
        role="user" if user_id else "anonymous",
        is_authenticated=user_id is not None,
    )


def _chat_payload(**overrides) -> dict:
    payload = {
        "provider": "openai",
        "model": "gpt-4o-mini",
        "question": "Where is the passage?",
    }
    payload.update(overrides)
    return payload


def _disable_optional_chat_lanes(monkeypatch) -> None:
    for name in (
        "retrieval_agent_enabled",
        "retrieval_hybrid_enabled",
        "retrieval_reranker_enabled",
        "retrieval_mmr_enabled",
        "retrieval_query_transforms_enabled",
        "retrieval_graph_enabled",
        "retrieval_graph_traversal_enabled",
    ):
        monkeypatch.setattr(chat_router.settings, name, False)
    monkeypatch.setattr(chat_router.settings, "context_compression_mode", "none")


def _patch_openai_response(monkeypatch, responder) -> None:
    class FakeEmbeddings:
        async def create(self, *, model, input, **options):
            return responder(list(input))

    monkeypatch.setattr(
        embeddings,
        "AsyncOpenAI",
        lambda **_kwargs: SimpleNamespace(embeddings=FakeEmbeddings()),
    )


def _cosine_row(chunk_id: str, embedding: list[float], page: int) -> dict:
    return {
        "id": chunk_id,
        "document_id": "doc",
        "content": f"content-{chunk_id}",
        "page_number": page,
        "embedding_json": json.dumps(embedding),
    }


@pytest.mark.unit
@pytest.mark.p1
def test_fixed_chunking_has_exact_content_and_overlap():
    sections = [ExtractedSection("abcdefghijklmnopqrst", page_number=2)]

    payloads = chunk_sections(sections, chunk_size=8, chunk_overlap=3)

    assert [payload.content for payload in payloads] == [
        "abcdefgh",
        "fghijklm",
        "klmnopqr",
        "pqrst",
    ]
    assert [payload.chunk_index for payload in payloads] == [0, 1, 2, 3]
    assert {payload.page_number for payload in payloads} == {2}


@pytest.mark.unit
@pytest.mark.p1
def test_fixed_chunking_breaks_at_hand_computed_sentence_boundary():
    sections = [ExtractedSection("One. Two. Three. Four.")]

    payloads = chunk_sections(sections, chunk_size=16, chunk_overlap=0)

    assert [payload.content for payload in payloads] == [
        "One. Two. Three.",
        "Four.",
    ]


@pytest.mark.unit
@pytest.mark.p1
def test_fixed_chunking_preserves_section_boundaries_indexes_and_metadata():
    sections = [
        ExtractedSection(
            "Alpha.",
            page_number=1,
            chunk_type="text",
            metadata={"section": "first"},
        ),
        ExtractedSection(
            "Beta.",
            page_number=2,
            chunk_type="table",
            metadata={"section": "second", "columns": ["name"]},
        ),
    ]

    payloads = chunk_sections(sections, chunk_size=20, chunk_overlap=2)

    assert [payload.content for payload in payloads] == ["Alpha.", "Beta."]
    assert [payload.chunk_index for payload in payloads] == [0, 1]
    assert [payload.page_number for payload in payloads] == [1, 2]
    assert [payload.chunk_type for payload in payloads] == ["text", "table"]
    assert [payload.metadata for payload in payloads] == [
        {"section": "first"},
        {"section": "second", "columns": ["name"]},
    ]


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize(
    "sections",
    [[], [ExtractedSection("  \n  ")]],
    ids=["no-sections", "whitespace-only"],
)
def test_fixed_chunking_empty_input_returns_no_payloads(sections):
    assert chunk_sections(sections, chunk_size=8, chunk_overlap=2) == []


@pytest.mark.unit
@pytest.mark.p1
def test_parent_child_chunking_has_exact_containment_overlap_and_parent():
    text = "abcdefghijklmnopqrst"

    payloads = chunk_sections_parent_child(
        [ExtractedSection(text, page_number=9)],
        parent_size=20,
        child_size=8,
        child_overlap=3,
    )

    assert [payload.content for payload in payloads] == [
        "abcdefgh",
        "fghijklm",
        "klmnopqr",
        "pqrst",
    ]
    assert [payload.chunk_index for payload in payloads] == [0, 1, 2, 3]
    assert [payload.parent_content for payload in payloads] == [text] * 4
    assert {payload.page_number for payload in payloads} == {9}


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-016: parent-child chunking drops section type and metadata", strict=True)
def test_parent_child_chunking_propagates_section_type_and_metadata():
    metadata = {"columns": ["name"], "table_index": 4}

    payloads = chunk_sections_parent_child(
        [ExtractedSection("abcdefgh", page_number=3, chunk_type="table", metadata=metadata)],
        parent_size=20,
        child_size=4,
        child_overlap=0,
    )

    assert [payload.content for payload in payloads] == ["abcd", "efgh"]
    assert {payload.chunk_type for payload in payloads} == {"table"}
    assert [payload.metadata for payload in payloads] == [metadata, metadata]
    assert {payload.page_number for payload in payloads} == {3}


@pytest.mark.unit
@pytest.mark.p1
def test_parent_child_degenerate_sizes_fall_back_to_flat_metadata_rich_chunks():
    metadata = {"section": "fallback"}

    payloads = chunk_sections_parent_child(
        [ExtractedSection("abcdefghijklmnopqrst", chunk_type="table", metadata=metadata)],
        parent_size=8,
        child_size=8,
        child_overlap=3,
    )

    assert [payload.content for payload in payloads] == [
        "abcdefgh",
        "fghijklm",
        "klmnopqr",
        "pqrst",
    ]
    assert {payload.parent_content for payload in payloads} == {None}
    assert {payload.chunk_type for payload in payloads} == {"table"}
    assert [payload.metadata for payload in payloads] == [metadata] * 4


@pytest.mark.unit
@pytest.mark.p1
def test_sqlite_cosine_matches_hand_computed_order_top_k_and_legacy_filter(monkeypatch):
    monkeypatch.setattr(vectorstore.settings, "retrieval_parent_doc_enabled", False)
    rows = [
        _cosine_row("exact", [1.0, 0.0], 1),
        _cosine_row("partial", [3.0, 4.0], 2),
        _cosine_row("orthogonal", [0.0, 1.0], 3),
        _cosine_row("legacy", [1.0], 4),
    ]

    result = vectorstore._compute_similarities_sqlite(rows, [1.0, 0.0], top_k=2)

    assert [chunk.chunk_id for chunk in result] == ["exact", "partial"]
    assert [chunk.score for chunk in result] == pytest.approx([1.0, 0.6])
    assert [chunk.page_number for chunk in result] == [1, 2]


@pytest.mark.unit
@pytest.mark.p1
def test_sqlite_cosine_minimum_score_is_inclusive(monkeypatch):
    monkeypatch.setattr(vectorstore.settings, "retrieval_parent_doc_enabled", False)
    rows = [
        _cosine_row("exact", [1.0, 0.0], 1),
        _cosine_row("partial", [3.0, 4.0], 2),
        _cosine_row("orthogonal", [0.0, 1.0], 3),
    ]

    result = vectorstore._compute_similarities_sqlite(
        rows,
        [1.0, 0.0],
        top_k=3,
        min_score=1.0,
    )

    assert [chunk.chunk_id for chunk in result] == ["exact"]
    assert result[0].score == pytest.approx(1.0)


@pytest.mark.unit
@pytest.mark.p1
def test_sqlite_cosine_empty_corpus_returns_no_matches():
    assert vectorstore._compute_similarities_sqlite([], [1.0, 0.0], top_k=3) == []


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize("document_ids", [["doc-1"], ["doc-1", "doc-2"]])
def test_pipeline_forwards_scope_min_score_and_top_k(monkeypatch, document_ids):
    monkeypatch.setattr(retrieval_pipeline.settings, "retrieval_graph_enabled", False)
    monkeypatch.setattr(retrieval_pipeline.settings, "retrieval_graph_traversal_enabled", False)
    dense_hits = [_retrieved(f"c{index}") for index in range(4)]
    single = AsyncMock(return_value=dense_hits)
    multi = AsyncMock(return_value=dense_hits)
    monkeypatch.setattr(retrieval_pipeline, "query_similar", single)
    monkeypatch.setattr(retrieval_pipeline, "query_similar_multi", multi)
    embedding = vector(0)

    result = run(
        retrieval_pipeline.retrieve(
            RetrievalRequest(
                query="question",
                document_ids=document_ids,
                owner_id="owner",
                query_embedding=embedding,
                top_k=2,
                min_score=0.25,
                workspace_id="workspace",
                hybrid_enabled=False,
                reranker_enabled=False,
                mmr_enabled=False,
            )
        )
    )

    if len(document_ids) == 1:
        single.assert_awaited_once_with(
            "doc-1", "owner", embedding, 2, 0.25, "workspace"
        )
        multi.assert_not_awaited()
    else:
        multi.assert_awaited_once_with(
            document_ids, "owner", embedding, 2, 0.25, "workspace"
        )
        single.assert_not_awaited()
    assert [chunk.chunk_id for chunk in result.chunks] == ["c0", "c1"]
    assert result.stages["dense_k"] == 2
    assert result.stages["requested_top_k"] == 2


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-017: embedding results are appended in response order, not provider index order", strict=True)
def test_openai_embeddings_restore_provider_index_order_across_batches(monkeypatch):
    def responder(batch):
        indices = [int(text.rsplit("-", 1)[1]) for text in batch]
        return SimpleNamespace(
            data=[
                SimpleNamespace(index=index, embedding=vector(index))
                for index in reversed(indices)
            ]
        )

    _patch_openai_response(monkeypatch, responder)
    texts = [f"text-{index}" for index in range(65)]

    result = run(
        embeddings.embed_texts_openai("test-key", EMBEDDING_MODEL, texts)
    )

    expected_vectors = [vector(index) for index in range(65)]
    if result != expected_vectors:
        mismatch = next(
            (
                index
                for index, (actual, expected) in enumerate(zip(result, expected_vectors))
                if actual != expected
            ),
            None,
        )
        pytest.fail(f"embedding order mismatch at index {mismatch}", pytrace=False)


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize(
    "returned_indices",
    [[], [0], [0, 1, 2]],
    ids=["empty", "short", "long"],
)
@pytest.mark.xfail(reason="BUG-017: embedding result count is not checked against input count", strict=True)
def test_openai_embeddings_reject_result_count_mismatch(monkeypatch, returned_indices):
    def responder(_batch):
        return SimpleNamespace(
            data=[
                SimpleNamespace(index=index, embedding=vector(index))
                for index in returned_indices
            ]
        )

    _patch_openai_response(monkeypatch, responder)

    with pytest.raises(ValueError):
        run(
            embeddings.embed_texts_openai(
                "test-key",
                EMBEDDING_MODEL,
                ["first", "second"],
            )
        )


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
def test_chat_query_embedding_failure_maps_to_json_error(client, monkeypatch):
    _disable_optional_chat_lanes(monkeypatch)
    session = "retrieval-json-embedding-failure"
    document = run(
        seed_document(
            owner_id=anonymous_owner(session),
            document_id="chat-doc",
            chunks=[ChunkSeed("passage", vector(0))],
        )
    )
    embed = AsyncMock(side_effect=RuntimeError("embedding provider down"))
    retrieve = AsyncMock()
    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(chat_router, "retrieve", retrieve)

    response = client.post(
        "/api/chat",
        headers=session_headers(session),
        json=_chat_payload(document_id=document.document_id),
    )

    assert response.status_code == 502
    assert response.json()["code"] == "QUERY_EMBEDDING_FAILED"
    assert response.json()["error"] == "Query embedding failed: embedding provider down"
    retrieve.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
def test_chat_query_embedding_failure_maps_to_sse_error(client, monkeypatch):
    _disable_optional_chat_lanes(monkeypatch)
    session = "retrieval-sse-embedding-failure"
    document = run(
        seed_document(
            owner_id=anonymous_owner(session),
            document_id="chat-doc",
            chunks=[ChunkSeed("passage", vector(0))],
        )
    )
    monkeypatch.setattr(
        chat_router,
        "embed_query",
        AsyncMock(side_effect=RuntimeError("embedding provider down")),
    )

    response = client.post(
        "/api/chat/stream",
        headers=session_headers(session),
        json=_chat_payload(document_id=document.document_id),
    )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    events = parse_sse(response.text)
    assert events[0][0] == "error"
    assert events[0][1]["code"] == "QUERY_EMBEDDING_FAILED"
    assert events[0][1]["error"] == "Query embedding failed: embedding provider down"


@pytest.mark.integration
@pytest.mark.p0
def test_vector_queries_enforce_owner_and_document_allowlist():
    async def scenario():
        own = await seed_document(
            owner_id="user:owner",
            document_id="own",
            chunks=[ChunkSeed("own passage", vector(0))],
        )
        foreign = await seed_document(
            owner_id="user:foreign",
            document_id="foreign",
            chunks=[ChunkSeed("foreign passage", vector(0))],
        )
        single_foreign = await vectorstore.query_similar(
            foreign.document_id,
            own.owner_id,
            vector(0),
            top_k=5,
        )
        multiple = await vectorstore.query_similar_multi(
            [own.document_id, foreign.document_id, "unknown", own.document_id],
            own.owner_id,
            vector(0),
            top_k=5,
        )
        return single_foreign, multiple

    single_foreign, multiple = run(scenario())

    assert single_foreign == []
    assert [chunk.chunk_id for chunk in multiple] == ["own:0"]
    assert {chunk.excerpt for chunk in multiple} == {"own passage"}


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-002: the owner branch admits a same-owner document from a foreign workspace", strict=True)
def test_single_document_workspace_query_rejects_same_owner_foreign_workspace():
    async def scenario():
        requested_workspace = await create_workspace("user:other", "Requested")
        foreign_workspace = await create_workspace("user:caller", "Foreign")
        decoy = await seed_document(
            owner_id="user:caller",
            workspace_id=foreign_workspace,
            document_id="decoy",
            chunks=[ChunkSeed("foreign workspace passage", vector(0))],
        )
        return await vectorstore.query_similar(
            decoy.document_id,
            "user:caller",
            vector(0),
            top_k=5,
            workspace_id=requested_workspace,
        )

    assert run(scenario()) == []


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-002: multi-document workspace search admits a same-owner foreign decoy", strict=True)
def test_multi_document_workspace_query_excludes_same_owner_foreign_decoy():
    async def scenario():
        shared_workspace = await create_workspace("user:owner", "Shared")
        foreign_workspace = await create_workspace("user:caller", "Foreign")
        shared = await seed_document(
            owner_id="user:owner",
            workspace_id=shared_workspace,
            document_id="shared",
            chunks=[ChunkSeed("shared passage", vector(0))],
        )
        decoy = await seed_document(
            owner_id="user:caller",
            workspace_id=foreign_workspace,
            document_id="decoy",
            chunks=[ChunkSeed("decoy passage", vector(0))],
        )
        return await vectorstore.query_similar_multi(
            [shared.document_id, decoy.document_id],
            "user:caller",
            vector(0),
            top_k=5,
            workspace_id=shared_workspace,
        )

    result = run(scenario())

    assert [chunk.chunk_id for chunk in result] == ["shared:0"]
    assert {chunk.excerpt for chunk in result} == {"shared passage"}


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_workspace_source_ids_are_a_narrowing_allowlist():
    async def scenario():
        owner_id = "user:owner"
        workspace_id = await create_workspace(owner_id, "Shared")
        foreign_workspace = await create_workspace(owner_id, "Foreign")
        await seed_document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            document_id="first",
            chunks=[ChunkSeed("first", vector(0))],
        )
        selected = await seed_document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            document_id="selected",
            chunks=[ChunkSeed("selected", vector(1))],
        )
        foreign = await seed_document(
            owner_id=owner_id,
            workspace_id=foreign_workspace,
            document_id="foreign",
            chunks=[ChunkSeed("foreign", vector(2))],
        )
        assert selected.source_id is not None
        assert foreign.source_id is not None
        body = ChatRequest(
            provider="openai",
            model="gpt-4o-mini",
            question="question",
            workspace_id=workspace_id,
            source_ids=[selected.source_id, selected.source_id, "unknown", foreign.source_id],
        )

        ok, error = await chat_router._apply_workspace_to_chat_body(
            request=_request(),
            context=_context(owner_id),
            body=body,
        )
        return ok, error, body, selected.document_id

    ok, error, body, selected_id = run(scenario())

    assert ok is True
    assert error is None
    assert [body.document_id, *(body.document_ids or [])] == [selected_id]


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-002: document_ids alone does not narrow workspace auto-resolution", strict=True)
def test_workspace_document_ids_narrow_otherwise_full_workspace_dispatch():
    async def scenario():
        owner_id = "user:owner"
        workspace_id = await create_workspace(owner_id, "Shared")
        await seed_document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            document_id="first",
            chunks=[ChunkSeed("first", vector(0))],
        )
        selected = await seed_document(
            owner_id=owner_id,
            workspace_id=workspace_id,
            document_id="selected",
            chunks=[ChunkSeed("selected", vector(1))],
        )
        body = ChatRequest(
            provider="openai",
            model="gpt-4o-mini",
            question="question",
            workspace_id=workspace_id,
            document_ids=[selected.document_id, selected.document_id],
        )

        ok, error = await chat_router._apply_workspace_to_chat_body(
            request=_request(),
            context=_context(owner_id),
            body=body,
        )
        return ok, error, body, selected.document_id

    ok, error, body, selected_id = run(scenario())

    assert ok is True
    assert error is None
    selected_ids = [body.document_id, *(body.document_ids or [])]
    assert set(selected_ids) == {selected_id}


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-002: unknown-only agent IDs fall back to every allowed document", strict=True)
def test_agent_unknown_only_document_ids_do_not_broaden_search(monkeypatch):
    context = agent_tools.AgentToolContext(
        owner_id="owner",
        provider="openai",
        provider_api_key=PROVIDER_KEY,
        primary_document_id="allowed",
        allowed_document_ids=["allowed"],
        embedding_model=EMBEDDING_MODEL,
        top_k=3,
        workspace_id="workspace",
    )
    monkeypatch.setattr(
        agent_tools,
        "embed_query",
        AsyncMock(return_value=vector(0)),
    )
    requests = []

    async def fake_retrieve(request):
        requests.append(request)
        hits = [
            _retrieved("allowed:0", document_id="allowed")
        ] if "allowed" in request.document_ids else []
        return RetrievalResult(chunks=hits)

    monkeypatch.setattr(agent_tools, "retrieve", fake_retrieve)

    result = run(
        agent_tools.TOOL_DEFINITIONS["search_chunks"].run(
            context,
            {"query": "question", "document_ids": ["unknown"]},
        )
    )

    assert result.payload["document_ids"] == []
    assert result.payload["hits"] == []
    assert result.new_chunks == []
    assert all(request.document_ids == [] for request in requests)


@pytest.mark.integration
@pytest.mark.p0
def test_viewer_member_can_retrieve_shared_workspace_document(monkeypatch):
    _disable_optional_chat_lanes(monkeypatch)
    embed = AsyncMock(return_value=vector(0))
    monkeypatch.setattr(chat_router, "embed_query", embed)

    async def scenario():
        owner = await seed_user_session("retrieval-owner@example.com")
        viewer = await seed_user_session("retrieval-viewer@example.com")
        workspace_id = await create_workspace(owner.owner_id, "Shared")
        document = await seed_document(
            owner_id=owner.owner_id,
            workspace_id=workspace_id,
            document_id="shared-doc",
            chunks=[ChunkSeed("shared passage", vector(0), page_number=3)],
        )
        await workspace_members.add_member(
            workspace_id,
            user_id=viewer.user_id,
            role="viewer",
        )
        context = _context(viewer.owner_id, user_id=viewer.user_id)
        body = ChatRequest(
            provider="openai",
            model="gpt-4o-mini",
            question="shared question",
            workspace_id=workspace_id,
        )
        ok, apply_error = await chat_router._apply_workspace_to_chat_body(
            request=_request(),
            context=context,
            body=body,
        )
        assert ok is True
        assert apply_error is None
        loaded, load_error = await chat_router._load_ready_document(
            request=_request(),
            context=context,
            document_id=body.document_id,
            provider=body.provider,
            workspace_id=workspace_id,
        )
        assert load_error is None
        assert loaded is not None
        chunks, stages, retrieval_error = await chat_router._embed_and_retrieve(
            request=_request(),
            context=context,
            provider="openai",
            provider_api_key=PROVIDER_KEY,
            document=loaded,
            question=body.question,
            top_k=1,
            similarity_threshold=0.0,
            extra_document_ids=None,
            trace_span=None,
            chat_model=body.model,
            workspace_id=workspace_id,
        )
        return chunks, stages, retrieval_error, document.document_id

    chunks, stages, retrieval_error, document_id = run(scenario())

    assert retrieval_error is None
    assert stages["retrieval_path"] == "pipeline"
    assert [chunk.document_id for chunk in chunks] == [document_id]
    assert [chunk.excerpt for chunk in chunks] == ["shared passage"]
    assert [chunk.page_number for chunk in chunks] == [3]
    embed.assert_awaited_once_with(
        "openai",
        PROVIDER_KEY,
        EMBEDDING_MODEL,
        "shared question",
    )


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("membership", ["outsider", "revoked"])
def test_outsider_and_revoked_member_cannot_trigger_retrieval(
    client,
    monkeypatch,
    membership,
):
    _disable_optional_chat_lanes(monkeypatch)

    async def scenario():
        owner = await seed_user_session(f"retrieval-{membership}-owner@example.com")
        caller = await seed_user_session(f"retrieval-{membership}-caller@example.com")
        workspace_id = await create_workspace(owner.owner_id, "Shared")
        await seed_document(
            owner_id=owner.owner_id,
            workspace_id=workspace_id,
            document_id="shared-doc",
            chunks=[ChunkSeed("shared passage", vector(0))],
        )
        if membership == "revoked":
            member = await workspace_members.add_member(
                workspace_id,
                user_id=caller.user_id,
                role="viewer",
            )
            assert await workspace_members.remove_member(workspace_id, member["id"])
        return caller, workspace_id

    caller, workspace_id = run(scenario())
    embed = AsyncMock(side_effect=AssertionError("embedding must not be called"))
    retrieve = AsyncMock(side_effect=AssertionError("retrieval must not be called"))
    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(chat_router, "retrieve", retrieve)
    headers = {**caller.headers, "X-Provider-Api-Key": PROVIDER_KEY}

    response = client.post(
        "/api/chat",
        headers=headers,
        json=_chat_payload(workspace_id=workspace_id),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "WORKSPACE_NOT_FOUND"
    embed.assert_not_awaited()
    retrieve.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_empty_ready_corpus_returns_no_context_without_llm(client, monkeypatch):
    _disable_optional_chat_lanes(monkeypatch)
    session = "retrieval-empty-ready-corpus"
    document = run(
        seed_document(
            owner_id=anonymous_owner(session),
            document_id="empty-doc",
            status="ready",
            chunks=[],
        )
    )
    embed = AsyncMock(return_value=vector(0))
    generate = AsyncMock()
    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(chat_router, "create_openai_text", generate)

    response = client.post(
        "/api/chat",
        headers=session_headers(session),
        json=_chat_payload(document_id=document.document_id),
    )

    assert response.status_code == 400
    assert response.json()["code"] == "NO_MATCHING_CONTEXT"
    embed.assert_awaited_once()
    generate.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-016: RRF reconstruction drops citation type and metadata", strict=True)
def test_rrf_preserves_first_citation_type_and_metadata():
    metadata = '{"title":"Quarterly","table_index":4}'
    first = _retrieved(
        "shared",
        document_id="doc",
        excerpt="verbatim excerpt",
        page_number=7,
        chunk_type="artifact",
        metadata_json=metadata,
    )
    later_lane_copy = _retrieved(
        "shared",
        document_id="doc",
        excerpt="later copy",
        page_number=None,
        chunk_type="text",
        metadata_json=None,
    )

    fused = reciprocal_rank_fusion(
        [([first], 1.0), ([later_lane_copy], 1.0)],
        top_k=1,
        rrf_k=60,
    )

    assert len(fused) == 1
    assert fused[0].document_id == "doc"
    assert fused[0].excerpt == "verbatim excerpt"
    assert fused[0].page_number == 7
    assert fused[0].chunk_type == "artifact"
    assert fused[0].metadata_json == metadata


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize(
    "scores",
    [[0.9], [0.1, 0.2, 0.3]],
    ids=["short", "long"],
)
@pytest.mark.xfail(reason="BUG-017: malformed reranker score counts escape the fail-open path", strict=True)
def test_malformed_reranker_score_count_fails_open(monkeypatch, scores):
    monkeypatch.setattr(reranker.settings, "retrieval_reranker_enabled", True)
    monkeypatch.setattr(reranker.settings, "reranker_provider", "cohere")

    async def fake_scores(_query, _documents):
        return scores

    monkeypatch.setattr(reranker, "_cohere_scores", fake_scores)
    chunks = [
        _retrieved("a", score=0.4),
        _retrieved("b", score=0.8),
    ]

    result = run(reranker.rerank("question", chunks, top_k=2))

    assert [chunk.chunk_id for chunk in result] == ["a", "b"]
    assert [chunk.score for chunk in result] == [0.4, 0.8]
