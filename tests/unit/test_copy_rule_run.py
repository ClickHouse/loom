"""`memory.copy_rule.run` with `dry_run: false`: the gates that admit a run, the bound
on a rule's undecided proposals, how one row's refusal is reported, and the trace only a
run writes.

The reads are the stubs of `test_copy_rule_preview.py`, and the write of one proposal
(`copy_ops.copy_one`) is a stub that records its call, so each test names the rows a run
may write and fails when another is written.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LabelTooWideError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import copy_rules, labels
from server.memory.app.copy_ops import copied_memory_row
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.copy_rules import MAX_CANDIDATES, MAX_PENDING
from server.memory.domain.delete_marks import caller_trace, copy_rule_trace, set_aside_trace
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

    async def copy_one(row: Any, **named: Any) -> Outcome:
        stubbed.written.append((row.memory_key, named["namespace"], named["origin"]))
        stubbed.named.append({k: named[k] for k in ("scope", "actor", "audit_actor", "trigger")})
        if row.memory_key in stubbed.raises:
            raise stubbed.raises[row.memory_key]
        return stubbed.returns.get(
            row.memory_key, Outcome("applied", "", f"copy-of-{row.memory_key}")
        )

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
    writes.copies["pending"] = 1
    await run(ALICE)
    assert writes.run_rows == []
    await real()
    (row,) = writes.run_rows
    assert {k: row[k] for k in ("rule_id", "revision", "trigger", "started_at")} == {
        "rule_id": "runbooks",
        "revision": 3,
        "trigger": "manual",
        "started_at": NOW,
    }
    # After the run: the proposals it found undecided and the ones it wrote.
    assert (row["outcome"], row["reason"], row["applied"], row["failed"], row["pending"]) == (
        "ran",
        "",
        2,
        0,
        3,
    )
    # A run the rule's bound deferred whole is recorded `waiting`.
    writes.copies["pending"] = MAX_PENDING
    await real()
    assert [(r["outcome"], r["reason"], r["applied"]) for r in writes.run_rows[1:]] == [
        ("waiting", "deferred", 0)
    ]
    writes.copies["pending"] = 0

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
    writes.copies = {"pending": MAX_PENDING - 5, "stopped": 0, "stopped_rows": []}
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
    writes.copies["pending"], writes.written = MAX_PENDING, []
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
    writes.copies = {"pending": MAX_PENDING - 3, "stopped": 0, "stopped_rows": []}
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


async def test_a_place_passes_on_down_a_chain_of_refusals(writes: Any) -> None:
    """Fails when a deferred row that was handed a place and is refused in turn keeps the
    place, rather than passing it to the next deferred row; or when a refusal `copy_one`
    answers rather than raises, a source that changed or a key another row took since the
    evaluation, keeps its place."""
    keys = ["d0", "d1", "c0", "c1", "k0", "k1"]
    writes.read = [_memory(key) for key in keys]
    writes.copies = {"pending": MAX_PENDING - 1, "stopped": 0, "stopped_rows": []}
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


async def test_a_run_whose_places_all_went_to_refusals_is_recorded_ran(
    writes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run that proposed nothing because every place went to a write it
    refused is recorded `waiting`, `deferred`, which tells the owner to decide proposals
    that do not exist; its row and `reasons` say why. A rule that holds its bound is still
    `waiting`."""
    monkeypatch.setattr(copy_rules, "HANDED_ON_MAX", 0)
    writes.read = [_memory(key) for key in ("d0", "d1", "k0")]
    writes.copies = {"pending": MAX_PENDING - 2, "stopped": 0, "stopped_rows": []}
    apart = LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
    writes.raises = dict.fromkeys(["d0", "d1"], apart)
    out = await real()
    assert (out.applied, out.reasons) == (0, {"kind_row_apart": 2, "deferred": 1})
    assert copy_rules.run_outcome(out) == ("ran", "")
    assert [(r["outcome"], r["reason"], r["applied"]) for r in writes.run_rows] == [("ran", "", 0)]
    writes.copies["pending"] = MAX_PENDING
    full = await real()
    assert copy_rules.run_outcome(full) == ("waiting", "deferred")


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
    writes.copies = {"pending": 0, "stopped": 3, "stopped_rows": [gone]}
    out = await real()
    assert writes.written == [("a", TEAM, "copy_rule:runbooks@3")]
    assert (out.matched, out.applied, out.noop, out.reasons) == (1, 1, 3, {"stopped_matching": 3})
    last = out.rows[-1]
    assert (last.memory_key, last.status, last.reason) == ("z/old", "noop", "stopped_matching")
    assert (last.memory_id, last.target_memory_id) == (mid("z/old"), "copy-of-z")
    assert (last.agent, last.session_id, last.content_sha256) == ("", "", "")


