"""What a turn shows its asker while it is answered, and Stop.

Once a turn passed its checks, the asker sees a start mark on the question, the
platform's session status in the question's thread where the platform shows one, and a
progress message carrying the newest step of the answer, with a Stop button when
`ui.stop_button` is on. Under delivery to the asker, the start mark is the only signal in
the conversation: the progress message goes to the asker's direct conversation with the
app, and no status is set.

Each signal is recorded in the turn's `marks.open` before or as it is placed, so two
callers never place two of one, and a turn picked again reuses what an earlier attempt
placed. Every exit clears them (`settle`): the progress message is deleted, the status set
idle, and the start mark replaced by the end mark, `done` or `failed`. A clear the
platform refused stays recorded, and `settle_leftovers`, which every replica's maintenance
pass runs, retries it with a growing backoff, up to `SETTLE_MAX_ATTEMPTS`. A drain or a
lost lease clears nothing: the turn's next holder owns the signals.

A Stop, from the button or the platform's own, is recorded in the turn row on whichever
replica it reached. A turn no replica leases ends there and then. The replica running the
answer stops it at once when the Stop reached it, and otherwise within `STOP_POLL_S` of
its next poll; the runner then closes the Loom stream, which Loom records as cancelled.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal

from loom_chat_app import inventory, logs, metrics
from loom_chat_app.adapters.base import (
    ConversationKind,
    MessageRef,
    PlatformError,
    PlatformEvent,
    PlatformRateLimited,
    Posted,
    Target,
    ThreadRef,
)
from loom_chat_app.loom_client import Step
from loom_chat_app.store.base import ENDED, MarkKey, Turn
from loom_chat_app.ttl_cache import TtlCache

if TYPE_CHECKING:
    from loom_chat_app.lifecycle import Runner, TurnContext

EndMark = Literal["done", "failed"]
# Why the progress message is not yet the answer's: no wait, every answer slot is taken,
# or the asker's earlier turn in the thread is still open.
Waiting = Literal["no", "slot", "own_turn"]
# Who stopped a turn: its button, the platform's stop, or either on another replica,
# seen by the poll.
StopSource = Literal["button", "platform", "remote"]

# The poll leaves room in the two seconds a Stop may take to close the stream.
STOP_POLL_S: Final = 0.5
# How long the runner waits for a cancelled stream to close.
STREAM_CLOSE_WAIT_S: Final = 1.0
# One progress update per turn per interval; the newest label wins.
PROGRESS_MIN_INTERVAL_S: Final = 3.0
# The session status is set again this often while the answer runs.
STATUS_REFRESH_S: Final = 60.0
# A clear is tried again this many times in `settle`, waiting out a rate limit up to
# `SETTLE_RATE_WAIT_MAX_S` each time.
SETTLE_INLINE_RETRIES: Final = 2
SETTLE_RATE_WAIT_MAX_S: Final = 5.0
# Sweep attempts before a signal left on the platform is forgotten and counted.
SETTLE_MAX_ATTEMPTS: Final = 20
SETTLE_BATCH: Final = 50
END_MARK: Final[Mapping[str, EndMark]] = {"posted": "done", "failed": "failed", "dead": "failed"}
# A conversation whose session status could not be set is not asked again for this long.
_NO_STATUS_TTL_S: Final = 3600.0
_NO_STATUS_MAX: Final = 10_000


@dataclass(frozen=True)
class Label:
    """What the progress message says: a step's label when Loom sent one, else its
    phase's words, else the words for a turn at work."""

    phase: str  # the step's phase, "queued", or "" before any step
    text: str = ""  # the step's label, at most 80 characters


QUEUED: Final = Label("queued")


def label_of(event: Step) -> Label:
    """The newest step's label; an older server's steps carry none."""
    if not event.steps:
        return Label("")
    newest = event.steps[-1]
    return Label(newest.phase, newest.label)


def label_text(label: Label) -> str:
    """The line the progress message shows for `label`."""
    words = inventory.words("progress")
    return label.text or words.get(label.phase) or words["working"]


@dataclass
class Run:
    """An answer this process runs; `stopped` is set by a Stop, with its source."""

    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    source: StopSource | None = None

    def stop(self, source: StopSource) -> None:
        if not self.stopped.is_set():
            self.source = source
            self.stopped.set()


@dataclass
class _Shown:
    """A turn's progress message while this process runs one of the turn's passes."""

    posted: Posted
    text: str = ""  # the label it shows, when this process put it there
    last: float = -math.inf  # when this process last updated it
    pending: Label | None = None  # the newest label not sent yet
    sender: asyncio.Task[None] | None = None


