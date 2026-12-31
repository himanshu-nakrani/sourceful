"""Critical authentication, workspace RBAC, and credential-boundary tests."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from backend import auth as auth_module
from backend.database import execute, fetch_one
from backend.routers import chat as chat_router
from backend.services import agent, agent_tools, workspace_members
from backend.services.provider_auth import (
    normalize_provider_api_key,
    provider_requires_api_key,
)
from backend.settings import settings
from backend.tests.critical_helpers import (
    ChunkSeed,
    UserSession,
    create_workspace,
    run,
    seed_document,
    seed_user_session,
    vector,
)

SENTINEL = "sk-SENTINEL-NEVER-LOG"


def _assert_secret_absent(value: object, location: str) -> None:
    """Fail without pytest's quadratic diff on large log/response strings."""
    if SENTINEL in str(value):
        pytest.fail(f"provider key leaked in {location}", pytrace=False)


READ_ROUTES = (
    "list",
    "get",
    "my-role",
    "sources",
    "source",
    "members",
    "sync-runs",
)


@dataclass(frozen=True)
class WorkspaceEnv:
    owner: UserSession
    viewer: UserSession
    editor: UserSession
    admin: UserSession
    outsider: UserSession
    workspace_id: str
    document_id: str
    source_id: str

    def session(self, role: str) -> UserSession:
        return getattr(self, role)


@dataclass(frozen=True)
class RemovedMemberEnv:
    base: WorkspaceEnv
    document_id: str
    conversation_id: str
    message_id: str


@pytest.fixture
def workspace_env(client) -> WorkspaceEnv:
    async def seed() -> WorkspaceEnv:
        owner = await seed_user_session(
            "owner@critical.test", user_id="critical-auth-owner"
        )
        viewer = await seed_user_session(
            "viewer@critical.test", user_id="critical-auth-viewer"
        )
        editor = await seed_user_session(
            "editor@critical.test", user_id="critical-auth-editor"
        )
        admin = await seed_user_session(
            "workspace-admin@critical.test", user_id="critical-auth-admin"
        )
        outsider = await seed_user_session(
            "outsider@critical.test", user_id="critical-auth-outsider"
        )
        workspace_id = await create_workspace(
            owner.owner_id, name="Critical shared workspace"
        )
        for session, role in (
            (viewer, "viewer"),
            (editor, "editor"),
            (admin, "admin"),
        ):
            await workspace_members.add_member(
                workspace_id, user_id=session.user_id, role=role
            )
        document = await seed_document(
            owner_id=owner.owner_id,
            workspace_id=workspace_id,
            document_id="critical-auth-document",
            filename="shared.txt",
            chunks=(
                ChunkSeed(
                    content="The shared launch code is cobalt.",
                    vector=vector(0),
                    chunk_id="critical-auth-chunk",
                ),
            ),
        )
        assert document.source_id is not None
        return WorkspaceEnv(
            owner=owner,
            viewer=viewer,
            editor=editor,
            admin=admin,
            outsider=outsider,
            workspace_id=workspace_id,
            document_id=document.document_id,
            source_id=document.source_id,
        )

    return run(seed())


@pytest.fixture
def removed_member_env(client, workspace_env: WorkspaceEnv) -> RemovedMemberEnv:
    document_id = "critical-removed-document"
    conversation_id = "critical-removed-conversation"
    message_id = "critical-removed-message"

    async def seed() -> str:
        await seed_document(
            owner_id=workspace_env.viewer.owner_id,
            workspace_id=workspace_env.workspace_id,
            document_id=document_id,
            filename="removed-member.txt",
            chunks=(
                ChunkSeed(
                    content="The removed member still must not read this.",
                    vector=vector(0),
                    chunk_id="critical-removed-chunk",
                ),
            ),
        )
        await execute(
            """
            INSERT INTO conversations
                (id, owner_id, document_id, title, workspace_id)
            VALUES (?, ?, ?, 'removed member conversation', ?)
            """,
            (
                conversation_id,
                workspace_env.viewer.owner_id,
                document_id,
                workspace_env.workspace_id,
            ),
        )
        await execute(
            """
            INSERT INTO messages
                (id, owner_id, conversation_id, role, content)
            VALUES (?, ?, ?, 'user', 'original question')
            """,
            (
                message_id,
                workspace_env.viewer.owner_id,
                conversation_id,
            ),
        )
        member = await fetch_one(
            "SELECT id FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
            (workspace_env.workspace_id, workspace_env.viewer.user_id),
        )
        assert member is not None
        return member["id"]

    member_id = run(seed())
    removed = client.delete(
        f"/api/workspaces/{workspace_env.workspace_id}/members/{member_id}",
        headers=_bearer_headers(workspace_env.owner),
    )
    assert removed.status_code == 204, removed.text
    assert _membership(workspace_env, workspace_env.viewer.user_id) is None
    return RemovedMemberEnv(workspace_env, document_id, conversation_id, message_id)


