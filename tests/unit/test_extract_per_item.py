"""A capture (`memory.set_from_messages`) that per-item reads attribute: it is extracted
in the request whether the flag or the operator's allowlist sends it to the queue, after
the windows its caller queued for the session; reads that are held, too many or past the
kept limit, a fleet not yet ready, and a review that would hold its facts refuse it before
the queue, the model call or the evidence write; and an unattributed deferred capture
reads only its item reads before its queue row."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    DerivationPendingError,
    LabelTooWideError,
    LoomServerError,
    OverloadedError,
    PerItemLabelOverLimitError,
    ValidationError,
    handler_failure_detail,
)
from server.core.label_scope import ItemRef
from server.memory.app.extract import handler as X
from server.memory.app.labels import Attribution
from server.memory.domain import review_policy
from server.memory.domain.labels import Claims, ItemEntry, ItemEvidence, LabelSet, principal_of
from server.memory.domain.review_policy import NamespaceRules
from server.memory.domain.run_reads import BeginRow
from server.memory.store import review_gate
from tests.unit.test_extract_defer_allowlist import _inp, _set


class _Inline(Exception):
    """The request went on past the queue."""


def _answered(e: LoomServerError) -> dict[str, Any]:
    """`e`'s body as HTTP answers it from the handler of `memory.set_from_messages`, an op
    that is not idempotent."""
    from server.memory.api.ops_bulk import memory_set_from_messages

    idempotent = memory_set_from_messages.idempotent
    body: dict[str, Any] = handler_failure_detail(e.to_detail(), e.status_code, idempotent)
    return body


def _attribution(apart: bool, user_id: str) -> Attribution:
    """What `labels.attribution_of` answers for a call whose facts are stored apart, under
    `user_id`, with a label that carries an item set, or for one whose facts are not."""
    return Attribution(LabelSet((), (), "person", "person", item_set_id=int(apart)), user_id)


def _waiting(answer: bool, asked: list[tuple[str, ...]] | None = None) -> Any:
    """`extraction_queue.session_waiting`, answering `answer` and noting each identity with
    the enqueuer last."""

    async def session_waiting(*identity: str, enqueued_by: str) -> bool:
        if asked is not None:
            asked.append((*identity, enqueued_by))
        return answer

    return session_waiting


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("attributed", [False, True])
@pytest.mark.parametrize("defer", [True, False], ids=["flag", "allowlist"])
async def test_a_request_per_item_reads_attribute_is_served_inline(
    monkeypatch: pytest.MonkeyPatch, defer: bool, attributed: bool
) -> None:
    """The queue's replay holds no token to attribute the write to the request's reads."""
    _set(monkeypatch, "supportbot")

    async def attribute(ctx: Any) -> Attribution:
        return _attribution(attributed, "p1")  # kept under its person

    async def _enqueue(inp: Any, *, scope: Any, rule_agent: str = "") -> str:
        return "q-1"

    async def inline(*_a: Any) -> str:
        raise _Inline

    monkeypatch.setattr(X.labels, "attribution_of", attribute)
    monkeypatch.setattr("server.memory.app.extraction_queue.enqueue", _enqueue)
    monkeypatch.setattr("server.memory.app.extraction_queue.session_waiting", _waiting(False))
    monkeypatch.setattr("server.memory.app.extraction_policy.effective", inline)
    sent = _inp(per_item_outcome="kept", **({"defer": True} if defer else {}))
    if attributed:
        with pytest.raises(_Inline):
            await X.handle_memory_set_from_messages(sent)
    else:
        out = await X.handle_memory_set_from_messages(sent)
        assert (out.deferred, out.deferred_by) == (True, "flag" if defer else "allowlist")


BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


def _entry(n: int) -> ItemEntry:
    """A read of the restricted item `n`, recorded under the bot's token run."""
    return ItemEntry(
        ItemRef("acl-1", f"https://docs.example.com/{n}"), "", "", "", datetime(2026, 1, 1), "k"
    )


