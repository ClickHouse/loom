"""A search's trace row names the row each key it lists came from (`returned_rows`), and
every read of the trace judges and credits a key by that row, as real SQL on
clickhouse-local over the production `loom.memory` and `loom.search_trace_log`: a key
whose hit came from a row the reader cannot read is neither listed with that row's score
nor counted, though the reader reads another row at the key; a key listed twice is listed
and counted once for each row the reader reads; a run's outcome credits the rows its hits
came from and no other row at their keys; a hit from another namespace's row is not
served; and a hit that names no row, such as each of a row logged before the log named
rows, is served only to a reader whose labels hide no row of the namespace, whatever rows
are stored at its key."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import label_scope
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SHADOW = "n~derived"
# The namespace's own row at `k1`, a labelled row at `k1` in the shadow under a set the reader
# does not read, another writer's row at `k1`, and the one row at `k2`.
OWN = "00000000-0000-0000-0000-000000000001"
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
    _memory_row("n", "-", "k1", OWN),
    _memory_row(_SHADOW, "u9", "k1", HIDDEN, label_set_id=9),
    _memory_row("n", "u2", "k1", OTHER),
    _memory_row("n", "-", "k2", K2),
)


def _trace_row(
    run_id: str, hits: list[tuple[str, float, str, str]] | list[tuple[str, float]]
) -> str:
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


def _reader(
    monkeypatch: pytest.MonkeyPatch, readable: tuple[int, ...], loaded: tuple[int, ...] = (7, 9)
) -> None:
    """A namespace admin whose labels read the sets `readable` of the shadow, whose sets
    were `loaded` when its scope was read."""
    from server.auth import authz

    async def load(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(targets), shadows={_SHADOW: readable}, loaded={_SHADOW: frozenset(loaded)}
        )

    async def admin(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(authz, "row_in_scope", admin)


def _store(monkeypatch: pytest.MonkeyPatch, *rows: str, sets: tuple[int, ...] = (7, 9)) -> LocalCH:
    """`rows`, the shadow's label sets `sets` and the traces below, read through the
    server's client."""
    import server.core.ch as ch_mod
    from server.memory.app.search import trace

    stored = ", ".join(f"('o', '{_SHADOW}', {s})" for s in sets)
    ch = LocalCH(
        ddl("shared"),
        *rows,
        ddl("label_sets"),
        *(
            [f"INSERT INTO loom.label_sets (org, namespace, label_set_id) VALUES {stored}"]
            if sets
            else []
        ),
        ddl("search_trace_log"),
        # Its hits came from the hidden row, then from the namespace's row, at `k1`.
        _trace_row(
            "r1", [("k1", 0.9, _SHADOW, HIDDEN), ("k1", 0.8, "n", OWN), ("k2", 0.7, "n", K2)]
        ),
        # Its one hit came from the hidden row.
        _trace_row("r2", [("k1", 0.6, _SHADOW, HIDDEN), ("k2", 0.5, "n", K2)]),
        # Logged before the log named rows.
        _trace_row("r3", [("k1", 0.4), ("k2", 0.3)]),
        # Its hit at `k2` came from a row of another namespace.
        _trace_row("r4", [("k2", 0.2, "elsewhere", "")]),
        # Its hit at `k1` came from the namespace's row alone.
        _trace_row("r5", [("k1", 0.1, "n", OWN)]),
        # A transcript chunk's hit, which names no row.
        _trace_row("r6", [("chunk:s1:3", 0.35)]),
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(trace, "get_client", lambda: ch)
    return ch


@pytest.fixture
def local(monkeypatch: pytest.MonkeyPatch) -> LocalCH:
    """The rows above and the traces below, read by a reader whose labels read label set
    7 of the shadow and not 9."""
    _reader(monkeypatch, (7,))
    return _store(monkeypatch, *_MEMORY)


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


def test_a_hit_that_names_no_row_is_not_listed_to_a_reader_whose_labels_may_hide_one(
    local,
) -> None:
    """Fails when a key of a trace row that names no row is listed to a reader whose labels
    leave out a label set of the shadow: the hit may have come from a row of that set, so
    it is listed to such a reader at no key, even one whose every row the reader reads."""
    assert _listed("r3") == ([], [], 0)


@pytest.mark.parametrize("hidden", [False, True], ids=["no-hidden-row", "hidden-row"])
def test_a_labelled_reader_is_answered_the_same_with_and_without_a_hidden_row_at_the_key(
    monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when what a labelled reader is served of a hit that names no row follows
    whether a row hidden from it is stored at the key: a reader who reads `k1`'s own row
    would learn of the hidden row from `k1` left out. Such hits are served to no reader
    whose labels may hide a row, and a hit that names its row still is."""
    _reader(monkeypatch, (7,))
    rows = _MEMORY if hidden else tuple(r for r in _MEMORY if HIDDEN not in r)
    local = _store(monkeypatch, *rows)
    assert _listed("r3") == ([], [], 0)
    assert _run_keys(local, "r3") == []
    assert _listed("r5") == (["k1"], [0.1], 1)


def test_a_reader_whose_labels_hide_no_row_is_listed_a_hit_that_names_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit that names no row is left out for a reader whose labels read every
    label set of the shadow: nothing is hidden from it, and a hit is listed while a row is
    stored at its key."""
    _reader(monkeypatch, (7, 9))
    local = _store(monkeypatch, *_MEMORY)
    assert _listed("r3") == (["k1", "k2"], [0.4, 0.3], 2)
    assert _run_keys(local, "r3") == ["k1", "k2"]


@pytest.mark.parametrize("stored", [(7,), (7, 9)], ids=["set-in-copy", "set-past-copy"])
def test_a_hit_that_names_no_row_is_judged_by_the_sets_stored_now_not_by_the_scopes_copy(
    monkeypatch: pytest.MonkeyPatch, stored: tuple[int, ...]
) -> None:
    """Fails when a hit that names no row is served by the label sets the reader's scope
    loaded when set 9 was stored after that copy, on another replica: a row of set 9 may
    stand at the key, and the reader does not read set 9. A set is stored before its rows,
    so reading the shadow's sets after the trace closes the window."""
    _reader(monkeypatch, (7,), loaded=(7,))
    # A set is stored before its rows: the hidden row stands only once set 9 does.
    rows = _MEMORY if 9 in stored else tuple(r for r in _MEMORY if HIDDEN not in r)
    local = _store(monkeypatch, *rows, sets=stored)
    served = (["k1", "k2"], [0.4, 0.3], 2) if stored == (7,) else ([], [], 0)
    assert _listed("r3") == served
    assert _run_keys(local, "r3") == served[0]
    assert _listed("r5") == (["k1"], [0.1], 1)


@pytest.mark.parametrize("orphan", [False, True], ids=["no-row-of-it", "its-row-stays"])
def test_a_hit_that_names_no_row_is_not_served_while_a_row_of_an_erased_set_stays(
    monkeypatch: pytest.MonkeyPatch, orphan: bool
) -> None:
    """Fails when a hit that names no row is judged by the rows at its key while the shadow
    holds a row of a label set no longer stored: a user's erasure took set 9 and left its
    row at `k1`, which no one reads, so the reader, who reads every live set, would be
    listed `k2` and not `k1` for that row alone. While such a row stays, no hit that names
    no row is listed; a hit that names its row still is."""
    _reader(monkeypatch, (7,), loaded=(7,))
    rows = _MEMORY if orphan else tuple(r for r in _MEMORY if HIDDEN not in r)
    local = _store(monkeypatch, *rows, sets=(7,))
    served = ([], [], 0) if orphan else (["k1", "k2"], [0.4, 0.3], 2)
    assert _listed("r3") == served
    assert _run_keys(local, "r3") == served[0]
    assert _listed("r5") == (["k1"], [0.1], 1)


def _chunk_row(namespace: str, session: str, index: int, label_set_id: int = 0) -> str:
    """One transcript chunk, with no vector."""
    return (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id,"
        " chunk_index, content_sha256, content, embedding, embedding_model, label_set_id)"
        f" VALUES ('o', '{namespace}', 'a', '-', '{session}', {index}, repeat('a', 64),"
        f" 'said', [], 'm', {label_set_id})"
    )


@pytest.mark.parametrize("orphan", [False, True], ids=["no-chunk-of-it", "its-chunk-stays"])
def test_a_chunk_hit_is_not_served_while_a_chunk_of_an_erased_set_stays(
    monkeypatch: pytest.MonkeyPatch, orphan: bool
) -> None:
    """Fails when a chunk hit, which names no row, is served while the shadow holds a chunk
    of a label set no longer stored, at another pair: no one reads that chunk, so the
    reader, who reads every live set, is served no hit judged by its name while it stays."""
    _reader(monkeypatch, (7,), loaded=(7,))
    chunks = [_chunk_row("n", "s1", 3)]
    if orphan:
        chunks.append(_chunk_row(_SHADOW, "s2", 0, label_set_id=9))
    rows = tuple(r for r in _MEMORY if HIDDEN not in r)
    _store(monkeypatch, *rows, ddl_less_vector_codec("memory_chunks"), *chunks, sets=(7,))
    served = ([], [], 0) if orphan else (["chunk:s1:3"], [0.35], 1)
    assert _listed("r6") == served
    assert _listed("r5") == (["k1"], [0.1], 1)


def _run_keys(local: LocalCH, run_id: str) -> list[str]:
    from server.memory.app import key_holders

    served = asyncio.run(key_holders.run_keys_served("o", "n", run_id, 10, ch=local))
    return list(served[0])


def test_a_runs_recalled_keys_are_judged_by_the_rows_their_hits_came_from(local) -> None:
    """Fails when the keys run.get, run.complete and memory.outcome_run take from a run's
    trace serve a key whose only hit came from a row the reader cannot read, or one from
    another namespace's row, or a key a row logged before rows were named lists, to a
    reader whose labels may hide a row."""
    assert _run_keys(local, "r2") == ["k2"]
    assert _run_keys(local, "r4") == []
    assert _run_keys(local, "r3") == []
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
    assert [(e["memory_id"], e["event_type"]) for e in events] == [(OWN, "harm")]
    assert (out.applied, out.keys_matched) == (1, 1)


def _shared_row(key: str, *, demoted: bool = False) -> str:
    """A shared copy of `n` promoted under `key` from the row at `k2`, which no memory row
    holds; demoted, its row is a tombstone."""
    gone = "now()" if demoted else "NULL"
    return (
        "INSERT INTO loom.shared (org, namespace, memory_key, value, memory_type,"
        " promoted_from, promotion_event, reversible_until, tombstoned_at, version) VALUES"
        f" ('o', 'n', '{key}', '\"v\"', 'fact', ['k2'], generateUUIDv4(), now(), {gone}, 1)"
    )


@pytest.mark.parametrize("narrowed", [False, True], ids=["namespace-reader", "own-rows-reader"])
def test_a_hit_that_names_no_row_is_served_while_a_shared_copy_stands_at_its_key(
    monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    """Fails when a hit that names no row, at a key where no memory row is stored and the
    namespace holds a live shared copy (one promoted under another key), is left out for
    a reader whose labels hide no row and whose read scope reads shared copies: the copy
    carries no label, and every such reader reads it. A demoted copy stands for nothing,
    nor does a key that holds none, and a reader narrowed to its own rows reads no shared
    copy, so it is served none of them."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.app import key_holders
    from server.memory.domain.search_types import TraceHit

    _reader(monkeypatch, (7, 9))
    _store(monkeypatch, *_MEMORY, _shared_row("k3"), _shared_row("k4", demoted=True))
    scope = ReadFilters("own_user", "u1", None) if narrowed else WHOLE_NAMESPACE
    monkeypatch.setattr(key_holders, "request_scope", lambda: scope)
    hits = {TraceHit(k) for k in ("k2", "k3", "k4", "k5")}
    served = asyncio.run(key_holders.trace_hits_read("o", "n", hits))
    assert sorted(h.memory_key for h in served) == (["k2"] if narrowed else ["k2", "k3"])
