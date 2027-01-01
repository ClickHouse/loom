"""An absent conditional set keeps the head it guarded through admission."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.store as memory_repo
from server.core.errors import ValidationError
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import set_commit, write
from server.memory.app.set_commit import _SetWrite
from server.memory.store import pg_memory
from server.memory.store.pg_memory import HeadMoved, identity_key, write_recheck
from tests.unit.memory_store import pair_read_from
from tests.unit.test_memory_key_write_lock import FakeKeeper, _locks

_NOW = datetime(2030, 1, 1)


def _state(existing: Any = None, **kwargs: Any) -> _SetWrite:
    return _SetWrite(
        input=MemorySetInput(
            org="o",
            namespace="n",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="resource",
            value={"metadata": {"flag": True}},
            if_match_sha256="absent",
            **kwargs,
        ),
        version=10,
        retyped_from="",
        existing=existing,
        expires_at=None,
        head=existing,
    )


def _row(*, expired: bool = False, version: int = 1) -> memory_repo.MemoryRow:
    return memory_repo.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key="resource",
        memory_type="semantic",
        value={"workingMemory": "notes"},
        confidence=1.0,
        created_at=_NOW - timedelta(days=1),
        version=version,
        expires_at=_NOW - timedelta(seconds=1) if expired else None,
        tombstoned_at=None,
        pinned=False,
        lock_mode="",
        lock_until=None,
        status="active",
        redacted_at=None,
    )


@pytest.fixture
def observed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    reads: list[Any] = []

    async def get_by_key(*args: Any, **kwargs: Any) -> Any:
        reads.append((args, kwargs))
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", get_by_key)
    pair_read_from(monkeypatch, get_by_key)
    monkeypatch.setattr(write, "naive_utc_now", lambda: _NOW)
    return reads


async def test_absent_set_accepts_missing_head(observed: list[Any]) -> None:
    w = _state()
    await write._set_check_if_match(w)
    assert w.existing is None
    assert observed == []


async def test_absent_set_rejects_a_live_observed_head(observed: list[Any]) -> None:
    row = _row()
    w = _state(row)
    with pytest.raises(HTTPException) as exc:
        await write._set_check_if_match(w)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PRECONDITION_FAILED"
    assert exc.value.detail["current_sha256"] == write.served_sha256(row)
    assert w.existing is row
    assert observed == []


async def test_absent_set_over_a_high_head_is_refused_without_its_hash(
    observed: list[Any],
) -> None:
    # A refusal leaves no audit row: the hash of a `high` row comes from a read by key.
    row = _row().model_copy(update={"sensitivity": "high"})
    with pytest.raises(HTTPException) as exc:
        await write._set_check_if_match(_state(row))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PRECONDITION_FAILED"
    assert exc.value.detail["current_sha256"] == ""
    assert write.served_sha256(row) not in exc.value.detail["message"]
    assert observed == []


async def test_a_stale_hash_over_a_high_head_is_refused_without_its_hash(
    observed: list[Any],
) -> None:
    # The hash is checked against the version the write read under the key lock, with no
    # read of its own.
    row = _row().model_copy(update={"sensitivity": "high"})
    w = _state(row)
    w.input.if_match_sha256 = "0" * 64
    with pytest.raises(HTTPException) as exc:
        await write._set_check_if_match(w)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "PRECONDITION_FAILED"
    assert exc.value.detail["current_sha256"] == ""
    assert write.served_sha256(row) not in exc.value.detail["message"]
    assert w.existing is row
    assert observed == []


async def test_absent_set_keeps_expired_physical_head_for_admission(observed: list[Any]) -> None:
    row = _row(expired=True)
    w = _state(row)
    await write._set_check_if_match(w)
    assert w.existing is row
    assert observed == []
    recheck = write_recheck(w.head, vars(row), compare=True)
    recheck(vars(row))
    with pytest.raises(HeadMoved):
        recheck(vars(_row(expired=True, version=2)))


@pytest.mark.parametrize("shadow_head", [None, "expired"])
async def test_absent_set_stored_apart_is_refused_over_the_version_it_is_served(
    observed: list[Any], shadow_head: str | None
) -> None:
    # The version the request is served under the target is the key's current one for a
    # write stored in the derived shadow too: `absent` fails over it, with its hash,
    # whatever the shadow holds under the name the row lands in.
    served = _row()
    w = _state(served)
    w.head = _row(expired=True) if shadow_head else None
    with pytest.raises(HTTPException) as exc:
        await write._set_check_if_match(w)
    assert exc.value.status_code == 409
    assert exc.value.detail["current_sha256"] == write.served_sha256(served)
    # A served version that expired holds no key either.
    w.existing = _row(expired=True)
    await write._set_check_if_match(w)
    assert observed == []


async def test_absent_set_treats_expiry_boundary_as_absent(observed: list[Any]) -> None:
    row = _row(expired=True)
    row = row.model_copy(update={"expires_at": _NOW})
    w = _state(row)
    await write._set_check_if_match(w)
    assert w.existing is row


async def test_expired_absence_uses_exact_commit_admission(
    monkeypatch: pytest.MonkeyPatch,
    observed: list[Any],
) -> None:
    row = _row(expired=True)
    w = _state(row)
    await write._set_check_if_match(w)
    w.memory_row = vars(row)

    async def commit(_rows: Any, *, admission: Any, **kwargs: Any) -> Any:
        admission.recheck(identity_key(vars(row)), vars(_row(version=2)))
        pytest.fail("an unseen revival passed admission")

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    with pytest.raises(HeadMoved):
        await set_commit.commit_set_rows(w, [w.memory_row], 0)


async def test_a_conditional_set_stored_apart_commits_over_the_targets_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Under Postgres a conditional write stored apart that is served no version is held to
    # the target having no live head: nothing holds the target's key, so the commit judges
    # the target's generation too. One served a version under the target is held to that
    # version, as to its own head.
    w = _state()
    w.memory_row = {**vars(_row()), "namespace": "n~derived"}
    target_key = identity_key(vars(_row()))
    absent: list[Any] = []

    async def commit(rows: Any, *, admission: Any, **kwargs: Any) -> None:
        assert tuple(admission.head_keys) == (target_key,)
        admission.recheck(identity_key(rows[0]), None)  # the shadow's key, empty as read
        admission.recheck(target_key, None if w.existing is None else vars(_row()))
        with pytest.raises(HeadMoved):
            admission.recheck(target_key, vars(_row(version=2)))
        absent.append(tuple(admission.absent_keys))

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    await set_commit.commit_set_rows(w, [w.memory_row], 0)
    w.existing = _row()
    await set_commit.commit_set_rows(w, [w.memory_row], 0)
    assert absent == [(target_key,), ()]
    # A write stored in its target, over the version it is served there, holds no other key.
    plain = _state(_row())
    plain.memory_row = vars(_row())
    assert set_commit._other_name_guard(plain) == {}


class _JudgedConn:
    """A Postgres connection that answers a commit's statements: each `_JUDGE` with the
    next answer of `judged`, and each `_WRITE` as a write that missed, its parameters
    kept in `writes`."""

    def __init__(self, judged: list[list[dict[str, Any]]]) -> None:
        self.judged = iter(judged)
        self.writes: list[pg_memory._WriteArgs] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        from server.core import content_keys
        from tests.unit.memory_rows import CONTENT_KEY

        if sql == content_keys._READ_KEYS:
            return [
                {"org": o, "namespace": n, "key_id": k, "key": CONTENT_KEY}
                for o, n, k in zip(*args, strict=True)
            ]
        if sql == pg_memory._JUDGE:
            return next(self.judged)
        if sql == pg_memory._WRITE:
            self.writes.append(pg_memory._WriteArgs(*args[: len(pg_memory._WriteArgs._fields)]))
            return [{"written": False}]
        return []

    async def fetchval(self, sql: str, *args: Any) -> bool:
        return "pg_try_advisory" in sql

    async def execute(self, sql: str, *args: Any) -> None:
        pass


async def test_a_head_created_at_the_targets_key_after_the_judgement_sends_the_write_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The target's key has no head when the commit judges it, and a commit creates one
    # there before the write: the target's generation moved, so the write misses, judges
    # again and meets that head. The write advances the shadow by its row, the target by
    # none.
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.memory.domain import protection
    from tests.unit.memory_rows import CONTENT_KEY, sealed

    w = _state()
    w.memory_row = memory_repo.build_memory_version_row(
        _row(), namespace="n~derived", memory_id="22222222-2222-2222-2222-222222222222"
    )
    created = pg_memory.encode_row(memory_repo.build_memory_version_row(_row()))
    head = {**created, "row": sealed(created), "content_key": CONTENT_KEY, "seq": 6}
    conn = _JudgedConn(
        [
            # (o, n) and (o, n~derived), in order: no head at either key.
            [{"generations": [5, 5], "row": None}],
            [{**head, "generations": [6, 5]}],
        ]
    )

    @asynccontextmanager
    async def transaction() -> Any:
        yield conn

    async def commit(rows: Any, *, admission: Any, **kwargs: Any) -> Any:
        return await pg_memory.commit_versions(
            rows,
            [{}],
            writer="human:alice",
            rules={},
            protection=protection.NONE,
            admission=admission,
        )

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    with pytest.raises(HeadMoved):
        await set_commit.commit_set_rows(w, [w.memory_row], 0)
    (missed,) = conn.writes
    assert (missed.scopes, missed.judged, missed.advances) == (
        ["n", "n~derived"],
        [5, 5],
        [0, 1],
    )


def test_a_commit_judges_a_namespace_it_writes_no_row_of_only_where_a_check_reads_it() -> None:
    # A guard key read with a head (the team memory a move retires a note behind) is held
    # by its row lock, so its namespace is not judged. A guard key read with none, and a
    # namespace whose rows the verdict read (the target of a write stored apart), are
    # judged as the written one is; a policy scope is checked apart.
    written = {("o", "n"): 1}
    team = ("o", "team", "a", "u", "s", "k")
    policy = dict.fromkeys(pg_memory.policy_scopes("o"), 3)
    judged = pg_memory._judged_scopes
    assert judged(written, None) == [("o", "n")]
    held = pg_memory.Admission(generations=policy, head_keys=(team,))
    assert judged(written, held) == [("o", "n")]
    absent = pg_memory.Admission(head_keys=(team,), absent_keys=(team,))
    assert judged(written, absent) == [("o", "n"), ("o", "team")]
    read = pg_memory.Admission(generations={**policy, ("o", "c"): 7})
    assert judged(written, read) == [("o", "c"), ("o", "n")]


@pytest.mark.parametrize("guard,dry_run", [("pin", False), ("lock", False), ("pin", True)])
async def test_absent_write_keeps_expired_row_guards(
    monkeypatch: pytest.MonkeyPatch,
    observed: list[Any],
    guard: str,
    dry_run: bool,
) -> None:
    row = _row(expired=True)
    row = row.model_copy(
        update={"pinned": guard == "pin", "lock_mode": "read_only" if guard == "lock" else ""}
    )
    w = _state(dry_run=dry_run)

    async def resolve(inp: Any) -> Any:
        return inp, inp.memory_type, ""

    async def fetch(inp: Any, ch: Any) -> Any:
        from server.memory.domain.labels import Pair

        return None, row, None, Pair(served=row, hidden=(), live=(row,)), None, None

    monkeypatch.setattr(write, "get_client", lambda: object())
    monkeypatch.setattr(write, "_set_resolve_type", resolve)
    monkeypatch.setattr(write, "_set_fetch_existing", fetch)
    if dry_run:
        result = await write._memory_set_once(w.input)
        assert result.version == 0 and result.noop
        assert result.conflict_verdict == "rejected"
    else:
        with pytest.raises(HTTPException) as exc:
            await write._memory_set_once(w.input)
        assert exc.value.status_code == (409 if guard == "pin" else 423)


@pytest.mark.parametrize("field,value", [("status", "superseded"), ("valid_to", _NOW)])
async def test_absent_set_does_not_hide_readable_states(
    observed: list[Any],
    field: str,
    value: Any,
) -> None:
    row = _row()
    row = row.model_copy(update={field: value})
    with pytest.raises(HTTPException):
        await write._set_check_if_match(_state(row))


async def test_absent_set_refuses_wildcard_identity_before_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def phases(_input: Any) -> Any:
        pytest.fail("wildcard absence condition reached the read")

    monkeypatch.setattr(write, "_memory_set_phases", phases)
    w = _state()
    w.input.agent = "*"
    with pytest.raises(ValidationError, match="concrete agent"):
        await write._handle_memory_set(w.input)


async def test_racing_first_sets_keep_one_observed_absence(
    monkeypatch: pytest.MonkeyPatch,
    observed: list[Any],
) -> None:
    locks = _locks(FakeKeeper(), monkeypatch)
    stored: list[Any] = []
    held: list[int] = []

    async def phases(_input: Any) -> str:
        w = _state(stored[-1] if stored else None)
        held.append(len(locks))
        await write._set_check_if_match(w)
        await asyncio.sleep(0)
        stored.append(_row())
        return "created"

    monkeypatch.setattr(write, "_memory_set_phases", phases)
    results = await asyncio.gather(
        write._handle_memory_set(_state().input),
        write._handle_memory_set(_state().input),
        return_exceptions=True,
    )
    assert results.count("created") == 1
    assert sum(isinstance(result, HTTPException) for result in results) == 1
    assert len(stored) == 1
    assert held == [1, 1]
