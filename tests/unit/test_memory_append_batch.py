"""Atomic episodic appends keep every occurrence or refuse the whole request."""

from __future__ import annotations

import copy
import json
from contextvars import ContextVar
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.core import idempotency, label_scope, naming, pg_lease
from server.core.errors import (
    BackendUnavailableError,
    DerivationPendingError,
    LabelTooWideError,
    NotFoundError,
    OverloadedError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.core.pg import PostgresUnavailableError
from server.memory import store as memory_repo
from server.memory.api.models_bulk import MemoryAppendBatchInput
from server.memory.api.models_labels import KeptIn
from server.memory.app import blacklist_guard, bulk_rows, bulk_set, run_reads
from server.memory.domain.labels import ItemEntry, ItemEvidence, LabelSet, Resolved
from server.memory.store import identity_key, pg_held, pg_memory, pg_publish
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_rows import memory_head


def _input(*pairs: tuple[str, Any], user_id: str = "u", **fields: Any) -> MemoryAppendBatchInput:
    return MemoryAppendBatchInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id=user_id,
        session_id="s",
        entries=[{"memory_key": key, "value": value} for key, value in pairs],
        **fields,
    )


def _head(*, tombstoned: bool = False) -> Any:
    return memory_head(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        memory_key="second",
        memory_type="episodic",
        value=json.dumps({"role": "user", "content": "old"}),
        memory_id="11111111-1111-1111-1111-111111111111",
        version=1,
        tombstoned_at=datetime(2025, 1, 2, tzinfo=UTC) if tombstoned else None,
    )


