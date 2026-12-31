"""Critical ingestion, document lifecycle, and URL-fetch regression tests.

All provider and HTTP boundaries are faked.  Binary fixtures are built in
memory so these tests exercise the real parsers without repository artifacts.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import socket
from typing import Any

import httpx
import pytest

from backend.database import execute, fetch_all, fetch_one
from backend.services import jobs, url_ingest, vectorstore, workspace_service
from backend.services.chunking import ChunkPayload
from backend.services.extract import (
    FileValidationError,
    extract_document,
    validate_upload,
)
from backend.services.provider_auth import provider_requires_api_key
from backend.settings import settings
from backend.tests.critical_helpers import (
    ChunkSeed,
    anonymous_owner,
    create_workspace,
    seed_document,
    session_headers,
    vector,
)
from backend.utils.network import prevent_ssrf_hook


MODEL = "text-embedding-3-small"
PROVIDER_KEY = "ingestion-test-key"
OWNER = "ingestion-critical-owner"
OTHER_OWNER = "ingestion-critical-other-owner"


def _checksum(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _fake_embed(_provider: str, _key: str, _model: str, texts: list[str]) -> list[list[float]]:
    return [vector(index) for index in range(len(texts))]


def _docx_bytes(*, text: str = "DOCX anchor paragraph.") -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    if text:
        document.add_paragraph("Second DOCX paragraph.")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _xlsx_bytes(*, empty: bool = False) -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    if not empty:
        sheet.append(["Name", "Score"])
        sheet.append(["Alice", 95])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _pptx_bytes(*, empty: bool = False) -> bytes:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    if not empty:
        slide.shapes.title.text = "Slide anchor"
        slide.placeholders[1].text = "PPTX body anchor."
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def _pdf_bytes(text: str = "Hello PDF text with enough characters to avoid OCR fallback.") -> bytes:
    """Build a small text-bearing PDF using only the required pypdf dependency."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=240, height=240)
    font = DictionaryObject()
    font.update(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    resources = DictionaryObject()
    resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font_ref})
    page[NameObject("/Resources")] = resources
    # The fixture contains only fixed ASCII text, so PDF string escaping is
    # limited to the two characters special to a literal string.
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 36 120 Td ({escaped}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _blank_pdf_bytes() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def _enqueue(
    owner_id: str = OWNER,
    *,
    raw: bytes = b"duplicate payload",
    model: str = MODEL,
    provider: str = "openai",
    workspace_id: str | None = None,
    filename: str = "fixture.txt",
):
    return await jobs.enqueue_ingest_job(
        owner_id=owner_id,
        provider=provider,
        embedding_model=model,
        provider_api_key=PROVIDER_KEY,
        filename=filename,
        mime_type="text/plain",
        checksum=_checksum(raw),
        raw=raw,
        workspace_id=workspace_id,
    )


async def _insert_completed_job(document_id: str, owner_id: str, job_id: str) -> None:
    await execute(
        """
        INSERT INTO document_jobs
            (id, document_id, owner_id, provider, embedding_model, status, stage,
             progress, payload_filename, payload_mime_type, payload_bytes,
             provider_api_key, terminal)
        VALUES (?, ?, ?, 'openai', ?, 'ready', 'complete', 1,
                'old.txt', 'text/plain', NULL, NULL, TRUE)
        """,
        (job_id, document_id, owner_id, MODEL),
    )
    await execute(
        "UPDATE documents SET current_job_id = ? WHERE id = ? AND owner_id = ?",
        (job_id, document_id, owner_id),
    )


async def _seed_ready_with_job(
    document_id: str,
    owner_id: str = OWNER,
    *,
    content: str = "old chunk text",
    workspace_id: str | None = None,
    job_id: str | None = None,
    with_source: bool = True,
):
    seeded = await seed_document(
        document_id=document_id,
        owner_id=owner_id,
        workspace_id=workspace_id,
        filename="old.txt",
        checksum=_checksum(content.encode()),
        status="ready",
        chunks=[ChunkSeed(content=content, vector=vector(0), page_number=1)],
        with_source=with_source,
    )
    await _insert_completed_job(document_id, owner_id, job_id or f"{document_id}-job")
    return seeded


async def _insert_conversation(
    document_id: str,
    owner_id: str,
    conversation_id: str,
    message_id: str,
    *,
    workspace_id: str | None = None,
    sources: list[dict[str, Any]] | None = None,
) -> None:
    await execute(
        """
        INSERT INTO conversations (id, owner_id, document_id, title, workspace_id)
        VALUES (?, ?, ?, 'historical conversation', ?)
        """,
        (conversation_id, owner_id, document_id, workspace_id),
    )
    await execute(
        """
        INSERT INTO messages
            (id, owner_id, conversation_id, role, content, sources_json)
        VALUES (?, ?, ?, 'assistant', 'historical answer', ?)
        """,
        (message_id, owner_id, conversation_id, json.dumps(sources or [])),
    )


async def _reprocess_with_payload(document_id: str, owner_id: str, raw: bytes):
    _, job = await jobs.enqueue_reprocess_job(
        owner_id=owner_id,
        document_id=document_id,
        provider_api_key=PROVIDER_KEY,
        payload_bytes=raw,
        payload_mime_type="text/plain",
        payload_filename="new.txt",
    )
    from unittest.mock import AsyncMock, patch

    with patch("backend.services.jobs.embed_texts", new=AsyncMock(side_effect=_fake_embed)):
        await jobs.process_job(dict(job))
    return job


def _upload(client, session: str, raw: bytes, *, filename: str = "fixture.txt", workspace_id: str | None = None):
    data = {"provider": "openai", "embedding_model": MODEL}
    if workspace_id is not None:
        data["workspace_id"] = workspace_id
    return client.post(
        "/api/ingest",
        data=data,
        files={"file": (filename, raw, "text/plain")},
        headers=session_headers(session),
    )


def _install_mock_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Inject MockTransport while retaining the production client's hooks."""
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(url_ingest.httpx, "AsyncClient", client_factory)


def _install_fake_dns(monkeypatch: pytest.MonkeyPatch, answers: dict[str, str | list[str]]) -> None:
    def fake_getaddrinfo(host, _port, *_args, **_kwargs):
        name = str(host).strip("[]").rstrip(".")
        configured = answers.get(name, "8.8.8.8")
        ips = configured if isinstance(configured, list) else [configured]
        result = []
        for ip in ips:
            if ":" in ip:
                result.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0)))
            else:
                result.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)))
        return result

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


