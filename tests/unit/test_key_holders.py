"""`keys_held`: which memory keys a namespace holds a live row at now; `trace_hits_read`:
which hits a search's trace row lists the request is served."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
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
from server.memory.store import pg_memory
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
    """The read runs inside `published_reads` of the namespace under the request's label
    scope, so under the Postgres authority it starts once ClickHouse holds what the
    namespace committed that the caller reads; a wait that fails fails the answer and reads
    nothing."""
    trail: list[Any] = []
    behind = False
    label = LabelScope(targets=(NS,), unheld={NS: ("src#1:everyone",)})

    async def scope(org: str, targets: Any) -> LabelScope:
        return label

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

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}
    assert trail == [("wait", ORG, [NS], (), {"scope": label}), "read", "left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_held(ORG, NS, ["k"]))
    assert trail.count("read") == 1


def test_the_served_keys_are_judged_after_published_reads_of_the_namespace_and_its_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `trace_hits_read` judges hits before ClickHouse holds what the namespace
    and its derived shadow committed that the request's label scope admits, under the
    Postgres authority, where a key moved behind a label is still read as plain, or serves a
    hit once the wait fails. The wait takes the request's scope, here one that keeps every
    row, so hits that name no row are judged by their names. A key no row holds is not
    served, and a hit whose row the trace names is judged by that row."""
    trail: list[Any] = []
    behind = False
    label = LabelScope(targets=(NS,))

    async def scope(org: str, targets: Any) -> LabelScope:
        return label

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

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    named = TraceHit("k2", shadow_of(NS), "id-2")
    hits = {TraceHit("k"), TraceHit("gone"), TraceHit(""), named}
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, hits)) == {TraceHit("k"), named}
    wait = ("wait", ORG, [NS, shadow_of(NS)], (), {"scope": label})
    reads = [("read", ["gone", "k"]), ("rows", [(shadow_of(NS), "id-2", "k2")])]
    assert trail[0] == wait and sorted(trail[1:3]) == reads and trail[3:] == ["left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k")}))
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


_SH = shadow_of(NS)