class _Authority:
    """Storage seams; preparation, verdicts and commit admission remain real.

    The commit stand-in applies the handler's locked-head callback to the whole
    batch before recording any row. It does not qualify Postgres transactions.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch = RecordingCH()
        self.lookup: dict[Any, Any] = {}
        self.locked_heads: dict[Any, dict[str, Any]] = {}
        self.rows: dict[Any, dict[str, Any]] = {}
        self.commits: list[pg_memory.Committed] = []
        self.commit_attempts = 0
        self.publication_error: BaseException | None = None
        self.lookup_error: BaseException | None = None
        self.checked_values: list[str] = []
        self.refused_value: str | None = None
        self.clock = ManualClock(t=100.0)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(bulk_rows.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(bulk_set, "get_client", lambda: self.ch)
        monkeypatch.setattr(bulk_rows, "writer_actor", lambda: "process:append-test")
        self.embedder = Mock(side_effect=AssertionError("an episodic append used an embedder"))
        monkeypatch.setattr(bulk_set, "get_embedder", self.embedder)
        monkeypatch.setattr(
            bulk_set,
            "_bulk_identity_dupes",
            AsyncMock(side_effect=AssertionError("identity dedup")),
        )
        monkeypatch.setattr(
            bulk_set,
            "_bulk_resolve_entities",
            AsyncMock(side_effect=AssertionError("entity lookup")),
        )
        monkeypatch.setattr(pg_memory, "capture", AsyncMock(return_value=({}, 0)))
        monkeypatch.setattr(pg_held, "held_keys", AsyncMock(return_value=set()))
        monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", self.read_heads)
        monkeypatch.setattr(blacklist_guard, "find_match", self.find_match)
        monkeypatch.setattr(blacklist_guard, "note_hit", AsyncMock())
        monkeypatch.setattr(bulk_set, "_bulk_mark_same_key", AsyncMock())
        monkeypatch.setattr(bulk_set, "_bulk_intra_batch_pairs", AsyncMock(return_value=[]))
        monkeypatch.setattr(bulk_set, "_bulk_follow_ups", AsyncMock())
        monkeypatch.setattr(bulk_set, "_fence_and_announce", AsyncMock())
        monkeypatch.setattr(bulk_set.after_write, "index_late_rows", Mock())
        monkeypatch.setattr(pg_publish, "commit", self.commit)
        monkeypatch.setattr(pg_publish, "publish", self.publish)

    async def read_heads(self, keys: Any, **_: Any) -> dict[Any, Any]:
        if self.lookup_error is not None:
            raise self.lookup_error
        return {key: self.lookup[key] for key in keys if key in self.lookup}

    async def find_match(self, *, value: str, **_: Any) -> Any:
        self.checked_values.append(value)
        if value == self.refused_value:
            return blacklist_guard.BlacklistPattern(
                "pattern", "test", "personal", "blocked", "substring", "namespace", ""
            )
        return None

    async def commit(
        self,
        rows: list[dict[str, Any]],
        *,
        targets: list[int],
        admission: pg_memory.Admission,
        idempotent: bool,
        documents: list[dict[str, Any]],
        carry_held: bool,
        supersedes_held: list[Any],
    ) -> pg_memory.Committed:
        self.commit_attempts += 1
        assert idempotent
        assert not documents  # an episodic append embeds nothing to stage
        assert carry_held and supersedes_held == []  # a write held since the read lands over it
        assert admission.recheck is not None
        for key in [*map(identity_key, rows), *admission.head_keys]:
            admission.recheck(key, self.locked_heads.get(key))
        stored = copy.deepcopy(rows)
        committed = pg_memory.Committed(
            rows=stored,
            audits=[],
            seqs=[(row["org"], row["namespace"], i + 1) for i, row in enumerate(stored)],
            targets=targets,
        )
        self.commits.append(committed)
        self.rows.update({identity_key(row): copy.deepcopy(row) for row in stored})
        return committed

    async def publish(self, committed: pg_memory.Committed, **_: Any) -> None:
        assert committed is self.commits[-1]
        if self.publication_error is not None:
            raise self.publication_error


@pytest.fixture
def authority(monkeypatch: pytest.MonkeyPatch) -> _Authority:
    return _Authority(monkeypatch)


@pytest.mark.asyncio
async def test_unsupported_authority_refuses_before_preparation_or_provider_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    prepare = AsyncMock(side_effect=AssertionError("append preparation started"))
    client = Mock(side_effect=AssertionError("append acquired a client"))
    embedder = Mock(side_effect=AssertionError("append acquired an embedder"))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", prepare)
    monkeypatch.setattr(bulk_set, "get_client", client)
    monkeypatch.setattr(bulk_set, "get_embedder", embedder)

    with pytest.raises(ValidationError, match="Postgres"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    prepare.assert_not_awaited()
    client.assert_not_called()
    embedder.assert_not_called()


@pytest.mark.asyncio
async def test_equal_values_under_fresh_keys_remain_two_complete_occurrences(
    authority: _Authority,
) -> None:
    value = {"role": "user", "content": "hello", "metadata": {"sequence": [1, 2]}}
    result = await bulk_set.handle_memory_append_batch(_input(("first", value), ("second", value)))

    assert len(authority.commits) == 1
    committed = authority.commits[0]
    assert [r.memory_key for r in result.written] == ["first", "second"]
    assert all(r.version > 0 for r in result.written)
    assert len({r.memory_id for r in result.written}) == 2
    assert len(authority.rows) == 2
    for row, written in zip(committed.rows, result.written, strict=True):
        assert authority.rows[identity_key(row)] == row
        assert json.loads(row["value"]) == value
        assert json.loads(row["value_json"]) == value
        assert row["memory_type"] == "episodic"
        assert (row["org"], row["namespace"], row["agent"], row["user_id"], row["session_id"]) == (
            "test",
            "personal",
            "cursor",
            "u",
            "s",
        )
        assert row["version"] == written.version
        assert row["memory_id"] == written.memory_id
        assert row["source_class"] == "asserted"
        assert row["actor"] == "process:append-test"
        assert row["tombstoned_at"] is None
    assert committed.targets == [pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW] * 2
    assert [(r.label_checked, r.input_namespaces, r.withheld) for r in result.written] == [
        (True, [], None)
    ] * 2
    assert authority.ch.calls == []
    authority.embedder.assert_not_called()


@pytest.mark.asyncio
async def test_a_refused_second_entry_never_commits_the_valid_first_entry(
    authority: _Authority,
) -> None:
    authority.refused_value = json.dumps("blocked")

    with pytest.raises(ValidationError, match="refused an entry"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "blocked")))

    assert authority.checked_values == [json.dumps("hello"), json.dumps("blocked")]
    assert authority.commit_attempts == 0
    assert authority.rows == {}
    assert authority.ch.calls == []


@pytest.mark.asyncio
async def test_duplicate_keys_are_refused_before_preparing_either_occurrence(
    authority: _Authority,
) -> None:
    with pytest.raises(ValidationError, match="distinct keys"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("first", "again")))

    assert authority.checked_values == []
    assert authority.commit_attempts == 0
    assert authority.rows == {}


# A restricted item the request read, the id of its item set, the target's shadow, and the
# writer identity a withheld append is kept for.
ITEM = ItemRef("acl-1", "https://docs.example.com/1")
ITEM_SET = 7
SHADOW = naming.shadow_of("personal")
WRITER = "ses:s1"


class _Settled:
    """The request read `ITEM`, and its per-item reads settle the append as `outcome`
    (`labels._settle`; the server's own settle for None): kept for the person p1, labelled
    for the readers every item's list admits, which are all the target's, labelled for a
    writer with no person who asked for `kept` (`no_person`), withheld for that writer's
    identity `WRITER`, or refused past the kept limit. Its item set is `ITEM_SET`, and the
    label state the append stores before its rows is recorded in `stored`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, outcome: str | None = "kept") -> None:
        self.outcome = outcome
        self.stored: list[tuple[str, str, LabelSet]] = []
        labels = bulk_set.labels
        entry = ItemEntry(ITEM, "p1", "", "", datetime(2026, 1, 1), "wid:ses:s")
        principal = SimpleNamespace(family="f", token_id="", rule="person", kind="person")

        async def item_reads(ctx: Any, p: Any) -> ItemEvidence:
            return ItemEvidence(entries=(entry,))

        async def item_set_for(org: str, items: Any) -> int:
            return ITEM_SET

        async def account_handle(org: str, person: str) -> str:
            return person

        async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
            self.stored.append((org, target, label))

        monkeypatch.setattr(labels.run_reads, "principal", lambda _auth: principal)
        monkeypatch.setattr(labels.run_reads, "writer_key", lambda *_: f"wid:{WRITER}")
        monkeypatch.setattr(labels, "_item_reads", item_reads)
        if outcome is not None:
            monkeypatch.setattr(labels, "_settle", self.settle)
        monkeypatch.setattr(labels, "item_set_for", item_set_for)
        monkeypatch.setattr(labels.aliases, "account_handle", account_handle)
        monkeypatch.setattr(labels, "record_write", record_write)

    async def settle(self, ctx: Any, items: Any, *_: Any) -> Resolved:
        if self.outcome == "kept":
            return Resolved("kept", items, "p1", "derived_from_mirror", kept_in=(ctx.target, "p1"))
        if self.outcome == "labelled":
            return Resolved(
                "labelled", items, "p1", "derived_from_mirror", by_readers=True, outside=0
            )
        if self.outcome == "no_person":
            return Resolved("labelled", items, "", "derived_from_mirror", "no_person")
        if self.outcome == "withheld":
            kept_in = (ctx.target, ctx.user_id)
            return Resolved("withheld", items, "", "per_item_label_too_wide", kept_in=kept_in)
        return Resolved("refused", items, "p1")


