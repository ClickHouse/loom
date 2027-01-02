"""`memory.copy_rule.run` with `dry_run: false`: the gates that admit a run, the bound
on a rule's undecided proposals, how one row's refusal is reported, and the trace only a
run writes.

The reads are the stubs of `test_copy_rule_preview.py`, and the write of one proposal
(`copy_ops.copy_one`) is a stub that records its call, so each test names the rows a run
may write and fails when another is written.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import audit_label
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LabelTooWideError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import copy_rules, labels
from server.memory.app.copy_ops import Proposed, copied_memory_row
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.copy_rules import MAX_CANDIDATES, MAX_PENDING, LabelBound
from server.memory.domain.delete_marks import caller_trace, copy_rule_trace, set_aside_trace
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_SHA
from server.memory.domain.labels import SUPERSEDED_TRACE, LabelSet
from server.memory.store.copy_rules import candidates as read_candidates
from server.memory.store.pg_memory import AdmissionContendedError
from tests.unit.clickhouse_local import LocalCH, ddl
from tests.unit.principals import ORG, acting_as, principal
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve
from tests.unit.test_copy_rule_preview import (
    H1,
    H2,
    NOW,
    SOURCE,
    TEAM,
    _labelled,
    _labelled_copy,
    _memory,
    _rule,
    _serves_set_7,
    _setup,
    _source,
    mid,
    needs_clickhouse,
    run,
)
from tests.unit.test_copy_rule_preview import preview as preview
from tests.unit.test_copy_rule_preview import stubbed as stubbed

BOTH = (TEAM, SOURCE)
SHADOW = f"{SOURCE}~derived"
# The rule's owner, signed in; another person; and the owner's own service account.
ALICE = principal("writer", subject="alice", namespaces=BOTH, service_account=False)
BOB = principal("admin", subject="bob", namespaces=BOTH, service_account=False)
ROBOT = principal("admin", subject="alice", namespaces=BOTH, service_account=True)
# The copy's label as the server computes it, which the `one` fixture stubs.
_LABEL_FOR_COPY = labels.label_for_copy


@pytest.fixture
def writes(stubbed: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An enabled rule at revision 3 and a `copy_one` that records the key it is asked
    to copy and answers `applied`, or what `stubbed.returns` holds for the key, or raises
    what `stubbed.raises` holds for it.
    The rule's claim is recorded in `stubbed.claims` and held while `stubbed.claimed`,
    and the run rows stored in `stubbed.run_rows`, on a fleet that runs their table."""
    stubbed.rules["runbooks"] = _rule(enabled=True)
    stubbed.written, stubbed.named, stubbed.raises, stubbed.returns = [], [], {}, {}
    stubbed.claims, stubbed.claimed, stubbed.run_rows = [], True, []

    async def copy_one(row: Any, **named: Any) -> Proposed:
        stubbed.written.append((row.memory_key, named["namespace"], named["origin"]))
        stubbed.named.append({k: named[k] for k in ("scope", "actor", "audit_actor", "trigger")})
        if row.memory_key in stubbed.raises:
            raise stubbed.raises[row.memory_key]
        if row.memory_key in stubbed.returns:
            return Proposed(stubbed.returns[row.memory_key])
        return Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"), everyone=True)

    @asynccontextmanager
    async def holding(name: str, **named: Any) -> Any:
        stubbed.claims.append((name, named))
        yield stubbed.claimed

    async def insert(row: dict[str, Any], **_: Any) -> None:
        stubbed.run_rows.append(row)

    async def next_run_version(*_: Any) -> int:
        return len(stubbed.run_rows) + 1

    async def every_replica(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr(copy_rules.leases, "holding", holding)
    monkeypatch.setattr(copy_rules.run_repo, "insert", insert)
    monkeypatch.setattr(copy_rules.run_repo, "next_run_version", next_run_version)
    monkeypatch.setattr(copy_rules, "fleet_at", every_replica)
    return stubbed


async def real(auth: Any = ALICE, revision: int | None = 3, **over: Any) -> Any:
    return await run(auth, dry_run=False, revision=revision, **over)


# ---------------------------------------------------------------- the gates


async def test_a_caller_with_no_subject_cannot_run_a_rule(writes: Any) -> None:
    """A call with no principal, and a service account's token that names no subject,
    are refused before the source is asked for."""
    writes.read = [_memory("a")]
    nameless = principal("admin", subject="", namespaces=BOTH, service_account=True)
    for caller in (None, nameless):
        with pytest.raises(AuthInsufficientError, match="a person runs a copy rule"):
            await real(caller)
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])


async def test_a_service_account_under_the_owners_subject_runs_no_rule_without_a_schedule(
    writes: Any,
) -> None:
    """A service account is no owner, whatever subject it carries: its run is the
    requested one, which a rule with no live schedule refuses before a memory is
    read."""
    writes.read = [_memory("a")]
    with pytest.raises(AuthInsufficientError, match="has no live schedule"):
        await real(ROBOT)
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])
    # The same service account previews.
    assert (await run(ROBOT)).would_apply == 1


async def test_a_manual_run_passes_the_requests_scope_and_actor(writes: Any) -> None:
    """The owner's run reads in the scope of the owner's token and proposes under the
    token's actor. A run that passed the whole namespace for a token bounded to its own
    user would copy rows the token cannot read."""
    writes.read = [_memory("a")]
    bounded = principal(
        "writer",
        subject="alice",
        namespaces=BOTH,
        service_account=False,
        read_scope="own_user",
        read_user_id="u-alice",
    )
    await real(bounded)
    assert writes.named == [
        {
            "scope": ReadFilters(scope="own_user", user_id="u-alice", session_id=None),
            "actor": "human:alice",
            "audit_actor": "alice",
            "trigger": "manual",
        }
    ]
    assert writes.calls[0][-1] == "own_user"


async def test_only_the_owner_runs_a_rule(writes: Any) -> None:
    writes.read = [_memory("a")]
    with pytest.raises(AuthInsufficientError, match="only its owner runs a copy rule"):
        await real(BOB)
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])
    out = await real(ALICE)
    assert (out.applied, writes.written) == (1, [("a", TEAM, "copy_rule:runbooks@3")])


async def test_a_run_names_the_revision_it_previewed(writes: Any) -> None:
    writes.read = [_memory("a")]
    with pytest.raises(ValidationError, match="a run names the revision it previewed"):
        await real(revision=None)
    with pytest.raises(PreconditionFailedError) as stale:
        await real(revision=2)
    assert str(stale.value) == "the rule changed: preview revision 3 and run that"
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])
    assert (await real(revision=3)).applied == 1


async def test_a_paused_rule_previews_and_writes_nothing(writes: Any) -> None:
    writes.rules["runbooks"] = _rule(enabled=False)
    writes.read = [_memory("a")]
    with pytest.raises(PreconditionFailedError, match="the rule is paused"):
        await real()
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])
    out = await run(ALICE)
    assert (out.dry_run, out.would_apply, out.applied, writes.written) == (True, 1, 0, [])


async def test_a_rule_too_wide_writes_nothing(writes: Any) -> None:
    """A run never covers a part of what the rule selects: one row more than an
    evaluation judges refuses the run before the destination is read."""
    writes.read = [_memory(f"k{n:04d}") for n in range(MAX_CANDIDATES + 1)]
    with pytest.raises(ValidationError) as wide:
        await real()
    assert wide.value.extra == {"reason": "rule_too_wide"}
    assert [call[0] for call in writes.calls] == ["candidates"]
    assert writes.written == []
    # The same rows preview, truncated.
    assert (await run(ALICE)).truncated is True