def _membership(env: WorkspaceEnv, user_id: str) -> dict[str, Any] | None:
    return run(
        fetch_one(
            "SELECT * FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
            (env.workspace_id, user_id),
        )
    )


def _read_path(env: WorkspaceEnv, route: str) -> str:
    base = f"/api/workspaces/{env.workspace_id}"
    return {
        "list": "/api/workspaces",
        "get": base,
        "my-role": f"{base}/my-role",
        "sources": f"{base}/sources",
        "source": f"{base}/sources/{env.source_id}",
        "members": f"{base}/members",
        "sync-runs": f"{base}/sources/{env.source_id}/sync-runs",
    }[route]


def _assert_read_payload(
    response, env: WorkspaceEnv, route: str, role: str | None
) -> None:
    assert response.status_code == 200, response.text
    payload = response.json()
    if route == "list":
        assert env.workspace_id in {w["id"] for w in payload["workspaces"]}
    elif route == "get":
        assert payload["id"] == env.workspace_id
    elif route == "my-role":
        assert payload["role"] == role
    elif route == "sources":
        assert env.source_id in {s["id"] for s in payload["sources"]}
    elif route == "source":
        assert payload["id"] == env.source_id
    elif route == "members":
        assert env.viewer.user_id in {m["user_id"] for m in payload["members"]}
    elif route == "sync-runs":
        assert payload["runs"] == []


def _chat_counts() -> dict[str, int]:
    async def counts() -> dict[str, int]:
        result = {}
        for table in ("conversations", "messages", "document_jobs"):
            row = await fetch_one(f"SELECT COUNT(*) AS n FROM {table}")
            assert row is not None
            result[table] = int(row["n"])
        return result

    return run(counts())


def _mock_chat_generation(monkeypatch) -> tuple[AsyncMock, AsyncMock]:
    embed = AsyncMock(return_value=vector(0))
    generate = AsyncMock(return_value="The launch code is cobalt [1].")
    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(chat_router, "create_openai_text", generate)
    monkeypatch.setattr(settings, "retrieval_agent_enabled", False)
    monkeypatch.setattr(settings, "groundedness_verifier_enabled", False)
    return embed, generate


def _chat_body(env: WorkspaceEnv) -> dict[str, Any]:
    return {
        "provider": "openai",
        "model": "gpt-4o-mini",
        "question": "What is the launch code?",
        "workspace_id": env.workspace_id,
    }


def _bearer_headers(session: UserSession) -> dict[str, str]:
    """Return only real Bearer auth, independently of helper defaults."""
    return {"Authorization": f"Bearer {session.token}"}


def _provider_headers(session: UserSession, key: str = SENTINEL) -> dict[str, str]:
    return {**_bearer_headers(session), "X-Provider-Api-Key": key}


def _jwt(payload: dict[str, Any]) -> str:
    def encode(value: dict[str, Any]) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'RS256', 'typ': 'JWT'})}.{encode(payload)}.forged-signature"


def _google_claims(email: str = "google-user@critical.test") -> dict[str, Any]:
    return {
        "iss": "https://accounts.google.com",
        "aud": settings.google_oauth_client_id,
        "exp": 4_000_000_000,
        "email": email,
        "email_verified": True,
    }


def _mock_google_token_endpoint(monkeypatch, id_token: str) -> None:
    class TokenResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, str]:
            return {"id_token": id_token}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return TokenResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)


