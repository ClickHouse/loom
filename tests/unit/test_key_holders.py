"""`keys_held`: which memory keys a namespace holds a live row at now; `trace_hits_read`:
which hits a search's trace row lists the request is served."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import key_holders
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.domain.search_types import TraceHit
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS = "o", "ns"
# When a deleted row was deleted: any time, since only whether it is set is read.
_GONE = datetime(2026, 1, 1, tzinfo=UTC)


def _row(key: str, *, deleted: bool = False) -> dict[str, Any]:
    return {"memory_key": key, "tombstoned_at": _GONE if deleted else None}


def test_a_key_with_only_deleted_rows_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key counts while any row at it is not deleted: one whose rows are all deleted,
    and one the namespace never held, are not held. No key, no read."""
    asked: list[tuple[str, str, list[str]]] = []

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        asked.append((org, namespace, list(keys)))
        return [
            _row("live"),
            # The namespace's own row is deleted and another identity's is live.
            _row("mixed", deleted=True),
            _row("mixed"),
            _row("deleted", deleted=True),
            _row("deleted", deleted=True),
        ]

    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    keys = ["mixed", "deleted", "live", "never-held", "live", ""]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"live", "mixed"}
    assert asked == [(ORG, NS, ["deleted", "live", "mixed", "never-held"])]
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["", ""])) == set()
    assert len(asked) == 1


@pytest.mark.parametrize("postgres", [False, True])
def test_the_store_reads_sequentially_only_under_clickhouse(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Under the Postgres authority every caller reads inside the barrier, which decides
    whether the read is sequential; under ClickHouse the statement asks for it itself."""
    from server.core import pg

    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    asyncio.run(memory_repo.rows_at_keys(ORG, NS, ["k"], label=LabelScope(targets=(NS,)), ch=_CH()))
    (sql,) = sent
    assert ("select_sequential_consistency" in sql) is not postgres


@pytest.mark.parametrize(
    ("label", "per_key"),
    [
        (LabelScope(targets=(NS,)), 2),
        # A request's scope: the target, and its shadow where the request reads a set there.
        (LabelScope(targets=(NS,), shadows={shadow_of(NS): (7,)}), 3),
        (LabelScope(targets=(NS, shadow_of(NS))), 3),
    ],
)
def test_the_store_reads_an_own_row_per_name_and_one_more(label: LabelScope, per_key: int) -> None:
    """Fails when a read of a namespace and its shadow keeps two rows a key: the own rows
    under both names would fill them and cut the live row of another identity that holds
    the key."""
    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    asyncio.run(memory_repo.rows_at_keys(ORG, NS, ["k"], label=label, ch=_CH()))
    (sql,) = sent
    assert f"LIMIT {per_key} BY memory_key" in sql


def _memory(
    key: str, agent: str, *, deleted: bool = False, namespace: str = NS, label_set_id: int = 0
) -> str:
    """One version of `key` under `agent`, deleted or live."""
    gone = "now64(3)" if deleted else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " value, version, tombstoned_at, label_set_id) VALUES"
        f" ('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', 'v', 1, {gone}, {label_set_id})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_live_row_of_any_identity_holds_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run against the table: the store's rows a key are enough to tell a key some
    identity still holds from one whose every row is deleted, in the namespace asked."""
    local = LocalCH(
        ddl("memory"),
        _memory("own-deleted-other-live", "-", deleted=True),
        _memory("own-deleted-other-live", "a", deleted=True),
        _memory("own-deleted-other-live", "b"),
        _memory("all-deleted", "-", deleted=True),
        _memory("all-deleted", "a", deleted=True),
        _memory("elsewhere", "-", namespace="other"),
        _memory("live", "a"),
    )
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: local)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    keys = ["own-deleted-other-live", "all-deleted", "elsewhere", "live"]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"own-deleted-other-live", "live"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_another_identity_holds_a_key_whose_own_versions_under_both_names_are_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run against the table, for a request that reads a label set of the namespace's
    shadow. Fails when the own versions under the namespace and its shadow, both deleted,
    fill the rows read for the key and cut the live row of another identity."""
    shadow = shadow_of(NS)
    local = LocalCH(
        ddl("memory"),
        _memory("k", "-", deleted=True),
        _memory("k", "-", deleted=True, namespace=shadow, label_set_id=7),
        _memory("k", "b"),
    )

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=(NS,), shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: local)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}


def test_the_holder_read_waits_for_published_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read runs inside `published_reads` of the namespace, so under the Postgres
    authority it starts once ClickHouse holds what the namespace committed; a wait that
    fails fails the answer and reads nothing."""
    trail: list[Any] = []
    behind = False

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        # No `skip`: the wait is not allowed to pass with what ClickHouse holds.
        trail.append(("wait", org, list(namespaces), args, kw))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        yield
        trail.append("left")

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        trail.append("read")
        return [_row("k")]

    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}
    assert trail == [("wait", ORG, [NS], (), {}), "read", "left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_held(ORG, NS, ["k"]))
    assert trail.count("read") == 1


def test_the_served_keys_are_judged_after_published_reads_of_the_namespace_and_its_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `trace_hits_read` judges hits before ClickHouse holds what the namespace
    and its derived shadow committed under the Postgres authority, where a key moved
    behind a label is still read as plain, or serves a hit once the wait fails. A key no
    row holds is not served, and a hit whose row the trace names is judged by that row."""
    trail: list[Any] = []
    behind = False

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        trail.append(("wait", org, list(namespaces), args, kw))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        yield
        trail.append("left")

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        trail.append(("read", sorted(keys)))
        read = {"k": [{"memory_key": "k"}]}
        return memory_repo.HiddenKeys(set(), {"k"}, read, {(NS, "k"): True})

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        trail.append(("rows", sorted(rows)))
        return set(rows)

    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    named = TraceHit("k2", shadow_of(NS), "id-2")
    hits = {TraceHit("k"), TraceHit("gone"), TraceHit(""), named}
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, hits)) == {TraceHit("k"), named}
    wait = ("wait", ORG, [NS, shadow_of(NS)], (), {})
    reads = [("read", ["gone", "k"]), ("rows", [(shadow_of(NS), "id-2", "k2")])]
    assert trail[0] == wait and sorted(trail[1:3]) == reads and trail[3:] == ["left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k")}))
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit(""), TraceHit("")})) == set()
    assert len([t for t in trail if t[0] == "read"]) == 1


def _judged_by_name(
    monkeypatch: pytest.MonkeyPatch,
    whole: dict[tuple[str, str], bool],
    chunks: Any = (),
    summaries: dict[tuple[str, str], bool] | None = None,
) -> None:
    """The reads behind hits judged by their names: of each (namespace, key) stored,
    whether every row there is read (`whole`); the chunks stored at the pairs asked; of
    each (namespace, entity), whether every summary there is read. No digest is withheld,
    and no chunk's writer."""
    from server.memory.app import link_ends

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        held = {k for _, k in whole}
        hidden = {k for k in held if not any(v for (_, at), v in whole.items() if at == k)}
        return memory_repo.HiddenKeys(hidden, held, {}, whole)

    async def read_chunks(org: str, namespace: str, pairs: Any, **_: Any) -> Any:
        return chunks

    async def no_writers(*_: Any, **__: Any) -> set[Any]:
        return set()

    async def read_entity_summaries(*_: Any, **__: Any) -> dict[tuple[str, str], bool]:
        return dict(summaries or {})

    async def no_digests(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "read_chunks", read_chunks)
    monkeypatch.setattr(memory_repo, "withheld_writer_keys", no_writers)
    monkeypatch.setattr(memory_repo, "read_entity_summaries", read_entity_summaries)
    monkeypatch.setattr(link_ends, "withheld_digests", no_digests)


def test_a_hit_whose_trace_names_its_namespace_is_judged_under_that_name_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit whose trace names the namespace its row is stored in, but no id,
    is judged under both names, or under the other one: the reader reads every row of
    `k`, every chunk at the pair and every summary of the entity in the namespace and
    none in the shadow, and every row of `j` in the shadow and none in the namespace. A
    hit that names no namespace needs every row under both names."""
    from server.memory.store import ReadChunk, WriterKey

    shadow = shadow_of(NS)
    transcript = WriterKey("a", "u1", "")
    _judged_by_name(
        monkeypatch,
        {(NS, "k"): True, (shadow, "k"): False, (NS, "j"): False, (shadow, "j"): True},
        [ReadChunk("s1", 3, transcript, NS, True), ReadChunk("s1", 3, transcript, shadow, False)],
        {(NS, "alice"): True, (shadow, "alice"): False},
    )
    keys = ("k", "j", "chunk:s1:3", "entity_summary:alice")
    hits = {TraceHit(k, ns) for k in keys for ns in ("", NS, shadow)}
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, hits))
    assert served == {
        TraceHit("k", NS),
        TraceHit("j", shadow),
        TraceHit("chunk:s1:3", NS),
        TraceHit("entity_summary:alice", NS),
    }


class _Counted(list):  # type: ignore[type-arg]
    """A list that counts each time it is iterated."""

    walks = 0

    def __iter__(self) -> Any:
        type(self).walks += 1
        return super().__iter__()


def test_a_page_of_chunk_hits_walks_the_chunks_read_a_fixed_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when each chunk hit of a page looks through every chunk read for its own:
    a run's page of 10,000 hits over as many chunks would make 10^8 comparisons on the
    event loop. The chunks are grouped by their pair once, whatever the number of hits."""
    from server.memory.store import ReadChunk, WriterKey

    n = 5_000
    found = _Counted(ReadChunk(f"s{i}", 0, WriterKey("a", "u1", ""), NS, True) for i in range(n))
    _Counted.walks = 0
    _judged_by_name(monkeypatch, {}, found)
    hits = {TraceHit(f"chunk:s{i}:0") for i in range(n)}
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, hits)) == hits
    assert _Counted.walks <= 3


