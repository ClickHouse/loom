"""A `search.query` answer cut by its reply budget after its memory leg left namespaces
unread continues in pages that say so, against a running server: every page the cut names
lists the memory leg with the first answer's state, reason and namespaces, and none of
them is complete.

The memory leg is partial here by a tier stop: the vector search of a scoped token's
question ends at the first namespace of the token that holds a match.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration import test_parked_pages as pages
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio]

# What each row of the first namespace says of its subject, the first as the question
# says it. Each row shares the question's subject, so it is close enough to be served,
# and states a fact of its own, so none restates another.
_FACTS = (
    "takes nine minutes",
    "runs after every deploy",
    "reads its index from disk",
    "is skipped on a hot restart",
)


def _scoped_token(org: str, *namespaces: str, subject: str = "page-tier-reader") -> str:
    """A scoped token that reads `namespaces` as a viewer: their order is its priority."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=list(namespaces),
        roles=[],
        ns_roles=dict.fromkeys(namespaces, "viewer"),
        ttl_seconds=600,
    )


def _memory_leg(out: dict[str, Any]) -> dict[str, Any]:
    return next(leg for leg in out["coverage"]["legs"] if leg["leg"] == "memory")


def _unread(out: dict[str, Any]) -> tuple[str, str | None, list[str] | None]:
    """What the memory leg of `out` says it left unread: its state, why, and where."""
    leg = _memory_leg(out)
    return leg["state"], leg.get("reason"), leg.get("namespaces")


def _keys(out: dict[str, Any]) -> list[str]:
    return [hit["memory_key"] for hit in out["memory"].get("results") or []]


async def _seed(base: str, mint: Callable[..., str], org: str, first: str, later: str) -> None:
    """Rows on one subject in two namespaces: each of `_FACTS` in `first`, the first of
    them in `later`."""
    for ns, facts in ((first, _FACTS), (later, _FACTS[:1])):
        # A token per namespace: a write is a read of its namespace, and `labels: []`
        # after a read of another namespace is refused.
        seeder = mint(org=org, namespaces=[ns], roles=["writer"], subject=f"seed-{ns}")
        async with pages._client(base, seeder) as http:
            for i, fact in enumerate(facts):
                body = {
                    "org": org,
                    "namespace": ns,
                    "agent": "a",
                    "memory_key": f"note-{ns}-{i}",
                    # Each row's own sentence: one text in two rows would be served once.
                    "value": f"The cache warm-up in {ns} {fact}",
                    # A seed from outside Loom: with auth on, a bot's write declares where
                    # its content comes from.
                    "labels": [],
                }
                await pages._post(http, "memory.set", body)


def _question(org: str, first: str) -> dict[str, Any]:
    """The search of every namespace its caller reads, asked from `first` in the words of
    that namespace's first row, so that row's match is past the stop. `explain` serves
    every hit, the ones a leading answer holds back too."""
    return {
        "org": org,
        "namespace": first,
        "query": f"The cache warm-up in {first} {_FACTS[0]}",
        "namespace_scope": "all_mine",
        "sections": ["memory"],
        "coverage": "full",
        "explain": True,
    }


async def _stopped(http: httpx.AsyncClient, asked: dict[str, Any]) -> dict[str, Any]:
    """The uncut answer to `asked` (`_question`) once it serves every row of its namespace
    and its memory leg was read partly."""
    rows = {f"note-{asked['namespace']}-{i}" for i in range(len(_FACTS))}

    async def ended_at_the_first() -> dict[str, Any] | None:
        out = await pages._post(http, "search.query", asked)
        return out if rows <= set(_keys(out)) and _memory_leg(out)["state"] == "partial" else None

    return await eventually(ended_at_the_first, max_wait=30, description="the first rows")


async def _cut_after_one(
    http: httpx.AsyncClient, asked: dict[str, Any], full: dict[str, Any]
) -> dict[str, Any]:
    """`asked` again under a budget of about `full`, its uncut answer, with one hit: the
    cut parks the hits it leaves out."""
    head = {**full, "memory": {**full["memory"], "results": full["memory"]["results"][:1]}}
    cut = await pages._post(
        http, "search.query", {**asked, "reply_chars": pages._compact(head) + 600}
    )
    assert cut["truncated"] is True and cut["cut"]["reason"] == "reply_budget"
    return cut


async def test_the_pages_of_a_cut_search_name_the_namespaces_its_first_answer_left_unread(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a page of a search whose vector search of the question ended before a
    namespace answers its memory leg `searched`, names another reason or other namespaces
    than the first answer, or answers `complete`."""
    org, tag = unique_org("page-tier"), uuid.uuid4().hex[:6]
    first, later = f"first-{tag}", f"later-{tag}"
    await _seed(control_plane_url, mint_test_token, org, first, later)
    asked = _question(org, first)
    async with pages._client(control_plane_url, _scoped_token(org, first, later)) as http:
        full = await _stopped(http, asked)
        unread = _unread(full)
        assert unread == ("partial", "tier_stop", [later])
        assert "cut" not in full, full["cut"]
        hits = _keys(full)
        cut = await _cut_after_one(http, asked, full)
        assert _unread(cut) == unread and cut["coverage"]["complete"] is False
        assert 0 < len(_keys(cut)) < len(hits)
        served, answers = await pages._pages(http, "search.query", cut, _keys)
    assert answers
    for page in answers:
        assert _unread(page) == unread, page["coverage"]
        assert page["coverage"]["complete"] is False, page["coverage"]
    # The cut answer and its pages serve the uncut answer's hits, each once and in order.
    assert served == hits