def _user_and_session_counts() -> tuple[int, int]:
    async def counts() -> tuple[int, int]:
        users = await fetch_one("SELECT COUNT(*) AS n FROM users")
        sessions = await fetch_one("SELECT COUNT(*) AS n FROM auth_sessions")
        assert users is not None and sessions is not None
        return int(users["n"]), int(sessions["n"])

    return run(counts())


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("route", READ_ROUTES)
def test_owner_workspace_read_matrix(client, workspace_env, route):
    response = client.get(
        _read_path(workspace_env, route), headers=_bearer_headers(workspace_env.owner)
    )
    _assert_read_payload(response, workspace_env, route, "owner")


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("role", ("viewer", "editor", "admin"))
@pytest.mark.parametrize("route", READ_ROUTES)
@pytest.mark.xfail(reason="BUG-007: workspace read routes use owner scope instead of membership RBAC", strict=True)
def test_member_workspace_read_matrix(client, workspace_env, role, route):
    session = workspace_env.session(role)
    response = client.get(_read_path(workspace_env, route), headers=_bearer_headers(session))
    _assert_read_payload(response, workspace_env, route, role)


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("route", READ_ROUTES)
def test_outsider_workspace_read_matrix(client, workspace_env, route):
    response = client.get(
        _read_path(workspace_env, route), headers=_bearer_headers(workspace_env.outsider)
    )
    if route == "list":
        assert response.status_code == 200, response.text
        assert workspace_env.workspace_id not in {
            w["id"] for w in response.json()["workspaces"]
        }
    else:
        assert response.status_code == 404, response.text


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("role", ("viewer", "editor", "admin", "owner"))
def test_workspace_member_chat_uses_shared_documents(
    client, workspace_env, monkeypatch, role
):
    embed, generate = _mock_chat_generation(monkeypatch)
    session = workspace_env.session(role)
    response = client.post(
        "/api/chat", json=_chat_body(workspace_env), headers=_provider_headers(session)
    )
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "The launch code is cobalt [1]."
    assert embed.await_count >= 1
    assert generate.await_count >= 1
    conversation = run(
        fetch_one(
            "SELECT owner_id, workspace_id FROM conversations WHERE id = ?",
            (response.json()["conversation_id"],),
        )
    )
    assert conversation is not None
    assert conversation["owner_id"] == session.owner_id
    assert conversation["workspace_id"] == workspace_env.workspace_id


@pytest.mark.contract
@pytest.mark.p0
def test_outsider_chat_is_denied_without_provider_calls_or_writes(
    client, workspace_env, monkeypatch
):
    embed, generate = _mock_chat_generation(monkeypatch)
    before = _chat_counts()
    response = client.post(
        "/api/chat",
        json=_chat_body(workspace_env),
        headers=_provider_headers(workspace_env.outsider),
    )
    assert response.status_code == 404, response.text
    assert _chat_counts() == before
    embed.assert_not_awaited()
    generate.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-007: editor RBAC is followed by an owner-only document lookup", strict=True)
def test_editor_can_reprocess_shared_source(client, workspace_env):
    before = _chat_counts()["document_jobs"]
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/sources/{workspace_env.source_id}/reprocess",
        headers=_provider_headers(workspace_env.editor),
    )
    assert response.status_code == 202, response.text
    assert _chat_counts()["document_jobs"] == before + 1


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-007: shared-workspace ingest rejects a non-owner editor", strict=True)
def test_editor_can_ingest_into_shared_workspace(client, workspace_env):
    response = client.post(
        "/api/ingest",
        data={
            "provider": "openai",
            "embedding_model": "text-embedding-3-small",
            "workspace_id": workspace_env.workspace_id,
        },
        files={"file": ("editor.txt", b"editor shared ingest", "text/plain")},
        headers=_provider_headers(workspace_env.editor),
    )
    assert response.status_code == 202, response.text
    document_id = response.json()["document_id"]
    document = run(fetch_one("SELECT * FROM documents WHERE id = ?", (document_id,)))
    assert document is not None
    assert document["owner_id"] == workspace_env.editor.owner_id
    assert document["workspace_id"] == workspace_env.workspace_id
    source = run(
        fetch_one(
            "SELECT id FROM workspace_sources WHERE workspace_id = ? AND document_id = ?",
            (workspace_env.workspace_id, document_id),
        )
    )
    assert source is not None


@pytest.mark.contract
@pytest.mark.p0
def test_viewer_cannot_reprocess_shared_source(client, workspace_env):
    before = _chat_counts()
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/sources/{workspace_env.source_id}/reprocess",
        headers=_provider_headers(workspace_env.viewer),
    )
    assert response.status_code == 403, response.text
    assert _chat_counts() == before