@needs_clickhouse
async def test_a_run_reads_no_row_of_the_derived_shadow(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's run reads the source's own rows: a row of the source's shadow the owner
    is served is neither proposed nor counted, so the owner's run and the worker's, which
    reads no shadow, judge one rule alike. Fails when the run's read takes the shadow."""
    monkeypatch.setattr(copy_rules.repo, "candidates", read_candidates)
    monkeypatch.setattr(copy_rules.label_scope, "_loader", _serves_set_7)
    writes.ch = LocalCH(
        *_setup(_source("a/new")),
        _labelled("b/served", SHADOW, "label_set_id, input_namespaces", "7, ['r1#0']"),
    )
    out = await real()
    assert (out.matched, out.applied, out.refused, out.reasons) == (1, 1, 0, {})
    assert [key for key, _, _ in writes.written] == ["a/new"]


# ---------------------------------------------------------------- the writes


async def test_a_run_writes_each_new_match_and_names_it(writes: Any) -> None:
    writes.read = [_memory("a"), _memory("b", sensitivity="high"), _memory("c")]
    out = await real(limit=1)
    assert writes.written == [(key, TEAM, "copy_rule:runbooks@3") for key in ("a", "c")]
    assert (out.dry_run, out.matched, out.would_apply, out.applied, out.refused) == (
        False,
        3,
        0,
        2,
        1,
    )
    # Every proposal written is in the answer, past the limit; the refused row is not.
    assert [(r.memory_key, r.status, r.target_memory_id) for r in out.rows] == [
        ("a", "applied", "copy-of-a"),
        ("c", "applied", "copy-of-c"),
    ]


async def test_a_persons_run_is_stored_as_the_rules_last_run(
    writes: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a person's run that wrote stores no run row, so `memory.copy_rule.list`
    answers the rule as never run; when a preview stores one; when the row is not
    recorded as an unattended run's would be; or when a row that cannot be stored fails
    the run that wrote."""
    writes.read = [_memory("a"), _memory("b")]
    # Of the rule's undecided proposals the person reads two, and every reader reads one.
    writes.copies.update(pending=2, shared=1)
    await run(ALICE)
    assert writes.run_rows == []
    assert (await real()).pending == 2
    (row,) = writes.run_rows
    assert {k: row[k] for k in ("rule_id", "revision", "trigger", "started_at")} == {
        "rule_id": "runbooks",
        "revision": 3,
        "trigger": "manual",
        "started_at": NOW,
    }
    # After the run: the undecided proposals every reader reads, whoever ran it, and the
    # ones it wrote.
    assert (row["outcome"], row["reason"], row["applied"], row["failed"], row["pending"]) == (
        "ran",
        "",
        2,
        0,
        3,
    )
    # A run the rule's bound deferred whole is recorded `waiting`.
    writes.copies.update(pending=MAX_PENDING, shared=MAX_PENDING)
    await real()
    assert [(r["outcome"], r["reason"], r["applied"]) for r in writes.run_rows[1:]] == [
        ("waiting", "deferred", 0)
    ]
    writes.copies.update(pending=0, shared=0)

    # A row that cannot be stored is logged, and the run that wrote answers as made.
    async def unstored(*_: Any, **__: Any) -> None:
        raise BackendUnavailableError("the run row was not stored")

    monkeypatch.setattr(copy_rules.run_repo, "insert", unstored)
    with caplog.at_level("WARNING", logger=copy_rules.__name__):
        assert (await real()).applied == 2
    assert "the owner's run was not recorded: BackendUnavailableError" in caplog.text

    # Where a replica does not run the table yet, the run is made and stores no row.

    async def not_yet(_ch: Any, _migration: int) -> bool:
        return False

    monkeypatch.setattr(copy_rules, "fleet_at", not_yet)
    assert (await real()).applied == 2
    assert len(writes.run_rows) == 2


async def test_a_rule_holds_at_most_its_bound_of_undecided_proposals(writes: Any) -> None:
    """With 20 of the rule's proposals undecided a run writes the first five new
    matches in candidate order and defers the rest; a preview says the same."""
    writes.read = [_memory(f"k{n:02d}") for n in range(8)]
    writes.copies.update(pending=MAX_PENDING - 5, shared=MAX_PENDING - 5)
    seen = await run(ALICE)
    assert (seen.would_apply, seen.noop, seen.reasons) == (5, 3, {"deferred": 3})
    out = await real()
    assert [key for key, _, _ in writes.written] == [f"k{n:02d}" for n in range(5)]
    assert (out.applied, out.noop, out.pending, out.reasons) == (
        5,
        3,
        MAX_PENDING - 5,
        {"deferred": 3},
    )
    assert [r.memory_key for r in out.rows if r.reason == "deferred"] == ["k05", "k06", "k07"]
    # A rule at its bound writes nothing.
    writes.copies.update(pending=MAX_PENDING, shared=MAX_PENDING)
    writes.written = []
    full = await real()
    assert (full.applied, full.noop, writes.written) == (0, 8, [])


async def test_rows_a_run_refuses_hand_their_places_to_deferred_ones(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused write stores no proposal. Fails when kind rows whose copy every run
    refuses take the rule's room, so later candidates are deferred on every run and the
    rule proposes nothing again; or when a run hands on more places than
    `HANDED_ON_MAX`."""
    kinds = [f"d{n}" for n in range(3)]
    writes.read = [_memory(key) for key in [*kinds, "k0", "k1", "k2", "k3", "k4"]]
    writes.copies.update(pending=MAX_PENDING - 3, shared=MAX_PENDING - 3)
    apart = LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
    writes.raises = dict.fromkeys(kinds, apart)
    seen = await run(ALICE)
    assert (seen.would_apply, seen.reasons) == (3, {"deferred": 5})
    out = await real()
    assert [key for key, _, _ in writes.written] == [*kinds, "k0", "k1", "k2"]
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        **dict.fromkeys(kinds, ("refused", "kind_row_apart")),
        **dict.fromkeys(["k0", "k1", "k2"], ("applied", "")),
        **dict.fromkeys(["k3", "k4"], ("noop", "deferred")),
    }
    assert (out.applied, out.refused, out.noop) == (3, 3, 2)
    # A run hands on at most `HANDED_ON_MAX` places, so it writes at most that many more
    # rows than its room.
    monkeypatch.setattr(copy_rules, "HANDED_ON_MAX", 2)
    writes.written = []
    out = await real()
    assert [key for key, _, _ in writes.written] == [*kinds, "k0", "k1"]
    assert (out.applied, out.refused, out.reasons) == (
        2,
        3,
        {"kind_row_apart": 3, "deferred": 3},
    )
    # A failed write keeps its place for the next run.
    monkeypatch.setattr(copy_rules, "HANDED_ON_MAX", MAX_PENDING)
    writes.raises, writes.written = dict.fromkeys(kinds, RuntimeError("down")), []
    out = await real()
    assert [key for key, _, _ in writes.written] == kinds
    assert (out.applied, out.failed, out.reasons["deferred"]) == (0, 3, 5)
    # A run whose places all went to failed writes is `ran`: the bound had room.
    assert writes.run_rows[-1]["outcome"] == "ran"


async def test_a_place_passes_on_down_a_chain_of_refusals(writes: Any) -> None:
    """Fails when a deferred row that was handed a place and is refused in turn keeps the
    place, rather than passing it to the next deferred row; or when a refusal `copy_one`
    answers rather than raises, a source that changed or a key another row took since the
    evaluation, keeps its place."""
    keys = ["d0", "d1", "c0", "c1", "k0", "k1"]
    writes.read = [_memory(key) for key in keys]
    writes.copies.update(pending=MAX_PENDING - 1, shared=MAX_PENDING - 1)
    apart = LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
    writes.raises = dict.fromkeys(["d0", "d1"], apart)
    writes.returns = {
        "c0": Outcome("refused", "changed", ""),
        "c1": Outcome("refused", "collision", "copy-of-c1"),
    }
    out = await real()
    assert [key for key, _, _ in writes.written] == ["d0", "d1", "c0", "c1", "k0"]
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "d0": ("refused", "kind_row_apart"),
        "d1": ("refused", "kind_row_apart"),
        "c0": ("refused", "changed"),
        "c1": ("refused", "collision"),
        "k0": ("applied", ""),
        "k1": ("noop", "deferred"),
    }


async def test_a_refused_writes_place_goes_to_a_plain_row_first(writes: Any) -> None:
    """Fails when the place a refused write hands on goes to a deferred row that carries a
    removal ahead of a deferred plain one, so whether a plain row is written depends on a
    row some reader of the source does not read."""
    writes.read = [_memory("p0"), _memory("l0", reach_removed=["r1#0:everyone"]), _memory("p1")]
    writes.copies.update(pending=MAX_PENDING - 1, shared=MAX_PENDING - 1)
    apart = LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
    writes.raises = {"p0": apart}
    out = await real()
    assert [key for key, _, _ in writes.written] == ["p0", "p1"]
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "p0": ("refused", "kind_row_apart"),
        "l0": ("noop", "deferred"),
        "p1": ("applied", ""),
    }