# ---------------------------------------------------------------------------
# Extraction and validation


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize(
    ("filename", "raw", "needle"),
    [
        ("plain.txt", b"Plain text anchor.", "Plain text anchor"),
        ("markup.md", b"# Markdown anchor\n\nBody text.", "Markdown anchor"),
        ("table.csv", b"name,value\nalpha,42\n", "alpha | 42"),
        ("page.html", b"<html><body><p>HTML anchor</p></body></html>", "HTML anchor"),
    ],
)
def test_supported_text_formats_extract(filename, raw, needle):
    result = extract_document(filename=filename, raw=raw)
    assert needle in "\n".join(section.text for section in result.sections)


@pytest.mark.unit
@pytest.mark.p1
def test_docx_extraction_uses_real_in_memory_parser():
    result = extract_document(filename="fixture.docx", raw=_docx_bytes())
    text = "\n".join(section.text for section in result.sections)
    assert "DOCX anchor paragraph" in text
    assert "Second DOCX paragraph" in text


@pytest.mark.unit
@pytest.mark.p1
def test_xlsx_extraction_preserves_sheet_and_table_metadata():
    result = extract_document(filename="fixture.xlsx", raw=_xlsx_bytes())
    table = next(section for section in result.sections if section.chunk_type == "table")
    assert "Alice" in table.text
    assert table.metadata == {"sheet": "Data", "rows": 2}


@pytest.mark.unit
@pytest.mark.p1
def test_pptx_extraction_preserves_slide_number_and_text():
    result = extract_document(filename="fixture.pptx", raw=_pptx_bytes())
    assert result.page_count == 1
    assert "Slide anchor" in "\n".join(section.text for section in result.sections)
    assert all(section.page_number == 1 for section in result.sections)


