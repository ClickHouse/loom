"""`assistant.feedback.submit`: the note is checked before any read, the fleet gate before
the run is read, and a run the caller may not label answers as a missing one. The label
row copies the answer's hash, namespaces read, retention and partition, and keeps the
judge fingerprint in force. A person's `correct` or `partly_correct` credits the cited
items the person reads now. CH-free (`tests/unit/ch_fake.py`)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError as WireError

from server.assistant.api.models import AssistantFeedbackSubmitInput
from server.assistant.api.ops import assistant_feedback_submit
from server.assistant.app import feedback
from server.assistant.domain.feedback import EPOCH
from server.assistant.store import feedback as feedback_store
from server.auth import authz, fail_closed, machines, sharing
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.knowledge.domain.citation_credits import CreditItem
from server.observability import degradations
from server.operations import toolsets
from server.operations.base import Role
from server.settings import settings
from server.transport import mcp_op
from tests.unit.ch_fake import RecordingCH

ORG, HOME, READ = "acme", "support", "policies"
RUN = "assistant-" + "a" * 32
ANSWERED = datetime(2026, 3, 1, 12, 0, 0, 125000)
JUDGE = "jf1:" + "b" * 32
ASKER = "ada@example.com"


def _auth(subject: str, **kw: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": subject,
        "org": ORG,
        "namespaces": (HOME,),
        "roles": (Role.VIEWER,),
        "is_service_account": False,
        "token_id": "t-1",
        "issued_at": int(time.time()),
    }
    return AuthInfo(**{**base, **kw})


def _answer_row(**kw: Any) -> dict[str, Any]:
    return {
        "answered_at": ANSWERED,
        "ts": ANSWERED,
        "namespace": HOME,
        "run_id": RUN,
        "answer_sha256": "c" * 64,
        "namespaces_read": [HOME, READ],
        "citations": [("memory", READ, "refunds/window", 3, -1, 1, "")],
        "audience": "",
        "user_id": ASKER,
        "actor": f"human:{ASKER}",
        "retention_days": 90,
        **kw,
    }


@contextmanager
def _as(auth: AuthInfo) -> Iterator[None]:
    token = current_auth_var.set(auth)
    try:
        yield
    finally:
        current_auth_var.reset(token)


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.ch = RecordingCH()
        self.ch.install(monkeypatch)
        self.fleet = True
        self.readable: set[str] = {HOME, READ}
        self.held: list[str] | Exception = []
        self.checked: list[str] = []
        # The namespaces checked for a credit, which hide nothing; the items a read now
        # finds; each credit call as (basis, items, run, bound user).
        self.credit_checked: list[str] = []
        self.live: set[tuple[str, str]] = {("memory", "refunds/window")}
        self.credits: list[tuple[str, list[CreditItem], str, str]] = []

        async def fleet_at(ch: Any, migration: int) -> bool:
            assert migration == feedback_store.ANSWER_FEEDBACK_MIGRATION
            return self.fleet

        async def row_in_scope(
            org: str, namespace: str, role: Role = Role.VIEWER, *, hides_answer: bool = True
        ) -> bool:
            assert (org, role) == (ORG, Role.VIEWER)
            (self.checked if hides_answer else self.credit_checked).append(namespace)
            return namespace in self.readable

        async def live_items(org: str, namespace: str, items: Any) -> set[tuple[str, str]]:
            return {(i.kind, i.item_key) for i in items} & self.live

        def record(basis: str, items: Any, *, org: str, run_id: str, bound_user: str) -> int:
            self.credits.append((basis, list(items), run_id, bound_user))
            return 0

        async def principals(auth: Any, org: str) -> list[str]:
            if isinstance(self.held, Exception):
                raise self.held
            return [auth.subject, *self.held, "everyone", "public"]

        async def folded(org: str, subject: str) -> str:
            return "" if subject.startswith("sa:") else subject.lower()

        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
        monkeypatch.setattr(sharing, "principals", principals)
        monkeypatch.setattr(feedback, "folded_person", folded)
        monkeypatch.setattr(feedback.answer_judge, "fingerprint_in_force", lambda: JUDGE)
        monkeypatch.setattr(feedback.citation_credits, "live_items", live_items)
        monkeypatch.setattr(feedback.citation_credits, "record", record)

    def answers(self, *rows: dict[str, Any]) -> World:
        self.ch.on("FROM loom.answer_feedback", list(rows))
        return self

    async def submit(self, auth: AuthInfo, **body: Any) -> Any:
        request_work.begin()
        with _as(auth):
            return await feedback.handle_assistant_feedback_submit(
                AssistantFeedbackSubmitInput(**{"org": ORG, "run_id": RUN, **body})
            )

    def labels(self) -> list[dict[str, Any]]:
        return self.ch.inserted(feedback_store.TABLE)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_the_op_is_a_viewers_idempotent_row_scoped_write() -> None:
    op = assistant_feedback_submit
    assert (op.required_role, op.idempotent, op.row_scoped, op.writes, op.audit) == (
        Role.VIEWER,
        True,
        True,
        True,
        False,
    )
    assert op.maturity == "experimental"


def test_mcp_does_not_serve_the_op_and_sends_a_person_elsewhere() -> None:
    """An agent's own label would count as a person's verdict."""
    assert assistant_feedback_submit.name in toolsets._MCP_HIDDEN_OPS
    refusal = mcp_op._INSTEAD[assistant_feedback_submit.name]
    assert refusal.startswith(f"{mcp_op.PERSON_DECISION}: ")
    assert refusal.endswith(f". Tell the user. {mcp_op._NO_WORKAROUND}")
    assert ", or the CLI's `loom call` with this operation" in refusal


@pytest.mark.parametrize(
    "body",
    [
        {"run_id": "assistant-x"},
        {"run_id": "run:" + "a" * 32},
        {"label": "great"},
        {"note": "x" * 8001},
    ],
)
def test_the_wire_refuses_a_malformed_run_label_or_note(body: dict[str, Any]) -> None:
    with pytest.raises(WireError):
        AssistantFeedbackSubmitInput(**{"org": ORG, "run_id": RUN, "label": "wrong", **body})


async def test_the_asker_stores_a_label_that_copies_the_answer(world: World) -> None:
    world.answers(_answer_row())
    out = await world.submit(_auth(ASKER), label="wrong", note="  Off by a week.  ")
    assert (out.run_id, out.label, out.labeler_kind) == (RUN, "wrong", "person")
    assert world.labels() == [
        {
            "answered_at": ANSWERED,
            "org": ORG,
            "namespace": HOME,
            "run_id": RUN,
            "kind": "label",
            "labeler": ASKER,
            "labeler_kind": "person",
            "label": "wrong",
            "note": "Off by a week.",
            "answer_sha256": "c" * 64,
            "fingerprint": JUDGE,
            "namespaces_read": [HOME, READ],
            "citations": [],
            "audience": "",
            "closed_at": EPOCH,
            "agent": "-",
            "user_id": ASKER,
            "session_id": "-",
            "actor": f"human:{ASKER}",
            "source_class": "asserted",
            "retention_days": 90,
        }
    ]
    # The asker needs no namespace check, and the call is filed under the home namespace.
    assert world.checked == []
    assert request_work.row_namespace() == (ORG, HOME)
    (read,) = world.ch.statements("FROM loom.answer_feedback")
    assert "FINAL" in read.sql and "kind = 'answer'" in read.sql
    assert read.params == {
        "org": ORG,
        "run_id": RUN,
        "retention": settings.answer_feedback_retention_days,
    }


async def test_the_asker_with_another_token_labels_as_the_same_person(world: World) -> None:
    world.answers(_answer_row())
    world.readable = set()
    out = await world.submit(_auth("ADA@example.com", token_id="t-2"), label="correct")
    assert out.labeler_kind == "person"
    assert world.labels()[0]["labeler"] == ASKER


async def test_a_bot_labels_as_automation(world: World) -> None:
    world.answers(_answer_row())
    bot = _auth("sa:triage", is_service_account=True, namespaces=(HOME, READ))
    out = await world.submit(bot, label="unsure")
    (row,) = world.labels()
    assert out.labeler_kind == "automation"
    assert (row["labeler"], row["user_id"], row["actor"], row["source_class"]) == (
        "process:sa:triage",
        "-",
        "process:sa:triage",
        "derived",
    )


@pytest.mark.parametrize(
    ("audience", "held"),
    [("group:support-leads", ["group:support-leads"]), ("user:bo@example.com", [])],
)
async def test_a_caller_in_the_audience_labels_without_reading_every_namespace(
    world: World, audience: str, held: list[str]
) -> None:
    world.answers(_answer_row(audience=audience))
    world.readable, world.held = set(), held
    await world.submit(_auth("bo@example.com"), label="correct")
    assert len(world.labels()) == 1 and world.checked == []


async def test_an_unread_audience_admits_nobody_and_marks_the_request(world: World) -> None:
    world.answers(_answer_row(audience="group:support-leads"))
    world.readable, world.held = {HOME}, RuntimeError("the grant store")
    with pytest.raises(NotFoundError):
        await world.submit(_auth("bo@example.com"), label="correct")
    assert fail_closed.answered_unverified()
    assert world.labels() == []


async def test_an_unread_audience_leaves_a_reader_of_every_namespace_unmarked(
    world: World,
) -> None:
    """The namespaces admit the caller, so the label is stored and the request is not the
    server's failure, although the audience could not be read."""
    world.answers(_answer_row(audience="group:support-leads"))
    world.held = RuntimeError("the grant store")
    await world.submit(_auth("bo@example.com"), label="correct")
    assert world.checked == [HOME, READ] and len(world.labels()) == 1
    assert not fail_closed.answered_unverified()