async def test_a_target_keeps_every_row_while_only_another_targets_grant_went_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope over two targets, whose check of one target's lapsed entry could
    not be verified, keeps every row of that target, or keeps no row of the other: the
    entry the gate could not verify is one the caller does not hold, so it hides that
    target's rows that carry it, while the scope's `removals_unverified`, which covers
    every target, leaves the other target, whose entries the gate answered, whole. A
    legal hold's counts per namespace read it so (`keeps_every_row`)."""
    from server.auth import namespace_labels
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import grant_cache
    from server.core.label_scope import Primitives, Removal
    from server.operations.base import Role

    held = Removal("t", "s", 0, "default_label")  # `t`'s default label left `s`
    unverified = Removal("u", "w", 0, "default_label")  # `u`'s default label left `w`

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={"t": ("q",), "u": ("q",)})

    async def no_shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {}

    async def removals(org: str) -> tuple[Removal, ...]:
        return (held, unverified)

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool | None:
        return {"s": True, "w": None}.get(namespace, False)

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "shadow_sets", no_shadow_sets)
    monkeypatch.setattr(namespace_labels, "_load_removals", removals)
    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    grant_cache.clear()
    set_current_auth(
        AuthInfo(
            subject="ana",
            org=ORG,
            namespaces=("t", "u", "s", "w"),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        scope = await namespace_labels.request_scope(ORG, ("t", "u"))
    finally:
        set_current_auth(None)
        grant_cache.clear()
    assert scope.removals_unverified and scope.unheld == {"u": (unverified.entry,)}
    assert label_scope.keeps_every_row(scope, "t")
    assert not label_scope.keeps_every_row(scope, "u")


@pytest.mark.parametrize(
    ("scope", "open_"),
    [
        # No caller, which reads no shadow row, or a shadow with no set: the copy lists
        # no set the scope leaves out, and the live sets and the shadow's rows decide.
        (LabelScope(targets=(NS,)), True),
        (LabelScope(targets=(NS,), loaded={_SH: frozenset()}), True),
        (LabelScope(targets=(NS,), shadows={_SH: (7, 9)}, loaded={_SH: frozenset({7, 9})}), True),
        # A set of the shadow it does not read.
        (LabelScope(targets=(NS,), shadows={_SH: (7,)}, loaded={_SH: frozenset({7, 9})}), False),
        # A removal it does not hold, or removals it could not read; one it could not
        # verify is one it does not hold (the loader's two-target case above).
        (LabelScope(targets=(NS,), unheld={NS: ("ns:x",)}), False),
        (LabelScope(targets=(NS,), summary_unread=True), False),
        # The shadow's sets unread, or read short.
        (LabelScope(targets=(NS,), shadows_unread=True), False),
        (LabelScope(targets=(NS,), capped=frozenset({_SH})), False),
        # A set read on its own rows alone, or one that carries items.
        (
            LabelScope(
                targets=(NS,),
                shadows={_SH: (7,)},
                loaded={_SH: frozenset({7, 9})},
                own_only={_SH: frozenset({9})},
            ),
            False,
        ),
        (
            LabelScope(
                targets=(NS,),
                shadows={_SH: (7, 9)},
                loaded={_SH: frozenset({7, 9})},
                per_item={_SH: frozenset({9})},
            ),
            False,
        ),
    ],
)
@pytest.mark.parametrize("hidden", [False, True], ids=["no-hidden-row", "hidden-row"])
def test_a_hit_that_names_no_row_is_served_only_to_a_scope_that_hides_none(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, open_: bool, hidden: bool
) -> None:
    """Fails when a hit that names no row is judged by the rows at its key for a scope that
    may hide one: a reader who reads `k`'s own row would learn of a hidden row there from
    `k` left out. Such a scope is served none of them, and none of their reads run; a hit
    that names its row is judged by that row whatever the scope. Fails too when the read
    of the shadow's live label sets, which follows the rows a hit judged by its name may
    have come from, runs for a scope that judges none, or runs or not by the rows stored."""
    from server.auth import namespace_labels

    reads: list[str] = []

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        if keys:  # the store sends no statement for no key
            reads.append("hidden_keys")
        return memory_repo.HiddenKeys(set(), set(keys), {}, {(NS, k): not hidden for k in keys})

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        return set(rows)

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        reads.append("live_set_ids")
        return scope.loaded.get(shadow, frozenset())

    async def other_sets(org: str, shadow: str, sets: Any, tables: Any, **_: Any) -> bool:
        reads.append("shadow_holds_other_sets")
        return False

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(memory_repo, "shadow_holds_other_sets", other_sets)
    assert label_scope.keeps_every_row(scope, NS) is open_
    named = TraceHit("k", NS, "id-1")
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k"), named}))
    assert served == ({TraceHit("k"), named} if open_ and not hidden else {named})
    judged = ["hidden_keys", "live_set_ids", "shadow_holds_other_sets"]
    assert reads == (judged if open_ else [])


@pytest.mark.parametrize(
    ("stored", "open_"),
    [
        (frozenset({7}), True),
        # A set stored since the scope's copy was cached, which it does not read.
        (frozenset({7, 9}), False),
        # A shadow too large for one read to list.
        (None, False),
    ],
    ids=["as-cached", "set-past-copy", "too-many"],
)
def test_a_hit_that_names_no_row_is_served_by_the_shadows_sets_stored_now(
    monkeypatch: pytest.MonkeyPatch, stored: frozenset[int] | None, open_: bool
) -> None:
    """Fails when a hit that names no row is served by the label sets the scope's cached
    copy holds, though a set the reader does not read is stored now: a row of it may stand
    at the key. A hit that names its row is judged by that row alone."""
    from server.auth import namespace_labels

    scope = LabelScope(targets=(NS,), shadows={_SH: (7,)}, loaded={_SH: frozenset({7})})

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        return memory_repo.HiddenKeys(set(), set(keys), {}, {(NS, k): True for k in keys})

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        return set(rows)

    async def live_set_ids(org: str, shadow: str) -> frozenset[int] | None:
        assert shadow == _SH
        return stored

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    named = TraceHit("k", NS, "id-1")
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k"), named}))
    assert served == ({TraceHit("k"), named} if open_ else {named})


@pytest.mark.parametrize(
    ("hits", "tables"),
    [
        ([TraceHit("k")], {"loom.memory"}),
        ([TraceHit("chunk:s1:3")], {"loom.memory", "loom.memory_chunks"}),
        ([TraceHit("entity_summary:alice")], {"loom.entity_summaries"}),
        (
            [TraceHit("k"), TraceHit("entity_summary:alice")],
            {"loom.memory", "loom.entity_summaries"},
        ),
    ],
    ids=["key", "chunk", "entity", "key-and-entity"],
)
@pytest.mark.parametrize("other", [False, True], ids=["none-other", "other-set"])
def test_a_hit_that_names_no_row_is_not_served_while_the_shadow_holds_a_row_no_one_reads(
    monkeypatch: pytest.MonkeyPatch, hits: list[TraceHit], tables: set[str], other: bool
) -> None:
    """Fails when a hit that names no row is served while the shadow holds a row of a
    label set no longer stored, which a user's erasure leaves and no request reads: the
    reader reads every live set, yet the reads at the hit's name would leave its key out
    for that row alone. The shadow's rows are asked of the tables the hits are judged by
    alone, with the live sets just read; a hit that names its row is judged by it."""
    from server.auth import namespace_labels
    from server.memory.store import ReadChunk, WriterKey

    scope = LabelScope(targets=(NS,), shadows={_SH: (7,)}, loaded={_SH: frozenset({7})})
    asked: list[tuple[str, frozenset[int], set[str]]] = []

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        return set(rows)

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        return frozenset({7})

    async def other_sets(org: str, shadow: str, sets: Any, names: Any, **_: Any) -> bool:
        asked.append((shadow, frozenset(sets), set(names)))
        return other

    chunk = ReadChunk("s1", 3, WriterKey("a", "-", ""), NS, True)
    _judged_by_name(monkeypatch, {(NS, "k"): True}, [chunk], {(NS, "alice"): True})
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(memory_repo, "shadow_holds_other_sets", other_sets)
    named = TraceHit("k", NS, "id-1")
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, {*hits, named}))
    assert served == ({named} if other else {*hits, named})
    assert asked == [(_SH, frozenset({7}), tables)]


