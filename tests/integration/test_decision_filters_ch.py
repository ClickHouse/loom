"""The decision filters on the real schema: `memory.list` and `decision.precedents` keep
decisions by origin, read from the decisions' live and kept lineage edges, and by when
they were said; a person filter takes a person address or an email, refuses a plain name
by its form, and answers a person it cannot resolve as one with no decisions; a list a
filter narrowed to decisions says so in `applied`; and decision hits of `memory.search`
and `search.query` carry the people fields their records hold.

A defect these fail on: an origin read from a tag (a filter that writes a memory version,
or misses a decision whose edge was retired), a `recorded` filter that keeps a mined
decision with a live edge, a window over the write time where a said time is stored, a
person filter that answers differently for an unknown person, a plain name served as an
empty page, a narrowing not reported, or a decision hit without its owner.

Threads, edges and the extractor's rows are written in-process; the reads a client makes
go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "filters"
WRITER = "claude-code"
# The `applied` entry of a list a decision filter narrowed to decisions, its set values.
NARROWED = {"field": "memory_type", "served": "decision", "reason": "decision_filters"}


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("decision-filters")


Call = Callable[[str, dict[str, Any]], Awaitable[httpx.Response]]


@asynccontextmanager
async def _caller(base: str, token: str, org: str) -> AsyncIterator[Call]:
    """A call of an op over HTTP as `token`, inside the org and the namespace."""
    async with httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, body: dict[str, Any]) -> httpx.Response:
            return await client.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})

        yield call


async def _ok(call: Call, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await call(op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    out: dict[str, Any] = r.json()
    return out


async def _thread_decision(org: str) -> str:
    """The key of a decision the extractor holds from a new chat thread, with its live
    chat edge."""
    mid = await lineage.thread_decision(org, NS, await lineage.add_thread(org, NS))
    return next(k for k, r in (await lineage.rows(org, NS)).items() if r["memory_id"] == mid)


async def _retire_edges(org: str, key: str) -> None:
    """Retire every edge of the extractor's row of `key`, as the cascade does when its
    document is gone and no person keeps it."""
    from server.memory.store import decision_sources

    mk = (NS, EXTRACTOR_AGENT, "-", "-", key)
    edges = (await decision_sources.edges_of_decisions(org, [mk]))[mk]
    assert await decision_sources.set_edge_state(edges, state="retired", cause="deleted")


async def _listed(call: Call, **filters: Any) -> tuple[set[str], dict[str, Any]]:
    out = await _ok(call, "memory.list", {"agent": "*", **filters})
    return {e["memory_key"] for e in out["entries"]}, out


async def test_origin_lists_by_live_and_kept_edges_and_writes_nothing(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `origin` is read from anything but a decision's live and kept edges,
    when a filter writes a memory version, or when the narrowing is not reported."""
    chat = await _thread_decision(org)
    dropped = await _thread_decision(org)
    await _retire_edges(org, dropped)
    stored = await lineage.rows(org, NS)
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        rec = await _ok(
            call,
            "decision.record",
            {
                "agent": WRITER,
                "category": "deploy",
                "scenario": "runner image for the export jobs",
                "reasoning": "The runner image drifted twice this month.",
                "outcome": "pin the runner image by digest",
            },
        )
        by_chat, out = await _listed(call, origin="chat")
        by_recorded, _ = await _listed(call, origin="recorded")
        tagged, _ = await _listed(call, origin="chat", tags=["decision:category:none-such"])
    assert by_chat == {chat}, "the decision whose chat edge was retired is no chat decision"
    assert out["total"] == 1, out
    assert [{k: v for k, v in a.items() if v is not None} for a in out["applied"]] == [NARROWED]
    assert by_recorded == {rec["memory_key"], dropped}
    assert tagged == set(), "the tag filter keeps its meaning beside a decision filter"
    after = await lineage.rows(org, NS)
    for key in (chat, dropped):
        assert (after[key]["memory_id"], after[key]["version"]) == (
            stored[key]["memory_id"],
            stored[key]["version"],
        ), "a filter by origin writes no memory version"