async def test_a_run_whose_places_all_went_to_refusals_is_recorded_ran(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run that proposed nothing because every place went to a write it
    refused is recorded `waiting`, `deferred`, which tells the owner to decide proposals
    that do not exist; its row and `reasons` say why. A rule that holds its bound is still
    `waiting`."""
    monkeypatch.setattr(copy_rules, "HANDED_ON_MAX", 0)
    writes.read = [_memory(key) for key in ("d0", "d1", "k0")]
    writes.copies.update(pending=MAX_PENDING - 2, shared=MAX_PENDING - 2)
    apart = LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
    writes.raises = dict.fromkeys(["d0", "d1"], apart)
    out = await real()
    assert (out.applied, out.reasons) == (0, {"kind_row_apart": 2, "deferred": 1})
    writes.copies.update(pending=MAX_PENDING, shared=MAX_PENDING)
    await real()
    assert [(r["outcome"], r["reason"], r["applied"]) for r in writes.run_rows] == [
        ("ran", "", 0),
        ("waiting", "deferred", 0),
    ]


async def test_a_second_run_of_a_rule_at_once_writes_nothing(writes: Any) -> None:
    """Runs of one rule write one at a time, so each reads the proposals the one before
    it wrote: a run that finds the rule's claim held answers 503 before a memory is
    read. A preview takes no claim."""
    writes.read = [_memory("a")]
    writes.claimed = False
    with pytest.raises(OverloadedError, match="another run of this copy rule is writing"):
        await real()
    assert (writes.calls, writes.written) == ([], [])
    name = 'copy-rule-run:["acme", "team", "runbooks"]'
    assert writes.claims == [(name, {"ttl_s": copy_rules.RUN_CLAIM_TTL_S})]
    assert (await run(ALICE)).would_apply == 1
    assert len(writes.claims) == 1
    writes.claimed = True
    assert ((await real()).applied, len(writes.claims)) == (1, 2)


@pytest.mark.parametrize("read", ["rows_at_keys", "copies"])
async def test_a_read_that_fails_fails_the_run_and_nothing_is_written(
    writes: Any, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The destination's rows and the rule's copies are read before the first write. A
    read that fails is the call's failure: no answer and no write come from the reads
    that did answer."""
    writes.read = [_memory("a"), _memory("b")]

    async def down(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("the read did not answer")

    owner = copy_rules.memory_repo if read == "rows_at_keys" else copy_rules.repo
    monkeypatch.setattr(owner, read, down)
    with pytest.raises(BackendUnavailableError):
        await real()
    assert writes.written == []


async def test_one_refused_row_does_not_fail_the_run(writes: Any) -> None:
    """Each refusal of a row's write is that row's outcome and the run goes on: a 403,
    409, 422 or 423 is `refused` with a code, anything else is `failed`."""
    keys = [
        "a-removed",
        "b-blacklisted",
        "b-labelled",
        "c-held",
        "d-moved",
        "e-held-back",
        "f-broke",
        "g-ok",
    ]
    writes.read = [_memory(key) for key in keys]
    writes.raises = {
        "a-removed": ValidationError("refused by a previous deletion", reason="forgotten"),
        "b-blacklisted": HTTPException(422, detail={"code": "BLACKLISTED", "message": "m"}),
        "b-labelled": ValidationError("the label is too wide", reason="label_too_wide"),
        "c-held": HTTPException(423, detail={"code": "LOCKED", "message": "m"}),
        "d-moved": AdmissionContendedError("the memory changed while it was read"),
        "e-held-back": BackendUnavailableError("intake waits for an unfinished erasure"),
        "f-broke": RuntimeError("a statement with another row's text"),
    }
    out = await real()
    assert [key for key, _, _ in writes.written] == keys
    assert {r.memory_key: (r.status, r.reason) for r in out.rows} == {
        "a-removed": ("refused", "removed"),
        "b-blacklisted": ("refused", "blacklisted"),
        "b-labelled": ("refused", "label_too_wide"),
        "c-held": ("refused", "held"),
        "d-moved": ("failed", "admission_contended"),
        "e-held-back": ("failed", "backend_unavailable"),
        "f-broke": ("failed", "internal_error"),
        "g-ok": ("applied", ""),
    }
    assert (out.applied, out.refused, out.failed, out.matched) == (1, 4, 3, 8)
    assert "another row's text" not in out.model_dump_json()


async def test_a_copy_whose_source_stopped_matching_is_reported_and_kept(writes: Any) -> None:
    """The rule's accepted copies whose source it no longer selects are counted and
    listed after the candidates, and no write is made for them."""
    writes.read = [_memory("a")]
    gone = ("z/old", "copy-of-z", mid("z/old"))
    writes.copies.update(stopped=3, stopped_rows=[gone])
    out = await real()
    assert writes.written == [("a", TEAM, "copy_rule:runbooks@3")]
    assert (out.matched, out.applied, out.noop, out.reasons) == (1, 1, 3, {"stopped_matching": 3})
    last = out.rows[-1]
    assert (last.memory_key, last.status, last.reason) == ("z/old", "noop", "stopped_matching")
    assert (last.memory_id, last.target_memory_id) == (mid("z/old"), "copy-of-z")
    assert (last.agent, last.session_id, last.content_sha256) == ("", "", "")


async def test_the_run_row_records_each_proposal_written(writes: Any) -> None:
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    writes.read = [_memory("a"), _memory("b", status="proposed")]
    out = await real()
    sent = MemoryCopyRuleRunInput(
        org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False, revision=3
    )
    subject = op.audit_subject(sent, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["revision"], subject["applied"]) == (False, 3, 1)
    # What started the run, the trace its proposals carry and whose authority it ran on.
    assert (subject["trigger"], subject["executed_as"], subject["authorized_by"]) == (
        "manual",
        "copy_rule:runbooks@3",
        "alice",
    )
    assert (subject["refused"], subject["reasons"]) == (1, {"pending_review": 1})
    assert subject["applied_rows"] == [
        {"memory_key": "a", "target_memory_id": "copy-of-a", "content_sha256": "a" * 64}
    ]


# ---------------------------------------------------------------- the trace


def test_a_callers_trace_cannot_claim_a_rule() -> None:
    assert copy_rule_trace("runbooks", 3) == "copy_rule:runbooks@3"
    assert copy_rule_trace("runbooks") == "copy_rule:runbooks@"
    with pytest.raises(ValueError, match="may not start with 'copy_rule:'"):
        caller_trace("copy_rule:runbooks@3")
    assert caller_trace("ticket:42") == "ticket:42"
    body = {"org": ORG, "namespace": TEAM, "agent": "a", "memory_key": "k", "value": "v"}
    with pytest.raises(ValueError, match="copy_rule:"):
        MemorySetInput(**body, source_trace="copy_rule:runbooks@3")


def test_a_copy_of_a_rule_made_copy_carries_no_rule_origin() -> None:
    def copied(src: Any, **named: Any) -> dict[str, Any]:
        return copied_memory_row(
            src,
            org=ORG,
            namespace="elsewhere",
            agent="-",
            memory_key=src.memory_key,
            memory_id=mid("copy"),
            version=2,
            value='"text"',
            from_memory_id=src.memory_id,
            from_namespace=src.namespace,
            actor="human:alice",
            **named,
        )

    made = _memory("a", source_trace="copy_rule:runbooks@3")
    assert copied(made)["source_trace"] == ""
    # Any other trace is carried, as before.
    assert copied(_memory("a", source_trace="ticket:42"))["source_trace"] == "ticket:42"
    # A run's own row names the rule and is a proposal; a copy by hand is neither.
    row = copied(_memory("a", source_trace="ticket:42"), proposed=True, origin="copy_rule:r@1")
    assert (row["source_trace"], row["status"], row["requires_review"]) == (
        "copy_rule:r@1",
        "proposed",
        1,
    )
    plain = copied(_memory("a"))
    assert (plain["status"], plain["requires_review"]) == ("active", 0)


async def test_a_labelled_candidate_is_proposed_as_any_other(writes: Any) -> None:
    """A copy computes its own label from the row it copies, so the evaluation judges a
    candidate that carries a label or a removal as any other: it takes a slot under the
    bound, after every match that carries no removal entry, and is proposed after them.
    Fails when a labelled candidate is left out of the run, or takes a slot ahead of a
    plain one."""
    writes.read = [
        _memory("a1", reach_removed=["r1#0:everyone"]),
        _memory("a2", reach_removed=[f"{TEAM}#2:everyone"]),
        _memory("b1"),
    ]
    writes.copies.update(pending=MAX_PENDING - 2, shared=MAX_PENDING - 2)
    seen = await run(ALICE)
    assert (seen.would_apply, seen.noop, seen.reasons) == (2, 1, {"deferred": 1})
    out = await real()
    assert [key for key, _, _ in writes.written] == ["b1", "a1"]
    assert (out.applied, out.refused) == (2, 0)
    assert ("rows_at_keys", ORG, TEAM, ["a1", "a2", "b1"]) in writes.calls


# ---------------------------------------------------------------- one proposal's write


@pytest.fixture
def one(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`copy_one` of the candidate `read` over a source and a destination head the test
    sets, with the insert and the audit row recorded instead of sent."""
    import server.memory.store as memory_repo
    from server.memory.app import copy_ops

    state = SimpleNamespace(
        read=_memory("a"),
        source=_memory("a"),
        head=None,
        other=None,
        inserts=[],
        audits=[],
        checked=[],
        head_reads=[],
        label=LabelSet((), (), "person", "person"),
    )

    async def get_by_key(identity: Any, key: str, **named: Any) -> Any:
        assert (identity.namespace, identity.agent, key) == (SOURCE, "writer", "a")
        assert (named["fresh"], named["scope"]) == (True, WHOLE_NAMESPACE)
        return state.source

    async def heads(keys: list[Any], **named: Any) -> dict[Any, Any]:
        state.head_reads.append(keys)
        # The copy's identity under the name it is stored in, then under the other one.
        names = (TEAM, shadow_of(TEAM))
        assert keys == [
            (ORG, n, "-", "-", "-", "a") for n in (names[::-1] if state.label.entries else names)
        ]
        assert (named["sequential"], named["include_tombstoned"]) == (True, True)
        held = zip(keys, (state.head, state.other), strict=True)
        return {key: row for key, row in held if row is not None}

    async def label_for_copy(org: str, src: Any, target: str, writer: Any) -> LabelSet:
        # The copy is the rule owner's, whoever asked for the run.
        assert (org, src.memory_key, target, writer) == (ORG, "a", TEAM, "alice")
        return state.label

    async def insert(rows: list[Any], read: list[Any], **named: Any) -> int:
        sent = {k: v for k, v in named.items() if k not in ("ch", "on_send", "on_commit")}
        state.inserts.append((rows[0], read[0], sent))
        named["on_send"]()
        named["on_commit"]()
        return 0

    async def enforce(**named: Any) -> None:
        state.checked.append((named["namespace"], named["value"]))

    async def emit(**named: Any) -> str:
        state.audits.append(named)
        return ""

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", enforce)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr("server.memory.app.labels.label_for_copy", label_for_copy)

    write: dict[str, Any] = {
        "namespace": TEAM,
        "origin": "copy_rule:runbooks@3",
        "selects": lambda src: "runbook" in src.tags,
        "scope": WHOLE_NAMESPACE,
        "source_label": LabelScope(targets=(SOURCE,)),
        "label_bound": LabelBound({}, ()),
        "actor": "human:alice",
        "audit_actor": "sa:scheduler",
        "trigger": "request",
        "now": NOW,
        "ch": None,
    }

    async def copy(trigger: str = "request", caller: Any = ALICE) -> Outcome:
        with acting_as(caller):
            state.proposed = await copy_ops.copy_one(
                state.read, **{**write, "trigger": trigger, "replaces": ""}
            )
        return state.proposed.outcome

    async def propose() -> Outcome:
        """The run's outcome of the row (`copy_rules._propose`), a refusal included."""
        with acting_as(ALICE):
            judged = Outcome("would_apply", "", "")
            return (await copy_rules._propose(_memory("a"), judged, waits=False, **write)).outcome

    state.copy, state.propose, state.write = copy, propose, write
    return state


def _held(**over: Any) -> Any:
    """The destination's row at the copy identity: this source's copy unless overridden."""
    fields: dict[str, Any] = {
        "namespace": TEAM,
        "agent": "-",
        "memory_id": mid("the-copy"),
        "version": 9,
        "cross_promoted_from_memory_id": mid("a"),
        "cross_promoted_from_namespace": SOURCE,
    }
    return _memory("a", **{**fields, **over})


async def test_a_new_match_is_written_as_the_owners_proposal(one: Any) -> None:
    out = await one.copy()
    [(row, head, named)] = one.inserts
    assert (out.status, out.target_memory_id) == ("applied", row["memory_id"])
    # The key is held to the head read, and the row's value is not recorded as refused.
    assert (head, named) == (None, {"exact": True})
    assert (row["namespace"], row["agent"], row["user_id"], row["session_id"]) == (
        TEAM,
        "-",
        "-",
        "-",
    )
    assert (row["status"], row["requires_review"], row["actor"], row["source_class"]) == (
        "proposed",
        1,
        "human:alice",
        "imported",
    )
    assert (row["source_trace"], row["cross_promoted_from_namespace"]) == (
        "copy_rule:runbooks@3",
        SOURCE,
    )
    assert (str(row["cross_promoted_from_memory_id"]), row["content_sha256"]) == (mid("a"), H1)
    assert one.checked == [(TEAM, '"text"')]
    [audit] = one.audits
    # The audit row is the requester's; the proposal above is the owner's.
    assert (audit["event_type"], audit["namespace"], audit["actor"]) == (
        "memory.copy_to",
        TEAM,
        "sa:scheduler",
    )
    assert audit["subject"] == {
        "from_namespace": SOURCE,
        "from_memory_key": "a",
        "to_namespace": TEAM,
        "to_memory_id": row["memory_id"],
        "memory_key": "a",
        "memory_type": "semantic",
        "rationale": "",
        "proposed": True,
        "copy_rule": "runbooks@3",
        "trigger": "request",
        "executed_as": "copy_rule:runbooks@3",
        "authorized_by": "alice",
        # The copy's label, as a write's audit row carries it: the owner's copy.
        "writer_rule": "person",
        "writer_kind": "person",
        "label_checked": True,
        "declaration": "",
        "derived_from_run": "",
    }


async def test_a_proposal_carries_an_expiry_that_anonymizes_its_source(one: Any) -> None:
    """Fails when a run's proposal of a source whose expiry anonymizes it has no expiry:
    once accepted it would keep the text that expiry removes. An expiry that deletes the
    source is not carried, and the run's outcome is any new match's."""
    expiry = {
        "expires_at": NOW + timedelta(days=7),
        "on_expire": "anonymize",
        "expire_reason": "task done",
    }
    one.read = one.source = _memory("a", **expiry)
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, out.reason, out.target_memory_id) == ("applied", "", row["memory_id"])
    assert {c: row[c] for c in expiry} == expiry
    assert (row["status"], row["requires_review"]) == ("proposed", 1)
    one.inserts.clear()
    one.read = one.source = _memory("a", **{**expiry, "on_expire": "tombstone"})
    assert (await one.copy()).status == "applied"
    [(row, _, _)] = one.inserts
    assert [row[c] for c in expiry] == [None, "", ""]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [("rejected", ("refused", "rejected")), ("proposed", ("noop", "pending"))],
    ids=["rejected", "undecided"],
)
async def test_a_redacted_copy_that_was_rejected_or_waits_is_not_proposed_again(
    one: Any, status: str, outcome: tuple[str, str]
) -> None:
    """The proposal carried its source's expiry and the sweep anonymized it, so it holds
    the marker's hash, while the source, whose expiry moved since, is still served. Fails
    when the run writes again the text a reviewer rejected, or over the proposal that
    waits, because the hashes differ."""
    one.head = _held(
        status=status,
        content_sha256=ANONYMIZED_SHA,
        redacted_at=NOW,
        redaction_reason=ANONYMIZED_REASON,
    )
    assert await one.copy() == Outcome(*outcome, mid("the-copy"))
    assert (one.inserts, one.audits) == ([], [])


@pytest.mark.parametrize(
    "source",
    [
        None,
        _memory("a", content_sha256=H2),
        _memory("a", sensitivity="high"),
        _memory("a", tags=[]),
        _memory("a", memory_id=mid("another")),
        # A newer row of the source's derived shadow at the same identity and key, which
        # the read picks over the evaluated row: it is another row, not a labelled source.
        _memory("a", version=9, namespace=SHADOW, label_set_id=7, input_namespaces=["r1#0"]),
        _memory(
            "a",
            version=9,
            memory_id=mid("another"),
            namespace=SHADOW,
            label_set_id=7,
            input_namespaces=["r1#0"],
        ),
    ],
    ids=["gone", "edited", "excluded", "unselected", "replaced", "shadow", "shadow_another_id"],
)
async def test_a_source_that_changed_since_the_evaluation_is_refused(one: Any, source: Any) -> None:
    """A row of the source's shadow the read picks over the evaluated row is another row:
    fails when it is copied in place of the row the evaluation judged, or when the
    destination's blacklist is not judged first, on the value the evaluation read."""
    one.source = source
    assert await one.copy() == Outcome("refused", "changed", "")
    assert (one.inserts, one.audits, one.checked) == ([], [], [(TEAM, '"text"')])


async def test_the_head_is_judged_again_before_the_write(one: Any) -> None:
    """A copy another run proposed since the evaluation is reported and not rewritten."""
    one.head = _held(status="proposed")
    assert await one.copy() == Outcome("noop", "pending", mid("the-copy"))
    # The write names the row it judged beside, with its label columns, for the audit row.
    decided_by = one.proposed.decided_by
    assert (decided_by["memory_id"], decided_by["namespace"], decided_by["label_set_id"]) == (
        mid("the-copy"),
        TEAM,
        0,
    )
    one.head = _held(tombstoned_at=NOW)
    assert await one.copy() == Outcome("refused", "removed", mid("the-copy"))
    assert (one.inserts, one.audits) == ([], [])


async def test_a_copy_over_a_rejected_copy_keeps_its_id_and_one_over_a_tombstone_does_not(
    one: Any,
) -> None:
    one.head = _held(status="rejected", content_sha256=H2)
    kept = await one.copy()
    one.head = _held(tombstoned_at=NOW, content_sha256=H2)
    fresh = await one.copy()
    (first, first_head, _), (second, second_head, _) = one.inserts
    assert (kept.target_memory_id, first["memory_id"]) == (mid("the-copy"), mid("the-copy"))
    assert fresh.target_memory_id == second["memory_id"] != mid("the-copy")
    # Each lands above the head it was judged against.
    assert first["version"] > first_head.version and second["version"] > second_head.version
    assert (first["status"], second["tombstoned_at"]) == ("proposed", None)


async def test_a_labelled_copy_supersedes_the_version_under_the_other_name(
    one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled copy is stored in the destination's shadow. Fails when the live version
    of the key under the destination's own name is left served beside it, or is
    tombstoned with another trace than every other write's supersede."""
    from server.memory.app import handlers

    tombstoned: list[tuple[list[Any], str, str, bool]] = []

    async def tombstone(rows: list[Any], *, trace: str, op: str, superseded: bool) -> list[Any]:
        tombstoned.append((list(rows), trace, op, superseded))
        return list(rows)

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    async def unlinked(pairs: Any, **_: Any) -> list[bool]:
        # The copy carries its copy's id into the shadow, judged by the cases below.
        return [False]

    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "landings_wider", unlinked)
    one.label = LabelSet(("k#0",), (), "person", "person")
    one.other = _held(status="rejected", content_sha256=H2)
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, row["namespace"]) == ("applied", shadow_of(TEAM))
    assert tombstoned == [([one.other], SUPERSEDED_TRACE, "memory.copy_rule.run", True)]
    # Not every reader of the destination reads it, so the run record counts it for none.
    assert one.proposed.everyone is False


