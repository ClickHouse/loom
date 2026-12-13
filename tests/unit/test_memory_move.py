"""`memory.move` renames a key and leaves the old key readable.

The destination is written through the real `memory.set` path (stubbed here,
its input asserted); the SOURCE row gains a version with `status='duplicate'`
and `duplicate_of` = the destination's memory_id, every other column carried
forward; the search mirror is re-emitted with the same status; the source's
chunks are tombstoned. After the move `memory.get(from_key)` answers the old
value with `canonical_key == to_key`, `follow: true` serves the new row with
`resolved_from == from_key`, list hides the old row by default and history
reads the append-only mirror the redirect version lands in. CH-free.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.app.handlers as mem_handlers
import server.memory.app.move as mv
from server.core.errors import LoomServerError
from server.core.hashing import served_content_sha256, sha256_value, sha256_value_json
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput, MemorySetOutput
from server.memory.api.models_move import MemoryMoveInput
from server.memory.app import conflicts as cf
from server.memory.app import set_commit
from server.memory.app import write as write_mod
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import (
    EMBEDDING_PERSISTED_COLS,
    MEMORY_PERSISTED_COLS,
    MemoryRow,
)
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS
from server.operations.toolsets import _MCP_ATOMIC_OPS, _MCP_CODING_OPS, _MCP_CORE_OPS, op_toolsets

_NOW = datetime(2026, 9, 18, 9, 0, 0)
_FROM = "alert_3f9c1a2b"
_TO = "replica_lag_after_merge_storm"
_SRC_ID = "11111111-1111-1111-1111-111111111111"
_DEST_ID = "22222222-2222-2222-2222-222222222222"
_THIRD_ID = "33333333-3333-3333-3333-333333333333"
_OLD_VALUE = {"alert": "ReplicaLag", "host": "ch-3", "minutes": 42}
_NEW_VALUE = "Replica lag follows a merge storm on the shared tier; lower the merge pool."


def _source(**over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": _SRC_ID,
        "org": "test",
        "namespace": "ops-alerts",
        "agent": "sre",
        "user_id": "-",
        "session_id": "-",
        "memory_key": _FROM,
        "memory_type": "semantic",
        "value": _OLD_VALUE,
        "confidence": 0.9,
        "version": 100,
        "pinned": False,
        "created_at": _NOW - timedelta(days=3),
        "updated_at": _NOW - timedelta(days=1),
        "expires_at": None,
        "valid_at": datetime(2026, 9, 15),
        "run_id": "run-7",
        "source_trace": "observed://alertmanager",
        "tags": ["alert", "replica"],
        "entities": ["ch-3"],
        "temporal_anchor": datetime(2026, 9, 15, 8),
        "temporal_confidence": 0.7,
        "reinforcement_count": 3,
        "last_reinforced_at": _NOW - timedelta(days=1),
        "source_resource_id": "res-1",
        "actor": "process:sre-bot",
        "source_class": "observed",
        "sensitivity": "low",
        "files": ["deploy/ch.yaml"],
        "concepts": ["merge_storm"],
        "verified_by": "human:owner",
        "verified_at": _NOW - timedelta(days=2),
        "verified_sha256": "abc",
        "grounding": "cited",
        "evidence": "row 1000",
        "on_expire": "demote",
        "expire_reason": "seasonal",
        "char_limit": 4000,
    }
    base.update(over)
    return MemoryRow(**base)


_MIRROR_ROW: dict[str, Any] = {
    **EMBEDDING_PERSISTED_COLS,
    "org": "test",
    "namespace": "ops-alerts",
    "agent": "sre",
    "user_id": "-",
    "session_id": "-",
    "memory_key": _FROM,
    "content_excerpt": "ReplicaLag ch-3 42 (#alert_3f9c1a2b)",
    "content_sha256": sha256_value(_OLD_VALUE),
    "embedding_model": "fake-test",
    "embedding_dim": 3,
    "embedding": [0.1, 0.2, 0.3],
    "created_at": _NOW - timedelta(days=3),
    "last_reinforced_at": _NOW - timedelta(days=1),
    "version": 100,
    "tags": ["alert", "replica"],
    "entities": ["ch-3"],
    "status": "active",
    "confidence": 0.9,
    "source_resource_id": "res-1",
    "source_class": "observed",
    "verified": 1,
    "files": ["deploy/ch.yaml"],
    "concepts": ["merge_storm"],
}
_OTHER_AGENT_MIRROR = {**_MIRROR_ROW, "agent": "other-agent"}

_CHUNK_ROW: dict[str, Any] = {
    "agent": "sre",
    "session_id": f"memory.set:{_FROM}",
    "run_id": "-",
    "chunk_index": 0,
    "content_sha256": "c" * 64,
    "content": "Replica lag …",
    "embedding": [0.1, 0.1, 0.1],
    "embedding_model": "fake-test",
    "embedding_dim": 3,
    "parent_memory_key": _FROM,
    "line_start": 1,
    "line_end": 4,
}


class _CH:
    """Records inserts; `query_all` answers routed by a SQL needle."""

    def __init__(self, routes: list[tuple[str, list[dict[str, Any]]]] | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.query_all_sqls: list[str] = []
        self.routes = routes or []
        self.fail_inserts_into: tuple[str, ...] = ()
        self.memory_heads: dict[Any, Any] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if table in self.fail_inserts_into:
            raise RuntimeError(f"insert into {table} unavailable")
        self.inserts.append((table, [dict(r) for r in rows], settings or {}))
        if table == "loom.memory":
            from server.memory.store.rows import identity_key

            self.memory_heads.update({identity_key(row): row for row in rows})

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.query_all_sqls.append(sql)
        if "FROM loom.memory FINAL" in sql and "PREWHERE (org, namespace" in sql:
            return [self.memory_heads[key] for key in params["keys"] if key in self.memory_heads]
        for needle, result in self.routes:
            if needle in sql:
                return [dict(r) for r in result]
        return []

    async def execute(self, *_: Any, **__: Any) -> None:
        return None

    def rows_for(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rows, _ in self.inserts if t == table for r in rows]


def _ch_with_mirror_and_chunks() -> _CH:
    return _CH(
        routes=[
            ("FROM loom.memory_embeddings FINAL", [_MIRROR_ROW, _OTHER_AGENT_MIRROR]),
            ("FROM loom.memory_chunks FINAL", [_CHUNK_ROW]),
        ]
    )


class _Harness:
    """The move's collaborators: the source read, memory.set and memory.delete
    stubbed and recorded, a fake ClickHouse under the redirect write."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        source: MemoryRow | None,
        ch: _CH | None = None,
        set_out: MemorySetOutput | None = None,
    ) -> None:
        self.ch = ch or _ch_with_mirror_and_chunks()
        if source is not None:
            from server.memory.store.rows import identity_key

            self.ch.memory_heads[identity_key(source)] = source.model_dump()
        self.set_inputs: list[Any] = []
        self.delete_inputs: list[Any] = []
        self.get_by_key_calls: list[tuple[memory_repo.Identity, str]] = []
        self.set_out = set_out or MemorySetOutput(
            version=777,
            memory_id=_DEST_ID,
            content_sha256="d" * 64,
            memory_key=_TO,
            advisories=["base64-encoded"],
        )
        by_key: dict[str, MemoryRow | None] = {_FROM: source}

        async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
            self.get_by_key_calls.append((identity, key))
            return by_key.get(key)

        async def _set(inp: Any) -> MemorySetOutput:
            self.set_inputs.append(inp)
            return self.set_out

        async def _delete(inp: Any) -> Any:
            self.delete_inputs.append(inp)
            return object()

        self.by_key = by_key
        monkeypatch.setattr(memory_repo, "get_by_key", _get_by_key)
        monkeypatch.setattr(write_mod, "handle_memory_set", _set)
        monkeypatch.setattr(
            "server.memory.app.write.handle_memory_set", write_mod.handle_memory_set
        )
        monkeypatch.setattr(mv, "_tombstone_source", _delete)
        monkeypatch.setattr(mv, "get_client", lambda: self.ch)


