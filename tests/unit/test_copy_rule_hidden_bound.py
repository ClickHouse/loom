"""A copy rule's bound of undecided proposals, judged by no proposal its reader cannot read.

The rule's labelled proposals, which some reader of the destination does not read, take
no place under the bound of the proposals every reader reads: a preview, the owner's run
and a scheduled run answer, record and audit the same beside them as without them. Each
label holds a bound of its own, so a run writes no labelled proposal past it.

The source and the destination are the fixture table of `test_copy_rule_preview.py`,
read by the statements the server issues on clickhouse-local; the write of one proposal
is a stub unless a test names `copy_ops.copy_one`.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import audit_label, label_scope, naming
from server.core.errors import BackendUnavailableError, DerivationPendingError
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
from server.memory.app import copy_ops, copy_rule_unattended, copy_rules, labels
from server.memory.app.copy_ops import Proposed
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.copy_rules import MAX_PENDING, LabelBound
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import LocalCH
from tests.unit.principals import ORG, acting_as
from tests.unit.test_copy_rule_preview import (
    _COLUMNS,
    H2,
    NOW,
    PERSON,
    SOURCE,
    TEAM,
    _copy,
    _memory,
    _serves_team_set_7,
    _setup,
    _source,
    mid,
    needs_clickhouse,
    run,
)
from tests.unit.test_copy_rule_preview import preview as preview
from tests.unit.test_copy_rule_preview import stubbed as stubbed
from tests.unit.test_copy_rule_run import ALICE, _held_copy
from tests.unit.test_copy_rule_run import one as one
from tests.unit.test_copy_rule_run import writes as writes
from tests.unit.test_copy_rule_unattended import _scheduled, _standing

TRACE = "copy_rule:runbooks@3"
# New matches of the rule, and the rule's undecided proposals every reader reads.
NEW = ("a/new", "b/new")
SHARED = ("s/0", "s/1", "s/2")
# The rule's undecided proposals in the destination's shadow under label set 8, which
# the caller does not read: enough to fill a bound that counted them.
HIDDEN = tuple(f"h/{n:02d}" for n in range(MAX_PENDING))


def _proposal(key: str, namespace: str = TEAM, label_set_id: int = 0) -> str:
    """An INSERT of the rule's undecided proposal at `key`, whose source memory the source
    no longer holds, stored under `namespace` with label set `label_set_id`."""
    row = _copy(key, namespace=namespace, status="proposed")
    return (
        f"INSERT INTO loom.memory ({_COLUMNS}, label_set_id, source_trace) VALUES "
        f"{row[:-1]}, {label_set_id}, '{TRACE}')"
    )


def _world(hidden: bool) -> LocalCH:
    """The two new matches and the three proposals every reader reads, and with `hidden`
    the proposals of label set 8 too."""
    shadow = naming.shadow_of(TEAM)
    return LocalCH(
        *_setup(*(_source(key) for key in NEW)),
        *(_proposal(key) for key in SHARED),
        *((_proposal(key, shadow, 8) for key in HIDDEN) if hidden else ()),
    )


@pytest.fixture
def runs(preview: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The rule `runbooks`, enabled and due on its schedule, a caller served label set 7
    of the destination's shadow and not set 8, a `copy_one` that answers `applied` for a
    proposal every reader reads, and the run rows and audit rows kept in
    `preview.run_rows` and `preview.audits`."""
    preview.rules["runbooks"] = _scheduled()
    preview.written, preview.run_rows, preview.audits = [], [], []

    async def copy_one(row: Any, **named: Any) -> Proposed:
        preview.written.append(row.memory_key)
        return Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"), everyone=True)

    @asynccontextmanager
    async def holding(name: str, **named: Any) -> Any:
        yield True

    async def insert(row: dict[str, Any], **_: Any) -> None:
        preview.run_rows.append(dict(row))

    async def next_run_version(*_: Any) -> int:
        return len(preview.run_rows) + 1

    async def no_run(*_: Any) -> None:
        return None

    async def every_replica(*_: Any) -> bool:
        return True

    async def standing(*_: Any) -> Any:
        return _standing("ok")

    async def owner_scope(org: str, source: str, claims: Any) -> Any:
        return label_scope.LabelScope(targets=(source,))

    async def emit(*args: Any, **named: Any) -> str:
        preview.audits.append(named["subject"])
        return ""

    monkeypatch.setattr(label_scope, "_loader", _serves_team_set_7)
    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr(copy_rules.leases, "holding", holding)
    monkeypatch.setattr(copy_rules.run_repo, "insert", insert)
    monkeypatch.setattr(copy_rules.run_repo, "next_run_version", next_run_version)
    monkeypatch.setattr(copy_rules, "fleet_at", every_replica)
    monkeypatch.setattr(copy_rule_unattended.run_repo, "find", no_run)
    monkeypatch.setattr(copy_rule_unattended, "owner_standing", standing)
    monkeypatch.setattr(copy_rule_unattended, "owner_scope", owner_scope)
    monkeypatch.setattr(copy_rule_unattended, "get_client", lambda: preview.ch)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    return preview


def _recorded(row: dict[str, Any]) -> tuple[Any, ...]:
    return (row["outcome"], row["reason"], row["applied"], row["failed"], row["pending"])


@needs_clickhouse
async def test_hidden_proposals_change_no_preview_run_or_record(runs: Any) -> None:
    """The caller reads none of the 25 proposals of label set 8. A person's preview, the
    owner's run with its record, and a scheduled run with its record and audit row are
    the same beside them as without them: each proposes both new matches and the run
    records `ran`. Fails when the bound counts proposals some reader does not read, so
    that `waiting`, a deferral or a count tells the caller that they exist."""
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    async def world(hidden: bool) -> dict[str, Any]:
        runs.ch = _world(hidden)
        runs.run_rows, runs.audits, runs.written = [], [], []
        seen = await run(PERSON)
        subject = op.audit_subject(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"),
            seen.model_dump(mode="json"),
        )
        owners = await run(ALICE, dry_run=False, revision=3)
        with acting_as(None):
            scheduled = await copy_rule_unattended.run_unattended(
                runs.rules["runbooks"], trigger="schedule", requester="worker", now=NOW
            )
        return {
            "preview": (seen.model_dump(), subject),
            "run": owners.model_dump(),
            "scheduled": scheduled.output.model_dump() if scheduled.output else None,
            "records": [_recorded(row) for row in runs.run_rows],
            "audits": runs.audits,
            "written": runs.written,
        }

    plain, beside = await world(False), await world(True)
    assert beside == plain
    # Both new matches are proposed by each run, and each record counts the three
    # proposals every reader reads and the two the run wrote.
    assert plain["written"] == [*NEW, *NEW]
    assert plain["records"] == [("ran", "", 2, 0, 5)] * 2
    assert plain["preview"][0]["would_apply"] == 2
    assert plain["preview"][0]["pending"] == len(SHARED)


