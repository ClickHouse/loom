"""The dispute mark on a `memory.search` hit through the server: a served definition
that another definition of its name disagrees with reads `unresolved` and carries the
other claim, whose revision the read's receipt names, as does the receipt of a context
pack that lists the hit's guidance and of a `memory.ask` that serves the hit; a search
that serves no definition carries no mark;
a second claim written after a search is in the next search's mark; a mark statement
past its deadline is ended by ClickHouse; and at the ceiling of a namespace's
definitions, fifty searches at once each read the dispute or `unknown`, never `none`,
with statements inside the bytes the read measured and no read of the names."""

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
PLAIN_QUERY = "when does the on-call shift start"

# The ceiling test: as many definitions as one locate compares, each of this size, and
# this many searches a round, a round for each number of them that run at once.
BODY_CHARS = 4096
SEARCHES = 50
AT_ONCE = (1, 2, 5, SEARCHES)
# The names read takes every definition's value for its names, about 2.1 MiB here; the
# rest of the bound is neighbouring rows in the granules.
NAMES_BYTES = 3 * 1024 * 1024
# The located heads are key columns and each one's redaction mark, about 38 KiB here;
# the same bound holds the allowed-pair read.
HEADS_BYTES = 512 * 1024
# The head read fetches the rows of the definitions that share a name by their
# (memory_id, version), and ClickHouse reads the whole granule that holds a row:
# loom.memory keeps 128 rows a granule, so once the namespace's parts are merged that is
# 128 definitions of this size, and their other columns, for each granule the shared
# rows sit in. Two such granules bound it; one granule read 455 to 550 KiB here.
HEAD_ROWS_BYTES = 2 * 128 * (BODY_CHARS + 1024)
STAGES = ("located", "names", "heads", "exceptions")
# The names are read once by each server process, before its first mark.
NAMES_READS = 8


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


async def _disputed(
    admin: Any, thirty: dict[str, Any] = THIRTY, ninety: dict[str, Any] = NINETY
) -> dict[str, Any]:
    """The governed definition of `Active user` and a second definition of the name that
    says another thing: the second, as `memory.get` serves it."""
    plain = await _define(admin, PLAIN_KEY, thirty)
    promote = {"agent": "-", "memory_key": PLAIN_KEY, "approved_sha256": plain["content_sha256"]}
    await _call(admin, "memory.promote", **promote)
    return await _define(admin, FINANCE_KEY, ninety)