def _inp(**kw: Any) -> MemoryMoveInput:
    base: dict[str, Any] = {
        "org": "test",
        "namespace": "ops-alerts",
        "agent": "sre",
        "from_key": _FROM,
        "to_key": _TO,
    }
    base.update(kw)
    return MemoryMoveInput(**base)


def _move(inp: MemoryMoveInput) -> Any:
    return asyncio.run(mv.handle_memory_move(inp))


def _refusal(inp: MemoryMoveInput) -> HTTPException:
    with pytest.raises(HTTPException) as ei:
        _move(inp)
    return ei.value


def _redirect_row(ch: _CH) -> dict[str, Any]:
    rows = ch.rows_for("loom.memory")
    assert len(rows) == 1, rows
    return rows[0]


# ---------------------------------------------------------------- the move


def test_plain_move_writes_the_destination_through_memory_set_with_the_sources_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    out = _move(_inp())

    assert len(h.set_inputs) == 1
    s = h.set_inputs[0]
    assert (s.memory_key, s.value, s.memory_type) == (_TO, _OLD_VALUE, "semantic")
    assert (s.tags, s.entities, s.confidence) == (["alert", "replica"], ["ch-3"], 0.9)
    assert (s.valid_at, s.source_resource_id) == (datetime(2026, 9, 15), "res-1")
    assert s.source_trace == "observed://alertmanager"
    # the rename stays with the row's writer
    assert (s.org, s.namespace, s.agent, s.user_id, s.session_id) == (
        "test",
        "ops-alerts",
        "sre",
        "-",
        "-",
    )
    # `observed` is server-decided: not declared, so memory.set stamps it
    assert s.source_class is None
    assert s.classify is False and s.dry_run is False

    assert out.from_key == _FROM and out.to_key == _TO
    assert out.redirected is True and out.dry_run is False
    assert (out.memory_id, out.version, out.content_sha256) == (_DEST_ID, 777, "d" * 64)
    assert out.advisories == ["base64-encoded"]  # memory.set's, passed through

    red = _redirect_row(h.ch)
    assert red["status"] == "duplicate" and red["duplicate_of"] == _DEST_ID
    assert red["memory_key"] == _FROM and red["memory_id"] == _SRC_ID
    assert red["version"] > 100
    assert json.loads(red["value"]) == _OLD_VALUE  # the source's value is never rewritten