@pytest.fixture
def settled(authority: _Authority, monkeypatch: pytest.MonkeyPatch) -> _Settled:
    return _Settled(monkeypatch)


@pytest.mark.asyncio
async def test_an_append_kept_for_its_person_is_stored_whole_in_the_shadow_under_them(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append drawn from restricted items is stored for every reader of the
    namespace, split, or answered as stored there: its keys are new and its item reads are
    the request's, so the whole batch is kept for its person, in one commit, each row in
    the target's derived shadow under the person's user with the label set that carries
    the items, stored right before it, and each written row answers its checked label's
    entries and `withheld` with `kept_in`."""
    out = await bulk_set.handle_memory_append_batch(
        _input(("first", "hello"), ("second", "bye"), user_id="-")
    )

    (committed,) = authority.commits
    (stored,) = settled.stored
    entries = (label_scope.kept_entry("p1"),)
    assert stored[:2] == ("test", "personal") and stored[2].entries == entries
    assert stored[2].item_set_id == ITEM_SET
    label_set = label_scope.label_identity(entries, ITEM_SET)
    assert [
        (r["memory_key"], r["namespace"], r["user_id"], r["label_set_id"], r["input_namespaces"])
        for r in committed.rows
    ] == [
        ("first", SHADOW, "p1", label_set, list(entries)),
        ("second", SHADOW, "p1", label_set, list(entries)),
    ]
    assert [r.version for r in out.written] == [r["version"] for r in committed.rows]
    for result in out.written:
        assert (result.label_checked, result.input_namespaces) == (True, list(entries))
        assert result.withheld is not None and result.withheld.reason == "derived_from_mirror"
        assert result.withheld.kept_in == KeptIn(namespace="personal", user_id="p1")
    assert out.applied is None


@pytest.mark.asyncio
async def test_an_append_every_reader_is_admitted_to_is_stored_labelled_under_its_user(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append whose items every reader of the target is admitted to is kept,
    stored unlabelled, or moved to another user: it is stored whole in the derived shadow
    with the items' label, under the request's user, and no row answers `withheld`."""
    settled.outcome = "labelled"
    out = await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "bye")))

    (committed,) = authority.commits
    label_set = label_scope.label_identity((), ITEM_SET)
    assert [(r["namespace"], r["user_id"], r["label_set_id"]) for r in committed.rows] == [
        (SHADOW, "u", label_set)
    ] * 2
    assert [(r.withheld, r.withheld_from_readers) for r in out.written] == [(None, None)] * 2


