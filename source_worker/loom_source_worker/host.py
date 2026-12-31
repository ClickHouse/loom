"""One run of the document worker beside an account host.

The host's job calls `run_once` with the two functions of its tool channel and the
state it keeps from one run to the next. The run reaches the upstream and Loom through
the two functions alone: it holds no credential, opens no listener and starts no model
turn. What needs a person is in the summary; raising a notice from it is the job's work.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .host_backend import READER, CallTool, HostBackend, ListTools, Spacings, guarded
from .loom_client import ToolCallerLoom
from .mapping import Mapping, digest, load
from .mapping_budget import MappingRefused
from .mapping_read import transport
from .sync import Resting, SyncLimits, TurnReport, run_turn
from .sync_types import ToolResult
from .upstream_http import REQUEST_TIMEOUT_S, loop_time

log = logging.getLogger(__name__)

# The connection and the tool the host's `call_tool` is given for a Loom op: the
# server's generic op tool, called as the host identity. It is never a source.
LOOM_REF = "loom"
LOOM_OP_TOOL = "loom_op"
# What a request holds around a put's arguments: the op tool's own arguments, the org
# and the channel's frame.
PUT_HEADROOM_BYTES = 4096
# The profile digests one claim names at most.
MAX_MAPPINGS = 64


@dataclass(frozen=True)
class HostLimits:
    """`turns`: the turns one run starts at most. `documents_per_turn`: the uploads one
    turn sends at most. `request_bytes`: the longest request the host's channel
    carries; None for a channel with no cap. `call_timeout_s`: how long one tool call
    of a turn lasts at most, the first with the tool listing it starts with."""

    turns: int = 8
    documents_per_turn: int = 40
    request_bytes: int | None = None
    call_timeout_s: float = REQUEST_TIMEOUT_S


@dataclass
class HostState:
    """What the job keeps from one `run_once` to the next and gives each run, one run at
    a time: the spacing of each connection's calls under each mapping, and the profiles
    their pace leaves out of the claims (`sync.Resting`). A mapping's pace then holds
    from one run to the next as it does from one turn to the next. A new state, as in a
    new process, holds no pace. `clock` reads the time a run's turns, paces and rests
    are measured on, and `sleep` waits on it: the running loop's by default."""

    spacings: Spacings = field(default_factory=dict)
    resting: Resting = field(default_factory=Resting)
    clock: Callable[[], float] = loop_time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


@dataclass(frozen=True)
class RunSummary:
    """What one run did. `turns` are the turns it ran, in order. `attention` names the
    sources that wait for a person, as the claim that found nothing due answered them:
    none of a profile that claim left out for its pace. `served` is false when the
    server does not serve the turn ops."""

    turns: list[TurnReport] = field(default_factory=list)
    attention: list[dict[str, str]] = field(default_factory=list)
    served: bool = True


def load_mappings(directory: Path) -> dict[str, Mapping]:
    """The read mappings of `directory`, one a `*.json` file, by digest. A file that
    is no mapping raises `ValueError` naming the file (`MappingRefused`, with the file
    before its key path, for one over the complexity budget), and so do more mappings
    than a claim names. A mapping with a call that is no tool call is left out with a
    warning: the host's channel calls tools only, so no claim names its digest and its
    source waits for a worker that runs it, as one with no worker does."""
    mappings: dict[str, Mapping] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            mapping = load(path.read_bytes())
        except MappingRefused as e:
            raise MappingRefused(e.rule, f"{path.name}:{e.where}") from None
        except ValueError as e:
            raise ValueError(f"mapping {path.name} is refused: {e}") from None
        if transport(mapping) != "tool":
            log.warning("mapping %s is left out: this worker calls tools only", path.name)
            continue
        mappings[digest(mapping)] = mapping
    if len(mappings) > MAX_MAPPINGS:
        raise ValueError(f"a worker holds at most {MAX_MAPPINGS} mappings")
    return mappings


async def run_once(
    *,
    call_tool: CallTool,
    list_tools: ListTools,
    mappings_dir: Path,
    allowed_refs: Iterable[str],
    org: str,
    home_namespace: str,
    limits: HostLimits,
    state: HostState,
) -> RunSummary:
    """Run turns of the sources assigned to the host identity in `home_namespace` until
    none is due, a turn stops short of its last commit, or `limits.turns` ran. A
    profile whose mapping's pace ended a turn that a turn claimed sooner could not go on
    from (`sync.TurnReport.paced_until`) is left out of the claims until that pace lets
    its next request start (`sync.Resting`), and the run ends when every profile is left
    out.
    `call_tool` and `list_tools` are the host's functions; `allowed_refs` are the
    connections the host allowed for indexing; `state` is what the job keeps from one
    run to the next, which the run updates."""
    mappings = load_mappings(mappings_dir)
    if not mappings:
        # A claim names at least one digest: without a mapping nothing can be claimed.
        return RunSummary()

    async def loom_op(request: dict[str, Any]) -> ToolResult:
        return await guarded(call_tool, LOOM_REF, LOOM_OP_TOOL, request)

    backend = HostBackend(
        call_tool,
        list_tools,
        mappings=mappings,
        allowed_refs=frozenset(allowed_refs) - {LOOM_REF},
        home_namespace=home_namespace,
        call_timeout_s=limits.call_timeout_s,
        spacings=state.spacings,
        clock=state.clock,
        sleep=state.sleep,
    )
    most = limits.request_bytes
    sync_limits = SyncLimits(
        documents_per_turn=limits.documents_per_turn,
        max_put_bytes=None if most is None else most - PUT_HEADROOM_BYTES,
    )
    clock, digests = state.clock, sorted(mappings)
    resting = state.resting
    turns: list[TurnReport] = []
    while len(turns) < limits.turns:
        claimable = resting.claimable(digests, clock())
        if not claimable:
            # Every profile waits for its pace: a later run claims each once it is back.
            break
        report = await run_turn(
            ToolCallerLoom(loom_op, org=org),
            backend,
            readers=[READER],
            digests=claimable,
            limits=sync_limits,
            now=clock,
            sleep=state.sleep,
        )
        if report.outcome == "unavailable":
            return RunSummary(turns, served=False)
        if report.outcome == "none":
            return RunSummary(turns, report.attention)
        turns.append(report)
        # A turn whose last commit was lost or refused rests its profile too: the state
        # carries the rest to the job's next run.
        resting.note(report)
        if report.outcome != "done":
            # The claim was lost or the server refused an op: the next run claims again.
            break
    return RunSummary(turns)
