"""Reads that embed an org's stored text name where it is stored, so an org whose embedding
route has its fallback off keeps them while the route serves: an instruction plan's
close-match check, a capture's durable check and a skill check's description match go to
the route, each call judged by the namespace its text is stored in, and text of a derived
shadow goes to the deployment's embedder."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

import server.embedding as embedding
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.embedding import routed
from server.embedding.fake import FakeNGramEmbedder
from server.identity.app import skill_descriptions
from server.identity.domain.skill_descriptions import ListedSkill
from server.llm import embedding_route
from server.llm.embedding_route import Route
from server.memory.app import handlers, instructions_plan, pipeline
from server.memory.app.embedder_calibration import CalibrationResult, derive_thresholds
from server.memory.app.pipeline_state import WorkflowState
from server.observability import genai
from tests.unit import skill_store
from tests.unit.instructions_world import ORG, RULE, World, mid, plan
from tests.unit.instructions_world import world as world  # the fixture
from tests.unit.principals import acting_as, principal
from tests.unit.switch_state import routes_read_now

SPACE = "space-a"
ROUTED = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
# The namespaces the route carries: the plans' namespace and the capture's.
CARRIED = {"P", "docs"}


class _Endpoint:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    async def post(self, call: Any, texts: list[str]) -> tuple[list[list[float]], int]:
        self.calls.append((call.org, texts))
        return [list(ROUTED) for _ in texts], len(texts)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Endpoint]:
    """The org's route, healthy, with its fallback off."""
    fake = _Endpoint()
    monkeypatch.setattr(routed.transport, "post", fake.post)

    async def in_scope(org: str, namespace: str, host: str = "") -> bool:
        return namespace in CARRIED

    monkeypatch.setattr(embedding_route, "in_scope", in_scope)
    route = Route(
        org=ORG,
        base_url="https://embed.acme.example/v1",
        key="k",
        key_lost=False,
        fallback=False,
        concurrency=4,
        spaces=frozenset({SPACE}),
        generation=1,
        held=False,
        admitted_host="",
        admitted_private=False,
        admitted_ranges=(),
    )
    routes_read_now({ORG: route})
    embedding_route._breakers.clear()
    genai.set_identity(org=ORG, namespace="P", operation="memory.instructions_plan")
    yield fake
    genai._identity.set(None)
    embedding_route._breakers.clear()


