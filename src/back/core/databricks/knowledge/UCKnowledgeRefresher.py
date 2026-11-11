"""Re-sync previously imported UC page / domain documents with Unity Catalog."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from back.core.databricks.knowledge.UCKnowledgeClient import UCKnowledgeClient
from back.core.databricks.knowledge.UCKnowledgeImporter import (
    CancelledFn,
    ProgressFn,
    UCKnowledgeImporter,
)
from back.core.databricks.knowledge.UCKnowledgeRenderer import UCKnowledgeRenderer
from back.core.errors import NotFoundError, OntoBricksError
from back.core.logging import get_logger

logger = get_logger(__name__)


class UCKnowledgeRefresher:
    """Update, keep or remove each imported UC document after re-reading UC.

    A document is removed when its page / domain is gone (404) or when a page
    imported as ``PUBLISHED`` is back in ``DRAFT``. Documents keep their
    filename across refreshes even when the UC title changed.
    """

    def __init__(self, importer: UCKnowledgeImporter) -> None:
        self._importer = importer
        self._client = importer.client

    def refresh(
        self,
        on_progress: Optional[ProgressFn] = None,
        is_cancelled: Optional[CancelledFn] = None,
    ) -> Dict[str, Any]:
        """Refresh every imported UC document and return a run summary."""
        existing = self._importer.existing_documents()
        results: List[Dict[str, Any]] = []
        cancelled = False
        for index, (resource, doc) in enumerate(sorted(existing.items())):
            if is_cancelled is not None and is_cancelled():
                cancelled = True
                break
            if doc.get("source") == UCKnowledgeRenderer.SOURCE_PAGE:
                results.append(self._refresh_page(resource, doc))
            else:
                results.append(self._refresh_domain(resource, doc))
            if on_progress is not None:
                on_progress(index + 1, len(existing), doc["filename"])
        return self._summary(results, len(existing), cancelled)

    def _refresh_page(self, resource: str, doc: Dict[str, Any]) -> Dict[str, Any]:
        try:
            page = self._client.get_page(resource)
        except NotFoundError:
            return self._remove(doc, "Page no longer exists in Unity Catalog")
        except OntoBricksError as exc:
            return self._kept(doc, exc.message)
        if (
            doc.get("state") == UCKnowledgeClient.STATE_PUBLISHED
            and page.get("state") == UCKnowledgeClient.STATE_DRAFT
        ):
            return self._remove(doc, "Page was moved back to draft")
        return self._outcome(self._importer.store_page(page, doc["filename"]))

    def _refresh_domain(self, resource: str, doc: Dict[str, Any]) -> Dict[str, Any]:
        try:
            domain = self._client.get_domain(resource)
        except NotFoundError:
            return self._remove(doc, "Domain no longer exists in Unity Catalog")
        except OntoBricksError as exc:
            return self._kept(doc, exc.message)
        includes_drafts = bool(doc.get("includes_drafts"))
        item = self._importer.store_domain(domain, includes_drafts, doc["filename"])
        return self._outcome(item)

    def _remove(self, doc: Dict[str, Any], reason: str) -> Dict[str, Any]:
        errors = self._importer.delete_document(doc["filename"])
        if errors:
            logger.warning("Could not remove %s: %s", doc["filename"], errors)
            return self._kept(doc, "Could not remove the document")
        return self._item(doc, "removed", True, reason)

    def _kept(self, doc: Dict[str, Any], reason: str) -> Dict[str, Any]:
        return self._item(doc, "failed", False, reason)

    @staticmethod
    def _outcome(item: Dict[str, Any]) -> Dict[str, Any]:
        if not item["success"]:
            return {**item, "outcome": "failed"}
        outcome = "unchanged" if item.get("no_op") else "updated"
        message = "Unchanged" if outcome == "unchanged" else "Updated"
        return {**item, "outcome": outcome, "message": message}

    @staticmethod
    def _item(
        doc: Dict[str, Any], outcome: str, success: bool, message: str
    ) -> Dict[str, Any]:
        return {
            "filename": doc["filename"],
            "success": success,
            "source": doc.get("source", ""),
            "uc_resource": doc.get("uc_resource", ""),
            "outcome": outcome,
            "message": message,
        }

    def _summary(
        self, results: List[Dict[str, Any]], planned: int, cancelled: bool
    ) -> Dict[str, Any]:
        counts = {"updated": 0, "unchanged": 0, "removed": 0, "failed": 0}
        for result in results:
            counts[result["outcome"]] += 1
        message = (
            f"{counts['updated']} updated, {counts['unchanged']} unchanged, "
            f"{counts['removed']} removed"
        )
        if counts["failed"]:
            message += f", {counts['failed']} failed"
        message += "."
        if not planned:
            message = "No documents imported from Unity Catalog to refresh."
        if cancelled:
            message += f" Cancelled after {len(results)} of {planned} document(s)."
        return {
            "success": counts["failed"] == 0,
            "message": message,
            "results": results,
            "counts": {**counts, "planned": planned},
            "cancelled": cancelled,
            "read_as": self._client.read_as,
        }
