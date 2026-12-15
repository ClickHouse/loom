"""The lineage worker's backfill over a seeded world of six documents: every frozen
extractor decision whose document is gone gets a `kept` edge with the reason it is
frozen, and every other decision a `live` one, whatever order the decisions were frozen
and the documents deleted in (the survivor invariant's `kept` part,
docs/architecture/decision-lineage.md).

Each document holds one section the fake model mines one decision from. The extractor
mines all six, their edges are dropped, as a build without lineage leaves its rows, then
each decision is frozen one way or left as it is, and some documents are deleted, in the
order a fixed seed draws. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "lineage-world"
SEED = 7
PERSON = "human:ana@example.com"


@dataclass(frozen=True)
class Document:
    uri: str
    freeze: str  # how its decision is frozen; '' left as the extractor wrote it
    gone: bool  # deleted before the backfill
    kept_by: str  # the reason the frozen rule reads, or ''


# A recorded outcome rewrites the decision's text, so its author is the one who recorded
# it: the frozen rule reads the row as edited before it reads the outcome.
WORLD = (
    Document("world/pinned.md", "pinned", True, "pinned"),
    Document("world/attested.md", "attested", True, "attested"),
    Document("world/edited.md", "edited", True, "edited"),
    Document("world/outcome.md", "outcome", True, "edited"),
    Document("world/plain.md", "", True, ""),
    Document("world/attested-live.md", "attested", False, ""),
)


def _text(i: int) -> str:
    return (
        f"# Service {i}\n\n## Cache {i}\n\n"
        f"Service {i} keeps its cache for {i + 2} minutes. "
        "A longer cache served stale prices during the sale.\n"
    )


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("lineage-world")


async def _freeze(org: str, key: str, memory_id: str, how: str) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryVerifyInput
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.verify import handle_memory_verify
    from server.memory.domain.provenance import pipeline_actor

    if how == "pinned":
        await lineage.pin(org, NS, key)
    elif how == "attested":
        with lineage.as_person(org, [NS], PERSON.removeprefix("human:")):
            out = await handle_memory_verify(MemoryVerifyInput(org=org, memory_id=memory_id))
        assert out.changed, out
    elif how == "edited":
        with pipeline_actor(PERSON):
            await handle_memory_update_by_id(
                MemoryUpdateByIdInput(org=org, memory_id=memory_id, value="Kept for an hour.")
            )
    elif how == "outcome":
        with pipeline_actor(PERSON):
            out = await handle_decision_outcome(
                DecisionOutcomeInput(
                    org=org,
                    namespace=NS,
                    memory_key=key,
                    realized_outcome="Prices stayed fresh through the sale.",
                    agent=EXTRACTOR_AGENT,
                )
            )
        assert out.updated, out


async def _check(org: str, keys: dict[str, str], step: str) -> list[int]:
    """The invariant over the world after `step`; the edge versions."""
    rows = await lineage.rows(org, NS)
    edges = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
    assert set(edges) == set(keys.values()), step
    for doc in WORLD:
        key = keys[doc.uri]
        edge = edges[key]
        assert edge["memory_id"] == rows[key]["memory_id"], (step, doc)
        want = ("kept", doc.kept_by, "unknown") if doc.gone and doc.kept_by else ("live", "", "")
        assert (edge["state"], edge["kept_by"], edge["cause"]) == want, (step, doc)
    return [int(e["version"]) for e in edges.values()]


async def test_the_backfill_keeps_exactly_the_frozen_decisions_whose_document_is_gone(
    org: str,
) -> None:
    keys: dict[str, str] = {}
    for i, doc in enumerate(WORLD):
        await lineage.add(org, NS, doc.uri, _text(i))
        (keys[doc.uri],) = await lineage.mine(org, NS, doc.uri)
    await lineage.forget_edges(org)
    rows = await lineage.rows(org, NS)

    steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
    for doc in WORLD:
        key = keys[doc.uri]
        if doc.freeze:
            steps.append(
                (
                    f"freeze {doc.uri} {doc.freeze}",
                    _bind(_freeze, org, key, rows[key]["memory_id"], doc.freeze),
                )
            )
        if doc.gone:
            steps.append((f"delete {doc.uri}", _bind(lineage.delete, org, NS, doc.uri)))
    random.Random(SEED).shuffle(steps)
    for _name, step in steps:
        await step()
    order = ", ".join(name for name, _ in steps)

    assert await lineage.backfill(org, NS) == len(WORLD), order
    versions = await _check(org, keys, f"backfill after {order}")
    assert await lineage.backfill(org, NS) == 0, order
    assert await _check(org, keys, "a second backfill") == versions


def _bind(call: Callable[..., Awaitable[None]], *args: Any) -> Callable[[], Awaitable[None]]:
    async def bound() -> None:
        await call(*args)

    return bound
