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

    LIST_KEYS = ("display_name", "domain", "name", "state", "update_time")

    def __init__(
        self,
        domains=None,
        pages=None,
        *,
        pages_enabled=True,
        links=None,
        list_denied=False,
    ):
        self.domains: Dict[str, Dict[str, Any]] = {
            d["domain_id"]: copy.deepcopy(d) for d in domains or []
        }
        self.pages: Dict[str, Dict[str, Any]] = {
            p["name"].split("/")[-1]: copy.deepcopy(p) for p in pages or []
        }
        self.pages_enabled = pages_enabled
        self.links = links
        self.list_denied = list_denied
        self.read_as = "user"
        self.page_gets: List[str] = []
        self.link_calls = 0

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
        if self.list_denied:
            raise AuthorizationError("needs domain admin")
        subtree = self._subtree(self._bare(domain_id))
        # The live list returns page metadata only (no body / description).
        return [
            {k: p[k] for k in self.LIST_KEYS if k in p}
            for p in self.pages.values()
            if self._bare(p["domain"]) in subtree
            and (state is None or p["state"] == state)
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
        self.link_calls += 1
        if self.links is None:
            # Live workspaces answer 404 "No API found for ..." on a list call.
            raise UCKnowledgeUnavailableError("pages")
        return self.links.get(category, [])


FIN = "0f1e2d3c-0000-4000-8000-000000000001"
AP = "a9b8c7d6-0000-4000-8000-000000000002"


def _page(
    pid: str, title: str, domain: str = FIN, state: str = "PUBLISHED", body="Body"
):
    """GET /knowledge/pages/{id} shape (the list call returns a subset)."""
    return {
        "name": f"pages/{pid}",
        "display_name": title,
        "domain": f"domains/{domain}",
        "body": body,
        "state": state,
        "description": f"{title} description",
        "synonyms": [],
        "owner_ids": ["123"],
        "create_time": "2026-10-01T00:00:00Z",
        "update_time": "2026-11-01T00:00:00Z",
    }


def _domain(domain_id: str, tag_key: str, parent: str = "", **extra):
    """Live Domain shape: no display name; ``tag_key`` is the human path."""
    return {
        "name": f"domains/{domain_id}",
        "domain_id": domain_id,
        "tag_key": tag_key,
        "parent_domain_id": parent or None,
        "effective_draft": False,
        "icon": {"name": "ADDRESS_BOOK", "color": "#123456"},
        "business_owner_ids": [],
        "technical_owner_ids": [],
        **extra,
    }


DOMAINS = [
    _domain(FIN, "Finance", description="Finance"),
    _domain(AP, "Finance/Accounts Payable", parent=FIN),
]
PA = "aaaaaaaa-0000-4000-8000-00000000000a"
PB = "bbbbbbbb-0000-4000-8000-00000000000b"
PC = "cccccccc-0000-4000-8000-00000000000c"
PAGES = [
    _page(PA, "Revenue"),
    _page(PB, "Invoice", domain=AP),
    _page(PC, "Accrual", state="DRAFT"),
]
F_FIN = "uc-domain-finance-0f1e2d3c.md"
F_AP = "uc-domain-accounts-payable-a9b8c7d6.md"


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


def test_selection_extracts_page_uuid_from_discover_links():
    link = f"https://ws.cloud.databricks.com/discover/domains/{FIN}/pages/{PA.upper()}?o=123#x"
    sel = UCImportSelection.from_payload({"page_ids": [link, f"pages/{PA}", PA]})
    assert sel.page_ids == (PA,)


def test_selection_falls_back_to_last_path_segment_without_uuid():
    sel = UCImportSelection.from_payload({"page_ids": ["https://x/pages/abc_123?o=1"]})
    assert sel.page_ids == ("abc_123",)


def test_selection_rejects_unrecognised_entries_and_lists_them():
    with pytest.raises(ValidationError) as exc:
        UCImportSelection.from_payload({"page_ids": [PA, "not a page!", "pages/%%%"]})
    assert "not a page!" in exc.value.message
    assert "pages/%%%" in exc.value.message


def test_import_domain_writes_published_pages_and_overviews():
    importer, service, _ = _setup()

    summary = importer.import_selection(UCImportSelection(domain_ids=(FIN,)))

    assert _names(service) == [
        F_AP,
        F_FIN,
        "uc-page-invoice-bbbbbbbb.md",
        "uc-page-revenue-aaaaaaaa.md",
    ]
    assert summary["counts"]["imported"] == 4
    assert all(
        r["parse_status"] == "ready" for r in service.list_documents(FOLDER, VERSION)
    )


def test_page_document_carries_domain_path_and_body():
    importer, service, _ = _setup()
    importer.import_selection(UCImportSelection(domain_ids=(FIN,)))

    text = _text(service, "uc-page-invoice-bbbbbbbb.md")
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert meta["domain_path"] == "Finance > Accounts Payable"
    assert text.rstrip().endswith("Body")


def test_without_subdomains_only_direct_pages_and_selected_overview():
    importer, service, _ = _setup()

    importer.import_selection(
        UCImportSelection(domain_ids=(FIN,), include_subdomains=False)
    )

    assert _names(service) == [F_FIN, "uc-page-revenue-aaaaaaaa.md"]


def test_include_drafts_imports_draft_pages():
    importer, service, _ = _setup()

    importer.import_selection(
        UCImportSelection(
            domain_ids=(FIN,), include_drafts=True, include_domain_overview=False
        )
    )

    assert "uc-page-accrual-cccccccc.md" in _names(service)


def test_explicit_draft_page_is_skipped_when_drafts_are_off():
    importer, service, _ = _setup()

    summary = importer.import_selection(UCImportSelection(page_ids=(PC,)))

    assert _names(service) == []
    assert summary["counts"]["skipped"] == 1
    assert summary["counts"]["failed"] == 0


def test_reimport_is_a_no_op():
    importer, service, _ = _setup()
    selection = UCImportSelection(domain_ids=(FIN,))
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
    importer.import_selection(UCImportSelection(page_ids=(PA,)))
    client.pages[PA]["display_name"] = "Net Revenue"

    UCKnowledgeImporter(client, service, FOLDER, VERSION).import_selection(
        UCImportSelection(page_ids=(PA,))
    )

    assert _names(service) == ["uc-page-revenue-aaaaaaaa.md"]
    assert "Net Revenue" in _text(service, "uc-page-revenue-aaaaaaaa.md")


def test_page_cap_limits_a_run_and_reports_the_rest(monkeypatch):
    monkeypatch.setattr(UCKnowledgeImporter, "MAX_PAGES_PER_RUN", 1)
    importer, service, _ = _setup()

    summary = importer.import_selection(
        UCImportSelection(domain_ids=(FIN,), include_domain_overview=False)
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
        UCImportSelection(domain_ids=(FIN,), include_subdomains=False)
    )

    assert _names(service) == [F_FIN]
    assert summary["pages_available"] is False
    assert "Knowledge Pages API not enabled" in _text(service, F_FIN)


def test_pages_api_off_without_overviews_raises_unavailable():
    importer, _, _ = _setup(FakeUCClient(DOMAINS, PAGES, pages_enabled=False))

    with pytest.raises(UCKnowledgeUnavailableError):
        importer.import_selection(
            UCImportSelection(domain_ids=(FIN,), include_domain_overview=False)
        )


def test_asset_links_are_rendered_when_listable():
    links = {
        "SOURCE": [{"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "main.f.rev"}]
    }
    importer, service, _ = _setup(FakeUCClient(DOMAINS, PAGES, links=links))

    importer.import_selection(UCImportSelection(page_ids=(PA,)))

    meta = UCKnowledgeRenderer.parse_front_matter(
        _text(service, "uc-page-revenue-aaaaaaaa.md")
    )
    assert meta["source_assets"] == ["UC table main.f.rev"]


def test_missing_asset_link_api_is_tried_once_per_run_and_stays_quiet():
    client = FakeUCClient(DOMAINS, PAGES)
    importer, service, _ = _setup(client)

    summary = importer.import_selection(
        UCImportSelection(domain_ids=(FIN,), include_domain_overview=False)
    )

    assert client.link_calls == 1
    assert summary["counts"]["failed"] == 0
    meta = UCKnowledgeRenderer.parse_front_matter(
        _text(service, "uc-page-revenue-aaaaaaaa.md")
    )
    assert "source_assets" not in meta


def test_denied_page_listing_keeps_domain_overviews_and_explains():
    importer, service, _ = _setup(FakeUCClient(DOMAINS, PAGES, list_denied=True))

    summary = importer.import_selection(
        UCImportSelection(domain_ids=(FIN,), include_subdomains=False)
    )

    assert _names(service) == [F_FIN]
    assert summary["denied_domains"] == [FIN]
    assert "domain admin (MANAGE DOMAIN) rights" in summary["message"]
    assert "domain admin (MANAGE DOMAIN) rights" in _text(service, F_FIN)


def test_denied_page_listing_still_imports_pages_added_by_id():
    importer, service, _ = _setup(FakeUCClient(DOMAINS, PAGES, list_denied=True))

    importer.import_selection(
        UCImportSelection(
            domain_ids=(FIN,), page_ids=(PA,), include_domain_overview=False
        )
    )

    assert _names(service) == ["uc-page-revenue-aaaaaaaa.md"]


def test_denied_page_listing_with_nothing_else_raises_authorization_error():
    importer, _, _ = _setup(FakeUCClient(DOMAINS, PAGES, list_denied=True))

    with pytest.raises(AuthorizationError) as exc:
        importer.import_selection(
            UCImportSelection(domain_ids=(FIN,), include_domain_overview=False)
        )

    assert "add pages by link or ID" in exc.value.message


def test_page_domain_path_is_fetched_when_the_domain_list_hides_it():
    client = FakeUCClient(DOMAINS, PAGES)
    client.list_domains = lambda: []
    importer, service, _ = _setup(client)

    importer.import_selection(UCImportSelection(page_ids=(PB,)))

    meta = UCKnowledgeRenderer.parse_front_matter(
        _text(service, "uc-page-invoice-bbbbbbbb.md")
    )
    assert meta["domain_path"] == "Finance > Accounts Payable"


def _domains_denied_client() -> FakeUCClient:
    client = FakeUCClient(DOMAINS, PAGES)

    def _denied(*_a):
        raise AuthorizationError("Browsing Unity Catalog domains needs MANAGE DISCOVER")

    client.list_domains = _denied
    client.get_domain = _denied
    return client


def test_unresolved_domain_omits_domain_path_but_keeps_domain():
    importer, service, _ = _setup(_domains_denied_client())

    importer.import_selection(UCImportSelection(page_ids=(PB,)))

    text = _text(service, "uc-page-invoice-bbbbbbbb.md")
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert "domain_path" not in meta
    assert meta["domain"] == f"domains/{AP}"
    assert [line for line in text.splitlines() if AP in line] == [
        f'domain: "domains/{AP}"'
    ]


def test_domain_overview_is_skipped_with_a_note_when_domains_are_denied():
    importer, service, _ = _setup(_domains_denied_client())

    summary = importer.import_selection(
        UCImportSelection(domain_ids=(FIN,), page_ids=(PA,), include_subdomains=False)
    )

    assert _names(service) == ["uc-page-revenue-aaaaaaaa.md"]
    assert summary["counts"]["failed"] == 0
    assert summary["counts"]["skipped"] == 1
    assert "MANAGE DISCOVER" in summary["message"]
    assert summary["success"] is True


def test_progress_and_cancel_callbacks():
    importer, service, _ = _setup()
    seen = []

    summary = importer.import_selection(
        UCImportSelection(domain_ids=(FIN,)),
        on_progress=lambda done, total, name: seen.append((done, total)),
        is_cancelled=lambda: len(seen) >= 2,
    )

    assert seen == [(1, 4), (2, 4)]
    assert summary["cancelled"] is True


def test_non_uc_documents_are_ignored_by_the_index():
    importer, service, _ = _setup()
    service.prepare_upload(FOLDER, VERSION, "notes.md", b"# Notes")
    service.prepare_upload(
        FOLDER, VERSION, "uc-page-fake-12345678.md", b"no front matter"
    )

    assert importer.existing_documents() == {}


# -- refresh -------------------------------------------------------------------


def _imported():
    importer, service, client = _setup()
    importer.import_selection(UCImportSelection(domain_ids=(FIN,)))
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
    client.pages[PA]["body"] = "New definition"

    summary = refresher.refresh()

    assert summary["counts"]["updated"] == 1
    assert "New definition" in _text(service, "uc-page-revenue-aaaaaaaa.md")


def test_refresh_removes_deleted_pages_and_domains():
    refresher, service, client = _imported()
    del client.pages[PB]
    del client.domains[AP]

    summary = refresher.refresh()

    assert summary["counts"]["removed"] == 2
    assert _names(service) == [F_FIN, "uc-page-revenue-aaaaaaaa.md"]


def test_refresh_removes_published_page_moved_back_to_draft():
    refresher, service, client = _imported()
    client.pages[PA]["state"] = "DRAFT"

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
