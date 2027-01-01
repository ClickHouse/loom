"""A write is judged beside the rows every reader of its namespace reads
(`label_scope.beside_write`).

A row of the target that carries a removal entry whose rule lapsed is served only to a
reader the gate admits to the removed namespace. Every reader of the namespace is served
what a write's verdict leaves (the row stored or not, its `status`, `duplicate_of` and
`conflict_with`, a peer's evidence and flag, and the receipt filed under the namespace), so
a write is judged beside no such row, whether its writer holds the entry or not. While the
removals are unread, it is judged beside no row that carries one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import audit_label, label_scope, naming
from server.core.label_scope import LabelScope, Primitives, Removal
from server.identity.domain.read_scope import ReadFilters
from server.memory.app import conflicts as cf
from server.memory.app import pg_admission
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import pg_memory
from server.memory.store.rows import identity_key
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.test_bulk_identity_dedup import VALUE, _keeper_keys, _version_row, _versions_ch
from tests.unit.test_bulk_identity_dedup import _input as _bulk_input
from tests.unit.test_memory_set_verdict import _PEER_ID, _existing_row, _input, _wire

# The target's default label left `s` (the entry lapsed) and still holds `q`.
LAPSED = "s#0:default_label"
STANDING = "q#0:default_label"
NS = "personal"  # the namespace the memory.set and bulk harnesses write to
SET_ID = 7

# The real check, before a test wraps it.
_CHECK = cf.check_on_commit


def _install(monkeypatch: pytest.MonkeyPatch, *, holds: bool) -> None:
    """The scope loader of a caller the gate admits to `s` (`holds`) or not, over targets
    whose rows carry the lapsed entry and the standing one, as `namespace_labels` builds a
    request's scope from the org's removals."""

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={n: ("q",) for n in names if n not in ("q", "s")})

    async def reads(namespace: str) -> bool:
        return holds and namespace == "s"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        removals = tuple(
            Removal(target, removed, 0, "default_label")
            for target in targets or ()
            for removed in ("s", "q")
        )
        return await namespace_labels._scope(
            reads, org, targets, namespace_labels._Removals(removals)
        )

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer holds the lapsed entry: it reads every row of the namespace."""
    _install(monkeypatch, holds=True)


def _rendered(scope: LabelScope) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    return label_scope.namespaces_sql(scope, params), params


# --- the scope ------------------------------------------------------------------------