def _filled(value: dict[str, Any], seed: str) -> dict[str, Any]:
    """`value` with its body filled to `BODY_CHARS` with words of `seed`."""
    words = " ".join(f"{seed}{n}" for n in range(BODY_CHARS // len(seed)))
    return {**value, "body": f"{value['body']} {words}"[:BODY_CHARS]}


def _mark_statements(ch_client: Any, tag: str) -> list[tuple[str, str, int, int]]:
    """The statements of the searches tagged `tag` that are a dispute mark's, each as
    its stage, how it ended, the bytes it read and its milliseconds. The located heads,
    the names read and the allowed-pair read are told by their text and table; the head
    read is the other statement a search runs under the mark's deadline."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT multiIf(position(query, 'written_aliases') > 0, 'names',"
        " position(query, 'SELECT memory_key, memory_id, version') > 0, 'located',"
        " has(tables, 'loom.conflict_allowlist'), 'exceptions', 'heads') AS stage,"
        " toString(type), read_bytes, query_duration_ms FROM system.query_log"
        " WHERE event_time > now() - INTERVAL 30 MINUTE AND type != 'QueryStart'"
        " AND position(log_comment, {tag:String}) > 0"
        " AND (position(query, 'written_aliases') > 0"
        " OR position(query, 'SELECT memory_key, memory_id, version') > 0"
        " OR has(tables, 'loom.conflict_allowlist')"
        " OR toFloat64OrZero(Settings['max_execution_time']) BETWEEN 0.000001 AND 0.2)"
        " ORDER BY stage, query_duration_ms",
        parameters={"tag": tag},
    ).result_rows
    return [(str(stage), str(kind), int(read), int(ms)) for stage, kind, read, ms in rows]


def _at(values: list[float], share: float) -> float:
    """The value at `share` of `values` in order: 0.95 is the p95."""
    return sorted(values)[min(len(values) - 1, int(share * len(values)))] if values else 0.0


def _marks(outs: list[dict[str, Any]], finance: dict[str, Any]) -> list[str]:
    """What the governed hit of each search that served it reads. Fails when one reads
    `none`, when one that reads `unknown` is not named in `degraded`, or when one that
    reads `unresolved` does not carry `finance`, the other claim."""
    marks = []
    for out in outs:
        for hit in [h for h in out["results"] if h.get("governed")][:1]:
            guidance = hit.get("use_guidance") or {}
            mark = guidance.get("dispute", "unknown")
            marks.append(mark)
            assert mark in ("unresolved", "unknown"), guidance
            if mark == "unknown":
                named = [d for d in out.get("degraded") or [] if "dispute_mark_unread" in d]
                assert named, out.get("degraded")
                continue
            detail = guidance["definition_dispute"]
            (other,) = detail["others"]
            assert (other["memory_key"], other["version"], other["content_sha256"]) == (
                FINANCE_KEY,
                finance["version"],
                finance["content_sha256"],
            )
            # The other body is 4 KB: it is served cut, and the object says so.
            assert other["body"] == _filled(NINETY, "ninety")["body"][:600]
            assert detail["incomplete"] is True
    return marks


def _measured(label: str, took: list[float], marks: list[str], ran: list[Any]) -> str:
    """One line of what a round of searches measured, for the run's output."""
    stages = []
    for stage in STAGES:
        ms = [float(t) for s, kind, _, t in ran if s == stage and kind == "QueryFinish"]
        stages.append(f"{stage} n={len(ms)} p95 {_at(ms, 0.95):.0f} ms p99 {_at(ms, 0.99):.0f} ms")
    return (
        f"{label}: {len(marks)} of {len(took)} searches served the definition,"
        f" {marks.count('unknown')} marks unknown;"
        f" search p95 {_at(took, 0.95):.2f} s p99 {_at(took, 0.99):.2f} s; " + "; ".join(stages)
    )


async def _other_receipts(
    ch_client: Any, org: str, ns: str, rid: str, key: str = FINANCE_KEY
) -> list[tuple[Any, ...]]:
    """The receipts request `rid` wrote for the other claim `key`, once it wrote one."""

    async def receipts() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT version, content_sha256 FROM loom.read_receipts"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND request_id = {rid:String} AND item_key = {key:String}",
                parameters={"org": org, "ns": ns, "rid": rid, "key": key},
            ).result_rows
        )

    return await eventually(receipts, description="the receipt names the other claim")


def _agents(control_plane_url: str, mint_test_token: Any, label: str) -> tuple[Any, Any, str, str]:
    from loom import Agent

    org, ns = unique_org(label), f"mark-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    agent = {"org": org, "namespace": ns, "api_key": tok}
    return (
        Agent(agent="lead", base_url=control_plane_url, **agent),
        Agent(agent="bot", base_url=control_plane_url, **agent),
        org,
        ns,
    )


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

        noted = await _other_receipts(ch_client, org, ns, rid)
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