# ---------------------------------------------------------------- each label's bound

# Labels of the rule's proposals, which some reader of the destination does not read: of
# a label set in its shadow, and of a removal under its own name.
SET_8 = (naming.shadow_of(TEAM), 8, ("r2#0",), ())
REMOVED = (TEAM, 0, (), ("n#0:everyone",))
# The labels the owner's copies carry: of no entry, which every reader of the destination
# reads; of the removal a source memory carries; and of an entry, stored in the shadow.
EVERYONE = LabelSet((), (), "person", "person")
OF_R1 = LabelSet((), ("r1#0:everyone",), "person", "person")
OF_R3 = LabelSet((), ("r3#0:everyone",), "person", "person")
ENTRY = LabelSet(("r2#0",), (), "person", "person")


def _entry(key: tuple[str, int, tuple[str, ...], tuple[str, ...]]) -> dict[str, object]:
    """The label entry an audit row carries for the label `key`."""
    name, label_set_id, entries, removed = key
    return {
        "namespace": name,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "reach_removed": list(removed),
    }


def _key(label: LabelSet) -> Any:
    """The bound a copy of `label` into the destination is held to."""
    return copy_ops.bound_of(TEAM, label)


@pytest.fixture
def proposing(writes: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`copy_ops.copy_one` writing each proposal, over the evaluation `writes` stubs: the
    source read answers the candidate or raises what `proposing.source_fails` holds for
    its key, the copy's label is what `proposing.label_of` names for the source's removal
    (none: `EVERYONE`), a kind's row that label stores apart refused, or the label read
    raises what `proposing.label_fails` holds, the destination holds no row at the copy's
    identity, and each insert is kept in `proposing.inserted`. Every store call a write
    makes is counted in `proposing.sent`, the evaluation's reads in `writes.calls`."""
    import server.memory.store as memory_repo

    writes.label_of, writes.inserted, writes.sent = {}, [], Counter()
    writes.rows, writes.source_fails, writes.label_fails = {}, {}, {}

    async def get_by_key(identity: Any, key: str, **named: Any) -> Any:
        writes.sent["source"] += 1
        failure = writes.source_fails.get(key)
        if failure is not None:
            raise failure
        return writes.rows[key]

    async def label_for_copy(org: str, src: Any, target: str, writer: Any) -> LabelSet:
        writes.sent["label"] += 1
        failure = writes.label_fails.get(src.memory_key)
        if failure is not None:
            raise failure
        removed = tuple(src.reach_removed or ())
        # As the server refuses a kind's row its copy's label stores apart.
        return labels._copied_kind_row(src, writes.label_of.get(removed, EVERYONE))

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        writes.sent["heads"] += 1
        return {}

    async def insert(rows: list[Any], read: list[Any], **named: Any) -> int:
        writes.sent["insert"] += 1
        writes.inserted.append(rows[0]["memory_key"])
        named["on_send"]()
        named["on_commit"]()
        return 0

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def emit(**named: Any) -> str:
        return ""

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(labels, "label_for_copy", label_for_copy)
    monkeypatch.setattr(labels, "record_write", nothing)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)

    def read(*memories: Any) -> None:
        writes.read = list(memories)
        writes.rows = {m.memory_key: m for m in memories}

    writes.source = read
    return writes


async def test_a_second_label_at_its_bound_defers_its_matches_and_keeps_their_places(
    proposing: Any,
) -> None:
    """The rule has room for four proposals every reader reads. The plain match `p0` is
    proposed first. `l0`'s copy carries the removal r1, whose label holds its bound of
    undecided proposals, so it waits, keeping its place. `l1`'s copy carries r3, whose
    label holds one fewer: `l1` is proposed and fills it, so `l2`, whose copy the run
    knows carries r3 too, waits with no write. `l3` had no place. The record counts the
    proposal every reader reads, and the owner's audit row carries both labels the writes
    computed. Fails when a label holds more than its bound, when a match a label's bound
    deferred hands its place on, when a write is attempted for a match whose label the
    run knows is full, or when the audit row leaves out a label a write computed."""
    removal = {"l0": "r1#0:everyone", "l1": "r3#0:everyone", "l2": "r3#0:everyone"}
    removal["l3"] = "r3#0:everyone"
    proposing.source(_memory("p0"), *(_memory(k, reach_removed=[r]) for k, r in removal.items()))
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(
        pending=MAX_PENDING - 4,
        shared=MAX_PENDING - 4,
        labelled={_key(OF_R1): MAX_PENDING, _key(OF_R3): MAX_PENDING - 1},
    )
    out = await run(ALICE, dry_run=False, revision=3)
    assert proposing.inserted == ["p0", "l1"]
    # `l2` is not read again: the write of `l1` computed its copy's label.
    assert proposing.sent == Counter(source=3, label=3, heads=2, insert=2)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": ("applied", ""),
        "l0": ("noop", "deferred"),
        "l1": ("applied", ""),
        "l2": ("noop", "deferred"),
        "l3": ("noop", "deferred"),
    }
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 1, 0, MAX_PENDING - 3)
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert subject[audit_label.FIELD] == [_entry(_key(OF_R1)), _entry(_key(OF_R3))]


# The plain matches of the test below, more than the bound.
PLAIN = tuple(f"p/{n:02d}" for n in range(MAX_PENDING + 10))


