"""Unit tests for :class:`BuildInputSignature` and :class:`UnchangedBuildCheck`."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from back.objects.digitaltwin.build import BuildInputSignature, UnchangedBuildCheck

DATA = "cat.reg.triplestore_dom_v1_data"
VIEW = "cat.reg.triplestore_dom_v1"
CDF = f"{VIEW}_cdf"
VIEW_SQL = "SELECT subject, predicate, object FROM x"
TARGET = {"schedule": "triggered", "synced_table": "cat.g.dom_v1_sync"}


class _Client:
    """Answers the probe queries from ``versions`` / ``kinds``; records SQL."""

    def __init__(
        self,
        versions: dict[str, Any],
        kinds: dict[str, tuple] = None,
        props=None,
        relations=(VIEW, CDF),
    ):
        self.versions = versions
        self.kinds = kinds or {t: ("MANAGED", "DELTA") for t in versions}
        self.kinds.update({r: ("VIEW", "") for r in relations})
        self.props = props
        self.sql: list[str] = []

    def execute_query(self, sql: str) -> Any:
        self.sql.append(sql)
        if "information_schema.tables" in sql:
            catalog = sql.split("FROM `")[1].split("`")[0]
            return [
                {
                    "name": t.split(".", 1)[1],
                    "table_type": k[0],
                    "data_source_format": k[1],
                }
                for t, k in self.kinds.items()
                if t.startswith(f"{catalog}.")
            ]
        if sql.startswith("DESCRIBE HISTORY"):
            fqn = sql.split()[2].replace("`", "")
            version = self.versions[fqn]
            if isinstance(version, Exception):
                raise version
            return [{"version": version}]
        if sql.startswith("SHOW TBLPROPERTIES"):
            if self.props is None:
                raise RuntimeError("table not found")
            return [{"key": k, "value": v} for k, v in self.props.items()]
        raise AssertionError(f"unexpected query {sql}")

    def execute_statement(self, sql: str) -> Any:
        self.sql.append(sql)
        return []


def _mappings(*sql: str, table: str = "") -> tuple:
    entities = {
        "http://e/A": {"table": table or None, "sql_query": sql[0] if sql else None}
    }
    relations = [{"sql_query": q} for q in sql[1:]]
    return entities, relations


ONE = _mappings("SELECT id FROM cat.src.orders")


def _signature(
    client: Any, view_sql: str = VIEW_SQL, mappings=ONE, target=TARGET
) -> str:
    return BuildInputSignature(client, DATA).compute(view_sql, mappings, target)


@pytest.mark.unit
class TestSourceTables:
    def test_tables_from_joins_and_table_mappings(self):
        ents, rels = _mappings(
            "SELECT * FROM cat.src.orders o JOIN `cat`.`src`.`lines` l ON o.id = l.oid",
            "SELECT * FROM cat.src.customers",
            table="cat.src.parts",
        )
        assert BuildInputSignature.source_tables(ents, rels) == [
            "cat.src.customers",
            "cat.src.lines",
            "cat.src.orders",
            "cat.src.parts",
        ]

    def test_subqueries_and_ctes_are_followed(self):
        sql = (
            "WITH recent AS (SELECT * FROM cat.src.orders), top AS (SELECT * FROM recent) "
            "SELECT * FROM (SELECT * FROM top) t LEFT JOIN cat.src.lines l ON t.id = l.oid"
        )
        assert BuildInputSignature.source_tables(*_mappings(sql)) == [
            "cat.src.lines",
            "cat.src.orders",
        ]

    def test_names_in_strings_and_comments_are_ignored(self):
        sql = (
            "SELECT 'FROM nowhere' AS x -- FROM other\nFROM cat.src.orders /* JOIN a */"
        )
        assert BuildInputSignature.source_tables(*_mappings(sql)) == ["cat.src.orders"]

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM src.orders",
            "SELECT * FROM cat.src.a, cat.src.b",
            "SELECT * FROM read_files('/Volumes/x')",
            "SELECT extract(YEAR FROM ts) FROM cat.src.orders",
        ],
    )
    def test_unresolvable_sources_give_none(self, sql):
        assert BuildInputSignature.source_tables(*_mappings(sql)) is None


@pytest.mark.unit
class TestCompute:
    def test_same_inputs_give_the_same_signature(self):
        assert _signature(_Client({"cat.src.orders": 4})) == _signature(
            _Client({"cat.src.orders": 4})
        )

    def test_a_new_source_version_changes_it(self):
        assert _signature(_Client({"cat.src.orders": 4})) != _signature(
            _Client({"cat.src.orders": 5})
        )

    def test_a_changed_mapping_sql_changes_it(self):
        client = _Client({"cat.src.orders": 4})
        assert _signature(client) != _signature(
            client, view_sql=VIEW_SQL + " WHERE 1 = 1"
        )

    def test_a_changed_target_changes_it(self):
        client = _Client({"cat.src.orders": 4})
        assert _signature(client) != _signature(
            client, target={**TARGET, "schedule": "snapshot"}
        )

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT current_date() AS d",
            "SELECT rand() AS r",
            "SELECT current_timestamp",
        ],
    )
    def test_non_deterministic_sql_is_not_trusted(self, sql):
        assert _signature(_Client({"cat.src.orders": 4}), view_sql=sql) == ""

    def test_a_view_source_is_not_trusted(self):
        client = _Client({"cat.src.orders": 4}, kinds={"cat.src.orders": ("VIEW", "")})
        sig = BuildInputSignature(client, DATA)
        assert sig.compute(VIEW_SQL, ONE, TARGET) == ""
        assert "not a Delta table" in sig.reason
        assert not any(s.startswith("DESCRIBE HISTORY") for s in client.sql)

    def test_a_failed_probe_is_not_trusted(self):
        assert _signature(_Client({"cat.src.orders": RuntimeError("denied")})) == ""

    def test_without_a_data_table_nothing_is_computed(self):
        assert BuildInputSignature(_Client({}), "").compute(VIEW_SQL, ONE, TARGET) == ""


@pytest.mark.unit
class TestStorage:
    def test_last_build_reads_the_stored_signature_and_count(self):
        client = _Client(
            {},
            props={
                BuildInputSignature.SIGNATURE_PROPERTY: "abc",
                BuildInputSignature.TRIPLES_PROPERTY: "42",
            },
        )
        assert BuildInputSignature(client, DATA).last_build() == ("abc", 42)

    def test_a_missing_table_reads_as_never_built(self):
        assert BuildInputSignature(_Client({}), DATA).last_build() == ("", None)

    def test_remember_stores_the_current_signature(self):
        client = _Client({"cat.src.orders": 4})
        sig = BuildInputSignature(client, DATA)
        sig.compute(VIEW_SQL, ONE, TARGET)
        sig.remember(42)
        alter = client.sql[-1]
        assert alter.startswith("ALTER TABLE `cat`.`reg`.`triplestore_dom_v1_data`")
        assert f"'{sig.current}'" in alter and "'42'" in alter

    def test_remember_without_a_signature_writes_nothing(self):
        client = _Client({})
        BuildInputSignature(client, DATA).remember(42)
        assert client.sql == []


# -- UnchangedBuildCheck ----------------------------------------------------


def _pipe(
    client: Any,
    *,
    refresh: str = "auto",
    idle: bool = True,
    schedule: str = "triggered",
) -> Any:
    state = "SYNCED_TABLE_ONLINE_NO_PENDING_UPDATE" if idle else "SYNCED_TABLE_OFFLINE"
    synced = SimpleNamespace(
        data_synchronization_status=SimpleNamespace(detailed_state=state)
    )
    store = MagicMock(sync_table_mode=schedule, graph_schema="g")
    store.synced_manager.return_value.get.return_value = synced
    pipe = SimpleNamespace(
        task_id="t",
        domain=SimpleNamespace(info={"graph_cache_state": "ready"}),
        settings=None,
        source_client=client,
        store=store,
        view_table=VIEW,
        entity_mappings=ONE[0],
        relationship_mappings=ONE[1],
        sync_refresh=refresh,
        _synced_uc_target=lambda: "cat.g.dom_v1_sync",
        _view_sql_for_build=lambda: VIEW_SQL,
        _graph_cache_needs_rebuild=lambda: False,
    )
    return pipe


def _check(pipe: Any) -> Any:
    with (
        patch(
            "back.core.graphdb.GraphDBFactory.GraphDBFactory.resolve_lakehouse_materialization",
            return_value="table",
        ),
        patch(
            "back.core.graphdb.delta._table_naming.data_table_fqn", return_value=DATA
        ),
    ):
        check = UnchangedBuildCheck(pipe)
        return check, check.triples_if_unchanged()


def _stored_for(
    versions: dict[str, Any], schedule: str = "triggered"
) -> dict[str, str]:
    """Properties a previous successful build stored for *versions*."""
    check, _ = _check(_pipe(_Client(versions, props={}), schedule=schedule))
    return {
        BuildInputSignature.SIGNATURE_PROPERTY: check.signature.current,
        BuildInputSignature.TRIPLES_PROPERTY: "100",
    }


@pytest.mark.unit
class TestUnchangedBuildCheck:
    def test_unchanged_inputs_return_the_last_triple_count(self):
        props = _stored_for({"cat.src.orders": 4})
        _, triples = _check(_pipe(_Client({"cat.src.orders": 4}, props=props)))
        assert triples == 100

    def test_a_changed_source_builds_normally_with_a_new_signature(self):
        props = _stored_for({"cat.src.orders": 4})
        check, triples = _check(_pipe(_Client({"cat.src.orders": 5}, props=props)))
        assert triples is None
        assert (
            check.signature.current
            and check.signature.current != props[BuildInputSignature.SIGNATURE_PROPERTY]
        )

    def test_full_choice_always_builds(self):
        props = _stored_for({"cat.src.orders": 4})
        _, triples = _check(
            _pipe(_Client({"cat.src.orders": 4}, props=props), refresh="full")
        )
        assert triples is None

    def test_a_busy_synced_table_builds(self):
        props = _stored_for({"cat.src.orders": 4})
        _, triples = _check(
            _pipe(_Client({"cat.src.orders": 4}, props=props), idle=False)
        )
        assert triples is None

    def test_a_pending_graph_cache_builds(self):
        props = _stored_for({"cat.src.orders": 4})
        pipe = _pipe(_Client({"cat.src.orders": 4}, props=props))
        pipe._graph_cache_needs_rebuild = lambda: True
        assert _check(pipe)[1] is None

    def test_no_stored_signature_builds(self):
        _, triples = _check(_pipe(_Client({"cat.src.orders": 4}, props={})))
        assert triples is None

    def test_a_failing_check_builds_normally(self):
        pipe = _pipe(_Client({"cat.src.orders": 4}, props={}))
        pipe._synced_uc_target = MagicMock(side_effect=RuntimeError("no store"))
        assert _check(pipe)[1] is None

    def test_a_dropped_gateway_view_builds_normally(self):
        props = _stored_for({"cat.src.orders": 4})
        client = _Client({"cat.src.orders": 4}, props=props, relations=(CDF,))
        check, triples = _check(_pipe(client))
        assert triples is None
        assert "is missing" in check.signature.reason

    def test_a_dropped_change_feed_builds_an_incremental_domain_normally(self):
        props = _stored_for({"cat.src.orders": 4})
        client = _Client({"cat.src.orders": 4}, props=props, relations=(VIEW,))
        assert _check(_pipe(client))[1] is None

    def test_a_snapshot_domain_needs_no_change_feed(self):
        props = _stored_for({"cat.src.orders": 4}, schedule="snapshot")
        client = _Client({"cat.src.orders": 4}, props=props, relations=(VIEW,))
        assert _check(_pipe(client, schedule="snapshot"))[1] == 100
