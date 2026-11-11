"""In-memory hierarchy of the Unity Catalog domains visible to the caller."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from back.core.databricks.knowledge.UCKnowledgeRenderer import UCKnowledgeRenderer


class UCDomainTree:
    """Index UC domains by id and answer path / children / subtree questions."""

    MAX_DEPTH = 32

    def __init__(self, domains: Sequence[Dict[str, Any]]) -> None:
        self._by_id: Dict[str, Dict[str, Any]] = {}
        for domain in domains:
            domain_id = self.domain_id(domain)
            if domain_id:
                self._by_id[domain_id] = domain
        self._children: Dict[str, List[str]] = {}
        for domain_id, domain in self._by_id.items():
            parent = str(domain.get("parent_domain_id") or "")
            if parent in self._by_id:
                self._children.setdefault(parent, []).append(domain_id)

    @staticmethod
    def domain_id(domain: Dict[str, Any]) -> str:
        """Bare id of a domain payload (``domain_id`` or the tail of ``name``)."""
        return str(
            domain.get("domain_id") or str(domain.get("name", "")).rsplit("/", 1)[-1]
        ).strip()

    def get(self, domain_id: str) -> Optional[Dict[str, Any]]:
        """Return the domain payload, or ``None`` when it is not visible."""
        return self._by_id.get(domain_id)

    def path(self, domain_id: str) -> List[str]:
        """Labels from the root domain down to *domain_id*; ``[]`` if unknown.

        A ``tag_key`` such as ``"Retail/Loyalty"`` already spells the whole
        hierarchy; otherwise the visible parent chain is walked (cycle-safe).
        Ids are never returned as labels: an unresolved parent ends the path.
        """
        domain = self._by_id.get(domain_id)
        if domain is None:
            return []
        if UCKnowledgeRenderer.domain_tag_path(domain):
            return UCKnowledgeRenderer.domain_tag_path(domain)
        labels: List[str] = []
        current = domain_id
        seen = set()
        while current and current not in seen and len(labels) < self.MAX_DEPTH:
            seen.add(current)
            domain = self._by_id.get(current)
            if domain is None:
                break
            labels.append(UCKnowledgeRenderer.domain_label(domain))
            current = str(domain.get("parent_domain_id") or "")
        return list(reversed(labels))

    def children(self, domain_id: str) -> List[Dict[str, Any]]:
        """Direct subdomains of *domain_id*."""
        return [self._by_id[c] for c in self._children.get(domain_id, [])]

    def descendants(self, domain_id: str) -> List[str]:
        """Ids of every subdomain below *domain_id* (breadth-first)."""
        found: List[str] = []
        queue = list(self._children.get(domain_id, []))
        while queue:
            current = queue.pop(0)
            if current in found or current == domain_id:
                continue
            found.append(current)
            queue.extend(self._children.get(current, []))
        return found

    def to_nodes(self) -> List[Dict[str, Any]]:
        """Nested, label-sorted tree for the browse UI."""
        roots = [
            domain_id
            for domain_id, domain in self._by_id.items()
            if str(domain.get("parent_domain_id") or "") not in self._by_id
        ]
        return self._nodes(roots, set())

    def _nodes(self, ids: Sequence[str], seen: set) -> List[Dict[str, Any]]:
        nodes = []
        for domain_id in ids:
            if domain_id in seen:
                continue
            seen.add(domain_id)
            domain = self._by_id[domain_id]
            nodes.append(
                {
                    "id": domain_id,
                    "name": UCKnowledgeRenderer.domain_label(domain),
                    "path": " > ".join(self.path(domain_id)),
                    "subtitle": domain.get("subtitle", ""),
                    "description": domain.get("description", ""),
                    "draft": bool(domain.get("effective_draft")),
                    "children": self._nodes(self._children.get(domain_id, []), seen),
                }
            )
        return sorted(nodes, key=lambda n: n["name"].lower())
