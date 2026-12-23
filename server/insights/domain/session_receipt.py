"""One coding session's receipt: what it cost, in three lines and a total that says what it
leaves out, and what it was served, a step an answer. Pure."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.turn_labels import plugin_version_text, silent_counts
from server.memory.domain.session_memory import ServedNow
from server.tasks.domain.session_runs import SessionRun

SHARED_WORK_NOTE: Final = (
    "Consolidation and repository indexing are shared work, not part of a session."
)
# Why a total leaves something out.
NO_AGENT_TURNS: Final = "no_agent_turns"
STARTS_BEFORE: Final = "starts_before"
SESSION_OPEN: Final = "session_open"
SUBAGENTS_NOT_COUNTED: Final = "subagents_not_counted"
SHARED_CONNECTION: Final = "shared_connection"
UNPRICED_MODEL: Final = "unpriced_model"
# A client that has said nothing for this long has gone: its run was never closed.
_OPEN_FOR: Final = timedelta(hours=24)  # not a setting: no client keeps a session silent a day

# What began a recall of a client that declares no trigger, by the hook event it names.
_TRIGGER_OF_HOOK: Final = {
    "SessionStart": "session_start",
    "SubagentStart": "subagent",
    "PreCompact": "compaction",
    "PostToolUseFailure": "error",
}
# The triggers whose cause is a command's name or a path. No other trigger has one to show.
_CAUSED: Final = ("error", "file")


class CostLine(BaseModel):
    usd: float = Field(description="Dollars, to 6 decimal places.")
    input_tokens: int = Field(description="Tokens sent to a model, cached ones included.")
    output_tokens: int = Field(description="Tokens a model wrote.")
    embedding_tokens: int = Field(description="Tokens embedded.")
    estimated: bool = Field(
        description=(
            "Some of it is estimated: a share of a batch split by tokens, or a call whose "
            "provider reported no usage."
        )
    )
    unpriced_calls: int = Field(description="Model calls with no known price, counted as 0.")


class SessionCost(BaseModel):
    agent_model: CostLine | None = Field(
        description="The coding agent's own model; null when its client reported no turns."
    )
    loom_requests: CostLine = Field(description="What Loom spent on the session's calls.")
    loom_background: CostLine = Field(
        description="What Loom spent afterwards on what the session saved."
    )
    total: CostLine | None = Field(description="The three lines; null without agent_model.")
    partial: list[str] = Field(
        description=(
            "Why the numbers may leave something out: no_agent_turns, starts_before, "
            "session_open, subagents_not_counted, shared_connection, unpriced_model."
        )
    )
    shared_work_note: str = Field(description="What no session's cost includes.")


class ServedMemory(BaseModel):
    namespace: str = Field(description="The memory's namespace.")
    memory_key: str = Field(description="The memory's key.")
    version: str = Field(description="The version served, as decimal text; '0' when not recorded.")
    since: str = Field(
        description="What happened to it since: current, changed, deleted, or '' when not known."
    )
    pinned: bool = Field(description="It is pinned now.")
    verified: bool = Field(description="Its text is verified now.")
    used: bool = Field(description="The session reported that it used it.")
    likely_used: bool = Field(description="The client took it for used, from the session.")
    misled: bool = Field(description="The session reported that it sent it the wrong way.")


class MemoryRead(BaseModel):
    ts: datetime = Field(description="When the memories were served.")
    request_id: str = Field(description="The read's request id.")
    trigger: str = Field(
        description=(
            "What began it: session_start, first_prompt, prompt, topic, error, file, "
            "subagent, compaction, agent_search, or unknown."
        )
    )
    cause: Annotated[str, CONTENT] = Field(
        description="The failed command's program and subcommand, or the file's path; else ''."
    )
    operation: str = Field(description="The operation that served them.")
    items: list[ServedMemory] = Field(description="The memories, one entry each.")


class ReadTotals(BaseModel):
    """Counts over every page: used, likely_used, misled and no_signal add up to memories."""

    reads: int = Field(description="Answers that served a memory.")
    memories: int = Field(description="Memories served, once for each answer they were in.")
    used: int = Field(description="Servings reported used.")
    likely_used: int = Field(description="Servings the client took for used.")
    misled: int = Field(description="Servings reported misleading.")
    no_signal: int = Field(description="Servings nothing was reported of.")


@dataclass(frozen=True, slots=True)
class LedgerSum:
    """The spend of one part of a session in one namespace."""

    namespace: str
    # `request`, `worker`, or `unplaced`: background work of a connection that more than
    # one session used
    part: str
    own: int  # the caller's own calls among a `request` part's
    usd: Decimal
    input_tokens: int
    output_tokens: int
    embedding_tokens: int
    unpriced_calls: int
    estimated: bool
    first_ts: datetime
    last_ts: datetime


@dataclass(frozen=True, slots=True)
class TurnSum:
    """The client's own model turns of a session in one namespace."""

    namespace: str
    usd: Decimal
    input_tokens: int
    output_tokens: int
    unpriced_turns: int
    client: str
    first_ts: datetime
    last_ts: datetime


