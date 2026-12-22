"""One turn's pass: the admission pass checks it, the answering pass asks Loom and posts.

A turn picked again after a lost lease, a drain or `chat-app replay` first looks for the
answer an earlier attempt posted, and settles from it instead of asking again. The
answering pass asks Loom acting for the person who posted, under the turn's request id,
and posts nothing until the answer is whole: its citations checked and its completion
read. Every post goes through `Runner.post`. It fences the lease first, so a replica
whose lease another one took posts nothing, and it posts only an entry of the message
inventory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from loom_chat_app import identity, inventory, logs, metrics, sources
from loom_chat_app.adapters.base import (
    POST_TYPE,
    Adapter,
    MessageRef,
    PlatformError,
    Posted,
    Target,
)
from loom_chat_app.admission import Admission, Refuse
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import (
    AnswerResult,
    AskRequest,
    Final,
    LoomClient,
    LoomFailure,
    Retry,
    bounded,
    classify,
)
from loom_chat_app.store.base import REPLAYED, Store, StoreUnavailable, Turn, posted_item

Part = Literal["answer", "progress", "stopped", "note", "chart", "pointer"]

# The reason a drain hands a turn back with. Its attempt is not counted, but it may have
# posted the answer before the drain cancelled it.
DRAINED = "drained"
# The reasons a picked turn looks for its answer post with, whatever its attempts: a
# drain does not count its attempt, and `chat-app replay` resets them.
_RESUMED_REASONS = frozenset({DRAINED, REPLAYED})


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
        admission: Admission,
        *,
        holder: str,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.adapter = adapter
        self.loom = loom
        self.admission = admission
        self.holder = holder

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
        # An earlier attempt may have posted the answer: settle from it, in either pass,
        # before any check or note.
        if (turn.attempts > 1 or turn.reason in _RESUMED_REASONS) and await self._resume(turn):
            return
        if turn.event_kind != "direct":
            await self.finish(turn, "failed", "skipped", "not_direct")
            return
        if turn.was == "stored":
            await self._admit(turn)
            return
        await self._answer(turn)

    async def _answer(self, turn: Turn) -> None:
        """The answering pass, after the requester's earlier turns in the thread ended."""
        target = self.answer_target(turn)
        asker = identity.asker_for(await self.adapter.person(turn.requester))
        if isinstance(asker, identity.Refused):
            vars = {"help": inventory.help_text(self.cfg.ui.help_pointer)}
            await self.post(turn, target, asker.entry, vars, part="note")
            await self.finish(turn, "failed", "refused", asker.reason)
            return
        asked = await self.adapter.message(MessageRef(turn.conversation, turn.message_key))
        if asked is None:  # deleted: the store never holds the question, and nothing is posted
            await self.finish(turn, "failed", "skipped", "question_gone")
            return
        req = AskRequest(asked.text, (), turn.turn_id, turn.request_id, asker, {})
        try:
            answer = await self._whole_answer(req)
        except LoomFailure as f:
            await self._failed(turn, target, f)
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
            if isinstance(event, Final):
                answer = event.answer
        if answer is None:
            raise LoomFailure.empty(req)
        return answer

    async def _admit(self, turn: Turn) -> None:
        """The admission pass: no slot and no order rule; it never asks Loom."""
        verdict = await self.admission.admit(turn)
        if isinstance(verdict, Refuse):
            await self.finish(turn, "failed", verdict.outcome, verdict.reason)
            return
        if not await self.store.mark_admitted(turn.turn_id, self.holder):
            metrics.TURNS.add(1, {"event": "lease_lost"})

    async def _failed(self, turn: Turn, target: Target, f: LoomFailure) -> None:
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
        if act.entry == "unavailable":
            logs.warning(
                "loom_failed", turn_id=turn.turn_id, request_id=turn.request_id, error=f.code
            )
        await self.post(turn, target, act.entry, act.vars, part="note", run_id=f.run_id)
        settled = await self.finish(turn, "failed", act.outcome, act.reason, run_id=f.run_id)
        if settled and act.outcome == "misconfigured":  # once per turn, as it settles
            metrics.MISCONFIGURED_TURNS.add(1, {"reason": act.reason})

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
    ) -> Posted:
        """The one place a running turn posts: the fence, the inventory entry rendered
        for the adapter, the post with the metadata that marks it as the app's, then its
        record in `marks.posted`."""
        if not await self.store.fence(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
            raise LeaseLost(turn.turn_id)
        payload = inventory.render(self.adapter, entry_id, vars)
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


def _item(posted: Posted, part: str) -> dict[str, str]:
    return posted_item(posted.conversation, posted.key, posted.kind, part)