@pytest.mark.parametrize("held", [0, MAX_PENDING], ids=["room", "full"])
async def test_a_full_label_of_every_plain_copy_costs_one_write_and_changes_no_record(
    proposing: Any, held: int
) -> None:
    """Every plain match's copy carries one label some reader of the destination does not
    read, as under a source's default label. With room under that label the run proposes
    the first 25 matches, the rest deferred; with the label at its bound the first write
    finds it full, and every other match waits with no write. The record is the same
    either way, and the full label costs the run the evaluation's three reads, one read of
    the source and one label computation. Fails when a match waits for a label the run
    knows is full only after its write is attempted, when a deferred match hands its place
    on, or when the record counts a write of a copy some reader does not read."""
    proposing.source(*(_memory(key) for key in PLAIN))
    proposing.label_of = {(): ENTRY}
    proposing.copies.update(labelled={_key(ENTRY): held})
    out = await run(ALICE, dry_run=False, revision=3)
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 0, 0)
    assert len(proposing.calls) == 3
    if held:
        assert proposing.sent == Counter(source=1, label=1)
        assert proposing.inserted == []
        assert (out.applied, out.reasons) == (0, {"deferred": len(PLAIN)})
    else:
        assert proposing.sent == Counter(
            source=MAX_PENDING, label=MAX_PENDING, heads=MAX_PENDING, insert=MAX_PENDING
        )
        assert proposing.inserted == list(PLAIN[:MAX_PENDING])
        assert (out.applied, out.reasons) == (MAX_PENDING, {"deferred": 10})


async def test_a_failed_write_is_recorded_unless_its_copy_is_labelled_apart(
    proposing: Any,
) -> None:
    """A write that fails after its copy's label is computed is recorded as failed when
    every reader of the destination reads the copy, and not when the copy carries a label
    some reader does not read, whose bound decides whether the write is attempted. Each
    fails the run's row either way. Fails when the record's `failed` counts a write whose
    attempt a label's bound decides."""

    async def failing(*_: Any, **__: Any) -> dict[Any, Any]:
        raise RuntimeError("the heads read failed")

    import server.memory.store as memory_repo

    for label, recorded in ((EVERYONE, 1), (ENTRY, 0)):
        proposing.run_rows.clear()
        proposing.source(_memory("p0"))
        proposing.label_of = {(): label}
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(memory_repo, "memory_rows_by_identity_keys", failing)
            out = await run(ALICE, dry_run=False, revision=3)
        assert [(r.status, r.reason) for r in out.rows] == [("failed", "internal_error")]
        (row,) = proposing.run_rows
        assert _recorded(row) == ("ran", "", 0, recorded, 0)


async def test_writes_that_fail_before_any_label_is_computed_are_recorded_as_failed(
    proposing: Any,
) -> None:
    """Every write of the run fails before its copy's label is computed: two source reads
    fail and one label state cannot be read. No label's bound was consulted, so the
    record counts all three as failed, as the run's answer does. Fails when a run whose
    every write failed is recorded as one that matched nothing new."""
    proposing.source(_memory("a"), _memory("b"), _memory("c"))
    proposing.source_fails.update(
        a=BackendUnavailableError("the source read did not answer"),
        b=RuntimeError("the source read failed"),
    )
    proposing.label_fails["c"] = DerivationPendingError("the label state is unknown")
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "a": ("failed", "backend_unavailable"),
        "b": ("failed", "internal_error"),
        "c": ("failed", "backend_unavailable"),
    }
    assert (proposing.sent, proposing.inserted) == (Counter(source=3, label=1), [])
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 3, 0)


async def test_a_kind_row_reaches_its_write_after_its_label_is_full(proposing: Any) -> None:
    """The copies of the plain matches carry the label `ENTRY`, which holds its bound and
    stores a row in the destination's shadow. `p0`'s write finds it full and waits. `k0`
    is a kind's row of the same name and label columns: its copy's label is known to be
    full, but it still reaches its write, which refuses it as a kind's row stored apart,
    as with no label known. `p1` waits with no write. Fails when a kind's row waits for a
    label its write would refuse."""
    proposing.source(_memory("p0"), _memory("k0", memory_type="decision"), _memory("p1"))
    proposing.label_of = {(): ENTRY}
    proposing.copies.update(labelled={_key(ENTRY): MAX_PENDING})
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": ("noop", "deferred"),
        "k0": ("refused", "kind_row_apart"),
        "p1": ("noop", "deferred"),
    }
    assert (proposing.sent, proposing.inserted) == (Counter(source=2, label=2), [])


def _shared_proposal(key: str, memory_id: str) -> Any:
    """The rule's undecided proposal of the source memory at `key`, of a text the source
    no longer holds, under the destination's own name, as the write reads its head."""
    return _memory(
        key,
        namespace=TEAM,
        agent="-",
        memory_id=memory_id,
        status="proposed",
        cross_promoted_from_memory_id=mid(key),
        cross_promoted_from_namespace=SOURCE,
        source_trace=TRACE,
    )


# A removal of the destination that holds for the caller of the tests below.
HIDING = "r9#0:everyone"


async def _hides_r9(org: str, targets: Any) -> label_scope.LabelScope:
    """A caller who reads every row of its targets but those of the destination that
    carry the removal `HIDING`."""
    unheld = {TEAM: (HIDING,)} if TEAM in (targets or ()) else {}
    return label_scope.LabelScope(targets=targets, unheld=unheld)


def _collide(proposing: Any, monkeypatch: pytest.MonkeyPatch, *colliding: str) -> None:
    """At the copy's identity of a source memory at one of the keys `colliding`, under the
    name the copy is stored in, the destination holds another memory, which the caller
    does not read: it carries the removal `HIDING`. The evaluation judges no row the
    caller does not read, and a write replaces only its source's copy, so that memory
    refuses the write as a collision."""
    import server.memory.store as memory_repo

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        proposing.sent["heads"] += 1
        name, key = keys[0][1], keys[0][-1]
        if key not in colliding:
            return {}
        other = str(uuid.uuid5(uuid.NAMESPACE_URL, f"another-memory-at-{key}"))
        row = _memory(key, namespace=name, agent="-", memory_id=other, reach_removed=[HIDING])
        return {keys[0]: row}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(label_scope, "_loader", _hides_r9)


