"""A `search.query` answer cut by its reply budget after its memory leg left namespaces
unread continues in pages that say so, against a running server: every page the cut names
lists the memory leg with the first answer's state, reason and namespaces, and none of
them is complete.

The memory leg is partial here by a tier stop: the vector search of a scoped token's
question ends at the first namespace of the token that holds a match, which needs a
server that checks bearers (`LOOM_AUTH_REQUIRED=true`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import auth_on, past_rate_limit, unique_org

pytestmark = [pytest.mark.asyncio]

# What the rows of the first namespace share beside the question's words: text that makes
# each hit large enough for a budget to hold some and leave out others.
_FILLER = "lantern quartz meadow copper violet summit ember canyon willow "
_FACTS = (
    "takes nine minutes",
    "runs after every deploy",
    "reads its index from disk",
    "is skipped on a hot restart",
)


def _compact(body: Any) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False))


async def _post(http: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    response = await past_rate_limit(lambda: http.post(f"/v1/{op}", json=body))
    assert response.status_code == 200, f"{op}: {response.status_code} {response.text[:300]}"
    return dict(response.json())


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _scoped_token(org: str, *namespaces: str) -> str:
    """A scoped token that reads `namespaces` as a viewer: their order is its priority."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject="page-tier-reader",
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


async def test_the_pages_of_a_cut_search_name_the_namespaces_its_first_answer_left_unread(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a page of a search whose vector search of the question ended before a
    namespace answers its memory leg `searched`, names another reason or other namespaces
    than the first answer, or answers `complete`."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers: a scoped token's order sets the tiers")
    org, tag = unique_org("page-tier"), uuid.uuid4().hex[:6]
    first, later = f"first-{tag}", f"later-{tag}"
    rows = {first: _FACTS, later: _FACTS[:1]}
    for ns, facts in rows.items():
        # A token per namespace: a write is a read of its namespace, and `labels: []`
        # after a read of another namespace is refused.
        seeder = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject=f"seed-{ns}")
        async with _client(control_plane_url, seeder) as http:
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
                if i:
                    body["value"] += ". " + _FILLER * 4
                await _post(http, "memory.set", body)

    # The question is the first row's own text, so that row's match is past the stop.
    # `explain` serves every hit, the ones a leading answer holds back too.
    asked = {
        "org": org,
        "namespace": first,
        "query": f"The cache warm-up in {first} {_FACTS[0]}",
        "namespace_scope": "all_mine",
        "sections": ["memory"],
        "coverage": "full",
        "explain": True,
    }
    async with _client(control_plane_url, _scoped_token(org, first, later)) as http:

        async def ended_at_the_first() -> dict[str, Any] | None:
            out = await _post(http, "search.query", asked)
            served = {h["memory_key"] for h in out["memory"].get("results") or []}
            every = {f"note-{first}-{i}" for i in range(len(_FACTS))}
            return out if every <= served and _memory_leg(out)["state"] == "partial" else None

        full = await eventually(ended_at_the_first, max_wait=30, description="the first rows")
        unread = _unread(full)
        assert unread == ("partial", "tier_stop", [later])
        assert "cut" not in full, full["cut"]

        # A budget that holds the first hit: the cut leaves out the others and parks them.
        head = {**full, "memory": {**full["memory"], "results": full["memory"]["results"][:1]}}
        cut = await _post(http, "search.query", {**asked, "reply_chars": _compact(head) + 600})
        assert cut["truncated"] is True and cut["cut"]["reason"] == "reply_budget"
        assert _unread(cut) == unread and cut["coverage"]["complete"] is False
        kept = [h["memory_key"] for h in cut["memory"]["results"]]
        assert 0 < len(kept) < len(full["memory"]["results"])

        async def page_of(arguments: dict[str, Any]) -> dict[str, Any]:
            """The page `arguments` names, once it is readable: a cut parks its list by an
            unwaited insert, and a read ahead of its flush finds none."""

            async def served() -> dict[str, Any] | None:
                out = await _post(http, "search.query", arguments)
                return None if out.get("abstain_code") == "page_expired" else out

            return await eventually(served, max_wait=30, description=f"page {arguments['page']}")

        pages, body = [], cut
        while (body.get("cut") or {}).get("next"):
            call = body["cut"]["next"]
            assert call["op"] == "search.query" and call["arguments"]["page"].startswith("page/")
            body = await page_of(call["arguments"])
            pages.append(body)
            assert len(pages) < 30, "the pages never end"
        assert pages
        for page in pages:
            assert _unread(page) == unread, page["coverage"]
            assert page["coverage"]["complete"] is False, page["coverage"]
        # The pages serve the hits the cut left out, each once.
        paged = [h["memory_key"] for page in pages for h in page["memory"].get("results") or []]
        assert kept + paged == [h["memory_key"] for h in full["memory"]["results"]]
