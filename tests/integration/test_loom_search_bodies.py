"""What each memory hit of `search.query` carries against a running server, over HTTP and
over MCP on the `core` and `coding` listings: an unset `bodies` serves the write-time clip
memory.search serves at any `top_k`; under `bodies: "unit"` a governed definition the
body budget cuts names search.query with a larger `body_budget_tokens` only where the
reply holds that budget, and the budget, which no MCP listing names, serves it whole; a
definition the body budget serves past the MCP reply ceiling is clipped by the transport.
memory.search sends each hit's ranking terms only under `explain: true`, and the settings
hold no `memory_search_excerpt_bodies_k`.

The MCP cases hold at the default `mcp_reply_max_chars`, 48,000 characters: 10,000 tokens
of body past the 8,000 characters kept for the rest of the reply."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest

from server.memory.domain.cut_mark import SEARCH_QUERY_LARGER_BUDGET_NEXT
from server.memory.domain.excerpt import EXCERPT_LIMIT
from server.transport.reply_budget import CLIP_MARKER
from tests.integration._eventually import eventually, term_leg_joined
from tests.integration._resources import from_outside, past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

TOOLSETS = ("core", "coding")
_ROTA = "the harbour pilot boards at the outer buoy before the rota turns "
ROTA_QUERY = "harbour pilot rota"
TERM = "Tidewater"
TERM_QUERY = f"what is {TERM} this quarter"
DEFINITION = "definition/tidewater"
_TIDE = "a tidewater shift runs from slack water to the next high tide at the quay "
_TERMS = {"explanation", "score_components"}

Read = Callable[[], Awaitable[dict[str, Any]]]


def _text(words: str, chars: int) -> str:
    return (words * (chars // len(words) + 1))[:chars]


def _identity(mint: Callable[..., str], label: str) -> tuple[dict[str, str], str]:
    """A fresh org and namespace, and an admin and writer token whose home namespace it
    is: over MCP `loom_search` reads the token's home."""
    org, ns = unique_org(label), label
    return {"org": org, "namespace": ns}, mint(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject=f"{label}@loom.test"
    )


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


async def _call(c: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    payload = from_outside(op, body)
    r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=payload))
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