@pytest.mark.parametrize("held", [0, MAX_PENDING], ids=["room", "full"])
async def test_a_refused_labelled_write_hands_no_place_to_a_write_that_replaces_a_shared_one(
    proposing: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """The rule has room for one proposal. `d`'s copy carries the removal r1. With room
    under r1's label its write is refused at the copy's identity, where another memory
    is; with r1's label full it waits. Either way it keeps its place. `r`, deferred,
    would replace the undecided proposal every reader reads at its copy's identity: it is
    deferred in both, and the record's `pending` counts that proposal in both. Fails when
    a write refused after its label had room hands its place on, so that whether the
    record counts a replaced proposal turns on that label's bound."""
    import server.memory.store as memory_repo

    shared = str(uuid.uuid5(uuid.NAMESPACE_URL, "shared-copy-of-r"))
    proposing.source(
        _memory("d", reach_removed=["r1#0:everyone"]),
        _memory("r", reach_removed=["r3#0:everyone"], content_sha256=H2),
    )
    # The rule's undecided proposal of `r`'s earlier text, under the destination's name.
    proposing.held = [_held_copy("r", memory_id=shared, status="proposed", tombstoned_at=None)]
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(
        pending=MAX_PENDING - 1,
        shared=MAX_PENDING - 1,
        shared_ids=frozenset({shared}),
        labelled={_key(OF_R1): held},
    )

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        # Another memory at `d`'s copy's identity, and the proposal every reader reads at
        # `r`'s, which a write of `r` would replace.
        proposing.sent["heads"] += 1
        key = keys[0][-1]
        if key == "r":
            return {keys[0]: _shared_proposal("r", shared)}
        return {keys[0]: _memory(key, namespace=TEAM, agent="-", memory_id=str(uuid.uuid4()))}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    out = await run(ALICE, dry_run=False, revision=3)
    # The proposal every reader reads is still undecided, in both.
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 0, MAX_PENDING - 1)
    told = ("noop", "deferred") if held else ("refused", "collision")
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "d": told,
        "r": ("noop", "deferred"),
    }
    assert proposing.sent["source"] == 1


@pytest.mark.parametrize("held", [MAX_PENDING - 1, MAX_PENDING], ids=["room", "full"])
async def test_a_match_that_replaces_a_shared_proposal_waits_for_no_label_the_run_knows_is_full(
    proposing: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """The copies of the plain matches carry the label `ENTRY`, stored in the destination's
    shadow. With one place left under it, `p0` fills it; at its bound, `p0`'s write finds
    it full. Either way `p1` then waits with no write. `r`, a plain match too, would
    replace the undecided proposal every reader reads of its source's earlier text: it
    reaches its write, which lands over that proposal whatever the label holds, so the
    record's `pending` counts it replaced in both. Fails when a match that replaces a
    proposal every reader reads waits with no write for a label the run knows is full."""
    import server.memory.store as memory_repo

    shared = str(uuid.uuid5(uuid.NAMESPACE_URL, "shared-copy-of-r"))
    proposing.source(_memory("p0"), _memory("p1"), _memory("r", content_sha256=H2))
    proposing.held = [_held_copy("r", memory_id=shared, status="proposed", tombstoned_at=None)]
    proposing.label_of = {(): ENTRY}
    proposing.copies.update(
        pending=MAX_PENDING - 3,
        shared=MAX_PENDING - 3,
        shared_ids=frozenset({shared}),
        labelled={_key(ENTRY): held},
    )
    superseded: list[Any] = []

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        # `r`'s proposal every reader reads, under the destination's own name.
        proposing.sent["heads"] += 1
        return {keys[1]: _shared_proposal("r", shared)} if keys[1][-1] == "r" else {}

    async def narrower(pairs: list[Any], **named: Any) -> list[bool]:
        return [False for _ in pairs]

    async def supersede(rows: list[Any], op: str) -> None:
        superseded.extend(rows)

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(labels, "landings_wider", narrower)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    out = await run(ALICE, dry_run=False, revision=3)
    first = ("noop", "deferred") if held == MAX_PENDING else ("applied", "")
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": first,
        "p1": ("noop", "deferred"),
        "r": ("applied", ""),
    }
    assert proposing.inserted[-1] == "r"
    assert [r.memory_id for r in superseded] == [shared]
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 0, MAX_PENDING - 4)


