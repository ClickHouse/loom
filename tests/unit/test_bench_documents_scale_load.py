"""bench/documents_scale_load.py: the mix and its blocks, the not-built probe, the
transport's outcomes, the spend cap, tokens per answer, the replica restart step and the
verdicts. No server, no store, no spend: requests go to an `httpx.MockTransport`."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import json
import random
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench import documents_scale_arms as arms
from bench import documents_scale_load as dsl
from bench import documents_scale_per_item as dpi
from bench.scale_load import LoopResult


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Ledger:
    """A ClickHouse client whose event ledger answers `rows` and whose spend is `usd`, or
    whose spend read raises `usd` when it is an exception."""

    def __init__(
        self, rows: list[tuple[Any, ...]] | None = None, usd: float | Exception = 0.0
    ) -> None:
        self.rows = rows or []
        self.usd = usd
        self.asked: list[dict[str, Any]] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        self.asked.append(parameters or {})
        if "upstream_cost_usd" in sql:
            if isinstance(self.usd, Exception):
                raise self.usd
            return _Result([(self.usd,)])
        return _Result(self.rows)


def _run(ch: Any = None) -> dsl.LoadRun:
    docs = ds.Run("http://bench", {}, ch or _Ledger(), ds.SIZES["fifth"], 1.0, random.Random(0), {})
    headers = {k: {"Authorization": f"Bearer {k}"} for k in dsl.TOKEN_KEYS}
    return dsl.LoadRun(docs, headers, [{"question": "What do the documents say?"}])


def _rpc(result: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


# A request as the transport saw it: its op, its bearer header and its body.
Sent = tuple[str, str, dict[str, Any]]


def _transport(answer: Any, seen: list[Sent] | None = None) -> httpx.MockTransport:
    """Each request's answer is `answer(op, body)`: `op` is the wire op, or `mcp:<tool>`
    and `mcp:initialize` for `POST /mcp`. `seen` collects every wire op's request."""

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/mcp":
            if body["method"] == "initialize":
                return httpx.Response(200, json={}, headers={"mcp-session-id": "s1"})
            params = body["params"]
            return answer(f"mcp:{params['name']}", params["arguments"])
        op = request.url.path.removeprefix("/v1/")
        if seen is not None:
            seen.append((op, request.headers["authorization"], body))
        return answer(op, body)

    return httpx.MockTransport(handle)


def _plan(seconds: float = 0.4, rate: float = 30.0, **kw: Any) -> dsl.Plan:
    parts = tuple(dsl.segments(seconds, [], 0.0, rate, rate))
    return dsl.Plan(**{"parts": parts, "entries": dsl.MIX, "peak_rate": 0.0,
                       "backfill_docs_per_s": 0.0, "spend_cap_usd": 150.0,
                       "max_in_flight": 64, **kw})  # fmt: skip


def _drive(
    run: dsl.LoadRun, plan: dsl.Plan, answer: Any, seen: list[Sent] | None = None
) -> dsl.Driven:
    async def go() -> dsl.Driven:
        async with dsl.Consumers(run, plan.max_in_flight, _transport(answer, seen)) as consumers:
            await consumers.open_sessions(plan.entries)
            return await dsl.drive(run, plan, consumers, random.Random(1))

    return asyncio.run(go())


# What `loom_search` over MCP answers the `mcp_user` token: a search of its home, the
# mirror, with a hit.
_SEARCHED = {"namespace_defaulted": dsl.MIRROR_NS, "knowledge": {"results": [{"chunk_idx": 0}]}}


def _ok(op: str, body: dict[str, Any]) -> httpx.Response:
    if op.startswith("mcp:"):
        held = _SEARCHED if op == "mcp:loom_search" else {}
        return _rpc({"isError": False, "structuredContent": held})
    return httpx.Response(200, json={"run_id": "run-1"} if op == "assistant.ask" else {})


def _kept() -> tuple[dict[str, Any], Any]:
    kept: dict[str, Any] = {}

    def keep(path: str, value: Any) -> None:
        kept[path] = value

    return kept, keep


# --- the mix ------------------------------------------------------------------------------


def test_the_mix_holds_its_shares() -> None:
    by_group = Counter[str]()
    for e in dsl.MIX:
        by_group[e.group] += round(e.share * 100)
    assert sum(by_group.values()) == 100
    assert dict(by_group) == {
        "search": 60,
        "fetch": 15,
        "catalogue": 10,
        "insights": 5,
        "assistant": 5,
        "live": 5,
    }
    share = {e.name: round(e.share * 100) for e in dsl.MIX}
    assert share["search.source"] + share["search.date"] == 30  # half the searches filtered
    assert share["search.literal"] == 12  # a fifth literal


def test_every_block_of_a_hundred_arrivals_holds_each_share_exactly() -> None:
    picked = dsl.slots(dsl.MIX, 1000, random.Random(7))
    for start in range(0, 1000, dsl.BLOCK):
        counts = Counter(picked[start : start + dsl.BLOCK])
        assert counts == {i: round(e.share * 100) for i, e in enumerate(dsl.MIX)}
    assert picked != dsl.slots(dsl.MIX, 1000, random.Random(8))
    with pytest.raises(ValueError):
        dsl.slots(dsl.MIX[:-1], 10, random.Random(0))


def test_every_consumer_class_has_a_token(tmp_path: Path) -> None:
    assert set(dsl.CONSUMERS) | {"admin"} == set(dsl.TOKEN_KEYS)
    assert {e.consumer for e in dsl.MIX} <= set(dsl.CONSUMERS)
    assert set(dsl.CLASS_NAMESPACES) == set(dsl.CONSUMERS)
    # The `mcp_user` token reads the mirror, its home, and `a`, where its link reads go.
    assert dsl.CLASS_NAMESPACES["mcp_user"] == (dsl.MIRROR_NS, ds.NS_A)
    assert dsl.MIX_BY_NAME["links.depth1"].body(_run(), random.Random(0))["namespace"] == ds.NS_A
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({k: f"t-{k}" for k in dsl.TOKEN_KEYS if k != "peak"}))
    with pytest.raises(dsl.SetupRefused, match="no token for peak"):
        dsl.read_tokens(path)


def test_the_harness_neither_raises_limits_nor_retries() -> None:
    tree = ast.parse(Path(dsl.__file__).read_text())
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "allow_rate" not in names
    assert "bench._http" not in modules and "_http" not in names