def _read_before_anything(monkeypatch: pytest.MonkeyPatch, found: ItemEvidence) -> list[str]:
    """The bot's request read `found`; the queue, the read of the operator's extraction
    policy, which comes before the model call, and the evidence write record that they
    ran, and fail."""
    _set(monkeypatch, "")
    ran: list[str] = []

    async def item_reads(*_: Any) -> ItemEvidence:
        return found

    def ran_step(name: str) -> Any:
        def step(*_: Any, **__: Any) -> Any:
            ran.append(name)
            raise AssertionError(name)

        return step

    monkeypatch.setattr(X.labels.run_reads, "principal", lambda _auth: BOT)
    monkeypatch.setattr(X.labels, "_item_reads", item_reads)
    monkeypatch.setattr("server.memory.app.extraction_queue.enqueue", ran_step("queue"))
    monkeypatch.setattr("server.memory.app.extraction_queue.session_waiting", _waiting(False))
    monkeypatch.setattr("server.memory.app.extraction_policy.effective", ran_step("policy"))
    monkeypatch.setattr(X, "_source_evidence_ids", ran_step("evidence"))
    return ran


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize(
    ("held", "retryable"),
    [
        (ItemEvidence(incomplete=True), False),
        (ItemEvidence(mirror_without_items=("acl-1",)), False),
        (ItemEvidence(identity_incomplete=True), True),
    ],
    ids=["run lost item reads", "mirror read without items", "identity lost item reads"],
)
@pytest.mark.parametrize("defer", [True, False], ids=["flag", "inline"])
async def test_held_item_reads_refuse_before_anything_is_queued_or_stored(
    monkeypatch: pytest.MonkeyPatch, held: ItemEvidence, retryable: bool, defer: bool
) -> None:
    """Fails when a capture whose item reads are not all recorded is queued, asks the model
    or starts its evidence write before it is refused: a resend of the refused call would
    store its turns again and pay for the model again. It is held 503
    `derivation_pending` first, and since nothing is stored its body says `retryable:
    true`, though the op is not idempotent, unless reads a run lost hold it for good."""
    ran = _read_before_anything(monkeypatch, held)
    with pytest.raises(DerivationPendingError) as e:
        await X.handle_memory_set_from_messages(_inp(defer=defer))
    assert (_answered(e.value)["retryable"], ran) == (retryable, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize(
    ("found", "refusal", "cause"),
    [
        (ItemEvidence(entries=(_entry(1),), truncated=True), LabelTooWideError, "reads"),
        (ItemEvidence(entries=(_entry(1), _entry(2))), PerItemLabelOverLimitError, "kept_limit"),
    ],
    ids=["more reads than one read holds", "past the kept limit"],
)
@pytest.mark.parametrize("defer", [True, False], ids=["flag", "inline"])
async def test_reads_that_refuse_every_fact_refuse_before_anything_is_queued_or_stored(
    monkeypatch: pytest.MonkeyPatch,
    found: ItemEvidence,
    refusal: type[ValidationError],
    cause: str,
    defer: bool,
) -> None:
    """Fails when a capture whose reads refuse each fact it would extract asks the model or
    starts its evidence write, so that every resend pays for the model and stores the turns
    again only to refuse every fact: it answers the facts' 422 first."""
    from server.settings import settings

    async def ready() -> bool:
        return True

    ran = _read_before_anything(monkeypatch, found)
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    monkeypatch.setattr(X.labels, "per_item_ready", ready)
    with pytest.raises(refusal) as e:
        await X.handle_memory_set_from_messages(_inp(defer=defer))
    assert e.value.to_detail()["cause"] == cause and ran == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_attributed_capture_waits_for_the_fleet_before_anything_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a capture an item entry attributes reaches the model or the evidence
    write while not every live replica stores rows carrying items: it answers 503
    `rollout_incomplete` first, as its write would, with `retryable: true`, since nothing
    is stored."""

    async def not_ready() -> bool:
        return False

    ran = _read_before_anything(monkeypatch, ItemEvidence(entries=(_entry(1),)))
    monkeypatch.setattr(X.labels, "per_item_ready", not_ready)
    with pytest.raises(OverloadedError) as e:
        await X.handle_memory_set_from_messages(_inp())
    body = _answered(e.value)
    assert (body["reason"], body["retryable"], ran) == ("rollout_incomplete", True, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_attributed_capture_held_for_review_is_refused_before_anything_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a capture held for its writer's review (`proposed`) that per-item reads
    attribute is queued or reaches the model or the evidence write: each of its facts would
    be stored apart, which nothing held for review is, so every resend would pay for the
    model and store the turns again to hold no fact. It answers 403 `review_required`
    first."""

    async def attributed(_ctx: Any) -> Attribution:
        return _attribution(True, "-")

    async def own(*_: Any) -> bool:
        return True

    ran = _read_before_anything(monkeypatch, ItemEvidence())
    monkeypatch.setattr(X.labels, "attribution_of", attributed)
    monkeypatch.setattr("server.memory.app.capture_review.own", own)
    with pytest.raises(AuthInsufficientError) as e:
        await X.handle_memory_set_from_messages(_inp(proposed=True, session_id="s1", defer=True))
    assert e.value.to_detail()["reason"] == "review_required" and ran == []
    assert "your review" in e.value.message
    assert "Keep the capture private with all source references" in e.value.message
    assert "without proposed" not in e.value.message


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize(
    ("stored_under", "rule", "refused"),
    [
        ("-", review_policy.INDEPENDENT, True),
        ("-", "", False),
        ("p1", review_policy.INDEPENDENT, False),
    ],
    ids=["namespace-wide under the rule", "no rule", "kept under its person"],
)
async def test_an_attributed_capture_the_review_rule_holds_is_refused_before_anything_is_stored(
    monkeypatch: pytest.MonkeyPatch, stored_under: str, rule: str, refused: bool
) -> None:
    """Fails when a namespace-wide capture by a writer the target's review rule covers,
    whose facts per-item reads store apart, is extracted: `memory.set` refuses each such
    fact 403 `review_required`, since nothing stored apart is held for review, so every
    resend would pay for the model and store the turns again to store no fact. It answers
    that 403 first. One whose facts are kept under their person, or that no rule covers,
    is extracted in the request."""

    async def attributed(_ctx: Any) -> Attribution:
        return _attribution(True, stored_under)

    async def read(_ch: Any, _org: str, namespaces: Any) -> dict[str, NamespaceRules]:
        return {n: NamespaceRules(rule) for n in namespaces}

    ran = _read_before_anything(monkeypatch, ItemEvidence())
    monkeypatch.setattr(X.labels, "attribution_of", attributed)
    monkeypatch.setattr(review_gate, "_writer", lambda: "sa:bot")
    monkeypatch.setattr(review_gate, "read", read)
    if refused:
        with pytest.raises(AuthInsufficientError) as e:
            await X.handle_memory_set_from_messages(_inp(defer=True))
        assert e.value.to_detail()["reason"] == "review_required" and ran == []
        assert "namespace admin" in e.value.message
        assert "Keep the capture private with all source references" in e.value.message
        assert "check source access" in e.value.message
        assert "under a user or a session" not in e.value.message
    else:  # the read of the operator's policy comes before the model call
        with pytest.raises(AssertionError, match="policy"):
            await X.handle_memory_set_from_messages(_inp(defer=True))


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("waiting", [True, False], ids=["window waiting", "queue drained"])
@pytest.mark.parametrize("defer", [True, False], ids=["flag", "allowlist"])
async def test_an_attributed_capture_sent_to_the_queue_waits_for_its_session_s_queued_windows(
    monkeypatch: pytest.MonkeyPatch, waiting: bool, defer: bool
) -> None:
    """Fails when a capture sent to the queue that per-item reads attribute, which is
    extracted in the request, reaches the model or the evidence write while an earlier
    window its caller queued for the session still waits in the queue: its facts would
    land before that window's, against which they are compared. It answers 503
    `windows_queued`, retryable after the queue's cadence, first; once the queue holds
    none it is extracted. Only the caller's own windows are asked for: another principal's
    would tell the caller whether that session has any."""
    from server.settings import settings

    async def attributed(_ctx: Any) -> Attribution:
        return _attribution(True, "p1")

    asked: list[tuple[str, ...]] = []
    ran = _read_before_anything(monkeypatch, ItemEvidence())
    _set(monkeypatch, "supportbot")
    monkeypatch.setattr(X.labels, "attribution_of", attributed)
    monkeypatch.setattr("server.memory.app.provenance.writer_actor", lambda: "process:sa:x")
    monkeypatch.setattr(
        "server.memory.app.extraction_queue.session_waiting", _waiting(waiting, asked)
    )
    sent = _inp(user_id="p1", session_id="s1", **({"defer": True} if defer else {}))
    if waiting:
        with pytest.raises(OverloadedError) as e:
            await X.handle_memory_set_from_messages(sent)
        detail = e.value.to_detail()
        assert (detail["reason"], detail["retryable"], ran) == ("windows_queued", True, [])
        assert e.value.extra["retry_after_s"] == settings.extraction_queue_interval_seconds
    else:  # the read of the operator's policy comes before the model call
        with pytest.raises(AssertionError, match="policy"):
            await X.handle_memory_set_from_messages(sent)
    assert asked == [("o", "n", "supportbot", "p1", "s1", "process:sa:x")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("unread", ["review rule", "queue"])
async def test_an_attributed_capture_whose_review_rule_or_queue_is_unread_is_retryable(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a backend failure of a read an attributed capture makes before anything is
    stored, its writer's review rule or its session's queued windows, answers `retryable:
    false`, as a 5xx of this op that follows a write does: a session's last window, which
    has no cursor to roll back, would not be sent again. Nothing is stored yet, so it says
    `retryable: true`."""

    async def attributed(_ctx: Any) -> Attribution:
        return _attribution(True, "-")

    async def no_rule(_ch: Any, _org: str, namespaces: Any) -> dict[str, NamespaceRules]:
        return {n: NamespaceRules("") for n in namespaces}

    async def failed(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("unreachable")

    ran = _read_before_anything(monkeypatch, ItemEvidence())
    monkeypatch.setattr(X.labels, "attribution_of", attributed)
    monkeypatch.setattr(review_gate, "_writer", lambda: "sa:bot")
    monkeypatch.setattr(review_gate, "read", failed if unread == "review rule" else no_rule)
    if unread == "queue":
        monkeypatch.setattr("server.memory.app.extraction_queue.session_waiting", failed)
    with pytest.raises(LoomServerError) as e:
        await X.handle_memory_set_from_messages(_inp(defer=True))
    body = _answered(e.value)
    assert (e.value.status_code, body["retryable"], ran) == (503, True, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_attributed_capture_sent_inline_does_not_ask_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an attributed capture its caller sent inline reads the queue: the caller
    chose to extract it in the request, as an unattributed inline call is."""

    async def attributed(_ctx: Any) -> Attribution:
        return _attribution(True, "p1")

    asked: list[tuple[str, ...]] = []
    _read_before_anything(monkeypatch, ItemEvidence())
    monkeypatch.setattr(X.labels, "attribution_of", attributed)
    monkeypatch.setattr("server.memory.app.extraction_queue.session_waiting", _waiting(True, asked))
    with pytest.raises(AssertionError, match="policy"):
        await X.handle_memory_set_from_messages(_inp(user_id="p1", session_id="s1"))
    assert asked == []


@pytest.mark.asyncio
async def test_a_label_set_the_turns_cannot_store_first_is_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an attributed call whose label set cannot be stored before its turns
    answers `retryable: false`, as a 5xx of this op that follows a write does, or stores a
    turn first: its chunks would carry a label no read of the shadow serves, and a
    session's last window, which has no cursor to roll back, would not be sent again."""

    async def pending(*_: Any, **__: Any) -> None:
        raise DerivationPendingError("label state unread")

    async def every_build(_migration: int) -> bool:
        return True

    monkeypatch.setattr(X.labels, "record_write", pending)
    monkeypatch.setattr(X.instances, "fleet_at_cached", every_build)
    with pytest.raises(DerivationPendingError) as e:
        await X._turns(_inp(session_id="s1"), _attribution(True, "p1"))
    body = _answered(e.value)
    assert (e.value.status_code, body["retryable"]) == (503, True)


class _RunRecords:
    """A run record store holding the run `r1` of the bot's family and no read: it notes
    each statement as its kind and the keys it reads."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, ...]] = []

    async def begin_of(self, org: str, key: str) -> BeginRow | None:
        self.statements.append(("begin", key))
        return BeginRow(BOT.family, datetime(2026, 1, 1)) if key == "run:r1" else None

    async def read_level(self, org: str, keys: Any, limit: int, since: Any) -> list[Any]:
        self.statements.append(("level", *keys))
        return []

    async def incomplete_of(self, org: str, keys: Any, limit: int, since: Any) -> set[Any]:
        self.statements.append(("markers", *keys))
        return set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_unattributed_deferred_capture_reads_its_item_reads_alone_before_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bot's `defer: true` capture that no per-item read attributes sends any
    statement before its queue row beyond its item reads, each read once: its run's begin
    row, level and markers, and its token run's level and markers, with its writer identity
    key. The review rule and the queue's session read are an attributed capture's alone."""
    from server.auth.jwt import AuthInfo
    from server.memory.app import run_reads
    from server.observability import run_context
    from server.operations.base import Role
    from server.settings import settings

    records = _RunRecords()
    sent = records.statements

    def noted(name: str) -> Any:
        async def step(*_: Any, **__: Any) -> Any:
            sent.append((name,))
            return "q-1"

        return step

    auth = AuthInfo(
        BOT.subject, "o", ("n",), (Role.WRITER,), token_id=BOT.token_id, is_service_account=True
    )
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(run_reads, "_reads", lambda: records)
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    monkeypatch.setattr(review_gate, "writer_rule", noted("review rule"))
    monkeypatch.setattr("server.memory.app.extraction_queue.session_waiting", noted("session"))
    monkeypatch.setattr("server.memory.app.extraction_queue.enqueue", noted("enqueue"))
    run_reads._families.clear()  # the run's family is read, not served from another test
    try:
        with X.labels.one_call():
            out = await X._set_from_messages(_inp(defer=True), "", False, False)
    finally:
        run_reads._families.clear()
    token = ("tok:jti-x::", "wid:bot:sa:x")
    assert out.deferred is True and sent[-1] == ("enqueue",)
    assert sorted(sent[:-1]) == sorted(
        [("begin", "run:r1"), ("level", "run:r1"), ("markers", "run:r1")]
        + [("level", *token), ("markers", *token)]
    )