def _postgres_owes_another_set(
    monkeypatch: pytest.MonkeyPatch, owed: bool | Callable[[tuple[Any, ...]], bool]
) -> list[tuple[str, tuple[Any, ...]]]:
    """Under the Postgres authority, a reader of every live set of the shadow judging hits
    that name no row at `k`, at the chunk s1:3 or at alice's entity summary, whose rows
    it reads, after a wait that passed (`published_reads`): ClickHouse holds no row of
    another set, and Postgres answers whether the shadow still owes one (`owed`, or what
    it answers for the values bound to the statement) to the statement asking
    (`pg_memory.shadows_with_other_sets_unpublished`, naming the shadow where it does).
    Returns the Postgres statements sent."""
    from server.auth import namespace_labels
    from server.core import pg
    from server.memory.store import ReadChunk, WriterKey

    scope = LabelScope(targets=(NS,), shadows={_SH: (7,)}, loaded={_SH: frozenset({7})})
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        yield

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        return set(rows)

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        return frozenset({7})

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [{"namespace": _SH}] if (owed(args) if callable(owed) else owed) else []

    chunk = ReadChunk("s1", 3, WriterKey("a", "-", ""), NS, True)
    _judged_by_name(monkeypatch, {(NS, "k"): True}, [chunk], {(NS, "alice"): True})
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "unstorable", lambda *_a: False)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    return sent