@pytest.mark.unit
@pytest.mark.p1
def test_text_bearing_pdf_extraction_preserves_page_metadata(monkeypatch):
    monkeypatch.setattr("backend.services.extract._extract_pdf_docling", lambda _raw: None)
    monkeypatch.setattr("backend.services.extract._ocr_pdf_pages", lambda _raw: None)
    result = extract_document(filename="fixture.pdf", raw=_pdf_bytes())
    assert result.page_count == 1
    assert result.sections[0].page_number == 1
    assert "Hello PDF text" in result.sections[0].text


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize(
    ("filename", "raw", "message"),
    [
        ("unsupported.xyz", b"data", "Unsupported"),
        ("bad.pdf", b"not a pdf", "valid PDF"),
        ("bad.docx", b"not a zip", "valid .DOCX"),
        ("bad.xlsx", b"not a zip", "valid .XLSX"),
        ("bad.txt", b"\xff\xfe\x00\x01", "UTF-8"),
    ],
)
def test_invalid_upload_bytes_are_rejected(filename, raw, message):
    with pytest.raises(FileValidationError, match=message):
        validate_upload(filename, raw)


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize(
    ("filename", "raw"),
    [
        ("empty.txt", b""),
        ("whitespace.txt", b" \n\t "),
        ("empty.csv", b""),
        ("empty.html", b"<script>only active content</script>"),
    ],
)
def test_empty_text_inputs_are_rejected(filename, raw):
    with pytest.raises(ValueError, match="empty|Empty"):
        extract_document(filename=filename, raw=raw)


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("filename", ["broken.docx", "broken.xlsx", "broken.pptx"])
def test_corrupt_office_parser_input_is_rejected(filename):
    # Parser libraries expose different exception classes for malformed ZIP
    # packages; the contract is that corrupt input is rejected, not indexed.
    with pytest.raises(Exception):
        extract_document(filename=filename, raw=b"PK\x03\x04not-a-valid-office-archive")


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize(
    ("filename", "factory"),
    [
        pytest.param("empty.docx", lambda: _docx_bytes(text=""), id="docx"),
        pytest.param("empty.xlsx", lambda: _xlsx_bytes(empty=True), id="xlsx"),
        pytest.param("empty.pptx", lambda: _pptx_bytes(empty=True), id="pptx"),
        pytest.param("empty.pdf", _blank_pdf_bytes, id="pdf"),
    ],
)
def test_empty_office_and_pdf_documents_are_rejected(monkeypatch, filename, factory):
    monkeypatch.setattr("backend.services.extract._extract_pdf_docling", lambda _raw: None)
    monkeypatch.setattr("backend.services.extract._ocr_pdf_pages", lambda _raw: None)
    with pytest.raises(ValueError):
        extract_document(filename=filename, raw=factory())


# ---------------------------------------------------------------------------
# Upload and chunk boundaries


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize(("size", "expected_status"), [(32, 202), (33, 413)])
def test_upload_exact_size_limit_and_plus_one(client, monkeypatch, size, expected_status):
    monkeypatch.setattr(settings, "max_document_bytes", 32)
    response = _upload(client, "upload-boundary", b"a" * size, filename=f"size-{size}.txt")
    assert response.status_code == expected_status, response.text
    if expected_status == 413:
        assert response.json()["code"] == "FILE_TOO_LARGE"
        assert response.json()["details"]["max_document_bytes"] == 32


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.parametrize(("chunk_count", "should_pass"), [(2, True), (3, False)])
def test_max_chunks_exact_boundary_and_plus_one(monkeypatch, chunk_count, should_pass):
    monkeypatch.setattr(settings, "max_chunks", 2)
    monkeypatch.setattr(settings, "retrieval_parent_doc_enabled", False)
    monkeypatch.setattr(settings, "chunk_strategy", "fixed")
    chunks = [ChunkPayload(chunk_index=index, content=f"chunk {index}") for index in range(chunk_count)]
    monkeypatch.setattr(jobs, "chunk_sections", lambda *_args: chunks)
    job = {
        "document_id": "chunk-boundary-doc",
        "owner_id": OWNER,
        "payload_bytes": b"payload",
        "payload_filename": "boundary.txt",
    }
    if should_pass:
        assert asyncio.run(jobs._build_chunks(job)) == chunks
    else:
        with pytest.raises(ValueError, match="too many chunks"):
            asyncio.run(jobs._build_chunks(job))


# ---------------------------------------------------------------------------
# Deduplication and workspace binding


@pytest.mark.integration
@pytest.mark.p0
def test_duplicate_ready_document_reuses_existing_job():
    async def scenario():
        first_doc, first_job, first_dedup = await _enqueue()
        await execute("UPDATE documents SET status = 'ready' WHERE id = ?", (first_doc["id"],))
        await execute("UPDATE document_jobs SET status = 'ready', payload_bytes = NULL, provider_api_key = NULL WHERE id = ?", (first_job["id"],))
        second_doc, second_job, second_dedup = await _enqueue()
        count = await fetch_one("SELECT COUNT(*) AS count FROM document_jobs WHERE document_id = ?", (first_doc["id"],))
        return first_doc, first_job, first_dedup, second_doc, second_job, second_dedup, count["count"]

    first_doc, first_job, first_dedup, second_doc, second_job, second_dedup, count = asyncio.run(scenario())
    assert first_dedup is False
    assert second_dedup is True
    assert second_doc["id"] == first_doc["id"]
    assert second_job["id"] == first_job["id"]
    assert count == 1


