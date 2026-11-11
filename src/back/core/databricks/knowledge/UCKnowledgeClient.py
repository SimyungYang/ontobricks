"""Read-only REST client for Unity Catalog Domains and Knowledge Pages (Beta).

``databricks-sdk`` has no client for these surfaces yet, so this class calls
the documented REST endpoints directly:

* ``GET /api/2.0/domains`` and ``GET /api/2.0/domains/{id}``
* ``GET /api/2.0/knowledge/pages`` and ``GET /api/2.0/knowledge/pages/{id}``
* ``GET /api/2.0/knowledge/pages/{id}/asset-link-categories/{category}/asset-links``
  (not documented as a list call, so it is best-effort)

Credentials are tried in order on every call. In a Databricks App the first
one is the end user's forwarded token and the second the app service
principal: a 401/403 from the user token (Apps user scopes do not cover these
APIs, and listing a domain's pages needs domain admin rights) makes only that
call retry with the app identity. :attr:`read_as` reports which identities
actually answered (``"user"``, ``"app"`` or ``"mixed"``).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import requests

from back.core.databricks.constants import (
    _REQUEST_TIMEOUT,
    UC_DOMAINS_PATH,
    UC_KNOWLEDGE_PAGES_PATH,
)
from back.core.databricks.knowledge.UCKnowledgeUnavailableError import (
    UCKnowledgeUnavailableError,
)
from back.core.errors import (
    AuthorizationError,
    InfrastructureError,
    NotFoundError,
    ValidationError,
)
from back.core.logging import get_logger
from shared.config.constants import HTTP_USER_AGENT

logger = get_logger(__name__)

Credential = Tuple[str, Callable[[], str]]


class _AuthRejected(Exception):
    """Internal signal: the current identity got 401/403."""

    def __init__(self, status: int, code: str = "", message: str = "") -> None:
        super().__init__(status)
        self.status = status
        self.code = code
        self.message = message

    def describe(self, identity: str) -> str:
        """Operator-facing summary (UC error code + message, never a token)."""
        parts = [f"HTTP {self.status} as {identity}", self.code, self.message[:300]]
        return ": ".join(p for p in parts if p)


class UCKnowledgeClient:
    """Read UC Domains, Knowledge Pages and page asset links over REST."""

    IDENTITY_USER = "user"
    IDENTITY_APP = "app"
    IDENTITY_MIXED = "mixed"
    PAGE_SIZE = 100
    MAX_LIST_REQUESTS = 200
    ASSET_LINK_CATEGORIES = ("SOURCE", "RELATED_ASSETS")
    STATE_PUBLISHED = "PUBLISHED"
    STATE_DRAFT = "DRAFT"

    def __init__(
        self,
        host: str,
        credentials: Sequence[Credential],
        *,
        timeout: int = _REQUEST_TIMEOUT,
        http: Any = None,
    ) -> None:
        if not credentials:
            raise ValidationError("No Databricks credentials for the Knowledge API")
        self._host = (host or "").rstrip("/")
        self._credentials: List[Credential] = list(credentials)
        self._answered: Set[str] = set()
        self._timeout = timeout
        self._http = http or requests

    @classmethod
    def for_caller(cls, auth: Any, user_token: str = "") -> "UCKnowledgeClient":
        """Build a client for the current caller from a ``DatabricksAuth``.

        App mode: the forwarded user token first (when present), then the
        app service principal. Local / PAT / CLI mode: the configured
        credentials only.
        """
        if auth.is_app_mode:
            credentials: List[Credential] = []
            if user_token:
                credentials.append((cls.IDENTITY_USER, lambda: user_token))
            credentials.append((cls.IDENTITY_APP, auth.get_oauth_token))
        else:
            credentials = [(cls.IDENTITY_USER, auth.get_bearer_token)]
        return cls(auth.host, credentials)

    @property
    def read_as(self) -> str:
        """Identities that answered so far: ``"user"``, ``"app"`` or ``"mixed"``.

        Before any successful call it is the first identity that will be tried.
        """
        if len(self._answered) > 1:
            return self.IDENTITY_MIXED
        if self._answered:
            return next(iter(self._answered))
        return self._credentials[0][0]

    # -- domains -----------------------------------------------------

    def list_domains(self) -> List[Dict[str, Any]]:
        """Return every domain visible to the caller (all hierarchy levels)."""
        return self._list_all(UC_DOMAINS_PATH, "domains", {}, api="domains")

    def get_domain(self, domain_id: str) -> Dict[str, Any]:
        """Return one domain; raise ``NotFoundError`` when it is gone."""
        return self._get(
            f"{UC_DOMAINS_PATH}/{self.resource_id(domain_id)}", {}, api="domains"
        )

    # -- pages -------------------------------------------------------

    def list_pages(
        self, domain_id: str, state: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Return page metadata of a domain and its subdomains.

        ``state`` filters on ``PUBLISHED`` / ``DRAFT``; ``None`` returns both.
        """
        clauses = [f'domain = "domains/{self.resource_id(domain_id)}"']
        if state:
            clauses.append(f'state = "{state}"')
        params = {"filter": " AND ".join(clauses)}
        return self._list_all(UC_KNOWLEDGE_PAGES_PATH, "pages", params, api="pages")

    def browse_pages(
        self, domain_id: str, include_drafts: bool, include_subdomains: bool
    ) -> List[Dict[str, Any]]:
        """Title-sorted page summaries of a domain for the picker UI (no body)."""
        state = None if include_drafts else self.STATE_PUBLISHED
        bare = self.resource_id(domain_id)
        summaries = [
            {
                "id": self.resource_id(page.get("name", "")),
                "name": page.get("name", ""),
                "title": page.get("display_name") or "Untitled page",
                "description": page.get("description", ""),
                "state": page.get("state", ""),
                "domain_id": self.resource_id(page.get("domain", "")),
                "update_time": page.get("update_time", ""),
            }
            for page in self.list_pages(bare, state)
        ]
        if not include_subdomains:
            summaries = [s for s in summaries if s["domain_id"] == bare]
        return sorted(summaries, key=lambda s: str(s["title"]).lower())

    def get_page(self, page_id: str) -> Dict[str, Any]:
        """Return one page with its Markdown body; ``NotFoundError`` if gone."""
        return self._get(
            f"{UC_KNOWLEDGE_PAGES_PATH}/{self.resource_id(page_id)}", {}, api="pages"
        )

    def list_asset_links(self, page_id: str, category: str) -> List[Dict[str, Any]]:
        """Return the asset links of one page category (may raise when unsupported)."""
        path = (
            f"{UC_KNOWLEDGE_PAGES_PATH}/{self.resource_id(page_id)}"
            f"/asset-link-categories/{category}/asset-links"
        )
        return self._list_all(
            path, "asset_links", {}, api="pages", allow_fallback=False
        )

    # -- availability --------------------------------------------------

    def probe(self) -> Dict[str, Any]:
        """Check whether the Domains and Pages APIs answer for this caller.

        Pages are probed through the first visible domain, because an
        unfiltered page list needs account-wide Manage Discover rights.
        """
        result: Dict[str, Any] = {"domains": "available", "pages": "unknown"}
        try:
            first = self._get(
                UC_DOMAINS_PATH, {"page_size": 1}, api="domains", list_call=True
            )
        except UCKnowledgeUnavailableError:
            result["domains"] = "not_enabled"
            first = {}
        except AuthorizationError:
            result["domains"] = "denied"
            first = {}
        domains = first.get("domains") or []
        if domains:
            domain_id = domains[0].get("domain_id") or domains[0].get("name", "")
            result["pages"] = self._probe_pages(domain_id)
        result["read_as"] = self.read_as
        return result

    def _probe_pages(self, domain_id: str) -> str:
        filt = f'domain = "domains/{self.resource_id(domain_id)}"'
        try:
            self._get(
                UC_KNOWLEDGE_PAGES_PATH,
                {"page_size": 1, "filter": filt},
                api="pages",
                list_call=True,
            )
        except UCKnowledgeUnavailableError:
            return "not_enabled"
        except AuthorizationError:
            return "denied"
        return "available"

    # -- identifiers ---------------------------------------------------

    DENIED_DOMAINS = (
        "Browsing Unity Catalog domains needs the MANAGE DISCOVER permission "
        "(domain curator)."
    )
    DENIED_PAGE_LIST = (
        "Listing the pages of a domain needs domain admin (MANAGE DOMAIN) rights."
    )
    DENIED_PAGE = "Unity Catalog denied access to this page."

    @classmethod
    def denied_message(cls, api: str, list_call: bool) -> str:
        """User-facing reason for a 401/403 on one API surface."""
        if api == "domains":
            return cls.DENIED_DOMAINS
        return cls.DENIED_PAGE_LIST if list_call else cls.DENIED_PAGE

    @staticmethod
    def resource_id(value: str) -> str:
        """Return the bare id of ``pages/<id>`` / ``domains/<id>`` (or ``<id>``)."""
        return str(value or "").strip().rstrip("/").rsplit("/", 1)[-1]

    # -- HTTP ----------------------------------------------------------

    def _list_all(
        self,
        path: str,
        key: str,
        params: Dict[str, Any],
        *,
        api: str,
        allow_fallback: bool = True,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        token: Optional[str] = None
        identity = 0
        for _ in range(self.MAX_LIST_REQUESTS):
            query = {**params, "page_size": self.PAGE_SIZE}
            if token:
                query["page_token"] = token
            data, identity = self._request(
                path,
                query,
                api=api,
                list_call=True,
                allow_fallback=allow_fallback,
                start=identity,
            )
            items.extend(data.get(key) or [])
            token = data.get("next_page_token")
            if not token:
                return items
        logger.warning(
            "Stopped paginating %s after %d requests (%d items)",
            path,
            self.MAX_LIST_REQUESTS,
            len(items),
        )
        return items

    def _get(
        self,
        path: str,
        params: Dict[str, Any],
        *,
        api: str,
        list_call: bool = False,
        allow_fallback: bool = True,
    ) -> Dict[str, Any]:
        """GET one resource; see :meth:`_request` for the identity rules."""
        data, _ = self._request(
            path, params, api=api, list_call=list_call, allow_fallback=allow_fallback
        )
        return data

    def _request(
        self,
        path: str,
        params: Dict[str, Any],
        *,
        api: str,
        list_call: bool = False,
        allow_fallback: bool = True,
        start: int = 0,
    ) -> Tuple[Dict[str, Any], int]:
        """GET with per-call identity fallback; returns ``(body, identity index)``.

        Every call starts with the first identity (the user token) and moves
        to the next one only for this call after a 401/403, so a denied page
        list never stops later page reads from using the user token.
        ``allow_fallback=False`` (asset links) never uses the app identity.
        ``start`` pins later pages of one paginated list to the identity that
        answered its first page.
        """
        index = start
        rejections: List[str] = []
        while True:
            identity, provider = self._credentials[index]
            try:
                data = self._get_once(path, params, provider, api, list_call)
            except _AuthRejected as rejected:
                rejections.append(rejected.describe(identity))
                last = index + 1 >= len(self._credentials)
                if last or not allow_fallback:
                    raise AuthorizationError(
                        self.denied_message(api, list_call),
                        detail="; ".join(rejections),
                    ) from None
                logger.info(
                    "UC knowledge read rejected (%s); retrying as %s",
                    rejections[-1],
                    self._credentials[index + 1][0],
                )
                index += 1
                continue
            self._answered.add(identity)
            return data, index

    def _get_once(
        self,
        path: str,
        params: Dict[str, Any],
        provider: Callable[[], str],
        api: str,
        list_call: bool,
    ) -> Dict[str, Any]:
        try:
            headers = {
                "Authorization": f"Bearer {provider()}",
                "User-Agent": HTTP_USER_AGENT,
            }
            response = self._http.get(
                f"{self._host}{path}",
                headers=headers,
                params=params or None,
                timeout=self._timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise InfrastructureError(
                "Could not reach the Unity Catalog Knowledge API",
                detail=type(exc).__name__,
            ) from exc
        if response.status_code == 200:
            return response.json() or {}
        self._raise_for(response, api, list_call)
        return {}

    @classmethod
    def _raise_for(cls, response: Any, api: str, list_call: bool) -> None:
        status = response.status_code
        body = cls._error_body(response)
        message = str(body.get("message") or "")
        code = str(body.get("error_code") or "")
        if cls._is_not_enabled(status, message, code):
            raise UCKnowledgeUnavailableError(api, detail=message[:300] or None)
        if status in (401, 403):
            raise _AuthRejected(status, code, message)
        if status == 404:
            if list_call:
                raise UCKnowledgeUnavailableError(api, detail="HTTP 404 on list")
            raise NotFoundError("Unity Catalog resource not found")
        raise InfrastructureError(
            "Unity Catalog Knowledge API request failed",
            detail=f"HTTP {status} {code} {message[:300]}".strip(),
        )

    @staticmethod
    def _is_not_enabled(status: int, message: str, code: str) -> bool:
        if status == 501 or code == "FEATURE_DISABLED":
            return True
        return "not enabled" in message.lower()

    @staticmethod
    def _error_body(response: Any) -> Dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            return {"message": (getattr(response, "text", "") or "")[:300]}
        return body if isinstance(body, dict) else {}