@pytest.mark.asyncio
async def test_a_kept_append_of_a_writer_with_no_person_is_labelled_and_says_so_once(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append that asked to be kept by a writer with no person is stored
    anywhere but labelled in the derived shadow under the request's user, or answered as
    served as sent: each row answers `withheld` for its labelled row, and the call answers
    `applied` once, `kept` served `labelled` for `no_person`."""
    settled.outcome = "no_person"
    out = await bulk_set.handle_memory_append_batch(
        _input(("first", "hello"), ("second", "bye"), per_item_outcome="kept")
    )

    (committed,) = authority.commits
    assert [(r["namespace"], r["user_id"]) for r in committed.rows] == [(SHADOW, "u")] * 2
    reasons = [r.withheld.reason if r.withheld is not None else None for r in out.written]
    assert reasons == ["derived_from_mirror"] * 2
    assert out.applied is not None
    assert [(a.field, a.requested, a.served, a.reason) for a in out.applied] == [
        ("per_item_outcome", "kept", "labelled", "no_person")
    ]


@pytest.mark.asyncio
async def test_a_withheld_append_is_kept_for_its_writer_identity_under_the_request_s_user(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append of a writer with no person, drawn from more items than
    `write_label_max_items`, is stored for the readers its items admit or moved to another
    user: it is stored whole in the derived shadow with its writer identity's kept entry,
    under the request's user, and each row answers `withheld` with that `kept_in`."""
    settled.outcome = "withheld"
    out = await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "bye")))

    (committed,) = authority.commits
    (stored,) = settled.stored
    entries = (label_scope.kept_entry(WRITER),)
    assert stored[2].entries == entries
    assert [(r["namespace"], r["user_id"], r["input_namespaces"]) for r in committed.rows] == [
        (SHADOW, "u", list(entries))
    ] * 2
    for result in out.written:
        assert result.withheld is not None
        assert result.withheld.reason == "per_item_label_too_wide"
        assert result.withheld.kept_in == KeptIn(namespace="personal", user_id="u")
    assert out.applied is None


