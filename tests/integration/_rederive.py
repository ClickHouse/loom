"""The re-derivation cases on the real schema, shared by `test_decision_rederive_ch.py` and
`test_decision_rederive_pg.py`: the retries decision's v1 stated by design/a.md, v2 changed
by design/b.md and stated again by design/c.md, a model that also answers a re-derivation,
and the removal's cascade and the decision_rederive worker run in-process."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from server.memory.domain import decision_extract as dx
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_rederivations as store
from server.memory.store.decision_rederivations import Rederivation
from tests.integration import _lineage as lineage
from tests.integration import _versions as v

FIVE_WORDS = "five times"  # what v2 says, in b.md and c.md alike
RESTATED = "Writes retry five times, then fail."  # v2 as c.md's words state it again
STATED = "five times with backoff"  # v2's outcome as mined, which RESTATED does not repeat
RESTATE_USD = 0.0125  # what the scripted re-derivation call costs


class Restating(v.Model):
    """The scripted model, which also answers a re-derivation with RESTATED, quoting the
    first line of its first passage, or fails it while `down`; it counts those calls."""

    def __init__(self, fake: Any) -> None:
        super().__init__(fake)
        self.down = False
        self.restated = 0

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        from server.llm.client import LLMResult
        from server.observability import cost_accumulator

        if system != dx.REDERIVE_SYSTEM:
            return await super().complete(system, user, **kw)
        self.restated += 1
        if self.down:
            raise httpx.ConnectError("the provider is down")
        cost_accumulator.report_charge("fake-echo-1", RESTATE_USD)
        passage = user.split("[passages 1]\n", 1)[1].split("\n", 1)[0]
        reply = {
            "scenario": v.SECTION,
            "outcome": RESTATED,
            "reasoning": "",
            "alternatives": [],
            "quotes": [passage],
        }
        return LLMResult(
            text=json.dumps(reply), tokens_in=0, tokens_out=0, provider="fake", model="fake"
        )


def opened(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """The fake model chosen on purpose, the cascade on, every live server past the lineage
    and re-derivation marks, and the worker's pass reading the org `org` alone."""
    from server.core import org_registry
    from server.memory.app import decision_gates
    from server.settings import Settings, settings

    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 1000)
    v.open_gates(monkeypatch)

    async def ready() -> bool:
        return True

    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(decision_gates, "rederive_ready", ready)
    monkeypatch.setattr(org_registry, "work_refused", none_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda o, refused: o == org)


def scripted(monkeypatch: pytest.MonkeyPatch) -> Restating:
    """The model that also answers a re-derivation, in place of the configured one."""
    from server.llm import client as llm_client

    model = Restating(llm_client.get_llm_client())
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: model)
    return model


async def changed(org: str, namespace: str) -> tuple[str, str]:
    """v1 stated by design/a.md, then v2 changed by design/b.md a second later: (v1, v2)."""
    key = v.key()
    await v.mine(org, namespace, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, namespace, key))
    await asyncio.sleep(1.1)
    report = await v.mine(org, namespace, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    return v1, v.active(await v.records_of(org, namespace, key))


async def stated_twice(org: str, namespace: str) -> tuple[str, str]:
    """`changed`'s v1 and v2, v2 stated again by design/c.md: (v1, v2)."""
    v1, v2 = await changed(org, namespace)
    report = await v.mine(org, namespace, "design/c.md", v.doc(v.FIVE))
    assert v.action(report, v.key()) == "restated", report.records
    return v1, v2


async def cascade(org: str, done: Callable[[], Awaitable[bool]], namespace: str) -> Counter[str]:
    """Cascade passes over the namespace, as the lineage worker runs them, until `done()`
    holds; the counts of every pass."""
    from server.memory.app import decision_cascade

    counts: Counter[str] = Counter()
    for _ in range(20):
        await lineage.projected(org, namespace)
        await decision_cascade.cascade_namespace(org, namespace, [namespace], counts)
        await v.edges_settled(org)
        if await done():
            return counts
    pytest.fail(f"the cascade did not settle: {dict(counts)}")


async def rows(org: str, namespace: str) -> list[Rederivation]:
    """The retries decision's re-derivation rows."""
    return await store.of_key(org, (namespace, EXTRACTOR_AGENT, "-", "-", v.key()))


async def removed(org: str, namespace: str) -> Counter[str]:
    """design/b.md removed for privacy, and the cascade run until the removal's pass
    queued or purged v2; the pass's counts."""
    await lineage.privacy_remove(org, namespace, "design/b.md")

    async def judged() -> bool:
        return bool(await rows(org, namespace))

    return await cascade(org, judged, namespace)


async def run_pass() -> Any:
    """One pass of the decision_rederive worker, with the deadline the worker gives it: a
    try starts only with a whole call's time (`call_seconds`) left."""
    from server.memory.app import decision_rederive
    from server.memory.workers.decision_rederive import TRY_SECONDS

    return await decision_rederive.run_pass(TRY_SECONDS + decision_rederive.call_seconds())
