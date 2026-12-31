"""Under the Postgres authority every task a search starts for its own reads counts them on
the search's scan slot account, and a load other searches join, started outside the account,
counts on none (server/core/background.py `outside_request`, server/core/scan_slots.py
`ACCOUNT`). Each case starts its tasks through their real start sites inside
`scan_slots.counting` and records the account the task's read would count on
(`scan_slots.current_account`), as `scan_slots.start` reads it. Under the ClickHouse
authority no task sees an account.

A defect these fail on: a side leg, a scope read or another read a search spawns that counts
on no account (its statements run beside the org's slots), or a load every caller joins that
counts on the search that started it (one org's refusal answered to all)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.fanout import AudienceCut, Fanout
from server.core import scan_slots
from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry
from server.knowledge.app import coverage_tally
from server.llm.embedding_route import Reads
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search.context import SearchContext
from server.memory.app.search.term_leg import NamedDefinitions, TermLeg
from server.memory.domain.query_planner import MemorySearchPlan
from server.settings import settings

HOME = "ns"


class _Seen:
    """The account each recorded read saw, by name."""

    def __init__(self) -> None:
        self.by: dict[str, Any] = {}

    def read(self, name: str, answer: Any = None) -> Callable[..., Coroutine[Any, Any, Any]]:
        async def _read(*_args: Any, **_kw: Any) -> Any:
            self.by[name] = scan_slots.current_account()
            return answer

        return _read


class _Embedder:
    model_name = "m"

    async def embed(self, text: str) -> list[float]:
        return [0.1] * 4


def _input(**fields: Any) -> MemorySearchInput:
    fields.setdefault("query", "what did we decide about the acme renewal")
    return MemorySearchInput(org="o", namespace=HOME, agent="a", **fields)


def _ctx(**fields: Any) -> SearchContext:
    return SearchContext(
        input=_input(**fields),
        search_budget=None,  # type: ignore[arg-type]
        embedder=_Embedder(),  # type: ignore[arg-type]
        llm_free=False,
        obs_date=None,
        parsed_intent=None,
        resolved_dates=[],
        chronological_intent="",
        recency_intent=False,
        preference_attribute="",
        llm_query_entities=[],
        sub_queries=[],
        query_shape="simple",
        stated_value_update=True,
        parser_derived_intent=None,
        temporal_diff_spec=None,
        query_vec=[0.1] * 4,
        search_plan=MemorySearchPlan(
            search_mode="semantic",
            hyde=False,
            include_top_n_unmatched=0,
            rerank="",
            planes=["fact"],
        ),
        namespaces=[HOME],
        effective_entity_filter=["acme"],
        query_anchor_iso="",
        pool_top_k=10,
        endpoint="",
        prompt_template="",
        reads=Reads.of("o", (HOME,)),
        actual_work={"embedding_calls": 0, "vector_queries": 0},
    )


@pytest.fixture(params=["postgres", "clickhouse"])
def authority(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "storage_authority", request.param)
    return str(request.param)


def _expected(authority: str, account: Any) -> Any:
    """The account a search's own reads count on: none under the ClickHouse authority."""
    if authority == "postgres":
        assert account is not None and account.org == "o"
        return account
    assert account is None
    return None


