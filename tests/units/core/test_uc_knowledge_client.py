"""UCKnowledgeClient: pagination, not-enabled mapping, user -> app fallback."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest
import requests

from back.core.databricks.knowledge import (
    UCKnowledgeClient,
    UCKnowledgeUnavailableError,
)
from back.core.errors import AuthorizationError, InfrastructureError, NotFoundError

pytestmark = pytest.mark.unit

HOST = "https://ws.example.com"
NOT_ENABLED = {
    "error_code": "NOT_FOUND",
    "message": "The Knowledge Pages public API is not enabled on this deployment.",
}


class _Response:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self._body = body
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class _FakeHTTP:
    """Records GETs and answers through ``handler(url, params, token)``."""

    def __init__(self, handler: Callable[[str, Dict[str, Any], str], _Response]):
        self.handler = handler
        self.calls: List[Dict[str, Any]] = []

    def get(self, url, headers=None, params=None, timeout=None):
        token = headers["Authorization"].removeprefix("Bearer ")
        self.calls.append({"url": url, "params": dict(params or {}), "token": token})
        return self.handler(url, dict(params or {}), token)


def _client(handler, identities=("user", "app")) -> tuple:
    http = _FakeHTTP(handler)
    credentials = [(name, (lambda n=name: f"{n}-token")) for name in identities]
    return UCKnowledgeClient(HOST, credentials, http=http), http


def test_list_domains_follows_every_page_token():
    pages = {
        None: {"domains": [{"domain_id": "a"}], "next_page_token": "t2"},
        "t2": {"domains": [{"domain_id": "b"}], "next_page_token": "t3"},
        "t3": {"domains": [{"domain_id": "c"}]},
    }
    client, http = _client(lambda url, p, t: _Response(200, pages[p.get("page_token")]))

    domains = client.list_domains()

    assert [d["domain_id"] for d in domains] == ["a", "b", "c"]
    assert [c["params"].get("page_token") for c in http.calls] == [None, "t2", "t3"]
    assert all(c["url"] == f"{HOST}/api/2.0/domains" for c in http.calls)


def test_list_pages_sends_domain_and_state_filter():
    client, http = _client(lambda url, p, t: _Response(200, {"pages": []}))

    client.list_pages("domains/fin", "PUBLISHED")

    params = http.calls[0]["params"]
    assert params["filter"] == 'domain = "domains/fin" AND state = "PUBLISHED"'
    assert params["page_size"] == 100


def test_list_pages_without_state_sends_domain_only():
    client, http = _client(lambda url, p, t: _Response(200, {"pages": []}))

    client.list_pages("fin")

    assert http.calls[0]["params"]["filter"] == 'domain = "domains/fin"'


def test_not_enabled_message_maps_to_unavailable_without_fallback():
    client, http = _client(lambda url, p, t: _Response(404, NOT_ENABLED))

    with pytest.raises(UCKnowledgeUnavailableError) as exc:
        client.get_page("pages/p1")

    assert exc.value.api == "pages"
    assert exc.value.status_code == 503
    assert [c["token"] for c in http.calls] == ["user-token"]


def test_unavailable_error_code_is_stable_for_the_ui():
    from back.core.errors import OntoBricksError

    code = OntoBricksError.error_code_from_class(UCKnowledgeUnavailableError)
    assert code == "ucknowledge_unavailable"


def test_user_auth_failure_falls_back_to_app_identity():
    def handler(url, params, token):
        if token == "user-token":
            return _Response(403, {"error_code": "PERMISSION_DENIED", "message": "scope"})
        return _Response(200, {"name": "pages/p1", "display_name": "Revenue"})

    client, http = _client(handler)

    page = client.get_page("p1")

    assert page["display_name"] == "Revenue"
    assert [c["token"] for c in http.calls] == ["user-token", "app-token"]
    assert client.read_as == "app"


def test_fallback_is_per_call_and_user_token_is_tried_again():
    def handler(url, params, token):
        if token == "user-token":
            return _Response(401, {"message": "invalid scope"})
        return _Response(200, {"domains": []})

    client, http = _client(handler)
    client.list_domains()
    client.list_domains()

    assert [c["token"] for c in http.calls] == [
        "user-token",
        "app-token",
        "user-token",
        "app-token",
    ]
    assert client.read_as == "app"


def test_denied_page_list_does_not_stop_user_page_reads():
    def handler(url, params, token):
        if url.endswith("/knowledge/pages"):
            if token == "user-token":
                return _Response(403, {"error_code": "PERMISSION_DENIED"})
            return _Response(200, {"pages": []})
        return _Response(200, {"name": "pages/p1"})

    client, http = _client(handler)
    client.list_pages("fin")
    client.get_page("p1")

    assert [c["token"] for c in http.calls] == ["user-token", "app-token", "user-token"]
    assert client.read_as == "mixed"


def test_read_as_is_user_when_only_the_user_answered():
    client, _ = _client(lambda url, p, t: _Response(200, {"domains": []}))
    client.list_domains()
    assert client.read_as == "user"


def test_later_list_pages_stay_on_the_identity_that_answered_first():
    pages = {
        None: {"domains": [{"domain_id": "a"}], "next_page_token": "t2"},
        "t2": {"domains": [{"domain_id": "b"}]},
    }

    def handler(url, params, token):
        if token == "user-token":
            return _Response(403, {"message": "denied"})
        return _Response(200, pages[params.get("page_token")])

    client, http = _client(handler)
    client.list_domains()

    assert [c["token"] for c in http.calls] == ["user-token", "app-token", "app-token"]


def test_not_found_does_not_trigger_fallback():
    client, http = _client(lambda url, p, t: _Response(404, {"message": "nope"}))

    with pytest.raises(NotFoundError):
        client.get_domain("domains/gone")

    assert len(http.calls) == 1
    assert client.read_as == "user"


def test_404_on_a_list_call_means_api_unavailable():
    client, _ = _client(lambda url, p, t: _Response(404, {"message": "no route"}))

    with pytest.raises(UCKnowledgeUnavailableError) as exc:
        client.list_domains()

    assert exc.value.api == "domains"


def test_all_identities_denied_raises_authorization_error():
    client, http = _client(lambda url, p, t: _Response(403, {"message": "denied"}))

    with pytest.raises(AuthorizationError):
        client.get_page("p1")

    assert len(http.calls) == 2


def test_server_error_maps_to_infrastructure_error():
    client, _ = _client(lambda url, p, t: _Response(500, {"message": "boom"}))

    with pytest.raises(InfrastructureError):
        client.get_page("p1")


def test_network_error_maps_to_infrastructure_error():
    def handler(url, params, token):
        raise requests.exceptions.ConnectionError("down")

    client, _ = _client(handler)

    with pytest.raises(InfrastructureError):
        client.list_domains()


def test_missing_asset_link_list_endpoint_maps_to_unavailable():
    body = {
        "error_code": "ENDPOINT_NOT_FOUND",
        "message": "No API found for 'GET /knowledge/pages/p1/asset-link-categories/SOURCE/asset-links'",
    }
    client, http = _client(lambda url, p, t: _Response(404, body))

    with pytest.raises(UCKnowledgeUnavailableError):
        client.list_asset_links("pages/p1", "SOURCE")

    assert len(http.calls) == 1


def test_asset_link_denial_never_moves_client_to_app_identity():
    client, http = _client(lambda url, p, t: _Response(403, {"message": "denied"}))

    with pytest.raises(AuthorizationError):
        client.list_asset_links("pages/p1", "SOURCE")

    assert len(http.calls) == 1
    assert client.read_as == "user"
    assert http.calls[0]["url"].endswith(
        "/api/2.0/knowledge/pages/p1/asset-link-categories/SOURCE/asset-links"
    )


def test_browse_pages_filters_out_subdomain_pages_and_sorts_by_title():
    body = {
        "pages": [
            {"name": "pages/2", "display_name": "zeta", "domain": "domains/fin"},
            {"name": "pages/3", "display_name": "Other", "domain": "domains/fin-ap"},
            {"name": "pages/1", "display_name": "Alpha", "domain": "domains/fin"},
        ]
    }
    client, _ = _client(lambda url, p, t: _Response(200, body))

    pages = client.browse_pages("fin", include_drafts=False, include_subdomains=False)

    assert [p["id"] for p in pages] == ["1", "2"]


def test_probe_reports_pages_not_enabled_while_domains_answer():
    def handler(url, params, token):
        if url.endswith("/domains"):
            return _Response(200, {"domains": [{"domain_id": "fin"}]})
        return _Response(400, NOT_ENABLED)

    client, http = _client(handler)

    result = client.probe()

    assert result == {"domains": "available", "pages": "not_enabled", "read_as": "user"}
    assert http.calls[1]["params"]["filter"] == 'domain = "domains/fin"'


def test_for_caller_in_app_mode_tries_user_token_then_service_principal():
    auth = SimpleNamespace(
        is_app_mode=True,
        host=HOST,
        get_oauth_token=lambda: "sp-token",
        get_bearer_token=lambda: "configured-token",
    )

    client = UCKnowledgeClient.for_caller(auth, "obo-token")

    assert [(n, f()) for n, f in client._credentials] == [
        ("user", "obo-token"),
        ("app", "sp-token"),
    ]


def test_for_caller_in_app_mode_without_user_token_uses_app_only():
    auth = SimpleNamespace(is_app_mode=True, host=HOST, get_oauth_token=lambda: "sp")

    client = UCKnowledgeClient.for_caller(auth, "")

    assert client.read_as == "app"


def test_for_caller_outside_app_mode_uses_configured_credentials():
    auth = SimpleNamespace(
        is_app_mode=False, host=HOST, get_bearer_token=lambda: "pat-token"
    )

    client = UCKnowledgeClient.for_caller(auth, "ignored")

    assert [(n, f()) for n, f in client._credentials] == [("user", "pat-token")]
