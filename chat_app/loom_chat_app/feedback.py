"""An answer's buttons: thumbs that record the clicker's label of the answer in Loom, and
Delete.

The thumbs show under `feedback.enabled` unless the answer's completion says its run
takes no label (`feedback_recorded` False: Loom stored no record of it, so every label
would be refused). A completion that does not say, from a Loom that predates labels,
shows them, and a click Loom cannot take is kept in the app's store instead
(`record_feedback_fallback`): one value per run and voter, under the voter's platform id,
with no note. A thumbs-up records `correct`. A thumbs-down records `unsure` and opens a
dialog that offers `wrong` and `partly_correct` and a note up to the answer's own bound;
it opens before Loom is asked anything slow, since the platform's trigger lasts seconds.
Each label is recorded acting for the voter, so Loom stores it as theirs, and only a
person the app maps to Loom may vote. Loom keeps the latest label of each run and
voter, so a process sends a voter's labels of one run in the order they were given; two
replicas may still send them out of order. The voter's first recorded vote on a run is
thanked privately, once per process.

Delete removes the answer's messages and its charts, files included, for everyone; only
the asker or a workspace admin, read afresh at each click, may. The clicked message, the
one with the buttons, goes last and only once the rest went, so a post the platform kept
still has a Delete to click. Once the turn's row aged out, only an admin may, and only the
clicked message goes. A Delete clicked while the answer's charts still post forgets only
what it deleted and reads the record again; the charts' poster checks before each chart
and after the last whether the answer is gone (`delete_charts_if_answer_gone`), so no
chart outlives its answer with no button to remove it.

No log line or metric carries a voter or a clicker, and no note is logged or stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, cast

from loom_chat_app import admission, identity, inventory, logs, metrics, sources
from loom_chat_app.adapters.base import (
    ConversationRef,
    PlatformError,
    PlatformEvent,
    Posted,
    Target,
)
from loom_chat_app.loom_client import AnswerResult, LoomFailure
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import FeedbackValue, Turn
from loom_chat_app.ttl_cache import TtlCache

if TYPE_CHECKING:
    from loom_chat_app.lifecycle import Runner

VOTES: Final = frozenset({"fb_up", "fb_down"})
DIALOG: Final = "feedback_dialog"
# What the dialog offers in place of the click's `unsure`.
CHOICES: Final = ("wrong", "partly_correct")
# The longest the dialog waits for the owner line: the trigger it opens with lasts 3 s.
OWNER_LINE_S: Final = 1.0
# The posts Delete removes.
DELETED: Final = ("answer", "chart")
_THANKED_TTL_S: Final = 3600.0
_THANKED_MAX: Final = 10_000
_CONVERSATION_TYPES: Final = {"direct": "im", "public": "public"}


def _value(fields: Mapping[str, str | int]) -> str:
    return json.dumps(fields, separators=(",", ":"))


def actions_for(turn: Turn, answer: AnswerResult, *, feedback: bool) -> ir.Actions:
    """The buttons an answer ends with: the thumbs, under `feedback` when the answer's run
    takes a label or does not say, then Delete. Each carries the turn and the run, and the
    thumbs-down the note bound of its dialog."""
    ref = {"t": turn.turn_id, "r": answer.run_id}
    thumbs = feedback and answer.feedback_recorded is not False
    vars = {
        "up": _value(ref) if thumbs else "",
        "down": _value(ref | {"n": answer.feedback_note_chars}) if thumbs else "",
        "delete": _value(ref),
    }
    return inventory.actions("answer_actions", vars)


def op_not_served(f: LoomFailure) -> bool:
    """Whether Loom does not serve the feedback op: a build that predates it. A coded
    not-found is a run the voter cannot read, never one to keep locally."""
    return f.code == "UNKNOWN_OP" or (f.status == 404 and "code" not in f.detail)


@dataclass(frozen=True)
class _Ref:
    """What a button or a dialog carries: the turn, the run and the note bound."""

    turn_id: str
    run_id: str
    note_chars: int = 0
    conversation: str = ""
    thread_key: str = ""


def _ref(value: str) -> _Ref | None:
    """What a button's value or a dialog's private text holds; None for anything else."""
    try:
        held = json.loads(value)
    except ValueError:
        return None
    if not isinstance(held, dict):
        return None
    texts = [held.get("t"), held.get("r"), held.get("c", ""), held.get("h", "")]
    n = held.get("n", 0)
    if not all(isinstance(t, str) for t in texts) or not texts[1] or type(n) is not int:
        return None
    turn_id, run_id, conversation, thread_key = map(str, texts)
    return _Ref(turn_id, run_id, max(n, 0), conversation, thread_key)


@dataclass(frozen=True)
class _Vote:
    """One click or dialog of a voter, as the app records it."""

    run_id: str
    voter: str  # the voter's Loom subject
    user_id: str  # the voter's platform id: the fallback row's and the private posts'
    platform: str
    workspace: str
    target: Target  # where the voter's private notes go
    request_id: str


class Feedback:
    """The thumbs, the feedback dialog and Delete of the answers the app posted."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner
        self._adapter = runner.adapter
        self._store = runner.store
        self._loom = runner.loom
        self._cfg = runner.cfg
        # The (run, voter) pairs this process thanked: never stored or logged.
        self._thanked: TtlCache[tuple[str, str], bool] = TtlCache(_THANKED_TTL_S, _THANKED_MAX)
        self._handling: set[asyncio.Task[None]] = set()
        # The last click or dialog of each (run, voter) in line, set once it is handled.
        self._last: dict[tuple[str, str], asyncio.Event] = {}

    def on_event(self, ev: PlatformEvent) -> None:
        """Handle a click on an answer's button, or a sent dialog, after its ack, in a task
        of its own: intake reads the next event while its calls run."""
        task = asyncio.create_task(self.handle(ev))
        self._handling.add(task)
        task.add_done_callback(self._handling.discard)

    async def handle(self, ev: PlatformEvent) -> None:
        if ev.platform != self._adapter.name:
            return
        try:
            if ev.kind == "dialog_submit":
                await self.on_dialog(ev)
            elif ev.action in VOTES:
                await self.on_vote(ev)
            elif ev.action == "delete":
                await self.on_delete(ev)
        except Exception as e:  # noqa: BLE001 — a failed click must not end intake
            logs.warning("action_failed", kind=ev.action or ev.kind, error=type(e).__name__)

    async def on_vote(self, ev: PlatformEvent) -> None:
        """A thumbs-up records `correct`; a thumbs-down opens the dialog first, then
        records `unsure`, which the dialog may replace."""
        ref = _ref(ev.value)
        if ref is None or not ev.requester:
            return
        async with self._in_line(ref.run_id, ev.requester) as earlier:
            vote = await self._vote(ev, ref.run_id, Target(ev.conversation, ev.thread_key))
            if vote is None:
                return
            down = ev.action == "fb_down"
            if down:
                await self._open_dialog(ev, ref, vote)
            value: FeedbackValue = "unsure" if down else "correct"
            await self._submit(vote, value, None, thank=not down, after=earlier)

    async def on_dialog(self, ev: PlatformEvent) -> None:
        """The dialog was sent: its choice, or a note alone, which keeps `unsure`. One with
        neither sends nothing, and the click's `unsure` stands, as after closing it."""
        ref = _ref(ev.private)
        if ev.action != DIALOG or ref is None or not ev.requester:
            return
        choice = ev.values.get("choice", "")
        note = ev.values.get("note", "").strip() or None
        value: FeedbackValue | None = (
            cast(FeedbackValue, choice) if choice in CHOICES else "unsure" if note else None
        )
        if value is None:
            return
        async with self._in_line(ref.run_id, ev.requester) as earlier:
            vote = await self._vote(ev, ref.run_id, Target(ref.conversation, ref.thread_key))
            if vote is not None:
                await self._submit(vote, value, note, thank=True, after=earlier)

    @contextlib.asynccontextmanager
    async def _in_line(self, run_id: str, user_id: str) -> AsyncIterator[asyncio.Event | None]:
        """A place in line for the voter's labels of the run, taken on entry, so in the
        order the events came: it yields the click or dialog before it in line, set once
        that was handled, None when there is none. A place is given up only once the one
        before it was handled, also by an event that leaves with no label, so the line
        holds. A thumbs-down keeps its place while its dialog opens, so the dialog's label
        reaches Loom after the click's."""
        key = (run_id, user_id)
        earlier = self._last.get(key)
        mine = self._last[key] = asyncio.Event()
        try:
            yield earlier
        finally:
            try:
                if earlier is not None:
                    await earlier.wait()
            finally:
                # Set even when the wait was cancelled, so no later event waits for ever.
                mine.set()
                if self._last.get(key) is mine:
                    del self._last[key]

    async def _vote(self, ev: PlatformEvent, run_id: str, target: Target) -> _Vote | None:
        """The vote of the event's person, mapped to Loom; None once they were told why
        not."""
        try:
            person = await self._adapter.person(ev.requester)
        except PlatformError as e:
            logs.warning("feedback", result="failed", error=e.code, run_id=run_id)
            await self._private(target, ev.requester, "feedback_failed", {})
            return None
        decision = identity.decide(person, self._cfg.identity)
        if not isinstance(decision, identity.Mapped):
            help = inventory.help_text(self._cfg.ui.help_pointer)
            await self._private(target, ev.requester, "feedback_refused", {"help": help})
            return None
        request_id = "chat-" + secrets.token_hex(12)
        return _Vote(
            run_id, decision.subject, ev.requester, ev.platform, ev.workspace, target, request_id
        )

    async def _open_dialog(self, ev: PlatformEvent, ref: _Ref, vote: _Vote) -> None:
        """The thumbs-down's dialog, with who maintains the answer's sources when Loom says
        within `OWNER_LINE_S`, read acting for the voter. The button carries no source, so
        it names the home namespace's steward."""
        ui, loom = self._cfg.ui, self._cfg.loom
        owner = ""
        if ui.owner_line:
            who = await sources.owner_line(
                self._loom,
                vote.voter,
                (),
                org=loom.org,
                home=loom.namespace,
                request_id=vote.request_id,
                timeout_s=OWNER_LINE_S,
            )
            owner = inventory.text("owner", {"steward": who}) if who else ""
        pointer = ui.help_pointer
        help = inventory.text("help_pointer", {"help_pointer": pointer}) if pointer else ""
        private = {"t": ref.turn_id, "r": ref.run_id, "c": ev.conversation, "h": ev.thread_key}
        dialog = inventory.dialog(
            DIALOG,
            {"owner": owner, "help": help},
            choices=CHOICES,
            note_chars=ref.note_chars,
            private=_value(private),
        )
        try:
            await self._adapter.open_dialog(ev.trigger, dialog)
        except PlatformError as e:
            logs.warning("feedback_dialog_failed", error=e.code, run_id=ref.run_id)

    async def _submit(
        self,
        vote: _Vote,
        value: FeedbackValue,
        note: str | None,
        *,
        thank: bool,
        after: asyncio.Event | None,
    ) -> None:
        """Record the label in Loom once the one before it in line was handled (`after`),
        or locally when Loom does not serve labels, the note dropped; tell the voter when
        neither took it."""
        if after is not None:
            await after.wait()
        try:
            await self._loom.feedback(
                vote.voter, vote.run_id, value, note=note, request_id=vote.request_id
            )
            result = "recorded"
        except LoomFailure as f:
            if not op_not_served(f):
                limit = f.detail.get("limit")
                if f.detail.get("reason") == "note_too_long" and type(limit) is int:
                    vars = {"limit": f"{limit:,}"}
                    await self._private(vote.target, vote.user_id, "feedback_note_too_long", vars)
                else:
                    await self._private(vote.target, vote.user_id, "feedback_failed", {})
                await self._log(vote, value, "failed", code=f.code)
                return
            await self._store.record_feedback_fallback(
                run_id=vote.run_id,
                voter=vote.user_id,
                platform=vote.platform,
                workspace=vote.workspace,
                value=value,
            )
            result = "fallback"
        metrics.ANSWER_FEEDBACK.add(1, {"value": value})
        await self._log(vote, value, result)
        thanked = (vote.run_id, vote.user_id)
        if thank and self._thanked.get(thanked) is None:
            self._thanked.put(thanked, True)
            await self._private(vote.target, vote.user_id, "feedback_thanks", {})

    async def on_delete(self, ev: PlatformEvent) -> None:
        """Delete the answer's messages and charts for the asker or a workspace admin, the
        clicked one last; anyone else is told so privately. Past the turn's retention, the
        clicked message alone, for an admin."""
        ref = _ref(ev.value)
        if ref is None or not ev.requester:
            return
        target = Target(ev.conversation, ev.thread_key)
        turn = await self._store.turn(ref.turn_id)
        if turn is not None and turn.platform != ev.platform:
            turn = None
        try:
            allowed = (turn is not None and ev.requester == turn.requester) or (
                await self._adapter.is_workspace_admin(ev.requester)
            )
        except PlatformError as e:
            logs.warning("delete_failed", error=e.code, run_id=ref.run_id)
            allowed = None
        if not allowed:
            entry = "delete_refused" if allowed is False else "delete_failed"
            await self._private(target, ev.requester, entry, {})
            await self._deleted(ev, ref, "refused" if allowed is False else "failed")
            return
        turn_id = turn.turn_id if turn is not None else None
        clicked = Posted(ev.conversation, ev.key)
        # The clicked message carries the buttons: kept until the rest went, it still offers
        # Delete for whatever the platform kept.
        rest = [posted for posted in _posts(turn) if posted != clicked]
        done = await delete_posts(self._runner, turn_id, rest) and await delete_posts(
            self._runner, turn_id, [clicked]
        )
        if done and turn_id is not None:
            # A chart recorded while those went shows in a second read; one recorded after
            # it finds the answer gone and deletes itself (`delete_charts_if_answer_gone`).
            done = await delete_posts(
                self._runner, turn_id, _posts(await self._store.turn(turn_id))
            )
        if not done:
            await self._private(target, ev.requester, "delete_failed", {})
        await self._deleted(ev, ref, "deleted" if done else "failed")

    async def _deleted(self, ev: PlatformEvent, ref: _Ref, result: str) -> None:
        metrics.DELETIONS.add(1, {"result": result})
        logs.info(
            "delete",
            run_id=ref.run_id,
            turn_id=ref.turn_id,
            conversation_type=await self._conversation_type(ev.workspace, ev.conversation),
            result=result,
        )

    async def _log(self, vote: _Vote, value: str, result: str, *, code: str = "") -> None:
        logs.info(
            "feedback",
            value=value,
            run_id=vote.run_id,
            request_id=vote.request_id,
            conversation_type=await self._conversation_type(
                vote.workspace, vote.target.conversation
            ),
            result=result,
            **({"error": code} if code else {}),
        )

    async def _conversation_type(self, workspace: str, conversation: str) -> str:
        """`im`, `public` or `private`, from the runner's cache when it holds the
        conversation; `unknown` when the lookup failed."""
        ref = ConversationRef(workspace, conversation)
        info = await admission.lookup(self._adapter, ref, cache=self._runner.conversations)
        if info is None:
            return "unknown"
        return _CONVERSATION_TYPES.get(info.kind, "private")

    async def _private(
        self, target: Target, user_id: str, entry: str, vars: Mapping[str, str]
    ) -> None:
        """A note only `user_id` sees; one the platform refused is logged, never raised."""
        payload = inventory.render(self._adapter, entry, vars)
        try:
            await self._adapter.post_private(target, user_id, payload)
        except PlatformError as e:
            logs.warning("private_note_failed", kind=entry, error=e.code)


