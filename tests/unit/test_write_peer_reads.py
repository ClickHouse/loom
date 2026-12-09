"""Under `LOOM_MEMORY_BULK_PEER_READ=per_fact` the bulk write's and the value-update
linking's peer reads take the two-stage, codes-first shape: stage A ranks the
namespace's vectors with a bare distance ORDER BY + LIMIT, which the Quantized codec
answers from its codes, and stage B reads the candidates' rows by sort key; the
full-width join is only the fallback past `_PEER_MAX_K` candidates. A bulk call reads the
namespace policy and each type's threshold once, under either setting."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import conflicts, value_updates
from server.memory.app.namespace_types import TypeConfig
from server.settings import settings


@pytest.fixture(autouse=True)
def per_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_bulk_peer_read", "per_fact")


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        self.query_one_calls.append((sql, params or {}))
        return None


def _codes_first(sql: str) -> bool:
    """Stage A's shape: no join, the size guard that keeps the codes path, no full decode."""
    return "JOIN" not in sql and "embedding.size0" in sql and "length(embedding)" not in sql


@pytest.mark.asyncio
async def test_each_bulk_fact_reads_its_own_peers_codes_first(monkeypatch) -> None:
    from server.memory.app import bulk_set

    ch = StubCH()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")  # the batch's policy and threshold reads answer
    entries = [
        SimpleNamespace(memory_type="semantic", memory_key=f"k{i}", valid_at=None) for i in range(3)
    ]
    put = SimpleNamespace(
        org="o", namespace="ns", agent="a", user_id="-", run_id="-", valid_at=None
    )
    out = await bulk_set._bulk_conflict_verdicts(
        put,
        [{}, {}, {}],
        [(e, f"value {i}", None, None, None) for i, e in enumerate(entries)],
        [(i, None, None, None) for i in range(3)],
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
        floors={},
        ns_row=None,
    )
    assert set(out) == {0, 1, 2}  # every fact checked, none left unchecked by a failure
    peer_reads = [sql for sql, _ in ch.query_all_calls if "cosineDistance" in sql]
    assert len(peer_reads) == 3  # one stage A per fact; no candidate, no stage B
    assert all(_codes_first(sql) for sql in peer_reads)
    assert sorted(p["self_key"] for sql, p in ch.query_all_calls if "cosineDistance" in sql) == [
        "k0",
        "k1",
        "k2",
    ]


@pytest.mark.asyncio
async def test_value_update_peers_are_read_codes_first_then_by_key(monkeypatch) -> None:
    from datetime import datetime

    from server.memory import store as memory_repo

    writes: list[list[str]] = []

    async def fake_write(
        org: str, ids: list[str], update: Any, *, ch: Any = None, **_kw: Any
    ) -> int:
        writes.append(ids)
        _kw["on_written"]([{"memory_id": ids[0], "memory_key": "k"}])
        return len(ids)

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", fake_write)
    ch = StubCH()
    peer = {
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": "user_running_personal_best",
    }
    ch.query_all_returns = [
        [],  # k0: no candidate
        [{**peer, "dist": 0.18}],  # stage A for the second row
        [
            {
                **peer,
                "memory_id": "p1",
                "value": "User's personal best for 5k is 25 minutes",
                "pinned": 0,
                "run_id": "-",
                "valid_at": datetime(2023, 5, 23),
            }
        ],
    ]
    rows = [
        {
            "memory_id": "n0",
            "memory_key": "k0",
            "memory_type": "semantic",
            "value": "x",
            "valid_at": datetime(2023, 5, 30),
        },
        {
            "memory_id": "n1",
            "memory_key": "user_5k_personal_best_time",
            "memory_type": "semantic",
            "value": "User's personal best for 5k is 22 minutes",
            "valid_at": datetime(2023, 5, 30),
        },
    ]
    rep = await value_updates.link_value_updates(
        org="o",
        namespace="ns",
        rows=rows,
        embeddings_by_key={"k0": [0.1, 0.2], "user_5k_personal_best_time": [0.3, 0.4]},
        agent="a",
        ch=ch,
    )
    stage_a = [sql for sql, _ in ch.query_all_calls if "LIMIT {k:UInt32}" in sql]
    assert len(stage_a) == 2  # one per row
    assert all(_codes_first(sql) for sql in stage_a)
    stage_a_params = [p for sql, p in ch.query_all_calls if "LIMIT {k:UInt32}" in sql]
    assert all(p["max_dist"] == pytest.approx(0.25) for p in stage_a_params)
    assert rep.checked == 2 and len(rep.links) == 1 and writes == [["p1"]]


