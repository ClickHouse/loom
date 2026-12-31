"""The app's way to Loom: the assistant's chat route, through the Python SDK.

The app asks as a trusted caller: acting for the person who posted the question, as
itself for an automation, or as itself naming a person Loom cannot map
(`X-Loom-Unmapped-Person`). Each question carries its turn id as the turn key, so Loom
runs one answer per turn however many replicas ask, and tells a second asker whether
that answer is still running or completed. It carries the turn's request id, so Loom's
ledger row of the answer is found by the id the turn's notes show. `classify` decides
what a turn does after a failure. `whoami` and `call` are the checks the app makes before
it asks, `members_in` whether a conversation's members all belong to a group, and
`feedback` records a person's label of an answer acting for them. The client keeps when
Loom last refused a request for want of room, and `no_room_within` tells the status
command whether that was lately.

Every agent comes from one factory, `_build_agent`, on the app's credential (the bot's
login, or the token file's bearer as last read) or on a person's delegated token. The
app's own agent declares nothing and serves readiness, the commands and feedback. Each
answer, and each read under a person's token, runs on a declaring agent (`declared`): on
the app's credential the app's declaring agent, built again only when the credential or
the capsule changes, and under a person's token one built for the request and closed
when it ends. It declares session protection (`X-Loom-Session-Protection: v1`), holding
the process's capsule, which Loom needs before an answer reads a per-item copy: one an
audience's admission admits, or one the asker's own token reads. The app posts an answer
only where it was asked and stores no answer text, as the declaration promises. A capsule
that cannot be created leaves answers undeclared, which reads less (`capsule_ready`).

Each answer Loom marks as reading such copies appends a mark to the capsule's state file.
The app never resumes a capsule. The process holds a lock on each capsule it made until
it removes it, so a start removes only the capsules whose lock no running process holds:
those of earlier starts, which a restarted container keeps. The app replaces its capsule
with a fresh one once the state file passes `CAPSULE_STATE_MAX_BYTES` or the capsule
refused a mark; the old one is removed after the last request holding it, and the last
one at `close`.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import re
import shutil
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import loom
from loom.assistant import (
    AssistantAnswer,
    AssistantChart,
    AssistantCitation,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantNotChecked,
    AssistantProgress,
    AssistantStep,
    AssistantTextRetry,
    ChartDropped,
)
from loom.errors import LoomError
from loom.machine import MachineLogin
from loom.session_protection import SessionProtection, SessionProtectionUnavailable

from loom_chat_app import inventory, logs
from loom_chat_app.admission import Refused
from loom_chat_app.config import RENEW_AHEAD_S, ChatAppConfig, ConfigError

AGENT_NAME = "chat-app"
# The header naming a person Loom has no account for, which a trusted caller asking as
# itself sends.
UNMAPPED_HEADER = "X-Loom-Unmapped-Person"
# Seconds an OVERLOADED answer waits when Loom names no wait.
OVERLOADED_WAIT_S = 5.0
# The codes of a request Loom refused for want of room.
_NO_ROOM = frozenset({"OVERLOADED", "RATE_LIMITED"})
# What a person Loom refuses to act for reads, revoked or deprovisioned: the app's own
# sentence, as for a person the platform deactivated.
SUBJECT_REFUSED = Refused("revoked", "refused", "subject_refused")
# The failure of an answer whose capsule could not record that it read a mirrored item:
# the answer is withheld, and a capsule that refused one mark refuses the next.
SESSION_PROTECTION_UNAVAILABLE = "SESSION_PROTECTION_UNAVAILABLE"
# The failure of a declared answer whose response the SDK could not read, such as a
# proxy's page or a stream cut inside a frame: retried as a cut stream is.
UNREADABLE_RESPONSE = "UNREADABLE_RESPONSE"
# The size past which the capsule's state file is replaced by a fresh capsule's: each mark
# appends two bytes, so about 32,000 marks.
CAPSULE_STATE_MAX_BYTES = 64 * 1024
# The file in a capsule's directory that the process using the capsule holds a lock on.
_LOCK_FILE = "lock"
# The capsules a start makes in turn while another start removes each before it is locked.
_CAPSULE_TRIES = 3


@dataclass(frozen=True)
class Asker:
    # app and automation: the app asks as itself; person: acting for `subject`;
    # unmapped: as itself, naming `platform_user`.
    kind: Literal["app", "person", "automation", "unmapped"]
    subject: str = ""  # person: the verified email, case-folded
    platform_user: str = ""  # unmapped: the platform user id

    @property
    def on_behalf_of(self) -> str | None:
        """Whom a request acts for: a person's subject; None when the app asks as itself."""
        return self.subject if self.kind == "person" else None

    @property
    def unmapped_person(self) -> str:
        """The platform user a request names for an unmapped person; "" for any other."""
        return self.platform_user if self.kind == "unmapped" else ""