async def test_a_routed_orgs_close_match_check_goes_to_its_route(
    world: World, endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check's embed names no namespace: the route holds it, and the plan
    answers that the close-match check is unavailable."""
    world.fake_embedder = False
    monkeypatch.setattr(
        instructions_plan, "get_embedder", lambda: FakeNGramEmbedder(dim=8, space=SPACE)
    )
    reworded = "Run the checks before you push code."
    world.memory(1, reworded)
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert out.unavailable == []
    assert [c.memory_id for c in out.close] == [mid(1)]  # the route's vectors are equal
    assert endpoint.calls == [(ORG, [reworded, RULE])]


@pytest.fixture
def shadow(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The plans' namespace P with a derived shadow, and the deployment's embedder."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={"P~derived": (1,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    world.fake_embedder = False
    monkeypatch.setattr(
        instructions_plan, "get_embedder", lambda: FakeNGramEmbedder(dim=8, space=SPACE)
    )
    return world


@pytest.mark.parametrize("shadow_first", [False, True])
async def test_a_plans_rules_of_a_derived_shadow_go_in_a_call_of_their_own(
    shadow: World, endpoint: _Endpoint, shadow_first: bool
) -> None:
    """A shadow's text is outside every route's scope. Fails when the plan embeds its rules
    in one call with the namespace's, which the route then holds as text of mixed scope, or
    when the startup lines go in the shadow's call, to the deployment's embedder, because a
    shadow's rule ranks first."""
    shadow.memory(1, "Run the checks before you push code.")
    shadow.memory(
        2,
        "Keep migrations additive.",
        ns="P~derived",
        label_set_id=1,
        reinforcement=5 if shadow_first else 0,
    )
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert out.unavailable == []
    assert endpoint.calls == [(ORG, ["Run the checks before you push code.", RULE])]


async def test_the_startup_lines_of_a_plan_whose_rules_are_all_a_shadows_go_to_the_route(
    shadow: World, endpoint: _Endpoint
) -> None:
    """Fails when the startup lines ride the shadow's call, so the repository's lines go to
    the deployment's embedder though the route serves the namespace."""
    shadow.memory(2, "Keep migrations additive.", ns="P~derived", label_set_id=1)
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert out.unavailable == []
    assert endpoint.calls == [(ORG, [RULE])]


@pytest.mark.parametrize("q_first", [False, True])
async def test_a_plans_startup_lines_go_in_its_first_namespaces_call_whichever_rule_ranks_first(
    shadow: World, endpoint: _Endpoint, q_first: bool
) -> None:
    """Q is outside the route's scope. Fails when the startup lines go in the call of the
    namespace whose rule ranks first: as usage lifts Q's rule, the repository's lines move
    from the route to the deployment's embedder."""
    shadow.readable.add("Q")
    shadow.memory(1, "Run the checks before you push code.")
    shadow.memory(2, "Keep migrations additive.", ns="Q", reinforcement=5 if q_first else 0)
    out = await plan({"AGENTS.md": f"- {RULE}\n"}, namespaces=["P", "Q"])
    assert out.unavailable == []
    assert endpoint.calls == [(ORG, ["Run the checks before you push code.", RULE])]


async def test_a_plans_startup_lines_go_to_its_first_namespaces_route_when_it_holds_no_rule(
    shadow: World, endpoint: _Endpoint
) -> None:
    """Fails when the startup lines ride the call of the only namespace holding a rule, Q,
    which goes to the deployment's embedder though the route serves the plan's first."""
    shadow.readable.add("Q")
    shadow.memory(2, "Keep migrations additive.", ns="Q")
    out = await plan({"AGENTS.md": f"- {RULE}\n"}, namespaces=["P", "Q"])
    assert out.unavailable == []
    assert endpoint.calls == [(ORG, [RULE])]


class _Together(FakeNGramEmbedder):
    """The deployment's embedder, which answers a call only once two are in flight."""

    def __init__(self) -> None:
        super().__init__(dim=8, space=SPACE)
        self.calls: list[list[str]] = []
        self.both = asyncio.Event()

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        if len(self.calls) == 2:
            self.both.set()
        await self.both.wait()
        return await super().embed_many(texts)


async def test_a_plans_calls_by_namespace_run_together(
    shadow: World, endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check's calls share one timeout. Fails when they run one after another: the plan
    then waits for the sum of their times, and here the first call never answers before the
    second starts, so the check times out as unavailable."""
    together = _Together()
    monkeypatch.setattr(instructions_plan, "get_embedder", lambda: together)
    shadow.memory(1, "Run the checks before you push code.")
    shadow.memory(2, "Keep migrations additive.", ns="P~derived", label_set_id=1)
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert (out.unavailable, len(together.calls)) == ([], 2)
    assert endpoint.calls == [(ORG, ["Run the checks before you push code.", RULE])]


async def _durable_check(monkeypatch: pytest.MonkeyPatch, state: WorkflowState) -> list[Any]:
    """The vectors a capture's durable check compared stored rows with, of one fact."""
    compared: list[Any] = []

    async def nearest(identity: Any, text: str, k: int, **kw: Any) -> list[Any]:
        compared.append(kw["query_vec"])
        return []

    async def policy(state: Any) -> str:
        return "newest_wins"

    monkeypatch.setattr(embedding, "get_embedder", lambda: FakeNGramEmbedder(dim=8, space=SPACE))
    monkeypatch.setattr(handlers, "nearest_existing_rows", nearest)
    monkeypatch.setattr(pipeline, "_conflict_policy", policy)
    assert await pipeline._stored_neighbours(state, [{"key": "a", "value": "Run the tests."}]) == [
        []
    ]
    return compared


async def test_a_routed_orgs_durable_check_goes_to_its_route(
    endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the inline capture's embed of its facts names no namespace: the route
    holds it, and the durable check is skipped."""
    state = WorkflowState(org=ORG, namespace="docs", agent="a")
    assert await _durable_check(monkeypatch, state) == [ROUTED]
    assert endpoint.calls == [(ORG, ["Run the tests."])]


async def test_an_attributed_captures_durable_check_is_its_derived_shadows_text(
    endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-item reads that attribute a capture store its facts in the namespace's derived
    shadow, outside every route's scope. Fails when the check sends them to the route as
    the namespace's text."""
    state = WorkflowState(org=ORG, namespace="docs", agent="a", attributed=True)
    compared = await _durable_check(monkeypatch, state)
    assert endpoint.calls == []
    assert len(compared) == 1 and compared != [ROUTED]  # the deployment's embedder's vector


async def test_a_routed_orgs_skill_description_check_goes_to_its_route(
    endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check's embed names no namespace, or the built-in's empty one: the
    route holds it, and the check falls back to exact matching alone."""
    store = skill_store.install(monkeypatch)
    for seq, act in enumerate(("save", "publish"), start=1):
        store.add("ship", seq, act, 1, "1" * 64, namespace="P", description="Ship a release.")
    calibration = replace(
        derive_thresholds([0.85], [0.5], [0.1], embedder_model="test-model"),
        instruction_close_threshold=0.9,
    )

    async def resolve(org: str, namespace: str) -> CalibrationResult:
        return calibration

    monkeypatch.setattr(skill_descriptions, "resolve_calibration", resolve)
    monkeypatch.setattr(skill_descriptions, "no_semantic_embedder", lambda: False)
    monkeypatch.setattr(
        skill_descriptions, "get_embedder", lambda: FakeNGramEmbedder(dim=8, space=SPACE)
    )
    builtin = ListedSkill(namespace="", name="notes", description="Write notes.", builtin=True)
    with acting_as(principal("viewer", namespaces=("P",))):
        notes = await skill_descriptions.close_description_findings(
            ORG, "P", "cut", "Cut a release.", listed=True, builtins=[builtin]
        )
    # The route's vectors are equal, so both peers are close in meaning.
    assert [("close in meaning" in n.message) for n in notes] == [True, True]
    assert endpoint.calls == [(ORG, ["Cut a release.", "Ship a release.", "Write notes."])]