def _bulk(entries: int) -> tuple[Any, list[Any], list[Any], list[list[float]]]:
    """`_bulk_conflict_verdicts`' arguments for `entries` semantic facts."""
    put = SimpleNamespace(
        org="o", namespace="n", agent="bot", user_id="-", run_id="-", valid_at=None
    )
    metas = [
        (
            SimpleNamespace(memory_type="semantic", memory_key=f"k{i}", valid_at=None),
            "U lives in Lisbon",
            None,
            None,
            None,
        )
        for i in range(entries)
    ]
    return put, metas, [(i, None, None, None) for i in range(entries)], [[0.1, 0.2]] * entries


def _no_reads(monkeypatch: pytest.MonkeyPatch, policy: str) -> list[str]:
    """The namespace's write configuration without ClickHouse: `policy`, a 0.85 conflict
    threshold, no allow-list. Returns the policy reads it served."""
    reads: list[str] = []

    async def read_policy(org: str, namespace: str, **_: Any) -> str:
        reads.append(namespace)
        return policy

    async def threshold(*_a: Any, **_k: Any) -> float:
        return 0.85

    async def no_allowlist(*_a: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(conflicts, "namespace_conflict_policy", read_policy)
    monkeypatch.setattr(conflicts, "_resolve_threshold", threshold)
    monkeypatch.setattr(conflicts, "_resolve_duplicate_threshold", threshold)
    monkeypatch.setattr(conflicts, "_allowlisted_keys", no_allowlist)
    return reads


@pytest.mark.asyncio
async def test_a_bulk_type_threshold_that_cannot_be_read_is_read_by_each_fact(
    monkeypatch,
) -> None:
    """The batch reads each type's threshold once; when that read fails, every fact's
    check reads it again rather than going unchecked."""
    from server.memory.app import bulk_set

    ch = StubCH()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")
    calls: list[str] = []

    async def threshold(
        org: str, namespace: str, memory_type: str | None = None, **_: Any
    ) -> float:
        calls.append(namespace)
        if len(calls) == 1:
            raise RuntimeError("the batch's read fails")
        return 0.85

    monkeypatch.setattr(conflicts, "_resolve_threshold", threshold)
    put, metas, pending, vectors = _bulk(2)
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
    )
    assert set(out) == {0, 1}  # both checked
    assert len(calls) == 3  # the batch's failed read, then one per fact


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["batched", "per_fact"])
async def test_an_append_only_bulk_write_clears_every_entry_without_a_peer_read(
    monkeypatch, read: str
) -> None:
    """Under `append_only` every entry of a bulk write is its own row, even beside a live
    row with its text, which any other policy would merge into: the batch reads the policy
    once and no entry issues a peer statement, as for a single write."""
    from server.memory.app import bulk_set

    monkeypatch.setattr(settings, "memory_bulk_peer_read", read)
    ch = StubCH()
    same_text = {
        "memory_id": "p1",
        "memory_key": "earlier",
        "value": "U lives in Lisbon",
        "pinned": 0,
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "valid_at": None,
        "dist": 0.01,
    }
    # Every peer statement would find it, the batched one for each of its facts.
    ch.query_all_returns = [[{**same_text, "qidx": q} for q in range(3)]] * 20
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    reads = _no_reads(monkeypatch, "append_only")
    put, metas, pending, vectors = _bulk(3)
    row = {"default_conflict_policy": "append_only"}
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 3, metas, pending, vectors, floors={}, ns_row=row
    )
    assert [out[i].verdict for i in range(3)] == ["clear"] * 3
    assert reads == []  # the call's one namespace row decides it for every fact
    assert not [sql for sql, _ in ch.query_all_calls if "cosineDistance" in sql]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["batched", "per_fact"])