@dataclass(frozen=True)
class AskRequest:
    question: str
    history: Sequence[Mapping[str, str]]
    turn_key: str
    request_id: str
    asker: Asker
    options: Mapping[str, Any]
    # The asker's delegated token, which the answer reads under in place of acting for
    # them; None acts for a person asker.
    bearer: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AnswerResult:
    text: str
    run_id: str
    outcome: str
    citations: tuple[AssistantCitation, ...]
    # What the answer echoed: the audience it was read for ('' for none) and the
    # namespaces it read (empty when Loom named none).
    audience: str = ""
    namespaces_read: tuple[str, ...] = ()
    # The coverage of its searches: what they left out, by reason; None without one.
    coverage: Mapping[str, Any] | None = None
    # What Loom did with the history to fit its budget; None from a server that does
    # not fit it.
    history_used: AssistantHistoryUsed | None = None
    # How far the answer rests on what Loom holds: supported, unsupported, unchecked or
    # none, for an answer that found nothing.
    support: str = "unchecked"
    # One entry per distinct search the answer ran, as its sources and filters read.
    searched: tuple[str, ...] = ()
    # Whether it stopped early as a budget ran out, and the calls refused after that.
    wrapped_up: bool = False
    not_checked: tuple[AssistantNotChecked, ...] = ()
    # Its time and cost; None when the stream carried no completion.
    completion: AssistantCompletion | None = None
    # The charts it declared over its own query results, in order, and those Loom left
    # out, each with why.
    charts: tuple[AssistantChart, ...] = ()
    charts_dropped: tuple[ChartDropped, ...] = ()
    # Whether its run takes a label: None when the completion does not say, as from a
    # Loom that predates labels, never read as False; and how long a label's note may be.
    feedback_recorded: bool | None = None
    feedback_note_chars: int = 0
    # Why Loom's outbound screen held the answer back from the audience: block or
    # unavailable; '' when it did not.
    screen_withheld: str = ""
    # The change history of each decision it cites two or more versions of, as Loom sent
    # it: each with its `versions`, every version naming the 1-based number of the citation
    # it rests on and the line to show; empty from a Loom that sends none.
    decision_history: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class Step:
    """The steps the answer took so far, at each progress event."""

    steps: tuple[AssistantStep, ...]


@dataclass(frozen=True)
class TextRetry:
    """The text streamed so far is void: the answer writes it again."""


@dataclass(frozen=True)
class Final:
    """The whole answer, after the stream ended: the only input a post is built from."""

    answer: AnswerResult


LoomEvent = Step | TextRetry | Final