@pytest.mark.asyncio
async def test_an_append_kept_for_a_person_its_user_id_does_not_name_is_refused_whole(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append kept for its person p1, whose request names another user, is
    stored under either: it is refused 422 `person_entry_user`, as memory.bulk_set refuses
    each such entry, before any check or commit, and stores no label state."""
    with pytest.raises(ValidationError) as refused:
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), user_id="u"))

    assert refused.value.to_detail()["reason"] == "person_entry_user"
    assert authority.checked_values == [] and authority.commit_attempts == 0
    assert settled.stored == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["personal", SHADOW])
@pytest.mark.parametrize("attributed", [False, True])
async def test_a_key_live_under_either_name_refuses_the_append(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch, name: str, attributed: bool
) -> None:
    """Fails when an append, stored in the target or in its derived shadow, writes a key
    that holds a version under either name, which would then hold two: its keys must be
    fresh under both, so the batch is refused whole before its commit, its label state
    stored neither."""
    settled = _Settled(monkeypatch) if attributed else None
    # A batch kept for p1 is stored under p1's user.
    user_id = "p1" if attributed else "u"
    authority.lookup[("test", name, "cursor", user_id, "s", "second")] = _head()

    with pytest.raises(ValidationError, match="must not already exist"):
        await bulk_set.handle_memory_append_batch(
            _input(("first", "hello"), ("second", "again"), user_id="-" if attributed else "u")
        )

    assert authority.commit_attempts == 0 and authority.rows == {}
    assert settled is None or settled.stored == []


@pytest.mark.asyncio
@pytest.mark.parametrize("attributed", [False, True])
async def test_a_key_created_under_its_other_name_before_the_commit_refuses_the_append(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch, attributed: bool
) -> None:
    """Fails when the commit of an append holds its keys to the namespace it stores them in
    alone: a version of a key created under the other name since the batch read it, in the
    target for a batch kept in the derived shadow and in the shadow for one stored in the
    target, is found under the commit's locks, and the batch is refused whole."""
    if attributed:
        _Settled(monkeypatch)
    other, user_id = ("personal", "p1") if attributed else (SHADOW, "u")
    authority.locked_heads[("test", other, "cursor", user_id, "s", "second")] = {"version": 2}

    with pytest.raises(ValidationError, match="must not already exist"):
        await bulk_set.handle_memory_append_batch(
            _input(("first", "hello"), ("second", "again"), user_id="-" if attributed else "u")
        )

    assert authority.commit_attempts == 1 and authority.commits == [] and authority.rows == {}


@pytest.mark.asyncio
async def test_an_append_past_the_kept_limit_is_refused_whole_before_any_check(
    authority: _Authority, settled: _Settled
) -> None:
    """Fails when an append whose items are more than `kept_label_max_items` stores any
    entry, or anything of its label: it is refused 422 `per_item_label_over_limit`, as
    memory.bulk_set refuses each such entry, before any check or commit."""
    settled.outcome = "refused"

    with pytest.raises(PerItemLabelOverLimitError):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert authority.checked_values == [] and authority.commit_attempts == 0
    assert settled.stored == []


@pytest.mark.asyncio
async def test_an_attributed_append_waits_for_the_fleet_before_any_check(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append drawn from restricted items is checked or stored before every
    live build stores rows that carry items: it answers 503 `rollout_incomplete` first."""

    async def not_ready() -> bool:
        return False

    settled = _Settled(monkeypatch, outcome=None)
    monkeypatch.setattr(bulk_set.labels, "per_item_ready", not_ready)
    with pytest.raises(OverloadedError) as refused:
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    assert authority.checked_values == [] and authority.commit_attempts == 0
    assert settled.stored == []


@pytest.mark.asyncio
async def test_an_append_of_more_item_reads_than_one_read_holds_is_refused_as_too_many(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append whose run holds more item reads than one read holds is stored,
    kept or labelled, as if those reads were all it drew on: it answers 422
    `label_too_wide` (cause `reads`), as memory.bulk_set and memory.set_from_messages do,
    before any check or commit."""
    principal = SimpleNamespace(family="f", token_id="", rule="person", kind="person")
    entry = ItemEntry(
        ItemRef("acl-1", "https://docs.example.com/1"), "", "", "", datetime(2026, 1, 1), "k"
    )

    async def truncated(*_: Any) -> ItemEvidence:
        return ItemEvidence(entries=(entry,), truncated=True)

    monkeypatch.setattr(bulk_set.labels.run_reads, "principal", lambda _auth: principal)
    monkeypatch.setattr(bulk_set.labels, "_item_reads", truncated)
    with pytest.raises(LabelTooWideError) as refused:
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert refused.value.to_detail()["cause"] == "reads"
    assert authority.checked_values == []
    assert authority.commit_attempts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["unreadable", "not all recorded"])
async def test_an_append_whose_item_reads_hold_it_is_answered_derivation_pending(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Fails when an append whose per-item reads cannot be read, or are not all recorded,
    is stored, in the namespace or apart, or kept: it is held 503 `derivation_pending`, as
    a write those reads hold is, before any check or commit."""
    principal = SimpleNamespace(family="f", token_id="", rule="person", kind="person")

    async def down(*_: Any, **__: Any) -> Any:
        raise run_reads.RunReadsUnavailable("down")

    async def not_all_recorded(*_: Any) -> ItemEvidence:
        return ItemEvidence(incomplete=True)

    monkeypatch.setattr(bulk_set.labels.run_reads, "principal", lambda _auth: principal)
    if held == "unreadable":
        monkeypatch.setattr(bulk_set.labels, "_run_reads", down)
    else:
        monkeypatch.setattr(bulk_set.labels, "_item_reads", not_all_recorded)
    with pytest.raises(DerivationPendingError):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert authority.checked_values == []
    assert authority.commit_attempts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("tombstoned", [False, True])
async def test_existing_live_or_deleted_head_refuses_the_entire_append(
    authority: _Authority, tombstoned: bool
) -> None:
    head = _head(tombstoned=tombstoned)
    key = ("test", "personal", "cursor", "u", "s", "second")
    authority.lookup[key] = head

    with pytest.raises(ValidationError, match="must not already exist"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "again")))

    assert authority.commit_attempts == 0
    assert authority.rows == {}
    assert authority.lookup[key] is head


@pytest.mark.asyncio
async def test_a_key_a_write_is_held_to_refuses_the_entire_append(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write held to a key counts as written: the append refuses as over a head."""
    held_keys = AsyncMock(return_value={"second"})
    monkeypatch.setattr(pg_held, "held_keys", held_keys)

    with pytest.raises(ValidationError, match="have a write held to them"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "again")))

    held_keys.assert_awaited_once_with(
        ("test", "personal", "cursor", "u", "s"), ["first", "second"]
    )
    assert authority.commit_attempts == 0
    assert authority.rows == {}