def test_a_declarable_source_class_is_carried_to_the_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source(source_class="imported"))
    _move(_inp())
    assert h.set_inputs[0].source_class == "imported"


def test_a_row_an_older_build_restored_with_the_delete_marker_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An older build's restore of a memory.delete_version tombstone kept its marker on the
    # live row; memory.set refuses that trace, so the move's row drops it.
    h = _Harness(monkeypatch, source=_source(source_trace="memory.delete_version:42"))
    _move(_inp())
    assert h.set_inputs[0].source_trace == ""


def test_value_and_shape_overrides_reach_the_new_row_and_the_redirect_still_points_at_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    out = _move(
        _inp(
            value=_NEW_VALUE,
            memory_type="episodic",
            tags=["claim"],
            entities=["shared-tier"],
            valid_at=datetime(2026, 9, 18),
            source_resource_id="res-2",
        )
    )
    s = h.set_inputs[0]
    assert s.value == _NEW_VALUE and s.memory_type == "episodic"
    assert s.tags == ["claim"] and s.entities == ["shared-tier"]
    assert s.valid_at == datetime(2026, 9, 18) and s.source_resource_id == "res-2"
    assert out.memory_type == "episodic"

    red = _redirect_row(h.ch)
    assert red["status"] == "duplicate" and red["duplicate_of"] == _DEST_ID
    assert json.loads(red["value"]) == _OLD_VALUE  # the old shape stays under the old key
    assert red["memory_type"] == "semantic" and red["tags"] == ["alert", "replica"]


def test_keep_redirect_false_takes_the_delete_path_and_writes_no_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    out = _move(_inp(keep_redirect=False))
    assert len(h.set_inputs) == 1 and h.set_inputs[0].memory_key == _TO
    assert len(h.delete_inputs) == 1
    d = h.delete_inputs[0]
    assert (d.memory_key, d.agent, d.user_id, d.session_id) == (_FROM, "sre", "-", "-")
    assert out.redirected is False and out.memory_id == _DEST_ID
    assert h.ch.inserts == []  # Internal retirement (stubbed) owns the source's rows.


# ------------------------------------------- the destination write and its peers


