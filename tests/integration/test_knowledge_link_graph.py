"""A lexical search can reach a linked document without sharing a query term."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_knowledge_search_follows_one_hop_within_the_filter(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    org = unique_org("knowledge-links")
    token = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    docs = {
        "guide/a.md": "Heliotrope. See [the plan](b.md) and [the index](/index.md).",
        "guide/b.md": "The plan links to [the notes](c.md).",
        "b.md": "A different plan at the root.",
        "guide/c.md": "Notes for the meeting.",
        "index.md": "The index of all plans.",
    }
    async with Agent(
        org=org, namespace="docs", agent="bot", base_url=control_plane_url, api_key=token
    ) as a:
        entries = [
            {"labels": [], "source_uri": uri, "title": uri, "content": text}
            for uri, text in docs.items()
        ]
        await a.call("knowledge.bulk_add", {"entries": entries, "replace": True})
        query = {
            "query": "heliotrope",
            "namespace_scope": "this",
            "search_mode": "lexical",
            "top_k": 8,
            "uri_prefix": ["guide/"],
        }

        async def expanded() -> list[dict[str, Any]] | None:
            answer = await a.call("knowledge.search", {**query, "link_graph": True})
            assert "ignored_args" not in answer
            hits: list[dict[str, Any]] = answer["results"]
            return hits if any("link_score" in h for h in hits) else None

        hits = await eventually(expanded, description="the linked passage ranked")
        assert [h["source_uri"] for h in hits] == ["guide/a.md", "guide/b.md"]
        assert hits[1]["ranked_by"] == "link_graph"
        assert "link_alerts" not in hits[0]
        plain = await a.call("knowledge.search", query)
        assert [h["source_uri"] for h in plain["results"]] == ["guide/a.md"]
        assert hits[0]["ref"] == plain["results"][0]["ref"]
        strict = await a.call(
            "knowledge.search",
            {**query, "query": "heliotrope plan", "match": "all", "link_graph": True},
        )
        assert [h["source_uri"] for h in strict["results"]] == ["guide/a.md", "guide/b.md"]
        assert strict["results"][1]["ranked_by"] == "link_graph"
        literal = await a.call(
            "knowledge.search", {**query, "contains": "heliotrope", "link_graph": True}
        )
        assert [h["source_uri"] for h in literal["results"]] == ["guide/a.md"]
        # Both spellings exist. The relative link has only one destination.
        wide = await a.call(
            "knowledge.search", {**query, "uri_prefix": [], "link_graph": True, "top_k": 12}
        )
        assert {h["source_uri"] for h in wide["results"]} == {
            "guide/a.md",
            "guide/b.md",
            "index.md",
        }


@pytest.mark.asyncio
async def test_search_alert_points_at_the_readable_replacement(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    org = unique_org("knowledge-replacer")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin"])
    async with Agent(
        org=org, namespace="docs", agent="bot", base_url=control_plane_url, api_key=token
    ) as a:
        await a.call(
            "knowledge.upsert",
            {"labels": [], "source_uri": "old.md", "content": "Heliotrope is the working title."},
        )
        await a.call(
            "knowledge.upsert",
            {
                "source_uri": "new.md",
                "labels": [],
                "content": "The project shipped in April.",
                "replaces": ["old.md"],
            },
        )
        query = {
            "query": "heliotrope",
            "search_mode": "lexical",
            "namespace_scope": "this",
            "link_graph": True,
        }
        old, new = await a.knowledge.search(
            "heliotrope", search_mode="lexical", namespace_scope="this", link_graph=True
        )
        assert new.source_uri == "new.md" and new.ref and new.link_score
        assert old.link_alerts == [{"relation": "supersedes", "ref": new.ref}]
        folded = await a.call("knowledge.search", {**query, "dedupe": True})
        assert [h["source_uri"] for h in folded["results"]] == ["new.md"]
        current = folded["results"][0]
        assert [(alt["ref"], alt["why"]) for alt in current["alternates"]] == [
            (old.ref, "replaced")
        ]
        assert "link_alerts" not in current
        assert folded["dedupe_collapsed"]["replaced"] == 1
        narrow = await a.call("knowledge.search", {**query, "uri_prefix": ["old"]})
        assert len(narrow["results"]) == 1
        assert "link_alerts" not in narrow["results"][0]


@pytest.mark.asyncio
async def test_cross_namespace_link_requires_read_access(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    org = unique_org("link-visibility")
    writer = mint_test_token(
        org=org, namespaces=["staff"], roles=["writer"], subject="staff-writer"
    )
    token = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"])
    async with Agent(
        org=org, namespace="staff", agent="bot", base_url=control_plane_url, api_key=writer
    ) as staff:
        await staff.call(
            "knowledge.upsert",
            {"source_uri": "plan.md", "content": "The launch plan.", "labels": []},
        )
    query = {"query": "heliotrope", "link_graph": True, "search_mode": "lexical"}
    async with Agent(
        org=org, namespace="docs", agent="bot", base_url=control_plane_url, api_key=token
    ) as a:
        await a.call(
            "knowledge.upsert",
            {
                "source_uri": "intro.md",
                "content": "Heliotrope. See [plan](knowledge:staff/plan.md).",
                "labels": [],
            },
        )
        both = await a.call("knowledge.search", {**query, "namespaces": ["staff"]})
        assert [h["source_uri"] for h in both["results"]] == ["intro.md", "plan.md"]
    reader = mint_test_token(org=org, namespaces=["docs"], roles=["viewer"], subject="reader")
    async with Agent(
        org=org, namespace="docs", agent="bot", base_url=control_plane_url, api_key=reader
    ) as b:
        result = await b.call("knowledge.search", {**query, "namespace_scope": "all_mine"})
        assert [h["source_uri"] for h in result["results"]] == ["intro.md"]
        assert "link_alerts" not in result["results"][0]
