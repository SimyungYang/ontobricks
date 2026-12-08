"""Signature of everything a Lakebase managed-sync build reads.

A build whose signature equals the one stored by the last successful build
would produce exactly the same triples, so it can finish without creating the
VIEW, rewriting ``<view>_data``, MERGEing or syncing. The signature covers:

* the VIEW SQL (R2RML, mapping and ontology augmentation, base URI),
* the Delta version of every source table the mappings read,
* the build target (sync schedule, synced table, graph schema, relations).

It is only computed when it can be trusted: every source must be a Delta
table named ``catalog.schema.table`` and the SQL must not call a function whose
result changes between runs (``current_date()``, ``rand()``, ...). Otherwise
:attr:`BuildInputSignature.current` stays empty and the build runs normally.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from back.core.databricks.uc import quote_uc_fqn
from back.core.logging import get_logger

logger = get_logger(__name__)

_IDENT = r"(?:`[^`]+`|[A-Za-z_][\w$-]*)"
_NAME = rf"{_IDENT}(?:\s*\.\s*{_IDENT})*"
# ``FROM x`` / ``JOIN x``; a trailing ``(`` marks a table-valued function.
_REFERENCE = re.compile(rf"\b(?:FROM|JOIN)\s+({_NAME})(\s*\()?", re.IGNORECASE)
_CTE = re.compile(
    rf"(?:\bWITH\s+(?:RECURSIVE\s+)?|,\s*)({_IDENT})\s+AS\s*\(", re.IGNORECASE
)
# ``FROM a [AS x], b``: the comma-joined tables are not caught by _REFERENCE.
_COMMA_JOIN = re.compile(
    rf"\bFROM\s+{_NAME}(?:\s+(?:AS\s+)?{_IDENT})?\s*,", re.IGNORECASE
)
_NON_DETERMINISTIC = re.compile(
    r"\b(?:current_date|current_timestamp|current_time|current_user|session_user"
    r"|localtimestamp)\b"
    r"|\b(?:now|curdate|getdate|sysdate|rand|randn|random|uuid|shuffle"
    r"|monotonically_increasing_id|unix_timestamp|user)\s*\(",
    re.IGNORECASE,
)
_STRINGS_AND_COMMENTS = re.compile(r"'(?:[^'\\]|\\.)*'|--[^\n]*|/\*.*?\*/", re.DOTALL)
_SAFE_PART = re.compile(r"^[\w-]+$")
_VERSIONED_TYPES = frozenset({"MANAGED", "EXTERNAL"})
_MAX_PROBES = 8


class BuildInputSignature:
    """Computes, stores and reads the input signature of a managed-sync build."""

    SIGNATURE_PROPERTY = "ontobricks.build_signature"
    TRIPLES_PROPERTY = "ontobricks.build_triple_count"

    def __init__(self, client: Any, data_fqn: str) -> None:
        self._client = client
        self.data_fqn = (data_fqn or "").replace("`", "")
        self.current = ""
        self.reason = ""

    # -- signature ---------------------------------------------------------

    def compute(
        self, view_sql: str, mappings: tuple[Any, Any], target: dict[str, Any]
    ) -> str:
        """Set and return :attr:`current` ("" with :attr:`reason` when untrusted)."""
        self.current = ""
        if not self.data_fqn:
            return self._untrusted("no materialized _data table")
        if _NON_DETERMINISTIC.search(self._strip(view_sql or "")):
            return self._untrusted("the mapping SQL calls a non-deterministic function")
        sources = self.source_tables(*mappings)
        if sources is None:
            return self._untrusted("a mapping reads a source that cannot be resolved")
        versions = self._versions(sources)
        if versions is None:
            return self._untrusted(self.reason or "a source table has no Delta version")
        payload = json.dumps(
            {
                "sql": hashlib.sha256((view_sql or "").encode("utf-8")).hexdigest(),
                "sources": versions,
                "target": target,
            },
            sort_keys=True,
        )
        self.current = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return self.current

    @classmethod
    def source_tables(
        cls, entity_mappings: Any, relationship_mappings: Any
    ) -> list[str] | None:
        """Fully-qualified source tables of the mappings, or ``None`` if unsure."""
        mappings = list((entity_mappings or {}).values()) + list(
            relationship_mappings or []
        )
        tables: set = set()
        for mapping in mappings:
            table = (mapping or {}).get("table")
            if table:
                name = cls._qualified(table)
                if name is None:
                    return None
                tables.add(name)
            sql = (mapping or {}).get("sql_query")
            if sql:
                found = cls._tables_in(sql)
                if found is None:
                    return None
                tables.update(found)
        return sorted(tables)

    @classmethod
    def _tables_in(cls, sql: str) -> set | None:
        text = cls._strip(sql)
        if _COMMA_JOIN.search(text):
            return None
        ctes = {m.group(1).strip("`").lower() for m in _CTE.finditer(text)}
        tables = set()
        for match in _REFERENCE.finditer(text):
            if match.group(2):  # FROM some_function(...)
                return None
            raw = match.group(1)
            if raw.strip("`").lower() in ctes:
                continue
            name = cls._qualified(raw)
            if name is None:
                return None
            tables.add(name)
        return tables

    @staticmethod
    def _qualified(raw: str) -> str | None:
        parts = [p.strip().strip("`") for p in raw.split(".")]
        if len(parts) != 3 or not all(_SAFE_PART.match(p) for p in parts):
            return None
        return ".".join(p.lower() for p in parts)

    @staticmethod
    def _strip(sql: str) -> str:
        return _STRINGS_AND_COMMENTS.sub(" ", sql)

    def _untrusted(self, reason: str) -> str:
        self.reason = reason
        logger.info("Build input signature not computed: %s", reason)
        return ""

    # -- source versions ---------------------------------------------------

    def _versions(self, tables: list[str]) -> dict[str, str] | None:
        """Delta version of each table, or ``None`` when one is not a versioned table."""
        if not tables:
            self.reason = "no source table"
            return None
        if not self._all_delta_tables(tables):
            return None
        with ThreadPoolExecutor(max_workers=min(_MAX_PROBES, len(tables))) as pool:
            versions = dict(
                zip(tables, pool.map(self._version_of, tables), strict=True)
            )
        missing = [t for t, v in versions.items() if v is None]
        if missing:
            self.reason = f"no Delta version for {missing[0]}"
            return None
        return versions

    def _all_delta_tables(self, tables: Iterable[str]) -> bool:
        """True when every table is a managed/external Delta table (no view)."""
        for catalog, names in self._by_catalog(tables).items():
            kinds = self._kinds(catalog, names)
            if kinds is None:
                return False
            for name in names:
                kind, fmt = kinds.get(name, ("", ""))
                if kind not in _VERSIONED_TYPES or fmt != "DELTA":
                    self.reason = (
                        f"{catalog}.{name} is not a Delta table ({kind or 'not found'})"
                    )
                    return False
        return True

    def relations_exist(self, relations: Iterable[str]) -> bool:
        """True when every ``catalog.schema.name`` relation (table or view) exists."""
        for catalog, names in self._by_catalog(relations).items():
            kinds = self._kinds(catalog, names)
            missing = [n for n in names if kinds is None or n not in kinds]
            if missing:
                self.reason = f"{catalog}.{missing[0]} is missing"
                return False
        return True

    @staticmethod
    def _by_catalog(fqns: Iterable[str]) -> dict[str, list[str]]:
        by_catalog: dict[str, list[str]] = {}
        for fqn in fqns:
            catalog, rest = fqn.replace("`", "").lower().split(".", 1)
            by_catalog.setdefault(catalog, []).append(rest)
        return by_catalog

    def _kinds(self, catalog: str, names: list[str]) -> dict[str, tuple] | None:
        """``{schema.name: (table_type, format)}`` of *names*; ``None`` on failure."""
        if not all(_SAFE_PART.match(p) for n in names for p in n.split(".")):
            self.reason = f"unexpected relation name in {catalog}"
            return None
        wanted = ", ".join(f"'{n}'" for n in sorted(names))
        try:
            rows = (
                self._client.execute_query(
                    "SELECT lower(table_schema) || '.' || lower(table_name) AS name, "
                    "table_type, data_source_format "
                    f"FROM `{catalog}`.information_schema.tables "
                    f"WHERE lower(table_schema) || '.' || lower(table_name) IN ({wanted})"
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 - unknown means "build normally"
            self.reason = f"could not list the relations of {catalog}: {exc}"
            return None
        return {
            r.get("name"): (
                str(r.get("table_type") or "").upper(),
                str(r.get("data_source_format") or "").upper(),
            )
            for r in rows
        }

    def _version_of(self, fqn: str) -> str | None:
        try:
            rows = (
                self._client.execute_query(
                    f"DESCRIBE HISTORY {quote_uc_fqn(*fqn.split('.'))} LIMIT 1"
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 - unknown means "build normally"
            logger.info("Could not read the Delta version of %s: %s", fqn, exc)
            return None
        version = (rows[0] if rows else {}).get("version")
        return None if version is None else str(version)

    # -- storage on <view>_data -------------------------------------------

    def last_build(self) -> tuple[str, int | None]:
        """Signature and triple count stored by the last successful build."""
        if not self.data_fqn:
            return "", None
        try:
            rows = (
                self._client.execute_query(
                    f"SHOW TBLPROPERTIES {quote_uc_fqn(*self.data_fqn.split('.'))}"
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 - no table yet reads as "never built"
            logger.debug("No build signature on %s: %s", self.data_fqn, exc)
            return "", None
        props = {str(r.get("key")): r.get("value") for r in rows}
        try:
            triples = int(props.get(self.TRIPLES_PROPERTY))
        except (TypeError, ValueError):
            triples = None
        return str(props.get(self.SIGNATURE_PROPERTY) or ""), triples

    def remember(self, triple_count: int) -> None:
        """Store :attr:`current` on ``<view>_data`` after a successful build."""
        if not self.current or not self.data_fqn:
            return
        from back.core.graphdb.delta.materialize import run_sql

        try:
            run_sql(
                self._client,
                f"ALTER TABLE {quote_uc_fqn(*self.data_fqn.split('.'))} SET TBLPROPERTIES ("
                f"'{self.SIGNATURE_PROPERTY}' = '{self.current}', "
                f"'{self.TRIPLES_PROPERTY}' = '{int(triple_count)}')",
            )
        except Exception as exc:  # noqa: BLE001 - only the next shortcut is lost
            logger.warning(
                "Could not store the build signature on %s: %s", self.data_fqn, exc
            )