async def _merge_answer(monkeypatch: pytest.MonkeyPatch, inp: Any, into: MemoryRow) -> Any:
    """What `memory.set` answers when its check merges the write into `into`: the real
    `_set_merge`, with the read of the row and its reinforcement stubbed."""

    async def _get_by_id(*_: Any, **__: Any) -> MemoryRow:
        return into

    async def _reinforce(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_id", _get_by_id)
    monkeypatch.setattr(cf, "auto_reinforce_peer", _reinforce)
    monkeypatch.setattr(set_commit, "record_drop", lambda *_, **__: None)
    w = SimpleNamespace(input=inp, retyped_from="", version=778, new_sha="n" * 64)
    verdict = SimpleNamespace(existing_memory_id=str(into.memory_id), merge_scope="")
    return await set_commit._set_merge(w, None, None, verdict, [])


def _merging_into(monkeypatch: pytest.MonkeyPatch, h: _Harness, into: MemoryRow) -> None:
    """The destination write merges into `into` and writes nothing."""

    async def _set(inp: Any) -> Any:
        h.set_inputs.append(inp)
        return await _merge_answer(monkeypatch, inp, into)

    monkeypatch.setattr(write_mod, "handle_memory_set", _set)


class _PeersCH(_CH):
    """The peer statements over the source row alone, as ClickHouse answers them: a
    vector is left out when the statement excludes its key."""

    def __init__(self, source: MemoryRow) -> None:
        super().__init__()
        self.source = source
        self.peer_statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        peer = {k: getattr(self.source, k) for k in ("agent", "user_id", "session_id")}
        peer["memory_key"] = self.source.memory_key
        if "cosineDistance" in sql:
            self.peer_statements.append((sql, dict(params)))
            excluded = {params["self_key"]}
            if "{renamed_key:String}" in sql:
                excluded.add(params["renamed_key"])
            return [] if self.source.memory_key in excluded else [{**peer, "dist": 0.0}]
        if "{ids:Array(Tuple" in sql:
            row = {
                **peer,
                "memory_id": self.source.memory_id,
                "value": json.dumps(self.source.value),
                "pinned": False,
                "run_id": "-",
                "valid_at": None,
                "scope_tags": [],
            }
            return [row] if tuple(peer.values()) in [tuple(i) for i in params["ids"]] else []
        return await super().query_all(sql, params)


def _checked_destination_write(
    monkeypatch: pytest.MonkeyPatch, h: _Harness, source: MemoryRow, events: list[str]
) -> _PeersCH:
    """The destination write runs the real duplicate check over a namespace that holds
    the source row: merged, it answers as `memory.set` does and writes nothing."""
    peers = _PeersCH(source)
    monkeypatch.setattr(cf, "get_client", lambda: peers)

    async def _set(inp: Any) -> Any:
        h.set_inputs.append(inp)
        verdict = await cf.check_on_commit(
            write_scope=EVERYWHERE_KEY,
            org=inp.org,
            namespace=inp.namespace,
            agent=inp.agent,
            memory_type=inp.memory_type,
            memory_key=inp.memory_key,
            new_value=json.dumps(inp.value),
            new_embedding=[1.0, 0.0],
            new_user_id=inp.user_id,
            resolved_threshold=0.9,
            resolved_duplicate_threshold=0.97,
            resolved_policy=cf.DEFAULT_CONFLICT_POLICY,
            allowlisted_keys={},
        )
        if verdict.verdict == "merge":
            return await _merge_answer(monkeypatch, inp, source)
        events.append("destination written")
        return h.set_out

    monkeypatch.setattr(write_mod, "handle_memory_set", _set)
    return peers


def test_a_plain_move_is_not_merged_into_the_row_it_renames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move that keeps the value restates the source. Judged against the source, the
    destination write merges into it, writes nothing and answers the source's id, and
    the source is then retired into itself."""
    source = _source()
    h = _Harness(monkeypatch, source=source)
    events: list[str] = []
    peers = _checked_destination_write(monkeypatch, h, source, events)

    out = _move(_inp())

    assert events == ["destination written"]
    assert out.memory_id == _DEST_ID and out.redirected is True
    red = _redirect_row(h.ch)
    assert (red["memory_id"], red["status"], red["duplicate_of"]) == (
        _SRC_ID,
        "duplicate",
        _DEST_ID,
    )
    # The exclusion is the statement's own: the renamed key beside the write's key.
    (sql, params), *_ = peers.peer_statements
    assert "memory_key != {self_key:String}" in sql
    assert "memory_key != {renamed_key:String}" in sql
    assert (params["self_key"], params["renamed_key"]) == (_TO, _FROM)


def test_without_a_redirect_the_new_row_is_written_before_the_source_is_tombstoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source()
    h = _Harness(monkeypatch, source=source)
    events: list[str] = []
    _checked_destination_write(monkeypatch, h, source, events)

    async def _tombstone(row: MemoryRow) -> None:
        events.append(f"tombstoned {row.memory_key}")

    monkeypatch.setattr(mv, "_tombstone_source", _tombstone)
    out = _move(_inp(keep_redirect=False))

    assert events == ["destination written", f"tombstoned {_FROM}"]
    assert out.memory_id == _DEST_ID and out.redirected is False


def test_only_a_moves_destination_write_excludes_a_second_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a move the same write is a restatement of the row: it merges."""
    source = _source()
    h = _Harness(monkeypatch, source=source)
    peers = _checked_destination_write(monkeypatch, h, source, [])
    out = asyncio.run(write_mod.handle_memory_set(mv._destination_input(_inp(), source)))
    assert (out.conflict_verdict, out.memory_id, out.noop) == ("merge", _SRC_ID, True)
    (sql, params), *_ = peers.peer_statements
    assert "renamed_key" not in sql and "renamed_key" not in params


@pytest.mark.parametrize("keep_redirect", [True, False])
def test_a_destination_write_that_answers_the_source_itself_fails_before_the_source_is_touched(
    monkeypatch: pytest.MonkeyPatch, keep_redirect: bool
) -> None:
    """Whatever path merges the write into the source, the source is never redirected to
    itself (hidden from every read) or tombstoned for a row that was not written."""
    source = _source()
    h = _Harness(monkeypatch, source=source)
    _merging_into(monkeypatch, h, source)

    with pytest.raises(LoomServerError) as ei:
        _move(_inp(keep_redirect=keep_redirect))

    assert ei.value.status_code == 500 and ei.value.code == "INTERNAL_ERROR"
    assert _FROM in ei.value.message and _TO in ei.value.message
    assert len(h.set_inputs) == 1
    assert h.ch.inserts == [] and h.delete_inputs == []


def test_a_destination_write_merged_into_a_third_row_redirects_the_source_to_that_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The value is already stored under another key: nothing is written, the merge
    names that row and the old key redirects to it."""
    h = _Harness(monkeypatch, source=_source())
    third = _source(memory_id=_THIRD_ID, memory_key="replica_lag_runbook", value=_NEW_VALUE)
    _merging_into(monkeypatch, h, third)

    out = _move(_inp(value=_NEW_VALUE))

    assert (out.memory_id, out.version, out.redirected) == (_THIRD_ID, 778, True)
    assert out.content_sha256 == served_content_sha256(_NEW_VALUE)
    assert _redirect_row(h.ch)["duplicate_of"] == _THIRD_ID
    assert [k for _, k in h.get_by_key_calls] == [_FROM]


def test_a_merge_that_names_no_row_redirects_to_the_live_row_under_the_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A merge into a row outside the caller's read scope names no id. The source is
    redirected to the live row under the new key, or the move is refused untouched."""
    h = _Harness(monkeypatch, source=_source())
    third = _source(memory_id=_THIRD_ID, memory_key="replica_lag_runbook", user_id="someone")
    _merging_into(monkeypatch, h, third)
    own_user = ReadFilters(scope="own_user", user_id="another", session_id=None)
    monkeypatch.setattr(set_commit, "request_scope", lambda: own_user)

    e = _refusal(_inp())
    assert e.status_code == 409 and e.detail["code"] == "DESTINATION_NOT_WRITTEN"
    assert h.ch.inserts == []

    h.by_key[_TO] = _source(memory_id=_DEST_ID, memory_key=_TO, value=_NEW_VALUE)
    out = _move(_inp())
    assert out.memory_id == _DEST_ID
    assert _redirect_row(h.ch)["duplicate_of"] == _DEST_ID
    assert [k for _, k in h.get_by_key_calls] == [_FROM, _TO, _FROM, _TO]


# ------------------------------------------------------------- the refusals


def test_missing_or_tombstoned_source_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, source=None)
    e = _refusal(_inp())
    assert e.status_code == 404 and e.detail["code"] == "NOT_FOUND"
    assert h.set_inputs == [] and h.ch.inserts == []

    h = _Harness(monkeypatch, source=_source(tombstoned_at=_NOW))
    e = _refusal(_inp())
    assert e.status_code == 404 and h.set_inputs == []


