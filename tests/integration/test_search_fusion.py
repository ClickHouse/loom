"""Ranking preferences and the rewrite leg against a running server and its ClickHouse:
`prefer` moves the hits the legs ranked and never removes one, `recent` moves a newer
copy of one text above an older one in a fused ranking and is served off in a ranking
of one leg, a search ordered by date keeps its date order and names `prefer` served as
none, `search.query` with no preference serves its knowledge section in the order of
`knowledge.search`, and `rewrite: "on"` is served off and named in `applied` under
`search_rewrite_enabled` off and served under it on, on `knowledge.search` and on
`search.query` alike, in one case, since the setting is the deployment's.

Each test writes its documents fresh in its own org, so they sit in a part that still
has its text index."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._document_search import (
    NS,
    post_op,
    search_docs,
    search_section,
    setting_on,
    unique_word,
    uris,
    write_docs,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

# A fused ranking with no rerank and no literal leg, one hit per chunk, copies served.
FUSED = {
    "search_mode": "hybrid",
    "dedupe": False,
    "literal": "off",
    "rerank": "none",
    "collapse_sections": False,
}


def _applied(answer: dict[str, Any], field: str) -> list[dict[str, Any]]:
    return [a for a in answer.get("applied", []) if a["field"] == field]


def _docs(word: str) -> dict[str, str]:
    return {
        "lamps.md": f"The {word} lamp is trimmed at dusk by the keeper.",
        "tides.md": f"The {word} sluice opens two hours before the tide, {word} or not.",
        "bells.md": f"The {word} bell rings at noon.",
    }


@pytest.mark.asyncio
async def test_a_preference_keeps_every_hit(control_plane_url: str) -> None:
    """Fails when `prefer` leaves a hit out or adds one, when a lexical search, a ranking
    of one leg, serves `recent` or names another preference served otherwise, or when
    `prefer: []` moves a hit."""
    org, word = unique_org("prefer-keeps"), unique_word()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, _docs(word))
        plain = await search_docs(c, org, word, collapse_sections=False)
        assert sorted(uris(plain)) == ["bells.md", "lamps.md", "tides.md"]
        # Each preference, and what a ranking of one leg names it served as: None when
        # served as sent.
        served: list[tuple[list[str], list[str] | None]] = [
            (["recent"], []),
            (["current"], None),
            (["authoritative"], None),
            (["recent", "current"], ["current"]),
        ]
        for prefer, unfused in served:
            preferred = await search_docs(c, org, word, collapse_sections=False, prefer=prefer)
            assert sorted(uris(preferred)) == sorted(uris(plain)), prefer
            entries = [
                (a["requested"], a["served"], a["reason"]) for a in _applied(preferred, "prefer")
            ]
            assert entries == ([] if unfused is None else [(prefer, unfused, "unfused")]), prefer
        assert uris(await search_docs(c, org, word, collapse_sections=False, prefer=[])) == uris(
            plain
        )


@pytest.mark.asyncio
async def test_recent_moves_a_newer_near_tie_above_an_older_one(control_plane_url: str) -> None:
    """Two documents hold one text, one changed at its source years ago and one now, so
    every leg ties them. Fails when `prefer: ["recent"]` in a fused ranking leaves the
    older first, serves a hit more or less, or names itself served otherwise, or when it
    moves a hit of a search ordered by date."""
    org, word = unique_org("prefer-near-tie"), unique_word()
    text = f"The {word} ferry leaves the north pier at nine."
    modified = {
        "a-old.md": "2019-03-01T09:00:00+00:00",
        "b-new.md": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, dict.fromkeys(modified, text), modified=modified)
        plain = await search_docs(c, org, word, **FUSED)
        assert uris(plain) == ["a-old.md", "b-new.md"]
        preferred = await search_docs(c, org, word, **FUSED, prefer=["recent"])
        assert uris(preferred) == ["b-new.md", "a-old.md"]
        assert _applied(preferred, "prefer") == []
        dated = await search_docs(c, org, word, **FUSED, order="recent")
        assert uris(dated) == ["b-new.md", "a-old.md"]
        dated_preferred = await search_docs(
            c, org, word, **FUSED, order="recent", prefer=["recent"]
        )
        assert uris(dated_preferred) == uris(dated)


@pytest.mark.asyncio
async def test_a_search_ordered_by_date_keeps_its_order_and_names_prefer(
    control_plane_url: str,
) -> None:
    """Fails when `prefer` moves a hit of a search ordered by date, or that search does
    not say it served no preference."""
    org, word = unique_org("prefer-recent"), unique_word()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, _docs(word))
        dated = await search_docs(c, org, word, order="recent")
        preferred = await search_docs(c, org, word, order="recent", prefer=["recent"])
        assert uris(preferred) == uris(dated)
        (entry,) = _applied(preferred, "prefer")
        assert (entry["requested"], entry["served"], entry["reason"]) == (
            ["recent"],
            [],
            "order_recent",
        )


@pytest.mark.asyncio
async def test_search_query_with_no_preference_serves_the_order_of_knowledge_search(
    control_plane_url: str,
) -> None:
    """Fails when the knowledge section of `search.query` with `prefer: []` and no
    literal leg serves other hits, or the same hits in another order, than
    `knowledge.search` with the same request."""
    org, word = unique_org("prefer-none"), unique_word()
    docs = {
        **_docs(word),
        "harbour.md": f"The {word} harbour master logs each {word} arrival.",
        "pier.md": f"The {word} pier is closed on {word} days with a {word} gale.",
    }
    # The two ops default to different lexical weights, so the request names one.
    same = {"dedupe": False, "literal": "off", "lexical_weight": 0.5, "top_k": 10}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, docs)
        ranked = await search_docs(c, org, word, search_mode="hybrid", **same)
        assert sorted(uris(ranked)) == sorted(docs)
        section = await search_section(c, org, word, prefer=[], **same)
        assert uris(section) == uris(ranked)


def _rewrite_body(org: str, word: str) -> dict[str, Any]:
    """A `search.query` of `word` in `org`'s knowledge alone, asked to rewrite."""
    return {
        "org": org,
        "namespace": NS,
        "query": word,
        "namespace_scope": "this",
        "min_similarity": 0,
        "sections": ["knowledge"],
        "rewrite": "on",
    }


