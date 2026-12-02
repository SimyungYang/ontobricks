"""Source relation of the Lakeflow synced table, per ``sync_table_mode``.

* ``snapshot`` — the synced table reads the R2RML view and every build copies
  all triples into Lakebase.
* ``triggered`` — each build MERGEs the view into a Delta table with Change
  Data Feed (``<view>_cdf``); the synced table reads that table and a refresh
  applies only the rows that were inserted or deleted.

A synced table cannot change its source or schedule in place, so a
registration made for the other mode is deleted and created again.
"""

from __future__ import annotations

from typing import Any

from back.core.databricks.uc import quote_uc_fqn
from back.core.errors import ValidationError
from back.core.graphdb.lakebase._companion_ddl import LAKEFLOW_SYNC_PRIMARY_KEY
from back.core.graphdb.lakebase.LakebaseBase import (
    SYNC_TABLE_TRIGGERED,
    normalize_sync_table_mode,
)
from back.core.logging import get_logger

logger = get_logger(__name__)

_CDF_SUFFIX = "_cdf"
_COLUMNS = ("subject", "predicate", "object", "object_hash")


def _quoted(fqn: str) -> str:
    """Backtick-quote ``catalog.schema.table`` for SQL (catalog names may hold ``-``)."""
    parts = fqn.replace("`", "").split(".")
    if len(parts) != 3:
        raise ValidationError(f"Expected catalog.schema.table, got {fqn!r}")
    return quote_uc_fqn(*parts)


class LakeflowSyncSource:
    """Prepares the Lakeflow source for one graph and registers its synced table."""

    def __init__(self, client: Any, view_fqn: str, sync_table_mode: str) -> None:
        self._client = client
        self.view_fqn = view_fqn.replace("`", "")
        self.mode = normalize_sync_table_mode(sync_table_mode)
        self.cdf_fqn = f"{self.view_fqn}{_CDF_SUFFIX}"
        self._view_sql = _quoted(self.view_fqn)
        self._cdf_sql = _quoted(self.cdf_fqn)

    @property
    def incremental(self) -> bool:
        return self.mode == SYNC_TABLE_TRIGGERED

    @property
    def full_refresh(self) -> bool:
        """Snapshot pipelines recopy everything; triggered ones apply the change feed."""
        return not self.incremental

    @property
    def source_fqn(self) -> str:
        return self.cdf_fqn if self.incremental else self.view_fqn

    def create_table_sql(self) -> str:
        columns = ", ".join(f"{c} STRING" for c in _COLUMNS)
        return (
            f"CREATE TABLE IF NOT EXISTS {self._cdf_sql} ({columns}) USING DELTA "
            "CLUSTER BY (predicate, subject) "
            "TBLPROPERTIES ('delta.enableChangeDataFeed' = 'true')"
        )

    def merge_sql(self) -> str:
        """Insert new triples and delete vanished ones; unchanged rows are untouched.

        The key is the synced-table primary key. ``object`` is a function of
        ``object_hash``, so a matched row never needs an UPDATE.
        """
        selected = ", ".join(f"CAST({c} AS STRING) AS {c}" for c in _COLUMNS)
        on = " AND ".join(f"t.{c} <=> s.{c}" for c in LAKEFLOW_SYNC_PRIMARY_KEY)
        values = ", ".join(f"s.{c}" for c in _COLUMNS)
        return (
            f"MERGE INTO {self._cdf_sql} AS t "
            f"USING (SELECT DISTINCT {selected} FROM {self._view_sql}) AS s "
            f"ON {on} "
            f"WHEN NOT MATCHED THEN INSERT ({', '.join(_COLUMNS)}) VALUES ({values}) "
            "WHEN NOT MATCHED BY SOURCE THEN DELETE"
        )

    def prepare(self) -> str:
        """Bring the source relation up to date and return its FQN."""
        if not self.incremental:
            self._drop_cdf_table()
            return self.view_fqn
        logger.info("Merging %s into change-feed table %s", self.view_fqn, self.cdf_fqn)
        self._run(self.create_table_sql())
        self._run(self.merge_sql())
        return self.cdf_fqn

    def register(self, mgr: Any, synced_uc: str) -> Any:
        """Prepare the source, then ensure *synced_uc* syncs it with this mode.

        Returns the synced-table object from :meth:`SyncedTableManager.ensure`;
        its ``name`` may be a ghost-reservation fallback of *synced_uc*.
        """
        source = self.prepare()
        synced = self._ensure(mgr, synced_uc, source)
        if not self._registered_for_other_mode(synced, source):
            return synced
        name = getattr(synced, "name", None) or synced_uc
        logger.warning(
            "Synced table %s was registered for another source or schedule; "
            "recreating it to sync %s (%s)",
            name,
            source,
            self.mode,
        )
        mgr.delete(name, purge_data=True)
        return self._ensure(mgr, synced_uc, source)

    def _ensure(self, mgr: Any, synced_uc: str, source: str) -> Any:
        return mgr.ensure(
            synced_uc,
            source_table_full_name=source,
            primary_key_columns=list(LAKEFLOW_SYNC_PRIMARY_KEY),
            sync_mode=self.mode,
        )

    def _registered_for_other_mode(self, synced: Any, source: str) -> bool:
        """True when the registration names another source or schedule.

        Only string fields are compared: a field the API did not return counts
        as matching, so a sparse response never forces a recreate.
        """
        spec = getattr(synced, "spec", None)
        current_source = getattr(spec, "source_table_full_name", None)
        policy = getattr(spec, "scheduling_policy", None)
        policy = getattr(policy, "value", policy)
        if isinstance(current_source, str) and current_source:
            if current_source.lower() != source.lower():
                return True
        return (
            isinstance(policy, str)
            and bool(policy)
            and policy.upper() != self.mode.upper()
        )

    def _run(self, sql: str) -> Any:
        # Lazy: ``delta.materialize`` imports the graphdb package, which imports this one.
        from back.core.graphdb.delta.materialize import run_sql

        return run_sql(self._client, sql)

    def _drop_cdf_table(self) -> None:
        """Drop a change-feed table left behind by a domain that used ``triggered``."""
        try:
            self._run(f"DROP TABLE IF EXISTS {self._cdf_sql}")
        except Exception as exc:  # noqa: BLE001 - the table usually does not exist
            logger.debug("DROP TABLE %s failed (may not exist): %s", self.cdf_fqn, exc)