def test_same_key_is_400_before_any_read(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, source=_source())
    e = _refusal(_inp(to_key=_FROM))
    assert e.status_code == 400 and e.detail["code"] == "SAME_KEY"
    assert h.get_by_key_calls == [] and h.set_inputs == []


def test_an_already_redirected_source_is_409_naming_its_canonical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source(status="duplicate", duplicate_of=_DEST_ID))
    e = _refusal(_inp())
    assert e.status_code == 409 and e.detail["code"] == "ALREADY_REDIRECTED"
    assert e.detail["duplicate_of"] == _DEST_ID
    assert h.set_inputs == [] and h.ch.inserts == []


def test_hash_precondition_is_409_on_mismatch_and_passes_on_the_current_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    e = _refusal(_inp(if_match_sha256="0" * 64))
    assert e.status_code == 409 and e.detail["code"] == "PRECONDITION_FAILED"
    assert e.detail["current_sha256"] == sha256_value_json(json.dumps(_OLD_VALUE))
    assert h.set_inputs == []

    out = _move(_inp(if_match_sha256=sha256_value_json(json.dumps(_OLD_VALUE))))
    assert out.redirected is True and len(h.set_inputs) == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_stale_hash_over_a_high_source_is_refused_without_its_hash(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    # A refusal leaves no audit row: the hash of a `high` row comes from a read by key.
    source = _source(sensitivity="high")
    h = _Harness(monkeypatch, source=source)
    e = _refusal(_inp(if_match_sha256="0" * 64, dry_run=dry_run))
    assert e.status_code == 409 and e.detail["code"] == "PRECONDITION_FAILED"
    assert e.detail["current_sha256"] == ""
    assert served_content_sha256(source.value) not in e.detail["message"]
    assert h.set_inputs == [] and h.delete_inputs == [] and h.ch.inserts == []


def test_a_read_only_lock_refuses_the_move_and_a_no_delete_lock_permits_a_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source(lock_mode="read_only", locked_by="human:owner"))
    e = _refusal(_inp())
    assert e.status_code == 423 and h.set_inputs == []

    h = _Harness(monkeypatch, source=_source(lock_mode="no_delete", locked_by="human:owner"))
    assert _move(_inp()).redirected is True
    e = _refusal(_inp(keep_redirect=False))
    assert e.status_code == 423 and h.delete_inputs == []


