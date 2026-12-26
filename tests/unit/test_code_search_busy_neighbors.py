"""High-degree calls found on the second hop leave verified connectors usable."""

from __future__ import annotations

import pytest

from server.code.app.search import connectivity as graph
from tests.unit.test_code_search_connectivity import _ORDER, _Repo, _row, _run, _site, _state


@pytest.mark.parametrize("direction", ["callers", "callees"])
@pytest.mark.parametrize("method", ["support", "pagerank", "weighted"])
async def test_second_hop_samples_a_busy_neighbor_in_either_direction(direction, method):
    repo = _Repo()
    # A second-hop helper has more than one page of callers or callees. Its
    # unrelated leaf calls must not hide the path between the two matches.
    repo.sites += [_site("handler", "busy")]
    for i in range(32 if direction == "callers" else 33):
        name = f"leaf{i}"
        repo.sites.append(_site(name, "busy") if direction == "callers" else _site("busy", name))
    for _ in range(2):
        st = _state()
        units = await _run(repo, st, method=method)
        assert [u.symbol for u in units] == ["handler", "writer", "check", "noise"]
        assert units[2].via == "connectivity" and units[2].fan_in == 11
        assert st.work["connectivity_" + method] == st.work["connectivity_sampled"] == 1
        # The busy function keeps its seed link and 31 other neighbors.
        assert st.work["connectivity_nodes"] == 35
        assert st.work["connectivity_edges"] == 34
        assert st.result.partial_reason == "connectivity: neighbors sampled"
        assert st.result.epistemic == "partial"
        repo.sites.reverse()
    assert len(repo.calls) == 8


def _many_sites(target):
    # Each caller has four distinct call sites but contributes only one neighbor.
    return [dict(_site(f"leaf{i // 4}", target), line=1 + i % 4) for i in range(32)]


async def test_repeated_calls_still_disclose_the_cut_and_keep_the_other_direction():
    repo, st = _Repo(), _state()
    repo.sites = [_site("handler", "start"), _site("end", "writer")]
    repo.sites.extend(_many_sites("start"))
    repo.sites += [_site("start", "bridge", "scip"), _site("bridge", "end")]
    units = await _run(repo, st)
    assert "bridge" in {u.symbol for u in units}
    assert st.result.partial_reason == "connectivity: neighbors sampled"
    assert st.work["connectivity_compiler"] == 1
    assert st.work["connectivity_sampled"] == 1
    assert len(repo.calls) == 4


@pytest.mark.parametrize("invalid", ["outside", "stale", "compiler", "site budget", "node budget"])
async def test_second_hop_sampling_cannot_waive_the_other_checks(monkeypatch, invalid):
    repo, st = _Repo(), _state()
    repo.sites.extend(_many_sites("check"))
    if invalid == "outside":
        repo.rows["check"] = _row("check", "outside/check.py")
    elif invalid == "stale":
        repo.sites[-1]["indexed_commit"] = "a" * 40
    elif invalid == "compiler":
        repo.sites[-1]["tier"] = "scip"
        repo.stale.add("src/leaf7.py")
    elif invalid == "site budget":
        monkeypatch.setattr(graph, "_MAX_SITES", 10)
    else:
        monkeypatch.setattr(graph, "_MAX_NODES", 3)
    units = await _run(repo, st, prefix="src/")
    assert [u.symbol for u in units] == _ORDER
    if invalid == "outside":
        assert not st.result.partial and len(repo.calls) == 2
    else:
        expected = {
            "stale": "stale call",
            "compiler": "stale compiler index",
            "site budget": "edge limit",
            "node budget": "node limit",
        }
        assert st.result.partial_reason == "connectivity: " + expected[invalid]
    assert not repo.stats_calls


async def test_only_visible_neighbors_can_supply_candidates_from_a_sample():
    repo, st = _Repo(), _state()
    repo.sites.extend(_many_sites("check"))
    repo.rows["leaf0"] = _row("leaf0", "outside/leaf0.py")
    for site in repo.sites:
        if site["from_symbol_id"] == "leaf0":
            site["path"] = "outside/leaf0.py"
    units = await _run(repo, st, prefix="src/")
    names = {u.symbol for u in units}
    assert "leaf1" in names and "leaf0" not in names
    assert st.work["connectivity_edges"] == 9
    assert st.result.partial_reason == "connectivity: neighbors sampled"