class LoomFailure(Exception):
    """Loom refused or failed the question. `reason`, `next_step` and `outcome` are
    Loom's own fields ('' from a server that sends none); `detail` is the error's whole
    detail, `{}` for a failure no answer carried."""

    def __init__(
        self,
        code: str,
        *,
        status: int,
        reason: str = "",
        next_step: str = "",
        outcome: str = "",
        request_id: str = "",
        run_id: str = "",
        retryable: bool = False,
        retry_after_s: float | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.reason = reason
        self.next_step = next_step
        self.outcome = outcome
        self.request_id = request_id
        self.run_id = run_id
        self.retryable = retryable
        self.retry_after_s = retry_after_s  # the wait Loom asked for, when it named one
        self.detail: Mapping[str, Any] = detail or {}

    @property
    def subject_refused(self) -> bool:
        """Whether Loom refused to act for the person (`SUBJECT_REFUSED`)."""
        return self.code == "AUTH_INSUFFICIENT" and self.reason == "subject_refused"

    @classmethod
    def of(cls, e: LoomError, request_id: str) -> LoomFailure:
        detail = e.detail

        def text(key: str) -> str:
            return str(detail.get(key) or "")

        return cls(
            e.code,
            status=e.status,
            reason=text("reason"),
            next_step=text("next_step"),
            outcome=text("outcome"),
            request_id=e.request_id or request_id,
            run_id=text("run_id"),
            # A status-0 `dependency` error: no answer came, or the response broke off
            # before its end. The SDK never resends a streamed answer, but the turn key
            # makes a resend safe; at the attempt limit the turn is dead-lettered. Any
            # other status-0 error refused the app's own credential (`auth`) or a request
            # the SDK will not send (`input`): it keeps the SDK's flag, so the turn
            # settles `failed` at once, as after a 401, and never `dead`.
            retryable=e.retryable or (e.status == 0 and e.category == "dependency"),
            retry_after_s=_wait(e),
            detail=detail,
        )

    @classmethod
    def empty(cls, req: AskRequest) -> LoomFailure:
        """The stream ended with no answer and no error."""
        return cls("NO_ANSWER", status=0, request_id=req.request_id, retryable=True)

    @classmethod
    def no_token(cls, request_id: str) -> LoomFailure:
        """The token file has held no usable token since the app started; nothing was
        sent."""
        return cls("NO_TOKEN", status=0, request_id=request_id, retryable=True)


@dataclass(frozen=True)
class PostNote:
    """Post the note `entry` and settle the turn failed with `outcome` and `reason`."""

    entry: str
    vars: Mapping[str, str]
    outcome: str
    reason: str


@dataclass(frozen=True)
class Retry:
    """Back to `stored` after `after_s`, the attempt counted."""

    after_s: float
    reason: str


@dataclass(frozen=True)
class Requeue:
    """Loom had no room for the answer: back to `admitted` after `after_s`, the attempt
    not counted and the turn's wait for a slot kept, unless that wait would pass
    `limits.queue_wait_s`."""

    after_s: float
    reason: str


Action = PostNote | Retry | Requeue

# The outcomes asking again cannot change: their note says where to get help.
_HELPED = frozenset({"refused", "disabled", "misconfigured"})
_NOT_IDENTIFIER = re.compile(r"[^a-z0-9_:.-]")


def bounded(text: str) -> str:
    """An outcome or reason Loom sent, as the store and the metrics keep one: at most 48
    of a-z, 0-9, `_`, `:`, `.` and `-`."""
    return _NOT_IDENTIFIER.sub("_", text.lower())[:48]


def classify(f: LoomFailure, *, help_pointer: str, lease_ttl_s: int, backoff_s: float) -> Action:
    """What a turn does after Loom refused or failed its question. The asker reads
    Loom's own next step, or a fixed sentence when Loom sent none; a failure that left
    no answer at all is asked again."""
    if f.code == SESSION_PROTECTION_UNAVAILABLE:
        # The answer was withheld, and asking again would be withheld the same way.
        return PostNote("unavailable", {"request_id": f.request_id}, "error", bounded(f.code))
    if f.code == "ANSWER_ALREADY_STARTED" and f.reason == "completed":
        # The answer ended and no post of it was found: the replica that ran it stopped.
        return PostNote("lost_answer", {"request_id": f.request_id}, "duplicate", "completed")
    if f.code == "ANSWER_ALREADY_STARTED" and f.reason == "running":
        # Another replica's request runs it: by the end of its lease it posted or stopped.
        return Retry(lease_ttl_s, "running")
    if (f.status == 0 and f.retryable) or (f.code == "BACKEND_UNAVAILABLE" and not f.next_step):
        # No answer came: a cut stream, a proxy's page, an unreachable server, no token yet.
        return Retry(backoff_s, bounded(f.code) or "unreachable")
    if f.code == "OVERLOADED":
        # Loom ran nothing: asking again within the turn's wait costs nothing.
        wait = max(OVERLOADED_WAIT_S if f.retry_after_s is None else f.retry_after_s, 1.0)
        return Requeue(wait, bounded(f.reason) or "overloaded")
    if f.subject_refused:
        refused, vars = SUBJECT_REFUSED, {"help": inventory.help_text(help_pointer)}
        return PostNote(refused.entry, vars, refused.outcome, refused.reason)
    if f.next_step:
        vars = {
            "next_step": f.next_step,
            "help": inventory.help_text(help_pointer) if f.outcome in _HELPED else "",
            "request_id": f.request_id,
        }
        return PostNote(
            "loom_failure", vars, bounded(f.outcome) or "error", bounded(f.reason or f.code)
        )
    return PostNote("unavailable", {"request_id": f.request_id}, "error", bounded(f.code))


class LoomClient:
    def __init__(
        self, app: ChatAppConfig, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._cfg = cfg = app.loom
        self._monotonic = monotonic
        # When Loom last refused a request of this process for want of room, by
        # `monotonic`, which a step of the wall clock never moves; None before.
        self._no_room_at: float | None = None
        # One login per process, which renews the bot's token before it runs out.
        self._login = (
            MachineLogin(
                str(cfg.url),
                cfg.client_id,
                key_file=str(cfg.key_file),
                renew_before_s=app.readiness.token_min_left_s + RENEW_AHEAD_S,
            )
            if cfg.key_file is not None
            else None
        )
        self._token_seen: tuple[int, int, int] | None = None
        # The token file's bearer the app's own agent was last built on; None before one.
        self._file_bearer: str | None = None
        # The capsules of earlier starts go first: the app never resumes one.
        _remove_earlier(cfg.session_protection_dir)
        # The lock on each capsule this process made, held until the capsule is removed.
        self._locks: dict[SessionProtection, int] = {}
        # The capsule every declaring agent holds, made before the first agent; None when
        # it could not be made, and answers then go out undeclared.
        self._capsule = self._new_capsule()
        # Requests open on each capsule: a replaced capsule is removed after its last.
        self._holding: dict[SessionProtection, int] = {}
        # A token file's agent is built at the first call that finds a token.
        self._agent = self._build_agent(declare=False) if self._login is not None else None
        # The app's declaring agent, on its credential and the capsule: built at the first
        # answer after either changed.
        self._declaring: loom.Agent | None = None
        # Calls open on each agent: a replaced agent closes after its last.
        self._streams: dict[loom.Agent, int] = {}

    @property
    def capsule_ready(self) -> bool:
        """Whether answers declare session protection: the process holds a capsule."""
        return self._capsule is not None

    @property
    def bot_agent(self) -> loom.Agent:
        """The agent on the bot's login, whose key a code redemption and a delegation
        exchange prove. The config refuses delegation with a token file."""
        agent = self._agent
        if self._login is None or agent is None:
            detail = "consented delegation needs the bot's key"
            raise ConfigError("delegation_needs_key", "delegation.enabled", detail)
        return agent

    def _build_agent(self, *, declare: bool, bearer: str | None = None) -> loom.Agent:
        """An agent on `bearer` (a person's delegated token, or a token file's new
        bearer), else on the bot's login, else on the token file's bearer as last read;
        none of them is ever blank, so the SDK reads no other credential, as it would
        after a blank bearer. `declare`: it holds the capsule and declares session
        protection, while the process holds one."""
        cfg = self._cfg
        credential: dict[str, Any] = (
            {"api_key": bearer}
            if bearer is not None
            else {"auth": self._login}
            if self._login is not None
            else {"api_key": self._file_bearer}
        )
        protection: dict[str, Any] = (
            {"session_protection": self._capsule, "declare_session_protection": True}
            if declare and self._capsule is not None
            else {}
        )
        return loom.Agent(
            cfg.org,
            cfg.namespace,
            AGENT_NAME,
            base_url=str(cfg.url),
            consumer=cfg.consumer,
            **credential,
            **protection,
        )

    def _token_changed(self) -> str | None:
        """The token file's new bearer, when the file changed since it last held one.
        An empty or missing file, as a rotation leaves it for a moment, or one that is not
        UTF-8, holds none: the agent keeps the token it has, and the file is read again
        at the next question."""
        path = self._cfg.token_file
        if path is None:
            return None
        try:
            stat = path.stat()
            seen = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if seen == self._token_seen:
                return None
            bearer = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not bearer:
            return None
        self._token_seen = seen
        return bearer

    async def _reread(self) -> None:
        """Rebuild the app's own agent when the token file changed. A token the SDK
        refuses to build an agent on, such as one with a line break inside, counts as no
        token: the agent in hand is kept, and the refusal is logged once, since the file is
        read again only when it changes."""
        bearer = self._token_changed()
        if bearer is None:
            return
        try:
            built = self._build_agent(declare=False, bearer=bearer)
        except LoomError as e:
            logs.warning("token_refused", error=type(e).__name__)
            return
        retired = self._agent, self._declaring
        self._agent, self._declaring, self._file_bearer = built, None, bearer
        await self._retire(*retired)

    async def _retire(self, *agents: loom.Agent | None) -> None:
        """Close each replaced agent no call is open on; `_agent_now` closes the others
        after their last call."""
        for agent in agents:
            if agent is not None and agent not in self._streams:
                await agent.close()

    def _declaring_now(self) -> loom.Agent | None:
        """The app's declaring agent, built when there is none yet; while the process
        holds no capsule, its own agent, which declares nothing."""
        if self._capsule is None or self._agent is None:
            return self._agent
        if self._declaring is None:
            self._declaring = self._build_agent(declare=True)
        return self._declaring

    @contextlib.asynccontextmanager
    async def _agent_now(
        self, request_id: str, *, declare: bool = False
    ) -> AsyncIterator[loom.Agent]:
        """The app's agent on the current credential, the token file read again first:
        its declaring agent when `declare`, else its own, which declares nothing."""
        await self._reread()
        agent = self._declaring_now() if declare else self._agent
        if agent is None:
            raise LoomFailure.no_token(request_id)
        self._streams[agent] = self._streams.get(agent, 0) + 1
        try:
            yield agent
        finally:
            left = self._streams.pop(agent) - 1
            if left:
                self._streams[agent] = left
            elif agent is not self._agent and agent is not self._declaring:
                await agent.close()

    @contextlib.asynccontextmanager
    async def _agent_for(self, bearer: str) -> AsyncIterator[loom.Agent]:
        """A declaring agent on a person's delegated token, closed on exit."""
        agent = self._build_agent(declare=True, bearer=bearer)
        try:
            yield agent
        finally:
            await agent.close()

    @contextlib.asynccontextmanager
    async def declared(
        self, bearer: str | None = None, *, request_id: str = ""
    ) -> AsyncIterator[loom.Agent]:
        """A declaring agent for one answer request, or one read under a person's
        delegated token: one built on `bearer` and closed on exit, else the app's
        declaring agent on its credential as it is now (`_agent_now`), with `LoomFailure`
        `NO_TOKEN` while the token file has held no usable token. A spent capsule is
        replaced first, and the capsule the agent holds is kept until the request ends."""
        capsule = self._capsule
        if capsule is not None and _spent(capsule):
            await self._replace(capsule)
        agents = (
            self._agent_now(request_id, declare=True) if bearer is None else self._agent_for(bearer)
        )
        async with agents as agent:
            held = agent.transport.session_protection
            if held is not None:
                self._holding[held] = self._holding.get(held, 0) + 1
            try:
                yield agent
            finally:
                if held is not None:
                    self._release(held)

    def _release(self, capsule: SessionProtection) -> None:
        """One request holding `capsule` ended: a replaced capsule goes after its last."""
        left = self._holding.pop(capsule) - 1
        if left:
            self._holding[capsule] = left
        elif capsule is not self._capsule:
            self._drop(capsule)

    def _new_capsule(self) -> SessionProtection | None:
        """A fresh capsule, locked until `_drop` removes it; None when none can be made."""
        made = _capsule(self._cfg.session_protection_dir)
        if made is None:
            return None
        capsule, lock = made
        self._locks[capsule] = lock
        return capsule

    def _drop(self, capsule: SessionProtection) -> None:
        """Remove a capsule no request holds, then release its lock."""
        _remove(capsule, self._locks.pop(capsule))

    async def _replace(self, spent: SessionProtection) -> None:
        """A fresh capsule in place of `spent`, which is removed after the last request
        holding it; the next answer builds the app's declaring agent on the new one. When
        none can be made, answers go out undeclared and readiness warns."""
        if spent is not self._capsule:
            return  # another request replaced it already
        self._capsule = self._new_capsule()
        retired, self._declaring = self._declaring, None
        if spent not in self._holding:
            self._drop(spent)
        await self._retire(retired)

    async def answer(self, req: AskRequest) -> AsyncGenerator[LoomEvent, None]:
        """The events of the answer to `req`: a `Step` at each progress event, a
        `TextRetry` when the answer writes its text again, then `Final` once the stream
        ended. Text pieces never surface: nothing is posted before the answer is whole
        and its citations are checked, so the answer asks for the correction turn, whose
        voided text is never shown. It runs on a declaring agent (`declared`), under the
        asker's delegated token when `req.bearer` names one, else on the app's credential,
        acting for a person asker. A cancelled caller closes the stream, and Loom then
        releases the turn key. Every SDK error is raised as a `LoomFailure`, and so is a
        response the SDK withheld for session protection (`_withheld`)."""
        asker = req.asker
        unmapped = {UNMAPPED_HEADER: asker.unmapped_person} if asker.unmapped_person else {}
        acting_for = asker.on_behalf_of if req.bearer is None else None
        try:
            async with self.declared(req.bearer, request_id=req.request_id) as agent:
                try:
                    async for event in agent.assistant.stream(
                        req.question,
                        history=[dict(h) for h in req.history],
                        namespace=self._cfg.namespace,
                        turn_key=req.turn_key,
                        request_id=req.request_id,
                        on_behalf_of=acting_for,
                        extra_headers=unmapped,
                        progress=True,
                        citation_retry=True,
                        **req.options,
                    ):
                        if isinstance(event, AssistantProgress):
                            yield Step(event.steps)
                        elif isinstance(event, AssistantTextRetry):
                            yield TextRetry()
                        elif isinstance(event, AssistantAnswer):
                            yield Final(_result(event))
                except SessionProtectionUnavailable:
                    # Told apart while the request still holds its capsule.
                    raise await self._withheld(agent, req.request_id) from None
        except LoomError as e:
            raise self._failure(e, req.request_id) from e

    async def _withheld(self, agent: loom.Agent, request_id: str) -> LoomFailure:
        """Why the SDK withheld an answer `agent` declared: the capsule could not record a
        mirrored item, or the SDK could not read the response, such as a proxy's page or
        a stream cut inside a frame. The SDK marked the capsule in the second case
        already, so one more mark, which changes nothing for a working capsule, tells
        them apart: a mark that fails is `SESSION_PROTECTION_UNAVAILABLE`, logged by class
        alone, and the capsule is replaced; one that holds is `UNREADABLE_RESPONSE`,
        retried as a cut stream is."""
        capsule = agent.transport.session_protection
        if capsule is not None:
            try:
                await asyncio.to_thread(capsule.mark)
            except SessionProtectionUnavailable:
                logs.error("session_protection_unavailable", error="SessionProtectionUnavailable")
                await self._replace(capsule)
                return LoomFailure(SESSION_PROTECTION_UNAVAILABLE, status=0, request_id=request_id)
        return LoomFailure(UNREADABLE_RESPONSE, status=0, request_id=request_id, retryable=True)

    def _failure(self, e: LoomError, request_id: str) -> LoomFailure:
        """`e` as a `LoomFailure`, its time kept when Loom had no room for the request."""
        if e.code in _NO_ROOM:
            self._no_room_at = self._monotonic()
        return LoomFailure.of(e, request_id)

    def no_room_within(self, seconds: float) -> bool:
        """Whether Loom refused a request of this process for want of room in the last
        `seconds`, measured on the clock that kept the refusal's time."""
        at = self._no_room_at
        return at is not None and self._monotonic() - at <= seconds

    async def whoami(
        self,
        *,
        on_behalf_of: str | None,
        request_id: str,
        ceiling_access: bool = False,
        delegation: bool = False,
    ) -> dict[str, Any]:
        """`/v1/whoami` for the app's token, acting for `on_behalf_of` when named, with
        `ceiling_access` and the bot's `delegation` registration each asked for only when
        set; `LoomFailure` when Loom refused or could not be reached."""
        headers = {"X-Loom-On-Behalf-Of": on_behalf_of} if on_behalf_of else {}
        asked = {"ceiling_access": ceiling_access, "delegation": delegation}
        params = {name: "true" for name, on in asked.items() if on} or None
        try:
            async with self._agent_now(request_id) as agent:
                return await agent.transport.request_json(
                    "GET", "/v1/whoami", params=params, headers=headers, request_id=request_id
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e

    async def health_ready(self, *, request_id: str) -> int:
        """The status `/v1/health/ready` answers; `LoomFailure` when Loom answered an
        error or could not be reached."""
        try:
            async with self._agent_now(request_id) as agent:
                resp = await agent.transport.request(
                    "GET", "/v1/health/ready", request_id=request_id
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e
        return resp.status_code

    async def call(
        self,
        op: str,
        body: Mapping[str, Any],
        *,
        request_id: str,
        on_behalf_of: str | None = None,
        unmapped_person: str = "",
    ) -> dict[str, Any]:
        """The op's answer to `body`, sent as given, acting for `on_behalf_of` when named,
        else naming `unmapped_person` when given; `LoomFailure` when Loom refused or could
        not be reached."""
        headers = {"X-Loom-On-Behalf-Of": on_behalf_of} if on_behalf_of else {}
        if unmapped_person and not on_behalf_of:
            headers[UNMAPPED_HEADER] = unmapped_person
        try:
            async with self._agent_now(request_id) as agent:
                result = await agent.transport.post_with_meta(
                    f"/v1/{op}", dict(body), request_id=request_id, extra_headers=headers
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e
        return result.data

    async def feedback(
        self, voter: str, run_id: str, label: str, *, note: str | None, request_id: str
    ) -> None:
        """Label the answer's run acting for `voter` (a verified email), so the label is
        stored as theirs; `LoomFailure` when Loom refused or could not be reached."""
        # The SDK's `AssistantClient.feedback` sends no acting-for header or request id.
        body = {"org": self._cfg.org, "run_id": run_id, "label": label}
        await self.call(
            "assistant.feedback.submit",
            body | ({"note": note} if note else {}),
            request_id=request_id,
            on_behalf_of=voter,
        )

    async def members_in(self, group: str, persons: Sequence[str], *, request_id: str) -> bool:
        """Whether every one of `persons` (verified emails) is a member of `group`
        (`group:<id>`, one the app's bot is registered for), as the app itself;
        `LoomFailure` when Loom refused or could not be reached."""
        found = await self.call(
            "identity.members_in", {"group": group, "persons": list(persons)}, request_id=request_id
        )
        return found.get("all_members") is True and not found.get("unresolved")

    async def close(self) -> None:
        """Close the agents, and remove the capsule after the last request holding it."""
        for agent in (self._agent, self._declaring):
            if agent is not None:
                await agent.close()
        capsule, self._capsule = self._capsule, None
        if capsule is not None and capsule not in self._holding:
            self._drop(capsule)


def _capsule(base: Path) -> tuple[SessionProtection, int] | None:
    """A new session protection capsule in `base`, with the lock this process holds on
    it; None, logged by class alone, when it cannot be made there. One another start
    removed before it was locked is made again."""
    for _ in range(_CAPSULE_TRIES):
        try:
            made = SessionProtection.create(base=base)
        except SessionProtectionUnavailable:
            break
        lock = _lock(made)
        if lock is not None:
            return made, lock
    logs.error("session_protection_unavailable", error="SessionProtectionUnavailable")
    return None


def _lock(capsule: SessionProtection) -> int | None:
    """The descriptor of an exclusive lock on the capsule's lock file, which no other
    process may take while it is open; None when another process holds the lock or the
    capsule is gone."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    try:
        fd = os.open(capsule.base / capsule.id / _LOCK_FILE, flags, 0o600)
    except OSError:
        return None
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # A start that removed the capsule before the lock was taken unlinked the file.
        if os.fstat(fd).st_nlink:
            return fd
    os.close(fd)
    return None


def _spent(capsule: SessionProtection) -> bool:
    """Whether the capsule's state file (`<base>/<id>/state`, the SDK's layout) passed
    `CAPSULE_STATE_MAX_BYTES`; one that cannot be read is spent too."""
    try:
        return (capsule.base / capsule.id / "state").stat().st_size >= CAPSULE_STATE_MAX_BYTES
    except OSError:
        return True


def _remove(capsule: SessionProtection, lock: int) -> None:
    """Delete a capsule no request holds, then release its `lock`; logged by class alone
    when it cannot be deleted, and not at all when it is gone already."""
    try:
        shutil.rmtree(capsule.base / capsule.id)
    except FileNotFoundError:
        pass
    except OSError as e:
        logs.warning("session_protection_not_removed", error=type(e).__name__)
    os.close(lock)


def _remove_earlier(base: Path) -> None:
    """Delete the capsules earlier starts left in `base`, which a restarted container
    keeps: those whose lock no running process holds. Nothing else there."""
    try:
        names = [path.name for path in base.iterdir()]
    except OSError:
        return  # none yet: `_capsule` makes the directory
    for name in names:
        try:
            earlier = SessionProtection.open({"base": str(base), "id": name})
        except SessionProtectionUnavailable:
            continue  # not a capsule
        if (lock := _lock(earlier)) is not None:
            _remove(earlier, lock)


def _wait(e: LoomError) -> float | None:
    """The seconds Loom asked the caller to wait: its detail's `retry_after_s`, which
    Loom's `Retry-After` header repeats; None when it named none. The SDK's own
    `retry_after_s` is not read, since it holds a one-second default when Loom named no
    wait."""
    named = e.detail.get("retry_after_s")
    if isinstance(named, int | float) and not isinstance(named, bool) and named >= 0:
        return float(named)
    return None


def _result(answer: AssistantAnswer) -> AnswerResult:
    done = answer.completion
    return AnswerResult(
        answer.text,
        answer.run_id,
        done.outcome if done else "",
        answer.citations,
        answer.audience,
        answer.namespaces_read,
        answer.coverage,
        answer.history_used,
        answer.support,
        answer.searched,
        answer.wrapped_up,
        answer.not_checked,
        done,
        answer.charts,
        answer.charts_dropped,
        done.feedback_recorded if done else None,
        done.feedback_note_chars if done else 0,
        answer.screen_withheld,
        answer.decision_history,
    )