async def test_a_write_is_judged_beside_no_row_whose_removal_lapsed_held_or_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer that holds a lapsed entry is judged beside a row carrying it,
    which a reader of the namespace that lacks the entry is not served, or when a write's
    peers depend on whether its writer holds the entry."""
    hidden = {"namespace": NS, "reach_removed": [LAPSED]}
    standing = {"namespace": NS, "reach_removed": [STANDING]}
    plain = {"namespace": NS, "reach_removed": []}
    _install(monkeypatch, holds=True)
    holder = await label_scope.scope("o", [NS])
    _install(monkeypatch, holds=False)
    other = await label_scope.scope("o", [NS])
    assert label_scope.admits(hidden, holder) and not label_scope.admits(hidden, other)
    for scope in (holder, other):
        beside = label_scope.beside_write(scope, 0)
        assert not label_scope.admits(hidden, beside)
        assert label_scope.admits(standing, beside) and label_scope.admits(plain, beside)
        assert _rendered(beside) == _rendered(label_scope.beside_write(other, 0))
    # A labelled write: its own set's shadow rows carrying the entry are left out too.
    shadow = naming.shadow_of(NS)
    labelled = label_scope.beside_write(replace(holder, shadows={shadow: (SET_ID,)}), SET_ID)
    row = {"namespace": shadow, "label_set_id": SET_ID, "reach_removed": [LAPSED]}
    assert not label_scope.admits(row, labelled)
    assert label_scope.admits({**row, "reach_removed": [STANDING]}, labelled)
    # The reads that serve the writer's rows still serve it the row.
    assert label_scope.admits(hidden, label_scope.without_shadows(holder))


def test_while_the_removals_are_unread_a_write_is_judged_beside_no_row_that_carries_one() -> None:
    """Fails when a write is judged beside a row carrying an entry its writer holds while
    the removals are unread: whether the entry lapsed for another reader is unknown."""
    unread = LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"q#0", "s#0"}))
    row = {"namespace": NS, "reach_removed": [STANDING]}
    assert label_scope.admits(row, unread)
    beside = label_scope.beside_write(unread, 0)
    assert not label_scope.admits(row, beside)
    assert label_scope.admits({"namespace": NS, "reach_removed": []}, beside)


# --- memory.set in two worlds ---------------------------------------------------------

# Per verdict: the write's value and run, and the peer's value, distance and pin.
_CASES: dict[str, tuple[str, str, str, float, int]] = {
    "merge": ("Deploys happen on Tuesday", "-", "Deploys happen on Tuesday", 0.0, 0),
    # A run's restatement of a row written outside it is stored as the run's duplicate.
    "duplicate": ("Deploys happen on Tuesday", "run-7", "Deploys happen on Tuesday", 0.0, 0),
    "conflict": ("PR 1 is about the merge join", "-", "PR 1 has a bug in the hash join", 0.08, 0),
    "rejected": ("The deploy window is Friday", "-", "The deploy window is Tuesday", 0.01, 1),
}
# What differs between two writes of one value that meet the same rows.
_VOLATILE = {"memory_id", "version", "created_at", "updated_at", "last_reinforced_at"}


def _head(value: str, pinned: int, removed: str) -> dict[str, Any]:
    """The peer's Postgres head: live, of the write's type, carrying `removed`."""
    return {
        "org": "test",
        "namespace": NS,
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploy_day",
        "memory_id": _PEER_ID,
        "memory_type": "semantic",
        "status": "active",
        "value": value,
        "pinned": pinned,
        "run_id": "-",
        "valid_at": None,
        "tags": [],
        "sensitivity": "",
        "redacted_at": None,
        "tombstoned_at": None,
        "reach_removed": [removed] if removed else [],
    }


def _kept(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _VOLATILE}


async def _set(
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    removed: str | None,
    write: Callable[[str], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """What a `memory.set` of `verdict`'s case leaves, beside the peer carrying `removed`
    (None: no such row): its answer or refusal, the rows it stores, its receipts, the
    evidence it records and the rows it flags. The check is the real one, over the peers
    the Postgres arm of the peer read finds (`peer_rows`). `write` makes another write of
    the case's value in its place, answering what `memory.set` answers."""
    value, run_id, peer_value, dist, pinned = _CASES[verdict]
    ch, calls = _wire(
        monkeypatch, ConflictResult(verdict="clear", peers=[]), existing_by_id=_existing_row()
    )
    heads = {} if removed is None else {"deploy_day": _head(peer_value, pinned, removed)}
    plain_query = ch.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_embeddings FINAL" in sql and "k" in (params or {}):
            # Stage A proposes the peer's key whatever this world holds there.
            return [
                {"namespace": NS, "agent": "cursor", "user_id": "-", "session_id": "-"}
                | {"memory_key": "deploy_day", "dist": dist}
            ]
        return await plain_query(sql, params, **kw)

    async def heads_by_keys(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, Any]:
        return {k: heads[k[5]] for k in keys if k[5] in heads}

    async def exact(*_: Any) -> str:
        return "exact"

    async def check(**kw: Any) -> ConflictResult:
        rows = await cf.peer_rows(
            org=kw["org"],
            namespace=kw["namespace"],
            memory_type=kw["memory_type"],
            memory_key=kw["memory_key"],
            embedding=kw["new_embedding"],
            max_distance=0.3,
            user_id=kw["new_user_id"],
            write_scope=kw["write_scope"],
            from_heads=True,
            label_set_id=kw["label_set_id"],
        )
        return await _CHECK(
            **{
                **kw,
                "candidate_rows": rows,
                "resolved_threshold": 0.85,
                "resolved_duplicate_threshold": 0.97,
                "resolved_policy": "auto_reinforce",
                "allowlisted_keys": {},
            }
        )

    monkeypatch.setattr(ch, "query_all", query_all)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(cf, "_serving_method", exact)
    monkeypatch.setattr(cf, "check_on_commit", check)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    try:
        if write is None:
            out = await write_mod.handle_memory_set(_input(value=value, run_id=run_id))
        else:
            out = await write(value)
        answer: Any = (out.conflict_verdict, out.status, out.noop, out.memory_id == _PEER_ID)
        answer += ([p.memory_key for p in out.peers], out.duplicate_of, out.merged_into_key)
        answer += (out.next,)
    except Exception as e:  # noqa: BLE001 — a refusal is what the write leaves
        answer = ("refused", type(e).__name__, str(e))
    return {
        "answer": answer,
        "stored": [(t, [_kept(r) for r in rows]) for t, rows in ch.inserts],
        "receipts": [
            (a["event_type"], _kept(a.get("subject") or {}), a.get("namespace"))
            for a in calls.audit
        ],
        "evidence": calls.usage,
        "flagged": calls.marked,
    }


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_write_beside_a_peer_hidden_from_a_reader_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, writer: None, verdict: str
) -> None:
    """Two worlds, the namespace holding a peer that carries an entry lapsed for some of
    its readers, which the writer holds, and holding none: the write leaves the same in
    both, its answer, stored row (`status`, `duplicate_of`, `conflict_with`), receipt,
    evidence and flags. Fails when the verdict is reached on that peer."""
    hidden = await _set(monkeypatch, verdict, LAPSED)
    missing = await _set(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear"
    (receipt,) = [r for r in missing["receipts"] if r[0] == "memory.set"]
    assert receipt[1][audit_label.FIELD] == [], "every reader of the namespace lists it"


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_peer_every_reader_reads_still_decides_the_write(
    monkeypatch: pytest.MonkeyPatch, writer: None, verdict: str
) -> None:
    """Fails when a peer carrying a removal whose rule holds, which every reader of the
    namespace reads, or one carrying none, stops deciding the write."""
    for removed in (STANDING, ""):
        met = await _set(monkeypatch, verdict, removed)
        assert met["answer"][0] == ("refused" if verdict == "rejected" else verdict)


# --- each read of a write's peers -----------------------------------------------------


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_peer_rows_statement_leaves_out_a_row_whose_removal_lapsed(
    monkeypatch: pytest.MonkeyPatch, writer: None
) -> None:
    """Fails when stage B of the peer read, run on clickhouse-local as the server sends it,
    keeps a row carrying an entry its writer holds that lapsed for other readers of the
    namespace."""
    rows = {"hidden": LAPSED, "standing": STANDING, "plain": ""}
    values = ", ".join(
        f"('o', '{NS}', 'a', '-', '-', '{key}', 'semantic', 'v {key}', 0, 'active', 1, "
        f"{[removed] if removed else []})"
        for key, removed in rows.items()
    )
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, pinned, status, version, reach_removed) VALUES {values}"
    )
    local = clickhouse_local.LocalCH(clickhouse_local.ddl("memory"), insert)

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.memory_embeddings FINAL" in sql and "JOIN" not in sql:
                return [
                    {"namespace": NS, "agent": "a", "user_id": "-", "session_id": "-"}
                    | {"memory_key": key, "dist": 0.01}
                    for key in rows
                ]
            return await local.query_all(sql, params)

    async def exact(*_: Any) -> str:
        return "exact"

    monkeypatch.setattr(cf, "_serving_method", exact)
    params = {"org": "o", "ns": NS, "mt": "semantic", "self_key": "me", "emb": [0.1, 0.2]}
    params |= {"max_dist": 0.3, "dim": 2}
    got = asyncio.run(cf.nearest_peer_rows(_CH(), params, write_scope=EVERYWHERE_KEY))
    assert sorted(r["memory_key"] for r in got) == ["plain", "standing"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_pinned_statements_leave_out_a_row_whose_removal_lapsed(
    monkeypatch: pytest.MonkeyPatch, writer: None
) -> None:
    """Fails when a pinned statement of the peer read, run on clickhouse-local as the server
    sends it, keeps a pinned row carrying an entry its writer holds that lapsed for other
    readers of the namespace: the writer's own pinned rows past its candidates
    (`_pinned_past`) or those outside its read scope (`_foreign_pinned_rows`)."""
    dim = 3072
    rows = [
        (user, key, removed)
        for user in ("me", "other")
        for key, removed in (("hidden", LAPSED), ("standing", STANDING), ("plain", ""))
    ]
    memory = ", ".join(
        f"('o', '{NS}', 'a', '{user}', '-', '{key}', 'semantic', 'v {key}', 1, 'active', 1, "
        f"{[removed] if removed else []})"
        for user, key, removed in rows
    )
    vectors = ", ".join(
        f"('o', '{NS}', 'a', '{user}', '-', '{key}', 'semantic', 'private', 'x', 'm', 1, "
        f"{dim}, arrayResize([1.0, 0.0], {dim}, 0), arrayWithConstant({dim}, 0), "
        f"{[removed] if removed else []})"
        for user, key, removed in rows
    )
    local = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        *clickhouse_local.EMBEDDINGS,
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, pinned, status, version, reach_removed) VALUES {memory}",
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding_model, version,"
        f" embedding_dim, embedding, memory_key_embedding, reach_removed) VALUES {vectors}",
    )

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.memory_embeddings FINAL" in sql and "JOIN" not in sql:
                # Stage A fills every place inside reach with the writer's keys whose rows
                # are gone, so its pinned rows past them are read.
                return [
                    {"namespace": NS, "agent": "a", "user_id": "me", "session_id": "-"}
                    | {"memory_key": f"gone{n}", "dist": 0.01}
                    for n in range(params["k"])
                ]
            return await local.query_all(sql, params)

    async def exact(*_: Any) -> str:
        return "exact"

    monkeypatch.setattr(cf, "_serving_method", exact)
    params = {"org": "o", "ns": NS, "mt": "semantic", "self_key": "write"}
    params |= {"emb": [1.0] + [0.0] * (dim - 1), "max_dist": 0.3, "dim": dim}
    mine = ReadFilters(scope="own_user", user_id="me", session_id=None)
    got = asyncio.run(
        cf._scoped_and_pinned_peers(_CH(), params, mine, write_scope=EVERYWHERE_KEY, pinned=True)
    )
    assert sorted((r["user_id"], r["memory_key"]) for r in got) == [
        ("me", "plain"),
        ("me", "standing"),
        ("other", "plain"),
        ("other", "standing"),
    ]