async def test_each_side_leg_counts_on_its_search(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import retrieval
    from server.memory.app.search import side_legs

    seen = _Seen()

    async def _vocabulary(*_args: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(side_legs, "get_client", lambda: None)
    monkeypatch.setattr(side_legs, "_ann_entity_boosts", seen.read("entity boost", {}))
    monkeypatch.setattr(retrieval, "fetch_session_summaries", seen.read("session summaries", []))
    monkeypatch.setattr(retrieval, "summary_entities_present", _vocabulary)
    monkeypatch.setattr(retrieval, "fetch_entity_summaries", seen.read("entity summaries", []))
    monkeypatch.setattr(retrieval, "fetch_current_state_observation", seen.read("observation", []))
    ctx = _ctx()
    with scan_slots.counting("o"):
        account = scan_slots.ACCOUNT.get()
        tasks = [
            side_legs._launch_entity_boost(ctx),
            side_legs._launch_summary_leg(ctx),
            await side_legs._launch_entity_summary_leg(ctx),
            side_legs._launch_observation_leg(ctx),
        ]
        await asyncio.gather(*(t for t in tasks if t is not None))
    legs = ["entity boost", "session summaries", "entity summaries", "observation"]
    assert seen.by == dict.fromkeys(legs, _expected(authority, account))


async def test_each_scope_read_counts_on_its_search(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import namespace_ontology
    from server.memory.app import embedder_calibration, rerank
    from server.memory.app.search import scope, type_check

    seen = _Seen()
    types = type_tree.build([TypeEntry("account", "accepted")])

    async def _snapshot(*_args: Any) -> Any:
        return SimpleNamespace(types=types)

    fanout = Fanout(org="o", namespaces=(HOME,), cap=32)
    monkeypatch.setattr(namespace_ontology, "load_snapshot", _snapshot)
    monkeypatch.setattr(rerank, "get_namespace_rerank_config", seen.read("rerank", ("", "")))
    monkeypatch.setattr(embedder_calibration, "resolve_calibration", seen.read("calibration"))
    monkeypatch.setattr(scope, "resolve_fanout", seen.read("fan-out", fanout))
    monkeypatch.setattr(type_check, "settle", seen.read("type names"))
    monkeypatch.setattr(scope.identity_app, "search_names", seen.read("names", ({}, {})))
    input = _input(entity_type="account", entity_filter=["acme"], namespace_scope="all_mine")
    with scan_slots.counting("o"):
        account = scan_slots.ACCOUNT.get()
        run = scope._launch_scope_reads(input)
        async with run:
            await scope._prelaunch_canonical_lookup(input, run, [], {})
            await asyncio.gather(
                *(
                    t
                    for t in (
                        run.rerank_cfg_task,
                        run.calibration_task,
                        run.fanout_task,
                        run.type_task,
                        run.identity_task,
                    )
                    if t is not None
                )
            )
    reads = ["rerank", "calibration", "fan-out", "type names", "names"]
    assert seen.by == dict.fromkeys(reads, _expected(authority, account))


async def test_the_other_reads_a_search_spawns_count_on_it(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import (
        audience_count,
        key_match,
        private,
        taken_up,
        term_leg,
    )

    seen = _Seen()
    monkeypatch.setattr(key_match, "_key_match_rows", seen.read("key match", []))
    monkeypatch.setattr(term_leg, "_read", seen.read("term leg", TermLeg("empty")))
    monkeypatch.setattr(taken_up, "_take_up_read", seen.read("taken-up namespaces", ["t1"]))
    monkeypatch.setattr(taken_up, "_read", seen.read("taken-up hits"))
    monkeypatch.setattr(private.private_notes, "held", seen.read("private reach"))
    monkeypatch.setattr(private, "_read", seen.read("private notes"))
    monkeypatch.setattr(audience_count.reach, "narrowed", lambda: True)
    monkeypatch.setattr(audience_count, "pool_has_room", lambda _n: True)
    monkeypatch.setattr(audience_count, "_reads", seen.read("audience count"))
    monkeypatch.setattr(audience_count, "_labelled", seen.read("label count"))
    governed = _MemorySearchHit(
        memory_key="glossary/acme",
        memory_type="semantic",
        content_excerpt="acme: our largest account",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        governed=True,
    )
    private_input = _input()
    private_input._private_notes = True
    with scan_slots.counting("o"), coverage_tally.collect():
        account = scan_slots.ACCOUNT.get()
        tasks = [
            key_match.launch_key_match(_ctx(key_match_mode="always")),
            term_leg.launch(_input(), [0.1] * 4, "m"),
            taken_up.launch(
                _ctx(namespace_scope="taken_up"),
                taken_up.launch_take_up_read(_input(namespace_scope="taken_up")),
            ),
            private.launch(_ctx(), private.launch_reach(private_input)),
            *audience_count.launch(_ctx(), [HOME], AudienceCut(("cut",))),
        ]
        await asyncio.gather(*(t for t in tasks if t is not None))
        # A parked page's governed hits are read again by the term leg's read.
        monkeypatch.setattr(term_leg, "_read", seen.read("parked refresh", TermLeg("empty")))
        await term_leg.refresh_parked("o", HOME, "acme", [governed], whole=False)
    reads = [
        "key match",
        "term leg",
        "parked refresh",
        "taken-up namespaces",
        "taken-up hits",
        "private reach",
        "private notes",
        "audience count",
        "label count",
    ]
    assert seen.by == dict.fromkeys(reads, _expected(authority, account))


async def test_a_knowledge_searchs_glossary_reads_count_on_it(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import glossary_search

    seen = _Seen()

    async def _compared(_input: Any) -> list[str]:
        return ["k", "j"]

    async def _ordinary(_input: Any) -> Any:
        for _ in range(5):
            await asyncio.sleep(0)
        raise LookupError  # stops the search once the definitions were read

    monkeypatch.setattr(glossary_search, "compared_namespaces", _compared)
    monkeypatch.setattr(
        glossary_search, "named_definitions", seen.read("definitions", NamedDefinitions("empty"))
    )
    input = KnowledgeSearchInput(org="o", namespace="k", query="acme", search_mode="hybrid")
    with scan_slots.counting("o"):
        account = scan_slots.ACCOUNT.get()
        with pytest.raises(LookupError):
            await glossary_search.search(input, _ordinary)
    assert seen.by == {"definitions": _expected(authority, account)}


async def test_a_load_every_caller_joins_counts_on_no_search(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.insights.app import mentor
    from server.memory.app.search import user_contradicted

    seen = _Seen()
    monkeypatch.setattr(user_contradicted, "_load", seen.read("contradicted map", {}))
    monkeypatch.setattr(mentor, "profile_read_applies", lambda *_args: True)
    monkeypatch.setattr(mentor, "_kept", lambda *_args, **_kw: None)
    monkeypatch.setattr(mentor, "_tell_and_keep", seen.read("mentor profile"))
    with scan_slots.counting("o"):
        account = scan_slots.ACCOUNT.get()
        await user_contradicted.launch_contradicted(SimpleNamespace(org="o", namespace="joined"))
        await mentor.mentor_profile("o", "joined", "a", auth=None)
    _expected(authority, account)
    assert seen.by == {"contradicted map": None, "mentor profile": None}
