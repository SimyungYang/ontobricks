"""Build fast paths: skip a Lakeflow refresh with nothing to send, skip an unchanged build."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from back.core.graphdb.lakebase import LakeflowSyncSource
from back.core.graphdb.lakebase.LakeflowSyncSource import _Changes
from back.objects.digitaltwin.build import LakeflowSyncStep, UnchangedBuildCheck
from back.objects.digitaltwin.build._build_pipeline import _BuildPipeline
from tests.units.dtwin import test_build_pipeline_streaming as streaming
from tests.units.dtwin.test_build_pipeline_streaming import _bare_pipeline

DATA = "cat.sch.v_g_data"


def _pipe(schedule: str = "triggered") -> _BuildPipeline:
    pipe = streaming.TestApplyViaSyncedPipeline()._synced_pipe()
    pipe.store.sync_table_mode = schedule
    pipe.domain = SimpleNamespace(info={"graph_cache_state": "ready"})
    pipe._rebuild_adjacency_if_supported = MagicMock()
    return pipe


def _registered(changes: _Changes):
    def register(self, mgr, synced_uc):
        self.changes = changes
        ensured = MagicMock()
        ensured.name = synced_uc
        return ensured

    return register


@pytest.mark.unit
class TestSyncStepSkip:
    def test_an_empty_change_feed_skips_the_refresh_truncate_and_adjacency(self):
        pipe = _pipe()
        with (
            patch.object(
                LakeflowSyncSource,
                "register",
                autospec=True,
                side_effect=_registered(_Changes(0, 0, 500)),
            ),
            patch.object(LakeflowSyncSource, "sync_not_needed", return_value=True),
        ):
            assert pipe._apply_via_synced_pipeline() is True
        pipe._mgr.trigger_and_wait.assert_not_called()
        pipe.store.truncate_companion.assert_not_called()
        pipe._rebuild_adjacency_if_supported.assert_not_called()
        pipe.store.ensure_synced_union_view.assert_called_once()
        assert (pipe.build_mode, pipe.triple_count) == ("no_change", 500)

    def test_a_pending_graph_cache_is_still_rebuilt(self):
        pipe = _pipe()
        pipe.domain = SimpleNamespace(info={"graph_cache_state": "pending_refresh"})
        with (
            patch.object(
                LakeflowSyncSource,
                "register",
                autospec=True,
                side_effect=_registered(_Changes(0, 0, 500)),
            ),
            patch.object(LakeflowSyncSource, "sync_not_needed", return_value=True),
        ):
            assert pipe._apply_via_synced_pipeline() is True
        pipe._mgr.trigger_and_wait.assert_not_called()
        pipe._rebuild_adjacency_if_supported.assert_called_once()

    def test_an_incremental_refresh_reports_its_mode_and_the_merge_count(self):
        pipe = _pipe()
        with (
            patch.object(
                LakeflowSyncSource,
                "register",
                autospec=True,
                side_effect=_registered(_Changes(2, 1, 500)),
            ),
            patch.object(LakeflowSyncSource, "sync_not_needed", return_value=False),
        ):
            assert pipe._apply_via_synced_pipeline() is True
        assert pipe._mgr.trigger_and_wait.call_args.kwargs["full_refresh"] is False
        assert (pipe.build_mode, pipe.triple_count) == ("incremental", 500)
        pipe._count_view_triples.assert_not_called()
        pipe._rebuild_adjacency_if_supported.assert_called_once()

    def test_the_merge_reads_the_materialized_data_table(self):
        pipe = _pipe()
        pipe.data_table, pipe.data_table_mode = DATA, "table"
        assert pipe._apply_via_synced_pipeline() is True
        statements = [
            str(c.args[0]) for c in pipe.source_client.execute_statement.call_args_list
        ]
        merge = next(s for s in statements if s.startswith("MERGE INTO"))
        assert "FROM `cat`.`sch`.`v_g_data`) AS s" in merge

    def test_a_snapshot_build_reports_a_full_rebuild(self):
        pipe = _pipe(schedule="snapshot")
        assert pipe._apply_via_synced_pipeline() is True
        pipe._mgr.trigger_and_wait.assert_called_once()
        assert pipe.build_mode == "full"


@pytest.mark.unit
class TestPipelineReuse:
    def test_the_lakeflow_view_is_not_created_twice(self):
        pipe = _pipe()
        pipe._view_sql_created = pipe._view_sql_for_build()
        assert pipe._ensure_lakeflow_source_view() is True
        pipe.source_client.create_or_replace_view.assert_not_called()

    def test_a_plain_view_is_recreated_with_object_hash(self):
        pipe = _pipe()
        pipe._view_sql_created = pipe.spark_sql
        assert pipe._ensure_lakeflow_source_view() is True
        pipe.source_client.create_or_replace_view.assert_called_once()

    def test_the_count_reads_the_materialized_copy(self):
        pipe = _bare_pipeline(data_table=DATA, data_table_mode="table")
        with patch(
            "back.core.graphdb.delta.materialize.count_triples", return_value=9
        ) as count:
            assert pipe._count_view_triples() == 9
        assert count.call_args.args[1] == DATA

    def test_without_a_copy_the_view_is_counted(self):
        pipe = _bare_pipeline()
        with patch(
            "back.core.graphdb.delta.materialize.count_triples", return_value=9
        ) as count:
            pipe._count_view_triples()
        assert count.call_args.args[1] == pipe.view_table


@pytest.mark.unit
class TestCompletionMessage:
    @pytest.mark.parametrize(
        "mode, expected",
        [
            ("full", "Full rebuild: 500 triples in 9.5s"),
            ("incremental", "Incremental sync: +2 / -1 rows (500 triples) in 9.5s"),
            (
                "no_change",
                "No changes — Lakebase already up to date (500 triples) in 9.5s",
            ),
        ],
    )
    def test_message_per_build_mode(self, mode, expected):
        message = LakeflowSyncStep.completion_message(
            mode, _Changes(2, 1, 500), 500, 9.5
        )
        assert message == expected

    def test_incremental_without_counts_falls_back_to_the_full_wording(self):
        assert LakeflowSyncStep.completion_message(
            "incremental", None, 5, 1.0
        ).startswith("Full rebuild")


@pytest.mark.unit
class TestUnchangedShortcut:
    def _pipe(self) -> _BuildPipeline:
        pipe = _pipe()
        pipe._complete_task = MagicMock()
        pipe._populate_session_cache = MagicMock()
        return pipe

    def test_unchanged_inputs_finish_without_building(self):
        pipe = self._pipe()
        with patch.object(UnchangedBuildCheck, "triples_if_unchanged", return_value=77):
            assert pipe._finish_if_unchanged() is True
        assert (pipe.build_mode, pipe.triple_count) == ("no_change", 77)
        pipe._complete_task.assert_called_once()
        pipe._populate_session_cache.assert_called_once()
        pipe.source_client.create_or_replace_view.assert_not_called()

    def test_changed_inputs_build_normally(self):
        pipe = self._pipe()
        with patch.object(
            UnchangedBuildCheck, "triples_if_unchanged", return_value=None
        ):
            assert pipe._finish_if_unchanged() is False
        pipe._complete_task.assert_not_called()

    def test_other_engines_never_check(self):
        pipe = _bare_pipeline()
        pipe.store.is_synced = False
        with patch.object(UnchangedBuildCheck, "triples_if_unchanged") as check:
            assert pipe._finish_if_unchanged() is False
        check.assert_not_called()


def _run_pipe(apply_ok: bool) -> _BuildPipeline:
    pipe = _bare_pipeline()
    for name in (
        "_log_start",
        "_resolve_lakebase_mode",
        "_sync_flags_from_store",
        "_post_create_view_progress",
        "_announce_apply_step",
        "_populate_session_cache",
        "_complete_task",
        "_record_build_run",
    ):
        setattr(pipe, name, MagicMock())
    for name in (
        "_prepare_translation",
        "_open_store",
        "_create_view",
        "_materialize_data_table",
    ):
        setattr(pipe, name, MagicMock(return_value=True))
    pipe._finish_if_unchanged = MagicMock(return_value=False)
    pipe._apply_full_rebuild = MagicMock(return_value=apply_ok)
    pipe._build_recorded = True
    pipe._signature = MagicMock()
    pipe.triple_count = 12
    return pipe


@pytest.mark.unit
class TestSignatureStoredOnlyOnSuccess:
    def test_a_successful_build_stores_the_signature(self):
        pipe = _run_pipe(apply_ok=True)
        pipe.run()
        pipe._signature.remember.assert_called_once_with(12)

    def test_a_failed_build_stores_nothing(self):
        pipe = _run_pipe(apply_ok=False)
        pipe.run()
        pipe._signature.remember.assert_not_called()


@pytest.mark.unit
class TestScheduledBuildSkip:
    def test_an_empty_change_feed_skips_the_scheduled_refresh(self):
        from back.objects.registry.schedule import build as scheduled

        store = MagicMock(
            sync_table_mode="triggered", sync_uc_catalog="", graph_schema="g"
        )
        store.synced_uc_name.return_value = "cat.g.g_v1_sync"
        mgr = store.synced_manager.return_value
        with (
            patch.object(
                LakeflowSyncSource,
                "register",
                autospec=True,
                side_effect=_registered(_Changes(0, 0, 5)),
            ),
            patch.object(LakeflowSyncSource, "sync_not_needed", return_value=True),
            patch(
                "back.core.graphdb.lakebase._sync_uc_schema.ensure_uc_schema_for_synced_table_fqn"
            ),
        ):
            scheduled._apply_synced_pipeline(
                store,
                MagicMock(),
                {"catalog": "cat"},
                "g_v1",
                "cat.sch.v",
                full=True,
                domain_name="d",
            )
        mgr.trigger_and_wait.assert_not_called()
        store.truncate_companion.assert_not_called()
        store.ensure_synced_union_view.assert_called_once_with("g_v1")


@pytest.mark.unit
class TestPollDelay:
    def test_fast_then_slow(self, monkeypatch):
        stm = importlib.import_module("back.core.graphdb.lakebase.SyncedTableManager")
        monkeypatch.setattr(stm, "time", SimpleNamespace(time=lambda: 1000.0))
        assert stm._poll_delay(990.0) == stm._FAST_POLL_S
        assert (
            stm._poll_delay(1000.0 - stm._FAST_POLL_WINDOW_S - 1)
            == stm._POLL_INTERVAL_S
        )
