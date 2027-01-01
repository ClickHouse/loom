"""Review records of decisions written and projected (`server.memory.app.decision_review`):
memory.verify and stewardship.review of a decision record what they do under the
decision's review lease and write the attestation the records project; an attestation
no record explains is stored as an upgrade record unless an erasure forbids it; a
projection that moved is read again, and one still behind is left to the review leg."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.auth.context import set_current_auth
from server.core import label_scope
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.core.label_scope import LabelScope
from server.core.naming import is_shadow, shadow_of
from server.erasure.domain.scopes import ERASED
from server.erasure.store import ledger as erasure_ledger
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import ReviewRecord, upgrade_review_id
from server.memory.store import MemoryRow, history, pg_memory
from server.memory.store import decision_reviews as store
from server.memory.store.pg_memory import HeadMoved
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_memory_verify import _sha, _token, _wire

MID = "22222222-2222-4222-8222-222222222222"
VALUE = "Decided Drop the Redis session cache."
SHA = _sha(VALUE)
T0 = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)
# The store's own records read and insert, before `_World` stubs them.
_RECORDS_OF = store.records_of
_INSERT_RECORDS = store.insert_records


def _decision(**over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": MID,
        "org": "o",
        "namespace": "ns",
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": "decision:redis",
        "memory_type": "decision",
        "value": VALUE,
        "confidence": 0.5,
        "version": 100,
        "pinned": False,
        "created_at": T0 - timedelta(days=2),
        "expires_at": None,
        "actor": "process:cli:decisions",
        "content_sha256": SHA,
        "source_resource_id": "knowledge:ns/zoom://m#Weekly",
    }
    base.update(over)
    return MemoryRow(**base)


class _World:
    """The review records, the lease, the fleet and the audit log, in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.records: list[ReviewRecord] = []
        # The heads stewardship.review and the leg read under the lease.
        self.heads: dict[str, MemoryRow] = {}
        self.over_cap: set[str] = set()
        self.reads: list[list[tuple[str, str]]] = []
        self.deleted: list[list[str]] = []
        self.leases: list[str] = []
        self.busy = False
        self.fleet = True
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.erasure: str | None = None
        self.rederiving: set[Any] = set()  # keys whose remaining sources state them again
        # The review_ids of records made on a version of a shadow-stored decision the
        # caller does not read: a read with `apart` leaves them out, as its statement does.
        self.hidden: set[str] = set()
        # The status of each version a record was made on, as its head stood when the record
        # was stored: the history a withdraw's repeat reads (`_reopened_by`).
        self.statuses: dict[int, str] = {}
        world = self

        async def records_of(
            org: str, pairs: Any, *, apart: Any = (), **kw: Any
        ) -> store.RecordsRead:
            world.reads.append(sorted(pairs))
            ids = {store._uuid_text(m) for _ns, m in pairs}
            by_id: dict[str, list[ReviewRecord]] = {}
            for r in world.records:
                if apart and r.review_id in world.hidden:
                    continue
                if r.memory_id in ids and r.memory_id not in world.over_cap:
                    by_id.setdefault(r.memory_id, []).append(r)
            return store.RecordsRead(by_id, frozenset(world.over_cap & ids))

        async def insert_records(rows: Any, **kw: Any) -> None:
            for r in rows:
                head, version = world.heads.get(str(r["memory_id"])), int(r["reviewed_version"])
                if head is not None and int(head.version or 0) == version:
                    world.statuses.setdefault(version, str(head.status or "active"))
            world.records.extend(store.record_of(r) for r in rows)

        async def status_at_version(row: MemoryRow, version: int, **kw: Any) -> str:
            return world.statuses.get(int(version), "")

        async def delete_by_review_ids(org: str, ns: str, mid: str, ids: Any, **kw: Any) -> None:
            world.deleted.append(list(ids))
            world.records = [r for r in world.records if r.review_id not in set(ids)]

        class _Lease:
            def __init__(self, name: str) -> None:
                self.name = name

            @contextlib.asynccontextmanager
            async def renewed(self) -> AsyncIterator[Any]:
                world.leases.append(f"take {self.name}")
                try:
                    yield self
                finally:
                    world.leases.append(f"release {self.name}")

        async def take(name: str, **kw: Any) -> Any:
            if world.busy:
                raise dr.leases.LeaseBusy(name)
            return _Lease(name)

        async def fleet_at(ch: Any, migration: int) -> bool:
            return world.fleet

        async def emit(name: str, **kw: Any) -> None:
            world.audits.append((name, kw))

        async def reaching(org: str, ns: str, actor: str, **kw: Any) -> Any:
            return world.erasure

        async def pending_of(org: str, keys: Any, **kw: Any) -> dict[Any, set[str]]:
            # Stored under the namespace's key, whichever name holds the decision's row.
            assert not any(is_shadow(k[0]) for k in keys), keys
            return {k: {"r1"} for k in keys if k in world.rederiving}

        async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
            assert kw.get("strong")  # the head the review writes over
            assert kw.get("shared")  # never a person's kept version beside it
            return {i: world.heads[i] for i in ids if i in world.heads}

        monkeypatch.setattr(dr.store, "records_of", records_of)
        monkeypatch.setattr(dr.store, "insert_records", insert_records)
        monkeypatch.setattr(dr, "status_at_version", status_at_version)
        _serve_heads(monkeypatch, heads_by_ids)
        monkeypatch.setattr(dr.store, "delete_by_review_ids", delete_by_review_ids)
        monkeypatch.setattr(dr.leases, "take", take)
        monkeypatch.setattr(dr.machines, "fleet_at", fleet_at)
        monkeypatch.setattr(dr.audit, "emit", emit)
        monkeypatch.setattr(dr, "_erasure_reaching", reaching)
        monkeypatch.setattr(dr, "_ready_until", 0.0)
        monkeypatch.setattr(dr.decision_rederivations, "pending_of", pending_of)

    def add(
        self, action: str, actor: str, sec: float, *, sha: str = SHA, **over: Any
    ) -> ReviewRecord:
        r = ReviewRecord(
            review_id=over.pop("review_id", f"seed-{len(self.records)}"),
            memory_id=MID,
            action=action,
            via=over.pop("via", "decision.review"),
            actor=actor,
            at=T0 + timedelta(seconds=sec),
            participant=False,
            sha256_before=sha,
            sha256_after=sha,
            fields=(),
            **over,
        )
        self.records.append(r)
        return r

    def actions(self) -> list[tuple[str, str, str]]:
        return [(r.action, r.actor, r.via) for r in self.records]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    set_current_auth(None)
    yield _World(monkeypatch)
    set_current_auth(None)


async def _verify(**kw: Any) -> Any:
    return await mv.handle_memory_verify(MemoryVerifyInput(org="o", memory_id=MID, **kw))


def _written(ch: Any) -> dict[str, Any]:
    """The one version written to loom.memory (the embeddings mirror may follow it)."""
    ((row,),) = [rows for table, rows in ch.inserted if table == "loom.memory"]
    return row


# memory.verify of a decision


async def test_a_keyed_attestation_cannot_follow_a_restored_copy_under_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory import store as memory_repo

    row = _decision()
    ch = _wire(monkeypatch, row)
    set_current_auth(_token("alice"))

    async def other_copy(memory_id: str, **kwargs: Any) -> MemoryRow:
        assert memory_id == MID
        return _decision(version=101, agent="another")

    monkeypatch.setattr(memory_repo, "get_by_id", other_copy)
    out = await mv.handle_memory_verify(
        MemoryVerifyInput(
            org="o", namespace="ns", agent=row.agent, memory_key=row.memory_key, if_match_sha256=SHA
        )
    )
    assert not out.found and not world.records and not ch.inserted