@pytest.mark.contract
@pytest.mark.p0
def test_admin_can_add_workspace_member(client, workspace_env):
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/members",
        json={"user_id": workspace_env.outsider.user_id, "role": "viewer"},
        headers=_bearer_headers(workspace_env.admin),
    )
    assert response.status_code == 201, response.text
    assert response.json()["role"] == "viewer"
    assert _membership(workspace_env, workspace_env.outsider.user_id) is not None


@pytest.mark.contract
@pytest.mark.p0
def test_admin_can_update_workspace_member(client, workspace_env):
    member = _membership(workspace_env, workspace_env.viewer.user_id)
    assert member is not None
    response = client.patch(
        f"/api/workspaces/{workspace_env.workspace_id}/members/{member['id']}",
        json={"role": "editor"},
        headers=_bearer_headers(workspace_env.admin),
    )
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "editor"
    assert _membership(workspace_env, workspace_env.viewer.user_id)["role"] == "editor"


@pytest.mark.contract
@pytest.mark.p0
def test_admin_can_remove_workspace_member(client, workspace_env):
    member = _membership(workspace_env, workspace_env.editor.user_id)
    assert member is not None
    response = client.delete(
        f"/api/workspaces/{workspace_env.workspace_id}/members/{member['id']}",
        headers=_bearer_headers(workspace_env.admin),
    )
    assert response.status_code == 204, response.text
    assert _membership(workspace_env, workspace_env.editor.user_id) is None


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("role", ("viewer", "editor", "outsider"))
def test_non_admin_cannot_add_workspace_member(client, workspace_env, role):
    session = workspace_env.session(role)
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/members",
        json={"user_id": workspace_env.outsider.user_id, "role": "viewer"},
        headers=_bearer_headers(session),
    )
    assert response.status_code == (404 if role == "outsider" else 403), response.text
    assert _membership(workspace_env, workspace_env.outsider.user_id) is None


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("role", ("viewer", "editor"))
@pytest.mark.parametrize("operation", ("update", "remove"))
def test_non_admin_cannot_change_existing_membership(
    client, workspace_env, role, operation
):
    member = _membership(workspace_env, workspace_env.viewer.user_id)
    assert member is not None
    path = f"/api/workspaces/{workspace_env.workspace_id}/members/{member['id']}"
    session = workspace_env.session(role)
    if operation == "update":
        response = client.patch(path, json={"role": "admin"}, headers=_bearer_headers(session))
    else:
        response = client.delete(path, headers=_bearer_headers(session))
    assert response.status_code == 403, response.text
    unchanged = _membership(workspace_env, workspace_env.viewer.user_id)
    assert unchanged is not None and unchanged["role"] == "viewer"


