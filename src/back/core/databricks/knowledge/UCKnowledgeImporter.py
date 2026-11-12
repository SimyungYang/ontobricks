"""Import Unity Catalog pages and domains into a domain's Knowledge Store.

Every UC page becomes one Markdown document and every selected UC domain an
overview document. Documents go through ``DocumentParseService.prepare_upload``
like any upload: plain ``.md`` text is ``ready`` at once and an identical
re-import (same rendered bytes) is a no-op, so Generate's staleness check
keeps working on ``source_hash``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from back.core.databricks.document.ParseStatus import ParseStatus
from back.core.databricks.knowledge.UCDomainTree import UCDomainTree
from back.core.databricks.knowledge.UCImportSelection import UCImportSelection
from back.core.databricks.knowledge.UCKnowledgeClient import UCKnowledgeClient
from back.core.databricks.knowledge.UCKnowledgeRenderer import UCKnowledgeRenderer
from back.core.databricks.knowledge.UCKnowledgeUnavailableError import (
    UCKnowledgeUnavailableError,
)
from back.core.errors import AuthorizationError, NotFoundError, OntoBricksError
from back.core.logging import get_logger

logger = get_logger(__name__)

ProgressFn = Callable[[int, int, str], None]
CancelledFn = Callable[[], bool]


@dataclass
class _PageCollection:
    """Page ids gathered for one run plus what limited the gathering."""

    ids: List[str] = field(default_factory=list)
    capped: int = 0
    pages_off: bool = False
    denied_domains: List[str] = field(default_factory=list)


class UCKnowledgeImporter:
    """Write UC pages and domains into one ``(folder, version)`` Knowledge Store."""

    MAX_PAGES_PER_RUN = 500
    LIST_DENIED_NOTE = (
        "Listing the pages of a domain needs domain admin (MANAGE DOMAIN) rights "
        "in Unity Catalog; add pages by link or ID instead."
    )
    OVERVIEW_SKIPPED_NOTE = (
        "Domain overviews were skipped: browsing Unity Catalog domains needs the "
        "MANAGE DISCOVER permission. Ask an admin to grant it to the app service "
        "principal."
    )

    def __init__(
        self,
        client: UCKnowledgeClient,
        parse_service: Any,
        folder: str,
        version: str,
    ) -> None:
        self._client = client
        self._parse = parse_service
        self._folder = folder
        self._version = version
        self._tree: Optional[UCDomainTree] = None
        self._paths: Dict[str, List[str]] = {}
        self._domains_readable = True
        self._links_supported = True

    @property
    def client(self) -> UCKnowledgeClient:
        """The UC client (exposes ``read_as`` after the run)."""
        return self._client

    # -- domain hierarchy ------------------------------------------------

    def domain_tree(self) -> UCDomainTree:
        """Visible domain hierarchy, read once; empty when Domains is unreadable."""
        if self._tree is None:
            try:
                domains = self._client.list_domains()
            except (UCKnowledgeUnavailableError, AuthorizationError) as exc:
                logger.warning("UC domain list unavailable for paths: %s", exc.message)
                self._domains_readable = False
                domains = []
            self._tree = UCDomainTree(domains)
        return self._tree

    # -- existing documents ------------------------------------------------

    def existing_documents(self) -> Dict[str, Dict[str, Any]]:
        """Previously imported UC documents keyed by UC resource name.

        The resource name and import-time state come from the front matter
        of each document's stored text, not from the filename.
        """
        found: Dict[str, Dict[str, Any]] = {}
        for row in self._parse.list_documents(self._folder, self._version):
            filename = row.get("filename") or ""
            if not UCKnowledgeRenderer.is_uc_document(filename):
                continue
            doc = self._parse.read_document(self._folder, self._version, filename)
            meta = UCKnowledgeRenderer.parse_front_matter(doc.get("content", ""))
            resource = str(meta.get("uc_resource") or "")
            if not resource or meta.get("source") not in (
                UCKnowledgeRenderer.SOURCE_PAGE,
                UCKnowledgeRenderer.SOURCE_DOMAIN,
            ):
                continue
            found[resource] = {**meta, "filename": filename}
        return found

    def delete_document(self, filename: str) -> List[str]:
        """Remove one imported document; returns store error messages."""
        return self._parse.delete_documents(self._folder, self._version, [filename])

    # -- write path ----------------------------------------------------------

    def store_page(
        self, page: Dict[str, Any], filename: Optional[str] = None
    ) -> Dict[str, Any]:
        """Render and store one page document; returns a per-item result."""
        domain_id = UCKnowledgeClient.resource_id(page.get("domain", ""))
        text = UCKnowledgeRenderer.render_page(
            page, self._domain_path(domain_id), self._asset_links(page)
        )
        return self._store(
            filename or UCKnowledgeRenderer.page_filename(page),
            text,
            UCKnowledgeRenderer.SOURCE_PAGE,
            page.get("name", ""),
        )

    def _domain_path(self, domain_id: str) -> List[str]:
        """Path of a page's domain; ``[]`` when it cannot be resolved.

        A domain hidden from the list is fetched once. When domains are not
        readable at all, no lookup is attempted and the path stays empty so
        a bare id is never written as a path.
        """
        tree = self.domain_tree()
        if tree.get(domain_id) is not None or not domain_id:
            return tree.path(domain_id)
        if not self._domains_readable:
            return []
        if domain_id not in self._paths:
            try:
                domain = self._client.get_domain(domain_id)
                self._paths[domain_id] = self._own_path(domain)
            except OntoBricksError:
                self._paths[domain_id] = []
        return self._paths[domain_id]

    @staticmethod
    def _own_path(domain: Dict[str, Any]) -> List[str]:
        """Path of a domain from its own payload (never the bare id)."""
        tag_path = UCKnowledgeRenderer.domain_tag_path(domain)
        if tag_path:
            return tag_path
        label = UCKnowledgeRenderer.domain_label(domain)
        return [] if label == UCDomainTree.domain_id(domain) else [label]

    def store_domain(
        self,
        domain: Dict[str, Any],
        includes_drafts: bool,
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Render and store one domain overview document."""
        tree = self.domain_tree()
        domain_id = UCDomainTree.domain_id(domain)
        pages, note = self._direct_pages(domain_id, includes_drafts)
        path = tree.path(domain_id) if tree.get(domain_id) else self._own_path(domain)
        text = UCKnowledgeRenderer.render_domain(
            domain, path, tree.children(domain_id), pages, includes_drafts, note
        )
        return self._store(
            filename or UCKnowledgeRenderer.domain_filename(domain),
            text,
            UCKnowledgeRenderer.SOURCE_DOMAIN,
            domain.get("name") or f"domains/{domain_id}",
        )

    def _store(
        self, filename: str, text: str, source: str, resource: str
    ) -> Dict[str, Any]:
        submission = self._parse.prepare_upload(
            self._folder, self._version, filename, text.encode("utf-8")
        )
        ready = submission.parse_status is ParseStatus.READY
        if submission.no_op:
            message = "Unchanged"
        elif ready:
            message = "Imported"
        else:
            message = submission.error or "Document could not be stored"
        return {
            "filename": filename,
            "success": ready,
            "uploaded": submission.uploaded,
            "no_op": submission.no_op,
            "parse_status": submission.parse_status.value,
            "source": source,
            "uc_resource": resource,
            "message": message,
        }

    def _asset_links(self, page: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
        """Best-effort page asset links; disabled for the run on first failure."""
        if not self._links_supported:
            return {}
        links: Dict[str, List[Dict[str, Any]]] = {}
        for category in UCKnowledgeClient.ASSET_LINK_CATEGORIES:
            try:
                links[category] = self._client.list_asset_links(
                    page.get("name", ""), category
                )
            except OntoBricksError as exc:
                logger.info(
                    "Asset links not readable (%s); skipping links for this run",
                    type(exc).__name__,
                )
                self._links_supported = False
                return {}
        return links

    def _direct_pages(
        self, domain_id: str, includes_drafts: bool
    ) -> Tuple[Optional[List[Dict[str, Any]]], str]:
        state = None if includes_drafts else UCKnowledgeClient.STATE_PUBLISHED
        try:
            pages = self._client.list_pages(domain_id, state)
        except UCKnowledgeUnavailableError:
            return None, "Page index unavailable (Knowledge Pages API not enabled)."
        except AuthorizationError:
            return (
                None,
                "Page index unavailable (listing pages needs domain admin (MANAGE DOMAIN) rights).",
            )
        direct = [
            p
            for p in pages
            if UCKnowledgeClient.resource_id(p.get("domain", "")) == domain_id
        ]
        return direct, ""

    # -- import run ------------------------------------------------------------

    def import_selection(
        self,
        selection: UCImportSelection,
        on_progress: Optional[ProgressFn] = None,
        is_cancelled: Optional[CancelledFn] = None,
    ) -> Dict[str, Any]:
        """Import the selected pages / domains and return a run summary."""
        existing = self.existing_documents()
        collected = self._collect_page_ids(selection)
        domain_ids = self._overview_domain_ids(selection)
        if collected.pages_off and not domain_ids:
            raise UCKnowledgeUnavailableError("pages")
        if collected.denied_domains and not collected.ids and not domain_ids:
            raise AuthorizationError(self.LIST_DENIED_NOTE)
        work: List[Tuple[str, str]] = [("page", pid) for pid in collected.ids]
        work += [("domain", did) for did in domain_ids]

        results: List[Dict[str, Any]] = []
        cancelled = False
        for index, (kind, resource_id) in enumerate(work):
            if is_cancelled is not None and is_cancelled():
                cancelled = True
                break
            if kind == "page":
                results.append(self._import_page(resource_id, selection, existing))
            else:
                results.append(
                    self._import_domain(resource_id, selection.include_drafts, existing)
                )
            if on_progress is not None:
                on_progress(index + 1, len(work), results[-1]["filename"])
        return self._summary(results, len(work), collected, cancelled)

    def _collect_page_ids(self, selection: UCImportSelection) -> _PageCollection:
        """Ordered unique page ids (capped); domains whose listing was denied."""
        state = None if selection.include_drafts else UCKnowledgeClient.STATE_PUBLISHED
        ids: Dict[str, None] = {}
        denied: List[str] = []
        for domain_id in selection.domain_ids:
            try:
                pages = self._client.list_pages(domain_id, state)
            except UCKnowledgeUnavailableError:
                return _PageCollection(pages_off=True)
            except AuthorizationError:
                denied.append(domain_id)
                continue
            for page in pages:
                page_domain = UCKnowledgeClient.resource_id(page.get("domain", ""))
                if not selection.include_subdomains and page_domain != domain_id:
                    continue
                ids.setdefault(
                    UCKnowledgeClient.resource_id(page.get("name", "")), None
                )
        for page_id in selection.page_ids:
            ids.setdefault(page_id, None)
        ordered = [i for i in ids if i]
        return _PageCollection(
            ids=ordered[: self.MAX_PAGES_PER_RUN],
            capped=max(0, len(ordered) - self.MAX_PAGES_PER_RUN),
            denied_domains=denied,
        )

    def _overview_domain_ids(self, selection: UCImportSelection) -> List[str]:
        if not selection.include_domain_overview:
            return []
        ids: Dict[str, None] = {}
        for domain_id in selection.domain_ids:
            ids.setdefault(domain_id, None)
            if selection.include_subdomains:
                for child in self.domain_tree().descendants(domain_id):
                    ids.setdefault(child, None)
        return list(ids)

    def _import_page(
        self,
        page_id: str,
        selection: UCImportSelection,
        existing: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        resource = f"pages/{page_id}"
        try:
            page = self._client.get_page(page_id)
        except (NotFoundError, AuthorizationError) as exc:
            return self._failed(resource, UCKnowledgeRenderer.SOURCE_PAGE, exc.message)
        if (
            page.get("state") == UCKnowledgeClient.STATE_DRAFT
            and not selection.include_drafts
        ):
            item = self._failed(
                resource, UCKnowledgeRenderer.SOURCE_PAGE, "Draft page skipped"
            )
            return {**item, "skipped": True}
        filename = existing.get(page.get("name") or resource, {}).get("filename")
        return self.store_page(page, filename)

    def _import_domain(
        self,
        domain_id: str,
        includes_drafts: bool,
        existing: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        resource = f"domains/{domain_id}"
        try:
            domain = self._client.get_domain(domain_id)
        except NotFoundError as exc:
            return self._failed(
                resource, UCKnowledgeRenderer.SOURCE_DOMAIN, exc.message
            )
        except (AuthorizationError, UCKnowledgeUnavailableError) as exc:
            item = self._failed(
                resource, UCKnowledgeRenderer.SOURCE_DOMAIN, exc.message
            )
            return {**item, "skipped": True, "skip_reason": "domains_unreadable"}
        filename = existing.get(domain.get("name") or resource, {}).get("filename")
        return self.store_domain(domain, includes_drafts, filename)

    @staticmethod
    def _failed(resource: str, source: str, message: str) -> Dict[str, Any]:
        return {
            "filename": resource,
            "success": False,
            "source": source,
            "uc_resource": resource,
            "parse_status": ParseStatus.FAILED.value,
            "message": message,
        }

    def _summary(
        self,
        results: List[Dict[str, Any]],
        planned: int,
        collected: _PageCollection,
        cancelled: bool,
    ) -> Dict[str, Any]:
        imported = sum(1 for r in results if r["success"] and not r.get("no_op"))
        unchanged = sum(1 for r in results if r.get("no_op"))
        skipped = sum(1 for r in results if r.get("skipped"))
        failed = len(results) - imported - unchanged - skipped
        parts = [f"{imported} imported", f"{unchanged} unchanged"]
        if skipped:
            parts.append(f"{skipped} skipped")
        if failed:
            parts.append(f"{failed} failed")
        notes = []
        if collected.capped:
            notes.append(
                f"Only the first {self.MAX_PAGES_PER_RUN} pages were imported; "
                f"{collected.capped} more were left out. Narrow the selection and "
                "run again."
            )
        if collected.denied_domains:
            notes.append(
                f"Pages of {len(collected.denied_domains)} domain(s) could not be "
                f"listed. {self.LIST_DENIED_NOTE}"
            )
        if any(r.get("skip_reason") == "domains_unreadable" for r in results):
            notes.append(self.OVERVIEW_SKIPPED_NOTE)
        if collected.pages_off:
            notes.append(
                "The Knowledge Pages API is not enabled in this workspace; "
                "only domain overviews were imported."
            )
        if cancelled:
            notes.append(f"Cancelled after {len(results)} of {planned} item(s).")
        return {
            "success": imported + unchanged > 0 or not failed,
            "message": " ".join([", ".join(parts) + "."] + notes),
            "results": results,
            "counts": {
                "imported": imported,
                "unchanged": unchanged,
                "skipped": skipped,
                "failed": failed,
                "capped": collected.capped,
                "planned": planned,
            },
            "pages_available": not collected.pages_off,
            "denied_domains": collected.denied_domains,
            "cancelled": cancelled,
            "read_as": self._client.read_as,
        }