async def test_the_window_reads_the_said_time(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `since` and `until` bound the write time of a decision that states when
    it was said, or when `until` before `since` is not refused."""
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        keys = {}
        for month in ("03", "05"):
            rec = await _ok(
                call,
                "decision.record",
                {
                    "agent": WRITER,
                    "category": "deploy",
                    "scenario": f"release train for month {month}",
                    "reasoning": "One train a month.",
                    "outcome": f"ship the {month} train",
                    "valid_at": f"2026-{month}-10T09:00:00Z",
                },
            )
            keys[month] = rec["memory_key"]
        april, _ = await _listed(call, since="2026-04-01T00:00:00Z")
        march, _ = await _listed(
            call, since="2026-03-01T00:00:00Z", until="2026-03-31T00:00:00+00:00"
        )
        swapped = await call(
            "memory.list",
            {"agent": "*", "since": "2026-05-01T00:00:00Z", "until": "2026-04-01T00:00:00Z"},
        )
    assert (april, march) == ({keys["05"]}, {keys["03"]})
    assert swapped.status_code == 422, swapped.text


async def test_a_person_filter_takes_an_address_or_an_email_and_refuses_a_name(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a plain name is answered as an empty page, when an unknown person and a
    person with no decisions answer differently, or when a filter beside another memory
    type is served."""
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        await _ok(
            call,
            "decision.record",
            {
                "agent": WRITER,
                "category": "deploy",
                "scenario": "who rolls back a failed release",
                "reasoning": "The on-call engineer holds the pager.",
                "outcome": "the on-call engineer rolls back",
                "owner": "Ann Lee",
            },
        )
        answers = []
        for person in ("entity:person/ann-lee", "nobody@example.com"):
            listed, out = await _listed(call, owner=person)
            found = await _ok(
                call, "decision.precedents", {"query": "roll back a release", "owner": person}
            )
            answers.append((listed, sorted(out), found["precedents"], sorted(found)))
        refused = [
            await call(op, {**body, field: "Ann Lee"})
            for op, body in (
                ("memory.list", {"agent": "*"}),
                ("decision.precedents", {"query": "roll back a release"}),
            )
            for field in ("owner", "decision_maker")
        ]
        other_type = await call(
            "memory.list", {"agent": "*", "memory_type": "semantic", "owner": "ann@example.com"}
        )
    assert answers[0] == answers[1] and answers[0][0] == set() and answers[0][2] == []
    for r in refused:
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["reason"] == "person_filter_format", detail
        assert "entity:<kind>/<key>" in detail["message"] and "email" in detail["message"]
    assert other_type.status_code == 422
    assert other_type.json()["detail"]["reason"] == "decision_filters_need_decisions"


async def test_precedents_by_origin_serve_the_latest_quote(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `decision.precedents` with `origin` serves a decision of another origin,
    or a chat decision without the quote of its edge."""
    chat = await _thread_decision(org)
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        await _ok(
            call,
            "decision.record",
            {
                "agent": WRITER,
                "category": "release",
                "scenario": "export ship date",
                "reasoning": "The customer demo is on Monday.",
                "outcome": "we ship the export on Friday",
            },
        )
        body = {"query": "ship the export on Friday", "top_k": 5}

        async def by_origin() -> list[dict[str, Any]] | None:
            found = (await _ok(call, "decision.precedents", {**body, "origin": "chat"}))[
                "precedents"
            ]
            return found or None

        found = await eventually(by_origin, max_wait=60, description="a chat precedent")
        recorded = (await _ok(call, "decision.precedents", {**body, "origin": "recorded"}))[
            "precedents"
        ]
    assert [p["memory_key"] for p in found] == [chat], found
    assert found[0]["origin"] == "chat", found[0]
    assert found[0]["quote"]["text"] == lineage.MEETING_OUTCOME, found[0]
    assert all(p["origin"] == "recorded" for p in recorded), recorded


async def test_search_hits_carry_the_people_their_records_hold(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision hit of `memory.search` or `search.query` leaves out the owner
    its record holds, or serves a people field on a row that is no decision."""
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        rec = await _ok(
            call,
            "decision.record",
            {
                "agent": WRITER,
                "category": "storage",
                "scenario": "retention for raw transcripts",
                "reasoning": "Replay needs 30 days.",
                "outcome": "keep raw transcripts 30 days",
                "owner": "Ann Lee",
            },
        )
        query = {"query": "how long do we keep raw transcripts", "agent": "*"}

        async def hit(op: str) -> dict[str, Any] | None:
            out = await _ok(call, op, query)
            results = (out["memory"] if op == "search.query" else out).get("results") or []
            return next((h for h in results if h["memory_key"] == rec["memory_key"]), None)

        hits = [
            await eventually(lambda op=op: hit(op), max_wait=60, description=f"{op} hit")
            for op in ("memory.search", "search.query")
        ]
    for h in hits:
        assert (h["owner"], h["owner_basis"]) == ("Ann Lee", "asserted"), h
        assert (h["decision_maker"], h["decision_maker_basis"]) == (WRITER, "self"), h
        assert h["origin"] == "recorded" and "due" not in h, h