@pytest.mark.contract
@pytest.mark.p0
def test_owner_can_update_workspace_settings(client, workspace_env):
    response = client.patch(
        f"/api/workspaces/{workspace_env.workspace_id}",
        json={"name": "Owner renamed workspace"},
        headers=_bearer_headers(workspace_env.owner),
    )
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "Owner renamed workspace"


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("role", ("viewer", "editor", "admin", "outsider"))
def test_non_owner_cannot_update_workspace_settings(client, workspace_env, role):
    response = client.patch(
        f"/api/workspaces/{workspace_env.workspace_id}",
        json={"name": "Unauthorized rename"},
        headers=_bearer_headers(workspace_env.session(role)),
    )
    assert response.status_code in {403, 404}, response.text
    workspace = run(
        fetch_one(
            "SELECT name FROM workspaces WHERE id = ?", (workspace_env.workspace_id,)
        )
    )
    assert workspace is not None and workspace["name"] == "Critical shared workspace"


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("actor", ("admin", "owner"))
@pytest.mark.xfail(reason="BUG-018: member APIs allow additional effective workspace owners", strict=True)
def test_owner_role_cannot_be_assigned_when_adding_member(client, workspace_env, actor):
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/members",
        json={"user_id": workspace_env.outsider.user_id, "role": "owner"},
        headers=_bearer_headers(workspace_env.session(actor)),
    )
    assert response.status_code in {400, 403, 422}, response.text
    assert _membership(workspace_env, workspace_env.outsider.user_id) is None


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("actor", ("admin", "owner"))
@pytest.mark.xfail(reason="BUG-018: member promotion can grant the owner role", strict=True)
def test_owner_role_cannot_be_assigned_by_promoting_member(client, workspace_env, actor):
    member = _membership(workspace_env, workspace_env.viewer.user_id)
    assert member is not None
    response = client.patch(
        f"/api/workspaces/{workspace_env.workspace_id}/members/{member['id']}",
        json={"role": "owner"},
        headers=_bearer_headers(workspace_env.session(actor)),
    )
    assert response.status_code in {400, 403, 422}, response.text
    unchanged = _membership(workspace_env, workspace_env.viewer.user_id)
    assert unchanged is not None and unchanged["role"] == "viewer"


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("actor", ("admin", "owner"))
@pytest.mark.xfail(reason="BUG-018: invitations can grant the owner role", strict=True)
def test_owner_role_cannot_be_assigned_through_invitation(client, workspace_env, actor):
    response = client.post(
        f"/api/workspaces/{workspace_env.workspace_id}/invitations",
        json={"email": workspace_env.outsider.email, "role": "owner"},
        headers=_bearer_headers(workspace_env.session(actor)),
    )
    assert response.status_code in {400, 403, 422}, response.text
    invitation = run(
        fetch_one(
            "SELECT id FROM workspace_invitations WHERE workspace_id = ? AND email = ?",
            (workspace_env.workspace_id, workspace_env.outsider.email),
        )
    )
    assert invitation is None


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-021: direct-document chat omits the workspace RBAC check after member removal", strict=True)
def test_removed_member_direct_document_chat_is_denied_without_side_effects(
    client, removed_member_env, monkeypatch
):
    env = removed_member_env.base
    embed, generate = _mock_chat_generation(monkeypatch)
    before = _chat_counts()
    response = client.post(
        "/api/chat",
        json={
            "provider": "openai",
            "model": "gpt-4o-mini",
            "question": "read after removal",
            "document_id": removed_member_env.document_id,
        },
        headers=_provider_headers(env.viewer),
    )
    assert response.status_code in {403, 404}, response.text
    assert _chat_counts() == before
    embed.assert_not_awaited()
    generate.assert_not_awaited()


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-021: direct-document streaming omits the workspace RBAC check after member removal", strict=True)
def test_removed_member_direct_document_stream_is_denied_without_side_effects(
    client, removed_member_env, monkeypatch
):
    env = removed_member_env.base
    embed = AsyncMock(return_value=vector(0))
    stream_calls = []

    async def fake_stream(*args, **kwargs):
        stream_calls.append((args, kwargs))
        yield "must not stream"

    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(chat_router, "stream_openai_text", fake_stream)
    monkeypatch.setattr(settings, "retrieval_agent_enabled", False)
    before = _chat_counts()
    response = client.post(
        "/api/chat/stream",
        json={
            "provider": "openai",
            "model": "gpt-4o-mini",
            "question": "stream after removal",
            "document_id": removed_member_env.document_id,
        },
        headers=_provider_headers(env.viewer),
    )
    assert response.status_code in {403, 404}, response.text
    assert _chat_counts() == before
    embed.assert_not_awaited()
    assert stream_calls == []


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-021: rerun has no workspace-role check after member removal", strict=True)
def test_removed_member_rerun_is_denied_without_side_effects(
    client, removed_member_env, monkeypatch
):
    env = removed_member_env.base
    embed, generate = _mock_chat_generation(monkeypatch)
    before = _chat_counts()
    response = client.post(
        "/api/chat/rerun",
        json={
            "provider": "openai",
            "model": "gpt-4o-mini",
            "document_id": removed_member_env.document_id,
            "conversation_id": removed_member_env.conversation_id,
            "message_id": removed_member_env.message_id,
        },
        headers=_provider_headers(env.viewer),
    )
    assert response.status_code in {403, 404}, response.text
    assert _chat_counts() == before
    embed.assert_not_awaited()
    generate.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-018: invitation acceptance ignores expires_at", strict=True)
def test_expired_invitation_cannot_create_membership(client, workspace_env):
    async def scenario():
        invitation = await workspace_members.create_invitation(
            workspace_env.workspace_id,
            email=workspace_env.outsider.email,
            role="viewer",
            invited_by=workspace_env.owner.user_id,
            expires_in_days=1,
        )
        await execute(
            "UPDATE workspace_invitations SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", invitation["id"]),
        )
        result = await workspace_members.accept_invitation(
            invitation["token"], user_id=workspace_env.outsider.user_id
        )
        return result

    assert run(scenario()) is None
    assert _membership(workspace_env, workspace_env.outsider.user_id) is None


