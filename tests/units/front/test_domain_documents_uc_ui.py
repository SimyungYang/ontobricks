"""UI contracts for the Knowledge Store "Import from UC Pages" flow."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONT = REPO_ROOT / "src/front"
UC_JS = FRONT / "static/domain/js/domain-documents-uc.js"
UC_CSS = FRONT / "static/domain/css/domain-documents-uc.css"
DOCS_JS = FRONT / "static/domain/js/domain-documents.js"
UTILS_JS = FRONT / "static/global/js/utils.js"
TASK_JS = FRONT / "static/global/js/task-tracker.js"
PERMISSIONS_CSS = FRONT / "static/global/css/permissions.css"
DOCS_HTML = FRONT / "templates/partials/domain/_domain_documents.html"
MODAL_HTML = FRONT / "templates/partials/domain/_domain_documents_uc_modal.html"
DOMAIN_HTML = FRONT / "templates/domain.html"
NODE = shutil.which("node")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_section_header_has_import_and_refresh_actions_with_primary_last():
    html = _read(DOCS_HTML)
    header = html[
        html.index('class="section-header') : html.index("domain-documents-stack")
    ]
    assert header.index("onto-discuss-btn") < header.index('id="docUCRefreshBtn"')
    assert header.index('id="docUCRefreshBtn"') < header.index('id="docUCImportBtn"')
    assert 'class="btn btn-sm btn-primary" id="docUCImportBtn"' in header
    assert "Import from UC Pages" in header and "Refresh from UC" in header


def test_modal_is_page_level_and_assets_are_cache_busted():
    html = _read(DOMAIN_HTML)
    assert '{% include "partials/domain/_domain_documents_uc_modal.html" %}' in html
    assert html.index("_domain_documents_uc_modal.html") > html.rindex(
        "sidebar-section"
    )
    assert "domain/js/domain-documents-uc.js') }}?v={{ asset_version }}" in html
    assert "domain/css/domain-documents-uc.css') }}?v={{ asset_version }}" in html
    assert html.index("domain-documents.js") < html.index("domain-documents-uc.js")


def test_modal_has_tree_page_list_options_and_states():
    html = _read(MODAL_HTML)
    for needle in (
        'id="ucKnowledgeModal"',
        'id="ucDomainTree"',
        'id="ucPageList"',
        'id="ucIncludeDrafts"',
        'id="ucIncludeSubdomains"',
        'id="ucIncludeOverview"',
        'id="ucKnowledgeState"',
        'id="ucImportBtn"',
        'id="ucPageLinks"',
        'id="ucPageLinksCount"',
        "Add pages by link or ID",
        'data-bs-dismiss="modal"',
    ):
        assert needle in html, needle


def test_link_input_lives_outside_the_browse_panes_and_is_never_disabled():
    html = _read(MODAL_HTML)
    assert html.index('id="ucPageLinks"') > html.index('id="ucPageList"')
    js = _read(UC_JS)
    assert "ucPageLinks').disabled" not in js
    assert "this.allPageIds()" in js


def test_new_templates_have_no_inline_css_or_js():
    for path in (MODAL_HTML, DOCS_HTML):
        html = _read(path)
        assert "<script" not in html and "<style" not in html
        assert "style=" not in html


def test_new_ui_files_are_english_only():
    hangul = re.compile(r"[ㄱ-힝]")
    for path in (UC_JS, UC_CSS, MODAL_HTML):
        assert not hangul.search(_read(path)), path.name


def test_uc_actions_are_gated_for_read_only_and_viewers():
    css = _read(PERMISSIONS_CSS)
    for btn in ("#docUCImportBtn", "#docUCRefreshBtn"):
        assert (
            f"body:is(.read-only-version, .role-viewer, .read-only-locked) {btn},"
            in css
        )


def test_js_uses_backend_endpoints_task_tracker_and_app_dialogs():
    js = _read(UC_JS)
    for needle in (
        "/domain/documents/uc/availability",
        "/domain/documents/uc/domains",
        "/domain/documents/uc/pages?",
        "/domain/documents/uc/import",
        "/domain/documents/uc/refresh",
        "waitForTask(taskId, onProgress)",
        "showConfirmDialog({",
        "bootstrap.Modal.getOrCreateInstance(",
        "DocManager.refreshList()",
    ):
        assert needle in js, needle
    assert not re.search(r"\b(alert|confirm|prompt)\(", js)
    assert "new bootstrap.Modal(" not in js


def test_js_shows_not_enabled_and_app_identity_states():
    js = _read(UC_JS)
    assert "The Knowledge Pages API is not enabled in this workspace." in js
    assert "The Unity Catalog Domains API is not enabled in this workspace." in js
    assert "readAs === 'app' || readAs === 'mixed'" in js
    assert "Some content was read with the app identity" in js
    assert "domain admin (MANAGE DOMAIN) rights" in js
    assert "MANAGE DISCOVER permission (domain curator)" in js
    assert "showLinkOnly()" in js
    assert "err.status === 403" in js


def test_task_tracker_deep_links_uc_tasks_to_the_knowledge_store():
    js = _read(TASK_JS)
    assert "'knowledge_store_uc_import': '/domain#documents'" in js
    assert "'knowledge_store_uc_refresh': '/domain#documents'" in js


def test_document_list_labels_uc_documents():
    js = _read(DOCS_JS)
    assert "${sourceBadge(f.name)}" in js
    assert "UC Page" in js and "UC Domain" in js


def _top_level_function(js: str, name: str) -> str:
    match = re.search(rf"^function {name}\(.*?^\}}", js, re.S | re.M)
    assert match, f"function {name} not found"
    return match.group(0)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_rendering_escapes_untrusted_uc_strings_and_badges_files():
    utils = _read(UTILS_JS)
    escapes = re.search(r"^const _HTML_ESCAPES = .*?;$", utils, re.M).group(0)
    source = "\n".join(
        [
            escapes,
            _top_level_function(utils, "escapeHtml"),
            _top_level_function(_read(DOCS_JS), "sourceBadge"),
            _read(UC_JS),
        ]
    )
    script = textwrap.dedent("""
        const assert = require('assert');
        const pageList = { innerHTML: '' };
        const tree = { innerHTML: '' };
        const classes = new Set();
        let focused = false;
        const links = {
            classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
            focus: () => { focused = true; },
        };
        const els = { ucPageList: pageList, ucDomainTree: tree, ucPageLinks: links };
        global.window = {};
        global.document = {
            addEventListener: () => {},
            getElementById: (id) => els[id] || null,
        };
        eval(SOURCE + '; global.UCKnowledge = UCKnowledge; global.sourceBadge = sourceBadge;');

        const evil = '<img src=x onerror=alert(1)>';
        const nodesHtml = UCKnowledge.renderNodes([
            {
                id: 'fin"x', name: evil, subtitle: evil,
                children: [{ id: 'ap', name: 'AP', children: [] }],
            },
        ]);
        assert(!nodesHtml.includes('<img'), nodesHtml);
        assert(nodesHtml.includes('&lt;img'));
        assert(nodesHtml.includes('data-domain-id="fin&quot;x"'));
        assert(nodesHtml.includes('<ul>'), 'children are nested');

        // Domains denied: actionable MANAGE DISCOVER note + link box, no empty tree.
        const denied = UCKnowledge.availabilityNotes({
            domains: 'denied', pages: 'unknown', read_as: 'user',
        });
        assert(denied[0].text.includes('MANAGE DISCOVER'));
        assert(denied[0].text.includes('Add pages by link or ID'));
        assert(denied[0].text.includes('app service principal'));
        UCKnowledge.showLinkOnly();
        assert(tree.innerHTML.includes('Add pages by link or ID'));
        assert(classes.has('border-primary') && focused);

        UCKnowledge.renderPages([{ id: 'p1', title: evil, description: evil, state: 'DRAFT' }]);
        assert(!pageList.innerHTML.includes('<img'));
        assert(pageList.innerHTML.includes('Draft'));

        const notes = UCKnowledge.availabilityNotes({
            domains: 'available', pages: 'not_enabled', read_as: 'app',
        });
        assert.strictEqual(notes.length, 2);
        assert(notes[0].text.includes('Knowledge Pages API is not enabled'));
        assert(notes[1].text.includes('app identity'));

        const mixed = UCKnowledge.availabilityNotes({
            domains: 'available', pages: 'denied', read_as: 'mixed',
        });
        assert(mixed[0].text.includes('domain admin (MANAGE DOMAIN) rights'));
        assert(mixed[0].text.includes('by link or ID'));
        assert(mixed[1].text.includes('Some content was read with the app identity'));
        assert(!UCKnowledge.usedAppIdentity('user'));

        // Denied listing must not block page listing of other domains.
        UCKnowledge.availability = { pages: 'denied' };
        assert(UCKnowledge.pagesAvailable());
        UCKnowledge.availability = { pages: 'not_enabled' };
        assert(!UCKnowledge.pagesAvailable());
        assert(UCKnowledge.deniedPagesHtml().includes('domain admin'));

        const uuid = '0f1e2d3c-aaaa-4bbb-8ccc-1234567890ab';
        const parsed = UCKnowledge.parseLinks(
            `https://ws.cloud.databricks.com/discover/pages/${uuid.toUpperCase()}?o=123#x,` +
            ` pages/${uuid}\nnot-a-page   ${'1'.repeat(8)}-2222-3333-4444-555555555555`);
        assert.deepStrictEqual(parsed.ids, [uuid, '11111111-2222-3333-4444-555555555555']);
        assert.strictEqual(parsed.unrecognised, 1);

        assert(sourceBadge('uc-page-revenue-1234abcd.md').includes('UC Page'));
        assert(sourceBadge('uc-domain-fin-fin.md').includes('UC Domain'));
        assert.strictEqual(sourceBadge('spec.pdf'), '');
        """).replace("SOURCE", json.dumps(source))
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
