"""Decides, before any SQL runs, whether a managed-sync build would change nothing.

The check computes the build's :class:`BuildInputSignature` and compares it
with the one the last successful build stored. A build may finish at once only
when the signatures match, the user did not ask for a Full refresh, the graph
cache does not need a rebuild and the Lakebase synced table is idle. Anything
unknown or failing means "build normally".
"""

from __future__ import annotations

from typing import Any

from back.core.logging import get_logger
from back.objects.digitaltwin.build.BuildInputSignature import BuildInputSignature

logger = get_logger(__name__)


class UnchangedBuildCheck:
    """Compares one build's inputs with the last successful build's."""

    def __init__(self, pipe: Any) -> None:
        self.pipe = pipe
        self.signature: BuildInputSignature | None = None

    def triples_if_unchanged(self) -> int | None:
        """Triple count of the last build when nothing changed, else ``None``.

        :attr:`signature` is set whenever it could be computed, so the build
        can store it once it succeeds.
        """
        try:
            return self._check()
        except Exception as exc:  # noqa: BLE001 - when unsure, build normally
            logger.warning(
                "[DT-BUILD %s] change detection failed: %s", self.pipe.task_id, exc
            )
            return None

    def _check(self) -> int | None:
        from back.core.graphdb.delta import _table_naming
        from back.core.graphdb.GraphDBFactory import GraphDBFactory
        from back.core.graphdb.lakebase import (
            SYNC_TABLE_TRIGGERED,
            LakeflowSyncSource,
            normalize_sync_table_mode,
        )
        from back.core.graphdb.lakebase.LakeflowSyncSource import REFRESH_FULL

        pipe = self.pipe
        materialized = GraphDBFactory.resolve_lakehouse_materialization(
            pipe.domain, pipe.settings
        )
        data_fqn = _table_naming.data_table_fqn(pipe.domain, pipe.settings)
        synced_uc = pipe._synced_uc_target()
        self.signature = BuildInputSignature(
            pipe.source_client, data_fqn if materialized == "table" else ""
        )
        target = {
            "schedule": pipe.store.sync_table_mode,
            "synced_table": synced_uc,
            "graph_schema": pipe.store.graph_schema,
            "view": pipe.view_table,
            "data": data_fqn,
        }
        current = self.signature.compute(
            pipe._view_sql_for_build(),
            (pipe.entity_mappings, pipe.relationship_mappings),
            target,
        )
        stored, triples = self.signature.last_build()
        if not current or current != stored or triples is None:
            if current:
                logger.info(
                    "[DT-BUILD %s] build inputs changed since the last build (or none stored)",
                    pipe.task_id,
                )
            return None
        if pipe.sync_refresh == REFRESH_FULL or pipe._graph_cache_needs_rebuild():
            return None
        synced = pipe.store.synced_manager().get(synced_uc)
        if not LakeflowSyncSource.synced_table_idle(synced):
            return None
        # The shortcut skips CREATE VIEW and the MERGE: the gateway VIEW (read by
        # Data Quality, SPARQL and the explorer) and the change feed must exist.
        relations = [pipe.view_table]
        if (
            normalize_sync_table_mode(pipe.store.sync_table_mode)
            == SYNC_TABLE_TRIGGERED
        ):
            relations.append(f"{pipe.view_table}_cdf")
        if not self.signature.relations_exist(relations):
            logger.info(
                "[DT-BUILD %s] %s — building normally",
                pipe.task_id,
                self.signature.reason,
            )
            return None
        logger.info(
            "[DT-BUILD %s] sources, mappings and target unchanged since the last build "
            "and %s is idle — nothing to rebuild",
            pipe.task_id,
            synced_uc,
        )
        return triples
