"""The live plane's typed values: a registration, its operations, one leg the broker runs
and what the leg answered.

A leg is one call to one upstream: a connected source's native search, a named operation
of a registered database, a re-read of one cited item. Its runner reads its `LegContext`
and answers an `EngineAnswer`, or raises `LegFailure` with a classified state; the broker
(`server.live.app.broker`) turns either into the leg's `LegResult`. Parameters, statements,
queries and items are never logged, traced or stored: their reprs leave them out.

No I/O: the broker, the engines and other planes import these types.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from server.core.read_envelope import LegState

CredentialMode = Literal["service", "connected", "obo", "none"]
Engine = Literal["native", "clickhouse", "mapped", "promql", "postgres", "composite"]
LegKind = Literal["search", "op", "verify", "sql", "promql"]
OpKind = Literal["query", "get", "status", "search"]
type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]

# The time a ClickHouse leg's runner gets between stopping its statement and the broker's
# outer cut, to send the statement's cancel: the leg's stop time is this, or half the time
# left when less, before the cut.
# not a setting: a protocol bound, alike on every deployment
CANCEL_WAIT_S: Final = 2.0


@dataclass(frozen=True, slots=True)
class Limits:
    """A registration's options; a spec may only narrow them."""

    # The longest one leg of the registration may run.
    max_execution_s: float = 60.0


@dataclass(frozen=True, slots=True)
class Registration:
    """A governed upstream a leg reads, as the broker sees it. The connection fields stay
    in the store row."""

    org: str
    namespace: str
    source_name: str
    source_id: str
    engine: Engine
    credential_mode: CredentialMode
    generation: int
    # A connected registration's owner subject.
    owner: str = ""
    limits: Limits = Limits()
    state: Literal["pending", "ready", "refused"] = "ready"


@dataclass(frozen=True, slots=True)
class Operation:
    """One admin-approved operation of a registration's spec, as the broker sees it."""

    # [a-z][a-z0-9_]{1,63}
    id: str
    kind: OpKind
    title: str
    description: str
    # Who may call it beyond the namespace's readers: role:<writer|admin> or subject:<s>;
    # empty admits every reader of the namespace.
    audience: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LiveItem:
    """An item-shaped hit of a leg."""

    # The upstream id.
    id: str
    title: str = field(repr=False)
    url: str | None = field(repr=False)
    # The source kind.
    kind: str
    # At most 200 characters.
    content: str = field(default="", repr=False)
    # "<namespace>/<source_name>/<id>"
    locator: str = ""


@dataclass(frozen=True, slots=True)
class ResultTable:
    """A leg's rows, normalised once as they were read."""

    columns: tuple[tuple[str, str], ...]
    rows: tuple[tuple[JsonValue, ...], ...] = field(repr=False)
    total: int
    total_exact: bool
    # The JSON length of each row.
    sizes: tuple[int, ...] = field(default=(), repr=False)
    rows_sha256: str = ""


@dataclass(frozen=True, slots=True)
class LegStats:
    elapsed_ms: int
    upstream_calls: int
    # None where the upstream reports no count.
    rows_read: int | None = None
    bytes_read: int | None = None
    remote_query_id: str = ""


@dataclass(frozen=True, slots=True)
class LegContext:
    """What a runner knows of its leg's run. Never the caller's token or reach."""

    org: str
    request_id: str
    # The leg's position in the legs the broker received.
    index: int
    # Monotonic: the runner stops its upstream call here.
    deadline: float
    # Monotonic: the broker's outer cut; a cancel the runner sends ends before it.
    request_deadline: float
    # The principal-set digest of the caller; "service" for Loom's own legs.
    principal: str
    # "" when no span is recorded.
    traceparent: str
    # Drawn by the broker for each leg, so two upstream statements never share an id.
    nonce: str

    def remaining_s(self) -> float:
        return max(0.0, self.deadline - time.monotonic())


@dataclass(frozen=True, slots=True)
class EngineAnswer:
    """What a runner answers for its leg."""

    items: tuple[LiveItem, ...] = field(default=(), repr=False)
    table: ResultTable | None = None
    bytes: int = 0
    # Items or rows dropped as outside the registration's declared scope.
    unplaceable: int = 0
    stats: LegStats | None = None
    # `partial` or `cut_off` at the engine's own bound; `refused` before a run.
    state: LegState = "searched"
    reason: str | None = None
    # Fixed words only: an error class and a declared identifier.
    detail: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def unavailable(cls, reason: str) -> EngineAnswer:
        return cls(state="unavailable", reason=reason)

    @classmethod
    def skipped(cls, reason: str) -> EngineAnswer:
        return cls(state="skipped", reason=reason)

    @classmethod
    def refused(cls, reason: str) -> EngineAnswer:
        return cls(state="refused", reason=reason)


class LegFailure(Exception):
    """A runner's classified failure. The broker copies its state, reason, retry_after_s
    and detail onto the leg's result. `breaker=None` lets the broker judge the outcome by
    the one breaker rule (`outcomes.breaker_verdict`); False frees the breaker's probe
    whatever the state."""

    def __init__(
        self,
        state: LegState,
        reason: str | None,
        *,
        transient: bool = False,
        retry_after_s: float | None = None,
        breaker: bool | None = None,
        detail: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(state, reason)
        self.state: LegState = state
        self.reason = reason
        self.transient = transient
        self.retry_after_s = retry_after_s
        self.breaker = breaker
        self.detail: Mapping[str, str] = detail or {}


class Runner(Protocol):
    def __call__(self, leg: Leg, ctx: LegContext, /) -> Awaitable[EngineAnswer]: ...


@dataclass(frozen=True, slots=True)
class Leg:
    """One call the broker runs."""

    # The call id, or live:<namespace>/<source> for a search leg.
    id: str
    registration: Registration
    kind: LegKind
    runner: Runner = field(repr=False)
    operation: Operation | None = None
    params: Mapping[str, Any] = field(default_factory=dict, repr=False)
    # Ad hoc statement text: digested, never logged.
    statement: str | None = field(default=None, repr=False)
    # A search leg's query.
    query: str | None = field(default=None, repr=False)
    # Named by the request: never dropped by selection.
    named: bool = False


@dataclass(frozen=True, slots=True)
class LegResult:
    """What one leg did: its state and reason, and counts and digests, never a value
    outside `table` and `items`."""

    id: str
    namespace: str
    registration_id: str
    source_name: str
    engine: Engine
    # '' for a search leg; 'adhoc' for an ad hoc statement.
    operation_id: str
    credential_mode: CredentialMode
    state: LegState
    reason: str | None
    # Rows or items returned, and their bytes.
    rows: int
    bytes: int
    # One per item-shaped hit.
    locators: tuple[str, ...]
    params_digest: str = ""
    # The operation's or the statement's digest.
    digest: str = ""
    retry_after_s: float | None = None
    table: ResultTable | None = None
    items: tuple[LiveItem, ...] = field(default=(), repr=False)
    withheld: Mapping[str, int] = field(default_factory=dict)
    stats: LegStats | None = None
    # Answered from a cached result rather than the upstream.
    from_cache: bool = False
    # Fixed words; never in the audit row.
    detail: Mapping[str, str] = field(default_factory=dict)
