"""Whether this replica serves per-item paths: the restart switch
`knowledge_mirrored_sources_enabled` and a green mirror readiness. They are the paths that
read under a person's or a registrant's authority (a connected or crawl source's reads and
turns, a live read, a worker's protected read), each add or assignment that needs a mirror,
and what `access.explain` and `ops.capabilities` answer of them. A shared-credential mirror's
copies are read through their lists, and turned, whatever readiness says.

Readiness is green while every required prerequisite holds:

- `census_complete`: every registered op that answers content has a census class
  (`per_item_census.complete`).
- `sinks_checked`: each store of the sink census checks a request's mirror mark before it
  writes (`per_item_sinks.SINKS`). The census test holds that each does; at run time the
  check finds each listed function in this build.
- `sessions_checked`: each store of the session census checks the mark
  (`per_item_sinks.SESSIONS`), held and found the same way: an assistant's stores, and a
  conversation's turns, each stored with the per-item outcome of its reads, so a turn drawn
  from a per-item read reaches none of the conversation's other readers. Each other op that
  stores a session's content is session content (`per_item_sinks.SESSION_OPS`), which a
  client stops sending once it saw a mirrored answer.
- `write_attribution`: every live replica records per-item reads and attributes the writes
  drawn from them (`labels.per_item_ready`).
- `fleet_mark`: every live replica runs the per-item migration
  (`label_scope.PER_ITEM_MIGRATION`), so the previous release, which serves mirrored sources
  by the switch alone, has left.

A prerequisite that does not hold makes readiness `red`; one whose check raises, cannot read
the fleet or runs past `readiness_check_timeout_s` makes it `unknown`, and `unknown` wins
over `red`. A required prerequisite nobody registered reads red. Readiness is evaluated
where the switch is read, never only at startup, because the fleet mark turns true only once
the last replica of a roll starts: `serving()` is the switch and a green state, kept per
process for `MIRROR_READINESS_TTL_S`, and `serving_now()` answers a synchronous reader the
last answer `serving()` kept, False before the first. One evaluation runs at a time per
process, started shortly before the kept answer expires, so a call waits for one only once
the kept answer has expired, as after a quiet spell. The fleet's answer is kept
`instances.FLEET_CACHE_S`, so a replica turns green within the sum of that and the TTL after
the fleet mark. The transports refresh it once per call and the source sync once per pass;
a check that names what is not green evaluates it again with `refresh()`, which keeps its
answer. Startup only logs the state. Session admission reads the switch itself
(`session_admission`), so session protection follows the operator's setting while
readiness is not green.

With the switch on, readiness that is not green is a wait, never a refusal of what a source
stands on: a connected or crawl source's standing raises `NotServing`, a source media job
waits on it with its transcript kept, and the sync leaves the connected and crawl sources
for a later pass with their sync state as it was. The standing is read again before each
upstream request of a checkout and in each write's commit guard, so readiness that turns
not green during a read or a write is the same wait: a turn ends there, its sync state as
it was and no file given up.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import pkgutil
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from server.core.ch import query_step_tag
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError
from server.operations import per_item_sinks
from server.settings import Settings, settings
from server.settings._live import coerce

log = logging.getLogger(__name__)

SWITCH: Final = "knowledge_mirrored_sources_enabled"
SWITCH_ENV: Final = f"LOOM_{SWITCH.upper()}"
# How long a replica keeps an answer. Its fleet answer is kept `instances.FLEET_CACHE_S`, so
# every replica turns green within the sum of the two after the last replica of a roll
# reaches the fleet mark, with no restart.
MIRROR_READINESS_TTL_S: Final = 15.0  # not a setting: how long a replica may lag the fleet
# The switch's own step, the last words of every answer that names it: the step alone once
# readiness is green, and before that what it waits for too.
TURN_ON: Final = f"set {SWITCH_ENV} and restart"
RESTART_LINE: Final = f"it is read at startup: once readiness is green, {TURN_ON}"
# What doctor and Deployment settings say while the switch is on and the fleet mark is red.
ROLLING_WINDOW: Final = (
    "replicas of the previous release serve mirrored sources until the fleet mark"
)


class NotServing(Exception):
    """This replica serves no per-item path while the switch is on and readiness is not
    green: a wait, never a refusal of what a source stands on. Each standing raises its own
    subclass, which also carries the refusal its readers answer with
    (`connected_accounts.NotServing`, `crawl_authority.NotServing`); a source media job and
    a sync turn wait on this class."""


class State(StrEnum):
    GREEN = "green"
    RED = "red"
    UNKNOWN = "unknown"


# A prerequisite's check: True when it holds, False when it does not, None when what it
# reads could not be read.
Check = Callable[[], Awaitable[bool | None]]


@dataclass(frozen=True, slots=True)
class Prerequisite:
    name: str
    # What holds while it is green, as doctor and Deployment settings show it.
    means: str
    check: Check


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    state: State
    means: str


@dataclass(frozen=True, slots=True)
class Readiness:
    state: State
    prerequisites: tuple[Result, ...]

    @property
    def not_green(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.prerequisites if p.state is not State.GREEN)


REQUIRED: Final = (
    "census_complete",
    "sinks_checked",
    "sessions_checked",
    "write_attribution",
    "fleet_mark",
)
_UNREGISTERED: Final = "no check of this build answers it"
_registered: dict[str, Prerequisite] = {}
# (monotonic time it expires, whether readiness was green), from the last evaluation.
_kept: tuple[float, bool] = (0.0, False)
# The evaluation in flight, which every caller that needs a new answer awaits.
_evaluating: asyncio.Task[None] | None = None


def register(name: str, means: str, check: Check) -> None:
    """Add, or replace, the check of prerequisite `name`: one outside `REQUIRED` counts too."""
    _registered[name] = Prerequisite(name, means, check)


async def _run(name: str) -> Result:
    prerequisite = _registered.get(name)
    if prerequisite is None:
        return Result(name, State.RED, _UNREGISTERED)
    try:
        async with asyncio.timeout(settings.readiness_check_timeout_s):
            held = await prerequisite.check()
    except Exception as e:  # noqa: BLE001 — a check that fails leaves readiness unknown
        log.warning("mirror readiness: %s not checked: %s", name, error_summary(e))
        held = None
    state = State.UNKNOWN if held is None else State.GREEN if held else State.RED
    return Result(name, state, prerequisite.means)


async def state() -> Readiness:
    """Every prerequisite's answer, the required ones first, and readiness over them."""
    names = (*REQUIRED, *(n for n in _registered if n not in REQUIRED))
    with query_step_tag("mirror_readiness"):
        results = tuple(await asyncio.gather(*(_run(n) for n in names)))
    states = {r.state for r in results}
    overall = next((s for s in (State.UNKNOWN, State.RED) if s in states), State.GREEN)
    return Readiness(overall, results)