@pytest.mark.integration
@pytest.mark.p1
def test_accepted_invitation_replay_does_not_duplicate_membership(
    client, workspace_env
):
    async def scenario():
        invitation = await workspace_members.create_invitation(
            workspace_env.workspace_id,
            email=workspace_env.outsider.email,
            invited_by=workspace_env.owner.user_id,
        )
        first = await workspace_members.accept_invitation(
            invitation["token"], user_id=workspace_env.outsider.user_id
        )
        await workspace_members.accept_invitation(
            invitation["token"], user_id=workspace_env.outsider.user_id
        )
        rows = await workspace_members.list_members(workspace_env.workspace_id)
        return first, rows

    first, rows = run(scenario())
    assert first is not None
    assert sum(r["user_id"] == workspace_env.outsider.user_id for r in rows) == 1


@pytest.mark.contract
@pytest.mark.p1
def test_signup_rejects_short_password(client):
    response = client.post(
        "/api/auth/signup", json={"email": "short@critical.test", "password": "short"}
    )
    assert response.status_code == 422, response.text


@pytest.mark.contract
@pytest.mark.p1
def test_signup_rejects_normalized_duplicate_email(client, monkeypatch):
    run(seed_user_session("duplicate@critical.test", user_id="critical-duplicate"))
    monkeypatch.setattr(auth_module, "hash_password", lambda password: "cheap-test-hash")
    response = client.post(
        "/api/auth/signup",
        json={"email": " Duplicate@Critical.Test ", "password": "long-enough-password"},
    )
    assert response.status_code == 409, response.text


@pytest.mark.contract
@pytest.mark.p0
def test_seeded_bearer_session_authenticates_me(client):
    session = run(
        seed_user_session("bearer@critical.test", user_id="critical-bearer")
    )
    response = client.get("/api/auth/me", headers=_bearer_headers(session))
    assert response.status_code == 200, response.text
    assert response.json()["id"] == session.user_id
    assert response.json()["email"] == session.email
    row = run(
        fetch_one(
            "SELECT token_hash FROM auth_sessions WHERE user_id = ?", (session.user_id,)
        )
    )
    assert row is not None
    assert row["token_hash"] == hashlib.sha256(session.token.encode()).hexdigest()
    assert session.token not in row["token_hash"]


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("state", ("expired", "revoked", "disabled", "unknown"))
def test_invalid_bearer_sessions_are_rejected(client, state):
    session = run(
        seed_user_session(
            f"{state}@critical.test",
            user_id=f"critical-session-{state}",
            is_active=state != "disabled",
        )
    )
    if state == "expired":
        run(
            execute(
                "UPDATE auth_sessions SET expires_at = ? WHERE user_id = ?",
                ("2000-01-01T00:00:00+00:00", session.user_id),
            )
        )
    elif state == "revoked":
        run(auth_module.revoke_session(session.token))
    headers = (
        {"Authorization": "Bearer definitely-not-a-session"}
        if state == "unknown"
        else _bearer_headers(session)
    )
    response = client.get("/api/auth/me", headers=headers)
    assert response.status_code == 401, response.text
    assert response.json()["code"] == "AUTH_REQUIRED"


@pytest.mark.contract
@pytest.mark.p1
def test_logout_revokes_presented_bearer_session(client):
    session = run(seed_user_session("logout@critical.test", user_id="critical-logout"))
    response = client.post("/api/auth/logout", headers=_bearer_headers(session))
    assert response.status_code == 200, response.text
    me = client.get("/api/auth/me", headers=_bearer_headers(session))
    assert me.status_code == 401, me.text


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-008: the Google callback accepts an ID token without verifying its signature", strict=True)
def test_google_callback_rejects_forged_jwt_signature(client, monkeypatch):
    claims = _google_claims("forged@critical.test")
    _mock_google_token_endpoint(monkeypatch, _jwt(claims))
    before = _user_and_session_counts()
    response = client.post(
        "/api/auth/google/callback",
        json={"code": "mock-code", "redirect_uri": "https://app.critical.test/callback"},
    )
    assert response.status_code in {401, 502}, response.text
    assert _user_and_session_counts() == before


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-008: the Google callback accepts an ID token with no expiry claim", strict=True)
def test_google_callback_rejects_missing_expiry_claim(client, monkeypatch):
    claims = _google_claims("missing-exp@critical.test")
    del claims["exp"]
    _mock_google_token_endpoint(monkeypatch, _jwt(claims))
    before = _user_and_session_counts()
    response = client.post(
        "/api/auth/google/callback",
        json={"code": "mock-code", "redirect_uri": "https://app.critical.test/callback"},
    )
    assert response.status_code in {401, 502}, response.text
    assert _user_and_session_counts() == before


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.parametrize("claim", ("iss", "aud", "email", "email_verified"))
def test_google_callback_rejects_missing_identity_claims(client, monkeypatch, claim):
    claims = _google_claims(f"missing-{claim}@critical.test")
    del claims[claim]
    _mock_google_token_endpoint(monkeypatch, _jwt(claims))
    before = _user_and_session_counts()
    response = client.post(
        "/api/auth/google/callback",
        json={"code": "mock-code", "redirect_uri": "https://app.critical.test/callback"},
    )
    assert response.status_code in {400, 401, 502}, response.text
    assert _user_and_session_counts() == before