async def test_a_write_that_raises_after_its_row_was_sent_holds_a_place_of_its_label(
    proposing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`l0` and `l1` carry the removal r1, whose label has one place left. `l0`'s insert
    raises once its row was sent, so the row may have landed: the write counted it under
    the label before the insert, and `l1` waits with no write. Fails when a write counts
    its proposal under its label only once the insert returned."""
    import server.memory.store as memory_repo

    proposing.source(*(_memory(k, reach_removed=["r1#0:everyone"]) for k in ("l0", "l1")))
    proposing.label_of = {("r1#0:everyone",): OF_R1}
    proposing.copies.update(labelled={_key(OF_R1): MAX_PENDING - 1})

    async def sent_then_raises(rows: list[Any], read: list[Any], **named: Any) -> int:
        proposing.sent["insert"] += 1
        named["on_send"]()
        raise RuntimeError("the insert's answer was lost")

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", sent_then_raises)
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "l0": ("failed", "internal_error"),
        "l1": ("noop", "deferred"),
    }
    assert proposing.sent == Counter(source=1, label=1, heads=1, insert=1)


@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_the_audit_row_carries_a_label_whatever_its_bound_holds(
    proposing: Any, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """`m`'s copy carries the removal r1, whose label some reader of the destination does
    not read, and a memory the caller does not read is at its copy's identity. With one
    place left under r1's label the write is refused as a collision after the label was
    computed; with the label at its bound `m` waits. The audit row of the owner's run,
    and of a scheduled run, carries the label in both, so the viewers of the destination
    it is served to are the same. Fails when the audit row carries a label only when its
    bound deferred a match, so that whether a viewer who does not read the label is
    served the row tells them that the label is full."""
    proposing.rules["runbooks"] = _scheduled()
    proposing.source(_memory("m", reach_removed=["r1#0:everyone"]))
    proposing.label_of = {("r1#0:everyone",): OF_R1}
    audits: list[dict[str, Any]] = []

    async def emit(*args: Any, **named: Any) -> str:
        if args and args[0] == copy_rule_unattended.RUN_EVENT:
            audits.append(named["subject"])
        return ""

    async def no_run(*_: Any) -> None:
        return None

    async def standing(*_: Any) -> Any:
        return _standing("ok")

    async def owner_scope(org: str, source: str, claims: Any) -> Any:
        return label_scope.LabelScope(targets=(source,))

    _collide(proposing, monkeypatch, "m")
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(copy_rule_unattended.run_repo, "find", no_run)
    monkeypatch.setattr(copy_rule_unattended, "owner_standing", standing)
    monkeypatch.setattr(copy_rule_unattended, "owner_scope", owner_scope)
    monkeypatch.setattr(copy_rule_unattended, "get_client", lambda: None)

    async def world(held: int) -> tuple[Any, Any]:
        proposing.copies.update(labelled={_key(OF_R1): held})
        audits.clear()
        if trigger == "schedule":
            with acting_as(None):
                done = await copy_rule_unattended.run_unattended(
                    proposing.rules["runbooks"], trigger=trigger, requester="worker", now=NOW
                )
            assert done.output is not None
            (subject,) = audits
            return done.output.rows[0].reason, subject.get(audit_label.FIELD)
        out = await run(ALICE, dry_run=False, revision=3)
        subject = copy_rules.run_audit_subject(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
            out.model_dump(mode="json"),
        )
        return out.rows[0].reason, subject.get(audit_label.FIELD)

    room, full = await world(MAX_PENDING - 1), await world(MAX_PENDING)
    assert (room[0], full[0]) == ("collision", "deferred")
    assert room[1] == full[1] == [_entry(_key(OF_R1))]


async def test_a_match_that_waits_with_no_write_keeps_the_copy_it_was_judged_beside(
    proposing: Any,
) -> None:
    """The copies of the plain matches carry the label `ENTRY`, at its bound. `p0`'s write
    finds it full. `p1`, whose rejected copy of an earlier text the evaluation judged it
    beside, then waits with no write, and its row still names that copy, as a match the
    write itself deferred does. Fails when a match's answer names its copy or not by
    whether its label's bound was found full on it or on an earlier match."""
    rejected = str(uuid.uuid5(uuid.NAMESPACE_URL, "rejected-copy-of-p1"))
    proposing.source(_memory("p0"), _memory("p1", content_sha256=H2))
    proposing.held = [_held_copy("p1", memory_id=rejected, status="rejected", tombstoned_at=None)]
    proposing.label_of = {(): ENTRY}
    proposing.copies.update(labelled={_key(ENTRY): MAX_PENDING})
    out = await run(ALICE, dry_run=False, revision=3)
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("p0", "noop", "deferred", ""),
        ("p1", "noop", "deferred", rejected),
    ]
    assert proposing.sent == Counter(source=1, label=1)


async def test_a_kind_row_refused_apart_hands_its_place_on_after_its_label_is_known(
    proposing: Any,
) -> None:
    """The rule has room for two proposals, and the copies of the plain matches carry the
    label `ENTRY`, which has room. `a0` is written and labels the copy. `k0`, a decision
    row of the same name and label columns, is refused as a row its label stores apart,
    before any bound is judged, so it hands its place to `p1`, which is written. Fails when
    a kind's row refused apart keeps its place as a refused labelled write does."""
    proposing.source(_memory("a0"), _memory("k0", memory_type="decision"), _memory("p1"))
    proposing.label_of = {(): ENTRY}
    proposing.copies.update(pending=MAX_PENDING - 2, shared=MAX_PENDING - 2)
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "a0": ("applied", ""),
        "k0": ("refused", "kind_row_apart"),
        "p1": ("applied", ""),
    }
    assert proposing.inserted == ["a0", "p1"]


async def test_a_failed_write_is_not_recorded_once_a_later_write_labels_a_copy_of_its_columns(
    proposing: Any,
) -> None:
    """`p0`'s source read fails before any copy is labelled; `p1`, of the same name and
    label columns, is then written under the label `ENTRY`, which some reader of the
    destination does not read. The run's answer counts `p0`'s failure, and the record
    does not, as for a failure after the label is known: whether the run labels that copy
    turns on no label's bound, and the record's `failed` is judged once the run is done.
    Fails when the record counts a failed write of a memory whose copy the run labelled
    for some readers only."""
    proposing.source(_memory("p0"), _memory("p1"))
    proposing.source_fails["p0"] = BackendUnavailableError("the source read did not answer")
    proposing.label_of = {(): ENTRY}
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": ("failed", "backend_unavailable"),
        "p1": ("applied", ""),
    }
    assert out.failed == 1
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 0, 0)


async def test_a_write_the_fences_refuse_before_sending_holds_no_place_of_its_label(
    proposing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`l0` and `l1` carry the removal r1, whose label has one place left. A lock refuses
    `l0`'s insert before anything is sent, so no row of it can land: its label keeps that
    place, and `l1` is written in it. Fails when a write counts its proposal under its
    label before the insert's refusals passed."""
    from fastapi import HTTPException

    import server.memory.store as memory_repo

    proposing.source(*(_memory(k, reach_removed=["r1#0:everyone"]) for k in ("l0", "l1")))
    proposing.label_of = {("r1#0:everyone",): OF_R1}
    proposing.copies.update(labelled={_key(OF_R1): MAX_PENDING - 1})

    async def refused_then_sent(rows: list[Any], read: list[Any], **named: Any) -> int:
        proposing.sent["insert"] += 1
        if rows[0]["memory_key"] == "l0":
            raise HTTPException(423, detail={"code": "LOCKED", "message": "the key is held"})
        proposing.inserted.append(rows[0]["memory_key"])
        named["on_send"]()
        named["on_commit"]()
        return 0

    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", refused_then_sent)
    out = await run(ALICE, dry_run=False, revision=3)
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "l0": ("refused", "held"),
        "l1": ("applied", ""),
    }
    assert proposing.inserted == ["l1"]