@pytest.mark.asyncio
async def test_unverifiable_freshness_never_becomes_a_first_write(authority: _Authority) -> None:
    authority.lookup_error = RuntimeError("head read unavailable")

    with pytest.raises(BackendUnavailableError, match="could not read its keys' live rows"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert authority.commit_attempts == 0
    assert authority.rows == {}


@pytest.mark.asyncio
async def test_a_coded_store_failure_refuses_the_append_with_its_own_code(
    authority: _Authority,
) -> None:
    authority.lookup_error = PostgresUnavailableError("authority down")

    with pytest.raises(PostgresUnavailableError, match="authority down"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert authority.commit_attempts == 0
    assert authority.rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("tombstoned", [False, True])
async def test_a_head_appearing_at_locked_admission_is_not_overwritten(
    authority: _Authority, tombstoned: bool
) -> None:
    key = ("test", "personal", "cursor", "u", "s", "second")
    raced = {"version": 2, "tombstoned_at": "deleted" if tombstoned else None}
    authority.locked_heads[key] = raced

    with pytest.raises(ValidationError, match="must not already exist"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "again")))

    assert authority.commit_attempts == 1
    assert authority.commits == []
    assert authority.rows == {}
    assert authority.locked_heads[key] is raced


@pytest.mark.asyncio
async def test_a_committed_append_with_pending_publication_is_not_reported_as_rollback(
    authority: _Authority,
) -> None:
    authority.publication_error = pg_lease.PublicationPending()

    with pytest.raises(pg_lease.PublicationPending) as caught:
        await bulk_set.handle_memory_append_batch(_input(("first", "hello"), ("second", "again")))

    assert caught.value.extra["committed"] is True
    assert authority.commit_attempts == 1
    assert len(authority.commits) == 1
    assert [row["memory_key"] for row in authority.rows.values()] == ["first", "second"]