@pytest.mark.unit
@pytest.mark.p1
def test_provider_key_normalization_and_standard_provider_requirement():
    assert normalize_provider_api_key(f"  {SENTINEL}\n") == SENTINEL
    assert normalize_provider_api_key(None) == ""
    assert provider_requires_api_key("openai")
    assert provider_requires_api_key("gemini")


@pytest.mark.unit
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-011: provider_requires_api_key unconditionally returns True", strict=True)
def test_vertex_provider_uses_service_credentials_without_browser_key():
    assert not provider_requires_api_key("vertex_search")


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p1
@pytest.mark.xfail(reason="BUG-011: Vertex ingest rejects service-credential authentication without a browser key", strict=True)
def test_vertex_ingest_does_not_require_browser_provider_key(client, workspace_env):
    response = client.post(
        "/api/ingest",
        data={
            "provider": "vertex_search",
            "embedding_model": "vertex-service-embedding",
            "workspace_id": workspace_env.workspace_id,
        },
        files={"file": ("vertex.txt", b"vertex service credentials", "text/plain")},
        headers=_bearer_headers(workspace_env.owner),
    )
    assert response.status_code == 202, response.text
    assert response.json()["job_id"]


@pytest.mark.unit
@pytest.mark.p0
def test_provider_key_absent_from_planner_schemas_messages_and_empty_trace(
    monkeypatch, caplog
):
    planner_messages = []
    planner_keys = []

    async def fake_planner(**kwargs):
        planner_messages.extend(kwargs["messages"])
        planner_keys.append(kwargs["api_key"])
        return '{"action":"answer"}'

    async def no_fallback(**kwargs):
        return None

    monkeypatch.setattr(agent, "_call_planner", fake_planner)
    monkeypatch.setattr(agent, "_fallback_search", no_fallback)
    result = run(
        agent.run_agent(
            question="question",
            owner_id="user:planner",
            provider="openai",
            provider_api_key=SENTINEL,
            chat_model="gpt-4o-mini",
            embedding_model="text-embedding-3-small",
            primary_document_id="doc-1",
            allowed_document_ids=["doc-1"],
            top_k=3,
        )
    )
    visible = json.dumps(
        {
            "schemas": agent_tools.tool_schemas_for_planner(),
            "messages": planner_messages,
            "trace": result.stages.get("tool_trace"),
            "logs": caplog.text,
        },
        default=str,
    )
    assert planner_keys == [SENTINEL]
    _assert_secret_absent(visible, "planner-visible data or logs")


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-009: raw tool arguments retain and reflect the provider key", strict=True)
def test_provider_key_is_not_retained_in_tool_args_traces_or_followup_messages(
    monkeypatch, caplog
):
    planner_messages = []

    async def fake_planner(**kwargs):
        planner_messages.extend(kwargs["messages"])
        if len(planner_messages) == 2:
            return json.dumps(
                {
                    "action": "call_tool",
                    "tool": "list_documents",
                    "args": {"provider_api_key": SENTINEL},
                }
            )
        return '{"action":"answer"}'

    async def no_fallback(**kwargs):
        return None

    monkeypatch.setattr(agent, "_call_planner", fake_planner)
    monkeypatch.setattr(agent, "_fallback_search", no_fallback)
    result = run(
        agent.run_agent(
            question="question",
            owner_id="user:planner",
            provider="openai",
            provider_api_key=SENTINEL,
            chat_model="gpt-4o-mini",
            embedding_model="text-embedding-3-small",
            primary_document_id="doc-1",
            allowed_document_ids=["doc-1"],
            top_k=3,
        )
    )
    visible = json.dumps(
        {
            "schemas": agent_tools.tool_schemas_for_planner(),
            "messages": planner_messages,
            "trace": result.stages.get("tool_trace"),
            "logs": caplog.text,
        },
        default=str,
    )
    _assert_secret_absent(visible, "planner-visible data or logs")


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-009: raw provider exception text returns the key in chat errors", strict=True)
def test_provider_key_is_redacted_from_chat_error_response_and_logs(
    client, workspace_env, monkeypatch, caplog
):
    embed = AsyncMock(side_effect=RuntimeError(f"provider rejected {SENTINEL}"))
    monkeypatch.setattr(chat_router, "embed_query", embed)
    monkeypatch.setattr(settings, "retrieval_agent_enabled", False)
    response = client.post(
        "/api/chat",
        json=_chat_body(workspace_env),
        headers=_provider_headers(workspace_env.owner),
    )
    assert response.status_code == 502, response.text
    _assert_secret_absent(response.text, "the HTTP response")
    _assert_secret_absent(caplog.text, "captured logs")


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
def test_provider_key_absent_from_ingest_job_responses_and_app_request_logs(
    client, workspace_env, caplog
):
    response = client.post(
        "/api/ingest",
        data={
            "provider": "openai",
            "embedding_model": "text-embedding-3-small",
            "workspace_id": workspace_env.workspace_id,
        },
        files={"file": ("secret.txt", b"provider key response test", "text/plain")},
        headers=_provider_headers(workspace_env.owner),
    )
    assert response.status_code == 202, response.text
    _assert_secret_absent(response.text, "the HTTP response")
    job = client.get(
        f"/api/jobs/{response.json()['job_id']}", headers=_bearer_headers(workspace_env.owner)
    )
    assert job.status_code == 200, job.text
    _assert_secret_absent(job.text, "the job response")
    app_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("ragapp", "httpx"))
    )
    _assert_secret_absent(app_logs, "application and request logs")


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-009: DEBUG SQL parameter logging exposes temporary job keys when DEBUG is enabled", strict=True)
def test_provider_key_is_redacted_from_debug_sql_parameter_logs(client, workspace_env, caplog):
    caplog.set_level(logging.DEBUG, logger="aiosqlite")
    response = client.post(
        "/api/ingest",
        data={
            "provider": "openai",
            "embedding_model": "text-embedding-3-small",
            "workspace_id": workspace_env.workspace_id,
        },
        files={"file": ("secret.txt", b"provider key response test", "text/plain")},
        headers=_provider_headers(workspace_env.owner),
    )
    assert response.status_code == 202, response.text
    sql_logs = "\n".join(
        record.getMessage() for record in caplog.records if record.name == "aiosqlite"
    )
    _assert_secret_absent(sql_logs, "DEBUG SQL parameter logs")


