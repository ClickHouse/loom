"""Dynamic dispatch sites are optional hints alongside graph results."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_symbol import CodeCallersInput
from server.code.api.models_verify import CodeVerifyInput
from server.code.app.index.pr_overlay import PrOverlay
from server.code.app.symbol import boundaries, verify
from tests.unit.test_code_callers_candidates import _Repo
from tests.unit.test_code_edit_flow import SHA, graph
from tests.unit.test_code_epistemic_envelope import intel
from tests.unit.test_code_impact_dispatch import TableRepo, table_impact

__all__ = ["graph", "intel"]

BODY = """    # table["comment"]()
    example = 'getattr(obj, "example")'
    def inner():
        table["inner"]()
    importlib.import_module("payments")
    getattr(obj, "run")
    table["paid"]()
    factory()()"""


@pytest.fixture
def source(graph, monkeypatch):
    # Allow for a cold parser on a shared test host.
    monkeypatch.setattr(boundaries, "_BOUND_S", 5)
    monkeypatch.setattr(boundaries, "effective_budget_ms", lambda *_: 10000)
    graph.node("pay", BODY)
    graph.edges_for_symbols = AsyncMock(return_value=[])
    graph.registrations_of = AsyncMock(return_value=[])
    graph.registrations_at = AsyncMock(return_value=[])
    monkeypatch.setattr(verify, "CodeRepo", lambda: graph)
    monkeypatch.setattr(verify, "schedule_code_trace", lambda **kw: graph.traces.append(kw))
    return graph


def check_sites(out):
    wire = out.model_dump(mode="json")
    assert "boundaries_more" not in wire
    assert wire["boundaries"] == [
        dict(owner="pay", path="src/pay.py", line=line, form=form, key=key, snippet=snippet)
        for line, form, key, snippet in [
            (15, "dynamic_import", "payments", '    importlib.import_module("payments")'),
            (16, "reflection", "run", '    getattr(obj, "run")'),
            (17, "keyed_dispatch", "paid", '    table["paid"]()'),
            (18, "computed_call", "", "    factory()()"),
        ]
    ]


@pytest.mark.parametrize("direction", ["callers", "callees"])
async def test_no_edges_keeps_sites_separate(intel, source, monkeypatch, direction):
    repo = _Repo()
    for name in ("call_misses_for_names", "scip_covered_paths", "live_call_misses_for_path"):
        setattr(source, name, getattr(repo, name))
    source.get_states = AsyncMock(return_value={"git_head": SHA})
    monkeypatch.setattr(intel, "CodeRepo", lambda: source)
    ask = CodeCallersInput(name="pay", include_ambiguous=False)
    answer = await getattr(intel, "handle_code_" + direction)(ask)
    assert answer.edges == []
    check_sites(answer)
    source.bodies.clear()
    compact = await intel.handle_code_callers(ask, compact=True)
    assert "boundaries" not in compact.model_dump() and not source.bodies
    overlay = PrOverlay(pr_number=5, head_sha="b" * 40, changed_paths=["src/pay.py"])
    monkeypatch.setattr(intel, "_pr_overlay", AsyncMock(return_value=overlay))
    overlaid = await getattr(intel, "handle_code_" + direction)(
        ask.model_copy(update={"pr_number": 5})
    )
    assert "boundaries" not in overlaid.model_dump() and not source.bodies


async def test_no_radius_lists_sites_but_the_summary_and_brief_skip_them(
    intel, source, monkeypatch
):
    repo = TableRepo()
    repo.seed = source.rows[-1]
    repo.indexed = {"src/pay.py"}
    repo.test_paths_named = AsyncMock(return_value=[])
    for name in (
        "symbols_by_ids",
        "state_generation",
        "functions_for_paths",
        "file_rows_for_paths",
    ):
        setattr(repo, name, getattr(source, name))
    repo.get_states = AsyncMock(return_value={"git_head": SHA})

    async def body(repo, org, ns, row, *, expected_commit):
        assert expected_commit == SHA
        source.bodies.append(row["symbol_id"])
        return source.sources[row["symbol_id"]]

    monkeypatch.setattr("server.code.app.symbol.flow.symbol_body", body)
    out = await table_impact(monkeypatch, repo, name="pay")
    assert out.verdict == "no_static_callers" and out.impacted_symbols == []
    check_sites(out)
    source.bodies.clear()
    for flags in (dict(summary_only=True), dict(check_unsearched=False)):
        out = await table_impact(monkeypatch, repo, name="pay", **flags)
        assert "boundaries" not in out.model_dump() and not source.bodies


async def test_verify_scans_a_missed_path_frontier_and_a_subject_without_callers(source):
    source.node("start", "    pay()")
    source.link("start", "pay")

    async def edges(org, ns, ids, *, direction, **kwargs):
        return source.edges if direction == "callees" and "start" in ids else []

    source.edges_for_symbols = edges
    ask = CodeVerifyInput(kind="reaches", subject="start", object="sink", depth=2)
    miss = await verify.handle_code_verify(ask)
    assert miss.verdict == "not_established" and not miss.evidence
    check_sites(miss)
    no_callers = await verify.handle_code_verify(CodeVerifyInput(kind="unused", subject="pay"))
    assert no_callers.reason == "no_caller_edges"
    check_sites(no_callers)
    source.bodies.clear()
    answer = await verify.handle_code_verify(ask.model_copy(update={"object": "pay"}))
    assert answer.verdict == "confirmed" and "boundaries" not in answer.model_dump()
    assert not source.bodies


async def test_boundary_reads_and_result_size_are_separately_bounded(source):
    for n in range(10):
        source.node(f"pay{n}", BODY)
    got = await boundaries.dispatch_boundaries(source, "o", "n", source.rows[1:], op="code.impact")
    assert sorted(source.bodies) == ["pay", "pay0", "pay1", "pay2"]
    assert len(got["boundaries"]) == got["boundaries_more"] == 8


async def test_untrusted_or_unstable_sources_cannot_supply_sites(source, monkeypatch):
    async def scan(*rows):
        return await boundaries.dispatch_boundaries(source, "o", "n", list(rows), op="code.callers")

    pay = source.rows[-1]
    source.node("private", BODY, path="private/other.py")
    source.node("old", BODY)
    source.rows[-1]["tier"] = "scip"
    source.stale.add("src/old.py")
    assert await scan(dict(pay, path="src/unrelated.py"), *source.rows[-2:]) == {}
    assert not source.bodies
    source.drift = True
    assert await scan(pay) == {} and source.bodies == ["pay"]
    source.drift = False
    source.bodies.clear()
    monkeypatch.setattr(boundaries, "pool_has_room", lambda _: False)
    assert await scan(pay) == {} and not source.bodies


async def test_deadline_or_failed_snapshot_preserves_the_empty_walk(source, monkeypatch):
    ask = CodeVerifyInput(kind="unused", subject="pay")
    source.state_generation = AsyncMock(side_effect=RuntimeError("unavailable"))
    failed = await verify.handle_code_verify(ask)
    assert failed.reason == "no_caller_edges" and "boundaries" not in failed.model_dump()
    monkeypatch.setattr(boundaries, "effective_budget_ms", lambda *_: 0)
    expired = await verify.handle_code_verify(ask)
    assert expired.reason == failed.reason and "boundaries" not in expired.model_dump()
    assert not source.bodies


async def test_verify_direct_miss_retains_the_claim_verdict_and_does_not_guess_the_key(
    source, monkeypatch
):
    source.node("other", "    table[key]()")
    monkeypatch.setattr(verify, "_subject_bodies", AsyncMock(return_value=([""], False)))
    ask = CodeVerifyInput(kind="calls", subject="other", object="sink")
    out = await verify.handle_code_verify(ask)
    assert out.reason == "no_edge_subject_unqualified" and not out.evidence
    [site] = out.boundaries
    assert site["key"] == "" and site["form"] == "keyed_dispatch" and site["line"] == 11


@pytest.mark.parametrize("compiler", [None, "pay", "compiler_pay"])
@pytest.mark.parametrize("change", ["moved", "revision", "unchanged"])
async def test_location_hints_stay_with_the_selected_extent(source, compiler, change):
    current = source.rows.pop()
    first = 100 if change == "moved" else 10
    selected = dict(
        current,
        start_line=first,
        end_line=first + 8,
        indexed_commit="b" * 40 if change == "revision" else SHA,
    )

    def definitions(row):
        if compiler is None:
            return [row]
        return [row, dict(row, tier="scip", symbol_id=compiler, end_line=row["start_line"])]

    source.rows.extend(definitions(selected))

    async def edges(*args, **kwargs):
        # The graph lookup and the optional body read can straddle an index update.
        source.rows[:] = definitions(current)
        return []

    source.edges_for_symbols = edges
    ask = CodeVerifyInput(kind="unused", subject=f"src/pay.py:{first + 1}")
    out = await verify.handle_code_verify(ask)
    assert out.reason == "no_caller_edges"
    if change == "unchanged":
        check_sites(out)
    else:
        assert "boundaries" not in out.model_dump() and not source.bodies


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("has_sites", [False, True])
async def test_only_a_published_hint_needs_the_second_read(
    source: Any, monkeypatch: pytest.MonkeyPatch, external: bool, has_sites: bool
) -> None:
    from server.code.app import shipments
    from server.code.domain.index.state import SHIPMENT_KEY

    node = "pay" if has_sites else "simple"
    if not has_sites:
        source.node(node)
    monkeypatch.setattr(shipments, "external", lambda *_: external)
    state = {"n": {"git_head": {"value": SHA}, SHIPMENT_KEY: {"value": "one"}}}
    clock = AsyncMock(return_value=(state, 1))
    monkeypatch.setattr(source, "state_with_clock", clock, raising=False)
    files = AsyncMock(wraps=source.file_rows_for_paths)
    source.file_rows_for_paths = files
    source.get_states = AsyncMock(wraps=source.get_states)
    response = await boundaries.dispatch_boundaries(
        source, "o", "n", [source.rows[-1]], op="code.callers"
    )
    assert source.bodies == [node]
    assert bool(response.get("boundaries")) == has_sites
    rounds = 2 if has_sites else 1
    assert source.generation == rounds
    assert source.get_states.await_count == (0 if external else rounds)
    assert files.await_count == rounds
    assert clock.await_count == (rounds if external else 0)


async def test_a_boundary_still_checks_the_final_shipment(
    source: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import shipments
    from server.code.domain.index.state import SHIPMENT_KEY

    monkeypatch.setattr(shipments, "external", lambda *_: True)
    clock = AsyncMock(
        side_effect=[
            ({"n": {"git_head": {"value": SHA}, SHIPMENT_KEY: {"value": value}}}, 1)
            for value in ("one", "two")
        ]
    )
    monkeypatch.setattr(source, "state_with_clock", clock, raising=False)
    response = await boundaries.dispatch_boundaries(
        source, "o", "n", [source.rows[-1]], op="code.callees"
    )
    assert source.bodies == ["pay"]
    assert response == {} and clock.await_count == 2


async def test_dispatch_name_is_a_source_hint_even_with_no_static_callers(source):
    source.node(
        "send", '    routes = {"fast": express, "slow": queue}\n    return routes["fast"](job)'
    )
    answer = await verify.handle_code_verify(CodeVerifyInput(kind="unused", subject="send"))
    assert answer.reason == "no_caller_edges"
    (site,) = answer.model_dump(mode="json")["boundaries"]
    assert site["owner"] == "send" and site["key"] == "fast" and site["line"] == 12
    assert site["selection"] == {"name": "express", "line": 11}
