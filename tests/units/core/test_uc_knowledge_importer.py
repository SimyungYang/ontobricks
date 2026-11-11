"""UCKnowledgeImporter / UCKnowledgeRefresher against a real parse service + fake store."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from back.core.databricks import DocumentParseService
from back.core.databricks.knowledge import (
    UCImportSelection,
    UCKnowledgeImporter,
    UCKnowledgeRefresher,
    UCKnowledgeRenderer,
    UCKnowledgeUnavailableError,
)
from back.core.errors import AuthorizationError, NotFoundError, ValidationError
from tests.fixtures.factories.registry import FakeDocumentStore

pytestmark = pytest.mark.unit

FOLDER, VERSION = "sales", "1"


class FakeUCClient:
    """In-memory stand-in for UCKnowledgeClient (same public surface)."""

    def __init__(self, domains=None, pages=None, *, pages_enabled=True, links=None):
        self.domains: Dict[str, Dict[str, Any]] = {
            d["domain_id"]: copy.deepcopy(d) for d in domains or []
        }
        self.pages: Dict[str, Dict[str, Any]] = {
            p["name"].split("/")[-1]: copy.deepcopy(p) for p in pages or []
        }
        self.pages_enabled = pages_enabled
        self.links = links
        self.read_as = "user"
        self.page_gets: List[str] = []

    @staticmethod
    def _bare(value: str) -> str:
        return str(value).rsplit("/", 1)[-1]

    def list_domains(self):
        return list(self.domains.values())

    def get_domain(self, domain_id):
        domain = self.domains.get(self._bare(domain_id))
        if domain is None:
            raise NotFoundError("gone")
        return domain

    def _subtree(self, domain_id: str) -> set:
        ids, frontier = {domain_id}, [domain_id]
        while frontier:
            current = frontier.pop()
            for d in self.domains.values():
                if d.get("parent_domain_id") == current and d["domain_id"] not in ids:
                    ids.add(d["domain_id"])
                    frontier.append(d["domain_id"])
        return ids

    def list_pages(self, domain_id, state=None):
        if not self.pages_enabled:
            raise UCKnowledgeUnavailableError("pages")
        subtree = self._subtree(self._bare(domain_id))
        return [
            {k: v for k, v in p.items() if k != "body"}
            for p in self.pages.values()
            if self._bare(p["domain"]) in subtree and (state is None or p["state"] == state)
        ]

    def get_page(self, page_id):
        if not self.pages_enabled:
            raise UCKnowledgeUnavailableError("pages")
        bare = self._bare(page_id)
        self.page_gets.append(bare)
        page = self.pages.get(bare)
        if page is None:
            raise NotFoundError("gone")
        return dict(page)

    def list_asset_links(self, page_id, category):
        if self.links is None:
            raise NotFoundError("no list endpoint")
        return self.links.get(category, [])


def _page(pid: str, title: str, domain: str = "fin", state: str = "PUBLISHED", body="Body"):
    return {
        "name": f"pages/{pid}",
        "display_name": title,
        "domain": f"domains/{domain}",
        "body": body,
        "state": state,
        "description": f"{title} description",
        "update_time": "2026-11-01T00:00:00Z",
    }


DOMAINS = [
    {"name": "domains/fin", "domain_id": "fin", "description": "Finance"},
    {"name": "domains/ap", "domain_id": "ap", "parent_domain_id": "fin"},
]
PAGES = [
    _page("aaaaaaaa-1", "Revenue"),
    _page("bbbbbbbb-2", "Invoice", domain="ap"),
    _page("cccccccc-3", "Accrual", state="DRAFT"),
]


def _setup(client: Optional[FakeUCClient] = None):
    store = FakeDocumentStore()
    service = DocumentParseService(store)
    client = client or FakeUCClient(DOMAINS, PAGES)
    return UCKnowledgeImporter(client, service, FOLDER, VERSION), service, client


def _names(service) -> List[str]:
    return sorted(r["filename"] for r in service.list_documents(FOLDER, VERSION))


def _text(service, filename) -> str:
    return service.read_document(FOLDER, VERSION, filename)["content"]


def test_selection_requires_a_domain_or_page():
    with pytest.raises(ValidationError):
        UCImportSelection.from_payload({"domain_ids": [], "page_ids": []})


def test_selection_normalises_resource_names_and_dedupes():
    sel = UCImportSelection.from_payload(
        {"domain_ids": ["domains/fin", "fin"], "page_ids": ["pages/p1"]}
    )
    assert sel.domain_ids == ("fin",) and sel.page_ids == ("p1",)


def test_import_domain_writes_published_pages_and_overviews():
    importer, service, _ = _setup()

    summary = importer.import_selection(UCImportSelection(domain_ids=("fin",)))

    assert _names(service) == [
        "uc-domain-ap-ap.md",
        "uc-domain-fin-fin.md",
        "uc-page-invoice-bbbbbbbb.md",
        "uc-page-revenue-aaaaaaaa.md",
    ]
    assert summary["counts"]["imported"] == 4
    assert all(r["parse_status"] == "ready" for r in service.list_documents(FOLDER, VERSION))


def test_page_document_carries_domain_path_and_body():
    importer, service, _ = _setup()
    importer.import_selection(UCImportSelection(domain_ids=("fin",)))

    text = _text(service, "uc-page-invoice-bbbbbbbb.md")
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert meta["domain_path"] == "fin > ap"
    assert text.rstrip().endswith("Body")


def test_without_subdomains_only_direct_pages_and_selected_overview():
    importer, service, _ = _setup()

    importer.import_selection(
        UCImportSelection(domain_ids=("fin",), include_subdomains=False)
    )

    assert _names(service) == ["uc-domain-fin-fin.md", "uc-page-revenue-aaaaaaaa.md"]


def test_include_drafts_imports_draft_pages():
    importer, service, _ = _setup()

    importer.import_selection(
        UCImportSelection(
            domain_ids=("fin",), include_drafts=True, include_domain_overview=False
        )
    )

    assert "uc-page-accrual-cccccccc.md" in _names(service)


def test_explicit_draft_page_is_skipped_when_drafts_are_off():
    importer, service, _ = _setup()

    summary = importer.import_selection(UCImportSelection(page_ids=("cccccccc-3",)))

    assert _names(service) == []
    assert summary["counts"]["skipped"] == 1
    assert summary["counts"]["failed"] == 0


def test_reimport_is_a_no_op():
    importer, service, _ = _setup()
    selection = UCImportSelection(domain_ids=("fin",))
    importer.import_selection(selection)

    summary = UCKnowledgeImporter(
        importer.client, service, FOLDER, VERSION
    ).import_selection(selection)

    assert summary["counts"] == {
        "imported": 0,
        "unchanged": 4,
        "skipped": 0,
        "failed": 0,
        "capped": 0,
        "planned": 4,
    }


def test_renamed_page_keeps_its_original_filename():
    importer, service, client = _setup()
    importer.import_selection(UCImportSelection(page_ids=("aaaaaaaa-1",)))
    client.pages["aaaaaaaa-1"]["display_name"] = "Net Revenue"

    UCKnowledgeImporter(client, service, FOLDER, VERSION).import_selection(
        UCImportSelection(page_ids=("aaaaaaaa-1",))
    )

    assert _names(service) == ["uc-page-revenue-aaaaaaaa.md"]
    assert "Net Revenue" in _text(service, "uc-page-revenue-aaaaaaaa.md")


def test_page_cap_limits_a_run_and_reports_the_rest(monkeypatch):
    monkeypatch.setattr(UCKnowledgeImporter, "MAX_PAGES_PER_RUN", 1)
    importer, service, _ = _setup()

    summary = importer.import_selection(
        UCImportSelection(domain_ids=("fin",), include_domain_overview=False)
    )

    assert summary["counts"]["capped"] == 1
    assert len(_names(service)) == 1
    assert "Only the first 1 pages" in summary["message"]


def test_missing_page_is_reported_per_item():
    importer, service, _ = _setup()

    summary = importer.import_selection(UCImportSelection(page_ids=("nope",)))

    assert summary["counts"]["failed"] == 1
    assert summary["results"][0]["uc_resource"] == "pages/nope"


def test_pages_api_off_still_imports_domain_overviews():
    importer, service, _ = _setup(FakeUCClient(DOMAINS, PAGES, pages_enabled=False))

    summary = importer.import_selection(
        UCImportSelection(domain_ids=("fin",), include_subdomains=False)
    )

    assert _names(service) == ["uc-domain-fin-fin.md"]
    assert summary["pages_available"] is False
    assert "Knowledge Pages API not enabled" in _text(service, "uc-domain-fin-fin.md")


def test_pages_api_off_without_overviews_raises_unavailable():
    importer, _, _ = _setup(FakeUCClient(DOMAINS, PAGES, pages_enabled=False))

    with pytest.raises(UCKnowledgeUnavailableError):
        importer.import_selection(
            UCImportSelection(domain_ids=("fin",), include_domain_overview=False)
        )


def test_asset_links_are_rendered_when_listable():
    links = {"SOURCE": [{"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "main.f.rev"}]}
    importer, service, _ = _setup(FakeUCClient(DOMAINS, PAGES, links=links))

    importer.import_selection(UCImportSelection(page_ids=("aaaaaaaa-1",)))

    meta = UCKnowledgeRenderer.parse_front_matter(
        _text(service, "uc-page-revenue-aaaaaaaa.md")
    )
    assert meta["source_assets"] == ["UC table main.f.rev"]


def test_progress_and_cancel_callbacks():
    importer, service, _ = _setup()
    seen = []

    summary = importer.import_selection(
        UCImportSelection(domain_ids=("fin",)),
        on_progress=lambda done, total, name: seen.append((done, total)),
        is_cancelled=lambda: len(seen) >= 2,
    )

    assert seen == [(1, 4), (2, 4)]
    assert summary["cancelled"] is True


def test_non_uc_documents_are_ignored_by_the_index():
    importer, service, _ = _setup()
    service.prepare_upload(FOLDER, VERSION, "notes.md", b"# Notes")
    service.prepare_upload(FOLDER, VERSION, "uc-page-fake-12345678.md", b"no front matter")

    assert importer.existing_documents() == {}


# -- refresh -------------------------------------------------------------------


def _imported():
    importer, service, client = _setup()
    importer.import_selection(UCImportSelection(domain_ids=("fin",)))
    fresh = UCKnowledgeImporter(client, service, FOLDER, VERSION)
    return UCKnowledgeRefresher(fresh), service, client


def test_refresh_without_changes_reports_unchanged():
    refresher, _, _ = _imported()

    summary = refresher.refresh()

    assert summary["counts"] == {
        "updated": 0,
        "unchanged": 4,
        "removed": 0,
        "failed": 0,
        "planned": 4,
    }


def test_refresh_updates_changed_page_in_place():
    refresher, service, client = _imported()
    client.pages["aaaaaaaa-1"]["body"] = "New definition"

    summary = refresher.refresh()

    assert summary["counts"]["updated"] == 1
    assert "New definition" in _text(service, "uc-page-revenue-aaaaaaaa.md")


def test_refresh_removes_deleted_pages_and_domains():
    refresher, service, client = _imported()
    del client.pages["bbbbbbbb-2"]
    del client.domains["ap"]

    summary = refresher.refresh()

    assert summary["counts"]["removed"] == 2
    assert _names(service) == ["uc-domain-fin-fin.md", "uc-page-revenue-aaaaaaaa.md"]


def test_refresh_removes_published_page_moved_back_to_draft():
    refresher, service, client = _imported()
    client.pages["aaaaaaaa-1"]["state"] = "DRAFT"

    summary = refresher.refresh()

    removed = [r for r in summary["results"] if r["outcome"] == "removed"]
    assert [r["filename"] for r in removed] == ["uc-page-revenue-aaaaaaaa.md"]
    assert removed[0]["message"] == "Page was moved back to draft"


def test_refresh_keeps_documents_when_uc_cannot_be_read():
    refresher, service, client = _imported()

    def _denied(_page_id):
        raise AuthorizationError("denied")

    client.get_page = _denied

    summary = refresher.refresh()

    assert summary["counts"]["failed"] == 2
    assert len(_names(service)) == 4
    assert summary["success"] is False


def test_refresh_with_nothing_imported():
    importer, _, _ = _setup()

    summary = UCKnowledgeRefresher(importer).refresh()

    assert summary["message"] == "No documents imported from Unity Catalog to refresh."
