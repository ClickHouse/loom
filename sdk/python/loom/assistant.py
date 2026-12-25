"""The Loom assistant, asked as this agent's token: `stream` yields an answer as it is
written, `ask` returns it whole. Both send `POST /v1/assistant/chat/completions` with the
agent's namespace; the server checks each citation the answer writes against Loom, as
the caller, when the answer ends. An answer that began is never resent: asking again
is a new answer, with its own spend. `namespaces` names more namespaces for the answer to
read beside its own, `audience` the reader it is written for: the answer reads only
what that reader may also read, and `live=False` runs no live operation. A citation that
fails its check gets the answer one correction turn unless `citation_retry=False`, and
`require_quotes=True` refuses an answer whose doc, memory or live citation carries no
verified quote.

    async for event in agent.assistant.stream("When are deploys frozen?"):
        if isinstance(event, AssistantText):
            print(event.text, end="")
        elif isinstance(event, AssistantTextRetry):
            print("\n(rewriting)")  # the text printed so far is void
        else:  # the AssistantAnswer, last
            print(event.support, [c.text for c in event.citations if c.verified])

`feedback` labels an answer's run (`AssistantAnswer.run_id`) once its answer says it takes
one (`feedback_recorded`).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loom._not_applied import missing_fields, not_applied_error
from loom.errors import LoomError, from_response

if TYPE_CHECKING:
    from loom.agent import Agent

ROUTE = "/v1/assistant/chat/completions"

# How long one read waits by default: the answer is silent while one tool call runs.
DEFAULT_READ_TIMEOUT_S = 300.0

# The fields of the request's `loom` object, each with the field of the answer only a
# server that applied it sends.
_APPLIED = {"namespaces": "namespaces_read", "audience": "audience", "live": "live"}
# What the answer's last event echoes of what it read.
_ECHO = ("namespaces_read", "namespaces_unread_count", "audience", "live")
# The citation kinds that carry a quote: under `require_quotes`, one of them without a
# quote shows the server did not apply the option.
_QUOTED_KINDS = frozenset({"doc", "memory", "live"})
FEEDBACK_ROUTE = "/v1/assistant.feedback.submit"


@dataclass(frozen=True)
class AssistantCitation:
    """One citation the answer wrote: `memory`, `doc`, `help`, `code`, `sql` or `live`, its
    text, whether Loom verified it, why not, the memory key, document source, documentation
    page, code path or live operation it names (`ref`), and a verified help citation's
    section anchor.

    A verified citation also carries what the item of the read it matched holds: its
    `title`, `link`, the `date` to show and which one it is (`date_kind`, `created` or
    `modified`), `modified_at`, `created_at`, when its source last confirmed the copy
    (`synced_at`), its lifecycle `status`, its source's `authority`, whether the read
    covered it whole (`complete`), where the passage sits (`origin`), its `namespace`,
    the `source` that wrote it and that source's kind (`source_kind`), its `tags` and the
    passage of it a provider citation points at, else the start of its text (`snippet`); a
    `sql` citation adds the statement's `sql_digest`. A verified `live` citation carries
    the call it names: its `operation`, the digest of the operation and its bound
    parameters (`parameter_digest`), when the rows were read (`fetched_at`), how many it
    answered (`row_count`), the live `source` it ran on and whether it answered every row
    (`complete`). A `doc`, `memory` or `live` citation may end with a `quote`, as written;
    a verified one's quote is in the text of the item it matched.
    Each is empty where the read carried none, and from an older server. A citation stays
    hashable: the hash leaves out `origin`, which holds a dict."""

    kind: str
    text: str
    verified: bool
    reason: str = ""
    ref: str = ""
    anchor: str = ""
    title: str = ""
    link: str = ""
    date: str = ""
    date_kind: str = ""
    modified_at: str = ""
    created_at: str = ""
    synced_at: str = ""
    status: str = ""
    authority: str = ""
    complete: bool = False
    origin: dict[str, Any] | None = field(default=None, hash=False)
    namespace: str = ""
    source: str = ""
    source_kind: str = ""
    tags: tuple[str, ...] = ()
    snippet: str = ""
    sql_digest: str = ""
    operation: str = ""
    parameter_digest: str = ""
    fetched_at: str = ""
    row_count: int | None = None
    quote: str = ""


@dataclass(frozen=True)
class AssistantStep:
    """One tool call the answer made, as its ledger row shows it: the op, a line saying what
    it did (such as "Couldn't search memories" when the call failed or was refused), and
    whether it succeeded."""

    op: str
    text: str
    ok: bool


@dataclass(frozen=True)
class AssistantText:
    """The next piece of the answer's text."""

    text: str