async def test_a_copy_that_carries_a_removal_is_not_counted_for_every_reader(
    one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy whose label names no entry but carries a removal is stored under the
    destination's own name, and a reader the removal names does not read it. Fails when
    such a proposal is counted as one every reader of the destination reads."""

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(labels, "record_write", record_write)
    one.label = LabelSet((), ("n#0:everyone",), "person", "person")
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, row["namespace"], row["reach_removed"]) == (
        "applied",
        TEAM,
        ["n#0:everyone"],
    )
    assert one.proposed.everyone is False


@pytest.mark.parametrize(
    ("held", "retired"),
    [(("k#0", "legal#0"), True), (("k#0",), False)],
    ids=["narrower", "same_label"],
)
async def test_a_copy_over_its_copy_in_the_shadow_under_a_narrower_label_retires_its_links(
    one: Any, monkeypatch: pytest.MonkeyPatch, held: tuple[str, ...], retired: bool
) -> None:
    """The rule's undecided copy is stored in the shadow under `k` and `legal`, and the
    source now reads `k` alone: the copy written over it keeps its id, since the caller
    reads that copy. Fails when its links to the turns stored in the shadow beside the old
    version stay live, which readers of `k` alone then open; or when a copy under the same
    label retires them."""
    from server.core import label_scope
    from server.memory.app import handlers
    from server.memory.store import apart_turns

    async def serves_the_copy(org: str, targets: Any) -> Any:
        return label_scope.LabelScope(targets=targets, shadows={shadow_of(TEAM): (copy_set,)})

    done: list[Any] = []

    async def retire(org: str, shadow: str, rows: list[Any], **_: Any) -> list[Any]:
        done.append(("retired", shadow, rows, len(one.inserts)))
        return []

    async def landed(rows: list[Any], *, op: str, confirmed: bool, ch: Any = None) -> None:
        done.append(("landed", op, confirmed, len(one.inserts)))

    async def tombstone(rows: list[Any], **_: Any) -> list[Any]:
        return list(rows)

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    copy_set = LabelSet(held, (), "person", "person").label_set_id
    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(labels, "retire_landed_rows", landed)
    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(label_scope, "_loader", serves_the_copy)
    one.label = LabelSet(("k#0",), (), "person", "person")
    one.head = _held(
        namespace=shadow_of(TEAM),
        status="proposed",
        content_sha256=H2,
        input_namespaces=held,
        label_set_id=copy_set,
    )
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.target_memory_id, row["namespace"]) == (mid("the-copy"), shadow_of(TEAM))
    expected = [
        ("retired", shadow_of(TEAM), [("a", mid("the-copy"))], 0),
        ("landed", "memory.copy_rule.run", True, 1),
    ]
    assert done == (expected if retired else [])


@pytest.mark.parametrize(
    ("beside", "retired"),
    [(None, True), (("k#0", "legal#0"), True), (("k#0",), False)],
    ids=["no_head", "narrower_beside", "same_label_beside"],
)
async def test_a_copy_that_carries_its_copys_id_into_the_shadow_is_judged_by_its_heads(
    one: Any, monkeypatch: pytest.MonkeyPatch, beside: tuple[str, ...] | None, retired: bool
) -> None:
    """The rule's undecided copy is under the destination's own name, and the source now
    reads `k`: the copy written into the shadow keeps that copy's id, with no head at its
    identity there. Fails when its links to the turns stored in the shadow stay live with
    no head of the id under its key there to judge them by, or beside a head of it at
    another identity under `k` and `legal`; or when one beside a head under `k` retires
    them; or when those heads, which the request may not be served, are read on its
    counted work."""
    from server.core import diagnostics
    from server.memory.app import handlers
    from server.memory.store import apart_turns

    done: list[Any] = []
    asked: list[list[Any]] = []

    async def heads(rows: list[Any], **_: Any) -> list[list[Any]]:
        assert diagnostics.codes_only()
        asked.append([(r["namespace"], r["memory_id"], r["memory_key"]) for r in rows])
        if beside is None:
            return [[]]
        head = _held(
            namespace=shadow_of(TEAM),
            agent="b",
            input_namespaces=beside,
            label_set_id=LabelSet(beside, (), "person", "person").label_set_id,
        )
        return [[head]]

    async def retire(org: str, shadow: str, rows: list[Any], **_: Any) -> list[Any]:
        done.append(("retired", shadow, rows))
        return []

    async def landed(rows: list[Any], *, op: str, confirmed: bool, ch: Any = None) -> None:
        done.append(("landed", op, confirmed))

    async def tombstone(rows: list[Any], **_: Any) -> list[Any]:
        return list(rows)

    async def record_write(*args: Any, **named: Any) -> None:
        return None

    monkeypatch.setattr(labels, "heads_under_keys", heads)
    monkeypatch.setattr(apart_turns, "retire_links_of", retire)
    monkeypatch.setattr(labels, "retire_landed_rows", landed)
    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    monkeypatch.setattr(labels, "record_write", record_write)
    one.label = LabelSet(("k#0",), (), "person", "person")
    one.other = _held(status="proposed", content_sha256=H2)
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.target_memory_id, row["namespace"]) == (mid("the-copy"), shadow_of(TEAM))
    assert asked == [[(shadow_of(TEAM), mid("the-copy"), "a")]]
    expected = [
        ("retired", shadow_of(TEAM), [("a", mid("the-copy"))]),
        ("landed", "memory.copy_rule.run", True),
    ]
    assert done == (expected if retired else [])


def _labels_from_source(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy's label as the server computes it (`labels.label_for_copy`), over a source
    whose default label names `k` and a destination whose default label names what the
    answer's `team_default` holds; the label state written, recorded in `recorded`."""
    from server.auth import namespace_labels
    from server.auth.namespace_labels import NamespaceLabelFacts
    from server.core.label_scope import TargetGrants
    from server.memory.app import run_reads

    state: dict[str, Any] = {"team_default": frozenset(), "recorded": []}

    async def label_state(org: str, names: Any, **_: Any) -> dict[str, NamespaceLabelFacts]:
        assert list(names) == [SOURCE]
        return {SOURCE: NamespaceLabelFacts(default_label=("k",)), "k": NamespaceLabelFacts()}

    async def person_writes(org: str, namespace: str) -> bool:
        return False

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        assert target == TEAM
        return TargetGrants(target, default_label=state["team_default"])

    async def ready() -> bool:
        return True

    async def record_write(*args: Any, **named: Any) -> None:
        state["recorded"].append(args)

    monkeypatch.setattr(labels, "label_for_copy", _LABEL_FOR_COPY)
    monkeypatch.setattr(run_reads, "label_state", label_state)
    monkeypatch.setattr(namespace_labels, "label_person_writes", person_writes)
    monkeypatch.setattr(namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(labels, "record_write", record_write)
    return state


@pytest.mark.parametrize(
    "kind",
    [{"memory_type": "decision"}, {"memory_type": "experiment"}, {"tags": ["runbook", "decision"]}],
    ids=["decision", "experiment", "tagged_decision"],
)
async def test_a_kind_rows_copy_stored_apart_is_refused_with_its_reason(
    one: Any, kind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy keeps its source's type and tags. Fails when a run writes a decision's or
    another kind's row whose label stores its copy in the destination's shadow, beside no
    typed record; when the refusal fails the run, or names another reason than
    `kind_row_apart`, which tells the owner that no change to the label lets it through;
    when anything is written, audited or entered in the label state first; when the
    destination's rows are read first, so the refusal could depend on what they hold; or
    when its blacklist, which reads no row, is not judged before the label."""
    state = _labels_from_source(monkeypatch)
    one.source = _memory("a", **kind)
    assert await one.propose() == Outcome("refused", "kind_row_apart", "")
    assert (one.inserts, one.audits, one.head_reads, state["recorded"]) == ([],) * 4
    assert one.checked == [(TEAM, '"text"')]
    # The same row is written in the destination where its label is a removal there, and
    # a row of no kind is written in the shadow.
    state["team_default"], one.label = frozenset({"k"}), LabelSet((), (), "person", "person")
    out = await one.propose()
    state["team_default"], one.label = frozenset(), LabelSet(("k#0",), (), "person", "person")
    one.source = _memory("a")
    apart = await one.propose()
    (first, _, _), (second, _, _) = one.inserts
    assert (out.status, first["namespace"], first["reach_removed"]) == (
        "applied",
        TEAM,
        ["k#0:default_label"],
    )
    assert first["memory_type"] == _memory("a", **kind).memory_type
    assert (apart.status, second["namespace"], second["input_namespaces"]) == (
        "applied",
        shadow_of(TEAM),
        ["k#0"],
    )


async def test_a_single_user_servers_copy_lands_in_the_destination_unlabelled(
    one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off the one user reads every namespace, under the plain filter, which
    reads no shadow. Fails when a copy rule's copy of a labelled source is labelled, so
    stored in the destination's shadow where the user can neither review nor read it."""
    monkeypatch.setattr(labels, "label_for_copy", _LABEL_FOR_COPY)
    serve(monkeypatch)
    one.source = _memory("a", input_namespaces=["r1#0"], reach_removed=["n#0:everyone"])
    one.read = one.source
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, row["namespace"]) == ("applied", TEAM)
    assert (row["input_namespaces"], row["label_set_id"], row["reach_removed"]) == ([], 0, [])
    # Every reader of the destination reads it, so the run record counts it.
    assert one.proposed.everyone is True


async def test_a_locked_head_is_not_replaced(one: Any) -> None:
    """A lock on the copy the write would replace decides the outcome: `held`, beside that
    row, which the run's audit row takes the label of. Fails when the locked copy is
    written over, or the outcome names no row."""
    locked = {"lock_mode": "read_only", "lock_reason": "kept as it is"}
    one.head = _held(status="rejected", content_sha256=H2, **locked)
    assert await one.copy() == Outcome("refused", "held", mid("the-copy"))
    assert one.proposed.decided_by["memory_id"] == mid("the-copy")
    assert one.inserts == []


# A removal entry of the destination the caller does not hold: a row that carries it is
# hidden from the caller.
_UNHELD = "r9#0:default_label"


async def _hides_r9(org: str, targets: Any) -> Any:
    """The label scope of a caller who does not hold `_UNHELD` and reads no label set of
    the destination's shadow."""
    from server.core import label_scope

    return label_scope.LabelScope(targets=targets, unheld={TEAM: (_UNHELD,)})


@pytest.mark.parametrize(
    "state",
    [
        {"status": "proposed", "content_sha256": H2},
        {"status": "proposed"},
        {},
        {"tombstoned_at": NOW},
    ],
    ids=["undecided_of_an_earlier_text", "undecided", "accepted", "removed"],
)
async def test_the_owners_proposal_over_a_copy_it_is_not_served_is_one_over_none(
    one: Any, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    """The row at the copy's identity is the source's earlier copy, which carries a removal
    the owner does not hold. The owner's run proposes the source as over no copy:
    `applied`, under a new id, held to that row and above it, and the audit row names the
    new id. Fails when the hidden copy decides the outcome or lends the proposal its id."""
    from server.core import label_scope

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    one.head = _held(reach_removed=[_UNHELD], **state)
    out = await one.copy(trigger="manual")
    [(row, head, _)] = one.inserts
    assert (out.status, out.reason, out.target_memory_id) == ("applied", "", row["memory_id"])
    assert row["memory_id"] != mid("the-copy") and one.proposed.decided_by is None
    assert head is one.head and row["version"] > one.head.version
    assert one.audits[0]["subject"]["to_memory_id"] == row["memory_id"]


@pytest.mark.parametrize("accepted", [False, True], ids=["undecided", "accepted"])
async def test_a_copy_the_owner_is_not_served_under_the_other_name_is_no_copy(
    one: Any, monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    """The source's earlier copy is stored in the destination's shadow under a label set
    the owner does not read, and the proposal lands in the destination itself, under a new
    id. An undecided copy is superseded as private work (`labels.supersede_unserved`); an
    accepted one stays live beside the proposal, which retires no fact. Fails when the
    hidden copy decides the outcome or lends its id, is superseded as the request's own
    work, or is superseded while it holds a fact."""
    from server.core import label_scope

    gone: list[tuple[str, list[Any]]] = []

    async def other_name(rows: list[Any], op: str) -> None:
        gone.extend([("served", list(rows))] if rows else [])

    async def unserved(rows: list[Any], op: str) -> None:
        gone.extend([("not served", list(rows))] if rows else [])

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    monkeypatch.setattr(labels, "supersede_other_name", other_name)
    monkeypatch.setattr(labels, "supersede_unserved", unserved)
    state = {} if accepted else {"status": "proposed", "content_sha256": H2}
    one.other = _held(namespace=shadow_of(TEAM), label_set_id=8, input_namespaces=["r2#0"], **state)
    out = await one.copy(trigger="manual")
    [(row, head, _)] = one.inserts
    assert (out.status, head, row["namespace"]) == ("applied", None, TEAM)
    assert out.target_memory_id == row["memory_id"] != mid("the-copy")
    assert gone == ([] if accepted else [("not served", [one.other])])


@pytest.mark.parametrize(
    "hold", [{"lock_mode": "read_only"}, {"pinned": True}], ids=["locked", "pinned"]
)
@pytest.mark.parametrize(
    "where",
    [
        {"reach_removed": [_UNHELD]},
        {"reach_removed": [_UNHELD], "status": "proposed"},
        {"namespace": shadow_of(TEAM), "label_set_id": 8, "status": "proposed"},
        {"namespace": shadow_of(TEAM), "label_set_id": 8, "status": "rejected"},
    ],
    ids=["accepted_here", "undecided_here", "undecided_under_the_other_name", "rejected_there"],
)
async def test_a_lock_or_a_pin_on_a_copy_the_owner_is_not_served_still_refuses_its_proposal(
    one: Any, monkeypatch: pytest.MonkeyPatch, where: dict[str, Any], hold: dict[str, Any]
) -> None:
    """A lock or a pin on the hidden copy the proposal would write over, at the identity
    the run lands on, or supersede under the other name, refuses it, `held` beside that
    copy, which the run answers as a collision, as either refuses `memory.copy_to`. Fails
    when a lock or a pin the owner cannot see is written over or superseded."""
    from server.core import label_scope

    gone: list[Any] = []

    async def supersede(rows: list[Any], op: str) -> None:
        gone.extend(rows)

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    monkeypatch.setattr(labels, "supersede_unserved", supersede)
    copy = _held(content_sha256=H2, **where, **hold)
    if copy.namespace == TEAM:
        one.head = copy
    else:
        one.other = copy
    assert await one.copy(trigger="manual") == Outcome("refused", "held", mid("the-copy"))
    assert (one.inserts, gone, one.proposed.decided_by["memory_id"]) == ([], [], mid("the-copy"))


async def test_a_pin_on_a_copy_the_owner_is_served_refuses_its_proposal_by_name(
    writes: Any, one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's undecided copy of an earlier text, which the owner reads, is pinned.
    The owner's run refuses the proposal over it, `held` with the copy's id, as it is
    told of a lock on a copy it reads, and a scheduled run refuses it as well. Fails when
    a run writes over the pinned copy, which the proposal's reset of the pin column would
    undo, or answers the owner as for a copy it does not read."""
    from server.memory.app import copy_ops

    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)
    writes.read = [_memory("a")]
    writes.held = [
        _held_copy(
            "a", memory_id=mid("the-copy"), status="proposed", content_sha256=H2, tombstoned_at=None
        )
    ]
    one.head = _held(status="proposed", content_sha256=H2, pinned=True)
    out = await real()
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("a", "refused", "held", mid("the-copy"))
    ]
    scheduled = await one.copy(trigger="schedule", caller=None)
    assert (scheduled, one.inserts) == (Outcome("refused", "held", mid("the-copy")), [])


@needs_clickhouse
async def test_a_copy_a_publication_request_lets_in_keeps_its_id_in_the_preview_and_the_write(
    preview: Any, one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's undecided copy of an earlier text is stored in the destination's
    shadow under label set 8, which the caller reads only through an open publication
    request of that version. Both the preview's read and the write's test of the row admit
    it as `memory.get` serves it, so the preview names the copy and the run writes the
    proposal over it under its id, superseding it as the request's own work. Fails when
    the write judges the copy by another condition than the evaluation, so that the run
    writes under another id than the preview named."""
    from server.core import label_scope

    copy_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/a"))
    request = label_scope.RequestedRow(
        memory_id=copy_id, label_set_id=8, content_sha256=H2, target=TEAM
    )

    async def requested(org: str, targets: Any) -> Any:
        asked = {shadow_of(TEAM): (request,)} if TEAM in (targets or ()) else {}
        return label_scope.LabelScope(targets=targets, requested=asked)

    gone: list[tuple[str, list[Any]]] = []

    async def other_name(rows: list[Any], op: str) -> None:
        gone.extend([("served", list(rows))] if rows else [])

    async def unserved(rows: list[Any], op: str) -> None:
        gone.extend([("not served", list(rows))] if rows else [])

    preview.ch = LocalCH(
        *_setup(_source("a")), _labelled_copy("a", 8, status="proposed", content_sha256=H2)
    )
    monkeypatch.setattr(label_scope, "_loader", requested)
    monkeypatch.setattr(labels, "supersede_other_name", other_name)
    monkeypatch.setattr(labels, "supersede_unserved", unserved)
    out = await run()
    assert [(r.memory_key, r.status, r.target_memory_id) for r in out.rows] == [
        ("a", "would_apply", copy_id)
    ]
    one.other = _held(
        namespace=shadow_of(TEAM),
        label_set_id=8,
        memory_id=copy_id,
        status="proposed",
        content_sha256=H2,
    )
    written = await one.copy(trigger="manual")
    [(row, _, _)] = one.inserts
    assert (written.status, written.target_memory_id, row["memory_id"]) == (
        "applied",
        copy_id,
        copy_id,
    )
    assert gone == [("served", [one.other])]


async def test_a_run_with_nobody_present_judges_every_copy(
    one: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A requested run writes on the owner's standing and a scheduled run has no caller:
    each judges the destination by every copy. Over an undecided copy of the source's text
    that its service account is not served, a requested run writes nothing; over one of an
    earlier text it proposes the source under a new id, never that copy's. A scheduled run
    hides no row from anyone, and its proposal keeps the copy's id. Fails when a requested
    run writes over a copy of the text it would write, so that every requested run writes
    again over the copies its account does not read, or names the hidden copy's id for its
    proposal, or when a scheduled run's proposal takes a new id."""
    from server.core import label_scope

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    robot = principal("admin", subject="sa:scheduler", namespaces=BOTH)
    one.head = _held(status="proposed", reach_removed=[_UNHELD])
    pending = await one.copy(trigger="request", caller=robot)
    assert (pending, one.inserts) == (Outcome("noop", "pending", mid("the-copy")), [])
    one.head = _held(status="proposed", content_sha256=H2, reach_removed=[_UNHELD])
    requested = await one.copy(trigger="request", caller=robot)
    scheduled = await one.copy(trigger="schedule", caller=None)
    (first, _, _), (second, _, _) = one.inserts
    assert requested.target_memory_id == first["memory_id"] != mid("the-copy")
    assert scheduled.target_memory_id == second["memory_id"] == mid("the-copy")


def _not_a_copy(**over: Any) -> Any:
    """Another memory the destination holds at the copy's identity and the source's key,
    whose lineage names no source."""
    fields: dict[str, Any] = {
        "memory_id": mid("another-memory"),
        "cross_promoted_from_memory_id": "",
        "cross_promoted_from_namespace": "",
    }
    return _held(**{**fields, **over})


@pytest.mark.parametrize(
    "hold",
    [{}, {"pinned": True}, {"lock_mode": "read_only"}, {"status": "proposed"}],
    ids=["active", "pinned", "locked", "undecided"],
)
async def test_another_memory_the_owner_is_not_served_under_the_other_name_stays_beside(
    one: Any, monkeypatch: pytest.MonkeyPatch, hold: dict[str, Any]
) -> None:
    """The destination's shadow holds another memory at the copy's identity and the
    source's key, under label set 8, which the owner does not read, and the proposal lands
    in the destination itself. The owner's run writes it as with nothing there: `applied`,
    the same row and audit row, and the other memory stays live beside it, superseded by
    nothing, whatever lock or pin it holds. Fails when a memory the owner cannot read
    refuses the proposal, as a collision or as held, or is superseded by it."""
    from server.core import label_scope

    gone: list[Any] = []

    async def supersede(rows: list[Any], op: str) -> None:
        gone.extend(rows)

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    monkeypatch.setattr(labels, "supersede_other_name", supersede)
    monkeypatch.setattr(labels, "supersede_unserved", supersede)

    async def call(other: Any) -> tuple[Any, ...]:
        one.other, one.inserts, one.audits = other, [], []
        out = await one.copy(trigger="manual")
        written = [
            ({k: v for k, v in row.items() if k not in ("memory_id", "version")}, head)
            for row, head, _ in one.inserts
        ]
        subjects = [
            {k: v for k, v in audit["subject"].items() if k != "to_memory_id"}
            for audit in one.audits
        ]
        named = [row["memory_id"] for row, _, _ in one.inserts] == [out.target_memory_id]
        made = (one.proposed.decided_by, one.proposed.everyone)
        return out.status, out.reason, named, made, written, subjects

    hidden = _not_a_copy(namespace=shadow_of(TEAM), label_set_id=8, input_namespaces=["r2#0"])
    beside = await call(hidden.model_copy(update=hold))
    assert beside == await call(None)
    assert (beside[:3], len(beside[4]), gone) == (("applied", "", True), 1, [])


@pytest.mark.parametrize(
    "trigger", ["manual", "request", "schedule"], ids=["owner", "requested", "scheduled"]
)
async def test_another_memory_where_the_proposal_lands_is_never_written_over(
    one: Any, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """The destination holds another memory at the copy's identity and the source's key,
    under the name the proposal lands in. A run replaces only the source's copy, so it
    refuses the proposal as a collision and writes nothing, whether its caller is served
    that memory or it carries a removal the caller does not hold: the answer and the row
    that decided it are the ones a run gives beside a memory written there since its
    evaluation. Fails when a run writes over a memory that is not the source's copy because
    its caller cannot read it."""
    from server.core import label_scope

    monkeypatch.setattr(label_scope, "_loader", _hides_r9)
    caller = None if trigger == "schedule" else ALICE

    async def call(**over: Any) -> tuple[Any, ...]:
        one.head = _not_a_copy(**over)
        out = await one.copy(trigger=trigger, caller=caller)
        return out, one.proposed.decided_by, one.inserts, one.audits

    assert await call(reach_removed=[_UNHELD]) == await call()
    assert await call() == (Outcome("refused", "collision", ""), None, [], [])


# ---------------------------------------------------------------- the copies statement


def _unlabelled(namespace: str) -> dict[str, Any]:
    """The label columns of a row stored under `namespace` with no label: what
    `stopped_labels` holds of it."""
    return {"namespace": namespace, "label_set_id": 0, "input_namespaces": [], "reach_removed": []}


@needs_clickhouse
async def test_the_copies_read_counts_this_rules_copies_alone() -> None:
    """One row for each thing the statement tells apart: only a live row at the copy
    identity whose trace names this rule, a set-aside's prefix aside, and whose lineage
    names the source counts."""
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, value, version, status, "
        "memory_id, source_trace, cross_promoted_from_memory_id, "
        "cross_promoted_from_namespace, tombstoned_at"
    )

    def row(key: str, status: str = "active", **over: Any) -> str:
        f = {"agent": "-", "trace": "copy_rule:runbooks@3", "source": SOURCE, "gone": "NULL"}
        f.update(over)
        return (
            f"('{ORG}', '{TEAM}', '{f['agent']}', '-', '-', '{key}', '\"v\"', 1, '{status}', "
            f"'{mid('copy/' + key)}', '{f['trace']}', '{mid(key)}', '{f['source']}', "
            f"{f['gone']})"
        )

    rows = [
        row("a/pending", "proposed"),
        row("b/pending-older-revision", "proposed", trace="copy_rule:runbooks@1"),
        row("c/accepted-and-selected"),
        row("d/accepted-and-stopped"),
        row("d/set-aside-since", trace=set_aside_trace("copy_rule:runbooks@3")),
        row("e/also-stopped", "superseded"),
        row("f/rejected", "rejected"),
        row("g/deleted", gone="'2029-01-01 00:00:00'"),
        row("h/another-rule", "proposed", trace="copy_rule:runbooks-2@1"),
        row("i/by-hand", trace=""),
        row("j/forged-trace-without-lineage", source=""),
        row("k/another-source", source="bob-notes"),
        row("l/another-identity", "proposed", agent="planner"),
    ]
    setup = (ddl("memory"), f"INSERT INTO loom.memory ({columns}) VALUES " + ", ".join(rows))
    selected = [mid("c/accepted-and-selected")]

    async def read(listed: int) -> Any:
        return await copy_rules.repo.copies(
            ORG, TEAM, "runbooks", SOURCE, selected, listed=listed, ch=LocalCH(*setup)
        )

    assert await read(100) == {
        "pending": 2,
        "shared": 2,
        "shared_ids": {mid("copy/a/pending"), mid("copy/b/pending-older-revision")},
        "labelled": {},
        "stopped": 3,
        "stopped_rows": [
            (key, mid("copy/" + key), mid(key))
            for key in ("d/accepted-and-stopped", "d/set-aside-since", "e/also-stopped")
        ],
        "stopped_labels": [_unlabelled(TEAM)],
    }
    # The list is cut, the count is not.
    cut = await read(1)
    assert (cut["stopped"], [r[0] for r in cut["stopped_rows"]]) == (3, ["d/accepted-and-stopped"])


@needs_clickhouse
async def test_the_copies_read_serves_only_the_copies_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller reads label set 7 of the destination's shadow and not set 8. Each label's
    bound counts the rule's undecided copies of that label, whatever the caller reads; the
    counts and rows served are of the copies the caller reads alone. Fails when a copy of
    set 8 is counted in `pending` or `stopped`, or listed, or when a label's bound leaves
    it out."""
    from server.core import label_scope

    shadow = shadow_of(TEAM)
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, value, version, status, "
        "memory_id, source_trace, cross_promoted_from_memory_id, "
        "cross_promoted_from_namespace, label_set_id"
    )

    def row(key: str, status: str, namespace: str = TEAM, label_set_id: int = 0) -> str:
        return (
            f"('{ORG}', '{namespace}', '-', '-', '-', '{key}', '\"v\"', 1, '{status}', "
            f"'{mid('copy/' + key)}', 'copy_rule:runbooks@3', '{mid(key)}', '{SOURCE}', "
            f"{label_set_id})"
        )

    rows = [
        row("a/pending", "proposed"),
        row("b/pending-served", "proposed", shadow, 7),
        row("c/pending-hidden", "proposed", shadow, 8),
        row("d/stopped-served", "active", shadow, 7),
        row("e/stopped-hidden", "active", shadow, 8),
    ]
    setup = (ddl("memory"), f"INSERT INTO loom.memory ({columns}) VALUES " + ", ".join(rows))

    async def load(_org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    got = await copy_rules.repo.copies(
        ORG, TEAM, "runbooks", SOURCE, [], listed=100, ch=LocalCH(*setup)
    )
    assert got == {
        "pending": 2,
        "shared": 1,
        "shared_ids": {mid("copy/a/pending")},
        "labelled": {(shadow, 7, (), ()): 1, (shadow, 8, (), ()): 1},
        "stopped": 1,
        "stopped_rows": [
            ("d/stopped-served", mid("copy/d/stopped-served"), mid("d/stopped-served"))
        ],
        "stopped_labels": [{**_unlabelled(shadow), "label_set_id": 7}],
    }


@needs_clickhouse
async def test_a_scheduled_runs_copies_read_counts_the_proposals_every_reader_reads() -> None:
    """A scheduled run has no caller: with no loader the scope of the destination is its
    own name, labelled rows of it included, and none of its shadow. Each label's bound
    still counts its undecided copies under both names; the bound the run writes up to and
    the count the run record keeps leave out the destination's rows that carry a label set
    or a removal entry. Fails when the shadow's copies are left out of their label's bound,
    or when the shared count holds a row some reader of the destination does not read."""
    shadow = shadow_of(TEAM)
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, value, version, status, "
        "memory_id, source_trace, cross_promoted_from_memory_id, "
        "cross_promoted_from_namespace, label_set_id, reach_removed"
    )

    def row(key: str, status: str, namespace: str = TEAM, label: int = 0, removed: str = "") -> str:
        return (
            f"('{ORG}', '{namespace}', '-', '-', '-', '{key}', '\"v\"', 1, '{status}', "
            f"'{mid('copy/' + key)}', 'copy_rule:runbooks@3', '{mid(key)}', '{SOURCE}', "
            f"{label}, [{removed}])"
        )

    rows = [
        row("a/pending-shared", "proposed"),
        row("b/pending-labelled", "proposed", label=7),
        row("c/pending-removed", "proposed", removed="'r9#0:default_label'"),
        row("d/pending-in-the-shadow", "proposed", shadow, 7),
        row("e/stopped", "active"),
        row("f/stopped-in-the-shadow", "active", shadow, 7),
    ]
    setup = (ddl("memory"), f"INSERT INTO loom.memory ({columns}) VALUES " + ", ".join(rows))
    got = await copy_rules.repo.copies(
        ORG, TEAM, "runbooks", SOURCE, [], listed=100, ch=LocalCH(*setup)
    )
    assert got == {
        "pending": 3,
        "shared": 1,
        "shared_ids": {mid("copy/a/pending-shared")},
        "labelled": {
            (TEAM, 7, (), ()): 1,
            (TEAM, 0, (), ("r9#0:default_label",)): 1,
            (shadow, 7, (), ()): 1,
        },
        "stopped": 1,
        "stopped_rows": [("e/stopped", mid("copy/e/stopped"), mid("e/stopped"))],
        "stopped_labels": [_unlabelled(TEAM)],
    }


async def test_the_bound_counts_no_proposal_some_reader_does_not_read(writes: Any) -> None:
    """The rule holds 24 undecided proposals of label set 8, which the caller does not
    read, and none that every reader reads: a preview and a run propose both new matches,
    as with none of the 24 there, and neither the answer nor the run row counts them.
    Fails when a labelled proposal takes a place under the bound of the proposals every
    reader reads, or when `pending` counts one."""
    writes.read = [_memory("a"), _memory("b")]
    writes.copies.update(labelled={(shadow_of(TEAM), 8, ("r2#0",), ()): MAX_PENDING - 1})
    seen = await run(ALICE)
    assert (seen.would_apply, seen.noop, seen.pending, seen.reasons) == (2, 0, 0, {})
    out = await real()
    assert [key for key, _, _ in writes.written] == ["a", "b"]
    assert (out.applied, out.pending) == (2, 0)
    (row,) = writes.run_rows
    # After the run: the proposals every reader reads, none, and the two it wrote.
    assert (row["outcome"], row["pending"]) == ("ran", 2)


# The label of a copy stored in the destination's shadow under label set 8.
SET_8 = {"namespace": shadow_of(TEAM), "input_namespaces": ["r2#0"], "label_set_id": 8}


def _held_copy(key: str, **over: Any) -> dict[str, Any]:
    """The destination's removed copy of the source memory at `key`, of a text the source
    no longer holds, stored under the destination's own name with no label, as
    `rows_at_keys` answers it for a caller who reads it."""
    return {
        "memory_id": f"hidden-{key}",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "status": "active",
        "duplicate_of": None,
        "tombstoned_at": NOW,
        "redacted_at": None,
        "content_sha256": H1,
        "cross_promoted_from_memory_id": mid(key),
        "cross_promoted_from_namespace": SOURCE,
        "namespace": TEAM,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [],
        "served": True,
        **over,
    }


def _hidden_copy(key: str, **over: Any) -> dict[str, Any]:
    """`_held_copy` stored under label set 8 (`SET_8`), which the caller does not read."""
    return _held_copy(key, **{**SET_8, "served": False, **over})


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "run"])
async def test_a_copy_the_caller_is_not_served_is_no_copy_for_its_call(
    writes: Any, dry_run: bool
) -> None:
    """Five sources over their earlier copies, which the caller does not read: undecided,
    rejected, removed and accepted copies of the source's text, and an undecided copy of an
    earlier text. The preview and the owner's run answer, count and audit each as a source
    with no copy at its key: `would_apply`, or `applied` with the id its write names, and
    the run writes all five. Fails when a hidden copy decides an outcome, is counted or is
    named."""
    states: dict[str, dict[str, Any]] = {
        "a": {"status": "proposed", "tombstoned_at": None},
        "b": {"status": "rejected", "tombstoned_at": None},
        "c": {},
        "d": {"tombstoned_at": None},
        "e": {"status": "proposed", "tombstoned_at": None, "content_sha256": H2},
    }
    writes.read = [_memory(key) for key in states]
    # Each label's bound counts its undecided copies, whoever asks.
    writes.copies.update(labelled={(shadow_of(TEAM), 8, ("r2#0",), ()): 2})
    asked = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=dry_run)

    async def call() -> tuple[dict[str, Any], dict[str, Any], list[Any]]:
        writes.written.clear()
        out = await run(ALICE, dry_run=dry_run, revision=3)
        subject = copy_rules.run_audit_subject(asked, out.model_dump(mode="json"))
        return out.model_dump(), subject, list(writes.written)

    writes.held = [_hidden_copy(key, **over) for key, over in states.items()]
    hidden = await call()
    writes.held = []
    assert hidden == await call()
    answer, subject, written = hidden
    status, ids = (
        ("would_apply", {}) if dry_run else ("applied", {k: f"copy-of-{k}" for k in states})
    )
    assert [
        (r["memory_key"], r["status"], r["reason"], r["target_memory_id"]) for r in answer["rows"]
    ] == [(key, status, "", ids.get(key, "")) for key in states]
    assert [key for key, _, _ in written] == ([] if dry_run else list(states))
    assert audit_label.FIELD not in subject


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "run"])
async def test_a_preview_and_a_run_hold_a_redacted_copy_that_was_rejected_or_waits(
    writes: Any, dry_run: bool
) -> None:
    """`a`'s rejected copy and `b`'s undecided one are shells an `anonymize` expiry left,
    so each holds the marker's hash, not its source's. Fails when the preview counts
    either as a new match, which would take a place of the rule's bound in every run, or
    the run writes one."""
    writes.read = [_memory("a"), _memory("b")]
    redacted = {"tombstoned_at": None, "content_sha256": ANONYMIZED_SHA, "redacted_at": NOW}
    writes.held = [
        _held_copy("a", memory_id="copy-of-a", status="rejected", **redacted),
        _held_copy("b", memory_id="copy-of-b", status="proposed", **redacted),
    ]
    out = await run(ALICE, dry_run=dry_run, revision=3)
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("a", "refused", "rejected", "copy-of-a"),
        ("b", "noop", "pending", "copy-of-b"),
    ]
    assert (out.would_apply, out.applied, out.reasons) == (0, 0, {"rejected": 1, "pending": 1})
    assert writes.written == []


def _another_memory(key: str, **over: Any) -> dict[str, Any]:
    """A live row of the destination at `key` that is no copy of a source, as
    `rows_at_keys` answers it for a caller who reads it."""
    lineage = {"cross_promoted_from_memory_id": None, "cross_promoted_from_namespace": ""}
    fields = {"memory_id": f"another-{key}", "tombstoned_at": None, **lineage}
    return _held_copy(key, **{**fields, **over})


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "run"])
async def test_a_row_the_caller_is_not_served_holds_the_key_against_nothing(
    writes: Any, dry_run: bool
) -> None:
    """The caller is served none of these live rows that are not the source's copy: at `a`
    another identity's row of label set 8, at `b` a memory at the copy's identity of set 8,
    and at `c` one under the destination's own name that carries a removal the caller does
    not hold. At `d` it reads another identity's row. The preview and the owner's run
    judge, answer, count, audit and record `a`, `b` and `c` as with nothing at their keys,
    the run asking the write (a stub here) for each, and `d` as a collision either way.
    What the write does beside such a memory at the copy's identity is the `one` tests'.
    Fails when a row the caller is not served refuses a candidate as a collision."""
    writes.read = [_memory(key) for key in "abcd"]
    hidden = [
        _another_memory("a", agent="planner", served=False, **SET_8),
        _another_memory("b", served=False, **SET_8),
        _another_memory("c", served=False, reach_removed=["r9#0:default_label"]),
    ]
    served = _another_memory("d", agent="planner")
    asked = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=dry_run)

    async def call() -> tuple[Any, ...]:
        writes.written.clear()
        writes.run_rows.clear()
        out = await run(ALICE, dry_run=dry_run, revision=3)
        subject = copy_rules.run_audit_subject(asked, out.model_dump(mode="json"))
        return out.model_dump(), subject, list(writes.written), list(writes.run_rows)

    writes.held = [*hidden, served]
    beside = await call()
    writes.held = [served]
    assert beside == await call()
    answer, subject, written, _ = beside
    status, ids = (
        ("would_apply", {}) if dry_run else ("applied", {k: f"copy-of-{k}" for k in "abc"})
    )
    assert [
        (r["memory_key"], r["status"], r["reason"], r["target_memory_id"]) for r in answer["rows"]
    ] == [(key, status, "", ids.get(key, "")) for key in "abc"] + [
        ("d", "refused", "collision", "")
    ]
    assert [key for key, _, _ in written] == ([] if dry_run else list("abc"))
    assert audit_label.FIELD not in subject


async def test_a_rerun_beside_the_proposals_a_run_wrote_writes_nothing(writes: Any) -> None:
    """The owner's run proposed `a` and `b` beside their earlier copies, which it is not
    served: `a`'s accepted copy stays live under the other name, and `b`'s removed one
    stays removed. The next run reads its own proposals and finds them undecided: it writes
    nothing and names them. Fails when a copy the caller is not served answers for a
    source beside the proposal the caller reads, or a run proposes a source again beside
    its own proposal, so that each run adds one."""
    writes.read = [_memory("a"), _memory("b")]
    mine = {"status": "proposed", "tombstoned_at": None}
    writes.held = [
        _hidden_copy("a", tombstoned_at=None),
        _held_copy("a", memory_id="copy-of-a", **mine),
        _hidden_copy("b"),
        _held_copy("b", memory_id="copy-of-b", **mine),
    ]
    writes.copies.update(pending=2, shared=2)
    out = await real()
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("a", "noop", "pending", "copy-of-a"),
        ("b", "noop", "pending", "copy-of-b"),
    ]
    assert (out.reasons, writes.written) == ({"pending": 2}, [])


async def test_beside_a_hidden_copy_only_what_the_copy_decides_answers_as_a_collision(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five sources were edited over removed copies the caller does not read. The write of
    `a` finds its source changed, `b`'s copy cannot be stored under its label and `c` is
    blacklisted: each would be refused the same with no copy at the key, and keeps its
    reason with no id. `d`'s write finds a copy that holds the text by now and that the
    caller is not known to read, and `e`'s hidden copy is locked: those copies decided the
    outcome, which answers as a collision. The audit row keeps the answer and carries no
    copy's label. Fails when a refusal of the source, the caller's labels or the
    destination answers as a collision, when an outcome a hidden copy decided keeps its
    reason, or when a row or the audit row names a hidden copy."""
    keys = ("a", "b", "c", "d", "e", "f")
    writes.read = [_memory(key, content_sha256=H2) for key in keys]
    # Each copy is of a label set of its own; `f`'s key holds another identity's row too.
    held = {key: _hidden_copy(key, label_set_id=n) for n, key in enumerate(keys, start=1)}
    writes.held = [*held.values(), _held_copy("f", agent="planner", tombstoned_at=None)]
    raises = {
        "b": ValidationError("the label is too wide", reason="label_too_wide"),
        "c": HTTPException(422, detail={"code": "BLACKLISTED", "message": "m"}),
    }

    async def copy_one(row: Any, **_: Any) -> Proposed:
        if row.memory_key in raises:
            raise raises[row.memory_key]
        if row.memory_key == "a":
            return Proposed(Outcome("refused", "changed", ""))
        if row.memory_key == "e":
            # The copy the write would replace is locked.
            return Proposed(Outcome("refused", "held", "hidden-e"), held["e"])
        # The write judged the key again beside a copy that holds the text by now.
        return Proposed(Outcome("noop", "diverged", "hidden-d"), held["d"])

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    out = await real()
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("a", "refused", "changed", ""),
        ("b", "refused", "label_too_wide", ""),
        ("c", "refused", "blacklisted", ""),
        ("d", "refused", "collision", ""),
        ("e", "refused", "collision", ""),
        ("f", "refused", "collision", ""),
    ]
    assert out.reasons == {"changed": 1, "label_too_wide": 1, "blacklisted": 1, "collision": 3}
    for key in keys:
        assert f"hidden-{key}" not in out.model_dump_json()
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert (subject["reasons"], audit_label.FIELD in subject) == (out.reasons, False)


async def test_a_callers_audit_row_is_the_same_whatever_copy_it_does_not_read_is_there(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller reads label set 7. `b`'s undecided copy, of set 8, is no copy for the
    caller's run, which writes `a` and `b` as with no copy at `b`'s key: the two audit rows
    are the same, neither names the copy or carries its label, and `audit.list`, which
    leaves rows out as `audit_pages.served` does, serves each to every reader. A copy of
    set 7 the caller reads decides its candidate and rides the row with its label, for the
    destination's other readers. A run beside no labelled copy carries no label and is
    served to every reader. Fails when a caller's row differs for a copy it does not read,
    is withheld from its caller, or leaves out the label of a copy it reads."""
    from server.core import label_scope
    from server.insights.app import audit_pages
    from server.insights.store.audit import AuditRow

    asked = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)

    async def logged() -> AuditRow:
        out = await real()
        subject = copy_rules.run_audit_subject(asked, out.model_dump(mode="json"))
        return AuditRow(
            ts=NOW,
            event_type="memory.copy_rule.run",
            org=ORG,
            namespace=TEAM,
            actor="human:alice",
            subject=json.dumps(audit_label.stored_subject(ORG, TEAM, subject)),
            request_id="run",
        )

    async def served(row: AuditRow, *sets: int) -> bool:
        async def load(_org: str, targets: Any) -> label_scope.LabelScope:
            return label_scope.LabelScope(targets=targets, shadows={shadow_of(TEAM): sets})

        monkeypatch.setattr(label_scope, "_loader", load if sets else None)
        return await audit_pages.served(ORG, [row]) == [row]

    writes.read = [_memory("a"), _memory("b")]
    writes.held = [_hidden_copy("b", status="proposed", tombstoned_at=None, content_sha256=H1)]
    beside = await logged()
    writes.held = []
    alone = await logged()
    stored = json.loads(beside.subject)
    assert (stored["reasons"], stored["applied"], audit_label.FIELD in stored) == ({}, 2, False)
    assert beside.subject == alone.subject
    assert [await served(beside, *sets) for sets in ((7,), (8,), ())] == [True, True, True]
    writes.read = [_memory("b")]
    writes.held = [
        _held_copy(
            "b", status="proposed", tombstoned_at=None, namespace=shadow_of(TEAM), label_set_id=7
        )
    ]
    read = await logged()
    assert json.loads(read.subject)["reasons"] == {"pending": 1}
    assert [await served(read, *sets) for sets in ((7,), (8,))] == [True, False]
    # A proposal written over a removed copy of set 8 tells nothing of that copy, nor
    # does a run beside no copy: neither row carries a label.
    writes.read = [_memory("c"), _memory("g", content_sha256=H2)]
    writes.held = [_hidden_copy("g")]
    over = await logged()
    assert (json.loads(over.subject)["applied"], audit_label.FIELD in over.subject) == (2, False)
    assert [await served(over, *sets) for sets in ((8,), (7,), ())] == [True, True, True]


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "run"])
async def test_a_callers_audit_row_counts_the_undecided_proposals_every_reader_reads(
    writes: Any, dry_run: bool
) -> None:
    """Of the rule's three undecided proposals the caller reads two, one of them of a
    label set, and every reader of the destination reads one: the answer counts two, and
    the audit row one, since it carries no label of the other. Fails when a caller's row
    counts a labelled proposal it carries no label of."""
    writes.read = [_memory("a")]
    shadow = shadow_of(TEAM)
    writes.copies.update(
        pending=2, shared=1, labelled={(shadow, 7, (), ()): 1, (shadow, 8, (), ()): 1}
    )
    out = await run(ALICE, dry_run=dry_run, revision=3)
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=dry_run),
        out.model_dump(mode="json"),
    )
    assert (out.pending, subject["pending"], audit_label.FIELD in subject) == (2, 1, False)


@pytest.mark.parametrize("counted", [False, True], ids=["alone", "beside_a_counted_copy"])
async def test_a_runs_audit_row_carries_the_label_of_a_proposal_it_wrote(
    writes: Any, monkeypatch: pytest.MonkeyPatch, counted: bool
) -> None:
    """The run writes `a`'s copy under label set 8, and the write notes it for the
    request's audit rows, as `build_memory_version_row` does. The run's row names that
    copy in `applied_rows` and carries its label: alone, through the request's notes
    (`audit_label.stored_subject`), and beside the label of a counted copy of set 7 the
    caller reads, through `_labelled_subject`. Fails when a run's row names a labelled
    proposal it wrote without its label."""
    from server.core import request_work

    request_work.begin()
    copy = {"org": ORG, "memory_id": "copy-of-a", "memory_key": "a", "content_sha256": H1}

    async def labelled_write(row: Any, **_: Any) -> Proposed:
        audit_label.note({**copy, **SET_8, "reach_removed": []})
        return Proposed(Outcome("applied", "", "copy-of-a"))

    monkeypatch.setattr(copy_rules, "copy_one", labelled_write)
    writes.read = [_memory("a"), *([_memory("b")] if counted else [])]
    set_7 = {"namespace": shadow_of(TEAM), "label_set_id": 7}
    writes.held = (
        [_held_copy("b", status="proposed", tombstoned_at=None, **set_7)] if counted else []
    )
    out = await real()
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert [row["target_memory_id"] for row in subject["applied_rows"]] == ["copy-of-a"]
    stored = audit_label.stored_subject(ORG, TEAM, subject)
    read = [{**set_7, "input_namespaces": [], "reach_removed": []}] if counted else []
    assert stored[audit_label.FIELD] == [*read, {**SET_8, "reach_removed": []}]


async def test_a_runs_audit_row_carries_the_label_of_a_stopped_copy_it_counts(
    writes: Any,
) -> None:
    """The rule's accepted copy of `z/old`, stored under label set 8, which the caller
    reads, stopped matching: the run's audit row counts it and carries its label. Fails
    when the row counts a labelled stopped copy without its label."""
    writes.read = [_memory("a")]
    label = {**SET_8, "reach_removed": []}
    writes.copies.update(
        stopped=1, stopped_rows=[("z/old", "copy-of-z", mid("z/old"))], stopped_labels=[label]
    )
    out = await real()
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert (subject["reasons"], subject["row_labels"]) == ({"stopped_matching": 1}, [label])


@pytest.mark.parametrize(("status", "reason"), [("noop", "pending"), ("refused", "held")])
async def test_a_copy_written_beside_a_run_is_not_named_to_its_caller(
    writes: Any, monkeypatch: pytest.MonkeyPatch, status: str, reason: str
) -> None:
    """The destination held no copy of `a` when the run evaluated it, and one of label set
    8 was written before the run's write, which judges the key again and finds it
    undecided, or finds it locked. The caller is not known to read that copy: the answer
    and the audit row say `collision` with no id, and the row carries no label of it.
    Fails when the answer or the row names a copy the evaluation did not read or tells its
    state."""
    writes.read = [_memory("a")]

    since = _hidden_copy("a", memory_id="copy-written-since", status="proposed", tombstoned_at=None)
    since.pop("served")

    async def beside(row: Any, **_: Any) -> Proposed:
        return Proposed(Outcome(status, reason, "copy-written-since"), since)

    monkeypatch.setattr(copy_rules, "copy_one", beside)
    out = await real()
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == [
        ("a", "refused", "collision", "")
    ]
    assert "copy-written-since" not in out.model_dump_json()
    subject = copy_rules.run_audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False),
        out.model_dump(mode="json"),
    )
    assert (subject["reasons"], audit_label.FIELD in subject) == ({"collision": 1}, False)


async def test_a_proposal_written_over_one_every_reader_reads_is_recorded_once(
    writes: Any,
) -> None:
    """The source at `a` was edited while its undecided copy, which every reader reads,
    waited: the run writes that copy again under its id, and `b`'s new one beside it. The
    run record counts the undecided proposals every reader reads and the ones the run
    wrote, the copy of `a` once. Fails when that proposal is counted as found and again as
    written."""
    writes.read = [_memory("a", content_sha256=H2), _memory("b")]
    writes.held = [
        _held_copy("a", memory_id="copy-of-a", status="proposed", tombstoned_at=None),
    ]
    writes.copies.update(pending=1, shared=1, shared_ids=frozenset({"copy-of-a"}))
    out = await real()
    assert [(r.memory_key, r.status, r.target_memory_id) for r in out.rows] == [
        ("a", "applied", "copy-of-a"),
        ("b", "applied", "copy-of-b"),
    ]
    (row,) = writes.run_rows
    assert (row["applied"], row["pending"]) == (2, 2)


async def test_the_local_single_user_runs_its_rules(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one user of a single-user server only this machine reaches cannot
    run the rule it owns, or runs another owner's; or when any other server runs one for
    a call without a token."""
    writes.read = [_memory("a")]
    for posture in NOT_LOCAL.values():
        serve(monkeypatch, **posture)
        writes.rules["runbooks"] = _rule(enabled=True, owner="you")
        with pytest.raises(AuthInsufficientError, match="a person runs a copy rule"):
            await real(None)
    serve(monkeypatch)
    writes.rules["runbooks"] = _rule(enabled=True)
    with pytest.raises(AuthInsufficientError, match="only its owner runs a copy rule"):
        await real(None)
    assert (writes.asked, writes.calls, writes.written) == ([], [], [])
    writes.rules["runbooks"] = _rule(enabled=True, owner="you")
    with from_peer():
        out = await real(None)
    assert (out.applied, writes.written) == (1, [("a", TEAM, "copy_rule:runbooks@3")])
    # The proposal row and its audit row name the user who ran it: the row as the actor,
    # the audit row as the subject, as for a signed-in owner's run.
    assert [(n["actor"], n["audit_actor"]) for n in writes.named] == [("human:you", "you")]


@pytest.mark.parametrize("peer", NOT_THE_USER.values())
async def test_a_run_the_single_user_s_agent_starts_names_no_person(
    writes: Any, monkeypatch: pytest.MonkeyPatch, peer: str
) -> None:
    """Fails when a run of the single user's rule started over MCP or from another host
    stores its proposals under no actor (or the person `human:you`) while the audit row
    names `you`: the agent ran it, and both rows say so."""
    writes.read = [_memory("a")]
    serve(monkeypatch)
    writes.rules["runbooks"] = _rule(enabled=True, owner="you")
    with from_peer(peer):
        out = await real(None)
    assert out.applied == 1
    assert [(n["actor"], n["audit_actor"]) for n in writes.named] == [("process:you", "you")]
