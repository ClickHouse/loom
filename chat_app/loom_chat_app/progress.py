"""What a turn shows its asker while it is answered, and Stop.

Once a turn passed its checks, the asker sees a start mark on the question, the
platform's session status in the question's thread where the platform shows one, and a
progress message carrying the newest step of the answer, with a Stop button when
`ui.stop_button` is on. Under delivery to the asker, the start mark is the only signal in
the conversation: the progress message goes to the asker's direct conversation with the
app, and no status is set.

Each signal is recorded in the turn's `marks.open` before or as it is placed, so two
callers never place two of one, and a turn picked again reuses what an earlier attempt
placed, unless an admission pass sent the answer elsewhere since, which moves the
progress message there. Every exit clears them (`settle`): the progress message is
deleted, the status set idle, and the start mark replaced by the end mark, `done` or
`failed`. A clear the platform refused stays recorded, and `settle_leftovers`, a loop of
every replica, retries it with a growing backoff, up to `SETTLE_MAX_ATTEMPTS`. A drain or
a lost lease clears nothing: the turn's next holder owns the signals. The adapter never
waits out a rate limit on a signal's call; how long one may wait is decided here.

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

from loom_chat_app import audience, inventory, logs, metrics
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
# A clear, or the start mark, is tried again this many times at once, waiting out a rate
# limit up to `SETTLE_RATE_WAIT_MAX_S` each time.
SETTLE_INLINE_RETRIES: Final = 2
SETTLE_RATE_WAIT_MAX_S: Final = 5.0
# Sweep attempts before a signal left on the platform is forgotten and counted.
SETTLE_MAX_ATTEMPTS: Final = 20
# The sweep claims this many ended turns at a time, and no more once a pass ran this long.
SETTLE_BATCH: Final = 10
SETTLE_SWEEP_BUDGET_S: Final = 10.0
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
    """An answer this process runs; `stopped` is set by a Stop, with its source. Once
    the stream ended (`posting`), a Stop is too late, and the answer posts whole."""

    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    source: StopSource | None = None
    posting: bool = False

    def stop(self, source: StopSource) -> None:
        if not self.stopped.is_set():
            self.source = source
            self.stopped.set()


@dataclass
class _Shown:
    """A turn's progress message while this process runs one of the turn's passes."""

    posted: Posted
    text: str = ""  # the line it shows, when known
    last: float = -math.inf  # when this process last updated it
    pending: Label | None = None  # the newest label not sent yet
    sender: asyncio.Task[None] | None = None


def _ref(conversation: str, key: str) -> dict[str, str]:
    return {"conversation": conversation, "key": key}


def _opened(turn: Turn) -> dict[str, dict[str, str]]:
    """The signals the turn row recorded as open."""
    return dict(turn.marks.get("open") or {})


def _misplaced(turn: Turn, progress: Mapping[str, str]) -> bool:
    """Whether the recorded progress message is elsewhere than the turn's answer goes,
    after an admission pass changed where that is: under delivery to the asker, Loom
    reads with the asker's own reach, so its steps never reach the conversation. Thread
    delivery posts in the question's conversation, delivery to the asker never does."""
    return (progress["conversation"] == turn.conversation) != (turn.delivery == "thread")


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
        answering pass calls it again, and turns a queued message into one at work. A turn
        behind the asker's earlier turn in the thread gets its progress message in its
        answering pass. An earlier admission pass may have sent the answer elsewhere: the
        status it set is cleared under delivery to the asker, and its progress message
        posted again where the answer now goes."""
        tid = turn.turn_id
        question = MessageRef(turn.conversation, turn.message_key)
        opened = _opened(turn)
        # The end mark of the turn's ending before its replay: the start mark replaces it
        # once placed, so the question always shows one mark. While it is recorded, an
        # earlier pass may have claimed the start mark and failed to place it or to clear
        # this one, so the start mark is placed again, which keeps one already there.
        replayed = opened.get("replayed")
        claimed = await self._store.claim_mark(
            tid, "start", _ref(turn.conversation, turn.message_key)
        )
        if claimed or replayed:
            start = self._ui.marks.start
            if error := await self._retried(lambda: self._adapter.mark(question, start)):
                # The record stays: removing a mark that is not there is a settled clear.
                logs.warning("mark_failed", turn_id=tid, mark="start", error=error.code)
            elif replayed:
                await self._clear(tid, "replayed", self._unmarking(replayed))
            else:  # the first signal; a replay's question was asked long before
                waited = (datetime.now(UTC) - turn.created_at).total_seconds()
                metrics.FIRST_SIGNAL.record(waited, {"surface": _surface(turn, ctx.kind)})
        if turn.delivery == "thread":
            await self._set_status(turn, ctx, title)
        elif status := opened.get("status"):
            # Set while an earlier admission pass sent the answer to the thread.
            await self._clear_status(turn, status)
        if waiting != "own_turn":
            await self._show_first(turn, QUEUED if waiting == "slot" else Label(""))

    async def _set_status(self, turn: Turn, ctx: TurnContext, title: str) -> None:
        tid = turn.turn_id
        if not self._adapter.status_in(ctx.kind) or self._no_status.get(turn.conversation):
            return
        ref = ThreadRef(turn.conversation, turn.thread_key or turn.message_key)
        # Claimed now or by an earlier attempt: setting it again is harmless.
        claimed = await self._store.claim_mark(
            tid, "status", {"conversation": ref.conversation, "thread": ref.thread_key}
        )
        initiator = "" if turn.event_kind == "automation" else turn.requester
        try:
            await self._adapter.set_status(ref, "processing", title=title, initiator=initiator)
        except PlatformError as e:
            if claimed:  # else the record is an earlier pass's, whose status is still set
                await self._store.drop_mark(tid, "status")
            if not e.retryable:
                self._no_status.put(turn.conversation, True)
            logs.warning("status_failed", turn_id=tid, error=e.code)
            return
        self._status[tid] = ref

    async def _show_first(self, turn: Turn, label: Label) -> None:
        """Show `label` on the turn's progress message, posting it unless one is recorded.
        The post is recorded right after it is made, and of two posts made at once the
        one recorded second is deleted. A recorded one elsewhere than the answer goes
        (`_misplaced`) is deleted, found before the post or after it, and this pass's
        message is shown in its place. The admission pass, which changes the message no
        more, records the phase of the line it posted or showed, so the answering pass
        leaves the line alone when it would show the same."""
        tid = turn.turn_id
        if tid not in self._shown and (found := (await self._open(tid)).get("progress")):
            if not _misplaced(turn, found):
                await self._take(turn, found)
            elif not await self._clear(tid, "progress", self._deleting(found)):
                return  # left to the turn's settle: no message shows a step meanwhile
        if tid in self._shown:
            await self._show_again(turn, label)
            return
        target, place = self._runner.answer_target(turn), audience.answer_place(turn.delivery)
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
        record = _ref(posted.conversation, posted.key)
        if turn.was == "stored":
            record["phase"] = label.phase
        if await self._hold(turn, posted, record, vars["label"]):
            return
        # Another caller recorded its own first: keep exactly one. One elsewhere than the
        # answer goes, posted by a pass whose lease lapsed where it sent the answer, gives
        # way to this pass's, as one found before the post does.
        found = (await self._open(tid)).get("progress")
        if found and _misplaced(turn, found):
            cleared = await self._clear(tid, "progress", self._deleting(found))
            if cleared and await self._hold(turn, posted, record, vars["label"]):
                return
            found = (await self._open(tid)).get("progress")
        if error := await self._retried(lambda: self._adapter.delete(posted)):
            logs.warning("progress_duplicate_left", turn_id=tid, error=error.code)
        if not found or _misplaced(turn, found):
            return  # left to the turn's settle: no message shows a step meanwhile
        await self._take(turn, found)
        await self._show_again(turn, label)

    async def _hold(self, turn: Turn, posted: Posted, record: Mapping[str, str], text: str) -> bool:
        """Record `posted` as the turn's progress message, showing `text`, and hold it;
        False when another is recorded."""
        if not await self._store.claim_mark(turn.turn_id, "progress", record):
            return False
        self._shown[turn.turn_id] = _Shown(posted, text=text)
        await self._record_dm(turn, posted.conversation)
        return True

    async def _take(self, turn: Turn, found: Mapping[str, str]) -> None:
        """Hold the progress message an earlier caller posted, recording the asker's
        direct conversation it went to, which that caller may have lost its lease before
        recording. The phase recorded with it tells the line it shows; the answering pass
        forgets it as it reads it, since its steps change the line."""
        posted = Posted(found["conversation"], found["key"])
        shown = self._shown[turn.turn_id] = _Shown(posted)
        if (phase := found.get("phase")) is not None:
            shown.text = label_text(Label(phase))
            if turn.was != "stored":
                bare = _ref(posted.conversation, posted.key)
                await self._store.replace_mark(turn.turn_id, "progress", bare)
        await self._record_dm(turn, posted.conversation)

    async def _record_dm(self, turn: Turn, conversation: str) -> None:
        """Record the asker's direct conversation the progress message went to under
        delivery to the asker: a resumed turn looks there for an answer posted before its
        own record. Its callers pass only a message where the answer goes (`_misplaced`),
        never one in the question's conversation."""
        if turn.delivery == "asker" and conversation != turn.dm_conversation:
            await self._runner.record_delivery(turn, "asker", dm_conversation=conversation)

    async def _show_again(self, turn: Turn, label: Label) -> None:
        """Show `label` on a progress message an earlier caller posted. The admission
        pass ends right after `begin`, and its end cancels a label still being sent, so
        that pass waits for the update, then records the phase of the line it showed."""
        if turn.was != "stored":
            self.show(turn, label)
            return
        shown = self._shown[turn.turn_id]
        before = shown.text
        await self.show_now(turn, label)
        if shown.text != before:
            record = {**_ref(shown.posted.conversation, shown.posted.key), "phase": label.phase}
            await self._store.replace_mark(turn.turn_id, "progress", record)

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

    async def show_now(self, turn: Turn, label: Label) -> None:
        """Show `label` at once in place of any label still waiting for its interval: the
        last update of a pass, made while it still leases the turn. While a rate limit
        holds the updates, it is dropped rather than waited for."""
        shown = self._shown.get(turn.turn_id)
        if shown is None:
            return
        if shown.sender is not None:
            shown.sender.cancel()
        shown.pending = None
        if self._clock() < self._paused_until:
            metrics.PROGRESS_UPDATES_DROPPED.add(1)
            return
        await self._update(turn, shown, label)

    async def _send(self, turn: Turn, shown: _Shown) -> None:
        while shown.pending is not None:
            due = max(shown.last + PROGRESS_MIN_INTERVAL_S, self._paused_until)
            if (wait := due - self._clock()) > 0:
                await asyncio.sleep(wait)
            label, shown.pending = shown.pending, None
            await self._update(turn, shown, label)

    async def _update(self, turn: Turn, shown: _Shown, label: Label) -> None:
        vars = self._vars(turn, label)
        if vars["label"] == shown.text:
            return
        place = audience.answer_place(turn.delivery)
        payload = inventory.render(self._adapter, "progress", vars, place=place)
        try:
            await self._adapter.update(shown.posted, payload)
        except PlatformRateLimited as e:
            self._paused_until = self._clock() + e.retry_after_s
            metrics.PROGRESS_UPDATES_DROPPED.add(1)
            return
        except PlatformError:
            metrics.PROGRESS_UPDATES_DROPPED.add(1)
            return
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

    def end(self, turn_id: str, *, keep_run: bool = False) -> None:
        """Forget what this process holds of the turn, at the end of a pass: its run,
        unless `keep_run`, and its signals, a label not yet sent being dropped; the record
        in the store stays."""
        if not keep_run:
            self.runs.pop(turn_id, None)
        self._status.pop(turn_id, None)
        shown = self._shown.pop(turn_id, None)
        if shown is not None and shown.sender is not None:
            shown.sender.cancel()

    async def _open(self, turn_id: str) -> dict[str, dict[str, str]]:
        """The signals the turn row records as open now."""
        found = await self._store.turn(turn_id)
        return _opened(found) if found is not None else {}

    async def settle(self, turn: Turn, end: EndMark, *, keep_run: bool = False) -> bool:
        """Clear the signals of the turn the pass ended, forgetting what this process holds
        of it; True when nothing stays open. The open signals are read from the store,
        since the pass holds the turn as read before it placed them, and a refused clear
        is tried `SETTLE_INLINE_RETRIES` more times. A pass that clears them once its
        answer shows, before the posts that follow it, keeps its run (`keep_run`), so a
        Stop until the pass ends still finds the answer posting."""
        self.end(turn.turn_id, keep_run=keep_run)
        opened = await self._open(turn.turn_id)
        return await self._settle(turn, end, opened, retries=SETTLE_INLINE_RETRIES)

    async def _settle(
        self, turn: Turn, end: EndMark, opened: Mapping[str, Mapping[str, str]], *, retries: int
    ) -> bool:
        """Clear the `opened` signals of a turn that ended: delete the progress message,
        set the session status idle unless another running turn holds the session, then
        place the end mark and remove the marks it replaces, the start mark and the end
        mark a replay left, so the question always shows one. True when nothing stays
        open. Safe to run twice; a clear the platform refused stays recorded for the
        sweep."""
        tid = turn.turn_id
        adapter, ok = self._adapter, True
        if progress := opened.get("progress"):
            ok &= await self._clear(tid, "progress", self._deleting(progress), retries)
        if status := opened.get("status"):
            ok &= await self._clear_status(turn, status, retries)
        start, finish, replayed = opened.get("start"), opened.get("end"), opened.get("replayed")
        if replayed and replayed["mark"] == (finish["mark"] if finish else end):
            await self._store.drop_mark(tid, "replayed")  # the turn ends on it again
            replayed = None
        if not finish and (marked := start or replayed):
            finish = {**marked, "mark": end}
            if not await self._store.claim_mark(tid, "end", finish):
                return False  # a settle beside this one places it
        if finish:
            question = MessageRef(finish["conversation"], finish["key"])
            mark = getattr(self._ui.marks, finish["mark"])
            if not await self._clear(tid, "end", lambda: adapter.mark(question, mark), retries):
                return False  # the marks it replaces stay until it is placed
        if start:
            unmark = self._unmarking({**start, "mark": "start"})
            ok &= await self._clear(tid, "start", unmark, retries)
        if replayed:
            ok &= await self._clear(tid, "replayed", self._unmarking(replayed), retries)
        return ok

    async def _clear_status(
        self, turn: Turn, status: Mapping[str, str], retries: int = SETTLE_INLINE_RETRIES
    ) -> bool:
        """Set the recorded session status idle, or only drop its record while another
        running turn holds the same session (`_clear`)."""
        if await self._store.other_session_owner(turn, status["thread"]):
            await self._store.drop_mark(turn.turn_id, "status")
            return True
        ref = ThreadRef(status["conversation"], status["thread"])
        return await self._clear(
            turn.turn_id, "status", lambda: self._adapter.set_status(ref, "idle"), retries
        )

    def _deleting(self, recorded: Mapping[str, str]) -> Callable[[], Awaitable[None]]:
        """The call that deletes a recorded progress message."""
        posted = Posted(recorded["conversation"], recorded["key"])
        return lambda: self._adapter.delete(posted)

    def _unmarking(self, recorded: Mapping[str, str]) -> Callable[[], Awaitable[None]]:
        """The call that removes a recorded mark, named by its `ui.marks` key."""
        ref = MessageRef(recorded["conversation"], recorded["key"])
        mark = getattr(self._ui.marks, recorded["mark"])
        return lambda: self._adapter.unmark(ref, mark)

    async def _clear(
        self,
        turn_id: str,
        key: MarkKey,
        call: Callable[[], Awaitable[None]],
        retries: int = SETTLE_INLINE_RETRIES,
    ) -> bool:
        """Make one clearing call and drop its record once it is done, or once nothing is
        left to clear; False, keeping the record, when the platform refused it."""
        error = await self._retried(call, retries)
        if error is not None and error.code in self._adapter.GONE:
            logs.warning("settle_gave_up", turn_id=turn_id, mark=key, error=error.code)
        elif error is not None and error.code not in self._adapter.SETTLED:
            logs.warning("settle_failed", turn_id=turn_id, mark=key, error=error.code)
            return False
        await self._store.drop_mark(turn_id, key)
        return True

    async def _retried(
        self, call: Callable[[], Awaitable[None]], retries: int = SETTLE_INLINE_RETRIES
    ) -> PlatformError | None:
        """Make a platform call, trying it up to `retries` more times while its failure
        is one the platform may get past, a rate limit waited out up to
        `SETTLE_RATE_WAIT_MAX_S` a time; None once it succeeded, else its last failure."""
        error: PlatformError | None = None
        for _ in range(retries + 1):
            if isinstance(error, PlatformRateLimited):
                await asyncio.sleep(min(error.retry_after_s, SETTLE_RATE_WAIT_MAX_S))
            try:
                await call()
                return None
            except PlatformError as e:
                error = e
                if not e.retryable:
                    break
        return error

    async def settle_leftovers(self) -> None:
        """Clear what ended turns left open, on every replica: each turn is retried with a
        growing backoff, and forgotten, counted as abandoned, after
        `SETTLE_MAX_ATTEMPTS`. A pass tries each clear once, since the backoff is the
        retry, and claims no more turns once it ran `SETTLE_SWEEP_BUDGET_S`. Each claimed
        turn is read again just before its clear: one a replay sent back since the claim
        holds signals its new passes reuse, and is left to them."""
        deadline = self._clock() + SETTLE_SWEEP_BUDGET_S
        while True:
            claimed = await self._store.claim_unsettled(
                limit=SETTLE_BATCH, max_attempts=SETTLE_MAX_ATTEMPTS
            )
            for turn_id in claimed:
                turn = await self._store.turn(turn_id)
                if turn is None or turn.state not in ENDED:
                    continue
                end = END_MARK[turn.state]
                settled = await self._settle(turn, end, _opened(turn), retries=0)
                metrics.UNSETTLED_MARKS.add(1, {"result": "settled" if settled else "retry"})
            if len(claimed) < SETTLE_BATCH or self._clock() >= deadline:
                break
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
        except Exception as e:  # noqa: BLE001 — one Stop's failure is logged, not left in its task
            logs.warning("stop_failed", source=source, error=type(e).__name__)
            return
        metrics.STOPS.add(1, {"source": source, "result": result})

    async def _stop(self, ev: PlatformEvent, source: StopSource) -> str:
        if not ev.requester:
            # A Stop that names nobody stops nothing: only the asker stops a turn.
            logs.info("stop", source=source, result="no_user")
            return "ended"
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
            if run.posting:
                return "ended"  # its stream ended first: the answer posts whole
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