@pytest.mark.asyncio
async def test_losing_pg_authority_before_insert_does_not_fall_back_to_clickhouse(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert = bulk_set._bulk_insert

    async def lose_authority(ch: Any, state: bulk_rows._BulkWriteState) -> None:
        monkeypatch.setattr(settings, "storage_authority", "clickhouse")
        await insert(ch, state)

    monkeypatch.setattr(bulk_set, "_bulk_insert", lose_authority)

    with pytest.raises(ValidationError, match="Postgres"):
        await bulk_set.handle_memory_append_batch(_input(("first", "hello")))

    assert authority.commit_attempts == 0
    assert authority.rows == {}
    assert authority.ch.calls == []


def test_append_commit_can_bind_its_idempotency_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    claim = ("test", "request-key", 7)
    monkeypatch.setattr(idempotency, "_bound", ContextVar("append_test_claim", default=claim))
    operation = ContextVar("append_test_operation", default="memory.append_batch")
    monkeypatch.setattr(idempotency, "_bound_op", operation)

    assert idempotency.bound_key() == claim
    operation.set("profile.set")
    assert idempotency.bound_key() is None


@pytest.mark.asyncio
async def test_committed_replay_preserves_both_occurrence_receipts() -> None:
    revisions = [
        {
            "namespace": "personal",
            "seq": i,
            "memory_key": key,
            "memory_id": f"id-{i}",
            "version": 10 + i,
            "content_sha256": "a" * 64,
            # the label columns of the journal's row: a plain row of `personal`
            "has_row": True,
            "label_set_id": None,
            "reach_removed": None,
        }
        for i, key in enumerate(("first", "second"), start=1)
    ]
    conn = Mock(fetch=AsyncMock(return_value=revisions))
    hit = await idempotency._committed_hit(
        conn,
        {
            "operation": "memory.append_batch",
            "revisions": [["test", "personal", 1], ["test", "personal", 2]],
        },
    )

    assert hit.status_code == 200
    assert hit.body == {
        "written": [
            {"memory_key": "first", "version": 11, "memory_id": "id-1"},
            {"memory_key": "second", "version": 12, "memory_id": "id-2"},
        ],
        "idempotent_replay": "committed",
    }
    assert hit.headers == {"X-Loom-Idempotent-Replay": "committed"}


@pytest.mark.asyncio
async def test_committed_replay_does_not_expose_an_erased_occurrence() -> None:
    conn = Mock(fetch=AsyncMock(return_value=[]))

    with pytest.raises(NotFoundError, match="erased"):
        await idempotency._committed_hit(
            conn, {"operation": "memory.append_batch", "revisions": [["test", "personal", 1]]}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["derived", "external", "imported"])
async def test_append_preserves_a_declared_provenance_downgrade(
    authority: _Authority, source: str
) -> None:
    input = _input(("first", "hello"))
    input.entries[0].source_class = source
    input.entries[0].source_trace = "native-history"
    await bulk_set.handle_memory_append_batch(input)
    row = next(iter(authority.rows.values()))
    assert row["source_class"] == source
    assert row["source_trace"] == "native-history"
    assert row["actor"] == "process:append-test"


@pytest.mark.asyncio
async def test_an_invalid_second_source_declaration_aborts_the_whole_batch(
    authority: _Authority,
) -> None:
    input = _input(("first", "hello"), ("second", "again"))
    input.entries[1].source_class = "asserted"
    with pytest.raises(ValidationError):
        await bulk_set.handle_memory_append_batch(input)
    assert authority.rows == {} and authority.commit_attempts == 0