def asked() -> bool:
    """Whether the operator set the switch, which this process read at startup."""
    return bool(settings.knowledge_mirrored_sources_enabled)


async def refresh() -> Readiness:
    """`state()` now, kept as `serving()`'s answer for `MIRROR_READINESS_TTL_S`: for a
    check that names what is not green, so a reader later in the same call agrees."""
    global _kept
    readiness = await state()
    _kept = (time.monotonic() + MIRROR_READINESS_TTL_S, readiness.state is State.GREEN)
    return readiness


async def _evaluate() -> None:
    await refresh()


def _evaluation() -> asyncio.Task[None]:
    """The evaluation in flight on this loop, started when none is. It runs in a context
    of its own: its reads are no request's, and a caller's cancel leaves it running."""
    global _evaluating
    loop = asyncio.get_running_loop()
    if _evaluating is None or _evaluating.done() or _evaluating.get_loop() is not loop:
        _evaluating = loop.create_task(_evaluate(), context=contextvars.Context())
    return _evaluating


async def serving() -> bool:
    """Whether this replica serves per-item paths: the switch on and readiness green, the
    answer kept for `MIRROR_READINESS_TTL_S`. A red, unknown or failed evaluation answers
    False for as long. The next evaluation starts up to a check's bound before the answer
    expires, while callers go on reading it, and one awaits it only once it has expired."""
    if not asked():
        return False
    expires, green = _kept
    left = expires - time.monotonic()
    if left > min(settings.readiness_check_timeout_s, MIRROR_READINESS_TTL_S / 2):
        return green
    evaluation = _evaluation()
    if left > 0:
        return green
    await asyncio.shield(evaluation)
    return _kept[1]


def serving_now() -> bool:
    """`serving()`'s last answer, for a synchronous reader: False before the first."""
    return asked() and _kept[1]


def waiting() -> bool:
    """Whether this replica waits for readiness: the switch on and `serving()`'s last
    answer False. A per-item path then waits rather than refuses."""
    return asked() and not _kept[1]