async def test_a_refused_write_of_a_labelled_copy_hands_no_place_to_a_copy_of_another_label(
    proposing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for one proposal. `l0`'s copy carries the removal r1 and `l1`'s
    carries r3, and a reader of the destination can be admitted by one removal and not
    the other. A memory the caller does not read is at `l0`'s copy's identity. With one
    place left under r1's label `l0`'s write is refused as a collision after its label is
    judged; at its bound `l0` waits. Either way `l0` keeps its place, so `l1`, deferred by
    the evaluation, is written in neither, and a reader of r3's label who does not read
    r1's sees the same proposals, audit rows and `pending`. Fails when a write refused
    after its label had room hands its place to a copy of another label, so that r1's
    bound decides whether r3's proposal is written."""
    _collide(proposing, monkeypatch, "l0")
    proposing.source(
        _memory("l0", reach_removed=["r1#0:everyone"]),
        _memory("l1", reach_removed=["r3#0:everyone"]),
    )
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}

    async def world(held: int) -> tuple[Any, ...]:
        proposing.run_rows.clear()
        proposing.inserted.clear()
        proposing.copies.update(
            pending=MAX_PENDING - 1, shared=MAX_PENDING - 1, labelled={_key(OF_R1): held}
        )
        out = await run(ALICE, dry_run=False, revision=3)
        (row,) = proposing.run_rows
        rows = {r.memory_key: (r.status, r.reason) for r in out.rows}
        return rows.pop("l0"), rows, list(proposing.inserted), _recorded(row)

    room, full = await world(MAX_PENDING - 1), await world(MAX_PENDING)
    assert (room[0], full[0]) == (("refused", "collision"), ("noop", "deferred"))
    assert room[1:] == full[1:] == ({"l1": ("noop", "deferred")}, [], ("ran", "", 0, 0, 24))


@pytest.mark.parametrize("held", [MAX_PENDING - 1, MAX_PENDING], ids=["room", "full"])
async def test_a_blacklisted_labelled_match_hands_its_place_on_whatever_its_label_holds(
    proposing: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """The rule has room for three proposals. `l0`, `l1` and `l2` carry the removal r1,
    and the destination's blacklist refuses the text of `l0` and `l2`; `l3` and `l4` carry
    r3 and are deferred by the evaluation. The blacklist reads no row and no label, so it
    refuses `l0` before its source is read, and `l2` once the run knows r1's label, as
    `l2` would otherwise wait with no write: each hands its place on, and `l3` and `l4`
    are written, whether r1's label has one place left, which `l1` takes, or holds its
    bound. Fails when a labelled match the blacklist refuses keeps its place, or is judged
    by its label's bound before the blacklist."""
    from fastapi import HTTPException

    async def blacklisted(**named: Any) -> None:
        if "blocked" in named["value"]:
            raise HTTPException(422, detail={"code": "BLACKLISTED", "message": "matched"})

    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", blacklisted)
    blocked = {"l0": "blocked", "l2": "blocked"}
    r1 = [
        _memory(k, reach_removed=["r1#0:everyone"], value=blocked.get(k, "text"))
        for k in ("l0", "l1", "l2")
    ]
    r3 = [_memory(k, reach_removed=["r3#0:everyone"]) for k in ("l3", "l4")]
    proposing.source(*r1, *r3)
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(
        pending=MAX_PENDING - 3, shared=MAX_PENDING - 3, labelled={_key(OF_R1): held}
    )
    out = await run(ALICE, dry_run=False, revision=3)
    first = ("applied", "") if held < MAX_PENDING else ("noop", "deferred")
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "l0": ("refused", "blacklisted"),
        "l1": first,
        "l2": ("refused", "blacklisted"),
        "l3": ("applied", ""),
        "l4": ("applied", ""),
    }
    assert proposing.inserted[-2:] == ["l3", "l4"]
    # `l0` and `l2` are refused with nothing read: the source is read for `l1`, `l3`, `l4`.
    assert proposing.sent["source"] == 3
    (row,) = proposing.run_rows
    assert _recorded(row) == ("ran", "", 0, 0, MAX_PENDING - 3)


async def test_a_labelled_match_refused_by_a_hidden_collision_keeps_its_place_every_run(
    proposing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for one proposal. `l0`'s copy carries the removal r1, whose label
    has room, and a memory the caller does not read is at its copy's identity. The
    evaluation does not judge that memory, so `l0` takes the place in each of two runs and
    its write is refused as a collision in each, keeping the place: `l1`, whose copy
    carries r3, is deferred in both, and the rule proposes nothing until its conditions
    are narrowed or the row at that key changes. Fails when a refusal that turns on a row
    the caller does not read hands its place on, so that which later match is written
    turns on that row."""
    _collide(proposing, monkeypatch, "l0")
    proposing.source(
        _memory("l0", reach_removed=["r1#0:everyone"]),
        _memory("l1", reach_removed=["r3#0:everyone"]),
    )
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(pending=MAX_PENDING - 1, shared=MAX_PENDING - 1)
    for _ in range(2):
        proposing.run_rows.clear()
        out = await run(ALICE, dry_run=False, revision=3)
        assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
            "l0": ("refused", "collision"),
            "l1": ("noop", "deferred"),
        }
        (row,) = proposing.run_rows
        assert _recorded(row) == ("ran", "", 0, 0, MAX_PENDING - 1)
    assert proposing.inserted == []


async def test_a_labelled_match_held_by_a_pin_the_caller_reads_keeps_its_place_every_run(
    proposing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for one proposal. `l0`'s copy carries the removal r1, whose label
    has room, and the destination holds a rejected copy of an earlier text of `l0`, which
    the caller reads and someone pinned. The evaluation judges no lock or pin, so `l0`
    takes the place beside that copy in each of two runs, and its write is refused `held`
    in each, keeping the place: `l1`, whose copy carries r3, is deferred in both. Fails
    when a refusal after a label had room hands its place on because the caller reads the
    row that refused it."""
    import server.memory.store as memory_repo

    rejected = str(uuid.uuid5(uuid.NAMESPACE_URL, "pinned-copy-of-l0"))
    proposing.source(
        _memory("l0", reach_removed=["r1#0:everyone"], content_sha256=H2),
        _memory("l1", reach_removed=["r3#0:everyone"]),
    )
    proposing.held = [_held_copy("l0", memory_id=rejected, status="rejected", tombstoned_at=None)]
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(pending=MAX_PENDING - 1, shared=MAX_PENDING - 1)

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        # The rejected copy, pinned, under the destination's own name.
        proposing.sent["heads"] += 1
        copy = _shared_proposal(keys[0][-1], rejected)
        return {keys[0]: copy.model_copy(update={"status": "rejected", "pinned": True})}

    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    for _ in range(2):
        proposing.run_rows.clear()
        out = await run(ALICE, dry_run=False, revision=3)
        assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
            ("l0", "refused", "held", rejected),
            ("l1", "noop", "deferred", ""),
        ]
        (row,) = proposing.run_rows
        assert _recorded(row) == ("ran", "", 0, 0, MAX_PENDING - 1)
    assert proposing.inserted == []


