"""A search's trace row names the row each key it lists came from (`returned_rows`), and
every read of the trace judges and credits a key by that row, as real SQL on
clickhouse-local over the production `loom.memory` and `loom.search_trace_log`: a key
whose hit came from a row the reader cannot read is neither listed with that row's score
nor counted, though the reader reads another row at the key; a key listed twice is listed
and counted once for each row the reader reads; a run's outcome credits the rows its hits
came from and no other row at their keys; a hit from another namespace's row is not
served; and a key of a row logged before the log named rows is served only while the
reader reads every row at its name."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import label_scope
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SHADOW = "n~derived"
# The namespace's row at `k1`, a labelled row at `k1` in the shadow under a set the reader
# does not read, another writer's row at `k1`, and the one row at `k2`.
SHARED = "00000000-0000-0000-0000-000000000001"
HIDDEN = "00000000-0000-0000-0000-000000000002"
OTHER = "00000000-0000-0000-0000-000000000003"
K2 = "00000000-0000-0000-0000-000000000004"


def _memory_row(namespace: str, user: str, key: str, memory_id: str, label_set_id: int = 0) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, version, label_set_id) VALUES ('o',"
        f" '{namespace}', 'a', '{user}', '-', '{key}', '{memory_id}', 'v', 1, {label_set_id})"
    )


_MEMORY = (
    ddl("memory"),
    _memory_row("n", "-", "k1", SHARED),
    _memory_row(_SHADOW, "u9", "k1", HIDDEN, label_set_id=9),
    _memory_row("n", "u2", "k1", OTHER),
    _memory_row("n", "-", "k2", K2),
)


def _trace_row(run_id: str, hits: list[tuple[str, float, str, str]] | list[tuple[str, float]]) -> str:
    """One trace row of run `run_id` listing `hits`, each a key and its score, with the
    row it came from when given (namespace, memory id), else as an older build logs it."""
    keys = ", ".join(f"'{h[0]}'" for h in hits)
    scores = ", ".join(str(h[1]) for h in hits)
    named = all(len(h) == 4 for h in hits)
    rows = ", ".join(f"('{h[2]}', '{h[3]}')" for h in hits if len(h) == 4) if named else ""
    return (
        "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query, returned_keys,"
        " returned_scores, result_count, run_id, returned_rows) VALUES (toStartOfHour(now()),"
        f" 'o', 'n', 'agent-a', 'q {run_id}', [{keys}], [{scores}], {len(hits)}, '{run_id}',"
        f" [{rows}])"
    )


@pytest.fixture
def local(monkeypatch: pytest.MonkeyPatch) -> LocalCH:
    """The rows above and the traces below, read by a namespace admin whose labels read
    label set 7 of the shadow and not 9."""
    import server.core.ch as ch_mod
    from server.auth import authz
    from server.memory.app.search import trace

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(targets), shadows={_SHADOW: (7,)})

    async def admin(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(authz, "row_in_scope", admin)
    ch = LocalCH(
        *_MEMORY,
        ddl("search_trace_log"),
        # Its hits came from the hidden row, then from the namespace's row, at `k1`.
        _trace_row("r1", [("k1", 0.9, _SHADOW, HIDDEN), ("k1", 0.8, "n", SHARED), ("k2", 0.7, "n", K2)]),
        # Its one hit came from the hidden row.
        _trace_row("r2", [("k1", 0.6, _SHADOW, HIDDEN), ("k2", 0.5, "n", K2)]),
        # Logged before the log named rows.
        _trace_row("r3", [("k1", 0.4), ("k2", 0.3)]),
        # Its hit at `k2` came from a row of another namespace.
        _trace_row("r4", [("k2", 0.2, "elsewhere", "")]),
        # Its hit at `k1` came from the namespace's row alone.
        _trace_row("r5", [("k1", 0.1, "n", SHARED)]),
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(trace, "get_client", lambda: ch)
    return ch


def _listed(run_id: str) -> tuple[list[str], list[float], int]:
    from server.memory.api.models_search import SearchTraceLogInput
    from server.memory.app.search.trace import handle_memory_search_trace_log

    out = asyncio.run(
        handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n", run_id=run_id))
    )
    (row,) = out.rows
    return row.returned_keys, [round(s, 3) for s in row.returned_scores], row.result_count


def test_a_key_is_not_listed_with_the_score_of_a_row_the_reader_cannot_read(local) -> None:
    """Fails when memory.search_trace_log lists a key whose hit came from a labelled row the
    reader's labels hide, with that row's score, because the reader reads another row at
    the key: the trace names the row each hit came from, and the key is judged by it."""
    assert _listed("r2") == (["k2"], [0.5], 1)


def test_a_key_listed_twice_is_counted_once_for_each_row_the_reader_reads(local) -> None:
    """Fails when memory.search_trace_log lists and counts a key twice, once for a hit that
    came from a row the reader cannot read: each listing is judged by its own row."""
    assert _listed("r1") == (["k1", "k2"], [0.8, 0.7], 2)


def test_a_hit_from_another_namespaces_row_is_not_listed(local) -> None:
    """Fails when a key whose hit came from a row of another namespace is listed because
    the namespace the trace row is filed under holds a row at the same key."""
    assert _listed("r4") == ([], [], 0)


def test_a_key_of_a_row_logged_before_rows_were_named_needs_every_row_at_its_name(
    local,
) -> None:
    """Fails when a key of a trace row that names no row is listed while a row at its name
    is hidden from the reader: the hit may have come from that row, so the key is served
    only while the reader reads every row its name could mean."""
    assert _listed("r3") == (["k2"], [0.3], 1)


def _run_keys(local: LocalCH, run_id: str) -> list[str]:
    from server.memory.app import key_holders

    served = asyncio.run(key_holders.run_keys_served("o", "n", run_id, 10, ch=local))
    return list(served[0])


def test_a_runs_recalled_keys_are_judged_by_the_rows_their_hits_came_from(local) -> None:
    """Fails when the keys run.get, run.complete and memory.outcome_run take from a run's
    trace serve a key whose only hit came from a row the reader cannot read, or one from
    another namespace's row, or a key a row logged before rows were named lists while a
    row at its name is hidden."""
    assert _run_keys(local, "r2") == ["k2"]
    assert _run_keys(local, "r4") == []
    assert _run_keys(local, "r3") == ["k2"]
    assert _run_keys(local, "r1") == ["k1", "k2"]


def test_a_runs_outcome_credits_only_the_rows_its_hits_came_from(local, monkeypatch) -> None:
    """Fails when memory.outcome_run credits a row at a run's key that none of its hits came
    from, another writer's row at the key, the reader reads: the trace names the row each
    hit came from, and only that row takes the outcome."""
    from server.memory import store as memory_repo
    from server.memory.api.models_temporal import MemoryOutcomeRunInput
    from server.memory.app.ops import handle_memory_outcome_run

    events: list[dict[str, Any]] = []

    async def record(**kw: Any) -> None:
        events.append(kw)

    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="negative", run_id="r5")
        )
    )
    assert [(e["memory_id"], e["event_type"]) for e in events] == [(SHARED, "harm")]
    assert (out.applied, out.keys_matched) == (1, 1)
