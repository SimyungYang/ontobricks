"""Step 5 of a Lakebase managed-sync build: bring the synced table up to date.

The step triggers the Lakeflow refresh and waits for it, or skips it when the
change-feed MERGE found nothing to send (see
:meth:`LakeflowSyncSource.sync_not_needed`). It also names the build mode the
completion message reports.
"""

from __future__ import annotations

import time
from typing import Any

from back.core.errors import OperationCancelledError
from back.core.logging import get_logger

logger = get_logger(__name__)

BUILD_MODE_FULL = "full"
BUILD_MODE_INCREMENTAL = "incremental"
BUILD_MODE_NO_CHANGE = "no_change"

NO_CHANGE_PROGRESS = "No changes — Lakebase is already up to date"

_STATE_LABELS = {
    "PROVISIONING": "provisioning pipeline…",
    "PROVISIONING_PIPELINE_RESOURCES": "provisioning pipeline resources…",
    "PROVISIONING_INITIAL_SNAPSHOT": "initial snapshot in progress…",
    "ONLINE_TRIGGERED_UPDATE": "snapshot update running…",
    "ONLINE_CONTINUOUS_UPDATE": "continuous update running…",
    "ONLINE_PIPELINE_FAILED": "pipeline error — retrying…",
    "OFFLINE": "pipeline offline — waiting…",
}


class LakeflowSyncStep:
    """Refreshes one synced table for a build, or skips a refresh with nothing to apply."""

    def __init__(self, pipe: Any, mgr: Any, sync_source: Any, synced_uc: str) -> None:
        self.pipe = pipe
        self.mgr = mgr
        self.sync_source = sync_source
        self.synced_uc = synced_uc
        self.skipped = False

    @property
    def build_mode(self) -> str:
        if self.skipped:
            return BUILD_MODE_NO_CHANGE
        source = self.sync_source
        if source.incremental and not source.full_refresh:
            return BUILD_MODE_INCREMENTAL
        return BUILD_MODE_FULL

    def run(self, t0: float) -> bool:
        """Sync (or skip). Returns ``False`` after failing the task."""
        pipe = self.pipe
        if self.sync_source.sync_not_needed(self.mgr, self.synced_uc):
            self.skipped = True
            logger.info(
                "[DT-BUILD %s] step 5/7 skipped: the change feed of %s is empty and "
                "%s already synced its latest data version",
                pipe.task_id,
                self.sync_source.cdf_fqn,
                self.synced_uc,
            )
            self._progress(NO_CHANGE_PROGRESS)
            return True
        logger.debug(
            "[DT-BUILD %s] step 5/7: triggering Lakeflow sync for %s (timeout=%ss)",
            pipe.task_id,
            self.synced_uc,
            pipe.store.sync_timeout_s,
        )
        t_sync = time.time()
        try:
            state = self.mgr.trigger_and_wait(
                self.synced_uc,
                timeout_s=pipe.store.sync_timeout_s,
                full_refresh=self.sync_source.full_refresh,
                cancel_check=pipe._is_cancelled,
                on_state_change=self._on_state,
            )
        except OperationCancelledError as exc:
            # The task is already CANCELLED — do NOT flip it to FAILED.
            logger.info(
                "[DT-BUILD %s] step 5/7 aborted by user cancel for %s (%s)",
                pipe.task_id,
                self.synced_uc,
                exc,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "[DT-BUILD %s] step 5/7 FAILED: Lakeflow sync for %s did not complete "
                "after %.1fs — state may be stuck in provisioning; check the Lakebase "
                "synced-table pipeline in the Databricks UI. Error: %s",
                pipe.task_id,
                self.synced_uc,
                time.time() - t_sync,
                exc,
            )
            pipe.tm.fail_task(pipe.task_id, f"Lakebase sync did not complete: {exc}")
            return False
        logger.info(
            "[DT-BUILD %s] step 5/7 done: Lakeflow pipeline reached %s in %.1fs "
            "(total elapsed from build start=%.1fs)",
            pipe.task_id,
            state,
            time.time() - t_sync,
            time.time() - t0,
        )
        return True

    def _on_state(self, pipeline_state: str) -> None:
        label = _STATE_LABELS.get(
            pipeline_state, pipeline_state.lower().replace("_", " ")
        )
        logger.info(
            "[DT-BUILD %s] Lakeflow pipeline state → %s",
            self.pipe.task_id,
            pipeline_state,
        )
        self._progress(f"Lakebase sync ({self.sync_source.refresh_label}) — {label}")

    def _progress(self, message: str) -> None:
        if not self.pipe.is_api:
            self.pipe.tm.update_progress(self.pipe.task_id, 58, message)

    @staticmethod
    def completion_message(
        mode: str, changes: Any | None, triples: int, duration_s: float
    ) -> str:
        """Task message of a finished build, per build mode."""
        if mode == BUILD_MODE_NO_CHANGE:
            return (
                f"No changes — Lakebase already up to date ({triples} triples) "
                f"in {duration_s:.1f}s"
            )
        if mode == BUILD_MODE_INCREMENTAL and changes is not None:
            return (
                f"Incremental sync: +{changes.inserted} / -{changes.deleted} rows "
                f"({triples} triples) in {duration_s:.1f}s"
            )
        return f"Full rebuild: {triples} triples in {duration_s:.1f}s"