def test_bursts_cut_the_sustained_schedule_and_may_not_overlap() -> None:
    parts = dsl.segments(1800, [600, 1200], 60, 3.0, 10.0)
    assert [(p.name, p.start, p.seconds) for p in parts] == [
        ("sustained", 0.0, 600),
        ("burst 1", 600, 60),
        ("sustained", 660, 540),
        ("burst 2", 1200, 60),
        ("sustained", 1260, 540),
    ]
    assert parts[0].rate == pytest.approx(5.0) and parts[1].rate == pytest.approx(10 / 0.6)
    with pytest.raises(dsl.SetupRefused):
        dsl.segments(1800, [600, 630], 60, 3.0, 10.0)
    with pytest.raises(dsl.SetupRefused):
        dsl.segments(1800, [1780], 60, 3.0, 10.0)


def test_a_schedule_too_short_for_a_bar_to_pass_names_the_length_that_is_enough() -> None:
    # 8,400 sustained arrivals: 84 for each 1% entry, under a p95's 110, and 420 answers,
    # under a p99's 563.
    why = dsl.short_schedule(dsl.segments(1800, [600, 1200], 60, 3.0, 10.0), 3.0)
    assert "8,400 arrivals" in why and why.endswith("run --sustain-s 2400 or longer")
    assert "links.walk3 p95, facet.aggregate p95, assistant.ask p99" in why
    assert dsl.short_schedule(dsl.segments(2400, [600, 1200], 60, 3.0, 10.0), 3.0) == ""
    # The default is enough at the default rates, and a lower rate needs longer.
    args = dsl.parser().parse_args(["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "1"])
    parts = dsl.segments(args.sustain_s, args.bursts, args.burst_s, 3.0, args.burst_rate)
    assert dsl.short_schedule(parts, args.search_rate) == ""
    assert dsl.short_schedule(parts, 2.0).endswith("run --sustain-s 3540 or longer")


def test_a_limits_file_names_the_org_or_a_bench_role(tmp_path: Path) -> None:
    path = tmp_path / "limits.json"
    rows = [
        {"scope": "org", "op_class": "search", "capacity": 40, "rate": 20},
        {"scope": "namespace:mirror", "op_class": "search", "capacity": 10, "rate": 5},
    ]
    path.write_text(json.dumps(rows))
    read = dsl.read_limits(path)
    assert [r.key() for r in read] == [{"org": ds.ORG}, {"namespace": dsl.MIRROR_NS}]
    path.write_text(json.dumps([{**rows[1], "scope": "namespace:other"}]))
    with pytest.raises(dsl.SetupRefused):
        dsl.read_limits(path)


# --- the transport and the probe ----------------------------------------------------------


def test_a_refusal_counts_under_the_tier_that_refused_it() -> None:
    def refuse(op: str, body: dict[str, Any]) -> httpx.Response:
        if op.startswith("mcp:"):
            held = {"code": "RATE_LIMITED", "retry_after_s": 3, "tier": "org"}
            return _rpc({"isError": True, "structuredContent": held})
        return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED", "tier": "org"}})

    driven = _drive(_run(), _plan(), refuse)
    assert driven.calls and {c.outcome for c in driven.calls} == {"429:org"}
    row = dsl.refusals_row(driven.calls)
    assert row["verdict"] == "fail"
    assert set(row["by_tier"]["org"]) == {c.consumer for c in driven.calls}


def test_the_peak_searches_and_the_backfill_run_beside_the_mix_under_their_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == ds.BULK_ADD:
            return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED", "tier": "org"}})
        return _ok(op, body)

    seen: list[Sent] = []
    rate = 20.0  # calls a second of each side stream: 8 in the plan's 0.4 s
    plan = _plan(peak_rate=rate, backfill_docs_per_s=rate * dsl.BACKFILL_BATCH)
    driven = _drive(_run(), plan, answer, seen)
    peak = [c for c in driven.calls if c.entry == "peak"]
    wrote = [c for c in driven.calls if c.entry == "backfill"]
    assert peak and {(c.consumer, c.outcome) for c in peak} == {("peak", "ok")}
    assert wrote and {(c.consumer, c.outcome) for c in wrote} == {("sync", "429:org")}
    searched = [(auth, body) for op, auth, body in seen if body.get("namespace") == dsl.NS_PEAK]
    assert len(searched) == len(peak) and {auth for auth, _b in searched} == {"Bearer peak"}
    batches = [(auth, body) for op, auth, body in seen if op == ds.BULK_ADD]
    assert len(batches) == len(wrote) and {auth for auth, _b in batches} == {"Bearer sync"}
    assert {len(body["entries"]) for _a, body in batches} == {dsl.BACKFILL_BATCH}

    shown = {r["segment"]: r for r in dsl.rate_row(plan.parts, driven.loops)["segments"]}
    for side, calls in (("peak", peak), ("backfill", wrote)):
        assert shown[side]["scheduled_rate"] == pytest.approx(rate)
        assert driven.loops[side].started == len(calls)
    # The back-fill's 429s count toward the refusals row with the mix's.
    assert dsl.refusals_row(driven.calls)["by_tier"] == {"org": {"sync": len(wrote)}}
    kept, keep = _kept()
    # The refusals are judged here; whether this machine kept a 0.4 s schedule is not.
    monkeypatch.setattr(dsl, "rate_shortfall", lambda r: "")
    dsl.judge(plan, driven, {}, {}, 0, keep)
    assert kept["streams.peak"]["calls"] == len(peak)
    assert kept["streams.backfill"]["outcomes"] == {"429:org": len(wrote)}
    assert kept["rows.refusals"]["verdict"] == "fail"


def test_an_mcp_answer_reads_its_tool_error_or_its_result() -> None:
    held = {"isError": True, "structuredContent": {"code": "UNKNOWN_OP", "tool": "loom_x"}}
    assert dsl.mcp_outcome(_rpc(held))[0] == "tool:UNKNOWN_OP"
    assert dsl.mcp_outcome(_rpc({"structuredContent": {"graph": [1]}})) == ("ok", {"graph": [1]})


def test_a_429_is_named_alike_over_mcp_and_http() -> None:
    def frame(data: dict[str, Any]) -> httpx.Response:
        error = {"code": -32000, "message": "m", "data": data}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": error})

    for detail, named in (
        ({"code": "RATE_LIMITED", "tier": "namespace"}, "429:namespace"),
        ({"code": "RATE_LIMITED"}, "429:RATE_LIMITED"),
        ({"code": "SERVER_BUSY"}, "429:SERVER_BUSY"),
    ):
        assert dsl.mcp_outcome(frame({**detail, "status": 429}))[0] == named
        held = {"isError": True, "structuredContent": {**detail, "status": 429}}
        assert dsl.mcp_outcome(_rpc(held))[0] == named
        assert dsl.mcp_outcome(httpx.Response(429, json={"detail": detail}))[0] == named
        assert dsl.call_outcome(httpx.Response(429, json={"detail": detail})) == named


def test_the_mirror_is_listed_before_the_probe_searches_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import documents_scale_remedy as remedy

    wrote: list[Any] = []

    async def listed(server: str, mirror: str, readers: list[Any]) -> None:
        wrote.append(("listing", server, mirror, [r.name for r in readers]))

    monkeypatch.setattr(remedy, "served_store", lambda base_url, env: "")
    monkeypatch.setattr(dsl.cf, "random_corpus", lambda *args: "spec")
    monkeypatch.setattr(dsl.cf, "stage", lambda ch, spec: None)
    monkeypatch.setattr(remedy, "install_mirror", lambda ch, kind, rows, spec: "mirror")
    monkeypatch.setattr(remedy, "write_principals", lambda ch, m, readers: wrote.append(m))
    monkeypatch.setattr(remedy, "refresh_listing", listed)
    monkeypatch.setattr(remedy, "with_server_client", lambda write: asyncio.run(write("server")))
    run = _run()
    mirror, reader = dsl.mirror_reader(run, 10)
    assert (mirror, reader.name) == ("mirror", dsl.MIRROR_READER)
    assert run.corpus == "spec", "the arms read the corpus the mirror holds"
    # Written before it returns, so before `Listing`'s thread and the probe start.
    assert wrote == ["mirror", ("listing", "server", "mirror", [dsl.MIRROR_READER])]


def test_an_entry_the_build_lacks_is_not_built_and_withholds_the_run() -> None:
    def answer(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == "live.query":
            return httpx.Response(404, json={"detail": {"code": "UNKNOWN_OP"}})
        if op == "mcp:loom_fetch":
            return _rpc({"isError": False, "structuredContent": {"ignored_args": ["links"]}})
        if op == "knowledge.query":
            errors = [{"loc": ["datasets", 0, "kind"], "msg": "Extra inputs are not permitted"}]
            detail = {"code": "VALIDATION_FAILED", "errors": errors}
            return httpx.Response(422, json={"detail": detail})
        if op == "search.query" and body["namespace"] == dsl.NS_FACETS:
            return httpx.Response(200, json={"facet_counts": []})
        if op == "knowledge.get" and "links" in body:
            return httpx.Response(200, json={"graph": {"nodes": [1]}})
        return _ok(op, body)

    run = _run()
    unbuilt = _probe(answer)
    assert unbuilt == {
        "live.query": "the build has no live.query",
        "links.depth1": "the build ignores links",
        "facet.aggregate": "the build refuses kind",
        "facet.counts": "the answer holds no facet_counts",
    }
    built = tuple(e for e in dsl.MIX if e.name not in unbuilt)
    # A cap above the plan's 167 arrivals: a loop running late skips no send.
    driven = _drive(run, _plan(rate=250.0, entries=built, max_in_flight=1000), _ok)
    assert {c.entry for c in driven.calls} == {e.name for e in built}

    plan = _plan(seconds=10.0, rate=6.0, entries=built)
    on_time = _on_schedule(100, 10.0)
    calls = [c for e in built for c in _calls(e.name, [10.0] * 200)]
    kept, keep = _kept()
    verdict = dsl.judge(plan, dsl.Driven(calls, {"main": on_time}), unbuilt, {"r": 900}, 0, keep)
    assert verdict == "withheld"
    assert kept["verdict"]["reasons"] == [f"not built: {', '.join(sorted(unbuilt))}"]
    assert kept["entries.live.query"]["reason"] == "the build has no live.query"
    assert kept["entries.links.walk3"]["verdict"] == "pass"
    assert kept["rows.links"]["verdict"] == "withheld"
    assert kept["rows.refusals"]["verdict"] == "pass"
    assert kept["rows.rate"]["verdict"] == "pass"
    assert [k.removeprefix("rows.") for k in kept if k.startswith("rows.")] == list(dsl.RUN_ROWS)


def _probe(answer: Any, entries: tuple[dsl.MixEntry, ...] = dsl.MIX) -> dict[str, str]:
    run = _run()

    async def go() -> dict[str, str]:
        async with dsl.Consumers(run, 4, _transport(answer)) as consumers:
            await consumers.open_sessions(entries)
            return await dsl.probe(run, consumers, entries)

    return asyncio.run(go())


def test_a_probe_refused_for_its_token_refuses_the_setup_naming_the_class() -> None:
    def unreadable(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == "mcp:loom_fetch":
            held = {"error": "not readable", "code": "NAMESPACE_NOT_ACCESSIBLE", "namespace": "a"}
            return _rpc({"isError": True, "structuredContent": held})
        return _ok(op, body)

    with pytest.raises(dsl.SetupRefused, match="mcp_user token is refused links.depth1"):
        _probe(unreadable)

    def forbidden(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == "knowledge.catalog":
            return httpx.Response(403, json={"detail": {"code": "AUTH_INSUFFICIENT"}})
        return _ok(op, body)

    with pytest.raises(dsl.SetupRefused, match="answer_app token is refused catalog: 403"):
        _probe(forbidden)


def test_the_permissioned_search_reads_the_mirror_as_its_home() -> None:
    entry = dsl.MIX_BY_NAME["search.permissioned"]
    body = entry.body(_run(), random.Random(0))
    assert "namespace" not in body and body["min_similarity"] == 0.0

    def elsewhere(op: str, body: dict[str, Any]) -> httpx.Response:
        held = {**_SEARCHED, "namespace_defaulted": ds.NS_A}
        return _rpc({"isError": False, "structuredContent": held})

    with pytest.raises(dsl.SetupRefused, match="searches a, not m-grouped"):
        _probe(elsewhere, (entry,))

    def nothing(op: str, body: dict[str, Any]) -> httpx.Response:
        held = {"namespace_defaulted": dsl.MIRROR_NS, "knowledge": {"results": []}}
        return _rpc({"isError": False, "structuredContent": held})

    assert _probe(nothing, (entry,)) == {
        "search.permissioned": "the answer holds no knowledge.results"
    }
    assert _probe(_ok, (entry,)) == {}


def test_a_probe_sends_a_limit_of_one() -> None:
    seen: list[dict[str, Any]] = []

    def answer(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == "knowledge.list":
            seen.append(body)
        return _ok(op, body)

    run = _run()

    async def go() -> None:
        async with dsl.Consumers(run, 4, _transport(answer)) as consumers:
            await consumers.open_sessions(dsl.MIX)
            await dsl.probe(run, consumers, [dsl.MIX_BY_NAME["list"]])

    asyncio.run(go())
    assert seen == [{"org": ds.ORG, "namespace": ds.NS_A, "limit": 1}]


# --- the spend cap and the answers --------------------------------------------------------


def test_the_spend_cap_stops_every_send_not_yet_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dsl, "SPEND_POLL_S", 0.05)
    run = _run(_Ledger(usd=151.0))
    plan = _plan(seconds=3.0, rate=60.0)
    driven = _drive(run, plan, _ok)
    main = driven.loops["main"]
    assert driven.spend_cap_at == 151.0
    assert main.skipped > main.started  # the rest of the schedule never started
    assert len([c for c in driven.calls if c.entry in dsl.MIX_BY_NAME]) == main.started
    kept, keep = _kept()
    assert dsl.judge(plan, driven, {}, {}, 0, keep) == "withheld"
    assert kept["rows.core"]["reason"].startswith("spend cap reached at $151.00")
    assert kept["entries.search.plain"]["verdict"] == "withheld"


def test_a_spend_that_cannot_be_read_stops_the_run_and_withholds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dsl, "SPEND_POLL_S", 0.05)
    run = _run(_Ledger(usd=ConnectionError("too many simultaneous queries")))
    plan = _plan(seconds=3.0, rate=60.0)
    driven = _drive(run, plan, _ok)
    main = driven.loops["main"]
    unread = "spend unreadable: ConnectionError: too many simultaneous queries"
    assert driven.spend_unread == unread and driven.spend_cap_at is None
    assert main.skipped > main.started  # no send started once the spend went unread
    kept, keep = _kept()
    assert dsl.judge(plan, driven, {}, {}, 0, keep) == "withheld"
    assert kept["verdict"]["reasons"][0] == unread
    assert kept["entries.search.plain"]["reason"].startswith(unread)


def test_tokens_per_answer_come_from_the_ledger_and_a_bound_refusal_fails() -> None:
    ch = _Ledger(rows=[("r1", 1000, 0), ("r2", 3000, 0), ("r3", 2000, 1)])
    tokens, logged = dsl.answer_tokens(ch, ["r1", "r2", "r3"])
    assert tokens == {"r1": 1000, "r2": 3000, "r3": 2000} and logged == 1
    assert ch.asked[-1]["runs"] == ["r1", "r2", "r3"]
    asked = [
        dsl.Call("assistant.ask", "answer_app", "sustained", "ok", 9.0, f"r{i}") for i in (1, 2, 3)
    ]
    row = dsl.answers_row(asked, tokens, logged, built=True)
    assert (row["tokens_p50"], row["tokens_p95"], row["tokens_p99"]) == (2000, 3000, 3000)
    assert row["verdict"] == "fail"
    refused = httpx.Response(
        422, json={"detail": {"code": "VALIDATION_FAILED", "reason": "TOKEN_BUDGET"}}
    )
    assert dsl.bound_refusal(refused)
    bound = dsl.Call(
        "assistant.ask", "answer_app", "sustained", "422:VALIDATION_FAILED", 5.0, bound=True
    )
    assert dsl.answers_row([*asked, bound], tokens, 0, built=True)["verdict"] == "fail"
    assert dsl.answers_row(asked, tokens, 0, built=True)["verdict"] == "pass"
    assert dsl.answers_row([], {}, 0, built=False)["verdict"] == "withheld"


def test_a_replayed_answer_keeps_its_run_id() -> None:
    plan = _plan(rate=250.0, entries=(dsl.MIX_BY_NAME["assistant.ask"],))  # 167 arrivals
    driven = _drive(_run(), plan, _ok)
    assert driven.calls and {c.run_id for c in driven.calls} == {"run-1"}


# --- verdicts -----------------------------------------------------------------------------


def _calls(
    entry: str, ms: list[float], outcome: str = "ok", segment: str = "sustained"
) -> list[dsl.Call]:
    return [dsl.Call(entry, "bot", segment, outcome, m) for m in ms]


def test_an_entry_is_judged_on_its_sustained_answers_and_its_errors() -> None:
    entry = dsl.MIX_BY_NAME["search.plain"]  # p95 1,500 and p99 3,000
    fast = _calls(entry.name, [100.0] * 600)
    assert dsl.judge_entry(entry, fast).verdict == "pass"
    # 300 answers bound the p95 but not the p99, whose bar stays unresolved.
    assert dsl.judge_entry(entry, fast[:300]).verdict == "unresolved"
    slow_burst = fast + _calls(entry.name, [9000.0] * 100, segment="burst 1")
    assert dsl.judge_entry(entry, slow_burst).verdict == "pass"  # bursts carry no bar
    slow = _calls(entry.name, [2000.0] * 300)
    assert dsl.judge_entry(entry, slow).verdict == "fail"
    failing = fast + _calls(entry.name, [0.0] * 8, outcome="503:OVERLOADED")
    report = dsl.judge_entry(entry, failing)
    assert (report.verdict, report.reason) == ("fail", "errors 1.3%")
    refused = fast + _calls(entry.name, [0.0] * 30, outcome="429:org")
    assert dsl.judge_entry(entry, refused).verdict == "pass"  # the refusals row judges 429s
    assert dsl.judge_entry(entry, []).verdict == "withheld"


def _on_schedule(n: int, span_s: float, skip_every: int = 0) -> LoopResult:
    """A loop of `n` arrivals over `span_s`, each started when due, but every
    `skip_every`-th."""
    due = tuple(span_s * i / n for i in range(n))
    started = tuple(None if skip_every and i % skip_every == 0 else t for i, t in enumerate(due))
    sent = sum(t is not None for t in started)
    return LoopResult(n, sent, n - sent, span_s, due[-1], 1.0, due, started)


def test_a_segment_short_of_its_schedule_withholds_every_row() -> None:
    plan = _plan(seconds=10.0, rate=6.0)
    loop = _on_schedule(100, 10.0, skip_every=5)  # a fifth not started
    driven = dsl.Driven(calls=_calls("search.plain", [10.0] * 80), loops={"main": loop})
    kept, keep = _kept()
    assert dsl.judge(plan, driven, {}, {}, 0, keep) == "withheld"
    segment = kept["rows.rate"]["segments"][0]
    assert (segment["segment"], segment["start"], segment["seconds"]) == ("sustained", 0.0, 10.0)
    assert segment["shortfall"].startswith("achieved 8.00/s is more than 5% below")
    rows = [row for path, row in kept.items() if path.startswith(("entries.", "rows."))]
    assert len(rows) == len(dsl.MIX) + len(dsl.RUN_ROWS)
    reason = f"sustained 0-10 s: {segment['shortfall']}"
    assert {(r["verdict"], r["reason"]) for r in rows} == {("withheld", reason)}


def test_the_rate_row_tells_the_sustained_pieces_apart() -> None:
    parts = dsl.segments(30, [10], 5, 3.0, 6.0)
    loop = _on_schedule(int(30 * 5), 30.0)
    shown = dsl.rate_row(parts, {"main": loop})["segments"]
    assert [(r["segment"], r["start"], r["seconds"]) for r in shown] == [
        ("sustained", 0.0, 10.0),
        ("burst 1", 10.0, 5.0),
        ("sustained", 15.0, 15.0),
    ]


def test_a_schedule_cut_short_is_judged_over_the_part_it_ran() -> None:
    plan = _plan(seconds=10.0, rate=10.0)
    full = _on_schedule(100, 10.0)
    started = tuple(t if t < 4.0 else None for t in full.due)  # stopped at 4 s
    loop = dataclasses.replace(full, started=40, skipped=60, started_at=started)
    driven = dsl.Driven(calls=_calls("search.plain", [10.0] * 40), loops={"main": loop})
    assert dsl.rate_row(plan.parts, driven.loops)["verdict"] == "withheld"
    assert dsl.cut_short(plan, driven, 12.0) is plan  # it ended before
    cut = dsl.cut_short(plan, driven, 4.0)
    assert [(s.start, s.seconds) for s in cut.parts] == [(0.0, 4.0)]
    assert driven.loops["main"].scheduled == 40
    row = dsl.rate_row(cut.parts, driven.loops)
    assert row["verdict"] == "pass" and row["segments"][0]["skipped"] == 0


def test_a_stop_set_beside_the_schedule_starts_no_send_after_it() -> None:
    run = _run()
    plan = _plan(seconds=3.0, rate=60.0)

    async def go() -> dsl.Driven:
        stop = asyncio.Event()
        async with dsl.Consumers(run, plan.max_in_flight, _transport(_ok)) as consumers:
            await consumers.open_sessions(plan.entries)
            asyncio.get_running_loop().call_later(0.3, stop.set)
            return await dsl.drive(run, plan, consumers, random.Random(1), stop)

    driven = asyncio.run(go())
    main = driven.loops["main"]
    assert driven.ended - driven.started < 2.0 and driven.spend_cap_at is None
    assert main.skipped > main.started  # the rest of the schedule never started


def test_a_questions_file_that_is_not_jsonl_refuses_the_setup(tmp_path: Path) -> None:
    path = tmp_path / "q.jsonl"
    path.write_text('{"question": "What is due?"}\n{"question": \n')
    with pytest.raises(dsl.SetupRefused, match=r"q.jsonl:2 is not JSON"):
        dsl.read_questions(path, random.Random(0))
    with pytest.raises(dsl.SetupRefused, match="is not a questions file"):
        dsl.read_questions(tmp_path / "missing.jsonl", random.Random(0))
    path.write_text('{"question": "What is due?", "history": []}\n\n')
    assert dsl.read_questions(path, random.Random(0)) == [
        {"question": "What is due?", "history": []}
    ]


def test_a_schedule_too_short_refuses_the_setup_before_the_server_is_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ds, "free_server", pytest.fail)
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps({k: f"t-{k}" for k in dsl.TOKEN_KEYS}))
    argv = ["--size", "fifth", "--tokens", str(tokens), "--spend-cap-usd", "1"]
    argv += ["--sustain-s", "1800", "--base-url", "http://bench"]
    assert dsl.main([*argv, "--env", str(tmp_path / "none.env")]) == 2
    assert "run --sustain-s 2400 or longer" in capsys.readouterr().err


def test_a_server_with_auth_off_withholds_every_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ds, "free_server", lambda base_url: {"build": "b"})
    monkeypatch.setattr(ds, "auth_on", lambda base_url: False)
    monkeypatch.setattr(dsl, "ch_client", pytest.fail)  # withheld before the store is read
    tokens, out = tmp_path / "tokens.json", tmp_path / "out.json"
    tokens.write_text(json.dumps({k: f"t-{k}" for k in dsl.TOKEN_KEYS}))
    argv = ["--size", "fifth", "--tokens", str(tokens), "--spend-cap-usd", "1"]
    argv += ["--base-url", "http://bench", "--env", str(tmp_path / "none.env")]
    code = dsl.main([*argv, "--out", str(out)])
    assert code == 3
    report = json.loads(out.read_text())
    assert list(report["rows"]) == list(dsl.RUN_ROWS)
    rows = [*report["entries"].values(), *report["rows"].values()]
    assert {(r["verdict"], r["reason"]) for r in rows} == {("withheld", dsl.AUTH_OFF)}
    assert report["verdict"] == {"verdict": "withheld", "reasons": [dsl.AUTH_OFF]}


# --- the restart step ---------------------------------------------------------------------


def test_a_restart_step_needs_its_replica_and_its_window_inside_the_schedule() -> None:
    args = dsl.parser().parse_args(["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "1"])
    assert dsl.restart_step(args) is None
    args.restart_command = "restart {replica}"
    with pytest.raises(dsl.SetupRefused, match="needs --restart-replica"):
        dsl.restart_step(args)
    args.restart_replica = "ch-2"
    assert dsl.restart_step(args) == dsl.Restart("restart {replica}", "ch-2", 1500.0)
    args.restart_at = args.sustain_s - dsl.RESTART_WINDOW_S + 1
    with pytest.raises(dsl.SetupRefused, match="needs 600 s of --sustain-s 2400 after it"):
        dsl.restart_step(args)


def test_the_restart_runs_once_under_the_load_and_its_searches_are_read_for_cold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The command runs at its time with the replica in place of `{replica}`; the searches
    of its window record whether their answer named a namespace `cold`, and the others
    are not read for it."""
    monkeypatch.setattr(dsl, "RESTART_WINDOW_S", 0.2)
    ran = tmp_path / "ran"

    def answer(op: str, body: dict[str, Any]) -> httpx.Response:
        if op == "search.query":
            skipped = [{"namespace": "a", "reason": "cold"}]
            return httpx.Response(200, json={"knowledge": {"vector_index_skipped": skipped}})
        return _ok(op, body)

    restart = dsl.Restart(f"printf %s {{replica}} >> {ran}", "ch 2", 0.1)
    plan = _plan(seconds=0.4, rate=60.0, restart=restart)
    driven = _drive(_run(), plan, answer)

    assert ran.read_text() == "ch 2" and driven.restart_exit == 0
    searched = [c for c in driven.calls if c.entry in ("search.plain", "search.source")]
    assert searched and {c.cold for c in searched if restart.window(c.due)} == {True}
    assert {c.cold for c in searched if not restart.window(c.due)} == {False}


def _searches(due: list[float], ms: float = 100.0, cold: bool = False) -> list[dsl.Call]:
    return [dsl.Call("search.plain", "bot", "sustained", "ok", ms, due=d, cold=cold) for d in due]


def test_the_restart_row_judges_the_searches_of_its_window() -> None:
    restart = dsl.Restart("restart {replica}", "ch-2", 100.0)
    inside = [100.0 + i * 0.5 for i in range(600)]
    calls = [
        *_searches(inside[:150], cold=True),
        *_searches(inside[150:]),
        # Searches before the restart and past its window, and a fetch inside it.
        *_searches([50.0, 800.0], ms=9000.0),
        dsl.Call("fetch.one", "bot", "sustained", "ok", 9000.0, due=200.0),
    ]
    row = dsl.restart_row(restart, dsl.Driven(calls=calls, restart_exit=0, restart_s=41.0))
    assert row["verdict"] == "pass"
    assert (row["calls"], row["ok"], row["p95_ms"], row["cold_share"]) == (600, 600, 100.0, 0.25)
    assert (row["replica"], row["at_s"], row["command_s"]) == ("ch-2", 100.0, 41.0)
    slow = dsl.Driven(calls=_searches(inside, ms=2000.0), restart_exit=0)
    assert dsl.restart_row(restart, slow)["verdict"] == "fail"
    failed = dsl.restart_row(restart, dsl.Driven(calls=calls, restart_exit=1))
    assert (failed["verdict"], failed["reason"]) == ("withheld", "the restart command exited 1")
    unrun = dsl.restart_row(restart, dsl.Driven(calls=calls))
    assert (unrun["verdict"], unrun["reason"]) == ("withheld", "the run stopped before the restart")
    stopped = dsl.restart_row(
        restart, dsl.Driven(calls=calls, restart_s=600.0, restart_stopped=True)
    )
    assert (stopped["verdict"], stopped["reason"], stopped["command_s"]) == (
        "withheld",
        "the restart command ran past 600 s and was stopped",
        600.0,
    )


async def test_a_restart_command_that_never_exits_is_stopped_at_the_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A command that outlives the restart window is stopped, the processes it started
    with it, so the run ends and writes its report."""
    monkeypatch.setattr(dsl, "RESTART_WINDOW_S", 0.2)
    late = tmp_path / "late"
    driven = dsl.Driven()
    # A child of the shell that would write once the window is over.
    restart = dsl.Restart(f"(sleep 0.6; echo late > {late}) & wait", "ch-2", 0.0)

    await asyncio.wait_for(dsl.restart_replica(restart, driven, asyncio.Event()), 10)

    assert driven.restart_stopped and driven.restart_exit is None
    assert 0.2 <= driven.restart_s < 10
    await asyncio.sleep(0.8)
    assert not late.exists()


def test_the_restart_row_counts_toward_the_run_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dsl, "rate_shortfall", lambda r: "")
    plan = _plan(seconds=10.0, rate=6.0)
    driven = dsl.Driven(calls=_searches([1.0]), loops={"main": _on_schedule(100, 10.0)})
    kept, keep = _kept()
    dsl.judge(plan, driven, {}, {}, 0, keep)
    assert "rows.restart" not in kept
    restarted = dataclasses.replace(plan, restart=dsl.Restart("x", "ch-2", 0.0))
    kept, keep = _kept()
    assert dsl.judge(restarted, driven, {}, {}, 0, keep) == "withheld"
    assert kept["rows.restart"]["reason"] == "the run stopped before the restart"


async def test_the_mix_runs_a_legs_stream_beside_it_and_reports_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def measure(
        run: Any, plan: Any, mirrored: Any, keep: Any, extra: Any, *, ends_with_extra: bool
    ) -> str:
        assert not ends_with_extra  # a leg's stream is sized to the schedule
        keep("rows.core", {"verdict": "pass"})
        await extra()
        keep("verdict", {"verdict": "pass", "reasons": []})
        return "pass"

    async def stream() -> int:
        seen.append("stream")
        return 7

    monkeypatch.setattr(dsl, "_measure", measure)
    report, got = await dsl.run_mix(_run(), None, "", stream)  # type: ignore[arg-type]
    assert got == 7 and seen == ["stream"]
    assert report == {
        "rows": {"core": {"verdict": "pass"}},
        "verdict": {"verdict": "pass", "reasons": []},
    }


def test_the_median_in_flight_counts_the_main_schedule_each_second() -> None:
    """A call is in flight from its due time for as long as it took; the peak searches
    and the backfill beside the mix are not the mix's."""
    calls = [
        dsl.Call("search.plain", "bot", "sustained", "ok", 2500.0, due=0.5),
        dsl.Call("search.plain", "bot", "sustained", "ok", 1000.0, due=0.5),
        dsl.Call("fetch.one", "bot", "sustained", "ok", 500.0, due=2.5),
        *(dsl.Call("search.plain", "bot", "peak", "ok", 9000.0, due=0.1) for _ in range(5)),
        dsl.Call("backfill", "bot", "backfill", "ok", 9000.0, due=0.1),
    ]
    # In flight at 0 s: none; at 1 s: two; at 2 s: one; at 3 s: none.
    assert dsl.in_flight_median(calls, 4.0) == 0
    assert dsl.in_flight_median(calls[:3], 3.0) == 1
    assert dsl.in_flight_median([], 3.0) == 0


# --- the arms -----------------------------------------------------------------------------


def _argv(*extra: str) -> list[str]:
    return ["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "150", *extra]


def test_arms_parse_as_a_comma_list_beside_the_identity_providers_address() -> None:
    args = dsl.parser().parse_args(_argv("--arms", "recheck, observed"))
    assert args.arms == ["recheck", "observed"]
    plain = dsl.parser().parse_args(_argv())
    assert plain.arms == [] and not plain.dry_run
    assert (plain.idp_host, plain.idp_port) == (arms.IDP_HOST, arms.IDP_PORT)
    assert set(dsl.ARMS) == {"observed", "recheck", "admission", "per-item"}
    assert dsl.ARMS["per-item"] is dpi.ARM
    assert (plain.per_item_rows, plain.per_item_baseline) == (dpi.DEFAULT_ROWS, None)


@pytest.mark.parametrize("named", ["per-item", "recheck,per-item"])
def test_the_per_item_arm_is_refused_under_the_postgres_authority_before_any_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "authority", lambda: "postgres")
    monkeypatch.setattr(ds, "free_server", pytest.fail)
    monkeypatch.setattr(dsl, "harness_env", pytest.fail)
    assert dsl.main(_argv("--arms", named, "--dry-run")) == 2
    assert dsl.main(_argv("--arms", named)) == 2
    assert dpi.AUTHORITY_REFUSAL in capsys.readouterr().err
    monkeypatch.setattr(pg, "authority", lambda: "clickhouse")
    assert dsl.main(_argv("--arms", "per-item", "--dry-run")) == 0
    assert "4. arm per-item: 1.1 h under the mix\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        (["--arms", "nope"], "no such arm: nope"),
        (["--arms", "observed"], "--upstream-cert must name a readable file"),
        (
            ["--arms", "admission"],
            "--upstream-cert must name a readable file for the arms admission",
        ),
        (
            ["--arms", "recheck", "--upstream-cert", "{cert}"],
            "--upstream-key must name a readable file",
        ),
        (
            ["--arms", "recheck", "--upstream-cert", "{cert}", "--upstream-key", "{gone}"],
            "--upstream-key",
        ),
        (
            ["--arms", "observed", "--upstream-cert", "{cert}", "--upstream-key", "{cert}"]
            + ["--upstream-bind", "0.0.0.0"],
            "--upstream-bind for the arms observed: '0.0.0.0' is not host:port",
        ),
    ],
)
def test_an_unknown_arm_an_unreadable_upstream_file_or_a_bind_of_no_port_refuses_at_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    said: str,
) -> None:
    monkeypatch.setattr(ds, "free_server", pytest.fail)
    monkeypatch.setattr(dsl, "harness_env", pytest.fail)
    cert = tmp_path / "cert.pem"
    cert.write_text("c")
    argv = [x.format(cert=cert, gone=tmp_path / "gone.pem") for x in extra]
    assert dsl.main(_argv(*argv)) == 2
    assert said in capsys.readouterr().err