async def test_a_bulk_write_naming_its_user_reads_and_judges_that_users_rows(
    monkeypatch, read: str
) -> None:
    """A namespace-wide token writes Bob's facts beside Alice's row with the same text:
    the peer statements read Bob's rows, and Alice's row is no peer of Bob's entries."""
    from server.memory.app import bulk_set

    monkeypatch.setattr(settings, "memory_bulk_peer_read", read)
    ch = StubCH()
    alices = {
        "memory_id": "p1",
        "memory_key": "earlier",
        "value": "U lives in Lisbon",
        "pinned": 0,
        "agent": "bot",
        "user_id": "alice",
        "session_id": "-",
        "run_id": "-",
        "valid_at": None,
        "dist": 0.01,
    }
    ch.query_all_returns = [[{**alices, "qidx": q} for q in range(2)]] * 20
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")
    put, metas, pending, vectors = _bulk(2)
    put.user_id = "bob"
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
    )
    assert [out[i].verdict for i in range(2)] == ["clear", "clear"]
    # The nearest-peer statements read Bob's rows; any other carries no user filter.
    users = {p.get("scope_uid") for sql, p in ch.query_all_calls if "cosineDistance" in sql}
    assert "bob" in users and users <= {"bob", None}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["batched", "per_fact"])
async def test_a_bulk_write_naming_its_user_writes_a_restatement_of_another_users_pin(
    monkeypatch, read: str
) -> None:
    """Batched and per fact, Bob's restatement of Alice's pinned value contradicts
    nothing and is written (the fake serves Alice's row to every statement)."""
    from server.memory.app import bulk_set

    monkeypatch.setattr(settings, "memory_bulk_peer_read", read)
    ch = StubCH()
    pinned = {
        "memory_id": "p1",
        "memory_key": "earlier",
        "value": "U lives in Lisbon",
        "pinned": 1,
        "agent": "bot",
        "user_id": "alice",
        "session_id": "-",
        "run_id": "-",
        "valid_at": None,
        "dist": 0.01,
    }
    ch.query_all_returns = [[{**pinned, "qidx": q} for q in range(2)]] * 20
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")
    put, metas, pending, vectors = _bulk(2)
    put.user_id = "bob"
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
    )
    assert [out[i].verdict for i in range(2)] == ["clear", "clear"]


@pytest.mark.parametrize("read", ["batched", "per_fact"])
def test_a_narrowed_bulk_writer_is_refused_by_another_users_pinned_peer(
    monkeypatch, read: str
) -> None:
    """A writer bound to user U writes in bulk next to V's pinned row: the entry is
    rejected and V's row named as the blocker, never as a peer."""
    from server.memory.app import bulk_set
    from tests.unit.test_write_scope import _pinned, _PinnedV, _run_as

    monkeypatch.setattr(settings, "memory_bulk_peer_read", read)
    ch = _PinnedV()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")
    put, metas, pending, vectors = _bulk(2)
    out = _run_as(
        _pinned("U"),
        lambda: bulk_set._bulk_conflict_verdicts(
            put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
        ),
    )
    for i in (0, 1):
        assert out[i].verdict == "rejected" and out[i].pinned_blocker_id == "v1"
        assert all(p.memory_id != "v1" for p in out[i].peers)