@dataclass(frozen=True, slots=True)
class CallFacts:
    """How a call was made, as its ledger row holds it."""

    via: str
    hook_event: str
    trigger: str
    cause: str


def _newest(runs: Sequence[SessionRun], holds: Callable[[SessionRun], bool]) -> SessionRun | None:
    """The run of `runs` that ended last among those `holds` is true of, an open one by its
    start."""
    return max(
        filter(holds, runs), key=lambda run: run.completed_at or run.started_at, default=None
    )


def is_running(runs: Sequence[SessionRun], last_ts: datetime | None, until: datetime) -> bool:
    """Whether the client has not closed the session yet. Only a coding plugin closes one, so
    only a run that names a plugin's version tells; one silent for a day was never closed."""
    run = _newest(runs, lambda r: bool(plugin_version_text(r.metadata.get("plugin_version"))))
    return (
        run is not None
        and run.completed_at is None
        and last_ts is not None
        and until - last_ts < _OPEN_FOR
    )


def silent_of(runs: Sequence[SessionRun]) -> dict[str, int] | None:
    """How often the client considered a recall and made none, by reason, as its last close
    counted it; None when no close did. Each close holds the session's count so far, so the
    counts of two runs are never added."""
    run = _newest(runs, lambda r: "recall_gate" in r.metadata)
    return None if run is None else silent_counts(run.metadata["recall_gate"])


def _line(sums: Sequence[LedgerSum]) -> CostLine:
    return CostLine(
        usd=_dollars(s.usd for s in sums),
        input_tokens=sum(s.input_tokens for s in sums),
        output_tokens=sum(s.output_tokens for s in sums),
        embedding_tokens=sum(s.embedding_tokens for s in sums),
        estimated=any(s.estimated for s in sums),
        unpriced_calls=sum(s.unpriced_calls for s in sums),
    )


def _agent_line(turns: Sequence[TurnSum]) -> CostLine:
    return CostLine(
        usd=_dollars(t.usd for t in turns),
        input_tokens=sum(t.input_tokens for t in turns),
        output_tokens=sum(t.output_tokens for t in turns),
        embedding_tokens=0,
        estimated=False,
        unpriced_calls=sum(t.unpriced_turns for t in turns),
    )


def _total(lines: Sequence[CostLine]) -> CostLine:
    return CostLine(
        # Each line is a sum of 6-place decimals, so the rounding takes off float noise alone.
        usd=round(sum(line.usd for line in lines), 6),
        input_tokens=sum(line.input_tokens for line in lines),
        output_tokens=sum(line.output_tokens for line in lines),
        embedding_tokens=sum(line.embedding_tokens for line in lines),
        estimated=any(line.estimated for line in lines),
        unpriced_calls=sum(line.unpriced_calls for line in lines),
    )