@pytest.mark.parametrize("held", [MAX_PENDING - 2, MAX_PENDING], ids=["room", "full"])
async def test_a_match_refused_before_its_write_computes_a_label_keeps_a_known_labels_place(
    proposing: Any, held: int
) -> None:
    """The rule has room for two proposals. `l0` and `l1` carry the removal r1; `l1`'s
    source changed since the evaluation; `l2` carries r3 and is deferred. With room under
    r1's label `l0` is written and labels the copy of r1's columns, and `l1`'s write is
    refused as changed before it computes a label; at r1's bound `l0` waits and `l1` waits
    with no write. Either way `l1` keeps its place, so `l2` is written in neither. Fails
    when a refused write of a copy the run knows is labelled apart hands its place on
    because that write computed no label itself, so that r1's bound decides whether r3's
    proposal is written."""
    proposing.source(
        _memory("l0", reach_removed=["r1#0:everyone"]),
        _memory("l1", reach_removed=["r1#0:everyone"]),
        _memory("l2", reach_removed=["r3#0:everyone"]),
    )
    # The source read of `l1` answers a text the evaluation did not read.
    proposing.rows["l1"] = _memory("l1", reach_removed=["r1#0:everyone"], content_sha256=H2)
    proposing.label_of = {("r1#0:everyone",): OF_R1, ("r3#0:everyone",): OF_R3}
    proposing.copies.update(
        pending=MAX_PENDING - 2, shared=MAX_PENDING - 2, labelled={_key(OF_R1): held}
    )
    out = await run(ALICE, dry_run=False, revision=3)
    rows = {r.memory_key: (r.status, r.reason) for r in out.rows}
    if held < MAX_PENDING:
        assert (rows["l0"], rows["l1"]) == (("applied", ""), ("refused", "changed"))
    else:
        assert (rows["l0"], rows["l1"]) == (("noop", "deferred"), ("noop", "deferred"))
    assert rows["l2"] == ("noop", "deferred")
    assert "l2" not in proposing.inserted


async def test_a_source_of_other_label_columns_is_refused_as_changed(one: Any) -> None:
    """The source read again carries a removal the evaluated row did not: its copy's label
    is not the one the evaluation placed it by, nor the one the run keeps for the
    evaluated row's label columns, so the write refuses it as changed and keeps no label.
    Fails when the run keeps a label under a key the copy's source does not have."""
    one.source = _memory("a", reach_removed=["r9#0:everyone"])
    bound = LabelBound({}, ())
    one.write["label_bound"] = bound
    out = await one.copy()
    assert (out.status, out.reason, one.inserts) == ("refused", "changed", [])
    assert bound.copy_of(_memory("a")) is None


def _inserted(rows: list[dict[str, Any]]) -> str:
    """An INSERT of `rows`, as the row builder made them, into `loom.memory`."""
    cols = ", ".join(rows[0])
    data = "\n".join(json.dumps(row, default=str) for row in rows)
    return f"INSERT INTO loom.memory ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"


def _seeded(key: str) -> dict[str, Any]:
    """The rule's undecided proposal at `key` of the label `ENTRY`, whose source memory
    the source no longer holds, as a run's write builds it."""
    return copy_ops.copied_memory_row(
        _memory(key),
        org=ORG,
        namespace=naming.shadow_of(TEAM),
        agent="-",
        memory_key=key,
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"seeded/{key}")),
        version=1,
        value='"text"',
        from_memory_id=mid(key),
        from_namespace=SOURCE,
        actor="human:alice",
        now=NOW,
        proposed=True,
        origin=TRACE,
        label=labels.label_columns(ENTRY),
    )


async def _serves_entry(org: str, targets: Any) -> label_scope.LabelScope:
    """A caller served the label set of `ENTRY` in the destination's shadow."""
    shadows = {naming.shadow_of(TEAM): (ENTRY.label_set_id,)} if TEAM in (targets or ()) else {}
    return label_scope.LabelScope(targets=targets, shadows=shadows)