@pytest.mark.asyncio
async def test_a_batched_bulk_call_reads_its_configuration_once_and_peers_per_batch(
    monkeypatch,
) -> None:
    """The default read: the call reads the policy and the type's threshold once, the
    facts' peers in one batched statement, and no fact reads either again."""
    from server.memory.app import bulk_set

    monkeypatch.setattr(settings, "memory_bulk_peer_read", "batched")
    ch = StubCH()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    # The threshold resolves for real, from the call's row and the type read below.
    resolve_threshold = conflicts._resolve_threshold
    reads = _no_reads(monkeypatch, "auto_reinforce")
    monkeypatch.setattr(conflicts, "_resolve_threshold", resolve_threshold)
    types: list[str] = []

    async def type_config(org: str, namespace: str, memory_type: str) -> TypeConfig:
        types.append(memory_type)
        return TypeConfig(retention_days=0, dedup_threshold=None, hot_quota=0, conflict_policy="")

    monkeypatch.setattr("server.memory.app.namespace_types.get_type_config", type_config)
    put, metas, pending, vectors = _bulk(3)
    row = {
        "default_conflict_policy": "auto_reinforce",
        "conflict_threshold": 0.85,
        "duplicate_threshold": 0.95,
    }
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 3, metas, pending, vectors, floors={}, ns_row=row
    )
    assert set(out) == {0, 1, 2}
    # The namespace row the call read once serves the policy; the type is read once.
    assert reads == [] and types == ["semantic"]
    peer_reads = [sql for sql, _ in ch.query_all_calls if "cosineDistance" in sql]
    assert len(peer_reads) == 1 and "qidx" in peer_reads[0]  # one batched join for three


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["batched", "per_fact"])
async def test_a_policy_the_batch_cannot_read_is_read_by_each_fact(monkeypatch, read: str) -> None:
    """When the bulk call's one read of the namespace row fails (`ns_row=None`), every
    fact's check reads the policy itself, so an append_only namespace still keeps every
    entry."""
    from server.memory.app import bulk_set

    ch = StubCH()
    monkeypatch.setattr(conflicts, "get_client", lambda: ch)
    _no_reads(monkeypatch, "auto_reinforce")
    reads: list[str] = []

    async def read_policy(org: str, namespace: str, **_: Any) -> str:
        reads.append(namespace)
        return "append_only"

    monkeypatch.setattr(conflicts, "namespace_conflict_policy", read_policy)
    monkeypatch.setattr(settings, "memory_bulk_peer_read", read)
    put, metas, pending, vectors = _bulk(2)
    out = await bulk_set._bulk_conflict_verdicts(
        put, [{}] * 2, metas, pending, vectors, floors={}, ns_row=None
    )
    assert [out[i].verdict for i in (0, 1)] == ["clear", "clear"]
    assert len(reads) == 2  # one per fact
    # The batched read still runs with the policy unknown; no fact reads its own peers.
    peer_reads = [sql for sql, _ in ch.query_all_calls if "cosineDistance" in sql]
    assert len(peer_reads) == (1 if read == "batched" else 0)


@pytest.mark.asyncio
async def test_the_postgres_gap_reach_resolves_from_the_calls_namespace_row(monkeypatch) -> None:
    """A type the verdicts left unresolved is resolved for the gap check from the row the
    call read (`_BulkWriteState.namespace_row`), with no second read of it."""
    from server.memory.app import bulk_set
    from server.memory.app.bulk_rows import _BulkWriteState

    async def no_read(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("the namespace row was read again")

    async def type_config(org: str, namespace: str, memory_type: str) -> TypeConfig:
        return TypeConfig(retention_days=0, dedup_threshold=None, hot_quota=0, conflict_policy="")

    monkeypatch.setattr("server.memory.store.conflicts.namespace_write_row", no_read)
    monkeypatch.setattr("server.memory.app.namespace_types.get_type_config", type_config)
    state = _BulkWriteState(namespace_row={"conflict_threshold": 0.7})
    row = {"org": "o", "namespace": "n", "memory_type": "semantic", "memory_key": "k"}
    state.embedding_rows = [{**row, "embedding": [0.1, 0.2]}]
    ((mt, key, _vector, reach),) = await bulk_set._reach_of(state)
    assert (mt, key) == ("semantic", "k")
    assert state.floors["semantic"] == (0.7, reach)