@pytest.mark.parametrize("owed", [False, True], ids=["none-owed", "other-set-owed"])
def test_a_hit_that_names_no_row_is_not_served_while_postgres_owes_a_row_no_one_reads(
    monkeypatch: pytest.MonkeyPatch, owed: bool
) -> None:
    """Fails when a hit that names no row is served while the shadow still owes ClickHouse
    a row of a label set no longer stored: the wait before the judgment left that revision
    out, since the reader does not read it, and a user's erasure deleted its set without
    waiting for it, so ClickHouse, which the other reads ask, holds no such row yet. A hit
    that names its row is judged by that row."""
    _postgres_owes_another_set(monkeypatch, owed)
    named = TraceHit("k", NS, "id-1")
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k"), named}))
    assert served == ({named} if owed else {TraceHit("k"), named})


@pytest.mark.parametrize(
    ("hit", "unconfirmed", "kept"),
    [("chunk:s1:3", False, True), ("chunk:s1:3", True, False), ("k", True, True)],
    ids=["chunk-confirmed", "chunk-unconfirmed", "key-beside-an-unconfirmed-chunk"],
)
def test_a_hit_that_names_no_row_is_not_served_while_a_direct_write_to_the_shadow_is_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, hit: str, unconfirmed: bool, kept: bool
) -> None:
    """Fails when hits that name no row, a chunk's among them, are served while a chunk
    written to the shadow has left a marker no confirm has seen on every replica: the
    marker names no revision and so no label set, the wait before the judgment confirms
    no direct write, and the replica ClickHouse's check reads may not show that chunk,
    which may carry a set no longer stored. Fails too when that marker withholds hits
    none of which is judged by the shadow's chunks. Postgres here holds that one marker,
    of memory_chunks, and finds it when the statement is bound to count that table's
    markers. Once the marker is confirmed, and so gone, the hits are served."""

    def postgres(args: tuple[Any, ...]) -> bool:
        tables = {v for a in args if isinstance(a, list) for v in a if isinstance(v, str)}
        return unconfirmed and "memory_chunks" in tables

    _postgres_owes_another_set(monkeypatch, postgres)
    hits = {TraceHit(hit), TraceHit("k", NS, "id-1")}
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, hits))
    assert served == (hits if kept else {TraceHit("k", NS, "id-1")})


@pytest.mark.parametrize("owed", [False, True], ids=["none-owed", "other-set-owed"])
def test_no_stored_key_is_served_while_postgres_holds_a_row_of_a_set_no_longer_stored(
    monkeypatch: pytest.MonkeyPatch, owed: bool
) -> None:
    """Fails when `names_served` answers that a key a run's row stores may be served while
    the shadow holds a row of a label set no longer stored in Postgres alone: its wait
    leaves out the revisions the reader does not read and waits for no parked delivery,
    and a user's erasure deleted the set without waiting for the row, so ClickHouse, which
    the other read asks, holds none. A reader of every live set, under the Postgres
    authority; Postgres answers whether the shadow holds such a row, asked once, for the
    memory rows."""
    sent = _postgres_owes_another_set(monkeypatch, owed)
    assert asyncio.run(key_holders.names_served(ORG, NS)) is not owed
    assert len(sent) == 1 and sent[0][1][0] == ORG
    assert [_SH] in sent[0][1] and ["memory"] in sent[0][1]