def test_the_cut_reads_the_last_keys_hits_past_its_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the run's trace is cut as soon as it holds `cut` keys while the page ends
    inside the last of them: that key's hits on the next page, from other rows, would be
    left out, and memory.outcome_run would not credit their rows. The read stops once a
    page ends past the cut's last key."""
    trace = [
        TraceHit("a", NS, "id-1"),
        TraceHit("b", NS, "id-2"),
        TraceHit("b", NS, "id-3"),
        TraceHit("c", NS, "id-4"),
        TraceHit("d", NS, "id-5"),
        TraceHit("e", NS, "id-6"),
    ]
    reads: list[TraceHit] = []

    async def run_trace_keys(
        org: str, ns: str, run_id: str, after: TraceHit, limit: int, **_: Any
    ) -> list[TraceHit]:
        reads.append(after)
        return [h for h in trace if h > after][:limit]

    async def every_hit(hits: set[TraceHit]) -> set[TraceHit]:
        return set(hits)

    monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)
    monkeypatch.setattr(key_holders, "TRACE_KEYS_PAGE", 2)
    served = asyncio.run(key_holders.run_keys_served(ORG, NS, "r1", 2, judge=every_hit))
    assert served.keys == ["a", "b"]
    assert served.hits == trace[:3]
    # The second page ends past `b`; no third page is read.
    assert reads == [TraceHit(""), trace[1]]
