"""A scripted live engine: each leg's runner answers, hangs, fails or is rate limited as
the test scripts it, and records each call, when it started, and the context it got."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass

from server.core.read_envelope import LegState
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegFailure, LiveItem


@dataclass(frozen=True)
class Answer:
    """Answer after `delay_s` with `items` hits, `unplaceable` more dropped as out of
    scope."""

    delay_s: float = 0.0
    items: int = 0
    unplaceable: int = 0
    state: LegState = "searched"
    reason: str | None = None


@dataclass(frozen=True)
class Hang:
    """Never answer."""


@dataclass(frozen=True)
class Fail:
    """Fail upstream: an unclassified error, or an `upstream_error` of class `cls`."""

    cls: str | None = None


@dataclass(frozen=True)
class RateLimit:
    retry_after_s: float


Step = Answer | Hang | Fail | RateLimit


class ScriptedEngine:
    """A runner for any leg. `script(leg_id, *steps)` sets the steps of a leg's calls in
    order, the last one repeating; an unscripted leg answers at once with nothing."""

    def __init__(self) -> None:
        self.scripts: dict[str, list[Step]] = {}
        self.calls: Counter[str] = Counter()
        self.started_at: dict[str, float] = {}
        self.ended_at: dict[str, float] = {}
        self.traceparents: dict[str, str] = {}
        self.contexts: dict[str, LegContext] = {}
        self.cancelled: set[str] = set()

    def script(self, leg_id: str, *steps: Step) -> None:
        self.scripts[leg_id] = list(steps)

    def _next(self, leg_id: str) -> Step:
        steps = self.scripts.get(leg_id) or [Answer()]
        return steps.pop(0) if len(steps) > 1 else steps[0]

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        self.calls[leg.id] += 1
        self.started_at[leg.id] = time.monotonic()
        self.traceparents[leg.id] = ctx.traceparent
        self.contexts[leg.id] = ctx
        step = self._next(leg.id)
        try:
            return await self._run(leg, step)
        except asyncio.CancelledError:
            self.cancelled.add(leg.id)
            raise
        finally:
            self.ended_at[leg.id] = time.monotonic()

    async def _run(self, leg: Leg, step: Step) -> EngineAnswer:
        if isinstance(step, Hang):
            await asyncio.Event().wait()
        if isinstance(step, Fail):
            if step.cls is None:
                raise RuntimeError("upstream detail that must not leave the leg")
            raise LegFailure("unavailable", "upstream_error", detail={"class": step.cls})
        if isinstance(step, RateLimit):
            raise LegFailure("rate_limited", None, retry_after_s=step.retry_after_s, breaker=False)
        assert isinstance(step, Answer)
        if step.delay_s:
            await asyncio.sleep(step.delay_s)
        reg = leg.registration
        items = tuple(
            LiveItem(
                id=f"item-{n}",
                title=f"Title {n}",
                url=f"https://docs.example.com/{n}",
                kind="doc",
                content="excerpt",
                locator=f"{reg.namespace}/{reg.source_name}/item-{n}",
            )
            for n in range(step.items)
        )
        return EngineAnswer(
            items=items,
            bytes=sum(len(i.title) for i in items),
            unplaceable=step.unplaceable,
            state=step.state,
            reason=step.reason,
        )