def test_a_judgment_of_entity_summaries_alone_asks_postgres_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when hits judged by their names that are all entity summaries send a Postgres
    statement, or are left out for what Postgres holds: an entity summary leaves no
    delivery and no marker, so nothing Postgres holds bears on the shadow's summaries.
    Postgres here answers that the shadow owes a row of another set to any statement."""
    sent = _postgres_owes_another_set(monkeypatch, True)
    hits = {TraceHit("entity_summary:alice"), TraceHit("k", NS, "id-1")}
    served = asyncio.run(key_holders.trace_hits_read(ORG, NS, hits))
    assert sent == [] and served == hits


def _asked(monkeypatch: pytest.MonkeyPatch, owed: bool) -> tuple[list[str], list[Any]]:
    """What a judgment of a hit that names no row asks, in order, of Postgres and of
    ClickHouse for a row of another set, and the Postgres statements sent, while Postgres
    owes one (`owed`) or not."""
    from server.memory import store

    order: list[str] = []
    sent = _postgres_owes_another_set(monkeypatch, owed)
    real = pg_memory.other_sets_unpublished

    async def other_sets(org: str, shadow: str, sets: Any, tables: Any, **_: Any) -> bool:
        order.append("clickhouse")
        return False

    async def postgres(org: str, shadow: str, sets: Any, tables: Any) -> bool:
        order.append("postgres")
        return await real(org, shadow, sets, tables)

    with monkeypatch.context() as m:
        m.setattr(store, "shadow_holds_other_sets", other_sets)
        m.setattr(pg_memory, "other_sets_unpublished", postgres)
        asyncio.run(key_holders.trace_hits_read(ORG, NS, {TraceHit("k")}))
    return order, sent


def test_postgres_is_asked_for_a_row_of_another_set_whatever_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whether Postgres is asked for an unpublished row of another set, or
    ClickHouse for a stored one, or what is sent, follows what either holds rather than the
    hits, the scope and the live sets: one statement each, the same in both worlds, the
    Postgres one first, with the shadow, its live sets, and for a key's hit the memory
    rows' markers alone, its live sets as the array literal bound beside it."""
    order, sent = _asked(monkeypatch, owed=False)
    order_owed, sent_owed = _asked(monkeypatch, owed=True)
    assert order == order_owed == ["postgres", "clickhouse"]
    assert sent == sent_owed and len(sent) == 1
    assert sent[0][1][0] == ORG and [_SH] in sent[0][1]
    assert ["{7}"] in sent[0][1] and ["memory"] in sent[0][1]


@pytest.mark.parametrize(
    ("whole", "served"),
    [
        ({}, True),
        ({(NS, "derived_aggregate"): True}, True),
        ({(NS, "derived_aggregate"): True, (_SH, "derived_aggregate"): False}, False),
    ],
    ids=["no-row", "every-row-read", "a-row-hidden"],
)
def test_a_computed_hit_is_served_while_every_row_at_its_key_is_read(
    monkeypatch: pytest.MonkeyPatch, whole: dict[tuple[str, str], bool], served: bool
) -> None:
    """Fails when a computed hit's key is served while a row stored at a key of its name is
    hidden from the reader, because another row there is read; it is figured from several
    rows, so it needs no row at its key."""

    async def load(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=(NS,))

    _judged_by_name(monkeypatch, whole)
    monkeypatch.setattr(label_scope, "_loader", load)
    hit = TraceHit("derived_aggregate")
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, {hit})) == ({hit} if served else set())


@pytest.mark.parametrize(
    ("whole", "copy", "narrowed", "served"),
    [
        ({}, True, False, True),
        ({(NS, "k"): True}, True, False, True),
        ({(NS, "k"): True, (_SH, "k"): False}, True, False, False),
        ({}, False, False, False),
        ({}, True, True, False),
    ],
    ids=["copy-alone", "copy-and-rows-read", "copy-and-a-row-hidden", "nothing", "own-rows"],
)
def test_a_hit_that_names_no_row_is_served_at_a_shared_copy_only_while_every_row_is_read(
    monkeypatch: pytest.MonkeyPatch,
    whole: dict[tuple[str, str], bool],
    copy: bool,
    narrowed: bool,
    served: bool,
) -> None:
    """Fails when a hit that names no row, at a key where the namespace holds a live shared
    copy (one promoted under another key), is left out though the request reads the copy
    and every memory row stored there, or is served while a memory row there is hidden
    from it, or to a read scope narrowed to the caller's own rows, which reads no shared
    copy. With no copy and no row, it is not served."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import shared

    asked: list[list[str]] = []

    async def load(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=(NS,))

    async def live_keys(org: str, namespace: str, keys: list[str]) -> set[str]:
        asked.append(keys)
        return {"k"} if copy and namespace == NS else set()

    _judged_by_name(monkeypatch, whole)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(shared, "live_keys", live_keys)
    scope = ReadFilters("own_user", "u1", None) if narrowed else WHOLE_NAMESPACE
    monkeypatch.setattr(key_holders, "request_scope", lambda: scope)
    hit = TraceHit("k")
    assert asyncio.run(key_holders.trace_hits_read(ORG, NS, {hit})) == ({hit} if served else set())
    assert asked == ([] if narrowed else [["k"]])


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


def _admitted(monkeypatch: pytest.MonkeyPatch, *, behind: bool = False) -> list[list[str]]:
    """The Postgres barrier (`pg_validation.admit`) counts one statement, as the client
    counts each statement's summary, and answers that the reads need not go sequentially,
    or refuses as ClickHouse being behind; each call's namespaces are kept."""
    from server.core import request_work

    calls: list[list[str]] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        calls.append(list(namespaces))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 1000})
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    return calls