@pytest.mark.integration
@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-009: Gemini model discovery places the provider key in the URL query", strict=True)
def test_gemini_model_discovery_does_not_put_provider_key_in_url(
    client, workspace_env, monkeypatch, caplog
):
    urls = []
    request_headers = []

    class ModelsResponse:
        status_code = 200

        def json(self):
            return {"models": []}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, **kwargs):
            urls.append(str(url))
            request_headers.append(kwargs.get("headers", {}))
            return ModelsResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    response = client.get(
        "/api/models?provider=gemini",
        headers=_provider_headers(workspace_env.owner),
    )
    assert response.status_code == 200, response.text
    assert urls
    _assert_secret_absent(urls, "model-discovery URLs")
    assert any(SENTINEL in str(value) for headers in request_headers for value in headers.values())
    _assert_secret_absent(response.text, "the HTTP response")
    _assert_secret_absent(caplog.text, "captured logs")


@pytest.mark.contract
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-022: superuser email normalization is asymmetric", strict=True)
def test_mixed_case_superuser_email_remains_protected(client, monkeypatch):
    monkeypatch.setattr(settings, "default_superuser_email", "Root@Critical.Test")
    root = run(
        seed_user_session(
            "root@critical.test", user_id="critical-root", role="admin"
        )
    )
    response = client.patch(
        f"/api/users/{root.user_id}", json={"role": "user"}, headers=_bearer_headers(root)
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "SUPERUSER_PROTECTED"
    user = run(fetch_one("SELECT role FROM users WHERE id = ?", (root.user_id,)))
    assert user is not None and user["role"] == "admin"