async def _served_off(c: httpx.AsyncClient, org: str, word: str, plain: dict[str, Any]) -> None:
    """`rewrite: "on"` under `search_rewrite_enabled` off: the hits of the search without
    it, and an entry naming the setting, on `knowledge.search` and `search.query`."""
    rewritten = await search_docs(c, org, word, **FUSED, rewrite="on")
    assert uris(rewritten) == uris(plain)
    for answer in (rewritten, await post_op(c, "search.query", _rewrite_body(org, word))):
        (entry,) = _applied(answer, "rewrite")
        assert (entry["requested"], entry["served"], entry["setting"]) == (
            "on",
            "off",
            "search_rewrite_enabled",
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("require_fake_llm")
async def test_a_rewrite_is_served_as_the_deployment_allows(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """`search_rewrite_enabled` off, then on with a model that answers, then off again,
    in one case: the setting is the deployment's, so a case that turned it on would race
    one that read it off beside it. Fails when `rewrite: "on"` under the setting off
    changes the hits or reads as served, or under it on in a fused search reads as served
    otherwise, notes its leg dropped, or serves a hit more or less than the search
    without it, on `knowledge.search` or `search.query`."""
    org, word = unique_org("rewrite"), unique_word()
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="fusion-operator")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, _docs(word))
        plain = await search_docs(c, org, word, **FUSED)
        assert sorted(uris(plain)) == ["bells.md", "lamps.md", "tides.md"]
        assert _applied(plain, "rewrite") == []
        await _served_off(c, org, word, plain)
        async with setting_on(c, "search_rewrite_enabled", operator):
            rewritten = await search_docs(c, org, word, **FUSED, rewrite="on")
            unified = await post_op(c, "search.query", _rewrite_body(org, word))
        assert sorted(uris(rewritten)) == sorted(uris(plain))
        for answer in (rewritten, unified):
            assert _applied(answer, "rewrite") == [], answer.get("applied")
            assert not [n for n in answer.get("degraded", []) if "rewrite_dropped" in n]
        assert sorted(uris(unified["knowledge"])) == sorted(uris(plain))
        await _served_off(c, org, word, plain)