# ---------------------------------------------------------------- dry run


def test_dry_run_writes_nothing_and_previews_the_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    long_value = "x" * 900
    out = _move(_inp(dry_run=True, value=long_value, memory_type="episodic"))
    assert out.dry_run is True and out.redirected is False
    assert (out.memory_id, out.version, out.content_sha256) == ("", 0, "")
    assert out.memory_type == "episodic" and out.value_preview == "x" * 200
    assert h.set_inputs == [] and h.delete_inputs == [] and h.ch.inserts == []

    out = _move(_inp(dry_run=True))
    assert out.value_preview == json.dumps(_OLD_VALUE)[:200]


def test_a_dry_run_never_previews_a_high_value(monkeypatch: pytest.MonkeyPatch) -> None:
    # A high value is readable by key only, through an audited read.
    _Harness(monkeypatch, source=_source(sensitivity="high"))
    out = _move(_inp(dry_run=True))
    assert out.dry_run is True and out.value_preview == "" and out.sensitivity == "high"


# ------------------------------------------------ every column carried forward


def test_redirect_version_carries_every_memory_column_of_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source()
    h = _Harness(monkeypatch, source=source)
    _move(_inp())
    red = _redirect_row(h.ch)
    assert set(red) == set(MEMORY_PERSISTED_COLS)
    expected = memory_repo.build_memory_version_row(source)
    changed = {"version", "status", "duplicate_of", "updated_at"}
    for col in MEMORY_PERSISTED_COLS:
        if col in changed:
            continue
        assert red[col] == expected[col], col
    assert red["status"] == "duplicate" and red["duplicate_of"] == _DEST_ID
    assert red["updated_at"] > source.updated_at
    # the typed write: committed, not async
    table, _, settings = h.ch.inserts[0]
    assert table == "loom.memory" and settings.get("async_insert") == 0