async def _mcp(c: httpx.AsyncClient, toolset: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """`loom_search`'s structured content over MCP on `toolset`."""
    params = {"name": "loom_search", "arguments": arguments}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    r = await past_rate_limit(lambda: c.post(f"/mcp?toolset={toolset}", json=body))
    assert r.status_code == 200, r.text[:500]
    result = r.json()["result"]
    assert not result.get("isError"), result
    return dict(result["structuredContent"])


async def _hit(read: Read, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The first answer of `read` whose search waited for its term leg and holds a memory
    hit under `key`, and that hit: a search.query answer's memory section, else
    memory.search's own hits."""

    async def found() -> tuple[dict[str, Any], dict[str, Any]] | None:
        answer = await term_leg_joined(read)
        hits = (answer["memory"] if "memory" in answer else answer)["results"]
        return next(((answer, h) for h in hits if h["memory_key"] == key), None)

    return await eventually(found, description=f"a memory hit under {key}")


async def _rota(c: httpx.AsyncClient, at: dict[str, str], chars: int) -> None:
    body = {**at, "agent": "a", "memory_key": "rota", "memory_type": "semantic"}
    await _call(c, "memory.set", {**body, "value": _text(_ROTA, chars)})


async def _definition(c: httpx.AsyncClient, at: dict[str, str], body: str) -> None:
    """A definition of `TERM` whose body is `body`, promoted, so a search that names the
    term is served it governed, its whole value under `bodies: "unit"`."""
    row = {**at, "agent": "-", "memory_key": DEFINITION}
    value = {"term": TERM, "aliases": [], "body": body}
    await _call(c, "memory.set", {**row, "memory_type": "definition", "value": value})
    got = await _call(c, "memory.get", row)
    await _call(c, "memory.promote", {**row, "approved_sha256": got["content_sha256"]})


async def test_memory_snippet_finds_a_rule_beyond_the_search_clip(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    at, token = _identity(mint_test_token, "memory-snippet")
    rule = "The harbour rota requires a night watch."
    value = _text(_ROTA, EXCERPT_LIMIT + 100) + "\n" + rule
    # A long memory.set also writes passages under a synthetic session. Search the
    # writer's session so the fact's prefix, not a matching passage, is the baseline.
    writer = {**at, "agent": "a", "session_id": "watch"}
    asked = {**writer, "query": "harbour rota night watch", "search_mode": "lexical"}
    async with _client(control_plane_url, token) as c:
        row = {**writer, "memory_key": "rota", "memory_type": "semantic"}
        await _call(c, "memory.set", {**row, "value": value})
        _, plain = await _hit(partial(_call, c, "memory.search", asked), "rota")
        assert len(plain["content_excerpt"]) == EXCERPT_LIMIT
        assert rule not in plain["content_excerpt"]
        read = partial(_call, c, "memory.search", {**asked, "snippet_chars": 100})
        _, focused = await _hit(read, "rota")
        assert rule in focused["content_excerpt"]
        assert len(focused["content_excerpt"]) <= 100


async def test_search_by_path_or_alert_keeps_the_named_fact_and_its_read_filters(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A path in the text is a reference. A whole alert name can have a low cosine
    against the long runbook that contains it."""
    at, writer = _identity(mint_test_token, "named-facts")
    reader = mint_test_token(
        org=at["org"], namespaces=[at["namespace"]], subject="reader@loom.test", read_user_id="u"
    )
    key = "receivables/plan/account-renewal-review"
    alert = "DawnbridgeAftercare"
    doc = (
        f"With a {alert} paging error, inspect the region handoff log before the monthly "
        "review. Reminders can be delayed for twelve minutes."
    )
    rows = [
        (key, doc, "u", False),
        ("other/links", f"See {key} for the renewal plan. The alert list has moved.", "u", False),
        ("other/proposal", "Check the proposed account change.", "u", True),
        ("other/reader", "Check the current shipment schedule.", "someone-else", False),
    ]
    async with _client(control_plane_url, writer) as c:
        for name, value, user_id, proposed in rows:
            fields = {
                "agent": "writer",
                "memory_key": name,
                "user_id": user_id,
                "value": value,
                "memory_type": "semantic",
                "tags": ["ops"],
                "proposed": proposed,
                "classify": False,
            }
            saved = await _call(c, "memory.set", {**at, **fields})
            assert saved["status"] == ("proposed" if proposed else "active")

    async with _client(control_plane_url, reader) as c:
        ask = {"sections": ["memory"], "top_k": 1, "bodies": "none"}
        search = {**at, **ask, "query": key}
        for query in (key, alert):
            reads = [
                partial(_call, c, "search.query", {**search, "query": query}),
                partial(_mcp, c, "coding", {**ask, "query": query}),
            ]
            for read in reads:
                answer, hit = await _hit(read, key)
                assert answer["memory"]["results"][0] == hit
                assert not hit.get("content_excerpt")
        for fields in (
            {"exclude_tags": ["ops"]},
            {"reviewed_only": True},
            {"query": "other/proposal"},
            {"query": "other/reader"},
        ):
            reply = await _call(c, "search.query", {**search, **fields})
            asked = fields.get("query", key)
            assert all(row["memory_key"] != asked for row in reply["memory"]["results"])
        for filters in (
            {"memory_type": "procedural"},
            {"agent": "different-writer"},
            {"scope": "shared"},
            {"session_ids": ["different-session"]},
            {"until": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
            {"since": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
            {"category": "missing-category"},
            {"exclude_keys": [key]},
            {"min_similarity": 0.99, "floor_mode": "drop"},
        ):
            reply = await _call(c, "memory.search", {**at, "query": key, "agent": "*", **filters})
            assert all(row["memory_key"] != key for row in reply["results"]), filters


async def test_an_identifier_or_entity_cannot_restore_a_filtered_fact(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    at, token = _identity(mint_test_token, "filtered-lookups")
    ticket = "tracker/INC381947"
    procedure = "renewal/check"
    async with _client(control_plane_url, token) as c:
        for key, value in (
            (ticket, "The billing migration ended after the last branch closed."),
            (procedure, "For a retry, use a scheduled invoice reconciler before closing the file."),
            ("other/nearby", "A different issue, INC3819472, is on the hearing agenda."),
            ("other/shift", "The east coast team tracks the dispatch queue on Tuesday."),
        ):
            fields = dict(
                agent="writer",
                memory_key=key,
                memory_type="semantic",
                entities=["invoices"],
                value=value,
                classify=False,
            )
            assert (await _call(c, "memory.set", {**at, **fields}))["status"] == "active"
        req = {**at, "agent": "*", "top_k": 5}
        for name in (ticket, procedure):
            await _hit(partial(_call, c, "memory.search", {**req, "query": name}), name)
        for filters in (
            {"query": ticket, "min_similarity": 0.99, "floor_mode": "drop"},
            {"query": procedure, "entity_filter": ["invoices"], "memory_type": "procedural"},
            {"query": procedure, "entity_filter": ["invoices"], "category": "missing-category"},
            {"query": procedure, "entity_filter": ["invoices"], "scope": "shared"},
        ):
            reply = await _call(c, "memory.search", {**req, **filters})
            assert not reply["results"], filters


async def test_a_key_outside_the_vector_pool_still_beats_references_to_it(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    at, token = _identity(mint_test_token, "lookup-key")
    key = "receivables/plan/account-renewal-review"
    text = (
        "Bring the slides, send the draft to the lead, and compare answers before the meeting. "
        "The eastern team will lead the first dry run. Morning support will lead the second. "
        "Reconcile the remaining figures with the territory owners. Share the four phases. "
        "Never send cancellation messages in bulk. To close the matter check the journal."
    )
    topics = "dates prices contacts owners users export terms retries charts limits reports notes"
    async with _client(control_plane_url, token) as c:
        rows = [(key, text)] + [
            (f"other/{topic}", f"See {key} for {topic}. Exception {i} covers {topic}.")
            for i, topic in enumerate(topics.split())
        ]
        for name, value in rows:
            fields = dict(
                agent="writer", memory_key=name, value=value, memory_type="semantic", classify=False
            )
            saved = await _call(c, "memory.set", {**at, **fields})
            assert saved["status"] == "active"
        readback = await _call(c, "memory.get", {**at, "agent": "writer", "memory_key": key})
        assert readback["found"] and readback["value"] == text
        for k in (1, 20):
            search = dict(sections=["memory"], query=key, top_k=k)
            read = partial(_call, c, "search.query", {**at, **search})
            answer, hit = await _hit(read, key)
            assert answer["memory"]["results"][0] == hit
            assert hit["content_excerpt"] == f'"{text}" (#{key})'
            assert sum(r["memory_key"] == key for r in answer["memory"]["results"]) == 1

        # The named result and its references both fall below this floor.
        # A fresh page must also honor the original choice to omit their text.
        request = {**at, "query": key, "agent": "writer"}
        for mode in ("ids_only", "drop"):
            page = await _call(
                c,
                "memory.search",
                {
                    **request,
                    "top_k": 1,
                    "paging": True,
                    "floor_mode": mode,
                    "bodies": "unit",
                    "min_similarity": 0.99,
                },
            )
            if mode == "drop":
                assert not page["results"] and not page.get("next_page")
                continue
            assert page["results"] and page.get("next_page")
            assert all(not r["content_excerpt"] for r in page["results"])
            next_read = partial(_call, c, "memory.search", {**request, "page": page["next_page"]})

            async def flushed(read: Read = next_read) -> dict[str, Any] | None:
                reply = await read()
                return None if reply.get("abstain_code") == "page_expired" else reply

            more = await eventually(flushed, description="the parked search page")
            assert more["results"] and all(not r["content_excerpt"] for r in more["results"])


@pytest.mark.parametrize(
    ("session", "key", "alias"),
    [
        ("-", "rota/draft", None),
        ("-", "rota/draft", "rota/approved"),
        ("run/7", "rota/draft", None),
        ("run/7", "rota/draft", "rota/approved"),
        ("-", "/".join(["section"] * 20), None),
        ("/".join(["part"] * 24), "rota/draft", None),
    ],
)
async def test_a_long_promoted_memory_is_found_only_under_its_shared_key(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    key: str,
    session: str,
    alias: str | None,
) -> None:
    target = alias or key
    at, writer = _identity(mint_test_token, "passages")
    reader = mint_test_token(
        org=at["org"], namespaces=[at["namespace"]], roles=["viewer"], subject="pilot@loom.test"
    )
    value = _text(_ROTA, 1900)
    source = dict(at, agent="port", session_id=session, memory_key=key)
    async with _client(control_plane_url, writer) as c:
        await _call(
            c,
            "memory.set",
            dict(
                source,
                value=value,
                memory_type="semantic",
                classify=False,
                wait_for_verdict=True,
                labels=[],
            ),
        )
        row = await _call(c, "memory.get", source)
        await _call(
            c,
            "memory.promote",
            dict(source, target_key=target, approved_sha256=row["content_sha256"]),
        )

    async with _client(control_plane_url, reader) as c:
        request = dict(at, agent="pilot", query=ROTA_QUERY, top_k=5, scope="shared", bodies="unit")
        answer, hit = await _hit(lambda: _call(c, "memory.search", request), target)
        assert [h["memory_key"] for h in answer["results"]] == [target]
        assert hit["content_excerpt"] == value
        assert hit["memory_type"] == "semantic"


@pytest.mark.parametrize("bodies", ["none", "full"])
async def test_an_agent_at_home_can_follow_the_next_page_of_a_team_search(
    control_plane_url: str, mint_test_token: Callable[..., str], bodies: str
) -> None:
    at, writer = _identity(mint_test_token, "harbour")
    team = at["namespace"]
    reader = mint_test_token(
        org=at["org"], namespaces=["pilot", team], roles=["viewer"], subject="pilot@loom.test"
    )
    records = {
        "schedule": "The harbour pilot rota changes on Friday at the start of the late shift.",
        "cover": "Ask the port office about cover on the harbour pilot rota during storms.",
        "training": "Join the harbour pilot rota after completing the navigation course.",
        "noon": "The midday launch carries a copy of the current harbour pilot rota.",
    }
    async with _client(control_plane_url, writer) as c:
        for key, text in records.items():
            fields = dict(
                agent="port", memory_key=key, memory_type="semantic", value=text, classify=False
            )
            assert (await _call(c, "memory.set", {**at, **fields}))["status"] == "active"
    async with _client(control_plane_url, reader) as c:
        args = dict(
            sections=["memory"], query=ROTA_QUERY, namespaces=[team], top_k=1, bodies=bodies
        )

        async def ranked() -> dict[str, Any] | None:
            answer = await term_leg_joined(partial(_mcp, c, "coding", args))
            return answer if answer["memory"].get("cut") else None

        first = (await eventually(ranked, description="a ranked team page"))["memory"]
        assert len(first["results"]) == 1
        follow = first["cut"]["next"]
        assert follow["tool"] == "loom_search" and follow["arguments"]["namespaces"] == [team]
        second = await _mcp(c, "coding", follow["arguments"])
        for page in (first, second["memory"]):
            (hit,) = page["results"]
            assert bool(hit.get("content_excerpt")) == (bodies == "full")
        keys = {hit["memory_key"] for hit in second["memory"]["results"]}
        assert keys and keys <= records.keys() and first["results"][0]["memory_key"] not in keys


@pytest.mark.parametrize("transport", ["http", "coding"])
@pytest.mark.parametrize("bodies", ["none", "full"])
@pytest.mark.parametrize("history_order", ["direct", "key", "recent", "earliest", "split"])
async def test_the_next_page_keeps_the_decision_its_first_result_replaced(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    transport: str,
    bodies: str,
    history_order: str,
) -> None:
    """Only the current decision has the requested key or mentions the alert.
    Its predecessor can fall below the precision floor on a page of its own."""
    at, writer = _identity(mint_test_token, "decision-pages")
    reader = mint_test_token(
        org=at["org"], namespaces=[at["namespace"]], subject="team@loom.test", roles=["viewer"]
    )
    query = "AccountSweep"
    chain = history_order not in ("direct", "key")
    async with _client(control_plane_url, writer) as c:

        async def record(scenario: str, outcome: str, **fields: Any) -> str:
            body = {
                **at,
                "agent": "writer",
                "category": "storage",
                "scenario": scenario,
                "outcome": outcome,
                "reasoning": "It fits.",
                **fields,
            }
            return str((await _call(c, "decision.record", body))["memory_key"])

        # Swap the similarity of the two old decisions. A match on
        # “account” can rank the oldest above its immediate successor.
        remote = ("An older database choice", "Brambledock")
        closer = ("Choose the account ledger", "Use the accounting store.")
        split = history_order == "split"
        oldest, previous = (
            (closer, remote) if history_order == "earliest" or split else (remote, closer)
        )
        earliest = await record(*oldest)
        prior = (
            await record("Choose a ledger", "Use the store.", supersedes=[earliest])
            if split
            else earliest
        )
        old = await record(*previous, supersedes=[prior]) if chain else earliest
        new = await record(query, "Use AccountSweep to store ledger entries.", supersedes=[old])
        if history_order == "key":
            query = new

    async with _client(control_plane_url, reader) as c:
        args = dict(query=query, sections=["memory"], bodies=bodies)

        async def search(fields: dict[str, Any]) -> dict[str, Any]:
            answer = (
                await _call(c, "search.query", {**at, **fields})
                if transport == "http"
                else await _mcp(c, transport, fields)
            )
            return dict(answer["memory"])

        expected = [new, old, earliest] if chain else [new, old]
        if split:
            expected.insert(2, prior)

        async def history() -> dict[str, Any] | None:
            result = await search({**args, "top_k": len(expected), "include_superseded": True})
            return result if len(result["results"]) == len(expected) else None

        together = await eventually(history, description="the current and superseded decisions")
        assert together["results"][0]["memory_key"] == new
        assert {h["memory_key"] for h in together["results"]} == set(expected)
        if history_order in ("direct", "key", "recent"):
            assert [h["memory_key"] for h in together["results"]] == expected
        current = await search({**args, "top_k": 3})
        assert [h["memory_key"] for h in current["results"]] == [new]
        for size in range(1, len(expected)):
            page = await search({**args, "top_k": size, "include_superseded": True})
            hits = list(page["results"])
            for _ in range(len(expected) - 1):
                if not page.get("cut"):
                    break
                follow = page["cut"]["next"]["arguments"]
                assert follow["include_superseded"] is True and follow["top_k"] == size
                page = await search(follow)
                hits.extend(page["results"])
            assert not page.get("cut")
            seen = [h["memory_key"] for h in hits]
            assert len(hits) == len(expected) and seen[0] == new, (size, seen, expected)
            by_key = {h["memory_key"]: h for h in hits}
            assert by_key.keys() == set(expected)
            if history_order in ("direct", "key", "recent"):
                assert list(by_key) == expected
            for hit in hits:
                assert bool(hit.get("content_excerpt")) == (bodies == "full")
            for active, prior_key in zip(expected[:-1], expected[1:], strict=True):
                prior = by_key[prior_key]
                assert prior["status"] == "superseded" and prior["superseded_by"] == active
                assert not prior.get("below_threshold")


async def test_a_teammate_can_find_an_approved_runbook_by_its_exact_symptom(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    at, author = _identity(mint_test_token, "runbook")
    roles = {"org": at["org"], "namespaces": [at["namespace"]]}
    reviewer = mint_test_token(
        **roles, subject="reviewer@loom.test", roles=["admin"], is_service_account=False
    )
    reader = mint_test_token(**roles, subject="reader@loom.test", roles=["viewer"])
    key = "intake/howto/find-volume"
    alert = "TraceIntakeDrift"
    symptom = "spike in inbound logs"
    text = (
        f"When {alert} fires on the collector with a {symptom}, compare the last "
        "twenty minutes by table. If the change is isolated to one table, check "
        "the source retries before changing the retention policy. See the intake guide."
    )
    async with _client(control_plane_url, author) as c:
        write = dict(
            agent="operator",
            memory_key=key,
            memory_type="semantic",
            value=text,
            proposed=True,
            classify=False,
        )
        saved = await _call(c, "memory.set", {**at, **write})
        assert saved["status"] == "proposed"
    request = {"sections": ["memory"], "bodies": "none", "top_k": 1}
    async with _client(control_plane_url, reader) as c:
        answer = await _mcp(c, "coding", {**request, "query": symptom})
        assert not answer["memory"]["results"]
    async with _client(control_plane_url, author) as c:
        other = {
            **write,
            "proposed": False,
            "memory_key": "latency/alerts",
            "value": "TraceIntakeDrifter is a separate alarm. Check the local response latency.",
        }
        assert (await _call(c, "memory.set", {**at, **other}))["status"] == "active"
    async with _client(control_plane_url, reviewer) as c:
        approve = dict(
            memory_keys=[key], decision="accept", approved_sha256={key: saved["content_sha256"]}
        )
        assert (await _call(c, "memory.proposal_decide", {**at, **approve}))["decided"] == 1
    async with _client(control_plane_url, reader) as c:
        for query in (alert, symptom, f"{alert} {symptom}"):
            req = {**request, "query": query}
            await _hit(partial(_mcp, c, "coding", req), key)
            read = partial(_call, c, "search.query", {**at, **req, "reviewed_only": True})
            _, hit = await _hit(read, key)
            assert hit["verified"] is True


async def test_an_unset_bodies_serves_the_write_time_clip_memory_search_serves(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when search.query with no `bodies`, over HTTP or over MCP, serves a memory hit
    another way than memory.search with none at `top_k` 50: as the excerpt, or whole."""
    at, token = _identity(mint_test_token, "bodies-unset")
    asked = {"query": ROTA_QUERY, "search_mode": "lexical"}
    async with _client(control_plane_url, token) as c:
        await _rota(c, at, 3_000)
        alone = partial(_call, c, "memory.search", {**at, "agent": "a", **asked, "top_k": 50})
        _, searched = await _hit(alone, "rota")
        clip = searched["content_excerpt"]
        assert len(clip) == EXCERPT_LIMIT and clip.endswith(" (#rota)"), clip
        sections = {**asked, "sections": ["memory"]}
        reads = [
            partial(_call, c, "search.query", {**at, **sections}),
            *(partial(_mcp, c, toolset, sections) for toolset in TOOLSETS),
        ]
        for read in reads:
            _, served = await _hit(read, "rota")
            assert served["content_excerpt"] == clip


async def test_memory_search_sends_the_ranking_terms_only_under_explain(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a memory.search hit at `top_k` 10 carries `explanation` or
    `score_components` with `explain` unset or false, or lacks them under `explain: true`."""
    at, token = _identity(mint_test_token, "bodies-explain")
    search = {**at, "agent": "a", "query": ROTA_QUERY, "search_mode": "lexical", "top_k": 10}
    async with _client(control_plane_url, token) as c:
        await _rota(c, at, 400)
        for sent, kept in (({}, False), ({"explain": False}, False), ({"explain": True}, True)):
            _, hit = await _hit(partial(_call, c, "memory.search", {**search, **sent}), "rota")
            assert _TERMS & hit.keys() == (_TERMS if kept else set()), sent


async def test_a_definition_the_body_budget_cuts_names_search_query_with_a_larger_budget(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A definition of about 5,000 tokens, past the default body budget of 4,000: fails when
    `bodies: "unit"` does not cut it to its clip naming search.query with a larger
    `body_budget_tokens`, over HTTP or over MCP, or when a budget of 8,000, sent over MCP
    where no listing names it, does not serve it whole."""
    at, token = _identity(mint_test_token, "bodies-larger")
    body = _text(_TIDE, 20_000)
    unit = {"query": TERM_QUERY, "sections": ["memory"], "bodies": "unit"}
    async with _client(control_plane_url, token) as c:
        await _definition(c, at, body)
        for asked in (unit, {**unit, "body_budget_tokens": 8_000}):
            reads = [
                partial(_call, c, "search.query", {**at, **asked}),
                *(partial(_mcp, c, toolset, asked) for toolset in TOOLSETS),
            ]
            for read in reads:
                answer, hit = await _hit(read, DEFINITION)
                assert "body_budget_tokens" not in answer.get("ignored_args", [])
                if "body_budget_tokens" in asked:
                    assert body in hit["content_excerpt"] and not hit.get("body_truncated")
                else:
                    assert hit["body_truncated"] is True and body not in hit["content_excerpt"]
                    assert hit["next"] == SEARCH_QUERY_LARGER_BUDGET_NEXT


async def test_a_definition_past_the_mcp_reply_is_named_no_larger_budget_there(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A definition of about 15,000 tokens. With no reply budget, HTTP names the larger
    budget that serves it whole, and a budget of 32,000 serves it whole. Over MCP the reply
    holds 10,000 tokens of body: fails when the cut names a larger budget there, or when
    the definition a budget of 32,000 serves is not clipped by the transport, naming no
    larger budget."""
    at, token = _identity(mint_test_token, "bodies-ceiling")
    body = _text(_TIDE, 60_000)
    unit = {"query": TERM_QUERY, "sections": ["memory"], "bodies": "unit"}
    largest = {**unit, "body_budget_tokens": 32_000}
    async with _client(control_plane_url, token) as c:
        await _definition(c, at, body)
        _, named = await _hit(partial(_call, c, "search.query", {**at, **unit}), DEFINITION)
        assert named["body_truncated"] is True and named["next"] == SEARCH_QUERY_LARGER_BUDGET_NEXT
        whole_answer, whole = await _hit(
            partial(_call, c, "search.query", {**at, **largest}), DEFINITION
        )
        assert body in whole["content_excerpt"] and whole["body_truncated"] is False
        assert "cut" not in whole_answer
        for toolset in TOOLSETS:
            _, unnamed = await _hit(partial(_mcp, c, toolset, unit), DEFINITION)
            assert unnamed["body_truncated"] is True and not unnamed.get("next"), toolset
            answer, clipped = await _hit(partial(_mcp, c, toolset, largest), DEFINITION)
            assert answer["cut"]["reason"] == "transport_ceiling", toolset
            assert clipped["content_excerpt"].endswith(CLIP_MARKER), toolset
            assert not clipped.get("body_truncated") and not clipped.get("next"), toolset


async def test_the_settings_hold_no_excerpt_bodies_k(control_plane_url: str) -> None:
    """Fails when the running build still lists the removed setting beside the excerpt
    length it kept."""
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=30) as c:
        listed = await c.post("/v1/admin/settings.list", json={"prefix": "memory_search_excerpt"})
    assert listed.status_code == 200, listed.text[:300]
    assert [row["name"] for row in listed.json()["settings"]] == ["memory_search_excerpt_chars"]
