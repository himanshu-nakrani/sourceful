"""Critical connector credential-safety and workspace-isolation contracts."""

from __future__ import annotations

import logging

import httpx
import pytest

import backend.connectors.registry as registry_module
import backend.connectors.store as store_module
from backend.connectors.base import ConnectorConfig
from backend.connectors.confluence import ConfluenceConnector
from backend.connectors.notion import NotionConnector
from backend.database import execute
from backend.tests.critical_helpers import create_workspace, run


_CREDENTIAL_SENTINEL = "credential-sentinel-7f3a9"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _assert_credential_absent(value: object, location: str) -> None:
    if _CREDENTIAL_SENTINEL in str(value):
        pytest.fail(f"connector credential leaked in {location}", pytrace=False)


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.parametrize("source_type", ["notion", "confluence"])
@pytest.mark.xfail(reason="BUG-009: connector error responses reflect credential sentinels", strict=True)
def test_connection_errors_do_not_reflect_credentials(monkeypatch, source_type):
    def handler(request):
        return httpx.Response(
            500, text=f"provider echoed {_CREDENTIAL_SENTINEL}"
        )

    def client_factory(*args, **kwargs):
        kwargs.pop("event_hooks", None)  # Keep the MockTransport fully offline.
        return _REAL_ASYNC_CLIENT(
            *args, transport=httpx.MockTransport(handler), **kwargs
        )

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    if source_type == "notion":
        connector = NotionConnector(
            ConnectorConfig(
                id="notion-redaction",
                source_type="notion",
                workspace_id="ws-redaction",
                credentials={"integration_token": _CREDENTIAL_SENTINEL},
            )
        )
    else:
        connector = ConfluenceConnector(
            ConnectorConfig(
                id="confluence-redaction",
                source_type="confluence",
                workspace_id="ws-redaction",
                credentials={
                    "base_url": "https://example.atlassian.net",
                    "username": "user@example.com",
                    "api_token": _CREDENTIAL_SENTINEL,
                },
            )
        )

    ok, error = run(connector.test_connection())

    assert not ok
    assert error is not None and "500" in error
    _assert_credential_absent(error, "the connection error")


@pytest.mark.unit
@pytest.mark.p0
@pytest.mark.xfail(reason="BUG-009: connector registry logs include raw credential exceptions", strict=True)
def test_registry_load_logs_do_not_contain_credentials(monkeypatch, caplog):
    config = ConnectorConfig(
        id="broken-connector",
        source_type="notion",
        workspace_id="ws-redaction",
        credentials={"integration_token": _CREDENTIAL_SENTINEL},
    )

    async def fake_get_workspace_connectors(workspace_id, enabled_only=False):
        assert workspace_id == "ws-redaction"
        assert enabled_only is True
        return [config]

    def fail_load(connector_config):
        raise RuntimeError(f"provider rejected {_CREDENTIAL_SENTINEL}")

    monkeypatch.setattr(
        store_module, "get_workspace_connectors", fake_get_workspace_connectors
    )
    monkeypatch.setattr(registry_module, "get_connector", fail_load)
    caplog.set_level(logging.WARNING, logger="ragapp.connectors")

    loaded = run(
        registry_module.ConnectorRegistry().load_for_workspace("ws-redaction")
    )

    assert loaded == []
    _assert_credential_absent(caplog.text, "captured logs")


@pytest.mark.integration
@pytest.mark.p0
def test_malformed_connector_row_is_isolated_without_secret_logs(caplog):
    caplog.set_level(logging.WARNING, logger="ragapp.connectors")

    async def scenario():
        workspace_id = await create_workspace(
            "anon:connector-malformed-rows", name="Connector malformed rows"
        )
        rows = [
            (
                "connector-malformed",
                '{"integration_token": "' + _CREDENTIAL_SENTINEL + '"',
                "2026-01-01T00:00:00+00:00",
            ),
            (
                "connector-good",
                "{}",
                "2026-01-01T00:00:01+00:00",
            ),
        ]
        for connector_id, options, created_at in rows:
            await execute(
                """
                INSERT INTO connectors
                    (id, workspace_id, source_type, name, enabled,
                     credentials_encrypted, options, created_at)
                VALUES (?, ?, 'notion', ?, TRUE, NULL, ?, ?)
                """,
                (connector_id, workspace_id, connector_id, options, created_at),
            )
        configs = await store_module.get_workspace_connectors(
            workspace_id, enabled_only=True
        )
        return workspace_id, configs

    workspace_id, configs = run(scenario())

    assert [config.id for config in configs] == ["connector-good"]
    assert configs[0].workspace_id == workspace_id
    _assert_credential_absent(caplog.text, "captured logs")


@pytest.mark.integration
@pytest.mark.p1
def test_registry_reload_preserves_other_workspace_connectors():
    async def scenario():
        workspace_a = await create_workspace(
            "anon:registry-scope-a", name="Registry scope A"
        )
        workspace_b = await create_workspace(
            "anon:registry-scope-b", name="Registry scope B"
        )
        for connector_id, workspace_id, source_type, created_at in [
            (
                "registry-a",
                workspace_a,
                "notion",
                "2026-01-01T00:00:00+00:00",
            ),
            (
                "registry-b",
                workspace_b,
                "s3",
                "2026-01-01T00:00:01+00:00",
            ),
        ]:
            await execute(
                """
                INSERT INTO connectors
                    (id, workspace_id, source_type, name, enabled,
                     credentials_encrypted, options, created_at)
                VALUES (?, ?, ?, ?, TRUE, NULL, '{}', ?)
                """,
                (connector_id, workspace_id, source_type, connector_id, created_at),
            )

        registry = registry_module.ConnectorRegistry()
        loaded_a = await registry.load_for_workspace(workspace_a)
        loaded_b = await registry.load_for_workspace(workspace_b)
        initial_all = {
            connector.config.id: connector.config.workspace_id
            for connector in registry.all()
        }
        await registry.load_for_workspace(workspace_a)
        reloaded_all = {
            connector.config.id: connector.config.workspace_id
            for connector in registry.all()
        }
        return (
            workspace_a,
            workspace_b,
            [connector.config.id for connector in loaded_a],
            [connector.config.id for connector in loaded_b],
            initial_all,
            reloaded_all,
        )

    workspace_a, workspace_b, loaded_a, loaded_b, initial_all, reloaded_all = run(
        scenario()
    )

    assert loaded_a == ["registry-a"]
    assert loaded_b == ["registry-b"]
    assert initial_all == {"registry-a": workspace_a, "registry-b": workspace_b}
    assert reloaded_all == initial_all