@pytest.mark.integration
@pytest.mark.p0
def test_duplicate_error_document_is_requeued_with_a_new_job():
    async def scenario():
        first_doc, first_job, _ = await _enqueue()
        await execute("UPDATE documents SET status = 'error', last_error = 'failed' WHERE id = ?", (first_doc["id"],))
        await execute("UPDATE document_jobs SET status = 'error', terminal = TRUE, payload_bytes = NULL, provider_api_key = NULL WHERE id = ?", (first_job["id"],))
        second_doc, second_job, second_dedup = await _enqueue()
        count = await fetch_one("SELECT COUNT(*) AS count FROM document_jobs WHERE document_id = ?", (first_doc["id"],))
        return first_doc, first_job, second_doc, second_job, second_dedup, count["count"]

    first_doc, first_job, second_doc, second_job, second_dedup, count = asyncio.run(scenario())
    assert second_dedup is False
    assert second_doc["id"] == first_doc["id"]
    assert second_job["id"] != first_job["id"]
    assert second_job["status"] == "queued"
    assert bytes(second_job["payload_bytes"]) == b"duplicate payload"
    assert count == 2


@pytest.mark.integration
@pytest.mark.p1
def test_duplicate_identity_includes_changed_bytes_and_model():
    async def scenario():
        first, _, _ = await _enqueue(raw=b"original")
        changed_bytes, _, _ = await _enqueue(raw=b"changed")
        changed_model, _, _ = await _enqueue(raw=b"original", model="text-embedding-3-large")
        return first["id"], changed_bytes["id"], changed_model["id"]

    first_id, changed_bytes_id, changed_model_id = asyncio.run(scenario())
    assert len({first_id, changed_bytes_id, changed_model_id}) == 3


@pytest.mark.integration
@pytest.mark.p0
def test_same_checksum_for_different_owners_never_deduplicates():
    async def scenario():
        first, _, _ = await _enqueue(OWNER, raw=b"shared bytes")
        second, _, _ = await _enqueue(OTHER_OWNER, raw=b"shared bytes")
        return first["id"], second["id"], first["owner_id"], second["owner_id"]

    first_id, second_id, first_owner, second_owner = asyncio.run(scenario())
    assert first_id != second_id
    assert (first_owner, second_owner) == (OWNER, OTHER_OWNER)


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-012: checksum dedup links a source to a document owned by another workspace", strict=True)
def test_cross_workspace_duplicate_sources_have_consistent_document_binding(client):
    session = "cross-workspace-duplicate"
    owner = anonymous_owner(session)

    async def make_workspaces():
        first = await create_workspace(owner, "Duplicate A")
        second = await create_workspace(owner, "Duplicate B")
        return first, second

    workspace_a, workspace_b = asyncio.run(make_workspaces())
    first = _upload(client, session, b"same cross-workspace bytes", workspace_id=workspace_a)
    assert first.status_code == 202, first.text

    async def mark_ready():
        await execute("UPDATE documents SET status = 'ready' WHERE id = ?", (first.json()["document_id"],))

    asyncio.run(mark_ready())
    second = _upload(client, session, b"same cross-workspace bytes", workspace_id=workspace_b)
    assert second.status_code == 202, second.text

    async def bindings():
        return await fetch_all(
            """
            SELECT ws.workspace_id, ws.document_id, d.workspace_id AS document_workspace_id
            FROM workspace_sources ws
            JOIN documents d ON d.id = ws.document_id
            WHERE ws.workspace_id IN (?, ?)
            ORDER BY ws.workspace_id
            """,
            (workspace_a, workspace_b),
        )

    rows = asyncio.run(bindings())
    assert len(rows) == 2
    assert all(row["document_workspace_id"] in (None, row["workspace_id"]) for row in rows)


# ---------------------------------------------------------------------------
# Reprocessing, citations, and deletion


@pytest.mark.integration
@pytest.mark.p1
def test_reprocess_replaces_old_chunks_with_new_payload():
    async def scenario():
        await _seed_ready_with_job("reprocess-replace-doc", content="old replacement text")
        new_job = await _reprocess_with_payload("reprocess-replace-doc", OWNER, b"new replacement text")
        rows = await fetch_all(
            "SELECT content FROM document_chunks WHERE document_id = ? ORDER BY chunk_index",
            ("reprocess-replace-doc",),
        )
        document = await fetch_one("SELECT status, chunk_count FROM documents WHERE id = ?", ("reprocess-replace-doc",))
        return new_job, rows, document

    new_job, rows, document = asyncio.run(scenario())
    assert new_job["id"] != "reprocess-replace-doc-job"
    assert [row["content"] for row in rows] == ["new replacement text"]
    assert document["status"] == "ready"
    assert document["chunk_count"] == 1


