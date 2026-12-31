"""The capacity class share: the state probe, while a class is declared, and the ops store
read the deployment's size through the one shared statement, the ops store counting an org
that owes the registry a delivery from the head, and the gauge observes the share of the
class `capacity_class` names, nothing with none."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import capacity_class, pg
from server.core.vectors.index.classes import SIZED_TABLES, sized_tables
from server.insights.store import ops as ops_store
from server.observability import metrics_gauges, otel_probes
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class _Cache:
    def __init__(self, data: object) -> None:
        self.data = data

    def get(self) -> object:
        return self.data


def _share(data: object) -> list[float]:
    return [o.value for o in metrics_gauges._class_share_reading(_Cache(data))(None)]


@pytest.fixture
def own_code_table(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A code label routed to its own table, which the size counts beside the others."""
    monkeypatch.setattr(
        settings, "code_vector_tables", '{"small-model": {"table": "loom.code_small", "dim": 8}}'
    )
    return [*SIZED_TABLES, "code_small"]


def _probe(
    monkeypatch: pytest.MonkeyPatch, row: tuple[Any, ...]
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The state probe's one statement, its keyword arguments and its readings, the
    statement answered with `row`."""
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        def query(self, sql: str, **kw: Any) -> Any:
            sent.append((sql, kw))

            class _Rows:
                result_rows = [row]

            return _Rows()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(otel_probes, "_probe_invariants_cached", dict)
    out = otel_probes._probe_state()
    ((sql, kw),) = sent
    return sql, kw, out


def test_the_state_probe_reads_the_class_sizes_in_its_one_statement(
    monkeypatch: pytest.MonkeyPatch, own_code_table: list[str]
) -> None:
    monkeypatch.setattr(settings, "capacity_class", "10m")
    row = (1, 0, 0, 0, 0, 0, 0.0, 8_500_000, 400_000, 2_300)
    sql, kw, out = _probe(monkeypatch, row)
    assert sql.rstrip().endswith(capacity_class.READING_SQL)
    assert kw["parameters"] == {"vector_tables": own_code_table}
    assert {k: out[k] for k in capacity_class.READING_KEYS} == {
        "class_vectors": 8_500_000,
        "class_documents": 400_000,
        "class_namespaces": 2_300,
    }


def test_the_state_probe_reads_no_class_size_with_no_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gauge observes nothing then: the probe neither counts the namespaces nor fails
    # its other readings on that count.
    monkeypatch.setattr(settings, "capacity_class", "")
    sql, kw, out = _probe(monkeypatch, (1, 0, 0, 0, 0, 0, 0.0))
    assert capacity_class.READING_SQL not in sql and "loom.namespaces" not in sql
    assert kw["parameters"] == {}
    assert out["vectors_stored_rows"] == 1
    assert not set(capacity_class.READING_KEYS) & set(out)


@pytest.mark.asyncio
async def test_the_ops_store_reads_the_same_statement(own_code_table: list[str]) -> None:
    assert list(sized_tables()) == own_code_table

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            assert sql == f"SELECT {capacity_class.READING_SQL}"
            assert params["vector_tables"] == own_code_table
            return {"class_vectors": 5, "class_documents": None, "class_namespaces": 2}

    got = await ops_store.capacity_class_reading(ch=_CH())  # type: ignore[arg-type]
    assert got == capacity_class.Observed(vectors=5, documents=0, namespaces=2)


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("head", "namespaces"), [([{"active": True}], 2), ([], 1)], ids=["active", "empty"]
)
async def test_capacity_counts_a_lagging_org_from_the_head(
    monkeypatch: pytest.MonkeyPatch, head: list[dict[str, Any]], namespaces: int
) -> None:
    async def fetch(sql: str, bound: list[str]) -> list[dict[str, Any]]:
        if "loom.mirror_deliveries" in sql:
            assert bound == ["loom.namespaces"]
            return [{"org": "lagging"}]
        assert "FROM loom.namespaces" in sql and bound == ["lagging"]
        return head

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = LocalCH(
        ddl("namespaces"),
        "INSERT INTO loom.namespaces (org, namespace, active) VALUES "
        "('lagging', 'one', true), ('lagging', 'two', true), "
        "('current', 'one', true), ('current', 'two', false)",
    )
    # The head's active namespaces of the org, one or none, replace both stale rows.
    got = await ops_store.capacity_class_reading(ch=ch)  # type: ignore[arg-type]
    assert got.namespaces == namespaces


def test_the_gauge_observes_the_share_of_the_admitted_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = {"class_vectors": 8_500_000, "class_documents": 400_000, "class_namespaces": 2_300}
    monkeypatch.setattr(settings, "capacity_class", "10m")
    assert _share(reading) == [pytest.approx(0.85)]
    monkeypatch.setattr(settings, "capacity_class", "100m")
    assert _share(reading) == [pytest.approx(0.23)]


def test_the_gauge_observes_nothing_with_no_class_or_no_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = {"class_vectors": 8_500_000, "class_documents": 400_000, "class_namespaces": 2_300}
    monkeypatch.setattr(settings, "capacity_class", "")
    assert _share(reading) == []
    monkeypatch.setattr(settings, "capacity_class", "10m")
    # Before the first reading, and after a probe that answered no row.
    assert _share(None) == []
    assert _share({}) == []
