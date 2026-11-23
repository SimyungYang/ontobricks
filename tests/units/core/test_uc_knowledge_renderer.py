"""UCKnowledgeRenderer: filenames, front matter round-trip, page / domain Markdown."""

from __future__ import annotations

import pytest

from back.core.databricks.knowledge import UCDomainTree, UCKnowledgeRenderer

pytestmark = pytest.mark.unit

PAGE = {
    "name": "pages/1234abcd-ef00-1111-2222-333344445555",
    "domain": "domains/fin",
    "display_name": "Net Revenue",
    "body": "Net revenue is gross sales minus returns.",
    "synonyms": ["turnover", "sales"],
    "description": 'Recognised "net" amount\nper fiscal month',
    "state": "PUBLISHED",
    "update_time": "2026-11-01T00:00:00Z",
}


def test_page_filename_uses_slug_and_first_eight_of_uuid():
    assert UCKnowledgeRenderer.page_filename(PAGE) == "uc-page-net-revenue-1234abcd.md"


def test_filename_keeps_unicode_titles_readable():
    page = {**PAGE, "display_name": "매출 / 순매출: Net (v2)"}
    assert (
        UCKnowledgeRenderer.page_filename(page)
        == "uc-page-매출-순매출-net-v2-1234abcd.md"
    )


def test_filename_never_contains_path_separators_or_dots():
    page = {**PAGE, "display_name": "../../etc/passwd \\ x.y"}
    filename = UCKnowledgeRenderer.page_filename(page)
    stem = filename.removesuffix(".md")
    assert "/" not in filename and "\\" not in filename and "." not in stem


def test_filename_slug_is_capped():
    page = {**PAGE, "display_name": "word " * 100}
    slug = UCKnowledgeRenderer.page_filename(page).split("-1234abcd")[0]
    assert len(slug.removeprefix("uc-page-")) <= UCKnowledgeRenderer.SLUG_MAX_CHARS


def test_empty_title_falls_back_to_untitled():
    assert UCKnowledgeRenderer.slug("///") == "untitled"


LIVE_DOMAIN = {
    "name": "domains/4c1d2e3f-0000-4000-8000-000000000001",
    "domain_id": "4c1d2e3f-0000-4000-8000-000000000001",
    "tag_key": "7-Eleven Loyalty/Membership",
    "subtitle": "Members and points",
    "description": "Loyalty programme concepts.",
    "icon": {"name": "ADDRESS_BOOK", "color": "#00AA00"},
    "parent_domain_id": "9a8b7c6d-0000-4000-8000-000000000002",
    "effective_draft": False,
    "business_owner_ids": [1],
    "technical_owner_ids": [],
}


def test_domain_label_is_last_tag_key_segment():
    assert UCKnowledgeRenderer.domain_label(LIVE_DOMAIN) == "Membership"
    assert UCKnowledgeRenderer.domain_tag_path(LIVE_DOMAIN) == [
        "7-Eleven Loyalty",
        "Membership",
    ]


def test_domain_label_falls_back_to_subtitle_then_id():
    no_tag = {**LIVE_DOMAIN, "tag_key": ""}
    assert UCKnowledgeRenderer.domain_label(no_tag) == "Members and points"
    assert UCKnowledgeRenderer.domain_label({"domain_id": "d1"}) == "d1"


def test_domain_filename_uses_tag_key_label_and_id8():
    assert (
        UCKnowledgeRenderer.domain_filename(LIVE_DOMAIN)
        == "uc-domain-membership-4c1d2e3f.md"
    )


def test_domain_overview_title_and_path_come_from_tag_key():
    path = UCDomainTree([LIVE_DOMAIN]).path(LIVE_DOMAIN["domain_id"])
    text = UCKnowledgeRenderer.render_domain(LIVE_DOMAIN, path, [], [], False)
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert meta["title"] == "Membership"
    assert meta["domain_path"] == "7-Eleven Loyalty > Membership"
    assert meta["tag_key"] == "7-Eleven Loyalty/Membership"
    assert "# Membership (Unity Catalog domain)" in text


def test_is_uc_document_matches_only_imported_markdown():
    assert UCKnowledgeRenderer.is_uc_document("uc-page-a-12345678.md")
    assert UCKnowledgeRenderer.is_uc_document("uc-domain-a-12345678.md")
    assert not UCKnowledgeRenderer.is_uc_document("uc-page-a.pdf")
    assert not UCKnowledgeRenderer.is_uc_document("spec.md")


def test_page_front_matter_round_trips_through_parser():
    text = UCKnowledgeRenderer.render_page(PAGE, ["Corp", "Finance"])
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert meta["source"] == "uc_page"
    assert meta["uc_resource"] == PAGE["name"]
    assert meta["state"] == "PUBLISHED"
    assert meta["domain_path"] == "Corp > Finance"
    assert meta["synonyms"] == ["turnover", "sales"]
    assert meta["description"] == PAGE["description"]


def test_page_document_contains_title_heading_and_body():
    text = UCKnowledgeRenderer.render_page(PAGE, ["Finance"])
    assert "\n# Net Revenue\n\nNet revenue is gross sales minus returns.\n" in text