@pytest.mark.integration
@pytest.mark.p1
def test_reprocess_preserves_historical_citation_snapshot():
    citation = {
        "chunk_id": "reprocess-citation-doc:0",
        "document_id": "reprocess-citation-doc",
        "excerpt": "old cited excerpt",
        "score": 0.75,
        "page_number": 1,
        "chunk_type": "text",
    }

    async def scenario():
        await _seed_ready_with_job("reprocess-citation-doc", content="old cited excerpt")
        await _insert_conversation(
            "reprocess-citation-doc",
            OWNER,
            "reprocess-citation-conversation",
            "reprocess-citation-message",
            sources=[citation],
        )
        await _reprocess_with_payload("reprocess-citation-doc", OWNER, b"new cited excerpt")
        row = await fetch_one("SELECT sources_json FROM messages WHERE id = ?", ("reprocess-citation-message",))
        return json.loads(row["sources_json"])

    assert asyncio.run(scenario()) == [citation]


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_delete_is_owner_scoped_and_cascades_all_document_dependents(client):
    session_a = "delete-owner-a"
    session_b = "delete-owner-b"
    owner_a = anonymous_owner(session_a)
    owner_b = anonymous_owner(session_b)

    async def seed():
        workspace_a = await create_workspace(owner_a, "Delete A")
        workspace_b = await create_workspace(owner_b, "Delete B")
        await _seed_ready_with_job("delete-doc-a", owner_a, workspace_id=workspace_a, job_id="delete-job-a")
        await _seed_ready_with_job("delete-doc-b", owner_b, workspace_id=workspace_b, job_id="delete-job-b")
        await _insert_conversation("delete-doc-a", owner_a, "delete-conversation-a", "delete-message-a", workspace_id=workspace_a)
        await _insert_conversation("delete-doc-b", owner_b, "delete-conversation-b", "delete-message-b", workspace_id=workspace_b)

    asyncio.run(seed())
    headers_a = {"X-Client-Session": session_a}
    headers_b = {"X-Client-Session": session_b}

    cross_owner = client.delete("/api/documents/delete-doc-a", headers=headers_b)
    assert cross_owner.status_code == 404
    deleted = client.delete("/api/documents/delete-doc-a", headers=headers_a)
    assert deleted.status_code == 200, deleted.text
    repeated = client.delete("/api/documents/delete-doc-a", headers=headers_a)
    assert repeated.status_code == 404

    async def counts(document_id: str, conversation_id: str):
        queries = {
            "document": ("SELECT COUNT(*) AS count FROM documents WHERE id = ?", (document_id,)),
            "jobs": ("SELECT COUNT(*) AS count FROM document_jobs WHERE document_id = ?", (document_id,)),
            "chunks": ("SELECT COUNT(*) AS count FROM document_chunks WHERE document_id = ?", (document_id,)),
            "conversations": ("SELECT COUNT(*) AS count FROM conversations WHERE document_id = ?", (document_id,)),
            "messages": ("SELECT COUNT(*) AS count FROM messages WHERE conversation_id = ?", (conversation_id,)),
            "sources": ("SELECT COUNT(*) AS count FROM workspace_sources WHERE document_id = ?", (document_id,)),
        }
        result = {}
        for name, (query, params) in queries.items():
            result[name] = (await fetch_one(query, params))["count"]
        return result

    remaining_a, remaining_b = asyncio.run(
        _gather_counts(counts, "delete-doc-a", "delete-conversation-a", "delete-doc-b", "delete-conversation-b")
    )
    assert remaining_a == {name: 0 for name in remaining_a}
    assert remaining_b == {name: 1 for name in remaining_b}


async def _gather_counts(counts, doc_a, conversation_a, doc_b, conversation_b):
    # Keep both reads in one event loop, matching the repository's DB fixture.
    return await counts(doc_a, conversation_a), await counts(doc_b, conversation_b)


# ---------------------------------------------------------------------------
# Retry, terminal cleanup, and vector replacement atomicity


