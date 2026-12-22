"""The app's way to Loom: the assistant's chat route, through the Python SDK.

The app asks as its own subject. Each question carries its turn id as the turn key, so
Loom runs one answer per turn however many replicas ask, and tells a second asker
whether that answer is still running or completed.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import loom
from loom.assistant import AssistantAnswer, AssistantStep
from loom.errors import LoomError
from loom.machine import MachineLogin

from loom_chat_app import logs
from loom_chat_app.config import LoomConfig

AGENT_NAME = "chat-app"


@dataclass(frozen=True)
class Asker:
    kind: Literal["app", "person", "automation", "unmapped"]  # app: the app asks as itself
    subject: str = ""
    platform_user: str = ""


@dataclass(frozen=True)
class AskRequest:
    question: str
    history: Sequence[Mapping[str, str]]
    turn_key: str
    request_id: str
    asker: Asker
    options: Mapping[str, Any]


@dataclass(frozen=True)
class AnswerResult:
    text: str
    run_id: str
    request_id: str
    support: str
    outcome: str


@dataclass(frozen=True)
class Step:
    """The steps the answer took so far, at each progress event."""

    steps: tuple[AssistantStep, ...]


@dataclass(frozen=True)
class TextRetry:
    """The text streamed so far is void: the answer writes it again."""


@dataclass(frozen=True)
class Chart:
    """One chart of the answer, just before `Final`."""

    chart: Mapping[str, Any]


@dataclass(frozen=True)
class Final:
    """The whole answer, after the stream ended: the only input a post is built from."""

    answer: AnswerResult


LoomEvent = Step | TextRetry | Chart | Final


class LoomFailure(Exception):
    """Loom refused or failed the question. `reason`, `next_step` and `outcome` are
    Loom's own fields ('' from a server that sends none)."""

    def __init__(
        self,
        code: str,
        *,
        status: int,
        reason: str = "",
        next_step: str = "",
        outcome: str = "",
        request_id: str = "",
        retry_after_s: float | None = None,
        run_id: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.reason = reason
        self.next_step = next_step
        self.outcome = outcome
        self.request_id = request_id
        self.retry_after_s = retry_after_s
        self.run_id = run_id
        self.retryable = retryable

    @classmethod
    def of(cls, e: LoomError, req: AskRequest) -> LoomFailure:
        detail = e.detail

        def text(key: str) -> str:
            return str(detail.get(key) or "")

        retry_after = getattr(e, "retry_after_s", None) or detail.get("retry_after_s")
        return cls(
            e.code,
            status=e.status,
            reason=text("reason"),
            next_step=text("next_step"),
            outcome=text("outcome"),
            request_id=e.request_id or req.request_id,
            retry_after_s=float(retry_after) if retry_after else None,
            run_id=text("run_id"),
            # A status-0 `dependency` error: no answer came, or the response broke off
            # before its end. The SDK never resends a streamed answer, but the turn key
            # makes a resend safe; at the attempt limit the turn is dead-lettered. Any
            # other status-0 error refused the app's own credential (`auth`) or a request
            # the SDK will not send (`input`): it keeps the SDK's flag, so the turn
            # settles `failed` at once, as after a 401, and never `dead`.
            retryable=e.retryable or (e.status == 0 and e.category == "dependency"),
        )

    @classmethod
    def empty(cls, req: AskRequest) -> LoomFailure:
        """The stream ended with no answer and no error."""
        return cls("NO_ANSWER", status=0, request_id=req.request_id, retryable=True)

    @classmethod
    def no_token(cls, req: AskRequest) -> LoomFailure:
        """The token file has held no usable token since the app started; nothing was
        sent."""
        return cls("NO_TOKEN", status=0, request_id=req.request_id, retryable=True)


class LoomClient:
    def __init__(self, cfg: LoomConfig) -> None:
        self._cfg = cfg
        # One login per process, which renews the bot's token before it runs out.
        self._login = (
            MachineLogin(str(cfg.url), cfg.client_id, key_file=str(cfg.key_file))
            if cfg.key_file is not None
            else None
        )
        self._token_seen: tuple[int, int, int] | None = None
        # A token file's agent is built at the first question that finds a token.
        self._agent = self._build_agent(None) if self._login is not None else None
        # Streams open on each agent: an agent replaced by a new token closes after its last.
        self._streams: dict[loom.Agent, int] = {}

    def _build_agent(self, bearer: str | None) -> loom.Agent:
        """An agent on the bot's login, else on `bearer`, which is never blank. Either is
        the one credential: the SDK reads no other, as it would after a blank bearer."""
        cfg = self._cfg
        return loom.Agent(
            cfg.org,
            cfg.namespace,
            AGENT_NAME,
            base_url=str(cfg.url),
            consumer=cfg.consumer,
            api_key=bearer,
            auth=self._login,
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

    @contextlib.asynccontextmanager
    async def _agent_now(self, req: AskRequest) -> AsyncIterator[loom.Agent]:
        """The agent on the current credential, rebuilt when the token file changed. A
        token the SDK refuses to build an agent on, such as one with a line break inside,
        counts as no token: the agent in hand is kept, and the refusal is logged once,
        since the file is read again only when it changes."""
        bearer = self._token_changed()
        if bearer is not None:
            try:
                built = self._build_agent(bearer)
            except LoomError as e:
                logs.warning("token_refused", error=type(e).__name__)
            else:
                retired, self._agent = self._agent, built
                if retired is not None and retired not in self._streams:
                    await retired.close()
        agent = self._agent
        if agent is None:
            raise LoomFailure.no_token(req)
        self._streams[agent] = self._streams.get(agent, 0) + 1
        try:
            yield agent
        finally:
            left = self._streams.pop(agent) - 1
            if left:
                self._streams[agent] = left
            elif agent is not self._agent:
                await agent.close()

    async def answer(self, req: AskRequest) -> AsyncIterator[LoomEvent]:
        """The events of the answer to `req`. The stream is read without progress, so the
        one event is `Final`, once the answer ended. A cancelled caller closes the
        stream, and Loom then releases the turn key. Every SDK error is raised as a
        `LoomFailure`; the bot login's agent is built, and refused, when the client is."""
        try:
            async with self._agent_now(req) as agent:
                async for event in agent.assistant.stream(
                    req.question,
                    history=[dict(h) for h in req.history],
                    namespace=self._cfg.namespace,
                    turn_key=req.turn_key,
                ):
                    if isinstance(event, AssistantAnswer):
                        done = event.completion
                        yield Final(
                            AnswerResult(
                                event.text,
                                event.run_id,
                                (done.request_id if done else "") or req.request_id,
                                event.support,
                                done.outcome if done else "",
                            )
                        )
        except LoomError as e:
            raise LoomFailure.of(e, req) from e

    async def close(self) -> None:
        if self._agent is not None:
            await self._agent.close()
