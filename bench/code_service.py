"""Join an independent register of hook requests to existing code search events."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, NonNegativeInt, PositiveInt, StrictBool

from bench.code_clients import Frozen, Method
from bench.code_cost import Row
from bench.code_retrieval import ranking_work
from bench.code_verdict import Capture, Search

Tag = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class Request(Frozen):
    request_id: Tag
    connectivity: Method


class Attempt(Frozen):
    attempt: Tag
    requests: list[Request]


class Window(Frozen):
    """One build, scope, client and traffic cohort, including sessions with zero calls."""

    build: Revision
    scope: Tag
    client: Tag
    traffic: Literal["production", "exercise", "study"]
    complete: StrictBool
    attempts: list[Attempt] = Field(min_length=1)
    min_requests: PositiveInt
    target_p95_ms: PositiveInt


class Event(Frozen):
    build: Revision
    scope: Tag
    client: Tag
    traffic: Literal["production", "exercise", "study"]
    attempt: Tag
    request_id: Tag
    operation: Literal["code.search"]
    consumer: Literal["claude-code-prompt-pack"]
    connectivity: Method
    success: StrictBool
    latency_ms: NonNegativeInt | None
    upstream_cost_usd: Annotated[str, Field(pattern=r"^[0-9]{1,12}\.[0-9]{6}$")] | None
    unpriced_calls: NonNegativeInt
    estimated: StrictBool
    out_code_rank: str = Field(max_length=400)
    out_session_rank: str = Field(max_length=400)


def _counters(packed: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for pair in packed.split(",") if packed else []:
        key, _, value = pair.partition("=")
        if key in counts or not re.fullmatch(r"[0-9]{1,10}", value) or int(value) >= 2**32:
            raise ValueError("invalid or repeated counter")
        counts[key] = int(value)
    return counts


def _search(event: Event) -> tuple[Search, str, bool]:
    graph = _counters(event.out_code_rank)
    session = _counters(event.out_session_rank)
    observed = graph.pop("observed", None)
    if observed != 1:
        if event.out_code_rank or session:
            raise ValueError("incomplete observation marker")
        return Search(connectivity=event.connectivity, work={}), "unknown", False
    if not event.success:
        raise ValueError("failed request with answer evidence")
    if any(not key.startswith("connectivity_") for key in graph):
        raise ValueError("unexpected graph counter")
    allowed = {
        "focus_paths",
        "focus_swaps",
        "delivered_ranges",
        "overlap_units",
        "overlap_swaps",
        "overlap_unavailable",
    }
    if session.keys() - allowed:
        raise ValueError("unexpected session counter")
    proof = ranking_work(event.connectivity, session.get("focus_paths", 0), graph | session)
    if graph.keys() - proof["work"].keys():
        raise ValueError("unknown graph counter")
    search = Search(connectivity=event.connectivity, work=graph | session)
    return search, proof["graph"], True


def _bind(window: Window, events: list[Event]) -> dict[str, Event]:
    expected = {}
    seen = set()
    for item in window.attempts:
        if item.attempt in seen:
            raise ValueError("duplicate attempt")
        seen.add(item.attempt)
        for request in item.requests:
            if request.request_id in expected:
                raise ValueError("reused request")
            expected[request.request_id] = (item.attempt, request.connectivity)
    found = {}
    for event in events:
        if (event.scope, event.build, event.client, event.traffic) != (
            window.scope,
            window.build,
            window.client,
            window.traffic,
        ):
            raise ValueError("event outside window")
        if event.request_id in found or expected.get(event.request_id) != (
            event.attempt,
            event.connectivity,
        ):
            raise ValueError("duplicate, unassigned or mismatched event")
        found[event.request_id] = event
    return found


def _timing(window: Window, events: list[Event], missing: int) -> Row:
    times = sorted(row.latency_ms for row in events if row.latency_ms is not None)
    quantiles = {
        f"p{q}": times[(q * len(times) - 1) // 100] if times else None for q in (50, 95, 99)
    }
    unknown = missing + len(events) - len(times)
    enough = window.complete and not unknown and len(times) >= window.min_requests
    return dict(
        samples=len(times),
        missing=unknown,
        observed_ms=quantiles,
        within_p95_target=quantiles["p95"] <= window.target_p95_ms
        if enough and quantiles["p95"] is not None
        else None,
    )


def observe(window: Window, events: list[Event]) -> tuple[Row, list[Capture]]:
    found = _bind(window, events)
    captures = []
    graphs: Counter[str] = Counter()
    missing = 0
    for item in window.attempts:
        complete = window.complete
        searches = []
        for request in item.requests:
            if (event := found.get(request.request_id)) is None:
                missing += 1
                complete = False
                continue
            search, state, observed = _search(event)
            complete &= observed
            searches.append(search)
            graphs[state] += 1
        captures.append(Capture(attempt=item.attempt, complete=complete, searches=searches))
    costs = [
        Decimal(row.upstream_cost_usd)
        for row in events
        if row.upstream_cost_usd is not None and not row.estimated and not row.unpriced_calls
    ]
    priced = window.complete and not missing and len(costs) == len(events) and bool(events)
    report = dict(
        traffic=window.traffic,
        build=window.build,
        attempts=len(captures),
        register_complete=window.complete,
        registered=len(found) + missing,
        zero_searches=sum(not a.requests for a in window.attempts),
        failed=sum(not row.success for row in events),
        missing=missing,
        ranking=dict(graphs),
        incomplete_captures=sum(not c.complete for c in captures),
        latency=_timing(window, events, missing),
        unverified_prices=missing + len(events) - len(costs),
        server_upstream_usd=str(sum(costs)) if priced else None,
    )
    return report, captures


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("window", type=Path)
    parser.add_argument("events", type=Path)
    parser.add_argument("--searches", type=Path)
    args = parser.parse_args()
    window = Window.model_validate_json(args.window.read_bytes(), strict=True)
    with args.events.open() as f:
        report, captures = observe(
            window, [Event.model_validate_json(line, strict=True) for line in f]
        )
    if args.searches:
        if window.traffic != "study" or any(
            not key.startswith("connectivity_")
            for capture in captures
            for search in capture.searches
            for key in search.work
        ):
            raise ValueError("paired evidence needs an isolated study without session ranking")
        with args.searches.open("x") as out:
            for capture in captures:
                print(capture.model_dump_json(), file=out)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