@pytest.mark.integration
@pytest.mark.p0
def test_embedding_retry_is_not_due_then_due_success_clears_credentials():
    from unittest.mock import AsyncMock, patch

    async def scenario():
        document, queued, _ = await _enqueue(raw=b"retry embedding payload")
        claimed = await jobs.claim_next_job()
        assert claimed is not None
        with patch("backend.services.jobs.embed_texts", new=AsyncMock(side_effect=RuntimeError("temporary embedding failure"))):
            await jobs.process_job(claimed)
        scheduled = await fetch_one("SELECT * FROM document_jobs WHERE id = ?", (queued["id"],))
        assert scheduled["status"] == "queued"
        assert scheduled["next_retry_at"] is not None

        await execute("UPDATE document_jobs SET next_retry_at = ? WHERE id = ?", ("2999-01-01 00:00:00", queued["id"]))
        not_due = await jobs.claim_next_job()
        await execute("UPDATE document_jobs SET next_retry_at = ? WHERE id = ?", ("2000-01-01 00:00:00", queued["id"]))
        due = await jobs.claim_next_job()
        assert due is not None
        with patch("backend.services.jobs.embed_texts", new=AsyncMock(side_effect=_fake_embed)):
            await jobs.process_job(due)
        finished = await fetch_one("SELECT * FROM document_jobs WHERE id = ?", (queued["id"],))
        document_row = await fetch_one("SELECT status FROM documents WHERE id = ?", (document["id"],))
        return not_due, finished, document_row

    not_due, finished, document_row = asyncio.run(scenario())
    assert not_due is None
    assert finished["status"] == "ready"
    assert finished["attempt_count"] == 2
    assert finished["payload_bytes"] is None
    assert finished["provider_api_key"] is None
    assert finished["next_retry_at"] is None
    assert document_row["status"] == "ready"


@pytest.mark.integration
@pytest.mark.p0
def test_terminal_embedding_failure_clears_payload_and_provider_key_and_truncates_error():
    from unittest.mock import AsyncMock, patch

    async def scenario():
        _, queued, _ = await _enqueue(raw=b"terminal embedding payload")
        await execute("UPDATE document_jobs SET max_attempts = 1 WHERE id = ?", (queued["id"],))
        claimed = await jobs.claim_next_job()
        assert claimed is not None
        with patch("backend.services.jobs.embed_texts", new=AsyncMock(side_effect=RuntimeError("x" * 600))):
            await jobs.process_job(claimed)
        row = await fetch_one("SELECT * FROM document_jobs WHERE id = ?", (queued["id"],))
        document = await fetch_one("SELECT status FROM documents WHERE id = ?", (queued["document_id"],))
        return row, document

    row, document = asyncio.run(scenario())
    assert row["status"] == "error"
    assert bool(row["terminal"]) is True
    assert row["payload_bytes"] is None
    assert row["provider_api_key"] is None
    assert row["next_retry_at"] is None
    assert len(row["error_message"]) == 500
    assert document["status"] == "error"


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-001: chunk deletion precedes embedding-count validation", strict=True)
def test_vector_count_mismatch_preserves_previous_good_chunks():
    async def scenario():
        await seed_document(
            document_id="vector-count-doc",
            owner_id=OWNER,
            checksum="old-vector-count",
            status="ready",
            chunks=[ChunkSeed(content="previous good chunk", vector=vector(0))],
            with_source=False,
        )
        chunks = [ChunkPayload(chunk_index=0, content="new zero"), ChunkPayload(chunk_index=1, content="new one")]
        with pytest.raises(ValueError):
            await vectorstore.replace_chunks("vector-count-doc", OWNER, chunks, [vector(1)])
        return await fetch_all("SELECT content FROM document_chunks WHERE document_id = ?", ("vector-count-doc",))

    rows = asyncio.run(scenario())
    assert [row["content"] for row in rows] == ["previous good chunk"]


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-001: chunk deletion and insertion are not atomic", strict=True)
def test_vector_insert_failure_preserves_previous_good_chunks(monkeypatch):
    from unittest.mock import AsyncMock

    async def scenario():
        await seed_document(
            document_id="vector-insert-doc",
            owner_id=OWNER,
            checksum="old-vector-insert",
            status="ready",
            chunks=[ChunkSeed(content="previous good insert chunk", vector=vector(0))],
            with_source=False,
        )
        monkeypatch.setattr(vectorstore, "execute_many", AsyncMock(side_effect=RuntimeError("insert failed")))
        with pytest.raises(RuntimeError, match="insert failed"):
            await vectorstore.replace_chunks(
                "vector-insert-doc",
                OWNER,
                [ChunkPayload(chunk_index=0, content="replacement")],
                [vector(1)],
            )
        return await fetch_all("SELECT content FROM document_chunks WHERE document_id = ?", ("vector-insert-doc",))

    rows = asyncio.run(scenario())
    assert [row["content"] for row in rows] == ["previous good insert chunk"]


# ---------------------------------------------------------------------------
# URL fetching, SSRF, and refresh regressions


