// =====================================================
// KNOWLEDGE STORE — Import from Unity Catalog Pages and Domains
// =====================================================
// Each UC page becomes a Markdown document (uc-page-*.md) and each selected
// domain an overview document (uc-domain-*.md). Import and refresh run as
// background tasks; this module only starts them and follows their progress.

// Page ids are UUIDs; matches them inside full Discover links too.
const UC_PAGE_UUID = /[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/g;
const UC_LIST_DENIED = 'Listing the pages of a domain needs domain admin (MANAGE DOMAIN) rights in Unity Catalog. '
    + 'Add pages by link or ID below instead; domain overviews can still be imported.';
const UC_DOMAINS_DENIED = 'Browsing Unity Catalog domains needs the MANAGE DISCOVER permission (domain curator). '
    + 'Add pages by link or ID instead, or ask an admin to grant MANAGE DISCOVER to the app service principal.';

const UCKnowledge = {
    availability: null,
    currentDomainId: '',
    selectedDomains: new Map(),
    selectedPages: new Map(),
    linkPageIds: [],
    pageRequestSeq: 0,
    running: false,

    init() {
        const importBtn = document.getElementById('docUCImportBtn');
        const refreshBtn = document.getElementById('docUCRefreshBtn');
        const modalEl = document.getElementById('ucKnowledgeModal');
        if (!importBtn || !modalEl) return;

        importBtn.addEventListener('click', () => this.open());
        if (refreshBtn) refreshBtn.addEventListener('click', () => this.refreshFromUC());
        document.getElementById('ucImportBtn').addEventListener('click', () => this.startImport());
        document.getElementById('ucDomainTree').addEventListener('change', e => this.onDomainToggle(e));
        document.getElementById('ucDomainTree').addEventListener('click', e => this.onDomainOpen(e));
        document.getElementById('ucPageList').addEventListener('change', e => this.onPageToggle(e));
        ['ucIncludeDrafts', 'ucIncludeSubdomains'].forEach(id => {
            document.getElementById(id).addEventListener('change', () => this.reloadPages());
        });
        document.getElementById('ucIncludeOverview').addEventListener('change', () => this.updateSummary());
        document.getElementById('ucPageLinks').addEventListener('input', e => this.onLinksInput(e.target.value));
    },

    // -- modal --------------------------------------------------------

    async open() {
        if (window.isActiveVersion === false) return;
        this.selectedDomains.clear();
        this.selectedPages.clear();
        this.linkPageIds = [];
        document.getElementById('ucPageLinks').value = '';
        document.getElementById('ucPageLinks').classList.remove('border-primary');
        this.renderLinkCount({ ids: [], unrecognised: 0 }, '');
        this.currentDomainId = '';
        this.setProgress(null);
        this.updateSummary();
        document.getElementById('ucPageDomainLabel').textContent = '';
        document.getElementById('ucPageList').innerHTML =
            '<div class="text-muted small fst-italic">Select a domain to list its pages.</div>';
        bootstrap.Modal.getOrCreateInstance(document.getElementById('ucKnowledgeModal')).show();
        await this.loadAvailability();
        if (this.availability && this.availability.domains === 'available') {
            await this.loadDomains();
        }
    },

    async loadAvailability() {
        const tree = document.getElementById('ucDomainTree');
        tree.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span> Checking Unity Catalog...</div>';
        try {
            this.availability = await this.getJSON('/domain/documents/uc/availability');
        } catch (err) {
            this.availability = null;
            this.renderState([{ kind: 'warning', icon: 'bi-exclamation-triangle', text: err.message }]);
            this.showLinkOnly();
            return;
        }
        this.renderState(this.availabilityNotes(this.availability));
        if (this.availability.domains !== 'available') this.showLinkOnly();
    },

    // Domains cannot be browsed: point to the link / ID box instead of
    // leaving an empty tree, and move focus there.
    showLinkOnly() {
        document.getElementById('ucDomainTree').innerHTML = `
            <div class="text-muted small" data-uc-link-only>
                <i class="bi bi-link-45deg me-1" aria-hidden="true"></i>
                Domains cannot be browsed here. Use <strong>Add pages by link or ID</strong> below.
            </div>`;
        const links = document.getElementById('ucPageLinks');
        links.classList.add('border-primary');
        links.focus();
    },

    availabilityNotes(info) {
        const notes = [];
        if (info.domains === 'not_enabled') {
            notes.push({ kind: 'warning', icon: 'bi-slash-circle',
                text: 'The Unity Catalog Domains API is not enabled in this workspace.' });
        } else if (info.domains === 'denied') {
            notes.push({ kind: 'warning', icon: 'bi-shield-lock', text: UC_DOMAINS_DENIED });
        }
        if (info.pages === 'not_enabled') {
            notes.push({ kind: 'warning', icon: 'bi-slash-circle',
                text: 'The Knowledge Pages API is not enabled in this workspace. You can still import domain overview documents.' });
        } else if (info.pages === 'denied') {
            notes.push({ kind: 'warning', icon: 'bi-shield-lock', text: UC_LIST_DENIED });
        }
        if (this.usedAppIdentity(info.read_as)) notes.push(this.appIdentityNote());
        return notes;
    },

    usedAppIdentity(readAs) {
        return readAs === 'app' || readAs === 'mixed';
    },

    appIdentityNote() {
        return { kind: 'info', icon: 'bi-person-badge',
            text: 'Some content was read with the app identity because your user token was not allowed to read it.' };
    },

    renderState(notes) {
        const el = document.getElementById('ucKnowledgeState');
        el.innerHTML = notes.map(n => `
            <div class="alert alert-${n.kind} d-flex align-items-start py-2 mb-2" role="note">
                <i class="bi ${n.icon} me-2" aria-hidden="true"></i>
                <span class="small">${escapeHtml(n.text)}</span>
            </div>`).join('');
    },

    // Only a disabled API blocks page listing; a denial on the probe domain
    // does not mean every domain is denied, so other domains are still tried.
    pagesAvailable() {
        return !this.availability || this.availability.pages !== 'not_enabled';
    },

    // -- domains --------------------------------------------------------

    async loadDomains() {
        const tree = document.getElementById('ucDomainTree');
        tree.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span> Loading domains...</div>';
        try {
            const data = await this.getJSON('/domain/documents/uc/domains');
            if (!(data.domains || []).length) {
                tree.innerHTML = '<div class="text-muted small fst-italic"><i class="bi bi-info-circle"></i> No Unity Catalog domains are visible.</div>';
                return;
            }
            tree.innerHTML = `<ul class="uc-domain-tree">${this.renderNodes(data.domains)}</ul>`;
        } catch (err) {
            if (err.status === 403) {
                this.renderState([{ kind: 'warning', icon: 'bi-shield-lock', text: UC_DOMAINS_DENIED }]);
                this.showLinkOnly();
                return;
            }
            tree.innerHTML = `<div class="text-muted small"><i class="bi bi-exclamation-triangle text-warning"></i> ${escapeHtml(err.message)}</div>`;
        }
    },

    renderNodes(nodes) {
        return nodes.map(node => {
            const id = escapeHtml(node.id);
            const name = escapeHtml(node.name);
            const hint = escapeHtml([node.path || node.name, node.subtitle].filter(Boolean).join(' — '));
            const draft = node.draft ? ' <span class="badge text-bg-light border">Draft</span>' : '';
            const children = (node.children || []).length
                ? `<ul>${this.renderNodes(node.children)}</ul>` : '';
            return `
            <li>
                <div class="uc-domain-row" data-domain-row="${id}">
                    <input type="checkbox" class="form-check-input mt-0" data-domain-id="${id}"
                           data-domain-name="${name}" aria-label="Import all pages of ${name}">
                    <button type="button" class="uc-domain-open small" data-open-domain="${id}"
                            data-domain-name="${name}" title="${hint}">
                        <i class="bi bi-folder2 me-1" aria-hidden="true"></i>${name}${draft}
                    </button>
                </div>
                ${children}
            </li>`;
        }).join('');
    },

    onDomainToggle(event) {
        const box = event.target.closest('input[data-domain-id]');
        if (!box) return;
        if (box.checked) this.selectedDomains.set(box.dataset.domainId, box.dataset.domainName);
        else this.selectedDomains.delete(box.dataset.domainId);
        this.updateSummary();
    },

    onDomainOpen(event) {
        const btn = event.target.closest('[data-open-domain]');
        if (!btn) return;
        this.currentDomainId = btn.dataset.openDomain;
        document.querySelectorAll('#ucDomainTree .uc-domain-row').forEach(row => {
            row.classList.toggle('active', row.dataset.domainRow === this.currentDomainId);
        });
        document.getElementById('ucPageDomainLabel').textContent = `— ${btn.dataset.domainName}`;
        this.reloadPages();
    },

    // -- pages ----------------------------------------------------------

    async reloadPages() {
        const list = document.getElementById('ucPageList');
        if (!this.currentDomainId) return;
        if (!this.pagesAvailable()) {
            list.innerHTML = '<div class="text-muted small fst-italic"><i class="bi bi-slash-circle"></i> Pages cannot be listed in this workspace.</div>';
            return;
        }
        const seq = ++this.pageRequestSeq;
        list.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span> Loading pages...</div>';
        const params = new URLSearchParams({
            domain_id: this.currentDomainId,
            include_drafts: document.getElementById('ucIncludeDrafts').checked,
            include_subdomains: document.getElementById('ucIncludeSubdomains').checked,
        });
        try {
            const data = await this.getJSON(`/domain/documents/uc/pages?${params}`);
            if (seq !== this.pageRequestSeq) return;
            this.renderPages(data.pages || []);
            if (this.usedAppIdentity(data.read_as)) this.renderState([this.appIdentityNote()]);
        } catch (err) {
            if (seq !== this.pageRequestSeq) return;
            list.innerHTML = err.status === 403
                ? this.deniedPagesHtml()
                : `<div class="text-muted small"><i class="bi bi-exclamation-triangle text-warning"></i> ${escapeHtml(err.message)}</div>`;
        }
    },

    deniedPagesHtml() {
        return `<div class="text-muted small" data-uc-pages-denied>
            <i class="bi bi-shield-lock me-1" aria-hidden="true"></i>${escapeHtml(UC_LIST_DENIED)}</div>`;
    },

    // -- pages by link or ID ----------------------------------------------

    parseLinks(text) {
        const ids = [];
        let unrecognised = 0;
        String(text || '').split(/[\s,]+/).filter(Boolean).forEach(token => {
            const found = token.match(UC_PAGE_UUID);
            if (found) ids.push(found[found.length - 1].toLowerCase());
            else unrecognised += 1;
        });
        return { ids: Array.from(new Set(ids)), unrecognised };
    },

    onLinksInput(text) {
        const parsed = this.parseLinks(text);
        this.linkPageIds = parsed.ids;
        this.renderLinkCount(parsed, text);
        this.updateSummary();
    },

    renderLinkCount(parsed, text) {
        const el = document.getElementById('ucPageLinksCount');
        if (!String(text || '').trim()) {
            el.textContent = 'Reading a page you know works without domain admin rights.';
            return;
        }
        const n = parsed.ids.length;
        let msg = `${n} page${n === 1 ? '' : 's'} found`;
        if (parsed.unrecognised) {
            msg += `, ${parsed.unrecognised} entr${parsed.unrecognised === 1 ? 'y' : 'ies'} not recognised`;
        }
        el.textContent = msg;
    },

    allPageIds() {
        return Array.from(new Set([...this.selectedPages.keys(), ...this.linkPageIds]));
    },

    renderPages(pages) {
        const list = document.getElementById('ucPageList');
        if (!pages.length) {
            list.innerHTML = '<div class="text-muted small fst-italic"><i class="bi bi-journal"></i> No pages in this domain.</div>';
            return;
        }
        list.innerHTML = pages.map(page => {
            const id = escapeHtml(page.id);
            const title = escapeHtml(page.title);
            const checked = this.selectedPages.has(page.id) ? 'checked' : '';
            const draft = page.state === 'DRAFT'
                ? '<span class="badge text-bg-light border ms-1"><i class="bi bi-pencil me-1"></i>Draft</span>' : '';
            const description = page.description
                ? `<div class="text-muted small uc-page-description">${escapeHtml(page.description)}</div>` : '';
            return `
            <label class="uc-page-row d-flex align-items-start gap-2 py-2">
                <input type="checkbox" class="form-check-input mt-1" data-page-id="${id}"
                       data-page-title="${title}" ${checked}>
                <span class="flex-grow-1">
                    <span class="small fw-semibold">${title}</span>${draft}
                    ${description}
                </span>
            </label>`;
        }).join('');
    },

    onPageToggle(event) {
        const box = event.target.closest('input[data-page-id]');
        if (!box) return;
        if (box.checked) this.selectedPages.set(box.dataset.pageId, box.dataset.pageTitle);
        else this.selectedPages.delete(box.dataset.pageId);
        this.updateSummary();
    },

    updateSummary() {
        const domains = this.selectedDomains.size;
        const pages = this.allPageIds().length;
        const parts = [];
        if (domains) parts.push(`${domains} domain${domains === 1 ? '' : 's'}`);
        if (pages) parts.push(`${pages} page${pages === 1 ? '' : 's'}`);
        document.getElementById('ucSelectionSummary').textContent =
            parts.length ? `${parts.join(', ')} selected` : 'Nothing selected';
        const importable = pages > 0 || (domains > 0
            && (this.pagesAvailable() || document.getElementById('ucIncludeOverview').checked));
        document.getElementById('ucImportBtn').disabled = this.running || !importable;
    },

    // -- import / refresh ------------------------------------------------

    async startImport() {
        if (window.isActiveVersion === false || this.running) return;
        const payload = {
            domain_ids: Array.from(this.selectedDomains.keys()),
            page_ids: this.allPageIds(),
            include_subdomains: document.getElementById('ucIncludeSubdomains').checked,
            include_drafts: document.getElementById('ucIncludeDrafts').checked,
            include_domain_overview: document.getElementById('ucIncludeOverview').checked,
        };
        this.running = true;
        this.updateSummary();
        this.setProgress({ progress: 0, message: 'Starting import...' });
        try {
            const started = await this.postJSON('/domain/documents/uc/import', payload);
            const task = await this.follow(started.task_id, task => this.setProgress(task));
            this.reportSummary(task.result, 'Import');
            bootstrap.Modal.getOrCreateInstance(document.getElementById('ucKnowledgeModal')).hide();
        } catch (err) {
            showNotification('Import from UC Pages failed: ' + err.message, 'error');
        } finally {
            this.running = false;
            this.setProgress(null);
            this.updateSummary();
            if (typeof DocManager !== 'undefined') DocManager.refreshList();
        }
    },

    async refreshFromUC() {
        if (window.isActiveVersion === false || this.running) return;
        const confirmed = await showConfirmDialog({
            title: 'Refresh from Unity Catalog',
            message: 'Re-read every document imported from UC Pages and Domains. Changed documents are updated; documents whose page was deleted or moved back to draft are removed.',
            confirmText: 'Refresh',
            icon: 'arrow-repeat',
        });
        if (!confirmed) return;
        const btn = document.getElementById('docUCRefreshBtn');
        this.running = true;
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> Refreshing...';
        try {
            const started = await this.postJSON('/domain/documents/uc/refresh', {});
            const task = await this.follow(started.task_id);
            this.reportSummary(task.result, 'Refresh');
        } catch (err) {
            showNotification('Refresh from UC failed: ' + err.message, 'error');
        } finally {
            this.running = false;
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i> Refresh from UC';
            if (typeof DocManager !== 'undefined') DocManager.refreshList();
        }
    },

    follow(taskId, onProgress = null) {
        if (typeof refreshTasks === 'function') refreshTasks();
        return waitForTask(taskId, onProgress);
    },

    reportSummary(result, label) {
        const summary = result || {};
        const failed = (summary.counts || {}).failed || 0;
        showNotification(`${label} from UC: ${summary.message || 'done'}`, failed ? 'warning' : 'success');
        if (this.usedAppIdentity(summary.read_as)) {
            showNotification('Some content was read with the app identity, not your user token.', 'info');
        }
    },

    setProgress(task) {
        const wrap = document.getElementById('ucImportProgress');
        if (!task) {
            wrap.classList.add('d-none');
            return;
        }
        wrap.classList.remove('d-none');
        const pct = Math.max(0, Math.min(100, task.progress || 0));
        const bar = document.getElementById('ucImportProgressBar');
        bar.style.width = `${pct}%`;
        bar.parentElement.setAttribute('aria-valuenow', String(pct));
        document.getElementById('ucImportProgressText').textContent = task.message || '';
    },

    // -- HTTP -------------------------------------------------------------

    async getJSON(url) {
        const resp = await fetch(url, { credentials: 'same-origin' });
        return this.readJSON(resp);
    },

    async postJSON(url, body) {
        const resp = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
            credentials: 'same-origin',
        });
        return this.readJSON(resp);
    },

    async readJSON(resp) {
        let data = {};
        try { data = await resp.json(); } catch (_) { data = {}; }
        if (!resp.ok || data.success === false) {
            const err = new Error(data.message || data.detail || `HTTP ${resp.status}`);
            err.status = resp.status;
            throw err;
        }
        return data;
    },
};

document.addEventListener('DOMContentLoaded', () => UCKnowledge.init());
