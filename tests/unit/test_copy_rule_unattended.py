"""`copy_rule_unattended.run_unattended` and the run a service account asks for: when a
rule runs with nobody signed in, what each run records, and what the answer withholds
from an account that does not read the rule's source.

The rule store and the reads of an evaluation are the stubs of
`test_copy_rule_preview.py`. The run store is an in-memory table that keeps every row
inserted, the owner's standing is the answer a test sets, and the rule's claim is held
while `world.claimed`. Every "nothing is recorded" assertion follows a run that did
record, so a run store that drops every row cannot pass it.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.auth.fail_closed import answered_unverified
from server.auth.jwt import AuthorizationClaims
from server.core import audit_label, grant_cache, label_scope, naming, request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LabelTooWideError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import Primitives, Removal
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_copy_rules import MemoryCopyRuleListInput, MemoryCopyRuleRunInput
from server.memory.api.ops_copy_rules import memory_copy_rule_run as op
from server.memory.app import copy_ops, copy_rule_standing, copy_rule_unattended, copy_rules
from server.memory.app.copy_rule_standing import OwnerStanding, Standing
from server.memory.app.copy_rule_unattended import run_unattended
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.copy_rules import (
    MAX_CANDIDATES,
    MAX_PENDING,
    RUN_SUBJECT_KEPT,
    RUN_SUBJECT_WITHHELD,
    scoped_run_subject,
)
from server.memory.domain.labels import LabelSet
from server.memory.store.copy_rules import candidates as read_candidates
from server.settings import settings
from tests.unit.clickhouse_local import LocalCH
from tests.unit.principals import ORG, acting_as, principal
from tests.unit.test_copy_rule_preview import (
    H1,
    H2,
    NOW,
    SOURCE,
    TEAM,
    _labelled,
    _memory,
    _rule,
    _setup,
    _source,
    mid,
    needs_clickhouse,
    run,
)
from tests.unit.test_copy_rule_preview import preview as preview
from tests.unit.test_copy_rule_preview import stubbed as stubbed

# The owner's consent, a day before the fixed clock: the rule is due.
CONSENT = NOW - timedelta(days=1)
# A service account that writes the destination and does not read the source, and one
# that reads the source too.
SCHEDULER = principal("writer", subject="sa:scheduler", namespaces=(TEAM,))
READER = principal("writer", subject="sa:reader", namespaces=(TEAM, SOURCE))
ALICE = principal("writer", subject="alice", namespaces=(TEAM, SOURCE), service_account=False)
# The label of the rule's proposals in the destination's shadow under label set 8.
LABEL_8 = (naming.shadow_of(TEAM), 8, ("r2#0",), ())


def _standing(verdict: Standing) -> OwnerStanding:
    """`verdict`, with the claims of `alice`, the rules' owner, where it is `ok`."""
    claims = AuthorizationClaims(
        subject="alice", org=ORG, namespaces=(), roles=(), is_service_account=False
    )
    return OwnerStanding(verdict, (claims,) if verdict == "ok" else ())


def _scheduled(**over: Any) -> dict[str, Any]:
    """The rule `runbooks`, enabled, with a schedule consented to at its revision."""
    fields = {
        "enabled": True,
        "schedule_hours": 24,
        "schedule_revision": 3,
        "schedule_consented_at": CONSENT,
        "created_at": CONSENT - timedelta(days=30),
    }
    return _rule(**{**fields, **over})


@pytest.fixture
def world(stubbed: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A scheduled rule that is due, an owner whose standing is `world.standing` and who
    reads every row of the source, a run store that keeps every inserted row in
    `world.runs`, and a `copy_one` that records its call and answers `applied`.
    `world.order` holds the claim and the reads of the two stores in the order they were
    made."""
    stubbed.rules["runbooks"] = _scheduled()
    stubbed.runs, stubbed.standing, stubbed.asked_standing = [], "ok", []
    stubbed.written, stubbed.named, stubbed.claimed, stubbed.order = [], [], True, []
    stubbed.insert_fails = False
    find_rule = copy_rules.repo.find

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        stubbed.order.append("rule")
        return await find_rule(org, namespace, rule_id)

    async def find_run(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        stubbed.order.append("run")
        mine = [r for r in stubbed.runs if (r["namespace"], r["rule_id"]) == (namespace, rule_id)]
        return max(mine, key=lambda r: r["version"]) if mine else None

    async def insert(row: dict[str, Any]) -> None:
        if stubbed.insert_fails:
            raise BackendUnavailableError("the run row was not stored")
        stubbed.runs.append(dict(row))

    async def next_run_version(org: str, namespace: str, rule_id: str) -> int:
        return len(stubbed.runs) + 1

    async def standing(*asked: Any) -> OwnerStanding:
        stubbed.asked_standing.append(asked)
        return _standing(stubbed.standing)

    async def owner_scope(org: str, source: str, claims: Any) -> Any:
        # The owner reads every row of the source: `labels` installs the real one.
        return label_scope.LabelScope(targets=(source,))

    @asynccontextmanager
    async def holding(name: str, **named: Any) -> Any:
        stubbed.order.append("claim")
        yield stubbed.claimed

    async def copy_one(row: Any, **named: Any) -> copy_ops.Proposed:
        stubbed.written.append(row.memory_key)
        stubbed.named.append({k: named[k] for k in ("scope", "actor", "audit_actor", "trigger")})
        return copy_ops.Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"), everyone=True)

    async def every_replica(*_: Any) -> bool:
        return True

    monkeypatch.setattr(copy_rules.repo, "find", find)
    monkeypatch.setattr(copy_rule_unattended.run_repo, "find", find_run)
    monkeypatch.setattr(copy_rule_unattended.run_repo, "insert", insert)
    monkeypatch.setattr(copy_rule_unattended.run_repo, "next_run_version", next_run_version)
    monkeypatch.setattr(copy_rule_unattended, "owner_standing", standing)
    monkeypatch.setattr(copy_rule_unattended, "owner_scope", owner_scope)
    monkeypatch.setattr(copy_rule_unattended, "get_client", lambda: stubbed.ch)
    monkeypatch.setattr(copy_rules.leases, "holding", holding)
    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr(copy_rules, "fleet_at", every_replica)
    return stubbed


async def unattended(world: Any, now: datetime = NOW, **over: Any) -> Any:
    rule = {**world.rules["runbooks"], **over}
    return await run_unattended(rule, trigger="request", requester="sa:scheduler", now=now)


def _recorded(row: dict[str, Any]) -> tuple[Any, ...]:
    return (row["outcome"], row["reason"], row["applied"], row["failed"], row["pending"])


# ---------------------------------------------------------------- the run function


async def test_the_run_function_reads_no_request_state(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run made with no token in context reads the source as the whole namespace and
    writes under the owner's name. Every read of the request's principal or scope on
    the path, the write of one proposal included, fails the test."""
    import server.memory.store as memory_repo

    def request_state(*_: Any, **__: Any) -> Any:
        raise AssertionError("the run read the request's principal or scope")

    for module in (copy_rules, copy_ops):
        for name in ("request_scope", "acting_actor"):
            monkeypatch.setattr(module, name, request_state)
    monkeypatch.setattr(copy_rules, "current_auth", request_state)
    monkeypatch.setattr(copy_rules, "person", request_state)
    # copy_ops reads the caller through `single_user.acting_subject`, which reads this.
    monkeypatch.setattr("server.auth.context.current_auth", request_state)
    inserted, audits, scopes = [], [], []

    async def get_by_key(identity: Any, key: str, **named: Any) -> Any:
        scopes.append(named["scope"])
        return _memory(key)

    async def heads(keys: list[Any], **_: Any) -> dict[Any, Any]:
        return {}

    async def insert(rows: list[Any], read: list[Any], **_: Any) -> int:
        inserted.append(rows[0])
        return 0

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def unlabelled(*_: Any, **__: Any) -> LabelSet:
        return LabelSet((), (), "person", "person")

    async def emit(**named: Any) -> str:
        audits.append(named)
        return ""

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)
    monkeypatch.setattr("server.memory.app.labels.label_for_copy", unlabelled)
    world.read = [_memory("a")]

    done = await unattended(world)

    assert (done.state, done.outcome, done.output.applied) == ("recorded", "ran", 1)
    assert world.calls[0] == ("candidates", ORG, SOURCE, MAX_CANDIDATES + 1, "namespace")
    assert scopes == [WHOLE_NAMESPACE]
    [row], [audit] = inserted, audits
    assert (row["actor"], row["status"], row["source_trace"]) == (
        "human:alice",
        "proposed",
        "copy_rule:runbooks@3",
    )
    assert (audit["actor"], audit["subject"]["trigger"]) == ("sa:scheduler", "request")
    assert (audit["subject"]["executed_as"], audit["subject"]["authorized_by"]) == (
        "copy_rule:runbooks@3",
        "alice",
    )


async def test_an_unreadable_grant_map_records_failed_not_owner_lost_access(world: Any) -> None:
    """Standing that could not be read is the server's failure, tried again in an hour.
    Recorded as `owner_lost_access` it would stop the rule until its owner acted."""
    world.read = [_memory("a")]
    world.standing = "unverified"
    done = await unattended(world)
    assert (done.state, done.outcome, done.reason) == ("recorded", "failed", "standing_unverified")
    assert [_recorded(r) for r in world.runs] == [("failed", "standing_unverified", 0, 0, 0)]
    assert (world.calls, world.written) == ([], [])
    assert world.asked_standing == [(ORG, "alice", SOURCE, TEAM, CONSENT)]


async def test_unreadable_conditions_record_refused_and_read_no_memory(world: Any) -> None:
    """Conditions a newer build saved are never run as the ones this build knows: the
    run is recorded refused before the owner's standing or a memory is read."""
    world.read = [_memory("a")]
    world.rules["runbooks"] = _scheduled(conditions='{"tags_all":["runbook"],"later":1}')
    done = await unattended(world)
    assert (done.state, done.outcome, done.reason) == (
        "recorded",
        "refused",
        "conditions_unreadable",
    )
    assert [_recorded(r) for r in world.runs] == [("refused", "conditions_unreadable", 0, 0, 0)]
    assert (world.calls, world.written, world.asked_standing) == ([], [], [])


