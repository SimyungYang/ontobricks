"""What to import from Unity Catalog into the Knowledge Store in one run."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from back.core.errors import ValidationError

_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_BARE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True)
class UCImportSelection:
    """Selected UC domains / pages plus the options of one import run."""

    domain_ids: Tuple[str, ...] = ()
    page_ids: Tuple[str, ...] = ()
    include_subdomains: bool = True
    include_drafts: bool = False
    include_domain_overview: bool = True

    MAX_IDS = 1000
    MAX_LISTED_INVALID = 5

    @classmethod
    def from_payload(cls, data: Dict[str, Any]) -> "UCImportSelection":
        """Validate a JSON request body and normalise ids to bare ids.

        Entries may be bare ids, resource names (``pages/<id>``) or full
        Discover links: the last UUID in an entry wins, otherwise its last
        path segment is used. Unrecognisable entries are rejected.
        """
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
    def extract_id(cls, value: Any) -> Optional[str]:
        """Bare id of one entry (link, resource name or id); ``None`` if invalid."""
        text = str(value or "").strip()
        if not text:
            return None
        uuids = _UUID.findall(text)
        if uuids:
            return uuids[-1].lower()
        segment = text.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        return segment if _BARE_ID.match(segment) else None

    @classmethod
    def _ids(cls, raw: Any, field: str) -> Tuple[str, ...]:
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise ValidationError(f"{field} must be a list")
        if len(raw) > cls.MAX_IDS:
            raise ValidationError(f"{field} accepts at most {cls.MAX_IDS} entries")
        entries = [str(item).strip() for item in raw if str(item or "").strip()]
        ids: List[str] = []
        invalid: List[str] = []
        for entry in entries:
            bare = cls.extract_id(entry)
            if bare is None:
                invalid.append(entry)
            else:
                ids.append(bare)
        if invalid:
            shown = ", ".join(repr(e[:80]) for e in invalid[: cls.MAX_LISTED_INVALID])
            more = len(invalid) - cls.MAX_LISTED_INVALID
            suffix = f" and {more} more" if more > 0 else ""
            raise ValidationError(
                f"Unrecognised {field.replace('_', ' ')}: {shown}{suffix}",
                detail="Use a UC page link, a pages/<id> name or the id itself",
            )
        return cls._unique(ids)

    @staticmethod
    def _unique(values: Iterable[str]) -> Tuple[str, ...]:
        seen: Dict[str, None] = {}
        for value in values:
            seen.setdefault(value, None)
        return tuple(seen)
