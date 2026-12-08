"""The dispute mark on a `memory.search` hit through the server: a served definition
that another definition of its name disagrees with reads `unresolved` and carries the
other claim, whose revision the read's receipt names; a search that serves no definition
carries no mark; and a mark statement past its deadline is ended by ClickHouse."""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "body": "Signed in during the last 90 days."}
PLAIN_KEY, FINANCE_KEY = "definition/active-user", "definition/active-user-finance"
QUERY = "how many active user accounts do we have"


async def _call(caller: Any, op: str, *, request_id: str = "", **body: Any) -> dict[str, Any]:
    payload = {"org": caller.org, "namespace": caller.namespace, "agent": caller.agent, **body}
    result = await caller.transport.post_with_meta(
        f"/v1/{op}", payload, request_id=request_id or None
    )
    return result.data


async def _define(admin: Any, key: str, value: dict[str, Any]) -> dict[str, Any]:
    """A definition saved for the whole namespace; the row `memory.get` serves."""
    row = {"agent": "-", "memory_key": key}
    await _call(admin, "memory.set", **row, value=value, memory_type="definition")
    return await _call(admin, "memory.get", **row)


async def _governed_hit(bot: Any, request_id: str = "") -> dict[str, Any] | None:
    """The governed definition a search of `QUERY` by `bot` serves, when it serves one."""
    out = await _call(bot, "memory.search", request_id=request_id, query=QUERY, top_k=5)
    hits = [h for h in out["results"] if h.get("governed")]
    return hits[0] if hits else None


async def _marked(bot: Any) -> tuple[str, dict[str, Any]]:
    """A search whose governed hit reads `unresolved`: its request id and the hit."""

    async def marked() -> tuple[str, dict[str, Any]] | None:
        rid = f"mark-{uuid.uuid4().hex[:12]}"
        hit = await _governed_hit(bot, rid)
        guidance = (hit or {}).get("use_guidance") or {}
        return (rid, hit) if hit and guidance.get("dispute") == "unresolved" else None

    return await eventually(marked, description="the governed hit reads unresolved")


async def _disputed(admin: Any) -> dict[str, Any]:
    """The governed definition of `Active user` and a second definition of the name that
    says another thing: the second, as `memory.get` serves it."""
    plain = await _define(admin, PLAIN_KEY, THIRTY)
    promote = {"agent": "-", "memory_key": PLAIN_KEY, "approved_sha256": plain["content_sha256"]}
    await _call(admin, "memory.promote", **promote)
    return await _define(admin, FINANCE_KEY, NINETY)


def _agents(control_plane_url: str, mint_test_token: Any, label: str) -> tuple[Any, Any, str, str]:
    from loom import Agent

    org, ns = unique_org(label), f"mark-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    agent = {"org": org, "namespace": ns, "base_url": control_plane_url, "api_key": tok}
    return Agent(agent="lead", **agent), Agent(agent="bot", **agent), org, ns