async def test_a_pack_notes_the_other_claim_of_a_mark_it_lists_as_served(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`context.pack` prints the governed definition and the second one and lists the
    guidance of both. The second's mark holds the text of the row the governed one was
    promoted from, which no line of the pack prints. Fails when the pack lists no such
    mark, or when its receipts miss that row at the version the mark names."""
    lead, reader, org, ns = _agents(control_plane_url, mint_test_token, "dispute-pack")
    async with lead as admin, reader as bot:
        await _disputed(admin)
        await _marked(bot)
        plain = await _call(admin, "memory.get", agent="-", memory_key=PLAIN_KEY)

        async def packed() -> str | None:
            rid = f"pack-{uuid.uuid4().hex[:12]}"
            out = await _call(bot, "context.pack", request_id=rid, query=QUERY)
            marks = [
                line["use_guidance"].get("definition_dispute") or {}
                for line in out.get("use_guidance") or []
            ]
            others = [o for mark in marks for o in mark.get("others") or []]
            listed = [(o["memory_key"], o["version"], o["body"]) for o in others]
            return rid if (PLAIN_KEY, plain["version"], THIRTY["body"]) in listed else None

        rid = await eventually(packed, description="the pack lists the mark")
        noted = await _other_receipts(ch_client, org, ns, rid, PLAIN_KEY)
        assert (plain["version"], plain["content_sha256"]) in [(int(v), str(h)) for v, h in noted]


async def test_an_ask_notes_the_other_claim_as_served(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`memory.ask` marks the definitions of its pool itself. Fails when the governed
    definition an ask serves with no model call reads anything but `unresolved`, when it
    does not carry the other claim as `memory.get` serves it, or when the receipt of
    the ask misses that claim at the version the mark names."""
    lead, reader, org, ns = _agents(control_plane_url, mint_test_token, "dispute-ask")
    async with lead as admin, reader as bot:
        finance = await _disputed(admin)
        await _marked(bot)

        async def asked() -> tuple[str, dict[str, Any], dict[str, Any]] | None:
            rid = f"ask-{uuid.uuid4().hex[:12]}"
            ask = {"query": QUERY, "top_k": 5, "allow_synthesis": False}
            out = await _call(bot, "memory.ask", request_id=rid, **ask)
            hits = [h for h in out["results"] if h.get("governed")]
            guidance = (hits[0].get("use_guidance") or {}) if hits else {}
            return (rid, out, hits[0]) if guidance.get("dispute") == "unresolved" else None

        rid, out, hit = await eventually(asked, description="the ask's hit reads unresolved")
        assert out["source"] == "retrieval_only" and PLAIN_KEY in out["memory_keys"]
        assert hit["memory_key"] == PLAIN_KEY
        detail = hit["use_guidance"]["definition_dispute"]
        assert (detail["state"], detail["names"]) == ("suspected", ["active user"])
        (other,) = detail["others"]
        assert (other["memory_key"], other["version"], other["content_sha256"], other["body"]) == (
            FINANCE_KEY,
            finance["version"],
            finance["content_sha256"],
            NINETY["body"],
        )
        noted = await _other_receipts(ch_client, org, ns, rid)
        assert finance["version"] in [int(v) for v, _ in noted]

        # An answer the model writes serves the same hits, and no step of it is degraded
        # by the mark.
        out = await _call(bot, "memory.ask", query=QUERY, top_k=5)
        governed = [h for h in out["results"] if h.get("governed")]
        assert out["source"] == "synthesized" and governed
        others = governed[0]["use_guidance"]["definition_dispute"]["others"]
        assert [o["memory_key"] for o in others] == [FINANCE_KEY]
        assert not [d for d in out.get("degraded") or [] if "dispute_mark" in str(d)]


async def test_a_second_claim_written_after_a_search_is_in_the_next_searchs_mark(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A search's mark keeps the names of the namespace's definitions while its heads do
    not change. A promoted definition is searched until its mark reads `none`, a second
    definition of its name is written, and the search is repeated. Fails when a search
    after the second write reads `none` (the names kept by the first answered it), or
    when none reads `unresolved` with the second claim at the revision written."""
    lead, reader, _, _ = _agents(control_plane_url, mint_test_token, "dispute-reuse")
    async with lead as admin, reader as bot:
        plain = await _define(admin, PLAIN_KEY, THIRTY)
        approved = {"memory_key": PLAIN_KEY, "approved_sha256": plain["content_sha256"]}
        await _call(admin, "memory.promote", agent="-", **approved)
        seen: list[str] = []

        async def marked(want: str) -> dict[str, Any] | None:
            guidance = (await _governed_hit(bot) or {}).get("use_guidance") or {}
            seen.append(guidance.get("dispute", ""))
            return guidance if seen[-1] == want else None

        await eventually(lambda: marked("none"), description="the lone definition reads none")
        finance = await _define(admin, FINANCE_KEY, NINETY)
        seen.clear()
        guidance = await eventually(
            lambda: marked("unresolved"), description="the mark carries the second claim"
        )
        assert "none" not in seen, seen
        (other,) = guidance["definition_dispute"]["others"]
        assert (other["memory_key"], other["version"], other["content_sha256"]) == (
            FINANCE_KEY,
            finance["version"],
            finance["content_sha256"],
        )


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

    monkeypatch.setattr(disputes, "definition_heads", slow)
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


@pytest.mark.slow
async def test_fifty_searches_at_the_definitions_ceiling_read_the_dispute_or_unknown(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A namespace at the ceiling of the definitions one locate compares, each of 4 KB,
    and fifty searches of the governed definition another disagrees with, one at a time,
    then two and five at once, then all at once. Fails when a mark reads `none`, when
    one that reads `unknown` is not named in `degraded`, when one that reads
    `unresolved` does not carry the other claim, when a mark statement reads more than
    it measured at this size, when the searches read the definitions' names more often
    than once a server process, or when a search that serves no definition runs a mark
    statement. With `-s` the run prints how many marks read `unknown` and the time of
    each stage."""
    from server.settings import settings

    lead, reader, _, _ = _agents(control_plane_url, mint_test_token, "dispute-ceiling")
    async with lead as admin, reader as bot:
        others = settings.memory_shared_definitions_max - 2
        for start in range(0, others, 100):
            entries = [
                {
                    "memory_key": f"definition/metric-{n:03d}",
                    "memory_type": "definition",
                    "value": _filled({"term": f"Metric {n:03d}", "body": "Counted"}, f"m{n}w"),
                }
                for n in range(start, min(start + 100, others))
            ]
            out = await _call(admin, "memory.bulk_set", agent="-", entries=entries)
            assert len(out["written"]) == len(entries), "every definition was written"
        finance = await _disputed(admin, _filled(THIRTY, "thirty"), _filled(NINETY, "ninety"))
        await bot.memory.set("on_call", "The on-call shift starts on Monday")
        await _marked(bot)

        tag = f"ceiling-{uuid.uuid4().hex[:8]}"

        async def searches(
            round_name: str, query: str, at_once: int
        ) -> tuple[list[float], list[dict[str, Any]]]:
            gate = asyncio.Semaphore(at_once)

            async def one(n: int) -> tuple[float, dict[str, Any]]:
                async with gate:
                    started = time.monotonic()
                    rid = f"{tag}-{round_name}-{n}"
                    out = await _call(bot, "memory.search", request_id=rid, query=query, top_k=5)
                    return time.monotonic() - started, out

            done = await asyncio.gather(*(one(n) for n in range(SEARCHES)))
            return [took for took, _ in done], [out for _, out in done]

        rounds = {n: await searches(f"at{n}", QUERY, n) for n in AT_ONCE}
        plain_took, plain = await searches("plain", PLAIN_QUERY, SEARCHES)

        served = names_reads = 0
        for n, (took, outs) in rounds.items():
            label = "one at a time" if n == 1 else f"{n} at once"
            marks = _marks(outs, finance)
            served += len(marks)
            ran = _mark_statements(ch_client, f"{tag}-at{n}-")
            print("\n" + _measured(label, took, marks, ran))
            for stage, kind, read, _ in ran:
                bound = {"names": NAMES_BYTES, "heads": HEAD_ROWS_BYTES}.get(stage, HEADS_BYTES)
                assert read <= bound, (label, stage, kind, read)
            names_reads += sum(1 for stage, *_ in ran if stage == "names")
        assert served, "a search served the governed definition"
        # No definition changed since the first mark: the heads are located at every
        # mark and the names are the ones each process kept.
        assert names_reads <= NAMES_READS, names_reads

        # A search that serves no definition reads no mark: no locate and no pair read.
        for out in plain:
            assert not [h for h in out["results"] if h["memory_key"].startswith("definition/")]
        ran = [s for s, *_ in _mark_statements(ch_client, f"{tag}-plain-") if s != "heads"]
        assert ran == []
        print(
            "fifty at once, no definition served:"
            f" search p95 {_at(plain_took, 0.95):.2f} s p99 {_at(plain_took, 0.99):.2f} s"
        )
