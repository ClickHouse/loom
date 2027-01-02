"""Which writes keep no replay of their answer.

A keyed call of any op that is not read-only stores its answer for a resend under the
same key, so an op whose answer must not be stored declares `replays=False`: a resend
runs it again. Each such op is in one table below, by what it is (a write, a read above
the viewer floor that leaves no audit row, an audited read), with what its answer holds:
a secret, a pending challenge, a source worker's work or budget share, a read under the
caller's access now, the role an invitation's accepter holds now, other orgs' rows, a
person's rows that an erasure removes, erasure ids that a resend's new erasures leave
stale, a status that asks the caller to retry and what only a person's own call is
answered among them. One declared without a row fails by its name. An op only some of
whose calls keep a replay declares which (`keeps_answer`), and a call it does not keep
runs again: a dry run whose answer is such a read (`no_dry_run`), and a call that names a
field its handler alone decides (`no_disclosure`).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal, get_args, get_origin

import pytest

from server.operations.base import Role, no_dry_run
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

# The answer statuses that ask the caller to send the call again.
_RETRY_STATUSES = frozenset({"overloaded", "timeout"})


def _statuses(model: Any) -> set[str]:
    """The values a `status` Literal of an output model can take."""
    field = getattr(model, "model_fields", {}).get("status")
    return set(_literals(field.annotation)) if field is not None else set()


def _literals(annotation: Any) -> Iterator[str]:
    if get_origin(annotation) is Literal:
        yield from (a for a in get_args(annotation) if isinstance(a, str))
    else:
        for arg in get_args(annotation):
            yield from _literals(arg)


# Each write that runs again on a resend, idempotent or not, and what its answer holds.
NO_REPLAY_WRITES = {
    "entity.decide": "a read under the caller's access now",
    "knowledge.source.push_configure": "a pending challenge",
    "knowledge.source.push_confirm": "a pending challenge",
    "knowledge.source.worker.claim": "work a source worker holds, kept out of every store",
    "knowledge.source.worker.put": "work a source worker holds, kept out of every store",
    "knowledge.source.worker.put_identities": (
        "work a source worker holds, kept out of every store"
    ),
    "knowledge.source.worker.renew": "a share of an upstream budget that ends within seconds",
    "grants.invite": "an invite link",
    "grants.accept_invite": "the role its caller holds now",
    "delegation.grant": "a consent's code",
    "delegation.revoke": "a read under the caller's access now",
    # Each call writes the preview record a confirmation reads.
    "erasure.speaker_preview": (
        "a person's emails, turns and titles, which a stored answer would keep past erasure"
    ),
    "org.scim.issue": "a token, kept out of every store",
    "assistant.ask": "a read under the caller's access now",
    "assistant.feedback.submit": "a read under the caller's access now",
    "instance.export": "other orgs' rows",
    "instance.import": "other orgs' rows",
    "instance.absorb": "other orgs' rows",
    "person.remove": "erasure ids that a resend's new erasures leave stale",
    "knowledge.source.worker_enroll": "a status that asks for a retry",
    "knowledge.source.worker_link": "a status that asks for a retry",
    "knowledge.source.worker_preview": "a status that asks for a retry",
    "knowledge.source.worker_register": "a status that asks for a retry",
    "knowledge.source.presenter_set": "what only its person's own call is answered",
    "knowledge.source.consolidate": "a read under the caller's access now",
    "memory.publish_request": "what only its person's own call is answered",
    "memory.publish_decline": "what only a holder's own call is answered",
    "memory.change_request_decide": "what only a person's own call is answered",
    "skill.review": "what only a person's own call is answered",
    "delegation.consent_link": "a signed, single-use consent link",
    "person.alias_confirm": "a ticket that starts the proof of an alias",
    "question.ask": "the question as it is now, which a poll sends the same body to read",
    "memory.instructions_sync": (
        "what its handler alone admits the caller to, on each namespace the call lists"
    ),
    "instance.bundle.put_part": "other orgs' rows",
    "instance.transfer.delete": "other orgs' rows",
    "org.create": "an owner claim, a secret",
    "org.update": "an owner claim, a secret, where it reissues one",
    "org.delete": "the deletion under way, which its directory answers a resend with",
    "org.owner.set": "a person's address, which the replay cache keeps no copy of",
    "org.sso.set": (
        "a connection made from the client secret its call carries, which the replay "
        "cache keeps no copy of"
    ),
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_WRITES))
def test_a_write_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_WRITES[name]}"


# Reads above the viewer floor that leave no audit row, are idempotent and keep no replay,
# and what each answer holds.
NO_REPLAY_READS = {
    "admin.users": "a read under the caller's access now",
    "assistant.feedback.list": "a read under the caller's access now",
    "compliance.export": "a read under the caller's access now",
    "credentials.list": "a read under the caller's access now",
    "entity.suggestions": "a read under the caller's access now",
    "instance.transfer.get": "other orgs' rows",
    "instance.transfer.list": "other orgs' rows",
    "knowledge.access.explain": "the grants and lists as they are now",
    "knowledge.source.list_org": "a read under the caller's access now",
    "knowledge.source.locate": "a read under the caller's access now",
    "knowledge.source.push_status": "a pending challenge",
    "knowledge.source.worker_assign_preview": "a read under the caller's access now",
    "knowledge.source.worker_resources": (
        "ids and titles of a private source, kept out of every store"
    ),
    "knowledge.vector_search_report": "a read under the caller's access now",
    "namespace.list": "a read under the caller's access now",
    "org.owner.get": "a person's address, which the replay cache keeps no copy of",
    "usage.month": "other orgs' use",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_READS))
def test_a_read_whose_answer_must_not_be_stored_is_safe_to_resend(name: str) -> None:
    """It only reads, so it is idempotent: its 5xx answers stay retryable and SDKs retry it.
    A keyed call stores no answer. Its role, above viewer, keeps it from being read-only:
    its MCP `readOnlyHint` stays false and the `readonly` toolset leaves it out."""
    op = OPERATIONS_BY_NAME[name]
    assert op.idempotent and not op.audit and op.required_role is not Role.VIEWER
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_READS[name]}"


# Viewer reads that leave an audit row, so are not read-only, and keep no replay, and what
# each answer holds.
NO_REPLAY_AUDITED_READS = {
    "knowledge.synthesize": "a read under the caller's access now",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_AUDITED_READS))
def test_an_audited_read_whose_answer_must_not_be_stored_is_safe_to_resend(name: str) -> None:
    """It only reads, so it is idempotent: its 5xx answers stay retryable and SDKs retry it.
    A keyed call stores no answer. The audit row keeps it from being read-only."""
    op = OPERATIONS_BY_NAME[name]
    assert op.idempotent and op.audit and op.required_role is Role.VIEWER
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_AUDITED_READS[name]}"


# Reads above the viewer floor that leave an audit row and keep no replay, and what each
# answer holds.
NO_REPLAY_AUDITED_READS_ABOVE_VIEWER = {
    "erasure.export": "a person's rows, which a stored answer would keep past erasure",
    "grants.resolve": "the grants as they are now",
    "instance.bundle.get_part": "other orgs' rows",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_AUDITED_READS_ABOVE_VIEWER))
def test_an_audited_read_above_viewer_whose_answer_must_not_be_stored_is_safe_to_resend(
    name: str,
) -> None:
    """It only reads, so it is idempotent: its 5xx answers stay retryable and SDKs retry it.
    A keyed call stores no answer. Its role and its audit row each keep it from being
    read-only."""
    op = OPERATIONS_BY_NAME[name]
    assert op.idempotent and op.audit and op.required_role is not Role.VIEWER
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_AUDITED_READS_ABOVE_VIEWER[name]}"


# Each op whose dry run keeps no replay while its other calls keep one, and what the dry
# run answers.
NO_REPLAY_DRY_RUNS = {
    "code.repo.set_access": "the places an audience grant dry run would withhold under the caller's access now",
    "grants.revoke": "the places a revoke of everyone or public would withhold under the caller's access now",
    "knowledge.source.update": "a read under the caller's access now",
    "skill.decide": "what its handler alone judges of its caller",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_DRY_RUNS))
def test_a_dry_run_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    """The rule reads a boolean field the op takes, from the validated input the gate
    hands it, on an op whose other calls keep a replay: one that keeps none, or is
    read-only, needs no rule."""
    op = OPERATIONS_BY_NAME[name]
    assert op.input_model.model_fields["dry_run"].annotation is bool
    assert op.replays and not op.read_only
    assert op.keeps_answer is no_dry_run
    dry = op.input_model.model_construct(dry_run=True)
    assert not op.keeps_answer(dry), f"a dry run of {name} answers {NO_REPLAY_DRY_RUNS[name]}"
    assert op.keeps_answer(op.input_model.model_construct(dry_run=False))


def test_every_other_dry_run_replays() -> None:
    named = {op.name for op in ALL_OPERATIONS if op.keeps_answer is no_dry_run}
    assert named == set(NO_REPLAY_DRY_RUNS)


# Each op whose calls that name `disclosure` keep no replay while its other calls keep
# one, and what such a call is answered.
NO_REPLAY_DISCLOSURES = {
    "memory.set": "what only a person's own disclosure is answered",
    "memory.update_by_id": "what only a person's own disclosure is answered",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_DISCLOSURES))
def test_a_call_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    """The rule reads the validated input, which the gate hands it, on an op whose other
    calls keep a replay: one that keeps none, or is read-only, needs no rule."""
    from server.memory.api.models_labels import Disclosure

    op = OPERATIONS_BY_NAME[name]
    assert op.replays and not op.read_only
    assert op.keeps_answer is not None
    named = op.input_model.model_construct(disclosure=Disclosure(target="n"))
    assert not op.keeps_answer(named), f"{name} answers {NO_REPLAY_DISCLOSURES[name]}"
    assert op.keeps_answer(op.input_model.model_construct(disclosure=None))
    # A dry run that names no disclosure keeps its answer, as the op's other calls do.
    assert op.keeps_answer(op.input_model.model_construct(disclosure=None, dry_run=True))


# Each op whose dry run or unconfirmed `public` preview keeps no replay while confirmed
# writes keep one, and what the preview answers.
NO_REPLAY_PREVIEWS = {
    "grants.create": "the places and counts a public grant would open or withhold under the caller's access now",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_PREVIEWS))
def test_a_preview_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert op.replays and not op.read_only
    assert op.keeps_answer is not None and op.keeps_answer is not no_dry_run
    assert not op.keeps_answer(op.input_model.model_construct(dry_run=True))


def test_every_other_op_keeps_a_replay_of_each_call() -> None:
    named = {op.name for op in ALL_OPERATIONS if op.keeps_answer is not None}
    assert named == set(NO_REPLAY_DISCLOSURES) | set(NO_REPLAY_DRY_RUNS) | set(NO_REPLAY_PREVIEWS)


def test_every_other_write_that_is_not_idempotent_replays() -> None:
    writes = {op.name for op in ALL_OPERATIONS if not op.idempotent and not op.replays}
    assert writes == {n for n in NO_REPLAY_WRITES if not OPERATIONS_BY_NAME[n].idempotent}


def test_every_other_idempotent_op_that_is_not_read_only_replays() -> None:
    """Fails with the name of an idempotent op that is not read-only, declares
    `replays=False` and is in no table above, and with the name of an op two tables list."""
    tables = (
        NO_REPLAY_WRITES,
        NO_REPLAY_READS,
        NO_REPLAY_AUDITED_READS,
        NO_REPLAY_AUDITED_READS_ABOVE_VIEWER,
    )
    listed = [name for table in tables for name in table]
    assert sorted({name for name in listed if listed.count(name) > 1}) == []
    declared = {
        op.name for op in ALL_OPERATIONS if op.idempotent and not op.read_only and not op.replays
    }
    kept_none = {name for name in listed if OPERATIONS_BY_NAME[name].idempotent}
    assert kept_none == declared, sorted(kept_none ^ declared)


def test_a_write_that_answers_a_retry_status_keeps_no_replay() -> None:
    """A 200 answer that asks for a retry (`overloaded`, `timeout`) stored for a day would
    answer every resend under the key with the same refusal, so such an op that is not
    idempotent runs again instead."""
    asks_retry = [
        op.name
        for op in ALL_OPERATIONS
        if not op.idempotent
        and not op.read_only
        and op.replays
        and _RETRY_STATUSES & _statuses(op.output_model)
    ]
    assert asks_retry == []


# Each write that keeps no payload in any diagnostic and still replays a keyed resend, and
# what its stored answer holds: no argument, and nothing its diagnostics leave out.
PRIVATE_REPLAYS = {
    "knowledge.source.worker.put_batch": (
        "each document's status and copy address, never its text: a batch sent again "
        "answers as the first did and writes nothing"
    ),
}


def test_a_write_that_keeps_no_payload_keeps_no_replay() -> None:
    kept = {
        op.name
        for op in ALL_OPERATIONS
        if op.retains_no_payload and not op.read_only and op.replays
    }
    assert kept == set(PRIVATE_REPLAYS)


def test_the_catalogue_names_the_ops_whose_resend_runs_again() -> None:
    """`GET /v1/operations` and `ops.capabilities` say which ops replay a keyed resend, so a
    client can tell that a resend of a read or of one of these writes runs again."""
    from server.operations.capabilities import capability_snapshot, operation_rows

    runs_again = {op.name for op in ALL_OPERATIONS if op.read_only or not op.replays}
    assert set(NO_REPLAY_WRITES) <= runs_again
    assert {row["name"] for row in operation_rows() if not row["replays"]} == runs_again
    ops = capability_snapshot()["ops"]
    assert {name for name, spec in ops.items() if not spec["replays"]} == runs_again
