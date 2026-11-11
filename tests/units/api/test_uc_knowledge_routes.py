"""Route contracts for the Knowledge Store UC Pages / Domains endpoints."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from api.routers.internal import domain as routes
from back.core.databricks.request_identity import (
    RequestIdentity,
    reset_request_identity,
    set_request_identity,
)
from back.core.errors import AuthorizationError, ValidationError
from back.core.databricks.knowledge import UCKnowledgeUnavailableError
from shared.fastapi import main as app_main

pytestmark = pytest.mark.unit

FOLDER, VERSION = "sales", "1"


class _Request:
    def __init__(self, body=None) -> None:
        self._body = body or {}

    async def json(self):
        return self._body


class _FakeClient:
    read_as = "user"

    def __init__(self) -> None:
        self.browse_calls = []

    def probe(self):
        return {"domains": "available", "pages": "not_enabled", "read_as": "user"}

    def list_domains(self):
        return [{"domain_id": "corp"}, {"domain_id": "fin", "parent_domain_id": "corp"}]

    def browse_pages(self, domain_id, include_drafts, include_subdomains):
        self.browse_calls.append((domain_id, include_drafts, include_subdomains))
        return [{"id": "p1", "title": "Revenue"}]


@pytest.fixture
def ctx(monkeypatch):
    domain = SimpleNamespace(
        uc_domain_folder=FOLDER, domain_folder=FOLDER, current_version=VERSION
    )
    client = _FakeClient()
    manager = MagicMock()
    manager.run_background_task.return_value = SimpleNamespace(id="task-1")
    monkeypatch.setattr(routes, "get_domain", lambda _m: domain)
    monkeypatch.setattr(routes, "_make_uc_knowledge_client", lambda *_a: client)
    monkeypatch.setattr(routes, "_make_document_parse_service", lambda *_a: MagicMock())
    monkeypatch.setattr(routes, "get_task_manager", lambda: manager)
    return SimpleNamespace(
        domain=domain, client=client, manager=manager, session=None, settings=None
    )


@pytest.mark.asyncio
async def test_availability_returns_probe_states(ctx):
    result = await routes.uc_knowledge_availability(ctx.session, ctx.settings)

    assert result == {
        "success": True,
        "domains": "available",
        "pages": "not_enabled",
        "read_as": "user",
    }


@pytest.mark.asyncio
async def test_domains_route_returns_nested_tree(ctx):
    result = await routes.list_uc_domains(ctx.session, ctx.settings)

    assert [n["id"] for n in result["domains"]] == ["corp"]
    assert result["domains"][0]["children"][0]["id"] == "fin"


@pytest.mark.asyncio
async def test_pages_route_forwards_options(ctx):
    result = await routes.list_uc_pages("fin", True, False, ctx.session, ctx.settings)

    assert result["pages"] == [{"id": "p1", "title": "Revenue"}]
    assert ctx.client.browse_calls == [("fin", True, False)]


@pytest.mark.asyncio
async def test_import_rejects_empty_selection(ctx):
    with pytest.raises(ValidationError):
        await routes.import_uc_knowledge(_Request({}), ctx.session, ctx.settings)

    ctx.manager.run_background_task.assert_not_called()


@pytest.mark.asyncio
async def test_import_starts_background_task(ctx):
    result = await routes.import_uc_knowledge(
        _Request({"domain_ids": ["fin"]}), ctx.session, ctx.settings
    )

    assert result["task_id"] == "task-1"
    kwargs = ctx.manager.run_background_task.call_args.kwargs
    assert kwargs["task_type"] == "knowledge_store_uc_import"
    assert kwargs["target"] is routes._run_uc_knowledge_task


@pytest.mark.asyncio
async def test_import_accepts_page_links_and_rejects_garbage(ctx):
    uuid = "0f1e2d3c-aaaa-4bbb-8ccc-1234567890ab"
    link = f"https://ws/discover/pages/{uuid}?o=1#x"

    result = await routes.import_uc_knowledge(
        _Request({"page_ids": [link]}), ctx.session, ctx.settings
    )
    assert result["task_id"] == "task-1"

    with pytest.raises(ValidationError) as exc:
        await routes.import_uc_knowledge(
            _Request({"page_ids": ["no such page!"]}), ctx.session, ctx.settings
        )
    assert "no such page!" in exc.value.message


@pytest.mark.asyncio
async def test_pages_route_surfaces_denied_listing_as_403(ctx):
    def _denied(*_a):
        raise AuthorizationError("denied")

    ctx.client.browse_pages = _denied

    with pytest.raises(AuthorizationError) as exc:
        await routes.list_uc_pages("fin", False, True, ctx.session, ctx.settings)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_domains_route_surfaces_manage_discover_denial(ctx):
    from back.core.databricks.knowledge import UCKnowledgeClient

    def _denied():
        raise AuthorizationError(UCKnowledgeClient.DENIED_DOMAINS)

    ctx.client.list_domains = _denied

    with pytest.raises(AuthorizationError) as exc:
        await routes.list_uc_domains(ctx.session, ctx.settings)
    assert exc.value.status_code == 403
    assert "MANAGE DISCOVER" in exc.value.message


@pytest.mark.asyncio
async def test_import_requires_a_saved_domain(ctx):
    ctx.domain.uc_domain_folder = ""
    ctx.domain.domain_folder = ""

    with pytest.raises(ValidationError):
        await routes.import_uc_knowledge(
            _Request({"domain_ids": ["fin"]}), ctx.session, ctx.settings
        )


@pytest.mark.asyncio
async def test_refresh_starts_background_task(ctx):
    result = await routes.refresh_uc_knowledge(ctx.session, ctx.settings)

    assert result["task_id"] == "task-1"
    kwargs = ctx.manager.run_background_task.call_args.kwargs
    assert kwargs["task_type"] == "knowledge_store_uc_refresh"


def test_uc_import_and_refresh_are_status_gated_writes():
    assert app_main._is_status_gated_edit("/domain/documents/uc/import", "POST")
    assert app_main._is_status_gated_edit("/domain/documents/uc/refresh", "POST")
    assert not app_main._is_status_gated_edit("/domain/documents/uc/domains", "GET")


def test_client_factory_sends_the_forwarded_user_token(monkeypatch):
    auth = SimpleNamespace(
        is_app_mode=True, host="https://ws", get_oauth_token=lambda: "sp-token"
    )
    monkeypatch.setattr(
        routes, "get_databricks_client", lambda *_a: SimpleNamespace(auth=auth)
    )
    token = set_request_identity(RequestIdentity(email="u@x", user_token="obo"))
    try:
        client = routes._make_uc_knowledge_client(None, None)
    finally:
        reset_request_identity(token)

    assert [(name, fn()) for name, fn in client._credentials] == [
        ("user", "obo"),
        ("app", "sp-token"),
    ]


def test_client_factory_requires_databricks_configuration(monkeypatch):
    monkeypatch.setattr(routes, "get_databricks_client", lambda *_a: None)

    with pytest.raises(ValidationError):
        routes._make_uc_knowledge_client(None, None)


def _manager(monkeypatch, cancelled=False):
    manager = MagicMock()
    manager.is_cancelled.return_value = cancelled
    monkeypatch.setattr(routes, "get_task_manager", lambda: manager)
    return manager


def test_worker_completes_with_summary_and_reports_progress(monkeypatch):
    manager = _manager(monkeypatch)

    def run(progress, cancelled):
        progress(1, 2, "uc-page-a.md")
        return {"message": "1 imported."}

    routes._run_uc_knowledge_task(SimpleNamespace(id="t"), run, "Import from UC Pages")

    manager.update_progress.assert_called_once_with(
        "t", 50, "Import from UC Pages: 1/2 (uc-page-a.md)"
    )
    manager.complete_task.assert_called_once_with(
        "t", result={"message": "1 imported."}, message="1 imported."
    )


def test_worker_fails_with_safe_message_on_domain_error(monkeypatch):
    manager = _manager(monkeypatch)

    def run(progress, cancelled):
        raise UCKnowledgeUnavailableError("pages")

    routes._run_uc_knowledge_task(SimpleNamespace(id="t"), run, "Import")

    manager.fail_task.assert_called_once_with(
        "t", "The Knowledge Pages API is not enabled in this workspace."
    )


def test_worker_does_not_complete_a_cancelled_task(monkeypatch):
    manager = _manager(monkeypatch, cancelled=True)

    routes._run_uc_knowledge_task(
        SimpleNamespace(id="t"), lambda p, c: {"message": "x"}, "Import"
    )

    manager.complete_task.assert_not_called()