def test_body_with_own_heading_is_not_given_a_second_one():
    page = {**PAGE, "body": "# Revenue\n\nText"}
    text = UCKnowledgeRenderer.render_page(page, [])
    assert "# Net Revenue" not in text
    assert text.count("# Revenue") == 1


def test_uc_table_links_are_listed_by_full_name():
    links = {
        "SOURCE": [
            {"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "main.sales.orders"}
        ],
        "RELATED_ASSETS": [
            {"asset_type": "ASSET_TYPE_WORKSPACE_DASHBOARD", "asset_id": "01ef"},
            {"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "4f1c-uuid"},
        ],
    }
    meta = UCKnowledgeRenderer.parse_front_matter(
        UCKnowledgeRenderer.render_page(PAGE, [], links)
    )
    assert meta["source_assets"] == ["UC table main.sales.orders"]
    assert meta["related_assets"] == ["Dashboard 01ef", "UC table (id 4f1c-uuid)"]


def test_unknown_asset_type_is_described_from_its_enum():
    link = {"asset_type": "ASSET_TYPE_SOMETHING_NEW", "asset_id": "x1"}
    assert UCKnowledgeRenderer.describe_asset(link) == "something new x1"


def test_rendering_is_deterministic_regardless_of_link_order():
    a = {"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "c.s.a"}
    b = {"asset_type": "ASSET_TYPE_UC_TABLE", "asset_id": "c.s.b"}
    first = UCKnowledgeRenderer.render_page(PAGE, [], {"SOURCE": [a, b]})
    second = UCKnowledgeRenderer.render_page(PAGE, [], {"SOURCE": [b, a]})
    assert first == second


def test_parse_front_matter_without_block_returns_empty():
    assert UCKnowledgeRenderer.parse_front_matter("# Just markdown") == {}
    assert UCKnowledgeRenderer.parse_front_matter('---\nsource: "uc_page"\n') == {}


def test_domain_overview_lists_owners_hierarchy_and_pages():
    domain = {
        "name": "domains/fin",
        "domain_id": "fin",
        "subtitle": "Money matters",
        "description": "All finance concepts.",
        "tag_key": "domain",
        "business_owner_ids": [11],
        "technical_owner_ids": [22, 33],
    }
    pages = [
        {"display_name": "Revenue", "description": "Top line", "state": "PUBLISHED"},
        {"display_name": "Accrual", "state": "DRAFT"},
    ]
    text = UCKnowledgeRenderer.render_domain(
        domain, ["Corp", "fin"], [{"domain_id": "fin-ap"}], pages, True
    )
    meta = UCKnowledgeRenderer.parse_front_matter(text)
    assert meta["source"] == "uc_domain"
    assert meta["uc_resource"] == "domains/fin"
    assert meta["includes_drafts"] is True
    assert "> Money matters" in text
    assert "- Technical owners (principal IDs): 22, 33" in text
    assert "- Parent domain: Corp" in text
    assert "- Subdomains: fin-ap" in text
    assert text.index("**Accrual** (draft)") < text.index("**Revenue** — Top line")


def test_domain_overview_explains_missing_page_index():
    text = UCKnowledgeRenderer.render_domain(
        {"domain_id": "fin"}, ["fin"], [], None, False, "Pages API off."
    )
    assert "## Pages\n\nPages API off." in text


def test_domain_tree_nodes_use_tag_key_labels_and_paths():
    parent = {"domain_id": "p", "tag_key": "XLSMART"}
    child = {
        "domain_id": "c",
        "tag_key": "XLSMART/Product & Device",
        "parent_domain_id": "p",
    }
    nodes = UCDomainTree([parent, child]).to_nodes()
    assert nodes[0]["name"] == "XLSMART"
    assert nodes[0]["children"][0]["name"] == "Product & Device"
    assert nodes[0]["children"][0]["path"] == "XLSMART > Product & Device"


def test_domain_tree_builds_paths_children_and_nested_nodes():
    tree = UCDomainTree(
        [
            {"domain_id": "corp"},
            {"domain_id": "fin", "parent_domain_id": "corp"},
            {"domain_id": "ap", "parent_domain_id": "fin"},
            {"domain_id": "hr", "parent_domain_id": "corp"},
        ]
    )
    assert tree.path("ap") == ["corp", "fin", "ap"]
    assert tree.descendants("corp") == ["fin", "hr", "ap"]
    nodes = tree.to_nodes()
    assert [n["id"] for n in nodes] == ["corp"]
    assert [c["id"] for c in nodes[0]["children"]] == ["fin", "hr"]


def test_domain_tree_path_survives_cycles_and_unknown_parents():
    tree = UCDomainTree(
        [
            {"domain_id": "a", "parent_domain_id": "b"},
            {"domain_id": "b", "parent_domain_id": "a"},
            {"domain_id": "c", "parent_domain_id": "missing"},
        ]
    )
    assert tree.path("a") == ["b", "a"]
    assert tree.path("c") == ["c"]
    assert tree.path("unknown") == []
