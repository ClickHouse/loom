"""The offline graph comparison shares a capture and a reply budget across arms."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from bench import code_graph, code_graph_replay
from bench.code_graph import (
    Capture,
    Definition,
    bundle,
    neighborhood,
    project,
    witness,
)
from bench.code_graph_replay import ARMS, evaluate, main, overlap
from server.code.domain.connectivity import Neighborhood, personalized, support
from server.code.domain.units import estimate_json_tokens
from tests.unit.clock_fake import ManualClock

FIXTURE = Path(__file__).parents[2] / "bench/fixtures/code_graph.jsonl"
ROUTES = FIXTURE.with_name("code_graph_routes.jsonl")


@pytest.fixture
def capture() -> Capture:
    return Capture.model_validate_json(FIXTURE.read_text())


@pytest.fixture
def routes() -> dict[str, Capture]:
    cases = [Capture.model_validate_json(line) for line in ROUTES.read_text().splitlines()]
    return {c.id: c for c in cases}


@pytest.mark.parametrize("arm", ["connections", "weighted", "ppr", "connections_delivery"])
def test_complete_four_calls_in_search_order(routes: dict[str, Capture], arm: str) -> None:
    case = routes["four-calls"]
    case.ranked.reverse()
    case.route = None
    baseline = evaluate(case, "baseline", 400)
    assert baseline["ids"] == case.ranked and baseline["line_recall"] == 2 / 5
    result = evaluate(case, arm, 400)
    assert result["ids"] == [
        "writer",
        "handler",
        "convert",
        "validate",
        "serialize",
        "write_record",
    ]
    assert result["graph_used"] and result["candidates"] == 3
    assert result["line_recall"] == result["recall_at_5"] == 1
    assert result["page_file_recall"] == 1
    assert result["estimated_tokens"] <= 400


@pytest.mark.parametrize("arm", ["connections", "weighted", "ppr", "connections_delivery"])
def test_replay_keeps_unscored_steps_already_in_the_pool(
    routes: dict[str, Capture], arm: str
) -> None:
    case = routes["four-calls"]
    case.ranked.extend(["serialize", "convert", "validate"])
    result = evaluate(case, arm, 400)
    assert result["ids"] == [
        "handler",
        "writer",
        "convert",
        "validate",
        "serialize",
        "write_record",
    ]
    assert result["candidates"] == 3 and result["recall_at_5"] == 1
    assert result["estimated_tokens"] <= 400


@pytest.mark.parametrize(
    "query", ["", "handler writer", "Trace writer to handler", "Trace Handler to writer"]
)
def test_flow_endpoints_cannot_give_search_a_direction(
    routes: dict[str, Capture], query: str
) -> None:
    case = routes["four-calls"]
    case.query = query
    assert bundle(case, 900)["flow"]["state"] == "found"
    assert evaluate(case, "connections", 400)["ids"] == [
        "handler",
        "writer",
        "convert",
        "write_record",
    ]


@pytest.mark.parametrize("gap", ["partial", "inbound", "not exact", "not function", "no lookup"])
def test_incomplete_route_keeps_the_blend(routes: dict[str, Capture], gap: str) -> None:
    case = routes["four-calls"]
    if gap == "partial":
        case.graph_partial = True
    elif gap == "inbound":
        case.edges[2].tier = "treesitter"
    elif gap == "not exact":
        case.visible()["handler"].exact = False
    elif gap == "not function":
        case.visible()["serialize"].kind = "class_skeleton"
    else:
        case.ranked.append("convert")
    row = evaluate(case, "connections", 400)
    assert row["graph_used"] and row["candidates"] == 1
    assert "convert" in row["ids"]
    assert not {"validate", "serialize"}.intersection(row["ids"])


@pytest.mark.parametrize(
    ("compiler", "watermarks", "complete"),
    [
        (True, {}, False),
        (False, {"scip_commit_py": "head"}, False),
        (False, {"scip_commit_go": "head"}, True),
        (False, {}, True),
        (False, None, False),
    ],
)
def test_inbound_parser_call_needs_compiler_state(
    routes: dict[str, Capture], compiler: bool, watermarks: dict[str, str] | None, complete: bool
) -> None:
    case = routes["four-calls"]
    case.compiler_watermarks = watermarks
    for i, site in enumerate(case.edges):
        if not compiler or i == 2:
            site.tier, site.confidence = "treesitter", 0.9
    row = evaluate(case, "connections", 400)
    assert row["ids"] == [
        "handler",
        "writer",
        "convert",
        *(["validate", "serialize"] if complete else []),
        "write_record",
    ]


def test_weak_calls_neither_hide_a_route_nor_open_a_lookup(routes: dict[str, Capture]) -> None:
    case = routes["four-calls"]
    edge = case.edges[0].model_copy(
        update=dict(
            to_symbol="write_record", to_symbol_id="write_record", tier="treesitter", confidence=0.6
        )
    )
    case.edges.append(edge)
    case.route = ("handler", "write_record")
    assert bundle(case, 900)["flow"]["state"] == "found"
    assert evaluate(case, "connections", 400)["candidates"] == 3
    case.edges.pop()
    case.ranked.append("convert")
    for caller, target in [("write_record", "handler"), ("writer", "write_record")]:
        case.edges.append(
            edge.model_copy(
                update=dict(
                    from_symbol=caller,
                    from_symbol_id=caller,
                    path=caller + ".py",
                    to_symbol=target,
                    to_symbol_id=target,
                )
            )
        )
    row = evaluate(case, "connections", 400)
    assert row["edges"] == 4 and row["candidates"] == 1
    assert row["ids"] == ["handler", "writer", "convert", "write_record"]


@pytest.mark.parametrize("hop", [0, 1, 2, 3])
def test_call_site_limits_apply_before_collapsing_repeated_pairs(
    routes: dict[str, Capture], hop: int
) -> None:
    case = routes["four-calls"]
    site = case.edges.pop(hop)
    other_sites = list(case.edges)
    owner = case.visible()[site.from_symbol_id]
    for count in (32, 33):
        owner.end_line = owner.start_line + count
        owner.body = owner.signature + "\n" + f"    {site.to_symbol}()\n" * count
        case.edges = other_sites + [
            site.model_copy(update={"line": site.line + i}) for i in range(count)
        ]
        row = evaluate(case, "connections", 3600)
        if count == 32:
            assert not row["partial"] and row["candidates"] == 3
        elif hop in (0, 3):
            assert row["partial"] and not row["graph_used"] and row["ids"] == case.ranked
        else:
            assert row["partial"] and row["graph_used"] and row["candidates"] == 1


@pytest.mark.parametrize("before", [32, 33])
def test_second_hop_ranks_only_sites_in_the_ordered_sample(
    routes: dict[str, Capture], before: int
) -> None:
    case = routes["four-calls"]
    site = case.edges[1]
    owner = case.visible()[site.from_symbol_id]
    owner.end_line = site.line + before
    owner.body = owner.signature + "\n" + "    write_record()\n" * before + "    convert()\n"
    # The real connector arrives first in the capture but last in the store.
    case.edges[1] = site.model_copy(update={"line": site.line + before})
    case.edges.extend(
        site.model_copy(
            update={
                "line": site.line + i,
                "to_symbol_id": "write_record",
                "to_symbol": "write_record",
            }
        )
        for i in range(before)
    )
    row = evaluate(case, "connections", 3600)
    assert row["partial"]
    assert row["graph_used"] == (before == 32)
    assert row["page_file_recall"] == (0.6 if before == 32 else 0.4)


def test_last_hop_preserves_a_bridge_over_lower_degree_neighbors(
    routes: dict[str, Capture],
) -> None:
    case = routes["four-calls"]
    site = case.edges[1]
    owner = case.visible()[site.from_symbol_id]
    owner.end_line = site.line + 31
    owner.body = (
        owner.signature + "\n" + "".join(f"    leaf{i}()\n" for i in range(31)) + "    convert()\n"
    )
    case.edges[1] = site.model_copy(update={"line": owner.end_line})
    for i in range(31):
        key = f"leaf{i}"
        case.definitions.append(
            owner.model_copy(update={"unit_id": key, "symbol": key, "path": key + ".py"})
        )
        case.edges.append(
            site.model_copy(update={"line": site.line + i, "to_symbol_id": key, "to_symbol": key})
        )
    row = evaluate(case, "connections", 3600)
    assert row["partial"] and row["graph_used"]
    assert row["page_file_recall"] == 0.6


def test_frozen_controls_do_not_fill_a_tie_or_invent_evidence(routes: dict[str, Capture]) -> None:
    rows = {key: evaluate(case, "connections", 400) for key, case in routes.items()}
    assert rows["competing-routes"]["ids"] == ["handler", "writer", "convert", "write_record"]
    assert rows["shared-hub"]["ids"][2] == "prepare"
    assert not rows["shared-term"]["graph_attempted"]
    for key in ("disconnected", "missing-tier", "seed-cap"):
        assert rows[key]["graph_attempted"] and not rows[key]["graph_used"]
        assert rows[key]["partial"] == (key != "disconnected")
        assert rows[key]["ids"] == evaluate(routes[key], "baseline", 400)["ids"]


def test_discarding_an_alternative_cannot_prove_a_unique_route(routes: dict[str, Capture]) -> None:
    case = routes["competing-routes"]
    case.edges[-1].verified = False
    row = evaluate(case, "connections", 400)
    assert row["ids"] == ["handler", "writer", "convert", "write_record"]


def test_conflicting_targets_require_evidence_from_the_same_view(
    routes: dict[str, Capture],
) -> None:
    case = routes["four-calls"]
    other = case.visible()["write_record"]
    other.symbol = "Other::validate"
    site = case.edges[0].model_copy(
        update={"to_symbol": other.symbol, "to_symbol_id": other.unit_id, "tier": "treesitter"}
    )
    case.edges.append(site)
    assert evaluate(case, "connections", 400)["candidates"] == 1
    site.stamp = case.stamp.model_copy(update={"scope": "other"})
    assert evaluate(case, "connections", 400)["candidates"] == 3


def test_hidden_helper_and_shared_sink(capture: Capture) -> None:
    result = {arm: evaluate(capture, arm, 140) for arm in ARMS}
    assert result["baseline"]["ids"] == ["handler", "writer", "write_request"]
    assert result["baseline"]["line_recall"] == 0
    for arm in ("connections", "weighted", "ppr"):
        row = result[arm]
        assert row["ids"] == ["handler", "writer", "check"]
        assert row["first_line_rank"] == 3
        assert row["line_recall"] == 1.0
        assert row["estimated_tokens"] <= 140
        assert row["edges"] == 4 and row["graph_used"]
    assert result["connections_delivery"]["discounted"] == 1
    assert not result["connections"]["discounted"]
    assert not result["baseline"]["graph_used"]


def test_three_calls_in_replay_keep_both_helpers_above_the_shared_sink(capture: Capture) -> None:
    check = capture.definitions[3]
    capture.definitions.append(
        check.model_copy(
            update={
                "unit_id": "step",
                "symbol": "step",
                "path": "step.py",
                "signature": "def step():",
                "body": "def step():\n    return writer()\n",
            }
        )
    )
    check.body = "def check():\n    return step()\n"
    site = capture.edges[2]
    capture.edges.append(
        site.model_copy(update={"from_symbol": "step", "from_symbol_id": "step", "path": "step.py"})
    )
    site.to_symbol = site.to_symbol_id = "step"
    n = neighborhood(project(capture), capture.ranked)
    assert n.bridges == {"check", "step"}
    values = support(n)
    assert min(values["check"], values["step"]) > values["log"]
    assert evaluate(capture, "connections", 140)["ids"] == ["handler", "writer", "check"]


def test_one_supporter_per_concept_and_no_walk_on_abstain(capture: Capture) -> None:
    capture.definitions[0].concept = capture.definitions[1].concept
    assert not evaluate(capture, "connections", 400)["graph_used"]
    capture.definitions[0].concept = "different"
    capture.abstain = True
    assert not evaluate(capture, "connections", 400)["graph_used"]


def test_direction_tier_and_atomic_path(capture: Capture) -> None:
    g = project(capture)
    assert witness(g, "writer", "handler")["state"] == "no_verified_path"
    assert witness(g, "handler", "missing")["state"] == "missing_endpoint"
    minimum = bundle(capture, 1)["minimum"]
    assert bundle(capture, minimum - 1) == {"state": "too_small", "minimum": minimum}
    small = bundle(capture, minimum)
    assert all(d["body"] == "" for d in small["definitions"])
    assert estimate_json_tokens(small) <= minimum
    full = bundle(capture, 900)
    assert full["flow"] == small["flow"]
    assert full["flow"]["sites"] == [
        dict(caller="handler", callee="check", path="handler.py", line=12, tier="scip"),
        dict(caller="check", callee="writer", path="check.py", line=11, tier="scip"),
    ]
    assert full["definitions"][1]["body"] == "10\tdef check():\n11\t    return writer()\n"
    assert [s["id"] for s in full["siblings"]] == ["backup"]
    assert "body" not in full["siblings"][0]


@pytest.mark.parametrize(
    "field,value",
    [("via_override", "base"), ("via", "registration"), ("resolved", False), ("verified", False)],
)
def test_only_verified_direct_calls_can_prove_a_path(
    capture: Capture, field: str, value: object
) -> None:
    setattr(capture.edges[1], field, value)
    flow = bundle(capture, 400)["flow"]
    assert flow["state"] == "no_verified_path"
    assert flow["boundaries"][0]["line"] == 12
    assert "check" not in evaluate(capture, "weighted", 400)["ids"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("edge_kind", "references"),
        ("line", 9),
        ("tier", "overlay"),
        ("current", False),
        ("from_symbol", "someone_else"),
        ("path", "elsewhere.py"),
        ("to_symbol", "other"),
    ],
)
def test_mismatched_sites_do_not_witness_calls(capture: Capture, field: str, value: object) -> None:
    setattr(capture.edges[1], field, value)
    result = bundle(capture, 400)
    assert result["flow"]["state"] == "no_verified_path"
    if field == "current":
        assert result["partial"]


@pytest.mark.parametrize("field", ["scope", "revision", "repo"])
def test_do_not_cross_views(capture: Capture, field: str) -> None:
    other = capture.stamp.model_copy(update={field: "other"})
    capture.edges[1].stamp = other
    capture.events[0].stamp = other
    capture.definitions[2].stamp = other
    capture.definitions[4].current = False
    assert bundle(capture, 400)["flow"]["state"] == "no_verified_path"
    assert evaluate(capture, "connections", 400)["ids"] == ["handler", "writer"]
    assert overlap(capture, capture.definitions[3]) == 0


def test_missing_source_cannot_score_required_lines(capture: Capture) -> None:
    helper = capture.definitions[3]
    helper.source_blob = "stale"
    assert not bundle(capture, 400)["definitions"][1]["body"]
    result = evaluate(capture, "connections", 400)
    assert result["hit@5"] and result["line_recall"] == 0
    assert result["page_file_recall"] == 1
    helper.source_blob = helper.blob
    helper.body += "a line outside the span\n"
    assert not helper.numbered()


def test_repeated_sites_do_not_raise_weight_or_hide_the_compiler(capture: Capture) -> None:
    site = capture.edges[1]
    capture.edges += [site, site.model_copy(update={"line": 11, "tier": "treesitter"})]
    result = evaluate(capture, "connections", 400)
    assert result["edges"] == 4
    assert bundle(capture, 400)["flow"]["sites"][0]["tier"] == "scip"
    for edge in capture.edges:
        edge.tier = "treesitter"
    capture.graph_partial = True
    flow = bundle(capture, 400)
    assert flow["partial"] and flow["flow"]["sites"][0]["tier"] == "treesitter"


def test_disconnected_and_dangling_seeds(capture: Capture) -> None:
    capture.edges = capture.edges[:1]
    n = neighborhood(project(capture), capture.ranked)
    assert not support(n)
    for weighted in (True, False):
        assert sum(personalized(n, weighted=weighted).values()) == pytest.approx(1)
    for arm in ARMS:
        row = evaluate(capture, arm, 400)
        assert row["ids"] == capture.ranked and not row["graph_used"]
        if arm not in ("baseline", "baseline_delivery"):
            assert (
                row["graph_attempted"]
                and row["recorded_ms"] == capture.search_ms + capture.graph_ms
            )


def test_hub_degree_before_clipping_and_order_independence(capture: Capture) -> None:
    for i in range(50):
        name = f"other{i}"
        capture.definitions.append(
            capture.definitions[0].model_copy(update={"unit_id": name, "symbol": name})
        )
        capture.edges.append(
            capture.edges[0].model_copy(update={"from_symbol_id": name, "from_symbol": name})
        )
    n = neighborhood(project(capture), capture.ranked)
    assert n.degree["log"] == 52 and len(n.adjacent["log"]) == 32
    assert n.partial and support(n)["check"] > support(n)["log"]
    capture.edges.reverse()
    assert neighborhood(project(capture), capture.ranked) == n


def test_deadline_keeps_search_and_exact_overflow_is_visible(capture: Capture) -> None:
    capture.graph_ms = capture.latency_ms
    row = evaluate(capture, "connections", 400)
    assert row["partial"] and row["deadline"] and row["ids"] == capture.ranked
    assert bundle(capture, 400)["state"] == "deadline"
    assert evaluate(capture, "baseline", 1)["exact_overflow"]
    assert not evaluate(capture, "baseline", 1)["ids"]


def test_overlap_union_and_independent_delivery_arm(capture: Capture) -> None:
    helper = capture.definitions[3]
    event = capture.events[0]
    event.start = 11
    capture.events.append(event)
    assert overlap(capture, helper) == 0.5
    event.start = 10
    capture.ranked = ["handler", "writer", "check", "write_request"]
    assert evaluate(capture, "baseline", 400)["ids"] == capture.ranked
    result = evaluate(capture, "baseline_delivery", 400)
    assert result["ids"] == ["handler", "writer", "write_request", "check"]
    assert not result["graph_used"] and result["discounted"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "sent"),
        ("kind", "spilled"),
        ("kind", "unknown"),
        ("epoch", 2),
        ("path", "other.py"),
        ("blob", "edited"),
        ("session", "other"),
    ],
)
def test_unconfirmed_or_stale_delivery_is_inert(
    capture: Capture, field: str, value: object
) -> None:
    setattr(capture.events[0], field, value)
    assert not evaluate(capture, "connections_delivery", 400)["discounted"]


def test_local_reads_and_rechecks(capture: Capture) -> None:
    capture.local_read_required = True
    assert not overlap(capture, capture.definitions[3])
    capture.local_read_required = False
    capture.recheck = True
    assert not overlap(capture, capture.definitions[3])


def test_bounded_input() -> None:
    raw = json.loads(FIXTURE.read_text())
    raw["edges"] *= 513
    with pytest.raises(ValidationError, match="at most 2048"):
        Capture.model_validate_json(json.dumps(raw))


def test_cli_compares_same_capture_without_saving_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results.jsonl"
    monkeypatch.setattr(sys, "argv", ["replay", str(FIXTURE), str(out), "--budgets", "400"])
    main()
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {f"{arm}/400" for arm in ARMS}
    assert "return writer()" not in out.read_text()
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows[-1]["flow"]["state"] == "found"
    with pytest.raises(FileExistsError):
        main()


def test_six_hop_limit_and_cycles(capture: Capture) -> None:
    prototype = capture.edges[1]
    capture.edges = []
    for i in range(8):
        node = f"node{i}"
        capture.definitions.append(
            capture.definitions[0].model_copy(update={"symbol": node, "unit_id": node})
        )
        if i:
            source = f"node{i - 1}"
            capture.edges.append(
                prototype.model_copy(
                    update={
                        "from_symbol": source,
                        "from_symbol_id": source,
                        "to_symbol": node,
                        "to_symbol_id": node,
                    }
                )
            )
    capture.edges.append(
        prototype.model_copy(
            update={
                "from_symbol": "node2",
                "from_symbol_id": "node2",
                "to_symbol": "node0",
                "to_symbol_id": "node0",
            }
        )
    )
    capture.route = ("node0", "node7")
    result = bundle(capture, 900)
    assert result["flow"]["state"] == "limit" and result["partial"]
    assert len(witness(project(capture), "node0", "node6")["sites"]) == 6


def test_late_search_cannot_score_or_claim_budget_overflow(capture: Capture) -> None:
    capture.search_ms = 2 * capture.latency_ms
    result = evaluate(capture, "connections", 400)
    assert result["deadline"] and not result["graph_used"] and not result["exact_overflow"]
    assert result["line_recall"] == 0 and not result["ids"]


def test_delivery_only_keeps_exact_slots(capture: Capture) -> None:
    capture.ranked = ["write_request", "handler", "writer", "check"]
    row = evaluate(capture, "baseline_delivery", 400)
    assert row["discounted"] == 1 and row["ids"] == capture.ranked
    capture.ranked += ["log"]
    row = evaluate(capture, "baseline_delivery", 400)
    assert row["ids"] == ["write_request", "handler", "writer", "log", "check"]


def test_flow_and_ranking_include_render_time(
    capture: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(code_graph, "perf_counter", clock)
    monkeypatch.setattr(code_graph_replay, "perf_counter", clock)
    numbered = Definition.numbered
    delay = 0.001

    def slow_body(d: Definition) -> str:
        clock.advance(delay)
        return numbered(d)

    monkeypatch.setattr(Definition, "numbered", slow_body)
    capture.latency_ms = capture.search_ms + capture.graph_ms + 2.5
    assert bundle(capture, 400) == {"state": "deadline"}
    # The graph fits. Rendering the page exhausts the time kept for it.
    capture.latency_ms += 50
    delay = 0.02
    row = evaluate(capture, "connections_delivery", 400)
    assert row["deadline"] and row["partial"] and row["ids"] == capture.ranked
    assert row["graph_attempted"] and not row["graph_used"] and row["discounted"] == 0


def test_seed_cap_marks_only_clipped_capture_partial(capture: Capture) -> None:
    for i in range(7):
        key = f"concept{i}"
        capture.definitions.append(
            capture.definitions[2].model_copy(update={"unit_id": key, "concept": key})
        )
        capture.ranked.append(key)
    eight = neighborhood(project(capture), capture.ranked[:-1])
    nine = neighborhood(project(capture), capture.ranked)
    assert len(eight.seeds) == 8 and nine.seeds == eight.seeds
    assert not eight.partial and nine.partial
    assert evaluate(capture, "connections", 400)["partial"]


@pytest.mark.parametrize("topology", ["one_concept", "disconnected", "exact_only", "overflow"])
def test_no_usable_graph_scores_preserve_each_baseline(capture: Capture, topology: str) -> None:
    capture.ranked = ["write_request", "handler", "writer", "check", "log"]
    if topology == "one_concept":
        capture.definitions[1].concept = "handler"
    elif topology == "disconnected":
        capture.edges = []
    elif topology == "overflow":
        site = capture.edges[0]
        capture.edges = [site.model_copy(update={"line": site.line + i}) for i in range(32)] + [
            capture.edges[1]
        ]
    else:
        capture.edges = [
            capture.edges[1].model_copy(update={"to_symbol_id": "writer", "to_symbol": "writer"})
        ]

    delivery = evaluate(capture, "baseline_delivery", 400)
    assert delivery["ids"] == ["write_request", "handler", "writer", "log", "check"]
    for arm in ("connections", "ppr", "weighted", "connections_delivery"):
        row = evaluate(capture, arm, 400)
        assert row["graph_attempted"] == (topology != "one_concept")
        assert not row["graph_used"] and row["candidates"] == 0
        if arm == "connections_delivery":
            assert row["ids"] == delivery["ids"] and row["discounted"] == 1
        else:
            assert row["ids"] == capture.ranked and row["discounted"] == 0


def test_missing_path_boundaries_do_not_depend_on_frontier_choice(capture: Capture) -> None:
    capture.definitions.append(
        Definition(
            stamp=capture.stamp,
            current=True,
            unit_id="persist",
            symbol="persist",
            path="persist.py",
            blob="persist",
            start_line=1,
            end_line=2,
        )
    )
    capture.route = ("handler", "persist")
    unrelated = capture.edges.pop(0)
    capture.edges.append(
        capture.edges[-1].model_copy(
            update={
                "to_symbol_id": "persist",
                "to_symbol": "persist",
                "line": 12,
                "verified": False,
            }
        )
    )
    straight = bundle(capture, 400)
    assert straight["flow"] == dict(
        state="no_verified_path",
        omitted=0,
        boundaries=[dict(path="writer.py", line=12, reason="unverified")],
    )
    capture.edges.append(unrelated)
    assert bundle(capture, 400) == straight


@pytest.mark.parametrize("arm", ["connections", "weighted", "ppr", "connections_delivery"])
@pytest.mark.parametrize(
    ("available", "read", "fits"),
    [
        (900, 149.9, True),
        (900, 150, False),
        (900, 165, False),
        (70, 19.9, True),
        (70, 20, False),
        (50, 0, False),
        (35, 1, False),
        (50.5, 0.25, False),
        (70.5, 20.25, False),
        (70.5, 19.99, True),
        (49.5, 75, False),
    ],
)
def test_replay_honors_both_walk_deadlines(
    capture: Capture,
    monkeypatch: pytest.MonkeyPatch,
    arm: str,
    available: float,
    read: float,
    fits: bool,
) -> None:
    monkeypatch.setattr(code_graph_replay, "perf_counter", ManualClock())
    capture.latency_ms = capture.search_ms + available
    capture.graph_ms = read
    row = evaluate(capture, arm, 400)
    attempted = int(available) > 50
    assert row["graph_attempted"] is attempted
    assert row["recorded_ms"] == capture.search_ms + (read if attempted else 0)
    assert row["graph_used"] is fits
    assert bool(row.get("deadline")) is not fits
    if not fits:
        assert row["partial"] and row["ids"] == capture.ranked and row["discounted"] == 0
    baseline = evaluate(capture, "baseline", 400)
    assert baseline["ids"] == capture.ranked and not baseline.get("deadline")


@pytest.mark.parametrize("available", [100, 500])
def test_replay_charges_local_graph_work_before_rendering(
    capture: Capture, monkeypatch: pytest.MonkeyPatch, available: int
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(code_graph_replay, "perf_counter", clock)

    def slow(graph: Neighborhood) -> dict[str, float]:
        clock.advance(0.012)
        return support(graph)

    monkeypatch.setattr(code_graph_replay, "support", slow)
    capture.latency_ms = capture.search_ms + available
    capture.graph_ms = min(available - 50, 150) - 10
    row = evaluate(capture, "connections_delivery", 400)
    assert row["deadline"] and row["partial"] and not row["graph_used"]
    assert row["ids"] == capture.ranked and row["discounted"] == 0
    assert row["recorded_ms"] == capture.search_ms + capture.graph_ms


def test_local_setup_reduces_the_time_left_for_the_walk(
    capture: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(code_graph_replay, "perf_counter", clock)
    original = Capture.visible

    def slow(c: Capture) -> dict[str, Definition]:
        clock.advance(0.01)
        return original(c)

    monkeypatch.setattr(Capture, "visible", slow)
    capture.latency_ms = capture.search_ms + 70
    capture.graph_ms = 15
    row = evaluate(capture, "connections", 400)
    assert row["deadline"] and not row["graph_used"] and row["ids"] == capture.ranked


@pytest.mark.parametrize("read_ms", [72, 95])
def test_timed_out_walk_renders_the_search_order_once(
    capture: Capture, monkeypatch: pytest.MonkeyPatch, read_ms: int
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(code_graph_replay, "perf_counter", clock)
    original = code_graph_replay.pack
    renders = []

    def slow(
        nodes: dict[str, Definition], order: list[str], budget: int
    ) -> tuple[list[dict[str, object]], int]:
        clock.advance(0.012)
        renders.append(order)
        return original(nodes, order, budget)

    monkeypatch.setattr(code_graph_replay, "pack", slow)
    capture.latency_ms = 200
    capture.search_ms = 120
    capture.graph_ms = read_ms
    row = evaluate(capture, "connections", 400)
    assert row["graph_attempted"] and not row["graph_used"]
    assert row["deadline"] and row["recorded_ms"] == 120 + read_ms
    assert row["replay_ms"] == pytest.approx(12)
    assert renders == [capture.ranked]