def _ref(conversation: str, key: str) -> dict[str, str]:
    return {"conversation": conversation, "key": key}


def _surface(turn: Turn, kind: ConversationKind) -> str:
    """Where the question was asked, for the first-signal metric."""
    if kind == "direct":
        return "im_thread" if turn.thread_key else "im_top"
    return kind


class Progress:
    """The signals of the turns this process runs, Stop, and the settle sweep."""

    def __init__(self, runner: Runner, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._runner = runner
        self._store = runner.store
        self._adapter = runner.adapter
        self._ui = runner.cfg.ui
        self._clock = clock
        self.runs: dict[str, Run] = {}  # the answers this process runs, by turn id
        self._shown: dict[str, _Shown] = {}
        self._status: dict[str, ThreadRef] = {}  # the session this process set, by turn id
        self._no_status: TtlCache[str, bool] = TtlCache(_NO_STATUS_TTL_S, _NO_STATUS_MAX)
        self._paused_until = 0.0  # a rate limit holds every progress update until then
        self._stopping: set[asyncio.Task[None]] = set()  # the Stops being handled

    async def begin(
        self, turn: Turn, ctx: TurnContext, *, title: str = "", waiting: Waiting = "no"
    ) -> None:
        """Place the turn's signals, reusing those already recorded: the start mark, the
        session status under thread delivery, and the progress message, which says the
        turn is queued while it waits for a slot. The admission pass calls it before the
        turn waits for anything, so the asker sees a signal while every slot is taken; the
        answering pass calls it again, and turns a queued message into one at work."""
        tid = turn.turn_id
        question = MessageRef(turn.conversation, turn.message_key)
        if await self._store.claim_mark(tid, "start", _ref(turn.conversation, turn.message_key)):
            try:
                await self._adapter.mark(question, self._ui.marks.start)
            except PlatformError as e:
                # The record stays: removing a mark that is not there is a settled clear.
                logs.warning("mark_failed", turn_id=tid, mark="start", error=e.code)
            waited = (datetime.now(UTC) - turn.created_at).total_seconds()
            metrics.FIRST_SIGNAL.record(waited, {"surface": _surface(turn, ctx.kind)})
        if turn.delivery == "thread":
            await self._set_status(turn, ctx, title)
        if waiting != "own_turn":
            await self._show_first(turn, QUEUED if waiting == "slot" else Label(""))

    async def _set_status(self, turn: Turn, ctx: TurnContext, title: str) -> None:
        tid = turn.turn_id
        if not self._adapter.status_in(ctx.kind) or self._no_status.get(turn.conversation):
            return
        ref = ThreadRef(turn.conversation, turn.thread_key or turn.message_key)
        # Claimed now or by an earlier attempt: setting it again is harmless.
        await self._store.claim_mark(
            tid, "status", {"conversation": ref.conversation, "thread": ref.thread_key}
        )
        initiator = "" if turn.event_kind == "automation" else turn.requester
        try:
            await self._adapter.set_status(ref, "processing", title=title, initiator=initiator)
        except PlatformError as e:
            await self._store.drop_mark(tid, "status")
            if not e.retryable:
                self._no_status.put(turn.conversation, True)
            logs.warning("status_failed", turn_id=tid, error=e.code)
            return
        self._status[tid] = ref

    async def _show_first(self, turn: Turn, label: Label) -> None:
        """Show `label` on the turn's progress message, posting it unless one is recorded.
        The post is recorded right after it is made, and of two posts made at once the
        one recorded second is deleted."""
        tid = turn.turn_id
        if tid not in self._shown and (found := (await self._open(tid)).get("progress")):
            self._shown[tid] = _Shown(Posted(found["conversation"], found["key"]))
        if tid in self._shown:
            self.show(turn, label)
            return
        target, place = self._runner.answer_target(turn), self._runner.progress_place(turn)
        vars = self._vars(turn, label)
        try:
            posted = await self._runner.post(
                turn, target, "progress", vars, part="progress", place=place
            )
        except PlatformError as e:
            # A signal: the answer goes on without it, and its own post meets the fault.
            logs.warning("progress_failed", turn_id=tid, error=e.code)
            return
        if posted is None:
            return
        if await self._store.claim_mark(tid, "progress", _ref(posted.conversation, posted.key)):
            self._shown[tid] = _Shown(posted, text=vars["label"])
            if turn.delivery == "asker" and posted.conversation != turn.dm_conversation:
                # Where a resumed turn looks for the answer before it was posted.
                await self._store.set_delivery(
                    tid, self._runner.holder, "asker", dm_conversation=posted.conversation
                )
            return
        # Another caller recorded its own first: keep exactly one.
        try:
            await self._adapter.delete(posted)
        except PlatformError as e:
            logs.warning("settle_failed", turn_id=tid, mark="progress", error=e.code)
        if found := (await self._open(tid)).get("progress"):
            self._shown[tid] = _Shown(Posted(found["conversation"], found["key"]))
            self.show(turn, label)

    def show(self, turn: Turn, label: Label) -> None:
        """Show `label` on the turn's progress message, if this process holds one. The
        first label after the post goes out at once; later ones at most once an interval,
        the newest winning. A rate limit holds every update of the process until the
        platform's wait ends, and an update the platform refused is dropped."""
        shown = self._shown.get(turn.turn_id)
        if shown is None:
            return
        shown.pending = label
        if shown.sender is None or shown.sender.done():
            shown.sender = asyncio.create_task(self._send(turn, shown))

    async def flush(self, turn_id: str) -> None:
        """Wait until the turn's newest label was sent or dropped."""
        shown = self._shown.get(turn_id)
        if shown is not None and shown.sender is not None:
            await asyncio.wait({shown.sender})

    async def _send(self, turn: Turn, shown: _Shown) -> None:
        while shown.pending is not None:
            due = max(shown.last + PROGRESS_MIN_INTERVAL_S, self._paused_until)
            if (wait := due - self._clock()) > 0:
                await asyncio.sleep(wait)
            label, shown.pending = shown.pending, None
            vars = self._vars(turn, label)
            if vars["label"] == shown.text:
                continue
            try:
                payload = inventory.render(self._adapter, "progress", vars)
                await self._adapter.update(shown.posted, payload)
            except PlatformRateLimited as e:
                self._paused_until = self._clock() + e.retry_after_s
                metrics.PROGRESS_UPDATES_DROPPED.add(1)
                continue
            except PlatformError:
                metrics.PROGRESS_UPDATES_DROPPED.add(1)
                continue
            shown.last, shown.text = self._clock(), vars["label"]

    def _vars(self, turn: Turn, label: Label) -> dict[str, str]:
        return {"label": label_text(label), "stop": turn.turn_id if self._ui.stop_button else ""}

    async def keep_alive(self, turn: Turn) -> None:
        """Set the session status to processing again every `STATUS_REFRESH_S` while the
        answer runs; the runner cancels it when the answer ends."""
        while (ref := self._status.get(turn.turn_id)) is not None:
            await asyncio.sleep(STATUS_REFRESH_S)
            try:
                await self._adapter.set_status(ref, "processing")
            except PlatformError as e:
                logs.warning("status_failed", turn_id=turn.turn_id, error=e.code)

    def end(self, turn_id: str) -> None:
        """Forget what this process holds of the turn's signals, at the end of a pass: a
        label not yet sent is dropped, and the record in the store stays."""
        self._status.pop(turn_id, None)
        shown = self._shown.pop(turn_id, None)
        if shown is not None and shown.sender is not None:
            shown.sender.cancel()

    async def _open(self, turn_id: str) -> dict[str, dict[str, str]]:
        found = await self._store.turn(turn_id)
        return dict(found.marks.get("open") or {}) if found is not None else {}

    async def settle(self, turn: Turn, end: EndMark) -> bool:
        """Clear the signals of a turn that ended: delete the progress message, set the
        session status idle unless another running turn holds the session, then place the
        end mark and remove the start mark, so the question always shows one. True when
        nothing stays open. Safe to run twice; a clear the platform refused stays
        recorded for the sweep."""
        tid = turn.turn_id
        self.end(tid)
        opened = await self._open(tid)
        adapter, ok = self._adapter, True
        if progress := opened.get("progress"):
            posted = Posted(progress["conversation"], progress["key"])
            ok &= await self._clear(tid, "progress", lambda: adapter.delete(posted))
        if status := opened.get("status"):
            if await self._store.other_session_owner(turn, status["thread"]):
                await self._store.drop_mark(tid, "status")
            else:
                ref = ThreadRef(status["conversation"], status["thread"])
                ok &= await self._clear(tid, "status", lambda: adapter.set_status(ref, "idle"))
        start, finish = opened.get("start"), opened.get("end")
        if start and not finish:
            finish = {**start, "mark": end}
            if not await self._store.claim_mark(tid, "end", finish):
                return False  # a settle beside this one places it
        if finish:
            question = MessageRef(finish["conversation"], finish["key"])
            mark = getattr(self._ui.marks, finish["mark"])
            if not await self._clear(tid, "end", lambda: adapter.mark(question, mark)):
                return False  # the start mark stays until the end mark is placed
        if start:
            asked = MessageRef(start["conversation"], start["key"])
            started = self._ui.marks.start
            ok &= await self._clear(tid, "start", lambda: adapter.unmark(asked, started))
        return ok

    async def _clear(self, turn_id: str, key: MarkKey, call: Callable[[], Awaitable[None]]) -> bool:
        """Make one clearing call and drop its record once it is done, or once nothing is
        left to clear; False, keeping the record, when the platform refused it."""
        for attempt in range(SETTLE_INLINE_RETRIES + 1):
            try:
                await call()
            except PlatformError as e:
                if e.code in self._adapter.GONE:
                    logs.warning("settle_gave_up", turn_id=turn_id, mark=key, error=e.code)
                elif e.code not in self._adapter.SETTLED:
                    if not e.retryable or attempt == SETTLE_INLINE_RETRIES:
                        logs.warning("settle_failed", turn_id=turn_id, mark=key, error=e.code)
                        return False
                    if isinstance(e, PlatformRateLimited):
                        await asyncio.sleep(min(e.retry_after_s, SETTLE_RATE_WAIT_MAX_S))
                    continue
            await self._store.drop_mark(turn_id, key)
            return True
        return False

    async def settle_leftovers(self, *, limit: int = SETTLE_BATCH) -> None:
        """Clear what ended turns left open, on every replica: each turn is retried with a
        growing backoff, and forgotten, counted as abandoned, after
        `SETTLE_MAX_ATTEMPTS`."""
        for turn in await self._store.claim_unsettled(
            limit=limit, max_attempts=SETTLE_MAX_ATTEMPTS
        ):
            settled = await self.settle(turn, END_MARK[turn.state])
            metrics.UNSETTLED_MARKS.add(1, {"result": "settled" if settled else "retry"})
        for turn_id in await self._store.abandon_unsettled(max_attempts=SETTLE_MAX_ATTEMPTS):
            logs.error("settle_abandoned", turn_id=turn_id)
            metrics.UNSETTLED_MARKS.add(1, {"result": "abandoned"})

    def on_stop(self, ev: PlatformEvent) -> None:
        """Handle a Stop, after its ack, in a task of its own: intake reads the next event
        while the Stop's platform calls run."""
        task = asyncio.create_task(self.stop(ev))
        self._stopping.add(task)
        task.add_done_callback(self._stopping.discard)

    async def stop(self, ev: PlatformEvent) -> None:
        """A Stop: a click on a Stop button (`action` "stop"), or the platform's stop of a
        session. Only the asker stops a turn; anyone else is told so privately, and the
        answer goes on."""
        source: StopSource = "button" if ev.kind == "action" else "platform"
        try:
            result = await self._stop(ev, source)
        except Exception as e:  # noqa: BLE001 — a failed Stop must not end intake
            logs.warning("stop_failed", source=source, error=type(e).__name__)
            return
        metrics.STOPS.add(1, {"source": source, "result": result})

    async def _stop(self, ev: PlatformEvent, source: StopSource) -> str:
        if not ev.requester:
            logs.info("stop", source=source, result="no_user")
            return "refused"
        if source == "button":
            turn = await self._store.turn(ev.value) if ev.value else None
        else:
            turn = await self._store.open_in_session(
                ev.platform, ev.workspace, ev.conversation, ev.thread_key, ev.requester
            )
        if turn is None or turn.platform != ev.platform:
            return "ended"
        if ev.requester != turn.requester:
            payload = inventory.render(self._adapter, "stop_refused", {})
            await self._adapter.post_private(
                Target(ev.conversation, ev.thread_key), ev.requester, payload
            )
            return "refused"
        if turn.state in ENDED:
            # Only a progress message carries the button, and the turn ended: a process
            # stopped between posting it and recording it, or its clear is not done yet.
            if source == "button" and ev.key:
                with contextlib.suppress(PlatformError):  # already deleted
                    await self._adapter.delete(Posted(ev.conversation, ev.key))
            return "ended"
        state = await self._store.request_stop(turn.turn_id)
        if state is None:
            return "ended"
        if state != "running":
            await self._runner.stop_unleased(turn, source)
        elif (run := self.runs.get(turn.turn_id)) is not None:
            run.stop(source)
        # Else the replica that leases it sees the Stop at its next poll.
        logs.info(
            "stop",
            turn_id=turn.turn_id,
            request_id=turn.request_id,
            source=source,
            result="stopped",
        )
        return "stopped"

    async def poll_stops(self) -> None:
        """Stop the answers this process runs whose Stop reached another replica."""
        if not self.runs:
            return
        for turn_id in await self._store.stops_for(self._runner.holder):
            if (run := self.runs.get(turn_id)) is not None:
                run.stop("remote")
