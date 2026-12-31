"""Shared deterministic fixtures for the critical-path test suite.

Only test code lives here. Database helpers use the same disposable backend as
the existing suite; provider and HTTP boundaries remain the caller's responsibility.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

import backend.database as database_module
from backend.auth import create_session
from backend.database import execute
from backend.services import workspace_service
from backend.services.anon_scope import anon_owner_id
from backend.services.embedding_spec import EMBEDDING_DIMENSIONS
from backend.settings import settings
from backend.tests.dbcompat import VECTOR_COLUMN, vector_value

PROVIDER_KEY = "test-provider-key"
EMBEDDING_MODEL = "text-embedding-3-small"


@dataclass(frozen=True)
class ChunkSeed:
    content: str
    vector: Sequence[float]
    page_number: int | None = None
    chunk_id: str | None = None
    chunk_type: str = "text"
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class SeededDocument:
    document_id: str
    source_id: str | None
    owner_id: str
    workspace_id: str | None


@dataclass(frozen=True)
class UserSession:
    user_id: str
    email: str
    token: str

    @property
    def owner_id(self) -> str:
        return f"user:{self.user_id}"

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "X-Provider-Api-Key": PROVIDER_KEY,
        }


def run(coro):
    """Run one async fixture with fresh loop-bound database state.

    ``database._init_lock`` is loop-affine in production and is not reset by
    ``close_db``. Reset it only in this test helper so one test's contended
    loop cannot strand the next test's barrier.
    """
    database_module._init_lock = asyncio.Lock()
    try:
        return asyncio.run(coro)
    finally:
        database_module._init_lock = asyncio.Lock()


def session_headers(session: str, *, provider_key: str | None = PROVIDER_KEY) -> dict[str, str]:
    headers = {"X-Client-Session": session}
    if provider_key is not None:
        headers["X-Provider-Api-Key"] = provider_key
    return headers


def anonymous_owner(session: str) -> str:
    return anon_owner_id(session)


def vector(index: int = 0, *, dimensions: int = EMBEDDING_DIMENSIONS) -> list[float]:
    """Return a deterministic one-hot vector with a stable cosine ordering."""
    if dimensions <= 0:
        raise ValueError("dimensions must be positive")
    result = [0.0] * dimensions
    result[index % dimensions] = 1.0
    return result


async def create_workspace(owner_id: str, name: str = "Critical workspace") -> str:
    workspace = await workspace_service.create_workspace(
        owner_id,
        name=name,
        description="critical-path test fixture",
        visibility="shared",
    )
    return workspace["id"]


async def insert_chunk(
    *,
    document_id: str,
    owner_id: str,
    index: int,
    seed: ChunkSeed,
) -> str:
    chunk_id = seed.chunk_id or f"{document_id}:{index}"
    vector_placeholder = "?::vector" if settings.using_postgres else "?"
    await execute(
        f"""
        INSERT INTO document_chunks
            (id, document_id, owner_id, chunk_index, content, page_number,
             chunk_type, metadata_json, {VECTOR_COLUMN})
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, {vector_placeholder})
        """,
        (
            chunk_id,
            document_id,
            owner_id,
            index,
            seed.content,
            seed.page_number,
            seed.chunk_type,
            json.dumps(seed.metadata) if seed.metadata is not None else None,
            vector_value(seed.vector),
        ),
    )
    return chunk_id


async def seed_document(
    *,
    owner_id: str,
    workspace_id: str | None = None,
    document_id: str | None = None,
    filename: str = "fixture.txt",
    checksum: str | None = None,
    provider: str = "openai",
    embedding_model: str = EMBEDDING_MODEL,
    status: str = "ready",
    chunks: Sequence[ChunkSeed] = (),
    with_source: bool = True,
) -> SeededDocument:
    document_id = document_id or str(uuid.uuid4())
    checksum = checksum or f"checksum-{document_id}"
    raw = "\n\n".join(chunk.content for chunk in chunks).encode("utf-8")
    await execute(
        """
        INSERT INTO documents
            (id, owner_id, filename, provider, embedding_model, mime_type,
             checksum, file_bytes, chunk_count, file_size, status, workspace_id)
        VALUES (?, ?, ?, ?, ?, 'text/plain', ?, ?, ?, ?, ?, ?)
        """,
        (
            document_id,
            owner_id,
            filename,
            provider,
            embedding_model,
            checksum,
            raw,
            len(chunks),
            len(raw),
            status,
            workspace_id,
        ),
    )
    for index, chunk in enumerate(chunks):
        await insert_chunk(
            document_id=document_id,
            owner_id=owner_id,
            index=index,
            seed=chunk,
        )

    source_id = None
    if workspace_id and with_source:
        source_id = str(uuid.uuid4())
        await execute(
            """
            INSERT INTO workspace_sources
                (id, workspace_id, source_type, document_id, source_title,
                 mime_type, status)
            VALUES (?, ?, 'file', ?, ?, 'text/plain', ?)
            """,
            (source_id, workspace_id, document_id, filename, status),
        )
    return SeededDocument(document_id, source_id, owner_id, workspace_id)


async def seed_user_session(
    email: str,
    *,
    user_id: str | None = None,
    role: str = "user",
    is_active: bool = True,
) -> UserSession:
    """Seed a user without PBKDF2 cost and issue a real hashed DB session."""
    user_id = user_id or str(uuid.uuid4())
    await execute(
        """
        INSERT INTO users
            (id, email, password_hash, role, is_active, is_verified)
        VALUES (?, ?, 'test-only-not-a-password', ?, ?, TRUE)
        """,
        (user_id, email.strip().lower(), role, is_active),
    )
    token = await create_session(
        user_id,
        user_agent="critical-tests",
        ip_address="127.0.0.1",
        ttl_hours=1,
    )
    return UserSession(user_id, email.strip().lower(), token)


def parse_sse(body: str | bytes) -> list[tuple[str, Any]]:
    """Parse backend SSE frames into (event, JSON-or-text data) pairs."""
    text = body.decode("utf-8") if isinstance(body, bytes) else body
    events: list[tuple[str, Any]] = []
    for frame in text.replace("\r\n", "\n").split("\n\n"):
        if not frame.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        if not data_lines:
            continue
        raw = "\n".join(data_lines)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = raw
        events.append((event, data))
    return events