async def delete_posts(runner: Runner, turn_id: str | None, posts: Sequence[Posted]) -> bool:
    """Delete `posts`, a post already gone counting as deleted, and forget those deleted
    in the turn's record; whether all went. One the platform kept stays recorded, so the
    next Delete finds it."""
    adapter = runner.adapter
    deleted: list[str] = []
    for posted in posts:
        try:
            await adapter.delete(posted)
        except PlatformError as e:
            if e.code not in adapter.SETTLED | adapter.GONE:
                logs.warning("delete_failed", error=e.code, turn_id=turn_id or "")
                continue
        deleted.append(posted.key)
    if turn_id is not None and deleted:
        await runner.store.clear_posted(turn_id, deleted)
    return len(deleted) == len(posts)


async def delete_charts_if_answer_gone(runner: Runner, turn_id: str) -> bool:
    """Delete the charts Delete missed once it removed the turn's answer, as no button is
    left to remove them; whether the answer is gone. A Delete reads the record again once
    it forgot the answer, so a chart it missed was recorded after that read, and this
    check follows each chart's record."""
    turn = await runner.store.turn(turn_id)
    if turn is None or any(item.get("part") == "answer" for item in _held(turn)):
        return False
    await delete_posts(runner, turn_id, _posts(turn))
    return True


def _held(turn: Turn) -> list[Mapping[str, object]]:
    """The posts the turn's record holds."""
    held = turn.marks.get("posted")
    return [item for item in held if isinstance(item, Mapping)] if isinstance(held, list) else []


def _posts(turn: Turn | None) -> list[Posted]:
    """The turn's answer messages and charts, files included, as its record holds them."""
    return [
        Posted(str(item["conversation"]), str(item["key"]), _kind(item))
        for item in (_held(turn) if turn is not None else ())
        if item.get("part") in DELETED and item.get("key")
    ]


def _kind(item: Mapping[str, object]) -> Literal["message", "file"]:
    return "file" if item.get("kind") == "file" else "message"
