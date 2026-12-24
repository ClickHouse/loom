"""One turn's pass: the admission pass checks it, the answering pass asks Loom and posts.

A turn in a direct conversation, the only kind the app answers in, picked again after a
lost lease, a drain or `chat-app replay` first looks for the answer an earlier attempt
posted, and settles from it instead of asking again. Both passes then run the turn's
checks (`Runner._checks`): the conversation, the person, the question, the replica's
readiness and, for a mapped person, Loom's confirmation that it acts for them. A refused
turn gets the app's own sentence, and no answer is asked for. A replica that is not
ready refuses every turn before its first Loom call, with the unavailable note. The
checks read through caches, so the answering pass repeats them without new calls, and
refuses with the same sentence when a fact changed between the passes. Only the
admission pass counts the question against its person's limit, in every attempt: the
count leaves the turn's own row out, so a turn whose earlier pass ended before or after
the count is counted once.

The answering pass asks Loom under the turn's request id, and posts nothing until the
answer is whole: its citations checked and its completion read. Every post goes through
`Runner.post`. It fences the lease first, so a replica whose lease another one took
posts nothing, and it posts only an entry of the message inventory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from loom_chat_app import admission, identity, inventory, limits, logs, metrics, sources
from loom_chat_app.adapters.base import (
    POST_TYPE,
    Adapter,
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    MessageRef,
    PlatformError,
    Posted,
    Target,
)
from loom_chat_app.admission import Refused
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import (
    AnswerResult,
    Asker,
    AskRequest,
    LoomClient,
    LoomFailure,
    Requeue,
    Retry,
    bounded,
    classify,
)
from loom_chat_app.loom_client import Final as FinalAnswer
from loom_chat_app.readiness import State as ReadinessState
from loom_chat_app.store.base import REPLAYED, Store, StoreUnavailable, Turn, posted_item

Part = Literal["answer", "progress", "stopped", "note", "chart", "pointer"]

# The reason a drain hands a turn back with. Its attempt is not counted, but it may have
# posted the answer before the drain cancelled it.
DRAINED = "drained"
# The reasons a picked turn looks for its answer post with, whatever its attempts: a
# drain does not count its attempt, and `chat-app replay` resets them.
_RESUMED_REASONS = frozenset({DRAINED, REPLAYED})
# Until a conversation can name the audience its answers are for, the app answers only
# in a direct conversation with it.
_NOT_SET_UP: Final = Refused("not_set_up", "misconfigured", "no_audience")
_TOO_LONG: Final = Refused("question_too_long", "too_long", "question_too_long")
# The outcomes `_refuse` counts in `refusals`: a turn refused for its conversation, its
# person or its length. The limits count their own refusals.
_REFUSALS: Final = frozenset({"refused", "too_long"})


@dataclass(frozen=True)
class TurnContext:
    """What a turn's checks found, in memory only: each pass builds it again."""

    kind: ConversationKind
    asker: Asker
    question_text: str  # the question as it reads now


class LeaseLost(Exception):
    """The fence found another replica's live lease on the turn."""


