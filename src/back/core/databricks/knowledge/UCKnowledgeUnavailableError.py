"""A Unity Catalog Knowledge / Domains API is not enabled in this workspace (503)."""

from __future__ import annotations

from back.core.errors import OntoBricksError


class UCKnowledgeUnavailableError(OntoBricksError):
    """A Unity Catalog Knowledge / Domains API is not enabled in this workspace (503).

    The ``api`` attribute is ``"pages"`` or ``"domains"`` so callers can tell
    which surface is missing (Domains may respond while Pages is still off).
    The global handler exposes it as error code ``ucknowledge_unavailable``.
    """

    MESSAGES = {
        "pages": "The Knowledge Pages API is not enabled in this workspace.",
        "domains": "The Unity Catalog Domains API is not enabled in this workspace.",
    }

    def __init__(self, api: str, **kw):
        self.api = api
        super().__init__(
            self.MESSAGES.get(api, "This Unity Catalog API is not enabled."),
            status_code=503,
            **kw,
        )