@dataclass(frozen=True)
class AssistantTextRetry:
    """The text yielded so far is void: a citation or name failed its check, and the answer
    writes its text again from the pieces that follow."""


@dataclass(frozen=True)
class AssistantAnswer:
    """The whole answer: its text, its id (the `run_id` of its ledger rows), the
    model, its checked citations, its token usage and how far it rests on what Loom
    holds (`support`): `supported`, `unsupported`, `unchecked` or `none`, as
    docs/architecture/assistant.md#support defines them; a value this SDK does not know,
    or none from an older server, reads as `unchecked`; and the op and LOOM_* names it
    wrote that the server neither serves nor documents (`unknown_names`).

    `steps`: what it read, oldest first, on a streamed answer; empty when the run made no
    call, when the server could not read the run, or from an older server. `steps_cut`: the
    run held more than 200 ledger rows, so `steps` lists its first ones.

    `namespaces_read`: the namespaces it read, its own first, then each named one its
    caller (and its `audience`) may read; `namespaces_unread_count`: how many named ones it
    left out, never which; `audience`: the audience it was written for, as sent, or '';
    `live`: the `live` option it applied, None when none was sent. Each is empty from an
    older server.

    `feedback_recorded`: whether its run takes a label (`AssistantClient.feedback`); None
    from a server that does not say, which predates answer feedback. `feedback_note_chars`:
    the characters a label's note may hold then, 0 when the run takes none."""

    text: str
    run_id: str
    model: str = ""
    citations: tuple[AssistantCitation, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    support: str = "unchecked"
    unknown_names: tuple[str, ...] = ()
    steps: tuple[AssistantStep, ...] = ()
    steps_cut: bool = False
    namespaces_read: tuple[str, ...] = ()
    namespaces_unread_count: int = 0
    audience: str = ""
    live: bool | None = None
    feedback_recorded: bool | None = None
    feedback_note_chars: int = 0

    @property
    def verified(self) -> tuple[AssistantCitation, ...]:
        """The citations Loom verified."""
        return tuple(c for c in self.citations if c.verified)


@dataclass
class _Reading:
    text: list[str] = field(default_factory=list)
    run_id: str = ""
    model: str = ""
    citations: tuple[AssistantCitation, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    support: str = "unchecked"
    unknown_names: tuple[str, ...] = ()
    steps: tuple[AssistantStep, ...] = ()
    steps_cut: bool = False
    # What the answer echoed of what it read, as the server sent it.
    echo: dict[str, Any] = field(default_factory=dict)
    # Whether its run takes a label, None when the server did not say, and the note bound.
    feedback_recorded: bool | None = None
    feedback_note_chars: int = 0

    def answer(self) -> AssistantAnswer:
        read, unread = self.echo.get("namespaces_read"), self.echo.get("namespaces_unread_count")
        return AssistantAnswer(
            "".join(self.text),
            self.run_id,
            self.model,
            self.citations,
            self.prompt_tokens,
            self.completion_tokens,
            self.support,
            self.unknown_names,
            self.steps,
            self.steps_cut,
            tuple(str(n) for n in read) if isinstance(read, list) else (),
            _int(unread),
            str(self.echo.get("audience") or ""),
            live if isinstance(live := self.echo.get("live"), bool) else None,
            self.feedback_recorded,
            self.feedback_note_chars,
        )


def _citation(c: dict[str, Any]) -> AssistantCitation:
    def text(key: str) -> str:
        return str(c.get(key, ""))

    origin, tags, rows = c.get("origin"), c.get("tags"), c.get("row_count")
    return AssistantCitation(
        text("kind"),
        text("text"),
        c.get("verified") is True,
        text("reason"),
        text("ref"),
        text("anchor"),
        title=text("title"),
        link=text("link"),
        date=text("date"),
        date_kind=text("date_kind"),
        modified_at=text("modified_at"),
        created_at=text("created_at"),
        synced_at=text("synced_at"),
        status=text("status"),
        authority=text("authority"),
        complete=c.get("complete") is True,
        origin=origin if isinstance(origin, dict) else None,
        namespace=text("namespace"),
        source=text("source"),
        source_kind=text("source_kind"),
        tags=tuple(str(t) for t in tags) if isinstance(tags, list) else (),
        snippet=text("snippet"),
        sql_digest=text("sql_digest"),
        operation=text("operation"),
        parameter_digest=text("parameter_digest"),
        fetched_at=str(c.get("fetched_at") or ""),
        row_count=rows if isinstance(rows, int) and not isinstance(rows, bool) else None,
        quote=text("quote"),
    )


def _citations(raw: Any) -> tuple[AssistantCitation, ...]:
    return tuple(_citation(c) for c in raw or [] if isinstance(c, dict))


def _steps(raw: Any) -> tuple[AssistantStep, ...]:
    return tuple(
        AssistantStep(str(s.get("op", "")), str(s.get("text", "")), s.get("ok") is True)
        for s in (raw if isinstance(raw, list) else [])
        if isinstance(s, dict)
    )


def _messages(question: str, history: Sequence[dict[str, str]] | None) -> list[dict[str, str]]:
    return [*(history or []), {"role": "user", "content": question}]


def _options(
    namespaces: Sequence[str] | None,
    audience: str | None,
    live: bool | None,
    citation_retry: bool | None,
    require_quotes: bool,
) -> dict[str, Any]:
    """The request's `loom` object: what the answer reads beyond its own namespace, and
    how its citations are held."""
    options: dict[str, Any] = {}
    if namespaces is not None:
        options["namespaces"] = list(namespaces)
    if audience:
        options["audience"] = audience
    if live is not None:
        options["live"] = live
    if citation_retry is not None:
        options["citation_retry"] = citation_retry
    if require_quotes:
        options["require_quotes"] = True
    return options


class AssistantClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    def _headers(self, namespace: str | None) -> dict[str, str]:
        ns = namespace or self._agent.namespace
        return {"X-Loom-Namespace": ns} if ns else {}

    async def stream(
        self,
        question: str,
        *,
        history: Sequence[dict[str, str]] | None = None,
        namespace: str | None = None,
        namespaces: Sequence[str] | None = None,
        audience: str | None = None,
        live: bool | None = None,
        citation_retry: bool | None = None,
        require_quotes: bool = False,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    ) -> AsyncIterator[AssistantText | AssistantTextRetry | AssistantAnswer]:
        """The answer to `question` about `namespace` (default: this agent's), with
        the earlier turns in `history` (`{"role": "user" | "assistant", "content"}`):
        an `AssistantText` for each piece as it is written, then one `AssistantAnswer`.
        `namespaces` names more namespaces to read (one the caller cannot read is left
        out and counted); `audience` (`user:<id>`, `group:<name>`, `service_account:<id>`
        or `public`) narrows what it reads to what that reader may read too; `live=False`
        runs no live operation. A citation or name that fails its check gets the answer
        one correction turn, whose retry yields an `AssistantTextRetry`: the text yielded
        so far is void, and the answer's text holds only the pieces after the last one.
        `citation_retry=False` turns it off. `require_quotes=True`
        refuses an answer whose doc, memory or live citation carries no verified quote.
        A refusal before the answer starts raises its typed error; a failure once it
        has started (The native assistant failing, the answer limit) raises the same way, after
        the text written so far. A server that did not apply `namespaces`, `audience`,
        `live` or `require_quotes` (a doc, memory or live citation without a quote) raises
        `NotAppliedError` once the answer ends, in place of the answer."""
        body: dict[str, Any] = {"stream": True, "messages": _messages(question, history)}
        if options := _options(namespaces, audience, live, citation_retry, require_quotes):
            body["loom"] = options
        reading = _Reading()
        complete = False
        async with self._agent.transport.stream(
            ROUTE, json=body, headers=self._headers(namespace), read_timeout_s=read_timeout_s
        ) as resp:
            request_id = resp.headers.get("X-Request-Id", "")
            async for line in resp.aiter_lines():
                if line == "data: [DONE]":
                    complete = True
                    continue
                if complete or not line.startswith("data: "):
                    continue
                try:
                    event = json.loads(line[6:])
                except ValueError:
                    continue  # not JSON: skipped, as the server does
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("error"), dict):
                    error = event["error"]
                    # A build that sent no status: the answer failed upstream, as a 503.
                    raise from_response(
                        {"detail": error}, _int(error.get("status")) or 503, request_id=request_id
                    )
                text = _read(event, reading)
                if text:
                    yield AssistantText(text)
                elif event.get("object") == "loom.text_retry":
                    yield AssistantTextRetry()
        if not reading.run_id:
            err = LoomError(f"{ROUTE}: the stream ended before the answer began")
            err.request_id = request_id
            raise err
        if not complete:
            err = LoomError(f"{ROUTE}: the stream ended before completion")
            err.request_id = request_id
            raise err
        missing = missing_fields(_APPLIED, options, reading.echo)
        if require_quotes and any(
            c.kind in _QUOTED_KINDS and not c.quote for c in reading.citations
        ):
            missing.append("require_quotes")
        if missing:
            unapplied = not_applied_error(ROUTE, missing, stored=False)
            unapplied.request_id = request_id
            raise unapplied
        yield reading.answer()

    async def ask(
        self,
        question: str,
        *,
        history: Sequence[dict[str, str]] | None = None,
        namespace: str | None = None,
        namespaces: Sequence[str] | None = None,
        audience: str | None = None,
        live: bool | None = None,
        citation_retry: bool | None = None,
        require_quotes: bool = False,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    ) -> AssistantAnswer:
        """`stream`, whole: the `AssistantAnswer` once the answer ends."""
        async for event in self.stream(
            question,
            history=history,
            namespace=namespace,
            namespaces=namespaces,
            audience=audience,
            live=live,
            citation_retry=citation_retry,
            require_quotes=require_quotes,
            read_timeout_s=read_timeout_s,
        ):
            if isinstance(event, AssistantAnswer):
                return event
        raise AssertionError("unreachable: stream ends with an answer or raises")

    async def feedback(self, run_id: str, label: str, *, note: str | None = None) -> dict[str, Any]:
        """Label one answer by its run id: `correct`, `partly_correct`, `wrong`, `unsure`, or
        `retracted` to withdraw your label. The label is stored under the person the token
        stands for (or acts for), replaces your earlier label on the run, and answers 404 for
        a run you cannot read."""
        body: dict[str, Any] = {"org": self._agent.org, "run_id": run_id, "label": label}
        if note:
            body["note"] = note
        out: dict[str, Any] = await self._agent.transport.post(FEEDBACK_ROUTE, body)
        return out


def _read(event: dict[str, Any], reading: _Reading) -> str:
    """Fold one chunk into `reading`; the text it adds."""
    if event.get("object") == "loom.citations":
        reading.citations = _citations(event.get("citations"))
        reading.support = _support(event.get("support"))
        names = event.get("unknown_names")
        reading.unknown_names = tuple(str(n) for n in names) if isinstance(names, list) else ()
        reading.steps = _steps(event.get("steps"))
        reading.steps_cut = event.get("steps_cut") is True
        reading.echo = {k: event[k] for k in _ECHO if k in event}
        recorded = event.get("feedback_recorded")
        reading.feedback_recorded = recorded if isinstance(recorded, bool) else None
        reading.feedback_note_chars = _int(event.get("feedback_note_chars"))
        return ""
    if event.get("object") == "loom.step":
        return ""  # the steps so far, while the answer streams: the answer carries them
    if event.get("object") == "loom.text_retry":
        # The answer's text starts again: no earlier piece is part of it.
        reading.text.clear()
        return ""
    reading.run_id = reading.run_id or str(event.get("id") or "")
    reading.model = reading.model or str(event.get("model") or "")
    usage = event.get("usage")
    if isinstance(usage, dict):
        reading.prompt_tokens = _int(usage.get("prompt_tokens"))
        reading.completion_tokens = _int(usage.get("completion_tokens"))
    text = ""
    for choice in event.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            text += delta["content"]
    reading.text.append(text)
    return text


_SUPPORTS = ("supported", "unsupported", "unchecked", "none")


def _support(value: Any) -> str:
    """The answer's support as the server sent it; an unknown or missing value is
    `unchecked`."""
    return value if isinstance(value, str) and value in _SUPPORTS else "unchecked"


def _int(value: Any) -> int:
    """A count the server sent, or 0 when it is not one."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):  # Infinity is JSON to json.loads
        return 0


__all__ = [
    "AssistantAnswer",
    "AssistantCitation",
    "AssistantClient",
    "AssistantStep",
    "AssistantText",
    "AssistantTextRetry",
]
