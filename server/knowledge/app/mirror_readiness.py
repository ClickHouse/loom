"""Whether this replica serves per-item paths: the restart switch
`knowledge_mirrored_sources_enabled` and a green mirror readiness.

Readiness is green while every required prerequisite holds:

- `census_complete`: every registered op that answers content has a census class
  (`per_item_census.complete`).
- `sinks_checked`: the stores a content read's own request writes consult its mirror mark
  (`per_item_sinks.SINKS`).
- `sessions_checked`: the session stores keep a session's per-item content to its reader
  (`per_item_sinks.SESSIONS`).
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
last answer `serving()` kept, False before the first. The transports refresh it once per
call and the source sync once per pass. Startup only logs the state. Session admission reads
the switch itself (`session_admission`), so session protection follows the operator's
setting while readiness is not green.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from server.core.ch import query_step_tag
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError
from server.settings import settings

log = logging.getLogger(__name__)

SWITCH: Final = "knowledge_mirrored_sources_enabled"
SWITCH_ENV: Final = f"LOOM_{SWITCH.upper()}"
# How long a replica keeps an answer: every replica turns green within this of the last
# replica of a roll reaching the fleet mark, with no restart.
MIRROR_READINESS_TTL_S: Final = 15.0  # not a setting: how long a replica may lag the fleet
# The switch's own step, the last words of every answer that names it.
RESTART_LINE: Final = (
    f"it is read at startup: once readiness is green, set {SWITCH_ENV} and restart"
)
# What doctor and Deployment settings say while the fleet mark is not green.
ROLLING_WINDOW: Final = (
    "replicas of the previous release serve mirrored sources until the fleet mark"
)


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


async def serving() -> bool:
    """Whether this replica serves per-item paths: the switch on and readiness green, the
    answer kept for `MIRROR_READINESS_TTL_S`. A red, unknown or failed evaluation answers
    False for as long."""
    global _kept
    if not asked():
        return False
    if time.monotonic() >= _kept[0]:
        green = (await state()).state is State.GREEN
        _kept = (time.monotonic() + MIRROR_READINESS_TTL_S, green)
    return _kept[1]


def serving_now() -> bool:
    """`serving()`'s last answer, for a synchronous reader: False before the first."""
    return asked() and _kept[1]


def why_off() -> str:
    """Why this replica serves no per-item path, as a refusal names it."""
    if not asked():
        return f"{SWITCH} is off"
    return "mirror readiness is not green; `loom doctor` names what is not"


def describe(readiness: Readiness) -> str:
    """One line on `readiness` under the switch: its state, what is not green, the rolling
    window while the fleet mark is not green and, while the switch is off, its restart step.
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
        if "fleet_mark" in readiness.not_green:
            head = f"{head} ({ROLLING_WINDOW})"
        head = f"{head}; per-item paths stay off"
    if asked():
        return f"{head}; {SWITCH_ENV} is on"
    return f"{head}; {SWITCH_ENV} is off: {RESTART_LINE}"


async def refuse_switch_write() -> None:
    """409 `mirror_readiness_red` naming each prerequisite that is not green, for a
    settings write of the switch while readiness is not green. A green readiness passes:
    the write then meets the refusal of every restart setting."""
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


async def _sinks_checked() -> bool:
    from server.operations import per_item_sinks

    return bool(per_item_sinks.SINKS)


async def _sessions_checked() -> bool:
    from server.operations import per_item_sinks

    return bool(per_item_sinks.SESSIONS)


async def _write_attribution() -> bool:
    from server.memory.app import labels

    return await labels.per_item_ready()


async def _fleet_mark() -> bool | None:
    from server.core import instances
    from server.core.ch import get_client
    from server.core.label_scope import PER_ITEM_MIGRATION

    return await instances.fleet_state(get_client(), PER_ITEM_MIGRATION)


register(
    "census_complete", "every op that answers content has a per-item census class", _census_complete
)
register(
    "sinks_checked",
    "every cache, receipt and record a content read writes checks its mirror mark",
    _sinks_checked,
)
register(
    "sessions_checked",
    "every session store keeps per-item content to the session's reader",
    _sessions_checked,
)
register(
    "write_attribution",
    "every live replica records per-item reads and attributes the writes drawn from them",
    _write_attribution,
)
register("fleet_mark", "every live replica runs the per-item migration", _fleet_mark)