def _cold_scope(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The label scope's first load in the request reads a cold cache: one statement on
    the request; later loads of the same targets read none. Each load's targets are
    kept."""
    from server.core import request_work

    loads: list[Any] = []

    async def load(org: str, targets: Any) -> LabelScope:
        if targets not in loads:
            request_work.note_ch_summary({"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000})
        loads.append(targets)
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    return loads


def _on_request(work: Any) -> tuple[tuple[int, int, int], Any]:
    """The statements, rows and bytes `work` counts on its request, and its answer."""
    from server.core import request_work

    bag = request_work.begin()
    try:
        answer = asyncio.run(work)
    finally:
        request_work._current.set(None)
    return (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), answer


def test_a_judgment_of_no_key_reads_the_scope_on_the_request_and_waits_for_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `trace_hits_read` given no hit skips the label scope or the wait for
    Postgres: a request whose list of keys is empty would then cost less on a cold cache, and pass
    while ClickHouse lags, where one whose keys are all hidden costs the scope and is
    refused, which tells of the hidden keys. The scope counts on the request; the wait is
    private work."""
    loads = _cold_scope(monkeypatch)
    admitted = _admitted(monkeypatch)
    counts, served = _on_request(key_holders.trace_hits_read(ORG, NS, {TraceHit("")}))
    assert served == set()
    assert counts == (1, 10, 100)
    assert loads == [(NS,)] and admitted == [[NS, shadow_of(NS)]]
    _admitted(monkeypatch, behind=True)
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.trace_hits_read(ORG, NS, set()))


def test_a_judgment_with_per_item_keys_waits_for_postgres_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the per-item decision check (`live_only`, `keys_held`) takes its own
    barrier beside the judgment's: under the Postgres authority each judgment would send
    two barrier statements and could wait twice. The check reads inside the judgment's wait
    for the namespace and its shadow."""
    admitted = _admitted(monkeypatch)
    held: list[list[str]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        read = {k: [{"memory_key": k}] for k in keys}
        return memory_repo.HiddenKeys(set(), set(keys), read, {(NS, k): True for k in keys})

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        held.append(list(keys))
        return [_row("item-held")]

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    asked = {TraceHit("k"), TraceHit("item-held"), TraceHit("item-gone")}
    served = asyncio.run(
        key_holders.trace_hits_read(ORG, NS, asked, live_only=["item-held", "item-gone", "other"])
    )
    assert served == {TraceHit("k"), TraceHit("item-held")}
    assert held == [["item-gone", "item-held"]]
    assert admitted == [[NS, shadow_of(NS)]]


def test_the_judgments_reads_name_the_op_and_keep_their_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the judgment's reads, private work, send an empty `log_comment` or drop
    the records they log: an operator could then neither group their statements under the
    op in `system.query_log` nor read a barrier's warning. A record logged inside reaches
    the handlers once the work ends; the request id stays off the comment."""
    import logging

    from server.core import ch

    comments: list[str] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        comments.append(ch.query_settings()["log_comment"])
        logging.getLogger("server.memory.store.reads").warning("judged inside")
        assert not [r for r in caplog.records if r.getMessage() == "judged inside"]
        read = {k: [{"memory_key": k}] for k in keys}
        return memory_repo.HiddenKeys(set(), set(keys), read, {(NS, k): True for k in keys})

    async def judged() -> set[TraceHit]:
        with ch.query_tag("run.get req-123"):
            return await key_holders.trace_hits_read(ORG, NS, {TraceHit("k")})

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(judged()) == {TraceHit("k")}
    assert comments == ["run.get"]
    assert [r.getMessage() for r in caplog.records].count("judged inside") == 1


