"""Render Unity Catalog pages and domains as Knowledge Store Markdown documents.

Each document starts with a small YAML front matter block (one ``key: value``
per line, string values JSON-quoted so they are valid YAML) followed by the
Markdown content. The front matter keeps the source resource name
(``uc_resource``) so a later refresh can find the page or domain again from
the stored ``parsed_text`` alone.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


class UCKnowledgeRenderer:
    """Turn UC page / domain payloads into Knowledge Store Markdown files."""

    SOURCE_PAGE = "uc_page"
    SOURCE_DOMAIN = "uc_domain"
    PAGE_PREFIX = "uc-page-"
    DOMAIN_PREFIX = "uc-domain-"
    SLUG_MAX_CHARS = 60
    SHORT_ID_CHARS = 8

    ASSET_LABELS = {
        "ASSET_TYPE_UC_TABLE": "UC table",
        "ASSET_TYPE_WORKSPACE_DASHBOARD": "Dashboard",
        "ASSET_TYPE_WORKSPACE_GENIE_AGENT": "Genie space",
        "ASSET_TYPE_WORKSPACE_NOTEBOOK": "Notebook",
        "ASSET_TYPE_WORKSPACE_APP": "App",
        "ASSET_TYPE_WORKSPACE_DBSQL_QUERY": "SQL query",
        "ASSET_TYPE_ACCOUNT_PAGE": "Knowledge page",
        "ASSET_TYPE_ACCOUNT_USER": "User",
        "ASSET_TYPE_EXTERNAL_URL": "External link",
    }

    _UNSAFE_SLUG_CHARS = re.compile(r"[^\w]+", re.UNICODE)
    _FRONT_MATTER_LINE = re.compile(r"^([a-z_]+):\s?(.*)$")

    # -- filenames -----------------------------------------------------

    @classmethod
    def is_uc_document(cls, filename: str) -> bool:
        """True for files this importer wrote (page or domain documents)."""
        name = filename or ""
        return name.endswith(".md") and (
            name.startswith(cls.PAGE_PREFIX) or name.startswith(cls.DOMAIN_PREFIX)
        )

    @classmethod
    def page_filename(cls, page: Dict[str, Any]) -> str:
        """``uc-page-<slug>-<id8>.md`` for a page payload."""
        return cls._filename(
            cls.PAGE_PREFIX, page.get("display_name") or "page", page.get("name", "")
        )

    @classmethod
    def domain_filename(cls, domain: Dict[str, Any]) -> str:
        """``uc-domain-<slug>-<id8>.md`` for a domain payload."""
        return cls._filename(
            cls.DOMAIN_PREFIX,
            cls.domain_label(domain),
            domain.get("domain_id") or domain.get("name", ""),
        )

    @classmethod
    def slug(cls, text: str) -> str:
        """Readable, filename-safe slug; keeps Unicode letters and digits."""
        normalized = unicodedata.normalize("NFKC", str(text or "")).lower()
        slug = cls._UNSAFE_SLUG_CHARS.sub("-", normalized).replace("_", "-")
        slug = re.sub(r"-{2,}", "-", slug).strip("-")
        return slug[: cls.SLUG_MAX_CHARS].rstrip("-") or "untitled"

    @classmethod
    def short_id(cls, resource: str) -> str:
        """First 8 alphanumerics of a resource id (``pages/<uuid>`` or bare id)."""
        bare = str(resource or "").rstrip("/").rsplit("/", 1)[-1]
        compact = re.sub(r"[^0-9A-Za-z]", "", bare).lower()
        return compact[: cls.SHORT_ID_CHARS] or "noid"

    @classmethod
    def _filename(cls, prefix: str, title: str, resource: str) -> str:
        return f"{prefix}{cls.slug(title)}-{cls.short_id(resource)}.md"

    # -- labels ----------------------------------------------------------

    @staticmethod
    def domain_tag_path(domain: Dict[str, Any]) -> List[str]:
        """Hierarchy segments of a domain's ``tag_key`` (``"A/B"`` -> ``[A, B]``)."""
        parts = str(domain.get("tag_key") or "").split("/")
        return [part.strip() for part in parts if part.strip()]

    @classmethod
    def domain_label(cls, domain: Dict[str, Any]) -> str:
        """Human label of a domain.

        UC domains have no display-name field; ``tag_key`` is the human,
        ``/``-separated hierarchical name, so its last segment is the label.
        Falls back to ``subtitle``, then the domain id.
        """
        segments = cls.domain_tag_path(domain)
        if segments:
            return segments[-1]
        return str(
            domain.get("subtitle")
            or domain.get("domain_id")
            or str(domain.get("name", "")).rsplit("/", 1)[-1]
            or "domain"
        )

    @classmethod
    def describe_asset(cls, link: Dict[str, Any]) -> str:
        """One-line description of an asset link (UC tables by full name)."""
        asset_type = str(link.get("asset_type") or "")
        asset_id = str(link.get("asset_id") or "").strip()
        label = cls.ASSET_LABELS.get(
            asset_type,
            asset_type.removeprefix("ASSET_TYPE_").replace("_", " ").lower() or "asset",
        )
        if asset_type == "ASSET_TYPE_UC_TABLE":
            parts = asset_id.split(".")
            if len(parts) == 3 and all(parts):
                return f"{label} {asset_id}"
            return f"{label} (id {asset_id})"
        return f"{label} {asset_id}".strip()

    # -- rendering -------------------------------------------------------

    @classmethod
    def render_page(
        cls,
        page: Dict[str, Any],
        domain_path: Sequence[str],
        links: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> str:
        """Markdown document for one Knowledge Page."""
        links = links or {}
        title = str(page.get("display_name") or "Untitled page")
        fields: List[Tuple[str, Any]] = [
            ("source", cls.SOURCE_PAGE),
            ("uc_resource", page.get("name", "")),
            ("title", title),
            ("domain", page.get("domain", "")),
            ("domain_path", " > ".join(domain_path)),
            ("synonyms", list(page.get("synonyms") or [])),
            ("description", page.get("description", "")),
            ("state", page.get("state", "")),
            ("update_time", page.get("update_time", "")),
            ("source_assets", cls._assets(links.get("SOURCE"))),
            ("related_assets", cls._assets(links.get("RELATED_ASSETS"))),
        ]
        body = str(page.get("body") or "").strip()
        heading = "" if body.startswith("# ") else f"# {title}\n\n"
        return f"{cls._front_matter(fields)}\n{heading}{body}\n"

    @classmethod
    def render_domain(
        cls,
        domain: Dict[str, Any],
        domain_path: Sequence[str],
        subdomains: Sequence[Dict[str, Any]],
        pages: Optional[Sequence[Dict[str, Any]]],
        includes_drafts: bool,
        pages_note: str = "",
    ) -> str:
        """Markdown overview of one UC domain.

        ``pages=None`` means the page index could not be read; ``pages_note``
        then explains why in the document.
        """
        label = cls.domain_label(domain)
        fields: List[Tuple[str, Any]] = [
            ("source", cls.SOURCE_DOMAIN),
            (
                "uc_resource",
                domain.get("name") or f"domains/{domain.get('domain_id', '')}",
            ),
            ("title", label),
            ("domain_path", " > ".join(domain_path)),
            ("tag_key", domain.get("tag_key", "")),
            ("draft", bool(domain.get("effective_draft"))),
            ("includes_drafts", bool(includes_drafts)),
            ("update_time", domain.get("update_time", "")),
        ]
        lines = [f"# {label} (Unity Catalog domain)", ""]
        if domain.get("subtitle"):
            lines += [f"> {domain['subtitle']}", ""]
        if domain.get("description"):
            lines += [str(domain["description"]).strip(), ""]
        lines += cls._domain_owners(domain)
        lines += cls._domain_hierarchy(domain_path, subdomains)
        lines += cls._domain_pages(pages, pages_note)
        return f"{cls._front_matter(fields)}\n" + "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _domain_owners(domain: Dict[str, Any]) -> List[str]:
        business = [str(i) for i in domain.get("business_owner_ids") or []]
        technical = [str(i) for i in domain.get("technical_owner_ids") or []]
        if not business and not technical:
            return []
        lines = ["## Owners", ""]
        if business:
            lines.append(f"- Business owners (principal IDs): {', '.join(business)}")
        if technical:
            lines.append(f"- Technical owners (principal IDs): {', '.join(technical)}")
        return lines + [""]

    @classmethod
    def _domain_hierarchy(
        cls, domain_path: Sequence[str], subdomains: Sequence[Dict[str, Any]]
    ) -> List[str]:
        lines = ["## Hierarchy", ""]
        if len(domain_path) > 1:
            lines.append(f"- Parent domain: {domain_path[-2]}")
        else:
            lines.append("- Top-level domain")
        names = sorted(cls.domain_label(d) for d in subdomains)
        if names:
            lines.append(f"- Subdomains: {', '.join(names)}")
        return lines + [""]

    @staticmethod
    def _domain_pages(
        pages: Optional[Sequence[Dict[str, Any]]], pages_note: str
    ) -> List[str]:
        lines = ["## Pages", ""]
        if pages is None:
            return lines + [pages_note or "Page index unavailable.", ""]
        if not pages:
            return lines + ["No pages in this domain.", ""]
        ordered = sorted(pages, key=lambda p: str(p.get("display_name") or "").lower())
        for page in ordered:
            entry = f"- **{page.get('display_name') or 'Untitled page'}**"
            if page.get("description"):
                entry += f" — {page['description']}"
            if page.get("state") == "DRAFT":
                entry += " (draft)"
            lines.append(entry)
        return lines + [""]

    @classmethod
    def _assets(cls, links: Optional[Iterable[Dict[str, Any]]]) -> List[str]:
        return sorted(cls.describe_asset(link) for link in links or [])

    # -- front matter ----------------------------------------------------

    @staticmethod
    def _front_matter(fields: Sequence[Tuple[str, Any]]) -> str:
        lines = ["---"]
        for key, value in fields:
            if value in ("", None, []):
                continue
            if isinstance(value, list) and key.endswith("_assets"):
                lines.append(f"{key}:")
                lines += [f"  - {json.dumps(v, ensure_ascii=False)}" for v in value]
            else:
                lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        lines.append("---")
        return "\n".join(lines) + "\n"

    @classmethod
    def parse_front_matter(cls, text: str) -> Dict[str, Any]:
        """Parse the leading front matter block written by this class.

        Returns ``{}`` when the text has no front matter. Top-level values are
        JSON-decoded (raw string on failure); ``  - item`` lines extend the
        preceding list key.
        """
        lines = (text or "").splitlines()
        if not lines or lines[0].strip() != "---":
            return {}
        fields: Dict[str, Any] = {}
        current_list: Optional[str] = None
        for line in lines[1:]:
            if line.strip() == "---":
                return fields
            if current_list and line.startswith("  - "):
                fields[current_list].append(cls._decode(line[4:]))
                continue
            match = cls._FRONT_MATTER_LINE.match(line)
            if not match:
                continue
            key, raw = match.group(1), match.group(2).strip()
            current_list = key if raw == "" else None
            fields[key] = [] if raw == "" else cls._decode(raw)
        return {}

    @staticmethod
    def _decode(raw: str) -> Any:
        try:
            return json.loads(raw)
        except ValueError:
            return raw.strip()