async def test_the_run_row_records_each_proposal_written(writes: Any) -> None:
    from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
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
    bound and is proposed. Fails when a labelled candidate is left out of the run."""
    writes.read = [
        _memory("a1", reach_removed=["r1#0:everyone"]),
        _memory("a2", reach_removed=[f"{TEAM}#2:everyone"]),
        _memory("b1"),
    ]
    writes.copies = {"pending": MAX_PENDING - 2, "stopped": 0, "stopped_rows": []}
    seen = await run(ALICE)
    assert (seen.would_apply, seen.noop, seen.reasons) == (2, 1, {"deferred": 1})
    out = await real()
    assert [key for key, _, _ in writes.written] == ["a1", "a2"]
    assert (out.applied, out.refused) == (2, 0)
    assert ("rows_at_keys", ORG, TEAM, ["a1", "a2", "b1"]) in writes.calls


# ---------------------------------------------------------------- one proposal's write


@pytest.fixture
def one(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`copy_one` over a source and a destination head the test sets, with the insert
    and the audit row recorded instead of sent."""
    import server.memory.store as memory_repo
    from server.memory.app import copy_ops

    state = SimpleNamespace(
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
        state.inserts.append((rows[0], read[0], {k: v for k, v in named.items() if k != "ch"}))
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
        "actor": "human:alice",
        "audit_actor": "sa:scheduler",
        "trigger": "request",
        "now": NOW,
        "ch": None,
    }

    async def copy() -> Outcome:
        with acting_as(ALICE):
            return await copy_ops.copy_one(_memory("a"), **write)

    async def propose() -> Outcome:
        """The run's outcome of the row (`copy_rules._propose`), a refusal included."""
        with acting_as(ALICE):
            return await copy_rules._propose(_memory("a"), Outcome("would_apply", "", ""), **write)

    state.copy, state.propose = copy, propose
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
    fails when it is copied in place of the row the evaluation judged."""
    one.source = source
    assert await one.copy() == Outcome("refused", "changed", "")
    assert (one.inserts, one.audits, one.checked) == ([], [], [])


async def test_the_head_is_judged_again_before_the_write(one: Any) -> None:
    """A copy another run proposed since the evaluation is reported and not rewritten."""
    one.head = _held(status="proposed")
    assert await one.copy() == Outcome("noop", "pending", mid("the-copy"))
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

    monkeypatch.setattr(handlers, "tombstone_unannounced", tombstone)
    monkeypatch.setattr(labels, "record_write", record_write)
    one.label = LabelSet(("k#0",), (), "person", "person")
    one.other = _held(status="rejected", content_sha256=H2)
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, row["namespace"]) == ("applied", shadow_of(TEAM))
    assert tombstoned == [([one.other], SUPERSEDED_TRACE, "memory.copy_rule.run", True)]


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
    when anything is written, audited or entered in the label state first; or when the
    destination is read first, so the refusal could depend on what it holds."""
    state = _labels_from_source(monkeypatch)
    one.source = _memory("a", **kind)
    assert await one.propose() == Outcome("refused", "kind_row_apart", "")
    assert (one.inserts, one.audits, one.checked, one.head_reads, state["recorded"]) == ([],) * 5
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
    out = await one.copy()
    [(row, _, _)] = one.inserts
    assert (out.status, row["namespace"]) == ("applied", TEAM)
    assert (row["input_namespaces"], row["label_set_id"], row["reach_removed"]) == ([], 0, [])


async def test_a_locked_head_is_not_replaced(one: Any) -> None:
    locked = {"lock_mode": "read_only", "lock_reason": "kept as it is"}
    one.head = _held(status="rejected", content_sha256=H2, **locked)
    with pytest.raises(HTTPException) as refused:
        await one.copy()
    assert refused.value.status_code == 423
    assert one.inserts == []


# ---------------------------------------------------------------- the copies statement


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
        "stopped": 3,
        "stopped_rows": [
            (key, mid("copy/" + key), mid(key))
            for key in ("d/accepted-and-stopped", "d/set-aside-since", "e/also-stopped")
        ],
    }
    # The list is cut, the count is not.
    cut = await read(1)
    assert (cut["stopped"], [r[0] for r in cut["stopped_rows"]]) == (3, ["d/accepted-and-stopped"])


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