def settled(readiness: Readiness) -> bool:
    """Whether `readiness` holds nothing up: green, or the switch off, so no per-item path
    waits on it. Startup logs it at INFO, and `loom doctor` passes it."""
    return readiness.state is State.GREEN or not asked()


def why_off() -> str:
    """Why this replica serves no per-item path, as a refusal names it."""
    if not asked():
        return f"{SWITCH} is off"
    return "mirror readiness is not green; `loom doctor` names what is not"


def describe(readiness: Readiness) -> str:
    """One line on `readiness` under the switch: its state, what is not green, the rolling
    window while the switch is on and the fleet mark is red (a previous release is live)
    and, while the switch is off, its step (`TURN_ON` once green, `RESTART_LINE` before).
    `loom doctor` prints it and Deployment settings shows it."""
    if readiness.state is State.GREEN:
        head = "green: every prerequisite holds"
    else:
        named = ", ".join(
            f"{p.name} {'unread' if p.state is State.UNKNOWN else 'not green'}"
            for p in readiness.prerequisites
            if p.state is not State.GREEN
        )
        head = f"{readiness.state}: {named}"
        rolling = any(
            p.name == "fleet_mark" and p.state is State.RED for p in readiness.prerequisites
        )
        if rolling and asked():
            head = f"{head} ({ROLLING_WINDOW})"
        head = f"{head}; per-item paths stay off"
    if asked():
        return f"{head}; {SWITCH_ENV} is on"
    if readiness.state is State.GREEN:
        return f"{head}; {SWITCH_ENV} is off: {TURN_ON}"
    return f"{head}; {SWITCH_ENV} is off, and {RESTART_LINE}"


def _turns_on(value: Any) -> bool:
    try:
        return coerce(Settings, SWITCH, value) is True
    except ValueError:  # a value the switch does not take meets the field's own refusal
        return False


async def refuse_switch_write(value: Any, *, clear: bool) -> None:
    """409 `mirror_readiness_red` naming each prerequisite that is not green, for a
    settings write that turns the switch on while readiness is not green. Turning it off
    or clearing it waits for nothing, and a green readiness passes: either write then
    meets the refusal of every restart setting."""
    if clear or not _turns_on(value):
        return
    readiness = await state()
    if readiness.state is State.GREEN:
        return
    raise PreconditionFailedError(
        f"{SWITCH} waits for mirror readiness, which is {readiness.state} "
        f"({', '.join(readiness.not_green)}); {RESTART_LINE}",
        reason="mirror_readiness_red",
        setting=SWITCH,
        red=list(readiness.not_green),
    )


async def _census_complete() -> bool:
    from server.operations import per_item_census

    return per_item_census.complete()


def present(stores: Iterable[per_item_sinks.Store]) -> bool:
    """Whether every store's function is in this build: a census that names one renamed or
    removed is no longer the build's."""
    try:
        return all(callable(pkgutil.resolve_name(s.where)) for s in stores)
    except (ImportError, AttributeError, ValueError):
        return False


async def _sinks_checked() -> bool:
    return present(per_item_sinks.SINKS)


async def _sessions_checked() -> bool:
    from server.operations.registry import OPERATIONS_BY_NAME

    ops = (OPERATIONS_BY_NAME.get(name) for name in per_item_sinks.SESSION_OPS)
    return present(per_item_sinks.SESSIONS) and all(
        op is not None and op.session_content for op in ops
    )


async def _write_attribution() -> bool:
    from server.memory.app import labels

    return await labels.per_item_ready()


async def _fleet_mark() -> bool | None:
    from server.core import instances
    from server.core.label_scope import PER_ITEM_MIGRATION

    return await instances.fleet_state_cached(PER_ITEM_MIGRATION)


register(
    "census_complete", "every op that answers content has a per-item census class", _census_complete
)
register(
    "sinks_checked",
    "each cache, receipt and record in this build's sink census checks the mirror mark "
    "before it writes, as the census test holds",
    _sinks_checked,
)
register(
    "sessions_checked",
    "each store in this build's session census checks the mirror mark, a conversation's "
    "turns among them, and each other op that stores a session's content is session "
    "content, which a client stops sending once it saw a mirrored answer",
    _sessions_checked,
)
register(
    "write_attribution",
    "every live replica records per-item reads and attributes the writes drawn from them",
    _write_attribution,
)
register("fleet_mark", "every live replica runs the per-item migration", _fleet_mark)