async def test_search_marks_a_disputed_definition_and_notes_the_other_claim_as_served(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the governed hit reads anything but `unresolved`, when the other claim
    is missing a field or differs from the row `memory.get` serves, when the receipt of
    the search misses the other claim, or when a hit that is no definition is marked."""
    lead, reader, org, ns = _agents(control_plane_url, mint_test_token, "dispute-mark")
    async with lead as admin, reader as bot:
        finance = await _disputed(admin)
        await bot.memory.set("on_call", "The on-call shift starts on Monday")
        rid, hit = await _marked(bot)
        assert hit["memory_key"] == PLAIN_KEY and THIRTY["body"] in hit["content_excerpt"]
        detail = hit["use_guidance"]["definition_dispute"]
        assert (detail["state"], detail["names"], detail["incomplete"]) == (
            "suspected",
            ["active user"],
            False,
        )
        (other,) = detail["others"]
        assert other == {
            "memory_key": FINANCE_KEY,
            "memory_id": finance["memory_id"],
            "version": finance["version"],
            "content_sha256": finance["content_sha256"],
            "actor": other["actor"],
            "term": NINETY["term"],
            "applies_to": {},
            "body": NINETY["body"],
        }
        assert other["actor"], "the other claim names its writer"

        async def receipts() -> list[tuple[Any, ...]]:
            return list(
                ch_client.query(
                    "SELECT version, content_sha256 FROM loom.read_receipts"
                    " WHERE org = {org:String} AND namespace = {ns:String}"
                    " AND request_id = {rid:String} AND item_key = {key:String}",
                    parameters={"org": org, "ns": ns, "rid": rid, "key": FINANCE_KEY},
                ).result_rows
            )

        noted = await eventually(receipts, description="the receipt names the other claim")
        stored = ch_client.query(
            "SELECT version, toString(content_sha256) FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND agent = '-'"
            " AND memory_key = {key:String} AND tombstoned_at IS NULL",
            parameters={"org": org, "ns": ns, "key": FINANCE_KEY},
        ).result_rows
        assert [(int(v), str(h)) for v, h in noted] == [(int(v), str(h)) for v, h in stored]
        assert [int(v) for v, _ in noted] == [finance["version"]]

        # A hit that is no definition carries its guidance and no dispute object.
        out = await _call(bot, "memory.search", query="when does the on-call shift start")
        own = [h for h in out["results"] if h["memory_key"] == "on_call"]
        assert own and "definition_dispute" not in (own[0].get("use_guidance") or {})


async def test_under_the_postgres_authority_a_trailing_claim_is_served_at_its_head_or_incomplete(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Five edits of the other definition, each followed at once by a search. Under the
    Postgres authority the mark finds the definitions in ClickHouse, which trails the
    heads it then reads; the same holds wherever the rows live. Fails when a mark lists
    the other claim at an earlier revision than its head and does not say it is
    incomplete, or when the last edit never reaches a mark."""
    lead, reader, _, _ = _agents(control_plane_url, mint_test_token, "dispute-trail")
    async with lead as admin, reader as bot:
        await _disputed(admin)
        await _marked(bot)
        edited: dict[str, Any] = {}
        for days in range(91, 96):
            body = f"Signed in during the last {days} days."
            edited = await _define(admin, FINANCE_KEY, {**NINETY, "body": body})
            hit = await _governed_hit(bot)
            guidance = (hit or {}).get("use_guidance") or {}
            detail = guidance.get("definition_dispute")
            if not detail:
                # No object: the mark is not known, never "nobody disagrees".
                assert guidance.get("dispute") != "none", (days, guidance)
                continue
            others = {o["memory_key"]: o for o in detail["others"]}
            assert detail["incomplete"] or FINANCE_KEY in others, (days, detail)
            if FINANCE_KEY in others and not detail["incomplete"]:
                other = others[FINANCE_KEY]
                assert (other["version"], other["content_sha256"], other["body"]) == (
                    edited["version"],
                    edited["content_sha256"],
                    body,
                ), days

        async def at_head() -> dict[str, Any] | None:
            _, hit = await _marked(bot)
            (other,) = hit["use_guidance"]["definition_dispute"]["others"]
            return other if other["version"] == edited["version"] else None

        other = await eventually(at_head, description="the mark serves the last edit")
        assert other["content_sha256"] == edited["content_sha256"]


async def test_a_mark_statement_past_the_deadline_ends_with_a_timeout(
    monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    """The mark's first statement is replaced by one that sleeps thirty seconds. Fails
    when the read outlasts its half-second deadline, or when ClickHouse did not end the
    statement at it and ran it on."""
    from server.core.ch import get_client
    from server.memory.app import definition_disputes as disputes

    ch = get_client()
    await ch.connect()
    tag = f"mark-deadline-{uuid.uuid4().hex}"

    async def slow(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return await ch.query_all(
            f"SELECT count() AS n, '{tag}' AS tag FROM numbers(30)"
            " WHERE sleepEachRow(1) = 0 SETTINGS max_block_size = 1"
        )

    monkeypatch.setattr(disputes, "definition_claims", slow)
    started = time.monotonic()
    failure: Exception | None = None
    try:
        await asyncio.wait_for(
            disputes.disputes_holding("it-none", "none", {PLAIN_KEY}, timeout_s=0.5), 10
        )
    except Exception as e:  # noqa: BLE001 — the client's own error, or the deadline's
        failure = e
    finally:
        await ch.disconnect()
    assert failure is not None, "the slowed read raised"
    assert time.monotonic() - started < 5, "the read ended near its deadline"

    def ended() -> list[tuple[Any, ...]]:
        ch_client.command("SYSTEM FLUSH LOGS query_log")
        return list(
            ch_client.query(
                "SELECT type, exception_code, query_duration_ms FROM system.query_log"
                " WHERE event_time > now() - INTERVAL 10 MINUTE AND type != 'QueryStart'"
                " AND position(query, {tag:String}) > 0"
                " AND position(query, 'system.query_log') = 0",
                parameters={"tag": tag},
            ).result_rows
        )

    async def logged() -> list[tuple[Any, ...]]:
        return ended()

    [(kind, code, duration_ms)] = await eventually(logged, description="the statement ended")
    # 159 is TIMEOUT_EXCEEDED: the server stopped the work at `max_execution_time`.
    assert (str(kind), int(code)) == ("ExceptionWhileProcessing", 159)
    assert int(duration_ms) < 5000
    running = ch_client.query(
        "SELECT count() FROM system.processes WHERE position(query, {tag:String}) > 0"
        " AND position(query, 'system.processes') = 0",
        parameters={"tag": tag},
    ).result_rows
    assert running == [(0,)]