@pytest.mark.integration
@pytest.mark.p1
def test_url_html_extracts_visible_text_and_derives_title(monkeypatch):
    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8"})

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "public.test"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=(
                b"<html><head><title>Example title</title><style>hidden style</style></head>"
                b"<body><h1>Visible heading</h1><p>Visible URL body.</p>"
                b"<script>hidden script</script></body></html>"
            ),
        )

    _install_mock_transport(monkeypatch, handler)

    async def scenario():
        workspace_id = await create_workspace(OWNER, "URL HTML")
        source = await url_ingest.enqueue_url_source(
            workspace_id=workspace_id,
            owner_scope=OWNER,
            url="https://public.test/page",
            title=None,
            provider="openai",
            embedding_model=MODEL,
            provider_api_key=PROVIDER_KEY,
        )
        document = await fetch_one("SELECT * FROM documents WHERE id = ?", (source["document_id"],))
        return workspace_id, source, document

    workspace_id, source, document = asyncio.run(scenario())
    assert source["source_title"] == "Example title"
    assert source["workspace_id"] == workspace_id
    assert document["workspace_id"] == workspace_id
    payload = bytes(document["file_bytes"]).decode()
    assert "Visible heading" in payload and "Visible URL body" in payload
    assert "hidden script" not in payload and "hidden style" not in payload


@pytest.mark.integration
@pytest.mark.p0
def test_url_empty_html_is_rejected_without_creating_a_document(monkeypatch):
    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8"})
    _install_mock_transport(
        monkeypatch,
        lambda _request: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><script>hidden</script><style>hidden</style>   </html>",
        ),
    )

    async def scenario():
        workspace_id = await create_workspace(OWNER, "URL empty")
        with pytest.raises(url_ingest.UrlIngestError) as error:
            await url_ingest.enqueue_url_source(
                workspace_id=workspace_id,
                owner_scope=OWNER,
                url="https://public.test/empty",
                title=None,
                provider="openai",
                embedding_model=MODEL,
                provider_api_key=PROVIDER_KEY,
            )
        documents = await fetch_one("SELECT COUNT(*) AS count FROM documents")
        sources = await fetch_one("SELECT COUNT(*) AS count FROM workspace_sources")
        return error.value, documents["count"], sources["count"]

    error, document_count, source_count = asyncio.run(scenario())
    assert error.code == "URL_EMPTY_CONTENT"
    assert document_count == 0
    assert source_count == 0


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.8", "169.254.169.254", "::1", "fd00::1"])
def test_direct_ssrf_restricted_addresses_are_blocked(monkeypatch, ip):
    _install_fake_dns(monkeypatch, {"restricted.test": ip})
    request = httpx.Request("GET", "http://restricted.test/resource")
    with pytest.raises(RuntimeError, match="restricted network"):
        asyncio.run(prevent_ssrf_hook(request))


@pytest.mark.unit
@pytest.mark.p0
def test_direct_ssrf_mixed_dns_answers_are_blocked(monkeypatch):
    _install_fake_dns(monkeypatch, {"mixed.test": ["8.8.8.8", "127.0.0.1"]})
    request = httpx.Request("GET", "http://mixed.test/resource")
    with pytest.raises(RuntimeError, match="restricted network"):
        asyncio.run(prevent_ssrf_hook(request))