def test_mirror_rows_of_the_source_identity_are_restamped_duplicate_with_every_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, source=_source())
    _move(_inp())
    emb = h.ch.rows_for("loom.memory_embeddings")
    assert len(emb) == 1, emb  # the other agent's row under the same key is not touched
    row = emb[0]
    assert set(row) >= set(EMBEDDING_PERSISTED_COLS)
    assert row["status"] == "duplicate" and row["agent"] == "sre"
    assert row["version"] > _MIRROR_ROW["version"]
    for col in EMBEDDING_PERSISTED_COLS:
        if col in ("status", "version", "content_excerpt_lemma"):
            continue
        assert row[col] == _MIRROR_ROW[col], col
    assert any("FROM loom.memory_embeddings FINAL" in s for s in h.ch.query_all_sqls)


def test_source_chunks_are_tombstoned(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, source=_source())
    _move(_inp())
    chunks = h.ch.rows_for("loom.memory_chunks")
    assert len(chunks) == 1
    c = chunks[0]
    assert c["parent_memory_key"] == _FROM and c["tombstoned_at"] is not None
    assert c["session_id"] == f"memory.set:{_FROM}" and c["chunk_index"] == 0


def test_mirror_and_chunk_failures_leave_the_redirect_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch_with_mirror_and_chunks()
    ch.fail_inserts_into = ("loom.memory_embeddings", "loom.memory_chunks")
    h = _Harness(monkeypatch, source=_source(), ch=ch)
    out = _move(_inp())
    assert out.redirected is True
    assert _redirect_row(h.ch)["status"] == "duplicate"


# ------------------------------------------- what the readers do afterwards


def _redirected_source_row(monkeypatch: pytest.MonkeyPatch) -> MemoryRow:
    """The source row as `memory.get` reads it after the move: built from the
    redirect version the handler inserted."""
    h = _Harness(monkeypatch, source=_source())
    _move(_inp())
    red = _redirect_row(h.ch)
    return MemoryRow.from_snapshot(red, value=_OLD_VALUE, pinned=bool(red["pinned"]))


def _destination_row() -> MemoryRow:
    return _source(memory_id=_DEST_ID, memory_key=_TO, value=_NEW_VALUE, version=777)


def _wire_readers(monkeypatch: pytest.MonkeyPatch, redirect: MemoryRow) -> None:
    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return redirect if key == _FROM else None

    async def _get_by_id(memory_id: str, **_: Any) -> MemoryRow | None:
        return _destination_row() if memory_id == _DEST_ID else None

    async def _canonical_keys_for(org: str, ns: str, ids: list[str]) -> dict[str, str]:
        return {_DEST_ID: _TO} if _DEST_ID in ids else {}

    monkeypatch.setattr(memory_repo, "get_by_key", _get_by_key)
    monkeypatch.setattr(memory_repo, "get_by_id", _get_by_id)
    monkeypatch.setattr(
        "server.memory.app.served_duplicates.canonical_keys_for", _canonical_keys_for
    )


def test_memory_get_on_the_old_key_answers_the_old_value_with_canonical_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = _redirected_source_row(monkeypatch)
    _wire_readers(monkeypatch, redirect)
    out = asyncio.run(
        mem_handlers._handle_memory_get(
            MemoryGetInput(org="test", namespace="ops-alerts", agent="sre", memory_key=_FROM)
        )
    )
    assert out.found is True and out.value == _OLD_VALUE
    assert out.status == "duplicate" and out.canonical_key == _TO
    assert out.resolved_from is None and out.memory_id == _SRC_ID


def test_memory_get_follow_serves_the_new_row_with_resolved_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redirect = _redirected_source_row(monkeypatch)
    _wire_readers(monkeypatch, redirect)
    out = asyncio.run(
        mem_handlers._handle_memory_get(
            MemoryGetInput(
                org="test", namespace="ops-alerts", agent="sre", memory_key=_FROM, follow=True
            )
        )
    )
    assert out.found is True and out.value == _NEW_VALUE
    assert out.memory_id == _DEST_ID and out.status == "active"
    assert out.resolved_from == _FROM and out.canonical_key == _TO