def test_every_trace_page_is_read_and_judged_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first trace page's read counts on the request, as the bytes it reads
    include those of keys hidden from it, or when a run whose trace lists no hit skips the
    scope or the wait for Postgres, which one whose hits are all hidden takes. Only the
    scope counts on the request, the same for both."""
    from server.core import ch, diagnostics, request_work

    pages: list[tuple[bool, str]] = []

    def trace(listed: list[TraceHit]) -> None:
        async def run_trace_keys(*_: Any, **__: Any) -> list[TraceHit]:
            pages.append((diagnostics.codes_only(), ch.query_settings()["log_comment"]))
            request_work.note_ch_summary({"read_rows": 5, "read_bytes": 50, "elapsed_ns": 1000})
            return listed

        monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        return memory_repo.HiddenKeys(set(keys), set(keys), {}, {(NS, k): False for k in keys})

    async def served(run_id: str) -> Any:
        with ch.query_tag("run.get req-123"):
            return await key_holders.run_keys_served(ORG, NS, run_id, 5)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    counts = []
    for listed in ([], [TraceHit("secret")]):
        _cold_scope(monkeypatch)
        admitted = _admitted(monkeypatch)
        trace(listed)
        spent, answer = _on_request(served("r1"))
        assert answer == key_holders.RunKeys([], set(), [])
        assert admitted == [[NS, shadow_of(NS)]]
        counts.append(spent)
    assert counts[0] == counts[1] == (1, 10, 100)
    assert pages == [(True, "run.get")] * 2


def test_a_runs_pages_wait_for_postgres_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when each trace page's judgment takes its own wait for Postgres: a page past
    the first is read only because hits left out made the cut short, so a wait that fails
    there, or the second barrier statement, would tell of them. The run waits once, before
    its first page, for the namespace and its shadow."""
    admitted = _admitted(monkeypatch)
    monkeypatch.setattr(key_holders, "TRACE_KEYS_PAGE", 1)

    async def run_trace_keys(
        org: str, ns: str, run_id: str, after: TraceHit, limit: int, **_: Any
    ) -> list[TraceHit]:
        trace = [TraceHit("a-hidden"), TraceHit("b-served")]
        return [h for h in trace if h > after][:limit]

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        read = {k: [{"memory_key": k}] for k in keys if k != "a-hidden"}
        whole = {(NS, k): k != "a-hidden" for k in keys}
        return memory_repo.HiddenKeys({"a-hidden"} & set(keys), set(keys), read, whole)

    monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    served = asyncio.run(key_holders.run_keys_served(ORG, NS, "r1", 1))
    assert served == key_holders.RunKeys(["b-served"], set(), [TraceHit("b-served")])
    assert admitted == [[NS, shadow_of(NS)]]


@pytest.fixture(autouse=True)
def _shadow_holds_no_label_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shadow's live label sets, read past the scope's copy when a hit is judged by its
    name (`namespace_labels.live_set_ids`), its rows of any other set
    (`shadow_holds_other_sets`), and the namespace's live shared copies at the keys judged
    (`shared.live_keys`): none, as no test here stores a set or a copy."""
    from server.auth import namespace_labels
    from server.memory import store
    from server.memory.store import shared

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        return frozenset()

    async def no_other_sets(*_a: object, **_kw: object) -> bool:
        return False

    async def no_copies(*_a: object, **_kw: object) -> set[str]:
        return set()

    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(store, "shadow_holds_other_sets", no_other_sets)
    monkeypatch.setattr(shared, "live_keys", no_copies)