@pytest.mark.unit
@pytest.mark.p0
def test_public_to_restricted_redirect_is_blocked_before_request(monkeypatch):
    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8", "restricted.test": "127.0.0.1"})
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "public.test":
            return httpx.Response(302, headers={"location": "http://restricted.test/private"})
        return httpx.Response(200, content=b"must not be fetched")

    _install_mock_transport(monkeypatch, handler)
    with pytest.raises(url_ingest.UrlIngestError) as error:
        asyncio.run(url_ingest._fetch_url("http://public.test/start"))
    assert error.value.code == "URL_RESTRICTED_NETWORK"
    assert requested_hosts == ["public.test"]


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize(("extra", "expected_code"), [(0, None), (1, "URL_CONTENT_TOO_LARGE")])
def test_url_exact_size_limit_and_plus_one(monkeypatch, extra, expected_code):
    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8"})
    raw = b"x" * (url_ingest.MAX_URL_BYTES + extra)
    _install_mock_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, headers={"content-type": "text/plain"}, content=raw),
    )
    if expected_code is None:
        fetched, _content_type, _final_url = asyncio.run(url_ingest._fetch_url("https://public.test/exact"))
        assert len(fetched) == url_ingest.MAX_URL_BYTES
    else:
        with pytest.raises(url_ingest.UrlIngestError) as error:
            asyncio.run(url_ingest._fetch_url("https://public.test/over"))
        assert error.value.code == expected_code
        assert error.value.details["received_bytes"] == url_ingest.MAX_URL_BYTES + 1


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-013: URL size enforcement buffers the complete response first", strict=True)
def test_url_over_limit_stream_is_not_fully_buffered_before_rejection(monkeypatch):
    class TrackingStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]):
            self.chunks = chunks
            self.consumed = 0

        async def __aiter__(self):
            for chunk in self.chunks:
                self.consumed += len(chunk)
                yield chunk

    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8"})
    monkeypatch.setattr(url_ingest, "MAX_URL_BYTES", 8)
    stream = TrackingStream([b"12345678", b"9", b"unread-tail"])
    _install_mock_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, headers={"content-type": "text/plain"}, stream=stream),
    )
    with pytest.raises(url_ingest.UrlIngestError) as error:
        asyncio.run(url_ingest._fetch_url("https://public.test/stream"))
    assert error.value.code == "URL_CONTENT_TOO_LARGE"
    assert stream.consumed <= 9


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-013: an empty PDF payload reuses stale chunks and marks them ready", strict=True)
def test_empty_pdf_refresh_never_marks_stale_chunks_ready(monkeypatch):
    _install_fake_dns(monkeypatch, {"public.test": "8.8.8.8"})
    _install_mock_transport(
        monkeypatch,
        lambda _request: httpx.Response(200, headers={"content-type": "application/pdf"}, content=b""),
    )

    async def scenario():
        workspace_id = await create_workspace(OWNER, "Empty PDF refresh")
        await _seed_ready_with_job(
            "empty-pdf-doc",
            OWNER,
            content="stale PDF chunk",
            workspace_id=workspace_id,
            job_id="empty-pdf-old-job",
            with_source=False,
        )
        source = await workspace_service.create_source(
            workspace_id,
            source_type="url",
            source_title="Empty PDF",
            document_id="empty-pdf-doc",
            source_url="https://public.test/empty.pdf",
            mime_type="application/pdf",
            status="ready",
        )
        await url_ingest.refetch_url_source(
            workspace_id=workspace_id,
            owner_scope=OWNER,
            source=source,
            provider_api_key=PROVIDER_KEY,
        )
        job = await fetch_one(
            "SELECT * FROM document_jobs WHERE document_id = ? AND status = 'queued' "
            "ORDER BY created_at DESC LIMIT 1",
            ("empty-pdf-doc",),
        )
        assert job is not None
        from unittest.mock import AsyncMock, patch

        with patch("backend.services.jobs.embed_texts", new=AsyncMock(side_effect=_fake_embed)):
            await jobs.process_job(dict(job))
        document = await fetch_one("SELECT status, checksum FROM documents WHERE id = ?", ("empty-pdf-doc",))
        chunks = await fetch_all("SELECT content FROM document_chunks WHERE document_id = ?", ("empty-pdf-doc",))
        return document, chunks

    document, chunks = asyncio.run(scenario())
    empty_checksum = _checksum(b"")
    assert not (
        document["status"] == "ready"
        and document["checksum"] == empty_checksum
        and any("stale PDF chunk" in row["content"] for row in chunks)
    )


# ---------------------------------------------------------------------------
# Provider and declared-MIME security contracts


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-011: Vertex requires a browser key despite its service-credential contract", strict=True)
def test_vertex_search_uses_service_credentials_without_client_key():
    assert provider_requires_api_key("vertex_search") is False


@pytest.mark.integration
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-011: the accepted Vertex provider never reaches its worker dispatch", strict=True)
def test_vertex_job_dispatches_to_vertex_search_worker(monkeypatch):
    async def scenario():
        _, queued, _ = await _enqueue(
            raw=b"vertex payload",
            provider="vertex_search",
            model="vertex_search_managed",
        )
        claimed = await jobs.claim_next_job()
        assert claimed is not None
        called = False

        async def fake_vertex(*_args):
            nonlocal called
            called = True

        monkeypatch.setattr(jobs, "_process_vertex_search_job", fake_vertex)
        await jobs.process_job(claimed)
        return called

    assert asyncio.run(scenario()) is True


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-019: a declared MIME overrides the canonical text type", strict=True)
def test_declared_mime_cannot_turn_text_file_into_active_html():
    validated = validate_upload("note.txt", b"<script>alert(1)</script>", "text/html")
    assert validated.mime_type == "text/plain"


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-019: ALLOWED_FILE_TYPES is not consulted during validation", strict=True)
def test_allowed_file_types_configuration_is_enforced(monkeypatch):
    monkeypatch.setattr(settings, "allowed_file_types", ".txt")
    with pytest.raises(FileValidationError, match="Unsupported"):
        validate_upload("sheet.xlsx", b"PK\x03\x04fixture")