async def test_a_persons_verify_records_a_confirm_and_projects_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("Alice@X.com"))
    out = await _verify()
    (confirm,) = world.records
    assert (confirm.action, confirm.actor, confirm.via) == (
        "confirm",
        "human:alice@x.com",
        "memory.verify",
    )
    row = _written(ch)
    assert row["verified_by"] == "human:alice@x.com" and row["verified_sha256"] == SHA
    assert row["verified_at"] == confirm.at.replace(microsecond=0, tzinfo=None)
    assert (out.changed, out.verification, out.verified_by) == (True, "human", "human:alice@x.com")
    assert world.leases == [f"take decision_review:o:{MID}", f"release decision_review:o:{MID}"]


async def test_a_second_person_keeps_the_first_and_moves_the_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=first.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert world.actions()[-1] == ("confirm", "human:bob", "memory.verify")
    row = _written(ch)
    assert row["verified_by"] == "human:alice"
    assert row["verified_at"] == world.records[-1].at.replace(microsecond=0, tzinfo=None)


async def test_a_repeat_writes_no_record_and_moves_the_time_past_every_record(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = world.add("confirm", "human:alice", 1)
    later = world.add("confirm", "human:bob", 30)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=mine.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("ALICE"))
    await _verify()
    assert len(world.records) == 2
    row = _written(ch)
    assert row["verified_by"] == "human:alice"
    # Whole seconds, and newer than every record even within the newest record's second.
    assert row["verified_at"] > later.at.replace(tzinfo=None)
    assert row["verified_at"].microsecond == 0


async def test_a_head_another_review_moved_during_the_wait_is_read_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two people confirm at once: the second waits for the lease while the first writes
    a version, and then writes its record and the attestation over that version, which
    the exact write would refuse over the head it read before the wait."""
    from server.memory import store as memory_repo

    alice = world.add("confirm", "human:alice", 1)
    stale = _decision()
    moved = _decision(
        version=101, verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    ch = _wire(monkeypatch, moved)  # the store's head: the version alice's review wrote
    reads = [stale]

    async def by_id(memory_id: str, **kw: Any) -> MemoryRow:
        assert kw.get("strong")
        return reads.pop(0) if reads else moved

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    set_current_auth(_token("bob"))
    out = await _verify(if_match_sha256=SHA)
    assert world.actions()[-1] == ("confirm", "human:bob", "memory.verify")
    row = _written(ch)
    assert row["version"] > 101 and row["verified_by"] == "human:alice"
    assert (out.changed, out.verified_by) == (True, "human:alice")


async def test_content_edited_during_the_wait_is_refused_before_a_record(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory import store as memory_repo

    edited = _decision(
        version=101, value="Decided Keep the Redis session cache.", content_sha256=""
    )
    ch = _wire(monkeypatch, edited)
    reads = [_decision()]

    async def by_id(memory_id: str, **kw: Any) -> MemoryRow:
        return reads.pop(0) if reads else edited

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    set_current_auth(_token("bob"))
    with pytest.raises(PreconditionFailedError):
        await _verify(if_match_sha256=SHA)
    assert (world.records, ch.inserted) == ([], [])


async def test_a_process_check_never_displaces_a_person(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("confirm", "human:alice", 1)
    again = (T0 + timedelta(seconds=5)).replace(tzinfo=None)  # alice's repeat: no record
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=again)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("ci-bot", sa=True))
    out = await _verify()
    assert world.actions()[-1] == ("process_checked", "process:ci-bot", "memory.verify")
    row = _written(ch)
    assert (row["verified_by"], row["verified_at"]) == ("human:alice", again)
    assert out.attestation_kept and row["confirmed_at"] is not None


async def test_a_revoke_clears_what_stands(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    alice = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert world.actions()[-1] == ("cleared", "human:bob", "memory.verify")
    row = _written(ch)
    assert (row["verified_by"], row["verified_at"], row["verified_sha256"]) == ("", None, "")
    assert (out.changed, out.verification) == (True, "none")


async def test_a_revoke_with_nothing_to_revoke_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert (out.found, out.changed, ch.inserted, world.records) == (True, False, [], [])


async def test_a_revoke_reads_the_records_when_the_columns_are_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirm stands while `verified_by` is '' (its projection failed): the revoke
    still clears it."""
    world.add("confirm", "human:alice", 1)
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    out = await _verify(revoke=True)
    assert world.actions()[-1][0] == "cleared"
    assert out.changed and _written(ch)["verified_by"] == ""


async def test_a_revoke_with_nothing_standing_catches_up_columns_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    world.add("cleared", "human:bob", 2)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert len(world.records) == 2
    assert out.changed and _written(ch)["verified_by"] == ""