def test_memory_list_hides_the_redirect_by_default_and_include_duplicates_shows_it() -> None:
    ident = memory_repo.Identity(org="test", namespace="ops-alerts", agent="sre")
    ch = _CH()
    asyncio.run(
        memory_repo.list_by_namespace(ident, ch=ch, include_duplicates=False, scope=WHOLE_NAMESPACE)
    )
    assert "status != 'duplicate'" in ch.query_all_sqls[-1]
    asyncio.run(
        memory_repo.list_by_namespace(ident, ch=ch, include_duplicates=True, scope=WHOLE_NAMESPACE)
    )
    assert "status != 'duplicate'" not in ch.query_all_sqls[-1]


def test_search_and_list_predicates_hide_a_duplicate_row() -> None:
    from server.memory.domain import temporal_sql

    assert "duplicate" not in temporal_sql.SERVED_STATUSES  # search's legs
    assert "duplicate" in temporal_sql.LIVE_STATUSES  # the write path still sees it


def test_memory_history_reads_the_append_only_mirror_the_redirect_lands_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    ident = memory_repo.Identity(org="test", namespace="ops-alerts", agent="sre")
    asyncio.run(memory_repo.list_history(ident, _FROM, ch=ch, limit=10, scope=WHOLE_NAMESPACE))
    sql = ch.query_all_sqls[-1]
    assert "loom.memory_versions" in sql
    # the redirect is an INSERT into loom.memory; memory_versions_mv copies
    # every insert, status and duplicate_of included
    from pathlib import Path

    schema = (Path(__file__).resolve().parents[2] / "schemas/schema.sql").read_text()
    mv_at = schema.index("loom.memory_versions_mv TO loom.memory_versions")
    body = schema[mv_at : mv_at + 4000]
    assert "status" in body and "duplicate_of" in body


# -------------------------------------------------------------- the registry


def test_the_op_is_writer_audited_not_idempotent_and_listed_under_all_only() -> None:
    op = {o.name: o for o in ALL_OPERATIONS}["memory.move"]
    assert op.required_role is Role.WRITER
    assert op.audit is True and op.idempotent is False
    assert op.maturity == "stable"
    assert op.input_model.__name__ == "MemoryMoveInput"
    assert op.output_model.__name__ == "MemoryMoveOutput"
    assert "memory.move" not in _MCP_CORE_OPS
    assert "memory.move" not in _MCP_CODING_OPS
    assert "memory.move" not in _MCP_ATOMIC_OPS
    assert op_toolsets("memory.move") == ["all"]


@pytest.mark.parametrize("cascade_fails", [False, True])
async def test_internal_move_retirement_announces_its_landed_tombstone(monkeypatch, cascade_fails):
    from unittest.mock import AsyncMock

    source = _source()
    write = AsyncMock()
    retire = AsyncMock(side_effect=RuntimeError("cascade unavailable") if cascade_fails else None)
    announce = AsyncMock(return_value=False)
    monkeypatch.setattr(mem_handlers, "_write_tombstone_row", write)
    monkeypatch.setattr(mem_handlers, "_retire_derived", retire)
    monkeypatch.setattr(mv.webhooks, "announce", announce)
    if cascade_fails:
        with pytest.raises(RuntimeError, match="cascade unavailable"):
            await mv._tombstone_source(source)
    else:
        await mv._tombstone_source(source)
    assert write.await_args.kwargs["exact"] is True
    assert not write.await_args.kwargs.get("refuse_value", False)
    assert announce.await_args.args[0][0][0] == "memory.tombstoned"


def test_a_move_preserves_a_source_written_while_the_destination_was_created(monkeypatch):
    from server.memory.store.pg_memory import AdmissionContendedError
    from server.memory.store.rows import build_memory_version_row, identity_key

    source = _source()
    h = _Harness(monkeypatch, source=source)
    newer = source.model_copy(update={"value": "a newer fact", "version": source.version + 100})

    async def set_destination(inp):
        h.ch.memory_heads[identity_key(newer)] = build_memory_version_row(newer)
        return h.set_out

    monkeypatch.setattr(write_mod, "handle_memory_set", set_destination)
    with pytest.raises(AdmissionContendedError):
        _move(_inp())
    assert h.ch.rows_for("loom.memory") == []
