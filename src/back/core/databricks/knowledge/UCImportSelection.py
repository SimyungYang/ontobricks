"""What to import from Unity Catalog into the Knowledge Store in one run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Tuple

from back.core.errors import ValidationError


@dataclass(frozen=True)
class UCImportSelection:
    """Selected UC domains / pages plus the options of one import run."""

    domain_ids: Tuple[str, ...] = ()
    page_ids: Tuple[str, ...] = ()
    include_subdomains: bool = True
    include_drafts: bool = False
    include_domain_overview: bool = True

    MAX_IDS = 1000

    @classmethod
    def from_payload(cls, data: Dict[str, Any]) -> "UCImportSelection":
        """Validate a JSON request body and normalise ids to bare ids."""
        domain_ids = cls._ids(data.get("domain_ids"), "domain_ids")
        page_ids = cls._ids(data.get("page_ids"), "page_ids")
        if not domain_ids and not page_ids:
            raise ValidationError("Select at least one UC domain or page")
        return cls(
            domain_ids=domain_ids,
            page_ids=page_ids,
            include_subdomains=bool(data.get("include_subdomains", True)),
            include_drafts=bool(data.get("include_drafts", False)),
            include_domain_overview=bool(data.get("include_domain_overview", True)),
        )

    @classmethod
    def _ids(cls, raw: Any, field: str) -> Tuple[str, ...]:
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise ValidationError(f"{field} must be a list")
        if len(raw) > cls.MAX_IDS:
            raise ValidationError(f"{field} accepts at most {cls.MAX_IDS} entries")
        return cls._unique(
            str(item).strip().rstrip("/").rsplit("/", 1)[-1]
            for item in raw
            if str(item or "").strip()
        )

    @staticmethod
    def _unique(values: Iterable[str]) -> Tuple[str, ...]:
        seen: Dict[str, None] = {}
        for value in values:
            if value:
                seen.setdefault(value, None)
        return tuple(seen)
