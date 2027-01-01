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

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import audit_label, label_scope, naming
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
from server.memory.app import copy_rule_unattended, copy_rules, labels
from server.memory.app.copy_ops import Proposed
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.copy_rules import MAX_PENDING, LabelBound
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import LocalCH
from tests.unit.principals import ORG, acting_as
from tests.unit.test_copy_rule_preview import (
    _COLUMNS,
    NOW,
    PERSON,
    TEAM,
    _copy,
    _memory,
    _serves_team_set_7,
    _setup,
    _source,
    needs_clickhouse,
    run,
)
from tests.unit.test_copy_rule_preview import preview as preview
from tests.unit.test_copy_rule_preview import stubbed as stubbed
from tests.unit.test_copy_rule_run import ALICE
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
# label sets 8 and 9 in its shadow, and of a removal under its own name.
SET_8 = (naming.shadow_of(TEAM), 8, ("r2#0",), ())
SET_9 = (naming.shadow_of(TEAM), 9, ("r3#0",), ())
REMOVED = (TEAM, 0, (), ("n#0:everyone",))


def _entry(key: tuple[str, int, tuple[str, ...], tuple[str, ...]]) -> dict[str, object]:
    """The label entry an audit row carries for the label `key`."""
    name, label_set_id, entries, removed = key
    return {
        "namespace": name,
        "label_set_id": label_set_id,
        "input_namespaces": list(entries),
        "reach_removed": list(removed),
    }


async def test_a_label_at_its_bound_defers_its_match_and_hands_on_the_place(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for two proposals every reader reads. The plain match `p0` is
    proposed first. `l0`'s copy would be of label set 8, which holds its bound of
    undecided proposals, so it waits and hands its place to `l1`, of set 9, which holds
    one fewer: `l1` is proposed and fills set 9, so `l2` waits. The record counts the
    proposal every reader reads, and the owner's audit row carries set 8, whose proposals
    decided `l0`. Fails when a label holds more than its bound, when a match a label's
    bound deferred keeps its place, or when the audit row leaves out the label that
    deferred a match."""
    label = {"p0": None, "l0": SET_8, "l1": SET_9, "l2": SET_9}
    removal = {"reach_removed": ["r1#0:everyone"]}
    writes.read = [_memory(key, **({} if key == "p0" else removal)) for key in label]
    writes.copies.update(
        pending=MAX_PENDING - 2,
        shared=MAX_PENDING - 2,
        labelled={SET_8: MAX_PENDING, SET_9: MAX_PENDING - 1},
    )

    async def copy_one(row: Any, **named: Any) -> Proposed:
        # As `copy_ops.copy_one` holds the bound once it knows the copy's label.
        bound, key = named["label_bound"], label[row.memory_key]
        if key is not None and bound.full(key):
            return Proposed(Outcome("noop", "deferred", ""))
        if key is not None:
            bound.took(key)
        writes.written.append(row.memory_key)
        return Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"), everyone=not key)

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    seen = await run(ALICE)
    assert (seen.would_apply, seen.reasons) == (2, {"deferred": 2})
    out = await run(ALICE, dry_run=False, revision=3)
    assert writes.written == ["p0", "l1"]
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": ("applied", ""),
        "l0": ("noop", "deferred"),
        "l1": ("applied", ""),
        "l2": ("noop", "deferred"),
    }
    assert (out.applied, out.noop, out.reasons) == (2, 2, {"deferred": 2})
    (row,) = writes.run_rows
    assert (row["outcome"], row["applied"], row["pending"]) == ("ran", 1, MAX_PENDING - 1)
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert subject[audit_label.FIELD] == [_entry(SET_8)]


@pytest.mark.parametrize("held", [MAX_PENDING - 1, MAX_PENDING], ids=["room", "full"])
async def test_a_copys_label_holds_its_bound_before_the_destination_is_read(
    one: Any, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """`copy_one` judges the copy's label once it is computed: a copy that carries a
    removal, which a reader the removal names does not read, is proposed while the rule
    holds fewer than its bound of proposals of that label, and counted there; otherwise it
    waits, with nothing read of the destination and nothing written. A copy every reader
    reads is held to no label's bound. Fails when a label's bound is not held, is held
    after the write, or holds a copy every reader reads."""

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(labels, "record_write", record_write)
    one.label = LabelSet((), ("n#0:everyone",), "person", "person")
    bound = LabelBound({REMOVED: held})
    one.write["label_bound"] = bound
    out = await one.copy()
    if held < MAX_PENDING:
        assert out.status == "applied"
        assert [row["reach_removed"] for row, _, _ in one.inserts] == [["n#0:everyone"]]
        # The proposal written fills the label's bound.
        assert bound.full(REMOVED)
    else:
        assert (out.status, out.reason, one.head_reads, one.inserts) == (
            "noop",
            "deferred",
            [],
            [],
        )
        assert bound.entries() == [_entry(REMOVED)]
    # A copy every reader reads is proposed whatever a label's bound holds.
    one.label, one.inserts = LabelSet((), (), "person", "person"), []
    one.write["label_bound"] = LabelBound({(TEAM, 0, (), ()): MAX_PENDING, REMOVED: MAX_PENDING})
    assert (await one.copy()).status == "applied"
    assert len(one.inserts) == 1
