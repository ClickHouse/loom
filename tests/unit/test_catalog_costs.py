"""The spend line of a catalogue card: who reads which ledger rows, a failed read noted and
left null, and the statement, every value bound and the key's prefix filtered, run as real
SQL on clickhouse-local: which rows book to a source and how a row's spend splits into
embedding and extraction. A mirrored source's spend sits in its mirror's private rows, which
no card reads, and no card of a per-item source counts the rows of its work on its items
booked in its namespace: what mining, a re-derivation or its source worker's calls spent."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from server.core.naming import MIRROR_PREFIX
from server.knowledge.api.models_catalog import CostView
from server.knowledge.app import catalog_costs
from server.knowledge.app.source_names import ITEM_WORK_OPERATIONS
from server.knowledge.domain.catalog_card import COST_WINDOW_DAYS, Viewer
from server.knowledge.domain.mining import LEDGER_OPERATION as MINING
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.memory.domain.decision_rederive import OPERATION as REDERIVE
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS = "acme", "support"
SHARED = KnowledgeSource(org=ORG, namespace=NS, name="chat", kind="slack", source_id="s-chat")
PRIVATE = KnowledgeSource(
    org=ORG, namespace=NS, name="dm", kind="slack", source_id="s-dm", access=MIRRORED_ACCESS
)
VIEWER = Viewer(namespace_admin=False)
ADMIN = Viewer(namespace_admin=True)


class _Ledger:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reads: list[tuple[str, list[str], list[str]]] = []
        self.fails = False
        monkeypatch.setattr(catalog_store, "source_costs", self._home)

    async def _home(
        self, org: str, namespace: str, ids: Any, *, per_item: Any, item_work: Any
    ) -> Any:
        assert tuple(item_work) == ITEM_WORK_OPERATIONS
        self.reads.append(("home", list(ids), list(per_item)))
        if self.fails:
            raise RuntimeError("the ledger did not answer")
        return {"s-chat": (0.3, 0.05)}


def _views(viewer: Viewer) -> dict[str, CostView] | None:
    return asyncio.run(
        catalog_costs.cost_views(viewer, ORG, NS, [SHARED, PRIVATE], op="knowledge.catalog")
    )


# Fails when a viewer reads the ledger or is shown a figure.
def test_a_viewer_reads_no_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _Ledger(monkeypatch)
    assert _views(VIEWER) == {} and ledger.reads == []


# Fails when a namespace admin is shown a mirror's spend or a mirrored source's work on its
# items, or a mirrored source's figure stops saying it leaves the mirror out.
def test_a_namespace_admin_reads_the_namespaces_rows_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = _Ledger(monkeypatch)
    assert _views(ADMIN) == {
        "s-chat": CostView(embedding_usd=0.3, extraction_usd=0.05, includes_mirrors=True),
        "s-dm": CostView(embedding_usd=0.0, extraction_usd=0.0, includes_mirrors=False),
    }
    assert ledger.reads == [("home", ["s-chat", "s-dm"], ["s-dm"])]


# Fails when a failed read raises, shows a figure, or is not noted.
def test_a_failed_read_is_noted_and_reads_null(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _Ledger(monkeypatch)
    ledger.fails = True
    degradations.begin()
    assert _views(ADMIN) is None
    assert degradations.current() == ["knowledge.catalog: cost_unread (RuntimeError)"]


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return [{"source_id": "s-chat", "embedding_usd": 0.3, "extraction_usd": 0.05}]


# Fails when the statement formats a value into its text, leaves a placeholder unbound, or
# stops filtering on the ledger key's prefix and the window.
def test_the_statement_binds_every_value_and_filters_the_keys_prefix() -> None:
    recorder = _Recorder()
    assert asyncio.run(
        catalog_store.source_costs(ORG, NS, ["s-dm", "s-chat"], ch=recorder)  # type: ignore[arg-type]
    ) == {"s-chat": (0.3, 0.05)}
    ((home, home_params),) = recorder.sent
    assert "per_item" not in home_params
    assert "WHERE org = {org:String} AND namespace = {ns:String} AND ts >=" in home
    assert home_params["ids"] == ["s-chat", "s-dm"]
    ch: Any = recorder
    asyncio.run(
        catalog_store.source_costs(
            ORG, NS, ["s-chat", "s-dm"], per_item=["s-dm"], item_work=ITEM_WORK_OPERATIONS, ch=ch
        )
    )
    assert recorder.sent[1][1]["per_item"] == ["s-dm"]
    assert recorder.sent[1][1]["item_work"] == sorted(ITEM_WORK_OPERATIONS)
    # No source asked for reads nothing.
    assert asyncio.run(catalog_store.source_costs(ORG, NS, [], ch=ch)) == {}
    assert len(recorder.sent) == 2
    for sql, params in recorder.sent:
        assert params["days"] == COST_WINDOW_DAYS and params["n"] == len(params["ids"])
        assert set(re.findall(r"\{(\w+):", sql)) == set(params)
        for value in (ORG, NS, "s-chat", "s-dm", MINING):
            assert value not in sql


MIRROR = MIRROR_PREFIX + "0" * 24
_COLUMNS = (
    "ts, org, namespace, agent, user_id, session_id, operation, request_id, latency_ms,"
    " success, kind, args, upstream_cost_usd, llm_calls, cost_by_model"
)


def _row(
    source: str,
    usd: str,
    *,
    namespace: str = NS,
    operation: str = "worker.knowledge_source_sync",
    kind: str = "worker",
    llm_calls: int = 0,
    by_model: tuple[tuple[str, str], ...] = (),
    days_ago: int = 1,
) -> str:
    """One ledger row booked to `source`, `days_ago` days back, its `by_model` entries
    (kind, dollars) in `cost_by_model`."""
    entries = ", ".join(f"('m', '{k}', 1, 10, 0, 0, 0, {c}, 0)" for k, c in by_model)
    return (
        f"(now64(3) - toIntervalDay({days_ago}), '{ORG}', '{namespace}', '-', '-', '-',"
        f" '{operation}', 'r', 1, true, '{kind}', map('source_id', '{source}'), {usd},"
        f" {llm_calls}, [{entries}])"
    )


def _insert(table: str, *rows: str) -> str:
    return f"INSERT INTO loom.{table} ({_COLUMNS}) VALUES " + ", ".join(rows)


# Fails when the statement does not run, counts a row its source's turns or operations did
# not book, counts one outside the window or the namespace, a mirror's private row, a row
# booked to a source not asked for or a per-item source's work on its items, or leaves out
# another row of that source, or splits a row's spend otherwise than by its model entries (a
# row with none by whether it called a model).
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_statements_sum_the_rows_booked_to_each_source() -> None:
    ch = LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        _insert(
            "agent_events",
            _row("s-chat", "0.35", llm_calls=1, by_model=(("embedding", "0.3"), ("llm", "0.05"))),
            _row("s-chat", "0.1", operation="knowledge.source.worker.put", kind="request"),
            _row("s-chat", "0.02", llm_calls=2),
            _row("s-chat", "0.5", operation="memory.search", kind="request"),
            _row("s-chat", "0.7", days_ago=31),
            _row("s-chat", "0.9", namespace="finance"),
            _row("s-other", "0.4"),
            _row("s-dm", "0.04", llm_calls=1),
            # Mining, a re-derivation and a source worker's call book in the namespace: a
            # shared source's count, a per-item source's do not.
            _row("s-chat", "0.03", operation=MINING, llm_calls=1),
            _row("s-dm", "0.6", operation=MINING, llm_calls=1),
            _row("s-dm", "0.2", operation=REDERIVE, llm_calls=1),
            _row("s-dm", "0.1", operation="knowledge.source.worker.put", kind="request"),
        ),
        _insert(
            "agent_events_private",
            _row(
                "s-dm",
                "0.3",
                namespace=MIRROR,
                llm_calls=1,
                by_model=(("embedding", "0.2"), ("llm", "0.1")),
            ),
            _row("s-dm", "1", operation="knowledge.source.worker.put", kind="request"),
        ),
    )
    home = asyncio.run(
        catalog_store.source_costs(
            ORG,
            NS,
            ["s-chat", "s-dm"],
            per_item=["s-dm"],
            item_work=ITEM_WORK_OPERATIONS,
            ch=ch,  # type: ignore[arg-type]
        )
    )
    assert home.keys() == {"s-chat", "s-dm"}
    assert home["s-chat"] == pytest.approx((0.4, 0.1))
    assert home["s-dm"] == pytest.approx((0.0, 0.04))