async def test_a_decision_past_the_record_limit_takes_no_review(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.over_cap.add(MID)
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    with pytest.raises(ValidationError) as e:
        await _verify()
    assert e.value.to_detail()["reason"] == "review_history_full"
    assert ch.inserted == [] and world.records == []


async def test_an_attestation_no_record_explains_is_stored_before_the_new_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = T0.replace(tzinfo=None)
    attested = _decision(verified_by="human:carol", verified_sha256=SHA, verified_at=at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert world.actions() == [
        ("confirm", "human:carol", "upgrade"),
        ("confirm", "human:bob", "memory.verify"),
    ]
    assert world.records[0].review_id == upgrade_review_id(MID, SHA, "human:carol", T0)
    assert _written(ch)["verified_by"] == "human:carol"


async def test_an_erased_attester_is_stored_by_the_sentinel(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.erasure = "user"
    attested = _decision(verified_by="human:carol", verified_sha256=SHA, verified_at=T0)
    _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert [r.actor for r in world.records] == [ERASED, "human:bob"]


async def test_a_busy_review_answers_overloaded(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.busy = True
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    with pytest.raises(OverloadedError):
        await _verify()
    assert ch.inserted == [] and world.records == []


async def test_other_rows_and_a_fleet_behind_keep_the_plain_path(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, _decision(memory_type="semantic"))
    set_current_auth(_token("alice"))
    await _verify()
    world.fleet = False
    ch = _wire(monkeypatch, _decision())
    await _verify()
    assert (world.leases, world.reads, world.records) == ([], [], [])
    assert _written(ch)["verified_by"] == "human:alice"


# stewardship.review of a decision


async def test_a_stewards_confirmation_is_recorded_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads[MID] = _decision()
    assert not await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert world.actions() == [("confirm", "human:steward", "stewardship.review")]
    assert await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert len(world.records) == 1
    # The verify that follows under `via` records nothing of its own.
    _wire(monkeypatch, _decision())
    set_current_auth(_token("steward"))
    with dr.via(repeat=True):
        await _verify()
    assert len(world.records) == 1
    assert (
        world.leases
        == [
            f"take decision_review:o:{MID}",
            f"release decision_review:o:{MID}",
        ]
        * 3
    )


async def test_a_correction_request_clears_what_stands_and_asks_for_nothing_more(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    world.heads[MID] = attested
    await dr.on_stewardship(attested, result="correction_requested", actor="human:steward")
    assert world.actions()[-1] == ("cleared", "human:steward", "stewardship.review")
    world.heads[MID] = _decision()
    await dr.on_stewardship(_decision(), result="correction_requested", actor="human:steward")
    assert len(world.records) == 2


async def test_a_request_for_evidence_is_recorded_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = {MID: _decision()}
    _serve_heads(monkeypatch, _heads(heads))
    writes = _writes(monkeypatch)
    await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
    await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
    assert world.actions() == [("needs_evidence", "human:steward", "stewardship.review")]
    assert writes == []  # the columns attest nothing and nothing stands


async def test_a_check_cleared_where_no_verify_follows_is_projected_in_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("process_checked", "process:ci-bot", 1)
    _serve_heads(monkeypatch, _heads({MID: _decision()}))
    writes = _writes(monkeypatch)
    await dr.on_stewardship(_decision(), result="correction_requested", actor="human:steward")
    assert world.actions()[-1][0] == "cleared"
    assert writes == []
    assert world.leases == [f"take decision_review:o:{MID}", f"release decision_review:o:{MID}"]


async def test_a_projection_still_behind_leaves_the_record_and_says_so(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    world.heads[MID] = _decision()
    monkeypatch.setattr(dr, "sync_projection", broken)
    with degradations.scoped():
        await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
        notes = degradations.current()
    assert world.actions()[-1][0] == "needs_evidence"
    assert any("followup_behind" in n for n in notes)


async def test_a_stewards_new_confirm_is_projected_at_its_own_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verify after a steward's first confirm takes the projection's own second; only
    a steward's repeat moves `verified_at` past every record."""
    monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(milliseconds=400))
    world.heads[MID] = _decision()
    repeat = await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    (confirm,) = world.records
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("steward"))
    with dr.via(repeat=repeat):
        await _verify()
    assert _written(ch)["verified_at"] == confirm.at.replace(microsecond=0, tzinfo=None)
    attested = _decision(
        version=101, verified_by="human:steward", verified_sha256=SHA, verified_at=confirm.at
    )
    world.heads[MID] = attested
    repeat = await dr.on_stewardship(attested, result="confirmed", actor="human:steward")
    ch = _wire(monkeypatch, attested)
    with dr.via(repeat=repeat):
        await _verify()
    assert repeat and len(world.records) == 1
    assert _written(ch)["verified_at"] == T0.replace(tzinfo=None) + timedelta(seconds=1)


async def test_a_request_for_evidence_in_a_repeats_second_clears_its_attestation(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A steward's repeat dates `verified_at` to the next whole second. A request for
    evidence before that second is recorded after the attestation, so the revoke that
    follows clears it and folds no upgrade confirm."""
    world.add("confirm", "human:steward", 0.4, via="stewardship.review")
    attested = _decision(
        verified_by="human:steward", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=1)
    )
    world.heads[MID] = attested
    monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(milliseconds=700))
    repeat = await dr.on_stewardship(attested, result="needs_evidence", actor="human:steward")
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("steward"))
    with dr.via(repeat=repeat):
        await _verify(revoke=True)
    assert [r.action for r in world.records] == ["confirm", "cleared", "needs_evidence"]
    assert _written(ch)["verified_by"] == ""


async def test_a_steward_folds_the_head_read_under_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller read alice's repeat; a revoke cleared it before the steward took the
    lease. The head read under the lease attests nothing, so no record of alice is
    adopted from the attestation the caller read."""
    alice = world.add("confirm", "human:alice", 0.2)
    world.add("cleared", "human:bob", 0.6)
    read = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=1)
    )
    world.heads[MID] = _decision(version=101)
    await dr.on_stewardship(read, result="needs_evidence", actor="human:steward")
    assert [r.via for r in world.records].count("upgrade") == 0
    assert world.actions()[-1] == ("needs_evidence", "human:steward", "stewardship.review")
    assert alice in world.records


async def test_a_steward_whose_decision_changed_meanwhile_is_refused_before_a_record(
    world: _World,
) -> None:
    world.heads[MID] = _decision(version=101, value="Decided Keep it.", content_sha256="")
    with pytest.raises(PreconditionFailedError):
        await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    world.heads.clear()
    with pytest.raises(PreconditionFailedError):
        await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert world.records == []


_LEASE = f"decision_review:o:{MID}"


@pytest.mark.parametrize(
    ("raised", "message", "retry"),
    [
        (dr.leases.LeaseBusy(_LEASE), dr._BUSY, 1),
        (dr.leases.LeaseUnavailable("x"), dr._BUSY, 2),
        (dr.leases.LeaseLost(_LEASE), dr._LAPSED, 2),
    ],
)
async def test_the_review_lease_answers_overloaded(
    world: _World, monkeypatch: pytest.MonkeyPatch, raised: Exception, message: str, retry: int
) -> None:
    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **kw: Any) -> AsyncIterator[None]:
        assert name == _LEASE and kw["ttl_s"] == dr.REVIEW_LEASE_TTL_S
        if not isinstance(raised, dr.leases.LeaseLost):
            raise raised
        yield
        raise raised

    monkeypatch.setattr(dr.leases, "cluster_lease", cluster_lease)
    with pytest.raises(OverloadedError) as e:
        async with dr.review_lease("o", MID):
            pass
    detail = e.value.to_detail()
    assert message in str(e.value) and detail.get("retry_after_s") == retry


@pytest.mark.parametrize(
    "raised",
    [
        dr.leases.LeaseUnavailable("x"),
        dr.leases.PostgresLeaseUnavailable("x"),
        dr.leases.LeaseBusy("memory_write:o:ns"),
        dr.leases.LeaseLost("memory_write:o:ns"),
    ],
)
async def test_a_lease_failure_of_the_reviews_own_writes_goes_up_as_it_is(
    world: _World, monkeypatch: pytest.MonkeyPatch, raised: Exception
) -> None:
    """The attestation's write meets a lease store outage: that is no review contention,
    and the Postgres outage keeps its code."""

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **kw: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(dr.leases, "cluster_lease", cluster_lease)
    with pytest.raises(type(raised)) as e:
        async with dr.review_lease("o", MID):
            raise raised
    assert e.value is raised


# sync_projection


def _serve_heads(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    """`read` answers every head read of a review: the label-scoped one an answer or a
    refusal takes, and the one a write goes on from."""
    monkeypatch.setattr(dr, "heads_by_ids", read)
    monkeypatch.setattr(dr, "heads_by_ids_for_write", read)


def _heads(heads: dict[str, MemoryRow]) -> Any:
    async def read(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
        return {i: heads[i] for i in ids if i in heads}

    return read


def _writes(monkeypatch: pytest.MonkeyPatch, *fail: Exception) -> list[dict[str, Any]]:
    writes: list[dict[str, Any]] = []
    failures = list(fail)

    async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str, via: str) -> int:
        writes.append({"actor": actor, "verified_at": verified_at, "sha": sha, "via": via})
        if failures:
            raise failures.pop(0)
        return int(row.version) + 1

    monkeypatch.setattr(mv, "write_attestation", write)
    return writes


async def test_an_agreeing_attestation_is_left(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    row = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    writes = _writes(monkeypatch)
    assert await dr.sync_projection(row, world.records, cause="t", caller="human:x") is None
    assert writes == [] and world.audits == []


async def test_a_disagreeing_attestation_is_rewritten_and_audited(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1.5)
    writes = _writes(monkeypatch)
    assert await dr.sync_projection(_decision(), world.records, cause="t", caller="human:x") == 101
    assert writes == [
        {
            "actor": "human:alice",
            "verified_at": alice.at.replace(microsecond=0, tzinfo=None),
            "sha": SHA,
            "via": "",
        }
    ]
    ((name, kw),) = world.audits
    assert (
        name == "decision.review.projection" and kw["subject"]["projected_actor"] == "human:alice"
    )


async def test_a_moved_head_is_read_again_three_times_at_most(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("confirm", "human:alice", 1)
    _serve_heads(monkeypatch, _heads({MID: _decision()}))
    writes = _writes(monkeypatch, *(HeadMoved("moved") for _ in range(3)))
    with pytest.raises(dr.ProjectionBehind):
        await dr.sync_projection(_decision(), world.records, cause="t", caller="human:x")
    assert len(writes) == 3


async def test_an_unstored_upgrade_record_is_stored_before_the_rewrite(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("confirm", "human:alice", 0.2)
    # A build without review records attested later, after every record.
    row = _decision(
        verified_by="human:bob", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=5)
    )
    writes = _writes(monkeypatch)
    await dr.sync_projection(row, list(world.records), cause="t", caller="human:x")
    assert world.actions()[-1] == ("confirm", "human:bob", "upgrade")
    assert writes[0]["actor"] == "human:alice"
    # An erasure that forbids storing it stops the rewrite.
    world.records = world.records[:1]
    world.erasure = "namespace"
    writes.clear()
    with pytest.raises(dr.ProjectionBehind):
        await dr.sync_projection(row, list(world.records), cause="t", caller="human:x")
    assert writes == []


# persist_adopted and the erasure ledger


class _Ledger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.users: list[dict[str, Any]] = []
        self.namespaces: list[dict[str, Any]] = []
        self.later_users: list[dict[str, Any]] = []
        self.fail = False

    async def unfinished(self, org: str, ns: str, scope: Any, since: int, margin: int) -> Any:
        self.calls.append((ns, since))
        if self.fail:
            raise RuntimeError("ledger down")
        second_round = len(self.calls) > 2
        users = self.later_users if second_round else self.users
        return [*users, *self.namespaces]


@pytest.fixture
def ledger(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Ledger:
    led = _Ledger()
    monkeypatch.setattr(dr, "_erasure_reaching", _REAL_REACHING)
    monkeypatch.setattr(dr.ledger_reads, "unfinished_reaching", led.unfinished)

    monkeypatch.setattr(dr.aliases, "spellings", _two_spellings)
    return led


_REAL_REACHING = dr._erasure_reaching


def _upgrade(actor: str = "human:carol") -> ReviewRecord:
    return ReviewRecord(
        review_id=upgrade_review_id(MID, SHA, actor, T0),
        memory_id=MID,
        action="confirm",
        via="upgrade",
        actor=actor,
        at=T0,
        participant=False,
        sha256_before=SHA,
        sha256_after=SHA,
        fields=(),
    )


async def test_an_upgrade_record_is_stored_as_is_without_an_erasure(
    world: _World, ledger: _Ledger
) -> None:
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert stored == _upgrade() and world.records == [_upgrade()]
    # The user part of the first read reaches back to the ledger's start; the namespace
    # part to the call's start.
    assert ledger.calls[0][1] == 0 and ledger.calls[1][1] > 0


async def test_an_erased_attesters_record_is_stored_by_the_sentinel(
    world: _World, ledger: _Ledger
) -> None:
    ledger.users = [{"scope_type": "user_id", "scope_value": "CAROL"}]
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert stored is not None and stored.actor == ERASED
    assert stored.review_id == _upgrade().review_id


async def _past_the_read(org: str, subject: str) -> list[str]:
    raise dr.aliases.TooManySpellings


async def _two_spellings(org: str, subject: str) -> list[str]:
    return [subject, subject.upper()]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("past_the_read", [False, True])
async def test_a_completed_erasure_of_the_attester_is_met_through_the_ledgers_statement(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, past_the_read: bool
) -> None:
    """The first read of a store takes the user erasures the ledger holds from its start,
    completed ones too, through the ledger's own statement on clickhouse-local: an
    attester whose erasure completed is stored by the sentinel, and one past the
    spellings read is not stored."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    # Stamped from ClickHouse's clock: a merge drops a row past the ledger's TTL.
    await ch.execute(
        "INSERT INTO loom.erasure_requests"
        " (id, org, scope_type, scope_value, requester, status, requested_at, completed_at,"
        " version) VALUES (generateUUIDv4(), 'o', 'user_id', 'carol', 'r', 'completed',"
        " now() - toIntervalSecond(1200), now() - toIntervalSecond(600), 2)"
    )
    monkeypatch.setattr(dr, "_erasure_reaching", _REAL_REACHING)
    monkeypatch.setattr(erasure_ledger, "_default_client", lambda: ch)
    spellings = _past_the_read if past_the_read else _two_spellings
    monkeypatch.setattr(dr.aliases, "spellings", spellings)
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="skip")
    if past_the_read:
        assert stored is None and world.records == []
    else:
        assert stored is not None and stored.actor == ERASED
        assert [r.actor for r in world.records] == [ERASED]


async def test_an_erasure_that_began_meanwhile_replaces_the_stored_record(
    world: _World, ledger: _Ledger
) -> None:
    ledger.later_users = [{"scope_type": "user_id", "scope_value": "carol"}]
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert world.deleted == [[_upgrade().review_id]]
    assert stored is not None and [r.actor for r in world.records] == [ERASED]


@pytest.mark.parametrize("cause", ["namespace", "unreadable"])
async def test_a_running_namespace_erasure_or_an_unread_ledger_stores_nothing(
    world: _World, ledger: _Ledger, cause: str
) -> None:
    if cause == "namespace":
        ledger.namespaces = [{"scope_type": "namespace", "scope_value": "ns"}]
    else:
        ledger.fail = True
    assert await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="skip") is None
    with pytest.raises(OverloadedError) as e:
        await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert e.value.to_detail().get("retry_after_s", 2) == 2
    assert world.records == []


# A user erasure of the org that names another person than the upgrade record's actor.
_ANOTHER_USER = {"scope_type": "user_id", "scope_value": "dave"}


async def test_an_attester_past_the_spellings_read_stores_nothing_and_answers_409(
    world: _World, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade record whose actor more pairs of handle and address name than the
    spellings read takes is not stored while the ledger holds a user erasure of the org,
    whoever it names: a request path answers 409 `too_many_spellings` with what to do
    next, which no retry clears, and a worker path skips the record."""
    ledger.users = [_ANOTHER_USER]
    monkeypatch.setattr(dr.aliases, "spellings", _past_the_read)
    asked = _reach(monkeypatch, admin=True)
    assert await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="skip") is None
    assert asked == []  # a worker path asks for no caller's role
    ledger.calls.clear()  # the next call's reads are a first round again
    with pytest.raises(PreconditionFailedError) as e:
        await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert e.value.extra["reason"] == "too_many_spellings"
    assert "`loom claim-release`" in e.value.message and world.records == []
    assert asked == [("o", "ns", Role.ADMIN)]


def _reach(monkeypatch: pytest.MonkeyPatch, *, admin: bool | None) -> list[tuple[str, str, Role]]:
    """Answer the caller's reach on a namespace: the writer role always, the admin role as
    `admin` says (None: it could not be verified). The checks asked, in order."""
    asked: list[tuple[str, str, Role]] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append((org, namespace, role))
        return admin if role >= Role.ADMIN else True

    monkeypatch.setattr(dr, "row_reach", row_reach)
    return asked


@pytest.mark.parametrize("admin", [False, None])
async def test_an_attester_past_the_spellings_read_answers_503_to_a_caller_who_is_no_admin(
    world: _World, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, admin: bool | None
) -> None:
    """Fails when a request path's refusal for an actor past the spellings read names the
    bound to a caller without the admin role on the decision's namespace, one whose role
    could not be verified included: that caller is answered the retryable 503 of an
    erasure fence, and nothing is stored."""
    ledger.users = [_ANOTHER_USER]
    monkeypatch.setattr(dr.aliases, "spellings", _past_the_read)
    asked = _reach(monkeypatch, admin=admin)
    with pytest.raises(OverloadedError) as e:
        await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    detail = e.value.to_detail()
    assert detail.get("retry_after_s", 2) == 2 and "reason" not in detail
    assert "pairs" not in e.value.message and "claim-release" not in e.value.message
    assert asked == [("o", "ns", Role.ADMIN)] and world.records == []


@pytest.mark.parametrize("path", ["memory.verify", "stewardship.review"])
@pytest.mark.parametrize("admin", [True, False])
async def test_a_review_of_a_decision_a_person_past_the_read_confirmed_answers_by_role(
    world: _World, monkeypatch: pytest.MonkeyPatch, path: str, admin: bool
) -> None:
    """Fails when memory.verify or stewardship.review of a decision whose earlier
    confirmer is past the spellings read answers a caller with the admin role on its
    namespace anything but 409 `too_many_spellings`, or any other caller anything but the
    retryable 503, or stores a record."""
    world.erasure = "past_bound"
    attested = _decision(verified_by="human:carol", verified_sha256=SHA, verified_at=T0)
    world.heads[MID] = attested
    _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    _reach(monkeypatch, admin=admin)
    with pytest.raises(PreconditionFailedError if admin else OverloadedError) as e:
        if path == "memory.verify":
            await _verify()
        else:
            await dr.on_stewardship(attested, result="confirmed", actor="human:bob")
    detail = e.value.to_detail()
    if admin:
        assert detail["reason"] == "too_many_spellings"
    else:
        assert detail.get("retry_after_s", 2) == 2 and "reason" not in detail
    assert world.records == []


@pytest.mark.parametrize("on_unread", ["skip", "refuse"])
async def test_an_attester_past_the_spellings_read_is_stored_where_no_user_is_erased(
    world: _World, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, on_unread: Any
) -> None:
    """Fails when an upgrade record whose actor is past the spellings read is refused or
    skipped in an org whose ledger holds no user erasure: no erasure could name the actor,
    so the record is stored as it is, on a request path and on a worker path."""
    monkeypatch.setattr(dr.aliases, "spellings", _past_the_read)
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread=on_unread)
    assert stored == _upgrade() and world.records == [_upgrade()]
    assert world.deleted == []


async def test_a_namespace_erasure_is_answered_before_an_attester_past_the_spellings_read(
    world: _World, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a running namespace erasure answers the 409 of an actor past the
    spellings read: the erasure ends, so the request path answers the retryable 503."""
    ledger.users = [_ANOTHER_USER]
    ledger.namespaces = [{"scope_type": "namespace", "scope_value": "ns"}]
    monkeypatch.setattr(dr.aliases, "spellings", _past_the_read)
    with pytest.raises(OverloadedError):
        await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert world.records == []


@pytest.mark.parametrize("on_unread", ["skip", "refuse"])
async def test_a_user_erasure_that_began_meanwhile_removes_the_record_of_an_attester_past_the_read(
    world: _World, ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, on_unread: Any
) -> None:
    """Fails when the read after the insert leaves the record of an actor past the
    spellings read stored beside a user erasure that began since the first read: the
    record is deleted, a request path answers 409 `too_many_spellings` and a worker path
    skips it."""
    ledger.later_users = [_ANOTHER_USER]
    monkeypatch.setattr(dr.aliases, "spellings", _past_the_read)
    if on_unread == "skip":
        stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="skip")
        assert stored is None
    else:
        with pytest.raises(PreconditionFailedError) as e:
            await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
        assert e.value.extra["reason"] == "too_many_spellings"
    assert world.deleted == [[_upgrade().review_id]] and world.records == []
    # The second read reaches back to the first read's start, not the ledger's.
    assert [since for _ns, since in ledger.calls[2:]] == [ledger.calls[1][1]] * 2


async def test_a_process_attestation_is_stored_as_is_during_a_persons_erasure(
    world: _World, ledger: _Ledger
) -> None:
    ledger.users = [{"scope_type": "user_id", "scope_value": "ci-bot"}]
    check = _upgrade("process:ci-bot")
    stored = await dr.persist_adopted("o", "ns", _decision(), check, on_unread="refuse")
    assert stored is not None and stored.actor == "process:ci-bot"


def test_the_gate_names_the_migration_that_creates_the_table() -> None:
    from pathlib import Path

    from server.memory.domain.review_state import DECISION_REVIEW_MIGRATION

    (sql,) = Path("schemas/migrations").glob(f"{DECISION_REVIEW_MIGRATION}_*.sql")
    text = sql.read_text()
    assert "CREATE TABLE IF NOT EXISTS loom.decision_reviews" in text
    assert "`fields` Array(LowCardinality(String))" in text
    assert "INDEX idx_at_minmax at TYPE minmax GRANULARITY 1" in text


def test_a_record_holds_names_only() -> None:
    ident = {"namespace": "ns", "agent": "a", "memory_key": "k"}
    kw: dict[str, Any] = dict(
        at=T0,
        review_id="r",
        via="decision.review",
        actor="human:A@X",
        sha_before=SHA,
        sha_after=SHA,
        reviewed_version=7,
    )
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="correct", fields=("a whole sentence",), **kw)
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="correct", fields=("as_admin",), **kw)
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="confirm", fields=("outcome",), **kw)
    row = store.record_row("o", ident, MID, action="correct", fields=("outcome",), **kw)
    assert row["actor"] == "human:a@x" and store.record_of(row).fields == ("outcome",)
    assert row["reviewed_version"] == 7
    erased = store.record_row("o", ident, MID, action="confirm", **{**kw, "actor": ERASED})
    assert erased["actor"] == ERASED


async def test_a_ready_fleet_is_cached_and_a_fleet_behind_never(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return world.fleet

    monkeypatch.setattr(dr.machines, "fleet_at", fleet_at)
    world.fleet = False
    assert not await dr.review_fleet_ready() and not await dr.review_fleet_ready()
    world.fleet = True
    assert await dr.review_fleet_ready() and await dr.review_fleet_ready()
    assert len(asked) == 3


async def shadow_decision(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *records: tuple[Any, ...],
    attested_by: str = "",
    attested_at: datetime = T0,
    unheld: tuple[str, ...] = (),
    reach_removed: tuple[str, ...] = (),
) -> tuple[MemoryRow, KeptCH]:
    """A decision stored in its namespace's derived shadow at version 200 under the set 7,
    which the caller reads, whose key held version 100 of the same text under the set 8,
    which the caller does not, with `records` of its content (the version each was made
    on, 0 for one a build before migration 535 stored, its actor, action and time, and
    optionally its `via` and the id it `withdraws`; an `upgrade` record takes the id
    `adopted` gives one), read and stored by the store's own statements on clickhouse-local,
    where the history's statement reads each version's status (both `active`).
    With `attested_by`, the head's attestation columns name that actor at its content and
    `attested_at`, as the projection of an older build, or a share or relabel of a kept
    version, writes them. With `unheld`, the caller does not hold those removal entries of
    the namespace; with `reach_removed`, version 200 and the head carry those removal
    entries. The head, and the store."""
    shadow = shadow_of("ns")
    attested = (
        {"verified_by": attested_by, "verified_sha256": SHA, "verified_at": attested_at}
        if attested_by
        else {}
    )
    head = _decision(
        namespace=shadow,
        version=200,
        label_set_id=7,
        input_namespaces=["r1#0"],
        reach_removed=reach_removed,
        **attested,
    )
    kept = KeptCH(path, ddl("memory_versions"), ddl("decision_reviews"))
    ident = {"namespace": shadow, "agent": head.agent, "memory_key": head.memory_key}
    stored = {**ident, "org": "o", "user_id": "-", "session_id": "-", "memory_id": MID}
    stored |= {"memory_type": "decision", "value": VALUE, "content_sha256": SHA}
    await kept.insert(
        "loom.memory_versions",
        [
            {**stored, "version": 100, "label_set_id": 8, "input_namespaces": ["r1#0"]},
            {
                **stored,
                "version": 200,
                "label_set_id": 7,
                "input_namespaces": ["r1#0"],
                "reach_removed": list(reach_removed),
            },
        ],
    )
    rows = []
    for version, actor, action, at, *more in records:
        over: dict[str, str] = more[0] if more else {}
        via = over.get("via", "decision.review")
        review_id = (
            upgrade_review_id(MID, SHA, actor, at) if via == "upgrade" else f"{action}-{version}"
        )
        rows.append(
            store.record_row(
                "o",
                ident,
                MID,
                at=at,
                review_id=review_id,
                action=action,
                via=via,
                actor=actor,
                sha_before=SHA,
                sha_after=SHA,
                reviewed_version=version,
                withdraws=over.get("withdraws", ""),
            )
        )
    await _INSERT_RECORDS(rows, ch=kept)
    scope = LabelScope(
        targets=("ns",),
        shadows={shadow: (7,)},
        loaded={shadow: frozenset({7, 8})},
        unheld={"ns": unheld} if unheld else {},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(store, "records_of", _RECORDS_OF)
    monkeypatch.setattr(store, "insert_records", _INSERT_RECORDS)
    monkeypatch.setattr(store, "_default_client", lambda: kept)

    async def status_at_version(row: MemoryRow, version: int) -> str:
        return await history.status_at_version(row, version, ch=kept)

    monkeypatch.setattr(dr, "status_at_version", status_at_version)
    return head, kept


async def past_the_limit(kept: KeptCH, head: MemoryRow) -> None:
    """Records of version 100 of `shadow_decision`'s head, one confirm by each of
    MAX_RECORDS_PER_DECISION people, which take the decision past the record limit among
    every record of its id and are no record its caller reads."""
    ident = {"namespace": head.namespace, "agent": head.agent, "memory_key": head.memory_key}
    rows = [
        store.record_row(
            "o",
            ident,
            MID,
            at=T0,
            review_id=f"past-{i}",
            action="confirm",
            via="decision.review",
            actor=f"human:p{i}@x",
            sha_before=SHA,
            sha_after=SHA,
            reviewed_version=100,
        )
        for i in range(store.MAX_RECORDS_PER_DECISION)
    ]
    await _INSERT_RECORDS(rows, ch=kept)


async def stored_records(kept: KeptCH) -> list[tuple[str, str, int]]:
    """Each stored record's action, actor and version, oldest first."""
    rows = await kept.query_all(
        "SELECT action, actor, reviewed_version FROM loom.decision_reviews ORDER BY at"
    )
    return [(r["action"], r["actor"], int(r["reviewed_version"])) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_status_of_a_version_is_read_as_the_caller_s_label_scope_reads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The status the history holds for a version of a shadow-stored decision
    (`shadow_decision`, with a rejected version 150 under the set the caller reads), on
    clickhouse-local: versions 200 and 150 answer theirs; version 100, under a set the
    caller does not read, and a version the history does not hold answer nothing. Fails
    when the statement reads the key's versions under no label condition, which answers
    version 100's status."""
    head, kept = await shadow_decision(monkeypatch, tmp_path)
    ident = {"org": "o", "namespace": head.namespace, "agent": head.agent, "user_id": "-"}
    ident |= {"session_id": "-", "memory_key": head.memory_key, "memory_id": MID}
    content = {"memory_type": "decision", "value": VALUE, "content_sha256": SHA}
    await kept.insert(
        "loom.memory_versions",
        [{**ident, **content, "version": 150, "label_set_id": 7, "status": "rejected"}],
    )
    statuses = [await dr.status_at_version(head, v) for v in (200, 150, 100, 300)]
    assert statuses == ["active", "rejected", "", ""]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_status_of_a_version_is_read_at_the_row_s_own_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The namespace and its derived shadow hold the same key, id and version 150 with
    different statuses, as a person's kept version keeps the shared row's id at the same
    key under the other name (`shadow_decision`, on clickhouse-local): each row's read
    answers its own. Version 160 is stored under the namespace alone, and the shadow row's
    read of it answers nothing. Fails when the statement matches the key and id under
    every name the label condition reads, which answers the other row's status."""
    head, kept = await shadow_decision(monkeypatch, tmp_path)
    ident = {"org": "o", "agent": head.agent, "user_id": "-", "session_id": "-"}
    ident |= {"memory_key": head.memory_key, "memory_id": MID}
    content = {"memory_type": "decision", "value": VALUE, "content_sha256": SHA, "version": 150}
    await kept.insert(
        "loom.memory_versions",
        [
            {**ident, **content, "namespace": head.namespace, "label_set_id": 7},
            {**ident, **content, "namespace": "ns", "label_set_id": 0, "status": "rejected"},
            {**ident, **content, "namespace": "ns", "label_set_id": 0, "version": 160},
        ],
    )
    other = head.model_copy(update={"namespace": "ns", "label_set_id": 0})
    assert [await dr.status_at_version(r, 150) for r in (head, other)] == ["active", "rejected"]
    assert [await dr.status_at_version(r, 160) for r in (head, other)] == ["", "active"]


@pytest.mark.parametrize(
    ("journal", "delivered", "status"),
    [("rejected", None, "rejected"), (None, {"status": "rejected"}, "rejected"), (None, None, "")],
    ids=["journal", "below_the_floor", "neither"],
)
async def test_under_postgres_a_version_the_journal_lacks_is_read_from_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
    journal: str | None,
    delivered: dict[str, Any] | None,
    status: str,
) -> None:
    """Under the Postgres memory authority the journal answers a version's status first;
    a version it no longer holds, below its namespace's floor, is read from ClickHouse's
    history, and one neither holds answers nothing. Fails when a journal miss answers
    nothing without reading ClickHouse, or when ClickHouse is read where the journal
    answered."""
    asked: list[tuple[Any, str, int]] = []
    sent: list[dict[str, Any]] = []

    async def status_at_version(key: Any, memory_id: str, version: int) -> str | None:
        asked.append((key, memory_id, version))
        return journal

    class _History:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
            sent.append(params)
            return delivered

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg_memory.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "status_at_version", status_at_version)
    row = _decision()
    assert await history.status_at_version(row, 100, ch=_History()) == status
    assert asked == [(("o", "ns", row.agent, "-", "-", row.memory_key), MID, 100)]
    assert [(p["ns"], p["version"]) for p in sent] == ([] if journal else [("ns", 100)])


async def test_under_postgres_a_version_s_status_is_read_from_the_journal_under_the_label_condition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The journal's revision of a shadow-stored decision at a version, read by the row's
    own key, id and version under the label condition of the namespace's scope over the
    payload's row, answers its status; none answers None. Fails when the journal read
    takes no label condition, or names the key or the version otherwise."""
    shadow = shadow_of("ns")
    scope = LabelScope(targets=("ns",), shadows={shadow: (7,)}, loaded={shadow: frozenset({7, 8})})
    sent: list[tuple[str, tuple[Any, ...]]] = []
    found: list[dict[str, Any] | None] = [{"status": "rejected"}, None]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        sent.append((sql, args))
        return found.pop(0)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg_memory.pg, "fetchrow", fetchrow)
    key = ("o", shadow, "a", "-", "-", "k")
    assert [await pg_memory.status_at_version(key, MID, 200) for _ in "ab"] == ["rejected", None]
    sql, args = sent[0]
    assert "(namespace, agent, user_id, session_id, memory_key) = ($2, $3, $4, $5, $6)" in sql
    assert "memory_id = $7 AND version = $8" in sql
    assert args[:8] == ("o", shadow, "a", "-", "-", "k", UUID(MID), 200)
    # The shadow's rows only under the set the caller reads, from the payload's row.
    assert "(payload->'row')->>'label_set_id'" in sql and [7] in args[8:]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_review_s_answer_folds_no_record_of_a_version_its_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Another person marked version 100 of a shadow-stored decision (`shadow_decision`) wrong,
    and a person confirmed version 200. The review's answer folds that confirmation alone,
    on clickhouse-local. Fails when the answer reads the decision's records with no
    `apart`, which folds every record of its id and serves the other person's mark."""
    later = T0 + timedelta(hours=1)
    head, _kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (100, "human:mal@x", "reject", T0),
        (200, "human:ana@x", "confirm", later),
    )

    async def head_of(org: str, ns: str, mid: str, *, for_write: bool = False) -> MemoryRow:
        return head

    monkeypatch.setattr(dr, "_head", head_of)
    out = await dr._answer(head, [], None, changed=False, sha=SHA, action="reject", reopening=False)
    assert out.confirmation.state == "confirmed"
    assert [b.actor for b in out.confirmation.by] == ["human:ana@x"]
    assert out.confirmation.marked_wrong is None


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("op", ["verify", "steward"])
@pytest.mark.parametrize("via", ["decision.review", "upgrade"])
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_confirm_again_is_recorded_where_the_earlier_one_does_not_fold(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str, via: str, earlier: int
) -> None:
    """Ben confirmed the content of a shadow-stored decision (`shadow_decision`) on a version
    the caller does not read, or through a build that stored no version, and the head's
    attestation columns still name him: no answer folds that confirm, only the columns, so
    memory.verify and stewardship.review of the decision by Ben record a new one, made on
    the version they act on. The earlier one is a confirm, or the upgrade record a review
    stored for those columns, whose id is the one the answer's adopted record takes. Fails
    when the repeat is decided on every record of the id, which finds the earlier one, or
    on the upgrade record the answer adopts for the columns, which no record the read
    holds is, and records nothing."""
    ben = "human:ben@x"
    head, kept = await shadow_decision(
        monkeypatch, tmp_path, (earlier, ben, "confirm", T0, {"via": via}), attested_by=ben
    )
    world.heads[MID] = head
    if op == "verify":
        plan = await dr.on_verify(head, actor=ben, revoke=False, sha=SHA)
        assert plan.projection.actor == ben
    else:
        assert not await dr.on_stewardship(head, result="confirmed", actor=ben)
    assert await stored_records(kept) == [("confirm", ben, earlier), ("confirm", ben, 200)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_stewards_request_for_evidence_is_recorded_where_the_earlier_one_does_not_fold(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int
) -> None:
    """A steward asked for evidence on a shadow-stored decision (`shadow_decision`) on a
    version the caller does not read, or through a build that stored no version: no read
    folds that request, so the steward's request again is recorded, made on the version
    they review. Fails when whether a request stands is decided on every record of the id,
    which finds the earlier one and records nothing."""
    steward = "human:steward@x"
    head, kept = await shadow_decision(
        monkeypatch, tmp_path, (earlier, steward, "needs_evidence", T0)
    )
    world.heads[MID] = head
    assert not await dr.on_stewardship(head, result="needs_evidence", actor=steward)
    assert await stored_records(kept) == [
        ("needs_evidence", steward, earlier),
        ("needs_evidence", steward, 200),
    ]


# What a shadow-stored decision's review writes, folded from the records every reader of
# its head reads: the ones made on the head's version or on a version of its row key
# under its label set.

BEN = "human:ben@x"
ANA = "human:ana@x"
CARL = "human:carl@x"


ENTRY = "hr#3:declassified"
# Removal entries the caller holds.
HEAD_ENTRY = "hr#4:declassified"
HELD_ENTRY = "hr#5:declassified"


async def _record_on(
    kept: KeptCH,
    head: MemoryRow,
    version: int,
    actor: str,
    action: str,
    *,
    user_id: str = "-",
    removed: tuple[str, ...] = (),
    at: datetime = T0,
    withdraws: str = "",
) -> None:
    """A record of `action` by `actor` at `at` made on version `version` of the head's id
    under its label set, on the head's row key or, with `user_id`, on a person's version
    beside the shared one, that version carrying the removal entries `removed`, with that
    version in the history; a withdraw takes back the record `withdraws`."""
    ident = {"namespace": head.namespace, "agent": head.agent, "memory_key": head.memory_key}
    ident |= {"user_id": user_id, "session_id": "-"}
    content = {"memory_type": "decision", "value": VALUE, "content_sha256": SHA}
    stored = {**ident, **content, "org": "o", "memory_id": MID, "version": version}
    await kept.insert(
        "loom.memory_versions",
        [{**stored, "label_set_id": 7, "reach_removed": list(removed)}],
    )
    row = store.record_row(
        "o",
        ident,
        MID,
        at=at,
        review_id=f"{action}-{version}",
        action=action,
        via="memory.verify",
        actor=actor,
        sha_before=SHA,
        sha_after=SHA,
        reviewed_version=version,
        withdraws=withdraws,
    )
    await _INSERT_RECORDS([row], ch=kept)


async def _hidden_world(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    hidden: str,
    *records: tuple[Any, ...],
    head_removed: tuple[str, ...] = (),
) -> tuple[MemoryRow, KeptCH]:
    """`shadow_decision` with `records`, version 200 and the head carrying the removal
    entries `head_removed`, and with Ben's confirm of its content where no reader of
    version 200 reads it (`hidden`): on version 100, stored under another label set than
    the head's; through a build that stored no version; on a version of another row key of
    the id; on version 150 under the head's label set, which carries a removal entry
    version 200 does not and the caller does not hold; or nowhere ("none")."""
    earlier = {
        "other_label_set": [(100, BEN, "confirm", T0)],
        "older_build": [(0, BEN, "confirm", T0)],
    }
    unheld = (ENTRY,) if hidden == "removal_entry" else ()
    head, kept = await shadow_decision(
        monkeypatch,
        path,
        *earlier.get(hidden, []),
        *records,
        unheld=unheld,
        reach_removed=head_removed,
    )
    if hidden == "other_row_key":
        await _record_on(kept, head, 300, BEN, "confirm", user_id="ben")
    if hidden == "removal_entry":
        await _record_on(kept, head, 150, BEN, "confirm", removed=(ENTRY,))
    return head, kept


HIDDEN = ["none", "other_label_set", "older_build", "other_row_key", "removal_entry"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_verify_projects_no_confirm_the_head_s_readers_do_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str
) -> None:
    """Ben confirmed the content of a shadow-stored decision where no reader of its head
    reads that confirm (`_hidden_world`). Ana's memory.verify of version 200 projects her
    own confirmation onto the head, as it does with no record of Ben's. Fails when the
    projection folds every record of the id, which projects Ben, the earlier confirmer,
    into the `verified_by` every reader of version 200 is served."""
    head, _kept = await _hidden_world(monkeypatch, tmp_path, hidden)
    world.heads[MID] = head
    plan = await dr.on_verify(head, actor=ANA, revoke=False, sha=SHA)
    assert (plan.projection.actor, plan.write) == (ANA, True)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_revoke_clears_nothing_its_caller_does_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str
) -> None:
    """Only Ben's confirm, which no reader of version 200 reads (`_hidden_world`), stands at
    the content of a shadow-stored decision whose attestation columns are empty. Ana's
    revoke records nothing and writes nothing, so memory.verify answers that there was
    nothing to revoke, as it does with no record of Ben's. Fails when whether a
    confirmation stands is decided over every record of the id, which stores a `cleared`
    record and answers the revoke as made."""
    head, kept = await _hidden_world(monkeypatch, tmp_path, hidden)
    world.heads[MID] = head
    before = await stored_records(kept)
    plan = await dr.on_verify(head, actor=ANA, revoke=True, sha=SHA)
    assert (plan.write, await stored_records(kept)) == (False, before)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("result", ["correction_requested", "needs_evidence"])
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_stewards_result_clears_nothing_its_caller_does_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str, result: str
) -> None:
    """As above, a steward's correction request or request for evidence on the decision
    records no `cleared`, as with no record of Ben's: no confirmation the steward reads
    stands. Fails when it is decided over every record of the id."""
    head, kept = await _hidden_world(monkeypatch, tmp_path, hidden)
    world.heads[MID] = head
    writes = _writes(monkeypatch)
    before = await stored_records(kept)
    assert not await dr.on_stewardship(head, result=result, actor=CARL)
    added = (await stored_records(kept))[len(before) :]
    asked = [("needs_evidence", CARL, 200)] if result == "needs_evidence" else []
    assert (added, writes) == (asked, [])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("op", ["verify", "steward", "steward_correction"])
@pytest.mark.parametrize("hidden", [False, True], ids=["none", "past_the_limit"])
async def test_records_the_caller_does_not_read_take_no_part_in_the_record_limit(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    op: str,
    hidden: bool,
) -> None:
    """A shadow-stored decision holds one record its caller reads, Carl's confirm of version
    200, and, past the record limit (2 here), records of version 100, under another label
    set than the head's. Ana's memory.verify and stewardship.review confirm it, and Carl
    stays the projected confirmer; a steward's correction request clears Carl's confirm
    and its projection, which no memory.verify follows, finds the empty columns agreeing;
    each as with no record of version 100. Fails when the limit counts every record of
    the id, which refuses the review 422 `review_history_full`, or when the projection
    reads them again and gives up past it."""
    monkeypatch.setattr(store, "MAX_RECORDS_PER_DECISION", 2)
    later = T0 + timedelta(hours=1)
    unread = (
        [(100, BEN, "confirm", T0), (100, BEN, "withdraw", T0, {"withdraws": "confirm-100"})]
        if hidden
        else []
    )
    head, kept = await shadow_decision(
        monkeypatch, tmp_path, *unread, (200, CARL, "confirm", later)
    )
    world.heads[MID] = head
    writes = _writes(monkeypatch)
    if op == "verify":
        plan = await dr.on_verify(head, actor=ANA, revoke=False, sha=SHA)
        assert plan.projection.actor == CARL
    elif op == "steward":
        assert not await dr.on_stewardship(head, result="confirmed", actor=ANA)
    else:
        assert not await dr.on_stewardship(head, result="correction_requested", actor=ANA)
        assert (await stored_records(kept))[-1] == ("cleared", ANA, 200)
        assert writes == [] and "projection of" not in caplog.text
        return
    assert (await stored_records(kept))[-1] == ("confirm", ANA, 200)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("past", [False, True], ids=["within_the_limit", "past_the_limit"])
async def test_a_moved_head_is_projected_again_from_the_records_read_with_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, past: bool
) -> None:
    """Carl confirmed version 200 of a shadow-stored decision, whose empty attestation
    columns do not name him yet, and past the record limit among every record of its id
    the rest are on version 100, under another label set (`past_the_limit`). The
    projection's first write finds the head moved: it reads the head again with every
    record of the id and then the records every reader of the head reads, and its second
    write projects Carl from those without reading them a third time. Fails when the
    reread folds every record of the id, which raises RecordsTooMany past the limit, or
    when the next attempt reads the head-set records again."""
    head, kept = await shadow_decision(monkeypatch, tmp_path, (200, CARL, "confirm", T0))
    if past:
        await past_the_limit(kept, head)
    world.heads[MID] = head
    head_set: list[bool] = []

    async def records_of(org: str, pairs: Any, **kw: Any) -> store.RecordsRead:
        head_set.append(bool(kw.get("head_set")))
        return await _RECORDS_OF(org, pairs, **kw)

    monkeypatch.setattr(store, "records_of", records_of)
    writes = _writes(monkeypatch, HeadMoved("moved"))
    assert await dr.sync_projection(head, [], cause="t", caller="human:x") == 201
    assert ([w["actor"] for w in writes], head_set) == ([CARL, CARL], [True, False, True])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_verify_of_a_shadow_stored_decision_reads_its_head_again_as_its_caller_reads_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ana verifies a shadow-stored decision (`shadow_decision`) whose id Ben's kept version
    also holds, at his user id, a later version under a label set Ana does not read. Both
    reads of the head, the one that finds it and the one under the lease, go through the
    store's read by id on clickhouse-local and the request's loader: the second names the
    shadow the row is stored in, whose scope is the namespace's, narrowed to the shadow.
    It finds the row Ana was served, and her confirmation is projected onto it. Fails when
    the shadow's own name is read under a scope of its own, which keeps Ben's version,
    answers it as the newest, and so answers the decision as missing, or refuses the
    request."""
    from server.auth import namespace_labels
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as memory_repo
    from server.memory.store import reads

    head, kept = await shadow_decision(monkeypatch, tmp_path)
    kept.create(ddl("memory"))
    served = memory_repo.build_memory_version_row(head)
    bens = {**served, "user_id": "ben@x", "version": 300, "label_set_id": 8}
    bens["input_namespaces"] = ["r1#0", label_scope.kept_entry("ben@x")]
    await kept.insert("loom.memory", [served, bens])
    # The head as the store answers it, which the write's fence reads again.
    at_key = (head.agent, "-", "-", head.memory_key)
    stored = await reads.get_by_id(
        MID, org="o", namespace=head.namespace, scope=WHOLE_NAMESPACE, ch=kept, at_key=at_key
    )
    assert stored is not None and stored.version == 200
    ch = _wire(monkeypatch, stored)
    monkeypatch.setattr(memory_repo, "get_by_id", reads.get_by_id)
    monkeypatch.setattr(reads, "_default_client", lambda: kept)
    asked: list[tuple[str, ...] | None] = []

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def with_shadows(org: str, scope: LabelScope) -> LabelScope:
        # The sets of `shadow_decision`'s caller: 7 of the namespace's shadow, not 8.
        asked.append(scope.targets)
        shadow = shadow_of("ns")
        if scope.targets != ("ns",):
            return scope
        return replace(scope, shadows={shadow: (7,)}, loaded={shadow: frozenset({7, 8})})

    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    world.heads[MID] = head
    set_current_auth(_token("ana@x"))
    out = await _verify(if_match_sha256=SHA)
    assert (out.found, out.changed, out.verified_by) == (True, True, ANA)
    row = _written(ch)
    assert (row["namespace"], row["user_id"], row["verified_by"]) == (head.namespace, "-", ANA)
    assert asked == [("ns",)]