def _dollars(parts: Iterable[Decimal]) -> float:
    return round(float(sum(parts, Decimal(0))), 6)


def cost_block(
    ledger: Sequence[LedgerSum],
    turns: Sequence[TurnSum],
    runs: Sequence[SessionRun],
    *,
    running: bool,
    starts_before: bool,
) -> SessionCost:
    """The session's cost over the namespaces the caller sees it in, and why it may be more."""
    agent = _agent_line(turns) if turns else None
    requests = _line([s for s in ledger if s.part == "request"])
    background = _line([s for s in ledger if s.part == "worker"])
    lines = [line for line in (agent, requests, background) if line is not None]
    # A close says how many subagents its session started, or null when the client cannot
    # tell. Their turns are not posted, so only a 0 makes the turns whole.
    counted = _newest(runs, lambda run: "subagents" in run.metadata)
    why = {
        NO_AGENT_TURNS: agent is None,
        STARTS_BEFORE: starts_before,
        SESSION_OPEN: running,
        SUBAGENTS_NOT_COUNTED: agent is not None
        and not running
        and (counted is None or counted.metadata["subagents"] != 0),
        SHARED_CONNECTION: any(s.usd or s.unpriced_calls for s in ledger if s.part == "unplaced"),
        UNPRICED_MODEL: any(line.unpriced_calls for line in lines),
    }
    return SessionCost(
        agent_model=agent,
        loom_requests=requests,
        loom_background=background,
        total=_total(lines) if agent is not None else None,
        partial=[reason for reason, holds in why.items() if holds],
        shared_work_note=SHARED_WORK_NOTE,
    )


def trigger_of(operation: str, facts: CallFacts | None) -> str:
    """What began the read of `operation`: what its client declared, else what an older
    client's hook event or the operation tells."""
    if facts is not None:
        if facts.trigger:
            return facts.trigger
        if facts.via == "mcp":
            return "agent_search"
        if facts.hook_event in _TRIGGER_OF_HOOK:
            return _TRIGGER_OF_HOOK[facts.hook_event]
    if operation == "memory.for_file":
        return "file"
    if facts is not None and facts.hook_event == "UserPromptSubmit":
        return "prompt"
    return "unknown"


def reads_of(served: Sequence[ServedNow], facts: Mapping[str, CallFacts]) -> list[MemoryRead]:
    """The session's reads, each with the memories one answer served, in the time order of
    `served`."""
    answers: dict[str, list[ServedNow]] = {}
    for item in served:
        answers.setdefault(item.serving.answer, []).append(item)
    reads = []
    for items in answers.values():
        first = items[0].serving
        how = facts.get(first.request_id)
        trigger = trigger_of(first.operation, how)
        reads.append(
            MemoryRead(
                ts=first.served_at,
                request_id=first.request_id,
                trigger=trigger,
                cause=how.cause if how is not None and trigger in _CAUSED else "",
                operation=first.operation,
                items=[
                    ServedMemory(
                        namespace=s.serving.namespace,
                        memory_key=s.serving.memory_key,
                        version=str(s.serving.version),
                        since=s.since,
                        pinned=s.pinned,
                        verified=s.verified,
                        used=s.outcome == "used",
                        likely_used=s.outcome == "likely_used",
                        misled=s.outcome == "misled",
                    )
                    for s in items
                ],
            )
        )
    return reads


def totals_of(reads: Sequence[MemoryRead]) -> ReadTotals:
    items = [item for read in reads for item in read.items]
    used = sum(item.used for item in items)
    likely_used = sum(item.likely_used for item in items)
    misled = sum(item.misled for item in items)
    return ReadTotals(
        reads=len(reads),
        memories=len(items),
        used=used,
        likely_used=likely_used,
        misled=misled,
        no_signal=len(items) - used - likely_used - misled,
    )
