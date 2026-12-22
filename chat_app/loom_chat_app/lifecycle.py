"""One turn's pass: the admission pass checks it, the answering pass asks Loom and posts.

A turn picked again after a lost lease, a drain or `chat-app replay` first looks for the
answer an earlier attempt posted, and settles from it instead of asking again. Every post
goes through `Runner.post`. It fences the lease first, so a replica whose lease another
one took posts nothing, and it posts only an entry of the message inventory.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, Literal

from loom_chat_app import inventory, logs, metrics
from loom_chat_app.adapters.base import Adapter, MessageRef, PlatformError, Posted, Target
from loom_chat_app.admission import Admission, Refuse
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import Asker, AskRequest, Final, LoomClient, LoomFailure
from loom_chat_app.renderer import ir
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
        """Where the turn's answer goes, and so where a resumed turn looks for it."""
        return Target(turn.conversation, turn.thread_key)

    async def run_turn(self, turn: Turn) -> None:
        try:
            try:
                await self._attempt(turn)
            except LoomFailure as f:
                await self._failed(turn, f)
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
        if turn.was == "stored":
            await self._admit(turn)
            return
        # The answering pass, after the requester's earlier turns in the thread ended.
        asked = await self.adapter.message(MessageRef(turn.conversation, turn.message_key))
        if asked is None:  # deleted: the store never holds the question
            await self.finish(turn, "failed", "no_answer", "question_gone")
            return
        req = AskRequest(asked.text, (), turn.turn_id, turn.request_id, Asker("app"), {})
        answer = None
        async for event in self.loom.answer(req):
            if isinstance(event, Final):
                answer = event.answer
        if answer is None:
            raise LoomFailure.empty(req)
        await self.post(
            turn,
            self.answer_target(turn),
            "answer",
            {"answer": answer.text},
            part="answer",
            run_id=answer.run_id,
        )
        await self.finish(
            turn,
            "posted",
            answer.outcome or "ok",
            "",
            run_id=answer.run_id,
            request_id=answer.request_id,
        )

    async def _admit(self, turn: Turn) -> None:
        """The admission pass: no slot and no order rule; it never asks Loom."""
        verdict = await self.admission.admit(turn)
        if isinstance(verdict, Refuse):
            await self.finish(turn, "failed", verdict.outcome, verdict.reason)
            return
        if not await self.store.mark_admitted(turn.turn_id, self.holder):
            metrics.TURNS.add(1, {"event": "lease_lost"})

    async def _failed(self, turn: Turn, f: LoomFailure) -> None:
        if f.code == "ANSWER_ALREADY_STARTED" and f.reason == "running":
            # Another replica's request runs it: come back once that one ended.
            await self._requeue(turn, "admitted", counted=True, reason="loom_running")
        elif f.code == "ANSWER_ALREADY_STARTED":
            # It ended: posted by whoever ran it, or lost on the way.
            if not await self._resume(turn, run_id=f.run_id, request_id=f.request_id):
                await self.post(
                    turn,
                    self.answer_target(turn),
                    "lost_answer",
                    {"request_id": f.request_id},
                    part="note",
                    run_id=f.run_id,
                )
                await self.finish(
                    turn,
                    "failed",
                    "error",
                    "lost_answer",
                    run_id=f.run_id,
                    request_id=f.request_id,
                )
        elif f.retryable:
            delay = min(60.0, f.retry_after_s or self._backoff(turn))
            await self._requeue(turn, "stored", counted=True, reason=f.code, delay_s=delay)
        else:
            await self.finish(turn, "failed", f.outcome or "error", f.reason or f.code)

    async def _resume(self, turn: Turn, *, run_id: str = "", request_id: str = "") -> bool:
        """Settle from the answer an earlier attempt posted; True when the turn settled.
        Only posts of the part "answer" at the answer target count, so a note is never
        taken for the answer."""
        found = await self.adapter.find_post(self.answer_target(turn), turn.turn_id)
        if not found:
            return False
        for post in found:  # a kill may have come between the post and its record
            await self.store.add_posted(turn.turn_id, _item(post.posted, "answer"))
        await self.finish(turn, "posted", "ok", "found_post", run_id=run_id, request_id=request_id)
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
        place: ir.Place | None = None,
    ) -> Posted:
        """The one place a running turn posts: the fence, the inventory entry rendered
        for the adapter, the post with the metadata that marks it as the app's, then its
        record in `marks.posted`."""
        if not await self.store.fence(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
            raise LeaseLost(turn.turn_id)
        payload = inventory.render(self.adapter, entry_id, vars, place=place)
        metadata = {"type": "loom_answer", "run_id": run_id, "turn_id": turn.turn_id, "part": part}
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
        request_id: str = "",
        marks: Mapping[str, Any] | None = None,
    ) -> bool:
        """End the turn; False when the lease was lost or the store could not be reached,
        in which case the reaper returns the turn and its next attempt resumes it."""
        try:
            settled = await self.store.settle(
                turn.turn_id,
                self.holder,
                state=state,
                outcome=outcome,
                reason=reason,
                run_id=run_id,
                request_id=request_id,
                marks=marks or {},
            )
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
            return False
        metrics.TURNS.add(1, {"event": state if settled else "lease_lost"})
        logs.info(
            "turn_settled" if settled else "lease_lost",
            turn_id=turn.turn_id,
            state=state,
            attempts=turn.attempts,
            outcome=outcome,
            reason=reason,
            run_id=run_id,
            request_id=request_id,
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