async def test_a_gap_revision_whose_removal_lapsed_joins_no_verdict(
    monkeypatch: pytest.MonkeyPatch, writer: None
) -> None:
    """Fails when a Postgres write's verdict, reached again over the revisions committed
    since its peers were read, takes a revision carrying an entry its writer holds that
    lapsed for other readers of the namespace, which the peer read leaves out."""
    gap = [
        {**_head(f"v {key}", 0, removed), "memory_key": key, "memory_id": key, "version": 3}
        for key, removed in (("hidden", LAPSED), ("shown", STANDING))
    ]
    for row in gap:
        pg_admission.remember(identity_key(row), 3, [1.0, 0.0])

    async def committed(*_a: Any) -> tuple[int, list[dict[str, Any]]]:
        return 7, gap

    async def measure(*args: Any, **_k: Any) -> list[list[float] | None]:
        return [[1.0, 0.0] for _ in args[3]]

    monkeypatch.setattr(pg_admission, "_gap", committed)
    monkeypatch.setattr(pg_admission, "_measure", measure)
    out = await pg_admission.absorb(
        captured={},
        moved={},
        org="test",
        namespace=NS,
        memory_type="semantic",
        memory_key="mine",
        embedding=[1.0, 0.0],
        max_distance=0.3,
        peers=[],
        user_id="-",
        write_scope=EVERYWHERE_KEY,
        deadline=1234.5,
        label=await pg_admission.peer_scope("test", NS, 0),
    )
    assert out is not None and [r["memory_key"] for r in out[1]] == ["shown"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_batch_entry_folds_into_no_keeper_whose_removal_lapsed(writer: None) -> None:
    """Fails when a `memory.bulk_set` entry folds into a keeper of its bytes carrying an
    entry its writer holds that lapsed for other readers of the namespace: the entry would
    be stored for none of them."""
    ch = _versions_ch(
        _version_row("user_task_hidden", VALUE, 1, session="s-a", removed=LAPSED),
        _version_row("user_task_standing", VALUE, 1, session="s-b", removed=STANDING),
    )
    from server.memory.app import bulk_set

    got = await bulk_set._bulk_identity_dupes(ch, _bulk_input())
    assert _keeper_keys(got) == ["user_task_standing"]