async def test_an_unattended_run_is_started_by_a_schedule_or_a_request(world: Any) -> None:
    """The owner's own run (`manual`) is never made unattended: it takes no claim."""
    with pytest.raises(ValueError, match="an unattended run's trigger is one of"):
        await run_unattended(world.rules["runbooks"], trigger="manual", requester="alice", now=NOW)
    assert (world.order, world.runs) == ([], [])


async def test_each_state_and_outcome_records_what_it_should(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run finishes two seconds after it starts.
    monkeypatch.setattr(copy_rules, "naive_utc_now", lambda: NOW + timedelta(seconds=2))
    world.read = [_memory("a"), _memory("b")]
    # Of the rule's undecided proposals the run, which has no caller, counts four under
    # the destination's own name, and three of them every reader of it reads.
    world.copies.update(pending=4, shared=3, labelled={LABEL_8: 1})
    first = await unattended(world)
    assert (first.state, first.outcome, first.reason, first.next_due) == (
        "recorded",
        "ran",
        "",
        None,
    )
    assert (first.output.outcome, first.output.reason, first.output.source_counts) == (
        "ran",
        "",
        "served",
    )
    [row] = world.runs
    assert {k: row[k] for k in row if k not in ("applied", "failed", "pending")} == {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": "runbooks",
        "from_namespace": SOURCE,
        "revision": 3,
        "trigger": "request",
        "started_at": NOW,
        "finished_at": NOW + timedelta(seconds=2),
        "outcome": "ran",
        "reason": "",
        "version": 1,
    }
    # `pending` is the count after the run: the three every reader reads and the two it
    # wrote, the same whoever ran the rule.
    assert _recorded(row) == ("ran", "", 2, 0, 5)
    assert first.output.pending == 3

    # Inside the interval: not due, with the time, and neither a read nor a row.
    world.calls.clear()
    early = await unattended(world, now=NOW + timedelta(hours=23))
    assert (early.state, early.output, early.next_due) == (
        "not_due",
        None,
        NOW + timedelta(hours=24),
    )
    # The claim is held by another run: nothing is read at all.
    world.claimed, world.order = False, []
    busy = await unattended(world, now=NOW + timedelta(days=2))
    assert (busy.state, busy.output, world.order) == ("busy", None, ["claim"])
    world.claimed = True
    # A paused rule, a deleted one, one at a later revision than the consent and one
    # that is gone hold no live schedule.
    for gone in (
        _scheduled(enabled=False),
        _scheduled(tombstoned_at=NOW),
        _scheduled(revision=4),
        _scheduled(schedule_hours=0),
        None,
    ):
        world.rules["runbooks"] = gone
        world.order = []
        absent = await run_unattended(
            _scheduled(), trigger="request", requester="sa:scheduler", now=NOW + timedelta(days=2)
        )
        assert (absent.state, absent.output) == ("not_scheduled", None)
        # The run row is not read for a rule that cannot run.
        assert world.order == ["claim", "rule"]
    assert (len(world.runs), world.calls, world.written) == (1, [], ["a", "b"])

    # Each outcome inserts one row. A rule at its bound proposes nothing and waits.
    world.rules["runbooks"] = _scheduled()
    # The bound counts the proposals every reader reads, as the record does.
    world.copies.update(pending=MAX_PENDING, shared=MAX_PENDING, labelled={LABEL_8: 2})
    waiting = await unattended(world, now=NOW + timedelta(days=2))
    assert (waiting.outcome, waiting.reason) == ("waiting", "deferred")
    assert _recorded(world.runs[-1]) == ("waiting", "deferred", 0, 0, MAX_PENDING)
    # The bound decides alone: a full one waits with nothing new too, since whether
    # anything matched is the source's.
    world.read = []
    idle = await unattended(world, now=NOW + timedelta(days=4))
    assert _recorded(world.runs[-1]) == ("waiting", "deferred", 0, 0, MAX_PENDING)
    assert (idle.output.matched, idle.output.rows) == (0, [])
    # With room under the bound, nothing new is `ran`, with zeros, whatever a label's
    # bound holds.
    world.copies.update(shared=MAX_PENDING - 1, labelled={LABEL_8: MAX_PENDING})
    await unattended(world, now=NOW + timedelta(days=5))
    assert _recorded(world.runs[-1]) == ("ran", "", 0, 0, MAX_PENDING - 1)
    # The owner's standing: each verdict but `ok` is recorded and reads no memory.
    world.calls.clear()
    for n, verdict in enumerate(("restricted", "owner_revoked", "owner_lost_access")):
        world.standing = verdict
        refused = await unattended(world, now=NOW + timedelta(days=6 + 2 * n))
        assert (refused.outcome, refused.reason) == ("refused", verdict)
        assert _recorded(world.runs[-1]) == ("refused", verdict, 0, 0, 0)
    assert world.calls == []
    # A rule that selects more than one evaluation judges is refused, not failed.
    world.standing = "ok"
    world.read = [_memory(f"k{n:04d}") for n in range(MAX_CANDIDATES + 1)]
    wide = await unattended(world, now=NOW + timedelta(days=20))
    assert (wide.outcome, wide.reason, wide.output.truncated) == ("refused", "rule_too_wide", True)
    assert (wide.output.matched, wide.output.rows) == (0, [])
    assert len(world.runs) == 8 and world.written == ["a", "b"]


@pytest.mark.parametrize(
    "error",
    [BackendUnavailableError("the read did not answer"), ValidationError("another refusal")],
    ids=["a failed read", "a refusal that is not the rule's width"],
)
async def test_an_evaluation_that_fails_is_recorded_failed_and_due_in_an_hour(
    world: Any, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise error

    world.read = [_memory("a")]
    monkeypatch.setattr(copy_rules.repo, "copies", down)
    failed = await unattended(world)
    assert (failed.state, failed.outcome, failed.reason) == ("recorded", "failed", "error")
    assert _recorded(world.runs[-1]) == ("failed", "error", 0, 0, 0)
    assert world.written == []
    # Due again an hour after the failed run's start, whatever the interval.
    soon = await unattended(world, now=NOW + timedelta(minutes=59))
    assert (soon.state, soon.next_due) == ("not_due", NOW + timedelta(hours=1))


SERVED = '{"served_to":{"readers":2,"within_days":30},"tags_all":["runbook"]}'


def _readers(world: Any, monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    """The receipts read of a `served_to` rule answers `answer`, or raises it."""

    async def readers_by_key(org: str, namespace: str, pairs: Any, **named: Any) -> Any:
        world.calls.append(("readers_by_key", org, namespace, list(pairs), named["since"]))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(copy_rules.receipt_reads, "readers_by_key", readers_by_key)


async def test_receipts_off_records_refused_usage_unavailable(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With receipts off a `served_to` rule is recorded refused and reads nothing: a run
    recorded `ran` with zeros would look like a rule nothing matches. It is due again
    one interval later, and runs once receipts are on."""
    world.rules["runbooks"] = _scheduled(conditions=SERVED)
    world.read = [_memory("a", actor="human:alice"), _memory("b", actor="human:alice")]
    _readers(world, monkeypatch, {("a", H1): frozenset({"alice", "bob", "carol"})})
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    off = await unattended(world)
    assert (off.state, off.outcome, off.reason) == ("recorded", "refused", "usage_unavailable")
    assert _recorded(world.runs[-1]) == ("refused", "usage_unavailable", 0, 0, 0)
    assert (world.calls, world.written) == ([], [])
    early = await unattended(world, now=NOW + timedelta(hours=23))
    assert (early.state, early.next_due) == ("not_due", NOW + timedelta(hours=24))

    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    later = NOW + timedelta(days=1)
    on = await unattended(world, now=later)
    assert (on.outcome, on.reason, on.output.matched) == ("ran", "", 1)
    # `b` was served to nobody: it is not matched, listed or counted under a reason.
    assert world.written == ["a"] and on.output.reasons == {}
    assert [row.memory_key for row in on.output.rows] == ["a"]
    assert world.calls[1] == (
        "readers_by_key",
        ORG,
        SOURCE,
        [("a", H1), ("b", H1)],
        later - timedelta(days=30),
    )


async def test_a_failing_receipts_read_proposes_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview and the owner's run of a `served_to` rule answer the backend's error as
    it is when the receipts read fails, and a requested run records it. None of them
    proposes the candidate, which the same run proposes once the read answers."""
    world.rules["runbooks"] = _scheduled(conditions=SERVED)
    world.read = [_memory("a", actor="human:alice")]
    down = BackendUnavailableError("the receipts did not answer")
    _readers(world, monkeypatch, down)
    for call in ({}, {"dry_run": False, "revision": 3}):
        with pytest.raises(BackendUnavailableError) as raised:
            await run(ALICE, **call)
        assert raised.value is down
    requested = await unattended(world)
    assert (requested.outcome, requested.reason) == ("failed", "usage_unavailable")
    assert world.written == []

    _readers(world, monkeypatch, {("a", H1): frozenset({"bob", "carol"})})
    assert (await run(ALICE, dry_run=False, revision=3)).applied == 1
    assert world.written == ["a"]


async def test_a_served_to_rule_is_too_wide_by_the_count_that_takes_the_writer_in(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound of 1,000 is judged on the candidates read, whose count of readers takes
    the writer in. 1,001 memories that reach the rule's two readers only with their
    writer counted are a truncated preview that matches nothing and a run refused as
    too wide, though none of them meets the condition."""
    world.rules["runbooks"] = _scheduled(conditions=SERVED)
    world.read = [_memory(f"k{n:04d}", actor="human:alice") for n in range(MAX_CANDIDATES + 1)]
    own = {(row.memory_key, H1): frozenset({"alice", "bob"}) for row in world.read}
    _readers(world, monkeypatch, own)
    preview = await run(ALICE)
    assert (preview.truncated, preview.matched, preview.rows) == (True, 0, [])
    with pytest.raises(ValidationError) as wide:
        await run(ALICE, dry_run=False, revision=3)
    assert wide.value.extra == {"reason": "rule_too_wide"}
    requested = await unattended(world)
    assert (requested.outcome, requested.reason) == ("refused", "rule_too_wide")
    assert world.written == []
    # One memory fewer is the whole of what the candidates read selects: it runs.
    world.read = world.read[:MAX_CANDIDATES]
    whole = await run(ALICE)
    assert (whole.truncated, whole.matched) == (False, 0)


async def test_a_failed_evaluation_of_a_served_to_rule_records_failed_usage_unavailable_and_another_rules_records_error(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipts read that fails proposes nothing and is recorded under its own code,
    due again in an hour. The same failure of a rule without the condition stays
    `error`: the code says recorded reads were involved only when they were."""
    world.read = [_memory("a")]
    _readers(world, monkeypatch, BackendUnavailableError("the receipts did not answer"))
    world.rules["runbooks"] = _scheduled(conditions=SERVED)
    failed = await unattended(world)
    assert (failed.outcome, failed.reason) == ("failed", "usage_unavailable")
    assert _recorded(world.runs[-1]) == ("failed", "usage_unavailable", 0, 0, 0)
    assert world.written == []
    soon = await unattended(world, now=NOW + timedelta(minutes=59))
    assert (soon.state, soon.next_due) == ("not_due", NOW + timedelta(hours=1))

    async def down(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("the read did not answer")

    world.rules["runbooks"] = _scheduled()
    monkeypatch.setattr(copy_rules.repo, "candidates", down)
    other = await unattended(world, now=NOW + timedelta(hours=2))
    assert (other.outcome, other.reason) == ("failed", "error")
    assert world.written == []


async def test_a_rule_passed_stale_is_read_again_under_the_claim(world: Any) -> None:
    """The caller's copy of the rule only names it. The rule that runs is the one
    stored when the claim is held: a copy that still shows a live schedule runs
    nothing once the owner paused the rule, and a rule revised and consented to again
    runs at its stored revision."""
    world.read = [_memory("a")]
    stale = _scheduled()
    world.rules["runbooks"] = _scheduled(revision=4, schedule_revision=4)
    done = await run_unattended(stale, trigger="request", requester="sa:scheduler", now=NOW)
    assert world.order[:3] == ["claim", "rule", "run"]
    assert (done.output.revision, world.runs[-1]["revision"]) == (4, 4)
    world.rules["runbooks"] = _scheduled(enabled=False)
    paused = await run_unattended(
        stale, trigger="request", requester="sa:scheduler", now=NOW + timedelta(days=2)
    )
    assert (paused.state, len(world.runs), world.written) == ("not_scheduled", 1, ["a"])


async def test_a_run_of_a_deleted_rules_id_does_not_delay_the_rule_saved_after_it(
    world: Any,
) -> None:
    """A run row that started before the rule was created belongs to a deleted rule of
    the same id: the new rule is due at its consent."""
    world.read = [_memory("a")]
    assert (await unattended(world)).state == "recorded"
    world.rules["runbooks"] = _scheduled(
        created_at=NOW + timedelta(minutes=1), schedule_consented_at=NOW + timedelta(minutes=2)
    )
    again = await unattended(world, now=NOW + timedelta(minutes=3))
    assert (again.state, len(world.runs)) == ("recorded", 2)


async def test_a_run_row_that_is_not_stored_fails_the_run_and_keeps_the_earlier_row(
    world: Any,
) -> None:
    world.read = [_memory("a")]
    assert (await unattended(world)).state == "recorded"
    world.insert_fails = True
    with pytest.raises(BackendUnavailableError):
        await unattended(world, now=NOW + timedelta(days=2))
    # The earlier row stays, so the rule is still due.
    assert [r["started_at"] for r in world.runs] == [NOW]
    world.insert_fails = False
    assert (await unattended(world, now=NOW + timedelta(days=2))).state == "recorded"


async def test_a_failed_attempt_is_made_again_only_when_retries_allow(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempt that ends `failed` is made again `retries` times after a wait, and
    the run leaves one row whatever the attempts: the second attempt's when it did not
    fail, the failure when every attempt failed. A run with no retry is one attempt,
    and an outcome that is not `failed` is never tried again."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        # The owner's standing is readable by the second attempt.
        world.standing = after

    # The module's own wait, not the event loop's.
    waiting = SimpleNamespace(sleep=sleep, timeout=asyncio.timeout)
    monkeypatch.setattr(copy_rule_unattended, "asyncio", waiting)

    async def run_with(retries: int, first: str, then: str, at: datetime) -> Any:
        nonlocal after
        world.standing, after = first, then
        del world.asked_standing[:], waits[:]
        return await run_unattended(
            world.rules["runbooks"],
            trigger="request",
            requester="sa:scheduler",
            now=at,
            retries=retries,
        )

    after = ""
    world.read = [_memory("a")]
    once = await run_with(0, "unverified", "ok", NOW)
    assert (once.outcome, len(world.asked_standing), waits, len(world.runs)) == ("failed", 1, [], 1)
    hour = timedelta(hours=1)
    mended = await run_with(1, "unverified", "ok", NOW + hour)
    assert (mended.outcome, mended.output.applied) == ("ran", 1)
    assert (len(world.asked_standing), waits) == (2, [copy_rule_unattended.RETRY_WAIT_S])
    assert [_recorded(r) for r in world.runs[1:]] == [("ran", "", 1, 0, 1)]
    both = await run_with(1, "unverified", "unverified", NOW + timedelta(days=2))
    assert (both.outcome, both.reason) == ("failed", "standing_unverified")
    assert (len(world.asked_standing), len(waits), len(world.runs)) == (2, 1, 3)
    # A refusal is the owner's to mend, not the server's: one attempt.
    refused = await run_with(1, "owner_lost_access", "ok", NOW + timedelta(days=2) + hour)
    assert (refused.outcome, len(world.asked_standing), waits) == ("refused", 1, [])
    assert len(world.runs) == 4


async def test_a_slow_failed_attempt_is_recorded_and_not_made_again(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's row is stored under the rule's claim, whose work time is bounded. An
    attempt that failed after more than one statement's bound of it leaves no room for
    a second one and the row: the failure is recorded, and the rule is due in an hour.
    A second attempt there would be cut with the claim and leave the rule due at every
    pass."""
    clock = [0.0]
    bound = copy_rule_unattended.leases.statement_bound(copy_rules.RUN_CLAIM_TTL_S)

    async def slow(*asked: Any) -> OwnerStanding:
        world.asked_standing.append(asked)
        clock[0] += bound + 1
        return OwnerStanding("unverified")

    monkeypatch.setattr(copy_rule_unattended, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(copy_rule_unattended, "RETRY_WAIT_S", 0.0)
    monkeypatch.setattr(copy_rule_unattended, "owner_standing", slow)
    world.read = [_memory("a")]
    done = await run_unattended(
        world.rules["runbooks"], trigger="request", requester="sa:scheduler", now=NOW, retries=1
    )
    assert (done.state, done.outcome, len(world.asked_standing)) == ("recorded", "failed", 1)
    assert [_recorded(r) for r in world.runs] == [("failed", "standing_unverified", 0, 0, 0)]


async def test_a_second_attempt_that_outlasts_its_bound_is_cut_and_the_failure_recorded(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second attempt gets one statement's bound of the claim's work time. One that
    does not end in it is cut, and the first attempt's failure is recorded under the
    claim. Left to run, it would be cut with the claim and nothing would be recorded."""
    never = asyncio.Event()

    async def hangs_the_second_time(*asked: Any) -> OwnerStanding:
        world.asked_standing.append(asked)
        if len(world.asked_standing) > 1:
            await never.wait()
        return OwnerStanding("unverified")

    monkeypatch.setattr(copy_rule_unattended.leases, "statement_bound", lambda _: 0.2)
    monkeypatch.setattr(copy_rule_unattended, "RETRY_WAIT_S", 0.0)
    monkeypatch.setattr(copy_rule_unattended, "owner_standing", hangs_the_second_time)
    world.read = [_memory("a")]
    done = await asyncio.wait_for(
        run_unattended(
            world.rules["runbooks"], trigger="request", requester="sa:scheduler", now=NOW, retries=1
        ),
        5,
    )
    assert (done.state, done.outcome, len(world.asked_standing)) == ("recorded", "failed", 2)
    assert [_recorded(r) for r in world.runs] == [("failed", "standing_unverified", 0, 0, 0)]


async def test_a_scheduled_run_writes_its_own_audit_row_and_a_requested_one_does_not(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No request ends a scheduled run, so the run writes its `memory.copy_rule.run`
    row: after the run row is stored, under what started it, with the subject a
    requested run's row holds. A requested run writes none: the transport does."""
    audits: list[tuple[Any, ...]] = []

    async def emit(event: str, **named: Any) -> str:
        audits.append((event, len(world.runs), named))
        return ""

    monkeypatch.setattr("server.observability.audit.emit", emit)
    world.read = [_memory("a"), _memory("b")]
    asked = await unattended(world)
    assert (asked.state, audits) == ("recorded", [])
    world.rules["runbooks"] = _scheduled(schedule_hours=1)
    done = await run_unattended(
        world.rules["runbooks"],
        trigger="schedule",
        requester="process:copy-rule-runs",
        now=NOW + timedelta(hours=2),
    )
    assert (done.state, done.outcome) == ("recorded", "ran")
    [(event, stored_before, named)] = audits
    # Written once the run's row is stored: both of the two runs' rows are.
    assert (event, stored_before) == ("memory.copy_rule.run", 2)
    subject = named.pop("subject")
    assert named == {"org": ORG, "namespace": TEAM, "actor": "process:copy-rule-runs"}
    assert subject == copy_rules._run_subject(done.output, world.rules["runbooks"], "schedule", [])
    assert {name: subject[name] for name in ("trigger", "executed_as", "authorized_by")} == {
        "trigger": "schedule",
        "executed_as": "copy_rule:runbooks@3",
        "authorized_by": "alice",
    }
    assert set(RUN_SUBJECT_KEPT) | set(RUN_SUBJECT_WITHHELD) <= set(subject)
    # A recorded refusal is audited too: the row says the schedule ran and wrote nothing.
    world.standing = "owner_revoked"
    refused = await run_unattended(
        world.rules["runbooks"],
        trigger="schedule",
        requester="process:copy-rule-runs",
        now=NOW + timedelta(hours=4),
    )
    assert (refused.outcome, len(audits)) == ("refused", 2)
    assert (audits[1][2]["subject"]["applied"], audits[1][2]["subject"]["trigger"]) == (
        0,
        "schedule",
    )


# The label of a copy stored in the destination's shadow under label set 8.
SET_8 = {
    "namespace": f"{TEAM}~derived",
    "input_namespaces": ["r2#0"],
    "label_set_id": 8,
    "reach_removed": [],
}


def _pending_copy_of_set_8(key: str, *, served: bool) -> dict[str, Any]:
    """The destination's undecided copy of the source memory at `key`, of the text the
    source holds, stored under label set 8 (`SET_8`), as `rows_at_keys` answers it to a
    request that reads that set (`served`) or not."""
    return {
        "memory_id": f"copy-{key}",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "status": "proposed",
        "duplicate_of": None,
        "tombstoned_at": None,
        "redacted_at": None,
        "content_sha256": H1,
        "cross_promoted_from_memory_id": mid(key),
        "cross_promoted_from_namespace": SOURCE,
        **SET_8,
        "served": served,
    }


async def test_a_scheduled_runs_audit_row_carries_the_label_of_a_copy_it_counts(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`b`'s undecided copy is stored in the destination's shadow under label set 8, which
    the plain filter a run with no request reads leaves out: the row the scheduled run
    writes counts it as `pending` and carries its label, so `audit.list` serves the row
    only to the readers of that set. Fails when the row of a scheduled run counts the copy
    as a collision, or leaves out the label of a copy it counts."""
    subjects: list[dict[str, Any]] = []

    async def emit(event: str, **named: Any) -> str:
        subjects.append(named["subject"])
        return ""

    monkeypatch.setattr("server.observability.audit.emit", emit)
    world.read = [_memory("a"), _memory("b")]
    world.held = [_pending_copy_of_set_8("b", served=False)]
    done = await run_unattended(
        world.rules["runbooks"],
        trigger="schedule",
        requester="process:copy-rule-runs",
        now=NOW,
    )
    assert (done.state, done.output.applied if done.output else None) == ("recorded", 1)
    [subject] = subjects
    assert (subject["reasons"], subject["row_labels"]) == ({"pending": 1}, [SET_8])


@pytest.mark.parametrize(
    ("served", "reasons", "labels"),
    [(True, {"pending": 1}, [SET_8]), (False, {"collision": 1}, None)],
    ids=["read", "not_read"],
)
async def test_a_requested_runs_audit_row_holds_what_the_requester_was_answered(
    world: Any, served: bool, reasons: dict[str, int], labels: list[dict[str, Any]] | None
) -> None:
    """A service account's run beside `b`'s undecided copy of label set 8. When the
    request reads that set, the row the transport stores for it counts the copy as
    `pending` and carries its label. When it does not, the row counts a collision, as
    the requester's answer of the destination does, and carries no label. Fails when the
    row of a requested run leaves out the label of a copy it counts, or names the state
    of a copy the requester does not read."""
    world.read = [_memory("a"), _memory("b")]
    world.held = [_pending_copy_of_set_8("b", served=served)]
    sent = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)
    with acting_as(SCHEDULER):
        out = await copy_rules.handle_copy_rule_run(sent)
        subject = op.audit_subject(sent, out.model_dump(mode="json"))
    assert (out.applied, subject["trigger"]) == (1, "request")
    assert (subject["reasons"], subject.get("row_labels")) == (reasons, labels)


# ---------------------------------------------------------------- a service account's run


async def requested(auth: Any = SCHEDULER, **over: Any) -> Any:
    return await run(auth, dry_run=False, **over)


def _refusal(e: pytest.ExceptionInfo[Any]) -> str:
    return str(e.value)


async def test_the_refusals_of_a_requested_run_come_in_order_and_record_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.read = [_memory("a")]
    # 1. A revision the rule is not at, before anything else.
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", False)
    with pytest.raises(PreconditionFailedError) as stale:
        await requested(revision=2)
    assert _refusal(stale) == "the rule changed: preview revision 3 and run that"
    # 2. The switch, with or without the right revision.
    for sent in ({}, {"revision": 3}):
        with pytest.raises(PreconditionFailedError) as off:
            await requested(**sent)
        assert _refusal(off) == (
            "scheduled and requested runs of copy rules are turned off on this deployment"
        )
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", True)

    # 3. A replica that does not record runs yet.
    async def behind(ch: Any, migration: int) -> bool:
        assert migration == copy_rules.COPY_RULE_RUNS_MIGRATION
        return False

    monkeypatch.setattr(copy_rules, "fleet_at", behind)
    with pytest.raises(OverloadedError) as rollout:
        await requested()
    assert rollout.value.extra == {"retry_after_s": 30}
    assert "not every replica records copy rule runs yet" in _refusal(rollout)
    # No refusal so far took the rule's claim: the handler's own read of the rule alone.
    assert (set(world.order), world.calls, world.runs) == ({"rule"}, [], [])

    async def every_replica(*_: Any) -> bool:
        return True

    monkeypatch.setattr(copy_rules, "fleet_at", every_replica)
    # 4. The states of the run function.
    world.claimed = False
    with pytest.raises(OverloadedError, match="another run of this copy rule is writing"):
        await requested()
    world.claimed = True
    world.rules["runbooks"] = _scheduled(enabled=False)
    with pytest.raises(AuthInsufficientError) as unscheduled:
        await requested()
    assert _refusal(unscheduled) == (
        "copy rule 'runbooks' has no live schedule: its owner consents to one before a "
        "service account runs it"
    )
    world.rules["runbooks"] = _scheduled()
    assert (world.calls, world.runs, world.written) == ([], [], [])
    # The run that is made records; the next one is not due, and says when.
    assert (await requested()).outcome == "ran"
    with pytest.raises(PreconditionFailedError) as early:
        await requested()
    assert early.value.extra["next_due"] == "2030-02-01T12:00:00+00:00"
    assert _refusal(early) == "copy rule 'runbooks' is not due before 2030-02-01T12:00:00+00:00"
    assert (len(world.runs), world.written) == (1, ["a"])


async def test_a_requester_who_does_not_read_the_source_gets_applied_rows_only(world: Any) -> None:
    """The account that asked writes the destination and does not read the source: its
    answer holds what the run did in the destination and nothing counted over the
    source, no reason, and no row but the proposals written."""
    world.read = [
        _memory("a", agent="planner", session_id="s-9"),
        _memory("b", sensitivity="high"),
        _memory("c", status="proposed"),
    ]
    world.copies.update(
        pending=3,
        shared=2,
        stopped=1,
        stopped_rows=[("z", "copy-of-z", mid("z"))],
    )
    out = await requested()
    answer = out.model_dump(mode="json")
    # The counts over the source are null; `failed` is 0.
    nulled = [name for name in RUN_SUBJECT_WITHHELD if name != "failed"]
    assert {name: answer[name] for name in nulled} == dict.fromkeys(nulled)
    assert (answer["source_counts"], answer["reason"], answer["outcome"]) == (
        "withheld",
        None,
        "ran",
    )
    # The source is named only to a reader of it.
    assert answer["from_namespace"] == ""
    # `pending` counts the undecided proposals every reader of the destination reads.
    assert (answer["applied"], answer["failed"], answer["pending"], answer["dry_run"]) == (
        1,
        0,
        2,
        False,
    )
    assert (answer["rule_id"], answer["revision"]) == ("runbooks", 3)
    # One row: the proposal, without the agent and session the source files it under.
    assert answer["rows"] == [
        {
            "memory_key": "a",
            "agent": "",
            "session_id": "",
            "memory_id": mid("a"),
            "content_sha256": "a" * 64,
            "status": "applied",
            "reason": "",
            "target_memory_id": "copy-of-a",
        }
    ]
    text = out.model_dump_json()
    for hidden in ("planner", "s-9", "sensitive", "pending_review", "stopped_matching", mid("b")):
        assert hidden not in text
    # The source was not opened for this caller, so no restricted-access row is due.
    assert world.restricted == []


async def test_a_requester_who_does_not_read_the_source_is_named_no_labelled_proposal(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run writes `a`'s copy under the destination's own name with no label and
    `b`'s under a label set, in the destination's shadow. The account that asked does
    not read the source, so it is not known to read `b`'s label: its answer names and
    counts `a`'s proposal alone, as the run record does. Fails when the answer names a
    labelled proposal."""

    async def copy_one(row: Any, **_: Any) -> copy_ops.Proposed:
        outcome = Outcome("applied", "", f"copy-of-{row.memory_key}")
        return copy_ops.Proposed(outcome, everyone=row.memory_key != "b")

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    world.read = [_memory("a"), _memory("b")]
    out = await requested()
    assert (out.source_counts, out.applied) == ("withheld", 1)
    assert [(r.memory_key, r.target_memory_id) for r in out.rows] == [("a", "copy-of-a")]
    assert "copy-of-b" not in out.model_dump_json() and mid("b") not in out.model_dump_json()
    assert (world.runs[-1]["applied"], world.runs[-1]["pending"]) == (1, 1)
    # A reader of the source is answered both proposals, as its label scope reads them.
    world.runs.clear()
    world.rules["runbooks"] = _scheduled(schedule_consented_at=NOW)
    whole = await requested(READER)
    assert (whole.applied, [r.memory_key for r in whole.rows]) == (2, ["a", "b"])


# A viewer of the destination that does not read the source and asks for no run.
VIEWER = principal(
    "viewer", subject="viewer@example.com", namespaces=(TEAM,), service_account=False
)
# A source memory that carries a removal entry, which a reader of the source may not read.
REMOVED: dict[str, Any] = {"reach_removed": ("r9:0:default_label",)}


async def last_run(world: Any, monkeypatch: pytest.MonkeyPatch, auth: Any) -> Any:
    """The rule's last run as `memory.copy_rule.list` answers `auth`, from the run rows
    `world.runs` holds."""

    async def for_namespace(org: str, namespace: str, ids: Any) -> list[dict[str, Any]]:
        mine = [r for r in world.runs if r["rule_id"] in ids]
        return [max(mine, key=lambda r: r["version"])] if mine else []

    from server.memory.store import copy_rule_runs

    monkeypatch.setattr(copy_rule_runs, "for_namespace", for_namespace)
    with acting_as(auth):
        out = await copy_rules.handle_copy_rule_list(
            MemoryCopyRuleListInput(org=ORG, namespace=TEAM, rule_id="runbooks")
        )
    [rule] = out.rules
    return rule.last_run


def kept_subject(out: Any) -> dict[str, Any]:
    """The audit subject this request kept for the run that answered `out`."""
    sent = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)
    assert op.audit_subject is not None
    return op.audit_subject(sent, out.model_dump(mode="json"))


async def test_a_failed_write_is_counted_only_to_a_reader_of_the_source(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run writes `a`'s copy for every reader of the destination, and the writes of
    `b` and of `c`, which carries a removal entry, fail once their copies' labels are
    computed. A failed write left no row in the destination, so `failed` counts source
    memories: the run record counts only `b`, which every reader of the source reads and
    whose copy every reader of the destination reads, and the account that asked, which
    does not read the source, is answered `failed` 0 by the run, by the rule list and by
    its audit row's projection, as is a viewer of the destination. The audit row carries
    the label of `c`'s copy, which the write computed. Fails when a caller outside the
    source is told of a failed write, or the record counts `c`."""

    async def copy_one(row: Any, **named: Any) -> copy_ops.Proposed:
        # As `copy_ops.copy_one` keeps the label it computed: `c`'s copy keeps its removal.
        label = LabelSet((), tuple(row.reach_removed or ()), "person", "person")
        named["label_bound"].keep_label(row, copy_ops.bound_of(TEAM, label), label)
        if row.memory_key in ("b", "c"):
            raise BackendUnavailableError("the write did not answer")
        return copy_ops.Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"), everyone=True)

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    world.read = [_memory("a"), _memory("b"), _memory("c", **REMOVED)]
    out = await requested()
    assert (out.source_counts, out.applied, out.failed) == ("withheld", 1, 0)
    assert [r.memory_key for r in out.rows] == ["a"] and mid("b") not in out.model_dump_json()
    assert world.runs[-1]["failed"] == 1
    # The stored audit row counts both failures and carries the label the write computed
    # for `c`'s copy in the destination, not `c`'s own; a caller that does not read the
    # source is not told of them.
    subject = kept_subject(out)
    copy_of_c = {
        "namespace": TEAM,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": list(REMOVED["reach_removed"]),
    }
    assert (subject["failed"], subject[audit_label.FIELD]) == (2, [copy_of_c])
    assert "failed" not in scoped_run_subject(subject)
    for auth, failed in ((SCHEDULER, 0), (VIEWER, 0), (READER, 1)):
        assert (await last_run(world, monkeypatch, auth)).failed == failed, auth.subject
    # A reader of the source is answered the failed writes.
    world.runs.clear()
    world.rules["runbooks"] = _scheduled(schedule_consented_at=NOW)
    whole = await requested(READER)
    assert (whole.applied, whole.failed, whole.reasons) == (1, 2, {"backend_unavailable": 2})
    assert kept_subject(whole)["failed"] == 2


@pytest.mark.parametrize(
    ("auth", "reads_r9", "whole"),
    [(VIEWER, False, False), (READER, False, False), (READER, True, True)],
    ids=["viewer_of_the_destination", "reader_of_the_source", "reader_of_both"],
)
async def test_whether_a_run_row_is_served_whole_does_not_depend_on_what_the_run_counted(
    world: Any, monkeypatch: pytest.MonkeyPatch, auth: Any, reads_r9: bool, whole: bool
) -> None:
    """Two runs write `a`'s copy, which every viewer of the destination reads, and the
    first also counts `c`, which carries a removal. Neither audit row carries a label of
    `c`, so `audit.list` serves both to a viewer of the destination who reads neither the
    source nor the removed namespace, without the counts over the source, as it serves
    any viewer who does not read the source. A reader of the source whose label scope
    leaves `c` out is served both rows the same way, the one that never counted `c`
    included, and one whose label scope leaves nothing out reads both whole. Fails when
    `c` withholds a row from a viewer of the destination, when a count over `c` reaches a
    reader who does not read it, or when which rows are served whole follows what a run
    counted."""
    from server.insights.app import audit, audit_pages
    from server.insights.store.audit import AuditRow

    world.read = [_memory("a"), _memory("c", **REMOVED)]
    world.copies.update(shared=MAX_PENDING - 1)
    counted_c = kept_subject(await requested(READER))
    world.runs.clear()
    world.rules["runbooks"] = _scheduled(schedule_consented_at=NOW)
    world.read = [_memory("a")]
    plain = kept_subject(await requested(READER))
    assert (counted_c["matched"], plain["matched"]) == (2, 1)

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        unheld = {} if reads_r9 else {t: REMOVED["reach_removed"] for t in targets}
        return label_scope.LabelScope(targets=tuple(targets), unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", loader)
    rows = [
        AuditRow(
            ts=NOW,
            event_type=op.name,
            org=ORG,
            namespace=TEAM,
            actor="sa:reader",
            subject=json.dumps(subject),
            request_id=f"r{n}",
        )
        for n, subject in enumerate((counted_c, plain))
    ]
    with acting_as(auth):
        assert await audit_pages.served(ORG, rows) == rows
        answered = await audit._answered(ORG, rows)
    for row, subject, got in zip(rows, (counted_c, plain), answered, strict=True):
        assert audit_label.FIELD not in subject
        if whole:
            assert got.subject == row.subject
        else:
            projected = {**scoped_run_subject(subject), "from_namespace": ""}
            assert json.loads(got.subject) == projected
            assert (projected["applied"], projected["applied_rows"][0]["memory_key"]) == (1, "a")


@pytest.mark.parametrize(
    "read", [["c"], ["a", "c"]], ids=["every_match_carries_a_removal", "a_plain_match"]
)
async def test_a_full_bound_is_waiting_for_every_viewer(
    world: Any, monkeypatch: pytest.MonkeyPatch, read: list[str]
) -> None:
    """The rule held its bound of undecided proposals when the run started, so nothing
    could be proposed: the run is `waiting`, whatever the source holds, a source whose
    every match carries a removal entry included. The bound counts the proposals every
    reader of the destination reads, so every viewer of it is answered `waiting`, by the
    run and by the rule list, and only the reason follows the reader. Fails when the
    outcome depends on what the source holds or on who reads it."""
    world.copies.update(pending=MAX_PENDING, shared=MAX_PENDING)
    world.read = [_memory(key, **(REMOVED if key == "c" else {})) for key in read]
    out = await requested()
    assert (out.source_counts, out.outcome, out.reason, out.applied) == (
        "withheld",
        "waiting",
        None,
        0,
    )
    assert (world.runs[-1]["outcome"], world.runs[-1]["reason"]) == ("waiting", "deferred")
    subject = kept_subject(out)
    assert subject["reasons"] == {"deferred": len(read)}
    assert not {"outcome", "reason", "reasons"} & set(scoped_run_subject(subject))
    for auth, said in (
        (READER, ("waiting", "deferred")),
        (SCHEDULER, ("waiting", None)),
        (VIEWER, ("waiting", None)),
    ):
        seen = await last_run(world, monkeypatch, auth)
        assert (seen.outcome, seen.reason) == said, auth.subject


def _labelled_copies(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `copy_one` that records the key it writes and answers `applied`, read by every
    reader of the destination only for a source memory that carries no removal entry."""

    async def copy_one(row: Any, **_: Any) -> copy_ops.Proposed:
        world.written.append((row.memory_key, row.agent))
        outcome = Outcome("applied", "", f"copy-of-{row.memory_key}-{row.agent}")
        return copy_ops.Proposed(outcome, everyone=not row.reach_removed)

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)


async def test_a_plain_match_takes_the_bounds_last_place_ahead_of_one_that_carries_a_removal(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for one more proposal. `a`, which carries a lapsed removal, comes
    first by key, and `b`, which every reader of the source reads, takes the place: `b` is
    written and counted in `applied`, and `a` is deferred. What the record says of `b`, which
    every viewer of the destination reads, is what it would say with `a` left out. Fails
    when a match that carries a removal takes the place in candidate order."""
    _labelled_copies(world, monkeypatch)
    world.copies.update(pending=0, shared=MAX_PENDING - 1)
    world.read = [_memory("a", **REMOVED), _memory("b")]
    out = await requested(READER)
    assert (out.outcome, out.applied, out.reasons, world.written) == (
        "ran",
        1,
        {"deferred": 1},
        [("b", "writer")],
    )
    assert {r.memory_key: r.status for r in out.rows} == {"a": "noop", "b": "applied"}
    assert _recorded(world.runs[-1]) == ("ran", "", 1, 0, MAX_PENDING)
    # Without `a` the record is the same.
    world.runs.clear()
    world.written.clear()
    world.rules["runbooks"] = _scheduled(schedule_consented_at=NOW)
    world.read = [_memory("b")]
    await requested(READER)
    assert (world.written, _recorded(world.runs[-1])) == (
        [("b", "writer")],
        ("ran", "", 1, 0, MAX_PENDING),
    )


async def test_a_plain_match_keeps_its_key_ahead_of_one_that_carries_a_removal(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two matches share the key `k`: the one written by `ann`, which carries a lapsed
    removal, comes first in candidate order, and the one by `bob`, which every reader of
    the source reads, keeps the key. `bob`'s is written and `ann`'s is refused with
    `collision`, so what the record says of `bob`'s is what it would say with `ann`'s left
    out, and in the same order of writes the plain matches take. Fails when a match that
    carries a removal takes the key in candidate order."""
    _labelled_copies(world, monkeypatch)
    world.read = [
        _memory("a"),
        _memory("k", agent="ann", memory_id=mid("k", "ann"), **REMOVED),
        _memory("k", agent="bob", memory_id=mid("k", "bob")),
        _memory("z", **REMOVED),
    ]
    out = await requested(READER)
    assert world.written == [("a", "writer"), ("k", "bob"), ("z", "writer")]
    assert [(r.memory_key, r.agent, r.status, r.reason) for r in out.rows] == [
        ("a", "writer", "applied", ""),
        ("k", "ann", "refused", "collision"),
        ("k", "bob", "applied", ""),
        ("z", "writer", "applied", ""),
    ]
    assert (out.applied, out.refused, out.reasons) == (3, 1, {"collision": 1})
    assert _recorded(world.runs[-1]) == ("ran", "", 2, 0, 2)


async def test_a_requester_who_reads_the_source_gets_the_answer_whole(world: Any) -> None:
    world.read = [_memory("a", agent="planner"), _memory("b", sensitivity="high")]
    world.copies.update(pending=2, shared=0)
    out = await requested(READER, limit=1)
    assert (out.source_counts, out.outcome, out.reason) == ("served", "ran", "")
    assert (out.matched, out.refused, out.applied, out.reasons) == (2, 1, 1, {"sensitive": 1})
    # Its `pending` counts the undecided proposals it reads; the run record, those every
    # reader of the destination reads, none, and the one it wrote.
    assert (out.pending, world.runs[-1]["pending"]) == (2, 1)
    assert [(r.memory_key, r.agent, r.status) for r in out.rows] == [("a", "planner", "applied")]
    # A read of the source by this caller, noted as a manual run notes it.
    [(auth, noted)] = world.restricted
    assert (auth, noted["namespace"], noted["op"]) == (READER, SOURCE, "memory.copy_rule.run")
    # A run that waits says why to a caller who reads the source.
    world.rules["runbooks"] = _scheduled(schedule_consented_at=NOW)
    world.runs.clear()
    world.read = [_memory("c")]
    world.copies.update(pending=MAX_PENDING, shared=MAX_PENDING)
    waiting = await requested(READER)
    assert (waiting.outcome, waiting.reason, waiting.reasons) == (
        "waiting",
        "deferred",
        {"deferred": 1},
    )


async def test_a_service_accounts_preview_answers_as_its_run(world: Any) -> None:
    """`b`'s undecided copy of the source's text is stored under label set 8, which the
    service account does not read. Its run judges every copy and answers the outcome that
    copy decided as a collision; its preview judges the destination the same way, so it
    predicts the run. Fails when the preview takes the hidden copy for none and answers
    `would_apply` where the run answers `collision`."""
    world.read = [_memory("a"), _memory("b")]
    world.held = [_pending_copy_of_set_8("b", served=False)]

    def told(out: Any) -> dict[str, tuple[str, str, str]]:
        return {r.memory_key: (r.status, r.reason, r.target_memory_id) for r in out.rows}

    previewed = await run(READER)
    ran = await requested(READER)
    assert told(previewed)["b"] == told(ran)["b"] == ("refused", "collision", "")
    assert previewed.reasons == ran.reasons == {"collision": 1}
    assert (previewed.would_apply, ran.applied) == (1, 1)


def _two_live_copies(*, accepted_first: bool) -> list[dict[str, Any]]:
    """What the owner's run leaves at `a`'s copy identity beside an accepted copy under
    the other name that its caller is not served: that copy, of label set 8 in the
    destination's shadow, and the owner's undecided proposal under the destination's own
    name, as `rows_at_keys` answers them in the order given."""
    accepted = {
        **_pending_copy_of_set_8("a", served=False),
        "memory_id": "copy-accepted",
        "status": "active",
    }
    proposal = {
        **_pending_copy_of_set_8("a", served=True),
        "memory_id": "copy-proposed",
        "namespace": TEAM,
        "input_namespaces": [],
        "label_set_id": 0,
    }
    return [accepted, proposal] if accepted_first else [proposal, accepted]


@pytest.mark.parametrize("accepted_first", [True, False], ids=["accepted_first", "proposal_first"])
@pytest.mark.parametrize(
    ("edited", "counts", "rows"),
    [
        (False, (1, 0, 0, {}), []),
        (True, (0, 1, 0, {"diverged": 1}), [("a", "noop", "diverged", "copy-accepted")]),
    ],
    ids=["same_text", "edited_source"],
)
async def test_a_scheduled_run_judges_two_live_copies_by_the_accepted_one(
    world: Any,
    accepted_first: bool,
    edited: bool,
    counts: tuple[Any, ...],
    rows: list[tuple[str, ...]],
) -> None:
    """The owner's run proposed `a` beside an accepted copy under the other name that its
    caller is not served, which stays live, since a proposal retires no fact. A scheduled
    run reads both, and the accepted copy answers whichever the statement returns first:
    `already_copied` while the source is unchanged, `noop` `diverged` once it is edited,
    and the run writes nothing. Fails when the outcome follows the order the rows come in,
    so that runs flip between the accepted copy's answer, `pending` and `collision`."""
    world.read = [_memory("a", content_sha256=H2 if edited else H1)]
    world.held = _two_live_copies(accepted_first=accepted_first)
    done = await run_unattended(
        world.rules["runbooks"], trigger="schedule", requester="process:copy-rule-runs", now=NOW
    )
    out = done.output
    assert out is not None and world.written == []
    assert (out.already_copied, out.noop, out.refused, out.reasons) == counts
    assert [(r.memory_key, r.status, r.reason, r.target_memory_id) for r in out.rows] == rows


async def test_a_recorded_refusal_answers_200_with_zeros(world: Any) -> None:
    """A run that was made and recorded answers, whatever its outcome: a scheduler
    reads `outcome`. A caller who does not read the source gets no reason."""
    world.read = [_memory("a")]
    world.standing = "owner_lost_access"
    out = await requested(READER)
    assert (out.outcome, out.reason, out.matched, out.applied, out.rows) == (
        "refused",
        "owner_lost_access",
        0,
        0,
        [],
    )
    world.runs.clear()
    scoped = await requested()
    assert (scoped.outcome, scoped.reason, scoped.matched, scoped.source_counts) == (
        "refused",
        None,
        None,
        "withheld",
    )
    # Too wide: no 422, `truncated` for a reader of the source alone.
    world.runs.clear()
    world.standing = "ok"
    world.read = [_memory(f"k{n:04d}") for n in range(MAX_CANDIDATES + 1)]
    wide = await requested(READER)
    assert (wide.outcome, wide.reason, wide.truncated) == ("refused", "rule_too_wide", True)
    world.runs.clear()
    assert (await requested()).truncated is None


async def test_run_audit_subject_keeps_the_source_counts_the_answer_withheld(
    world: Any,
) -> None:
    """The stored row holds the source's counts when the answer withheld them: it is
    built from the subject the handler kept, never from the scoped answer."""
    world.read = [_memory("a"), _memory("b", sensitivity="high")]
    sent = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)

    async def stored() -> tuple[dict[str, Any], dict[str, Any]]:
        with acting_as(SCHEDULER):
            out = await copy_rules.handle_copy_rule_run(sent)
            answer = out.model_dump(mode="json")
            return answer, op.audit_subject(sent, answer)

    answer, subject = await stored()
    assert (answer["source_counts"], answer["matched"]) == ("withheld", None)
    assert (subject["matched"], subject["refused"], subject["reasons"]) == (2, 1, {"sensitive": 1})
    assert (subject["trigger"], subject["executed_as"], subject["authorized_by"]) == (
        "request",
        "copy_rule:runbooks@3",
        "alice",
    )
    assert subject["applied_rows"] == [
        {"memory_key": "a", "target_memory_id": "copy-of-a", "content_sha256": "a" * 64}
    ]
    # Every key is classed, and what the answer adds for a scheduler is not stored.
    assert set(subject) <= set(RUN_SUBJECT_KEPT) | set(RUN_SUBJECT_WITHHELD)
    assert not {"outcome", "reason", "source_counts"} & set(subject)

    # A later call that makes no run keeps its own subject, not the run's before it.
    with acting_as(ALICE):
        seen = await copy_rules.handle_copy_rule_run(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks")
        )
        preview_subject = op.audit_subject(sent, seen.model_dump(mode="json"))
    assert (preview_subject["dry_run"], "trigger" in preview_subject) == (True, False)


async def test_a_reach_that_cannot_be_checked_withholds_and_the_run_is_still_audited(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is made and recorded before the requester's reach of the source is
    asked. A check that cannot be made then decides only what the answer shows: the
    call answers, its audit row is whole, and the request is marked unverified."""
    world.read = [_memory("a"), _memory("b", sensitivity="high")]

    async def unchecked(org: str, namespace: str, role: Any, **_: Any) -> bool:
        assert len(world.runs) == 1, "the reach is asked once the run is recorded"
        raise BackendUnavailableError("the grant store did not answer")

    monkeypatch.setattr(authz, "row_in_scope", unchecked)
    sent = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)
    request_work.begin()
    with acting_as(READER):
        out = await copy_rules.handle_copy_rule_run(sent)
        answer = out.model_dump(mode="json")
        subject = op.audit_subject(sent, answer)
    assert answered_unverified()
    assert (answer["source_counts"], answer["matched"], answer["reason"], answer["outcome"]) == (
        "withheld",
        None,
        None,
        "ran",
    )
    assert [row["memory_key"] for row in answer["rows"]] == ["a"]
    assert [_recorded(r) for r in world.runs] == [("ran", "", 1, 0, 1)]
    assert (subject["matched"], subject["reasons"], subject["trigger"]) == (
        2,
        {"sensitive": 1},
        "request",
    )
    # The source was not opened for this caller.
    assert world.restricted == []


async def test_the_audit_subject_names_the_rule_that_ran_not_the_copy_read_before_the_claim(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule revised and consented to again between the handler's read and the claim
    runs at its stored revision, and the audit row names that revision's trace."""
    world.read = [_memory("a")]
    find_rule = copy_rules.repo.find

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        found = await find_rule(org, namespace, rule_id)
        # Saved again right after the handler read it.
        world.rules["runbooks"] = _scheduled(revision=4, schedule_revision=4)
        return found

    monkeypatch.setattr(copy_rules.repo, "find", find)
    sent = MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks", dry_run=False)
    with acting_as(SCHEDULER):
        out = await copy_rules.handle_copy_rule_run(sent)
        subject = op.audit_subject(sent, out.model_dump(mode="json"))
    assert (out.revision, world.runs[-1]["revision"]) == (4, 4)
    assert (subject["revision"], subject["executed_as"], subject["authorized_by"]) == (
        4,
        "copy_rule:runbooks@4",
        "alice",
    )


async def test_the_list_says_whether_unattended_runs_are_on(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_copy_rules import MemoryCopyRuleListInput

    async def no_rules(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(copy_rules.repo, "list_live", no_rules)
    asked = MemoryCopyRuleListInput(org=ORG, namespace=TEAM)
    assert (await copy_rules.handle_copy_rule_list(asked)).unattended_runs_enabled is True
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", False)
    assert (await copy_rules.handle_copy_rule_list(asked)).unattended_runs_enabled is False


@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_a_labelled_proposal_is_in_neither_count_of_the_record_every_viewer_reads(
    world: Any, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """A run writes `a`'s copy under a label set, in the destination's shadow, and `b`'s
    under the destination's own name with no label. The run record, which
    `memory.copy_rule.list` serves to every viewer of the destination, counts `b`'s
    proposal alone, in `applied` and in `pending`, so a viewer that does not read the set
    reads no count of `a`'s. Fails when the record counts a labelled proposal."""
    from server.memory.api.models_copy_rules import MemoryCopyRuleListInput

    async def copy_one(row: Any, **_: Any) -> copy_ops.Proposed:
        outcome = Outcome("applied", "", f"copy-of-{row.memory_key}")
        return copy_ops.Proposed(outcome, everyone=row.memory_key != "a")

    async def stored_runs(org: str, namespace: str, rule_ids: Any) -> list[dict[str, Any]]:
        return [max(world.runs, key=lambda r: r["version"])]

    async def emit(event: str, **named: Any) -> str:
        return ""

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr(copy_rules.run_repo, "for_namespace", stored_runs)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    world.read = [_memory("a"), _memory("b")]
    if trigger == "manual":
        assert (await run(ALICE, dry_run=False, revision=3)).applied == 2
    else:
        done = await run_unattended(
            world.rules["runbooks"], trigger="schedule", requester="process:x", now=NOW
        )
        assert done.output is not None and done.output.applied == 2
    (row,) = world.runs
    assert (row["trigger"], row["applied"], row["pending"]) == (trigger, 1, 1)
    viewer = principal("viewer", subject="carol", namespaces=(TEAM,), service_account=False)
    with acting_as(viewer):
        listed = await copy_rules.handle_copy_rule_list(
            MemoryCopyRuleListInput(org=ORG, namespace=TEAM, rule_id="runbooks")
        )
    (rule,) = listed.rules
    assert rule.last_run is not None
    assert (rule.last_run.applied, rule.last_run.pending) == (1, 1)


async def test_a_run_that_wrote_only_labelled_proposals_is_recorded_ran_with_none_applied(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for one more proposal: a scheduled run writes `a`'s copy under a
    label set and defers `b`. The bound had room as the run started, so the run is `ran`,
    not `waiting`, and the record every viewer reads counts none of its proposals: as a
    run that matched nothing new does. Fails when the outcome follows the record's count,
    or the record counts the labelled proposal."""

    async def copy_one(row: Any, **_: Any) -> copy_ops.Proposed:
        return copy_ops.Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"))

    async def emit(event: str, **named: Any) -> str:
        return ""

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    world.read = [_memory("a"), _memory("b")]
    world.copies.update(pending=0, shared=MAX_PENDING - 1)
    done = await run_unattended(
        world.rules["runbooks"], trigger="schedule", requester="process:x", now=NOW
    )
    assert done.output is not None
    assert (done.output.applied, done.output.reasons) == (1, {"deferred": 1})
    (row,) = world.runs
    assert (row["outcome"], row["reason"], row["applied"], row["pending"]) == (
        "ran",
        "",
        0,
        MAX_PENDING - 1,
    )


async def test_an_unattended_run_whose_places_all_went_to_refusals_is_recorded_ran(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule has room for two proposals. A scheduled run's copies of the kind rows `d0`
    and `d1` are refused, their labels storing them apart, and no place is handed on, so
    `k0` stays deferred. The run proposed nothing while the bound had room: deciding
    proposals would not let the next run propose more, so it is recorded `ran` and its
    reasons say why. Fails when such a run is recorded `waiting`, `deferred`."""
    monkeypatch.setattr(copy_rules, "HANDED_ON_MAX", 0)

    async def copy_one(row: Any, **_: Any) -> copy_ops.Proposed:
        if row.memory_key.startswith("d"):
            raise LabelTooWideError("apart", namespaces=["k"], limit=0, cause="record")
        return copy_ops.Proposed(Outcome("applied", "", f"copy-of-{row.memory_key}"))

    async def emit(event: str, **named: Any) -> str:
        return ""

    monkeypatch.setattr(copy_rules, "copy_one", copy_one)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    world.read = [_memory(key) for key in ("d0", "d1", "k0")]
    held = MAX_PENDING - 2
    world.copies.update(pending=held, shared=held)
    done = await run_unattended(
        world.rules["runbooks"], trigger="schedule", requester="process:x", now=NOW
    )
    assert (done.state, done.outcome, done.reason) == ("recorded", "ran", "")
    assert done.output is not None
    assert (done.output.applied, done.output.refused, done.output.reasons) == (
        0,
        2,
        {"kind_row_apart": 2, "deferred": 1},
    )
    (row,) = world.runs
    assert _recorded(row) == ("ran", "", 0, 0, held)


async def test_the_owners_run_of_a_scheduled_rule_is_its_last_run(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual run is the owner's own, watched: it needs its revision and ignores the
    schedule and the due time. It is stored as the rule's last run, which the list
    answers and the next scheduled or requested run is due one interval after; its
    answer says no outcome."""
    from server.memory.api.models_copy_rules import MemoryCopyRuleListInput

    world.read = [_memory("a"), _memory("b")]
    with pytest.raises(ValidationError, match="a run names the revision it previewed"):
        await run(ALICE, dry_run=False)
    out = await run(ALICE, dry_run=False, revision=3)
    assert (out.applied, out.outcome, out.reason, out.source_counts) == (2, None, None, "served")
    assert [(r["trigger"], r["outcome"], r["applied"]) for r in world.runs] == [
        ("manual", "ran", 2)
    ]
    assert world.named[-1]["trigger"] == "manual"
    # The rule ran: a requested run is not due until one interval after the owner's.
    with pytest.raises(PreconditionFailedError) as early:
        await requested()
    assert _refusal(early) == "copy rule 'runbooks' is not due before 2030-02-01T12:00:00+00:00"

    async def stored_runs(org: str, namespace: str, rule_ids: Any) -> list[dict[str, Any]]:
        return [max(world.runs, key=lambda r: r["version"])]

    monkeypatch.setattr(copy_rules.run_repo, "for_namespace", stored_runs)
    with acting_as(ALICE):
        listed = await copy_rules.handle_copy_rule_list(
            MemoryCopyRuleListInput(org=ORG, namespace=TEAM, rule_id="runbooks")
        )
    (rule,) = listed.rules
    assert rule.last_run is not None
    assert (rule.last_run.trigger, rule.next_due) == ("manual", NOW + timedelta(hours=24))
    # Another person is still refused.
    bob = principal("admin", subject="bob", namespaces=(TEAM, SOURCE), service_account=False)
    with pytest.raises(AuthInsufficientError, match="only its owner runs a copy rule"):
        await run(bob, dry_run=False, revision=3)


# ---------------------------------------------------------------- what a run reads of the source

# A removal the source's rows carry whose rule lapsed: the source's default label left
# `r9`, so only a reader the gate admits to `r9` holds it.
LAPSED = Removal(SOURCE, "r9", 0, "default_label")
# A removal whose rule still holds: the source's default label names `q`.
STANDING = Removal(SOURCE, "q", 0, "default_label")


@pytest.fixture
def labels(world: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The label scope's loader installed as the server installs it, over the org's
    removals `LAPSED` and `STANDING` (`world.removals`; None: their read fails;
    `past_bound`: more than one read takes), with the gate admitting to `r9` the subjects
    in `world.r9_readers` and no shadow holding a label set. Neither the owner nor the
    requester reads `r9` until a test says so."""
    world.removals, world.r9_readers = (LAPSED, STANDING), set()

    async def load(org: str) -> tuple[Removal, ...] | None:
        if world.removals is None:
            raise ConnectionError("the removals read failed")
        return None if world.removals == "past_bound" else tuple(world.removals)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={SOURCE: ("q",)})

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool | None:
        return namespace == "r9" and auth.subject in world.r9_readers

    async def no_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {}

    async def emit(*event: str, **named: Any) -> str:
        if event == ("memory.copy_rule.run",):
            world.audits.append(named["subject"])
        return ""

    world.audits = []
    grant_cache.clear()
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(namespace_labels, "_unread_at", {})
    monkeypatch.setattr(namespace_labels, "_load_removals", load)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    monkeypatch.setattr(namespace_labels, "shadow_sets", no_sets)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(copy_rule_unattended, "owner_scope", copy_rule_standing.owner_scope)
    yield world
    grant_cache.clear()


def _source_table(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The candidates read on clickhouse-local over three source rows: one that carries no
    removal, one that carries `LAPSED` and one that carries `STANDING`."""
    from server.memory.store import copy_rules as copy_rule_store

    monkeypatch.setattr(copy_rule_store, "candidates", read_candidates)
    world.ch = LocalCH(
        *_setup(_source("a/plain")),
        _labelled("f/lapsed", SOURCE, "reach_removed", f"['{LAPSED.entry}']"),
        _labelled("g/standing", SOURCE, "reach_removed", f"['{STANDING.entry}']"),
    )


async def scheduled(world: Any) -> Any:
    return await run_unattended(
        world.rules["runbooks"], trigger="schedule", requester="process:copy-rule-runs", now=NOW
    )


@needs_clickhouse
@pytest.mark.parametrize("owner_reads", [False, True], ids=["owner_does_not_read", "owner_reads"])
async def test_a_scheduled_run_copies_no_row_whose_removal_lapsed_for_its_owner(
    labels: Any, monkeypatch: pytest.MonkeyPatch, owner_reads: bool
) -> None:
    """The worker's run has no request, and it reads the source as the rule's owner reads
    it now: a row whose removal lapsed is copied only when the owner reads the removed
    namespace. A row whose removal still holds is read by every reader of the source.
    Fails when a run with no request reads the plain filter, which copies a row its owner
    may not read."""
    _source_table(labels, monkeypatch)
    if owner_reads:
        labels.r9_readers.add("alice")
    done = await scheduled(labels)
    copied = ["a/plain", "f/lapsed", "g/standing"] if owner_reads else ["a/plain", "g/standing"]
    assert (done.state, done.outcome, labels.written) == ("recorded", "ran", copied)
    assert (done.output.matched, done.output.applied) == (len(copied), len(copied))
    # Its audit row carries no label of a source row it counts: its counts are answered
    # by each reader's label scope of the source.
    [subject] = labels.audits
    assert (subject["matched"], audit_label.FIELD in subject) == (len(copied), False)


@needs_clickhouse
@pytest.mark.parametrize(
    ("readers", "copied"),
    [
        ({"sa:scheduler"}, ["a/plain", "g/standing"]),
        ({"alice"}, ["a/plain", "g/standing"]),
        ({"alice", "sa:scheduler"}, ["a/plain", "f/lapsed", "g/standing"]),
    ],
    ids=["requester_alone", "owner_alone", "both"],
)
async def test_a_requested_run_copies_only_the_rows_its_owner_and_its_requester_read(
    labels: Any, monkeypatch: pytest.MonkeyPatch, readers: set[str], copied: list[str]
) -> None:
    """A service account's run is made on the owner's standing, so it copies no row the
    owner does not read, whatever the account reads; and its answer is the account's, so
    it reads no row the account does not read either. Fails when the run copies a row by
    the requester's label scope alone."""
    _source_table(labels, monkeypatch)
    labels.r9_readers.update(readers)
    out = await requested()
    assert (out.applied, labels.written) == (len(copied), copied)


@needs_clickhouse
async def test_a_run_with_nobody_present_copies_no_row_that_carries_a_removal_past_their_bound(
    labels: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the org's removals past their bound, a request reads no row that carries one,
    whether its rule still holds or not; so does a run with no request, which still ends.
    Fails when the worker's run copies such a row."""
    _source_table(labels, monkeypatch)
    labels.removals = "past_bound"
    labels.r9_readers.add("alice")
    done = await scheduled(labels)
    assert (done.outcome, done.reason, labels.written) == ("ran", "", ["a/plain"])


@pytest.mark.parametrize("unread", ["removals", "gate"])
async def test_a_run_whose_owner_reads_cannot_be_checked_fails_and_reads_no_memory(
    labels: Any, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """The org's removals went unread, or the gate check that holds the owner's lapsed
    entry could not verify. The run would read fewer rows and record `ran`, waiting a
    whole interval, so it fails as an unverified standing does, before a memory is read,
    and is due again in an hour. Fails when such a run reads the source."""
    labels.read = [_memory("a")]
    if unread == "removals":
        labels.removals = None
    else:

        async def unverified(auth: Any, org: str, namespace: str) -> bool | None:
            return None

        monkeypatch.setattr(namespace_labels, "_gate_reads", unverified)
    done = await scheduled(labels)
    assert (done.outcome, done.reason) == ("failed", "standing_unverified")
    assert (labels.calls, labels.written) == ([], [])


def _requester_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate check that holds the owner's lapsed entry verifies, and the requester's
    could not be verified."""

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool | None:
        return True if auth.subject == "alice" else None

    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)


@pytest.mark.parametrize("conditions", [None, SERVED], ids=["plain", "served_to"])
async def test_a_requested_run_whose_label_scope_of_the_source_is_removals_unverified_fails(
    labels: Any, monkeypatch: pytest.MonkeyPatch, conditions: str | None
) -> None:
    """The owner's label scope is checked, but the requester's label scope of the source is
    `removals_unverified` (removals unread or a gate check unverified): the gate check that
    holds the requester's lapsed entry could not verify. The run would read fewer rows than
    the rule selects and be recorded as one that ended, so it is recorded `failed`,
    `standing_unverified`, and due again in an hour; a rule that holds `served_to` too,
    since no read of receipts failed. Fails when such a run is recorded `ran`, or under
    another reason."""
    _requester_unverified(monkeypatch)
    if conditions is not None:
        labels.rules["runbooks"] = _scheduled(conditions=conditions)
        _readers(labels, monkeypatch, {("a", H1): frozenset({"bob", "carol"})})
    labels.read = [_memory("a", actor="human:alice")]
    out = await requested()
    assert (out.outcome, labels.written) == ("failed", [])
    assert [_recorded(r)[:2] for r in labels.runs] == [("failed", "standing_unverified")]


@pytest.mark.parametrize("conditions", [None, SERVED], ids=["plain", "served_to"])
async def test_a_requested_run_whose_label_state_went_unread_fails_standing_unverified(
    labels: Any, monkeypatch: pytest.MonkeyPatch, conditions: str | None
) -> None:
    """The destination carries a removal entry too, and the label state the requester's
    scope of the destination reads under it (`primitives`) went unread: the label-state
    loader raises `LabelStateUnavailable`, not the evaluation's check of the source scope.
    What the run reads could not be checked, so it is recorded `failed`,
    `standing_unverified`, a rule that holds `served_to` too. Fails when such a run is
    recorded `error` or `usage_unavailable`."""
    labels.removals = (LAPSED, STANDING, Removal(TEAM, "r9", 0, "default_label"))

    async def primitives(org: str, names: Any) -> Primitives:
        if TEAM in set(names):
            raise namespace_labels.LabelStateUnavailable()
        return Primitives(default_label={SOURCE: ("q",)})

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    if conditions is not None:
        labels.rules["runbooks"] = _scheduled(conditions=conditions)
        _readers(labels, monkeypatch, {("a", H1): frozenset({"bob", "carol"})})
    labels.read = [_memory("a", actor="human:alice")]
    out = await requested()
    assert (out.outcome, labels.written) == ("failed", [])
    assert [_recorded(r)[:2] for r in labels.runs] == [("failed", "standing_unverified")]


async def test_a_newer_head_that_carries_a_removal_its_owner_does_not_read_is_no_candidate(
    labels: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the head replaces the row ClickHouse holds. A newer
    head that carries a lapsed removal the owner does not hold is judged as the owner
    reads it, as missing, whatever the conditions say. Fails when the head is kept on the
    conditions alone."""
    from server.memory.store import lifecycle

    labels.read = [_memory("a"), _memory("f")]
    heads = [labels.read[0], _memory("f", version=2, reach_removed=(LAPSED.entry,))]

    async def authority_heads(rows: list[Any]) -> list[Any]:
        return heads

    monkeypatch.setattr(lifecycle, "authority_heads", authority_heads)
    done = await scheduled(labels)
    assert (done.output.matched, labels.written) == (1, ["a"])


async def test_a_source_that_carries_a_removal_its_owner_does_not_read_is_refused_at_its_write(
    labels: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write reads the source again: one that carries a lapsed removal the owner does
    not hold is `refused` with `changed`, as a row the owner does not read, and nothing is
    written. Fails when the write takes the row on the request's label scope alone, which
    a run with no request reads as the plain filter."""
    import server.memory.store as memory_repo

    labels.read = [_memory("f")]
    inserted: list[Any] = []

    async def get_by_key(identity: Any, key: str, **named: Any) -> Any:
        return _memory(key, reach_removed=(LAPSED.entry,))

    async def heads(keys: list[Any], **_: Any) -> dict[Any, Any]:
        return {}

    async def insert(rows: list[Any], read: list[Any], **_: Any) -> int:
        inserted.append(rows[0])
        return 0

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def unlabelled(*_: Any, **__: Any) -> LabelSet:
        return LabelSet((), (), "person", "person")

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", insert)
    monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", nothing)
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.memory.app.labels.label_for_copy", unlabelled)
    monkeypatch.setattr(copy_rules, "copy_one", copy_ops.copy_one)
    done = await scheduled(labels)
    assert (done.output.applied, done.output.refused, done.output.reasons) == (
        0,
        1,
        {"changed": 1},
    )
    assert inserted == []