def test_the_dry_run_prints_the_order_the_checks_and_each_arms_wall_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ds, "free_server", pytest.fail)
    monkeypatch.setattr(dsl, "harness_env", pytest.fail)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("c")
    key.write_text("k")
    files = ["--upstream-cert", str(cert), "--upstream-key", str(key)]
    cap = ["--observed-presenters", "10000"]
    requested = "recheck,observed,admission"
    assert dsl.main(_argv("--arms", requested, *files, *cap, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "the identity provider on 127.0.0.1:7787" in out
    # The deployment's rate model of the default workload, read in this process.
    [shared] = [line for line in out.splitlines() if "the upstream on" in line]
    assert shared.startswith("   observed: the upstream on 0.0.0.0:443")
    assert shared.endswith(": withheld")
    assert "the deployment lists 10,000 presenters of 442 requests each" in shared
    assert "4. arm recheck: 17 min under the mix, after the observed setup" in out
    assert "5. arm observed: 2.0 h under the mix\n" in out
    assert "6. arm admission: 17 min under the mix\n" in out


def _arm_world(order: list[str], *, shared_why: str | None = None) -> dict[str, arms.Arm]:
    async def shared_preflight(run: Any, args: Any) -> str | None:
        order.append("shared-preflight")
        return shared_why

    async def setup(run: Any, args: Any) -> str | None:
        order.append("setup")
        return None

    async def teardown(run: Any, args: Any) -> dict[str, Any]:
        order.append("teardown")
        return {"kept": []}

    @contextlib.contextmanager
    def serve(run: Any, args: Any) -> Any:
        yield ""

    shared = arms.Shared(
        "observed",
        serve,
        shared_preflight,
        setup,
        teardown,
        teardown_wanted=lambda args: bool(args.observed_teardown),
        describe=lambda args: "its checks",
    )

    def arm(name: str, verdict: str, why: str | None = None) -> arms.Arm:
        async def preflight(run: Any, args: Any) -> str | None:
            order.append(f"preflight:{name}")
            return why

        async def measure(run: Any, args: Any) -> dict[str, Any]:
            order.append(f"measure:{name}")
            return {"verdict": verdict, "reason": name, "misses": [], "withheld": None,
                    "unresolved": [], "measured": {"of": name}}  # fmt: skip

        return arms.Arm(preflight, measure, lambda args: 60.0, shared)

    return {
        "observed": arm("observed", "pass"),
        "recheck": arm("recheck", "fail"),
        "other": arm("other", "pass", why="the build has no knowledge.source.presenter_set"),
    }


def _measured(
    monkeypatch: pytest.MonkeyPatch, order: list[str], requested: list[str], *extra: str
) -> tuple[str, dict[str, Any]]:
    async def base(run: Any, plan: Any, mirrored: Any, keep: Any, extra: Any = None) -> str:
        order.append("base")
        keep("spend", {"usd": 4.0, "cap_usd": plan.spend_cap_usd})
        keep("verdict", {"verdict": "pass", "reasons": []})
        return "pass"

    async def people(run: Any) -> str | None:
        order.append("people")
        return None

    monkeypatch.setattr(dsl, "_measure", base)
    monkeypatch.setattr(arms, "people_preflight", people)
    run = _run()
    run.plan = _plan()
    kept, keep = _kept()
    args = dsl.parser().parse_args(_argv(*extra))
    verdict = asyncio.run(dsl._measured(run, run.plan, "", keep, args, requested, {}))
    return verdict, kept


def test_every_arms_checks_run_before_the_base_schedule_and_their_setup_once_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(dsl, "ARMS", _arm_world(order))
    verdict, kept = _measured(monkeypatch, order, ["recheck", "other", "observed"])
    assert order == [
        "people",
        "shared-preflight",
        "preflight:recheck",
        "preflight:other",
        "preflight:observed",
        "base",
        "setup",
        "measure:recheck",
        "measure:observed",
    ]
    assert kept["arms.recheck"] == {"verdict": "fail", "reason": "recheck", "misses": [],
                                    "withheld": None, "unresolved": [], "measured": {"of": "recheck"}}  # fmt: skip
    assert kept["arms.other"]["verdict"] == "withheld"
    assert kept["arms.other"]["reason"] == "the build has no knowledge.source.presenter_set"
    assert verdict == "withheld" and kept["verdict"]["verdict"] == "withheld"
    assert "arms.recheck: recheck" in kept["verdict"]["reasons"]


def test_the_run_verdict_is_the_worst_of_the_base_rows_and_the_requested_arms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(dsl, "ARMS", _arm_world(order))
    verdict, kept = _measured(monkeypatch, order, ["recheck"])
    assert verdict == "fail" and "arms.observed" not in kept and "arms.other" not in kept
    assert order == [
        "people",
        "shared-preflight",
        "preflight:recheck",
        "base",
        "setup",
        "measure:recheck",
    ]


def test_a_shared_check_that_fails_withholds_every_arm_that_shares_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(dsl, "ARMS", _arm_world(order, shared_why="cannot serve the upstream"))
    verdict, kept = _measured(monkeypatch, order, ["recheck", "observed"], "--observed-teardown")
    assert order == ["people", "shared-preflight", "base"]
    assert {kept[f"arms.{n}"]["reason"] for n in ("recheck", "observed")} == {
        "cannot serve the upstream"
    }
    assert verdict == "withheld"


def test_with_no_arm_no_fake_is_served_and_the_people_are_not_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = dsl.parser().parse_args(_argv())
    with arms.serving_idp(args, wanted=False) as served:
        assert served is None
    order: list[str] = []
    verdict, kept = _measured(monkeypatch, order, [])
    assert order == ["base"] and verdict == "pass"
    assert not any(k.startswith("arms.") for k in kept)


def test_an_arm_after_the_spend_cap_is_unresolved_and_not_measured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(dsl, "ARMS", _arm_world(order))
    run = _run()
    run.plan = _plan(spend_cap_usd=3.0)
    run.spent_usd = 3.5
    kept, keep = _kept()
    args = dsl.parser().parse_args(_argv())
    rows = asyncio.run(dsl.measure_arms(run, args, ["observed"], {}, keep))
    assert rows["observed"]["verdict"] == "unresolved" and order == []
    assert rows["observed"]["reason"] == "spend cap reached at $3.50"


def test_an_arm_whose_setup_measure_or_teardown_raises_keeps_the_runs_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    world = _arm_world(order)

    async def raises(run: Any, args: Any) -> Any:
        raise RuntimeError("the upstream went away")

    assert world["observed"].shared is not None
    shared = dataclasses.replace(world["observed"].shared, teardown=raises)
    world = {
        "observed": dataclasses.replace(world["observed"], measure=raises, shared=shared),
        "recheck": dataclasses.replace(world["recheck"], shared=shared),
    }
    monkeypatch.setattr(dsl, "ARMS", world)
    run = _run()
    run.plan = _plan()
    kept, keep = _kept()
    args = dsl.parser().parse_args(_argv("--observed-teardown"))
    rows = asyncio.run(dsl.measure_arms(run, args, ["observed", "recheck"], {}, keep))
    assert rows["observed"]["verdict"] == "unresolved"
    assert rows["observed"]["unresolved"] == ["the arm raised RuntimeError: the upstream went away"]
    assert rows["recheck"]["verdict"] == "fail"  # measured after the one that raised
    assert kept["teardown.observed"] == {"error": "RuntimeError: the upstream went away"}

    order.clear()
    broken = dataclasses.replace(shared, setup=raises)
    world = {name: dataclasses.replace(arm, shared=broken) for name, arm in world.items()}
    monkeypatch.setattr(dsl, "ARMS", world)
    rows = asyncio.run(dsl.measure_arms(run, args, ["observed", "recheck"], {}, keep))
    why = "the observed setup raised RuntimeError: the upstream went away"
    assert {(r["verdict"], r["reason"]) for r in rows.values()} == {("withheld", why)}
    assert order == []  # no arm measured past a setup that raised


async def test_an_arms_window_runs_the_mix_at_the_sustained_rate_under_the_cap_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dsl.Plan] = []

    async def run_mix(
        run: Any, plan: dsl.Plan, mirrored: Any, extra: Any, *, ends_with_extra: bool = False
    ) -> Any:
        assert ends_with_extra  # the arm's stream ends the window, not the schedule
        seen.append(plan)
        return {
            "spend": {"usd": 2.5},
            "verdict": {"verdict": "withheld", "reasons": ["x"]},
        }, await extra()

    async def stream() -> int:
        return 3

    monkeypatch.setattr(dsl, "run_mix", run_mix)
    run = _run()
    run.plan = _plan(seconds=2_400, rate=3.0)
    run.plan = dataclasses.replace(run.plan, restart=dsl.Restart("true", "r1", 10.0))
    run.spent_usd = 100.0
    window, got = await run.mix_window("recheck", 1_000.0, stream)
    assert got == 3 and run.spent_usd == 102.5
    [plan] = seen
    assert plan.parts == (dsl.Segment(dsl.SUSTAINED, 0.0, 1_000.0, 3.0 / dsl.SEARCH_SHARE),)
    assert plan.spend_cap_usd == 50.0 and plan.restart is None
    assert window.invalid == "recheck: the load mix was withheld (x)"
    assert run.entry_rate("search.permissioned") == pytest.approx(
        dsl.MIX_BY_NAME["search.permissioned"].share * 5.0
    )