async def test_a_user_audience_admits_its_user_while_the_grants_are_unread(
    world: World,
) -> None:
    world.answers(_answer_row(audience="user:bo@example.com"))
    world.readable, world.held = set(), RuntimeError("the grant store")
    await world.submit(_auth("bo@example.com"), label="correct")
    assert world.checked == [] and len(world.labels()) == 1
    assert not fail_closed.answered_unverified()


async def test_a_delegation_tokens_label_is_the_persons_assertion(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chat client reading as a person through their consent labels as that person."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    world.answers(_answer_row())
    delegated = _auth(
        "Bo@example.com",
        creator="Bo@example.com",
        reads_as_creator=True,
        ceiling_bound=True,
        act="sa:help-desk",
        delegation_id="consent-1",
    )
    out = await world.submit(delegated, label="wrong")
    (row,) = world.labels()
    assert out.labeler_kind == "person"
    assert (row["labeler"], row["user_id"], row["actor"], row["source_class"]) == (
        "bo@example.com",
        "bo@example.com",
        "human:Bo@example.com",
        "asserted",
    )


async def test_a_viewer_of_every_namespace_read_labels(world: World) -> None:
    world.answers(_answer_row())
    await world.submit(_auth("bo@example.com"), label="partly_correct")
    assert world.checked == [HOME, READ]
    assert world.labels()[0]["labeler"] == "bo@example.com"


CITED = [
    ("memory", READ, "refunds/window", 3, -1, 1, ""),
    ("document", HOME, "kb://acme/refunds.md", 4, 2, 1, "d-7"),
]
WINDOW = CreditItem("memory", READ, "refunds/window", 3)


@pytest.mark.parametrize("label", ["correct", "partly_correct"])
async def test_a_persons_correct_credits_the_cited_items_they_read_now(
    world: World, label: str
) -> None:
    """Against the answer's run, bound to the folded person; a document no read finds now
    is not credited."""
    world.answers(_answer_row(citations=CITED))
    await world.submit(_auth("Bo@example.com"), label=label)
    assert world.credit_checked == [READ, HOME]
    assert world.credits == [("person_label", [WINDOW], RUN, "bo@example.com")]


async def test_a_wrong_or_an_automations_label_credits_nothing(world: World) -> None:
    world.answers(_answer_row(citations=CITED))
    await world.submit(_auth("bo@example.com"), label="wrong")
    bot = _auth("sa:triage", is_service_account=True, namespaces=(HOME, READ))
    await world.submit(bot, label="correct")
    assert len(world.labels()) == 2
    assert (world.credit_checked, world.credits) == ([], [])


async def test_the_asker_credits_nothing_in_a_namespace_they_no_longer_read(
    world: World,
) -> None:
    """The asker labels without a namespace check; the credit checks each namespace."""
    world.answers(_answer_row(citations=CITED))
    world.readable = {HOME}
    world.live.add(("document", "kb://acme/refunds.md"))
    await world.submit(_auth(ASKER), label="correct")
    assert (world.checked, world.credit_checked) == ([], [READ, HOME])
    assert world.credits == [
        (
            "person_label",
            [CreditItem("document", HOME, "kb://acme/refunds.md", 4, chunk_idx=2)],
            RUN,
            ASKER,
        )
    ]


async def test_a_credit_that_fails_leaves_the_label_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed: list[tuple[str, str]] = []

    async def unreadable(*_: Any) -> set[tuple[str, str]]:
        raise RuntimeError("the store")

    monkeypatch.setattr(feedback.citation_credits, "live_items", unreadable)
    monkeypatch.setattr(
        feedback.citation_credits,
        "record_failure",
        lambda basis, error: failed.append((basis, type(error).__name__)),
    )
    world.answers(_answer_row(citations=CITED))
    out = await world.submit(_auth("bo@example.com"), label="correct")
    assert out.label == "correct" and len(world.labels()) == 1
    assert (failed, world.credits) == ([("person_label", "RuntimeError")], [])


@pytest.mark.parametrize("raises", [False, True])
async def test_a_credit_read_that_could_not_verify_a_grant_leaves_the_label_unmarked(
    world: World, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """A read beneath the credit's (the label scope of a document read) that hides a row
    because a grant could not be read, or notes a partial read (unread copy stamps),
    marks nothing: the credit does not decide the label, whose own checks passed."""

    async def unverified(org: str, namespace: str, items: Any) -> set[tuple[str, str]]:
        fail_closed.note_answered_unverified()
        degradations.partial("knowledge", "copy_stamps_unread")
        if raises:
            raise RuntimeError("the store")
        return set()

    monkeypatch.setattr(feedback.citation_credits, "live_items", unverified)
    monkeypatch.setattr(feedback.citation_credits, "record_failure", lambda *_: None)
    world.answers(_answer_row(citations=CITED))
    degradations.begin()
    await world.submit(_auth("bo@example.com"), label="correct")
    assert len(world.labels()) == 1
    assert not fail_closed.answered_unverified()
    assert degradations.current() == []


async def test_a_label_request_marked_before_its_credit_stays_marked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credit restores the mark as the label's checks left it, never clears it."""

    async def label_credits(org: str, record: Any) -> list[CreditItem]:
        assert fail_closed.answered_unverified()
        return []

    monkeypatch.setattr(feedback, "label_credits", label_credits)
    world.answers(_answer_row(citations=CITED))
    request_work.begin()
    fail_closed.note_answered_unverified()
    with _as(_auth("bo@example.com")):
        await feedback.handle_assistant_feedback_submit(
            AssistantFeedbackSubmitInput(org=ORG, run_id=RUN, label="correct")
        )
    assert fail_closed.answered_unverified()


# How each run is out of the caller's reach: its answer row, if any, what the caller
# reads, and the audience principals it holds.
OUT_OF_REACH: dict[str, tuple[list[dict[str, Any]], set[str], list[str]]] = {
    "missing": ([], {HOME, READ}, []),
    "one-read-namespace-unread": ([_answer_row()], {HOME}, []),
    "home-unread": ([_answer_row()], {READ}, []),
    "other-audience": (
        [_answer_row(audience="group:other")],
        {HOME},
        ["group:support-leads"],
    ),
}


@pytest.mark.parametrize("case", sorted(OUT_OF_REACH))
async def test_a_run_the_caller_may_not_label_answers_as_missing(world: World, case: str) -> None:
    rows, world.readable, world.held = OUT_OF_REACH[case]
    world.answers(*rows)
    with pytest.raises(NotFoundError) as refused:
        await world.submit(_auth("bo@example.com"), label="wrong")
    assert str(refused.value) == f"answer run {RUN!r} was not found"
    assert world.labels() == []
    assert request_work.row_namespace() is None


async def test_a_note_on_a_retraction_or_past_the_bound_refuses_before_any_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValidationError) as retracted:
        await world.submit(_auth(ASKER), label="retracted", note="never mind")
    assert retracted.value.extra.get("reason") == "note_on_retracted"
    monkeypatch.setattr(settings, "answer_feedback_note_chars", 5)
    with pytest.raises(ValidationError) as long:
        await world.submit(_auth(ASKER), label="wrong", note="  too long  ")
    assert (long.value.extra.get("reason"), long.value.extra.get("limit")) == (
        "note_too_long",
        5,
    )
    assert world.ch.calls == []
    # A retraction with no note is a label like any other.
    world.answers(_answer_row())
    await world.submit(_auth(ASKER), label="retracted", note="   ")
    assert world.labels()[0]["label"] == "retracted"


async def test_a_fleet_below_the_tables_migration_refuses_before_the_run_is_read(
    world: World,
) -> None:
    world.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await world.submit(_auth(ASKER), label="wrong")
    assert refused.value.extra.get("reason") == "rollout_incomplete"
    assert refused.value.extra.get("retry_after_s") == 30
    assert world.ch.calls == []
