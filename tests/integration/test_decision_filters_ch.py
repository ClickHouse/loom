"""The decision filters on the real schema: `memory.list` and `decision.precedents` keep
decisions by origin, read from the decisions' live and kept lineage edges, and by when
they were said; a list a filter narrowed to decisions says so in `applied`; and a
decision `memory.get`, `memory.search` and `search.query` serve carries the people
fields its record holds. A decision a later source restated serves that source's quote,
with its document's title and link.

A defect these fail on: an origin read from a tag (a filter that writes a memory version,
or misses a decision whose edge was retired), a `recorded` filter that keeps a mined
decision with a live edge, a window over the write time where a said time is stored, a
narrowing not reported, a filter beside another memory type served, a name taken as a
person filter, a decision read without its owner, or a latest quote served without the
document it was said in.

Threads, edges and the extractor's rows are written in-process; the reads a client makes
go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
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


async def _restate(org: str, key: str) -> tuple[str, Quote]:
    """A second chat thread that restates the extractor's decision of `key` a day after
    its first source, written as the extractor's edge of a restatement holds it: its
    address and its quote."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    uri = await lineage.add_thread(org, NS)
    quote = Quote(
        text=lineage.MEETING_OUTCOME,
        turn_id=1,
        speaker="Ben",
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=lineage.MEETING_START + timedelta(days=1),
        permalink=f"{uri}?m=1",
    )
    ident = (org, NS, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=NS,
        source_uri=uri,
        section="Export: We ship the export on Friday.",
        doc_revision=1,
        doc_metadata={"source_kind": "slack", "source_item_type": "slack_thread"},
        quotes=[quote],
        check_flags=(),
    )
    restated = replace(fresh, said_at=quote.said_at, stance="restates")
    assert not await decision_lineage.record_mined(org, [(row, restated)])
    return uri, quote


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
        by_recorded, recorded = await _listed(call, origin="recorded")
        tagged, _ = await _listed(call, origin="chat", tags=["decision:category:none-such"])
    assert by_chat == {chat}, "the decision whose chat edge was retired is no chat decision"
    assert out["total"] == 1, out
    assert [{k: v for k, v in a.items() if v is not None} for a in out["applied"]] == [NARROWED]
    assert by_recorded == {rec["memory_key"], dropped}
    served = {e["memory_key"]: e["origin"] for e in recorded["entries"]}
    assert served == {rec["memory_key"]: "recorded", dropped: "chat"}, (
        "a decision serves its speaking source's origin, a retired one's when all are"
    )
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


async def test_a_filter_beside_another_memory_type_is_refused(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision filter sent beside a memory type other than `decision` is
    served."""
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        other_type = await call(
            "memory.list", {"agent": "*", "memory_type": "semantic", "origin": "chat"}
        )
    assert other_type.status_code == 422, other_type.text
    assert other_type.json()["detail"]["reason"] == "decision_filters_need_decisions"


async def test_a_person_filter_takes_an_address_or_an_email(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a name is served as a person filter, or when a person no account or
    record identifies answers anything but an empty page of decisions."""
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        await _ok(
            call,
            "decision.record",
            {
                "agent": WRITER,
                "category": "deploy",
                "scenario": "canary length for the export service",
                "reasoning": "Two hours caught the last regression.",
                "outcome": "run the canary for two hours",
                "owner": "Ann Lee",
            },
        )
        named = await call("memory.list", {"agent": "*", "owner": "Ann Lee"})
        nobody, out = await _listed(call, owner="nobody@example.com")
        precedents = await _ok(
            call,
            "decision.precedents",
            {"query": "canary length", "decision_maker": "entity:person/nobody"},
        )
    assert named.status_code == 422, named.text
    assert named.json()["detail"]["reason"] == "person_filter_format"
    assert named.json()["detail"]["field"] == "owner"
    assert nobody == set() and out["total"] == 0, out
    assert [{k: v for k, v in a.items() if v is not None} for a in out["applied"]] == [NARROWED]
    assert precedents["precedents"] == []


async def test_precedents_by_origin_serve_the_latest_quote(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `decision.precedents` with `origin` serves a decision of another origin,
    or a chat decision a later thread restated without that thread's quote, or when
    `search.query` serves that quote without the later thread's title and address."""
    chat = await _thread_decision(org)
    later, quote = await _restate(org, chat)
    token = mint_test_token(org=org, namespaces=[NS], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        rec = await _ok(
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

        async def by_origin(origin: str, key: str) -> list[dict[str, Any]] | None:
            found = (await _ok(call, "decision.precedents", {**body, "origin": origin}))[
                "precedents"
            ]
            return found if any(p["memory_key"] == key for p in found) else None

        found = await eventually(
            lambda: by_origin("chat", chat), max_wait=60, description="a chat precedent"
        )
        recorded = await eventually(
            lambda: by_origin("recorded", rec["memory_key"]),
            max_wait=60,
            description="a recorded precedent",
        )

        async def quoted() -> dict[str, Any] | None:
            out = await _ok(
                call,
                "search.query",
                {"query": body["query"], "namespace_scope": "this", "sections": ["memory"]},
            )
            hits = out["memory"]["results"]
            return next((h for h in hits if h["memory_key"] == chat and h.get("quote")), None)

        hit = await eventually(quoted, max_wait=60, description="the hit's latest quote")
    assert [p["memory_key"] for p in found] == [chat], found
    assert found[0]["origin"] == "chat", found[0]
    served = found[0]["quote"]
    assert (served["text"], served["permalink"]) == (quote.text, quote.permalink), served
    assert (served["link"], served["link_kind"]) == (quote.permalink, "chat"), served
    assert chat not in {p["memory_key"] for p in recorded}, recorded
    assert all(p["origin"] == "recorded" for p in recorded), recorded
    assert hit is not None
    assert hit["quote"]["source_title"] == "#export thread", hit["quote"]
    assert hit["quote"]["next"]["arguments"] == {"source_uri": later, "namespace": NS}, hit


async def test_decision_reads_carry_the_people_their_records_hold(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `memory.get` of a decision, or a decision hit of `memory.search` or
    `search.query`, leaves out the owner its record holds, or serves a due date its record
    does not hold."""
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
        got = await _ok(call, "memory.get", {"agent": WRITER, "memory_key": rec["memory_key"]})
    for h in [*hits, got]:
        assert (h["owner"], h["owner_basis"]) == ("Ann Lee", "asserted"), h
        assert (h["decision_maker"], h["decision_maker_basis"]) == (WRITER, "self"), h
        assert h["origin"] == "recorded" and "due" not in h, h