class Runner:
    """Runs the turns the scheduler leased, one call per turn and pass."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        store: Store,
        adapter: Adapter,
        loom: LoomClient,
        readiness: Callable[[], ReadinessState],
        *,
        holder: str,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.adapter = adapter
        self.loom = loom
        self.readiness = readiness  # the replica's readiness now (`Readiness.current`)
        self.holder = holder
        # The scheduler takes one before it leases a turn for its answering pass.
        self.slots = limits.Slots(cfg.limits.inflight_per_replica)
        self.conversations = admission.ConversationCache()
        self.grants = identity.GrantCache()

    def answer_target(self, turn: Turn) -> Target:
        """Where the turn's answer goes, and so where a resumed turn looks for it: the
        question's thread, which a question at the top of a conversation starts."""
        return Target(turn.conversation, turn.thread_key or turn.message_key)

    async def run_turn(self, turn: Turn) -> None:
        try:
            # One request id for every Loom call, note and settle of the turn, kept
            # across attempts. Set here, so the handlers below settle under it too.
            if not turn.request_id:
                rid = await self.store.set_request_id(turn.turn_id, "chat-" + secrets.token_hex(12))
                turn = dataclasses.replace(turn, request_id=rid)
            await self._attempt(turn)
        except LeaseLost:
            metrics.TURNS.add(1, {"event": "lease_lost"})  # another replica holds it
        except PlatformError as e:
            if e.retryable:
                await self._requeue(turn, "stored", counted=True, reason=e.code)
            else:
                await self.finish(turn, "failed", "error", e.code)
        except StoreUnavailable as e:
            # The lease lapses and the reaper returns the turn.
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
        except asyncio.CancelledError:
            # A drain: back to the pass it was picked for, the attempt not counted.
            await asyncio.shield(
                self._requeue(
                    turn,
                    "admitted" if turn.was == "admitted" else "stored",
                    counted=False,
                    reason=DRAINED,
                    delay_s=0,
                )
            )
            raise
        except Exception as e:  # noqa: BLE001 — one turn's failure must not stop the scheduler
            logs.error("turn_error", turn_id=turn.turn_id, error=type(e).__name__)
            await self._requeue(turn, "stored", counted=True, reason="internal")

    async def _attempt(self, turn: Turn) -> None:
        # One conversation lookup per pass, for the resume check and the checks alike: a
        # failed one is never cached, so a second would ask the platform again.
        ref = ConversationRef(turn.workspace, turn.conversation)
        info = await admission.lookup(self.adapter, ref, cache=self.conversations)
        # An earlier attempt may have posted the answer: settle from it, in either pass,
        # before any other check or note.
        resumed = turn.attempts > 1 or turn.reason in _RESUMED_REASONS
        if resumed and _in_direct(turn, info) and await self._resume(turn):
            return
        ctx = await self._checks(turn, info)
        if ctx is None:
            return
        if turn.was == "stored":
            # The admission pass: no slot and no order rule; it never asks for an answer.
            if not await self.store.mark_admitted(turn.turn_id, self.holder):
                metrics.TURNS.add(1, {"event": "lease_lost"})
            return
        await self._answer(turn, ctx)

    async def _checks(self, turn: Turn, info: ConversationInfo | None) -> TurnContext | None:
        """The turn's checks, in order, before any answer is asked for, starting from the
        pass's conversation lookup (`info`, None when it failed); None once a check
        refused or skipped the turn and settled it. The confirmation `/v1/whoami` is the
        only Loom call among them, and runs after every platform check."""
        facts = admission.admit(info)
        if isinstance(facts, Refused):
            await self._refuse(turn, facts, info.kind if info is not None else None)
            return None
        person = await self.adapter.person(turn.requester)
        decision = identity.decide(person, self.cfg.identity)
        if isinstance(decision, identity.Skip):
            await self.finish(turn, "failed", "skipped", decision.reason)
            return None
        if isinstance(decision, Refused):
            await self._refuse(turn, decision, facts.kind)
            return None
        if facts.kind != "direct":
            await self._refuse(turn, _NOT_SET_UP, facts.kind)
            return None
        asked = await self.adapter.message(MessageRef(turn.conversation, turn.message_key))
        if asked is None:  # deleted: the store never holds the question, and nothing is posted
            await self.finish(turn, "failed", "skipped", "question_gone")
            return None
        if len(asked.text) > limits.MAX_MESSAGE_CHARS:
            await self._refuse(turn, _TOO_LONG, facts.kind)
            return None
        # Counted in every admission pass: an earlier pass may have ended before its count.
        if turn.was == "stored" and not await self._within_limit(turn, facts.kind):
            return None
        if not await self._ready(turn, facts.kind):
            return None
        if isinstance(decision, identity.Mapped):
            confirmed = await identity.confirm_grant(
                decision,
                self.loom,
                self.grants,
                request_id=turn.request_id,
                required=self.cfg.identity.required_grant,
            )
            if isinstance(confirmed, Retry):
                await self._requeue(
                    turn, "stored", counted=True, reason=confirmed.reason, delay_s=confirmed.after_s
                )
                return None
            if isinstance(confirmed, Refused):
                if confirmed.entry == "unavailable":  # the app's side, never the person's
                    logs.error(
                        "grant_check_failed",
                        turn_id=turn.turn_id,
                        request_id=turn.request_id,
                        reason=confirmed.reason,
                    )
                await self._refuse(turn, confirmed, facts.kind)
                return None
        return TurnContext(facts.kind, _asker(decision), asked.text)

    async def _ready(self, turn: Turn, kind: ConversationKind) -> bool:
        """Whether the replica is ready. A replica that is not refuses the turn with the
        unavailable note, settling it with the first failing check as the reason, so no
        question is asked while Loom's trust, its acting-for or the app's token is
        broken."""
        failures = self.readiness().failures
        if not failures:
            return True
        unavailable = Refused("unavailable", "error", failures[0].name)
        await self._refuse(turn, unavailable, kind)
        logs.error(
            "not_ready_refusal",
            turn_id=turn.turn_id,
            request_id=turn.request_id,
            checks=[f.name for f in failures],
        )
        return False

    async def _within_limit(self, turn: Turn, kind: ConversationKind) -> bool:
        """Whether the question is within its person's limit. Past it, the first question
        in the window gets the notice and the limited mark, a later one only the mark,
        and the turn settles `rate_limited`: it is never answered later, so a failed note
        or mark still refuses it."""
        per_person = self.cfg.limits.per_person
        verdict = await self.store.per_person(
            turn, questions=per_person.questions, window_s=per_person.window_s
        )
        if verdict == "ok":
            return True
        try:
            if verdict == "notice":
                vars = {
                    "questions": str(per_person.questions),
                    "window_s": str(per_person.window_s),
                }
                target = self.answer_target(turn)
                await self.post(turn, target, "per_person_notice", vars, part="note", kind=kind)
            ref = MessageRef(turn.conversation, turn.message_key)
            await self.adapter.mark(ref, self.cfg.ui.marks.limited)
        except PlatformError as e:
            logs.warning("limit_signal_failed", turn_id=turn.turn_id, error=e.code)
        reason = "limited_notice" if verdict == "notice" else "per_person"
        if await self.finish(turn, "failed", "rate_limited", reason):
            metrics.REFUSALS.add(1, {"reason": reason})
        return False

    async def _refuse(self, turn: Turn, refused: Refused, kind: ConversationKind | None) -> None:
        """Post the refusal's entry and settle the turn with its outcome and reason."""
        vars = self._vars(refused.entry, turn)
        await self.post(turn, self.answer_target(turn), refused.entry, vars, part="note", kind=kind)
        if await self.finish(turn, "failed", refused.outcome, refused.reason):
            if refused.outcome in _REFUSALS:
                metrics.REFUSALS.add(1, {"reason": refused.reason})

    def _vars(self, entry: str, turn: Turn) -> dict[str, str]:
        """The vars a note's entry fills, of those every note may name."""
        known = {
            "help": inventory.help_text(self.cfg.ui.help_pointer),
            "request_id": turn.request_id,
        }
        return {name: known[name] for name in inventory.var_names(entry)}

    async def expire(self, turn: Turn) -> None:
        """Refuse a turn whose wait for a slot ran out, leased by `expire_queued`: the
        asker reads `busy`, and the turn is never answered late."""
        try:
            await self._busy(turn, self._known_kind(turn))
        except LeaseLost:
            metrics.TURNS.add(1, {"event": "lease_lost"})

    async def _busy(self, turn: Turn, kind: ConversationKind | None) -> None:
        try:
            vars = self._vars("busy", turn)
            await self.post(turn, self.answer_target(turn), "busy", vars, part="note", kind=kind)
        except PlatformError as e:
            logs.warning("limit_signal_failed", turn_id=turn.turn_id, error=e.code)
        if await self.finish(turn, "failed", "rate_limited", "queue_wait"):
            metrics.REFUSALS.add(1, {"reason": "queue_wait"})

    def _known_kind(self, turn: Turn) -> ConversationKind | None:
        """The conversation's kind as admission last read it, if it still holds it."""
        info = self.conversations.get(ConversationRef(turn.workspace, turn.conversation))
        return info.kind if info is not None else None

    async def _answer(self, turn: Turn, ctx: TurnContext) -> None:
        """The answering pass, under a slot, after the requester's earlier turns in the
        thread ended."""
        target = self.answer_target(turn)
        req = AskRequest(ctx.question_text, (), turn.turn_id, turn.request_id, ctx.asker, {})
        try:
            answer = await self._whole_answer(req)
        except LoomFailure as f:
            await self._failed(turn, target, f, ctx.kind)
            return
        if not answer.text.strip():
            vars = {"request_id": turn.request_id}
            await self.post(turn, target, "unavailable", vars, part="note", run_id=answer.run_id)
            await self.finish(turn, "failed", "error", "empty_answer", run_id=answer.run_id)
            return
        text, listed = sources.number(answer.text, answer.citations)
        vars = {"answer": text, "omitted": "", "sources": listed}
        if inventory.render(self.adapter, "answer", vars).omitted:
            vars["omitted"] = inventory.OMITTED
        await self.post(turn, target, "answer", vars, part="answer", run_id=answer.run_id)
        await self.finish(turn, "posted", answer.outcome or "ok", "", run_id=answer.run_id)

    async def _whole_answer(self, req: AskRequest) -> AnswerResult:
        """Loom's answer once its stream ended; nothing before that is posted."""
        answer = None
        async for event in self.loom.answer(req):
            if isinstance(event, FinalAnswer):
                answer = event.answer
        if answer is None:
            raise LoomFailure.empty(req)
        return answer

    async def _failed(
        self, turn: Turn, target: Target, f: LoomFailure, kind: ConversationKind
    ) -> None:
        if f.code == "ANSWER_ALREADY_STARTED":
            metrics.LOOM_DUPLICATES.add(1, {"reason": bounded(f.reason)})
            # It ended: posted by whoever ran it, or lost on the way.
            if f.reason == "completed" and await self._resume(turn, run_id=f.run_id):
                return
        act = classify(
            f,
            help_pointer=self.cfg.ui.help_pointer,
            lease_ttl_s=self.cfg.store.lease_ttl_s,
            backoff_s=self._backoff(turn),
        )
        if isinstance(act, Retry):
            await self._requeue(
                turn, "stored", counted=True, reason=act.reason, delay_s=act.after_s
            )
            return
        if isinstance(act, Requeue):
            await self._overloaded(turn, act, kind)
            return
        if act.entry == "unavailable":
            logs.warning(
                "loom_failed", turn_id=turn.turn_id, request_id=turn.request_id, error=f.code
            )
        await self.post(turn, target, act.entry, act.vars, part="note", run_id=f.run_id, kind=kind)
        settled = await self.finish(turn, "failed", act.outcome, act.reason, run_id=f.run_id)
        if settled and act.outcome == "misconfigured":  # once per turn, as it settles
            metrics.MISCONFIGURED_TURNS.add(1, {"reason": act.reason})
        if settled and act.entry == "revoked":
            metrics.REFUSALS.add(1, {"reason": act.reason})

    async def _overloaded(self, turn: Turn, act: Requeue, kind: ConversationKind) -> None:
        """Loom had no room: wait again with the attempt not counted, the turn's wait for
        a slot kept, or `busy` once the retry would end past `limits.queue_wait_s`."""
        kept = await self.store.requeue_kept(
            turn.turn_id,
            self.holder,
            retry_after_s=act.after_s,
            queue_wait_s=self.cfg.limits.queue_wait_s,
            reason=act.reason,
        )
        if kept:
            metrics.TURNS.add(1, {"event": "requeued"})
            metrics.REQUEUED.add(1, {"reason": act.reason})
            return
        await self._busy(turn, kind)

    async def _resume(self, turn: Turn, *, run_id: str = "") -> bool:
        """Settle from the answer an earlier attempt posted; True when the turn settled.
        Only posts of the part "answer" at the answer target count, so a note is never
        taken for the answer."""
        found = await self.adapter.find_post(self.answer_target(turn), turn.turn_id)
        if not found:
            return False
        for post in found:  # a kill may have come between the post and its record
            await self.store.add_posted(turn.turn_id, _item(post.posted, "answer"))
        await self.finish(turn, "posted", "ok", "found_post", run_id=run_id)
        return True

    async def post(
        self,
        turn: Turn,
        target: Target,
        entry_id: str,
        vars: Mapping[str, str],
        *,
        part: Part,
        run_id: str = "",
        kind: ConversationKind | None = None,
    ) -> Posted | None:
        """The one place a running turn posts: the fence, the inventory entry rendered
        for the adapter, the post with the metadata that marks it as the app's, then its
        record in `marks.posted`. A `private` entry is a reply in the question's thread
        of a direct conversation (`kind`; when unknown, the turn's event kind tells), and
        elsewhere a message only the asker sees, which carries no metadata, is not
        recorded and returns None."""
        if not await self.store.fence(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
            raise LeaseLost(turn.turn_id)
        payload = inventory.render(self.adapter, entry_id, vars)
        direct = kind == "direct" if kind is not None else turn.event_kind == "direct"
        if payload.place == "private" and not direct:
            await self.adapter.post_private(target, turn.requester, payload)
            return None
        metadata = {"type": POST_TYPE, "run_id": run_id, "turn_id": turn.turn_id, "part": part}
        posted = await self.adapter.post(target, payload, metadata=metadata)
        if part != "progress":
            await self.store.add_posted(turn.turn_id, _item(posted, part))
        return posted

    async def finish(
        self,
        turn: Turn,
        state: Literal["posted", "failed"],
        outcome: str,
        reason: str,
        *,
        run_id: str = "",
        marks: Mapping[str, Any] | None = None,
    ) -> bool:
        """End the turn under its request id; False when the lease was lost or the store
        could not be reached, in which case the reaper returns the turn and its next
        attempt resumes it."""
        try:
            settled = await self.store.settle(
                turn.turn_id,
                self.holder,
                state=state,
                outcome=outcome,
                reason=reason,
                run_id=run_id,
                request_id=turn.request_id,
                marks=marks or {},
            )
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
            return False
        metrics.TURNS.add(1, {"event": state if settled else "lease_lost"})
        if settled:
            metrics.ANSWERS.add(1, {"outcome": outcome, "reason": reason})
        logs.info(
            "turn_settled" if settled else "lease_lost",
            turn_id=turn.turn_id,
            state=state,
            attempts=turn.attempts,
            outcome=outcome,
            reason=reason,
            run_id=run_id,
            request_id=turn.request_id,
            latency_ms=int((datetime.now(UTC) - turn.posted_at).total_seconds() * 1000),
        )
        return settled

    async def maintain(self) -> None:
        """The reaper pass: lapsed leases back to `stored`, or `dead` at the limit."""
        for turn_id, state in await self.store.reap(self.cfg.store.max_attempts):
            if state == "dead":
                logs.warning("turn_dead", turn_id=turn_id, reason="max_attempts")

    async def _requeue(
        self,
        turn: Turn,
        to: Literal["stored", "admitted"],
        *,
        counted: bool,
        reason: str,
        delay_s: float | None = None,
    ) -> None:
        """Release the turn for a later attempt. An unreachable store leaves the turn
        to the reaper."""
        try:
            state = await self.store.requeue(
                turn.turn_id,
                self.holder,
                to=to,
                counted=counted,
                delay_s=self._backoff(turn) if delay_s is None else delay_s,
                reason=reason,
                max_attempts=self.cfg.store.max_attempts,
            )
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
            return
        if state is None:
            metrics.TURNS.add(1, {"event": "lease_lost"})
        elif state == "dead":
            logs.warning("turn_dead", turn_id=turn.turn_id, attempts=turn.attempts, reason=reason)
        else:
            metrics.TURNS.add(1, {"event": "requeued"})

    @staticmethod
    def _backoff(turn: Turn) -> float:
        return float(min(60, 5 * 2 ** max(turn.attempts - 1, 0)))


def _in_direct(turn: Turn, info: ConversationInfo | None) -> bool:
    """Whether the turn is in a direct conversation, the only kind an answer is posted
    in, so no other kind's thread is read for one. When the lookup failed, the turn's
    event kind tells, as in `Runner.post`: a direct event comes only from a conversation
    of the asker and the app, so an answer an earlier attempt posted is still found."""
    return info.kind == "direct" if info is not None else turn.event_kind == "direct"


def _asker(decision: identity.Mapped | identity.Automation | identity.Unmapped) -> Asker:
    if isinstance(decision, identity.Mapped):
        return Asker("person", decision.subject)
    if isinstance(decision, identity.Automation):
        return Asker("automation")
    return Asker("unmapped", platform_user=decision.platform_user)


def _item(posted: Posted, part: str) -> dict[str, str]:
    return posted_item(posted.conversation, posted.key, posted.kind, part)