@needs_clickhouse
async def test_two_runs_fill_a_label_and_then_defer_it_over_stored_rows(
    runs: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destination's shadow holds 23 of the rule's undecided proposals of the label
    `ENTRY`, which the copy of every match of the source carries. The owner's first run
    writes two proposals, which fill the label, through `copy_one` into the stored rows,
    and its other three matches wait with no write. The statement that reads
    the rule's copies then counts 25 proposals under the key `copy_one` holds the label's
    bound to, so the second run's first write finds the label full and no other match is
    written or read again. Both runs are recorded alike. Fails when the key a write holds
    a label's bound to is not the key the stored rows of that label are counted under,
    which would switch the bound off."""
    import server.memory.store as memory_repo

    keys = tuple(f"a/{n}" for n in range(5))
    runs.ch = LocalCH(
        *_setup(*(_source(key) for key in keys)),
        _inserted([_seeded(f"s/{n:02d}") for n in range(MAX_PENDING - 2)]),
    )
    asked: list[str] = []

    async def get_by_key(identity: Any, key: str, **named: Any) -> Any:
        asked.append(key)
        return _memory(key)

    async def label_for_copy(*_: Any) -> LabelSet:
        return ENTRY

    async def no_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def insert(rows: list[Any], read: list[Any], **named: Any) -> int:
        runs.ch.setup.append(_inserted(rows))
        named["on_send"]()
        named["on_commit"]()
        return 0

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(label_scope, "_loader", _serves_entry)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", no_heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(labels, "label_for_copy", label_for_copy)
    monkeypatch.setattr(labels, "record_write", nothing)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)

    first = await run(ALICE, dry_run=False, revision=3)
    assert [(r.memory_key, r.status, r.reason) for r in first.rows] == [
        ("a/0", "applied", ""),
        ("a/1", "applied", ""),
        *((key, "noop", "deferred") for key in keys[2:]),
    ]
    assert asked == ["a/0", "a/1"]
    with acting_as(ALICE):
        held = await copy_rules.repo.copies(ORG, TEAM, "runbooks", SOURCE, [], listed=1, ch=runs.ch)
    assert (held["labelled"], held["shared"]) == ({_key(ENTRY): MAX_PENDING}, 0)

    asked.clear()
    second = await run(ALICE, dry_run=False, revision=3)
    assert [(r.memory_key, r.status, r.reason) for r in second.rows] == [
        ("a/0", "noop", "pending"),
        ("a/1", "noop", "pending"),
        *((key, "noop", "deferred") for key in keys[2:]),
    ]
    assert asked == ["a/2"]
    assert [_recorded(row) for row in runs.run_rows] == [("ran", "", 0, 0, 0)] * 2


@needs_clickhouse
@pytest.mark.parametrize("held", [MAX_PENDING - 1, MAX_PENDING], ids=["below", "at"])
async def test_a_copy_that_replaces_a_shared_proposal_is_written_whatever_its_label_holds(
    runs: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """The destination holds the rule's undecided proposal of `a/edited` under its own
    name, which every reader reads, and proposals of the label `ENTRY`, which the caller
    does not read, below or at their bound. The source's default label changed, so the
    copy of its edited text now carries `ENTRY`: the owner's run writes it in the shadow
    over the proposal every reader reads, whatever the label holds, and the record's
    `pending` counts that proposal replaced. Fails when the label's bound, which counts
    proposals the caller does not read, decides the record's `pending`."""
    import server.memory.store as memory_repo

    key = "a/edited"
    runs.ch = LocalCH(
        *_setup(_source(key, content_sha256=H2)),
        _proposal(key),
        _inserted([_seeded(f"s/{n:02d}") for n in range(held)]),
    )
    shared = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}"))
    old = _memory(
        key,
        namespace=TEAM,
        agent="-",
        memory_id=shared,
        status="proposed",
        cross_promoted_from_memory_id=mid(key),
        cross_promoted_from_namespace=SOURCE,
        source_trace=TRACE,
    )
    inserted: list[dict[str, Any]] = []
    superseded: list[Any] = []

    async def get_by_key(identity: Any, at: str, **named: Any) -> Any:
        return _memory(at, content_sha256=H2)

    async def label_for_copy(*_: Any) -> LabelSet:
        return ENTRY

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        # The proposal every reader reads, under the destination's own name.
        return {keys[1]: old}

    async def narrower(pairs: list[Any], **named: Any) -> list[bool]:
        return [False for _ in pairs]

    async def insert(rows: list[Any], read: list[Any], **named: Any) -> int:
        inserted.extend(rows)
        named["on_send"]()
        named["on_commit"]()
        return 0

    async def supersede(rows: list[Any], op: str) -> None:
        superseded.extend(rows)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr(labels, "label_for_copy", label_for_copy)
    monkeypatch.setattr(labels, "landings_wider", narrower)
    monkeypatch.setattr(labels, "record_write", nothing)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)

    out = await run(ALICE, dry_run=False, revision=3)
    assert [(r.memory_key, r.status, r.target_memory_id) for r in out.rows] == [
        (key, "applied", shared)
    ]
    [row] = inserted
    assert (row["namespace"], row["memory_id"], row["label_set_id"]) == (
        naming.shadow_of(TEAM),
        shared,
        ENTRY.label_set_id,
    )
    assert [r.memory_id for r in superseded] == [shared]
    (record,) = runs.run_rows
    assert _recorded(record) == ("ran", "", 0, 0, 0)


@pytest.mark.parametrize("held", [MAX_PENDING - 1, MAX_PENDING], ids=["room", "full"])
async def test_a_copys_label_holds_its_bound_before_the_destination_is_read(
    one: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """`copy_one` judges the copy's label once it is computed: a copy that carries a
    removal, which a reader the removal names does not read, is proposed while the rule
    holds fewer than its bound of proposals of that label, and counted there; otherwise it
    waits, with nothing read of the destination and nothing written. A copy every reader
    reads is held to no label's bound. Either way the run keeps the copy's label by its
    source's, and its audit row carries the label. Fails when a label's bound is not held,
    is held after the write, or holds a copy every reader reads."""

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(labels, "record_write", record_write)
    one.label = LabelSet((), ("n#0:everyone",), "person", "person")
    bound = LabelBound({REMOVED: held}, ())
    one.write["label_bound"] = bound
    out = await one.copy()
    assert bound.copy_of(one.source) == (REMOVED, one.label)
    if held < MAX_PENDING:
        assert out.status == "applied"
        assert [row["reach_removed"] for row, _, _ in one.inserts] == [["n#0:everyone"]]
        # The proposal written fills the label's bound.
        assert bound.waits(REMOVED, "")
    else:
        assert (out.status, out.reason, one.head_reads, one.inserts) == (
            "noop",
            "deferred",
            [],
            [],
        )
    # The run's audit row carries the label whatever its bound held.
    assert bound.entries() == [_entry(REMOVED)]
    # A copy every reader reads is proposed whatever a label's bound holds.
    one.label, one.inserts = LabelSet((), (), "person", "person"), []
    one.write["label_bound"] = LabelBound(
        {(TEAM, 0, (), ()): MAX_PENDING, REMOVED: MAX_PENDING}, ()
    )
    assert (await one.copy()).status == "applied"
    assert len(one.inserts) == 1
