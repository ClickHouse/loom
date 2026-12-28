"""CH-free unit tests for bench/relied_on_set.py's pure core.

`pytest bench/test_relied_on_set.py` (bench/ is outside the default testpaths).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench import relied_on_set
from bench.relied_on_set import (
    NamespaceSet,
    _fetch_documents,
    _prior_days_in_force,
    dedupe_pairs,
    document_pairs,
    pair_traces,
    propensity_by_rank,
    read_queries,
    to_dataset,
)

T0 = datetime(2026, 9, 12, 9, 0, 0)


def _trace(q: str, keys: list[str], dt: int = 0, agent: str = "ask", shape: str = "s1") -> dict:
    return {
        "query": q,
        "returned_keys": keys,
        "ts": T0 + timedelta(seconds=dt),
        "agent": agent,
        "shape": shape,
    }


def _used(key: str, dt: int) -> dict:
    return {"memory_key": key, "ts": T0 + timedelta(seconds=dt)}


def test_a_trace_becomes_a_pair_when_a_returned_key_is_relied_on_inside_the_window() -> None:
    traces = [_trace("who owns the nightly build?", ["k1", "k2", "k3"])]
    used = [_used("k2", 5), _used("k9", 6)]  # k9 was not returned: not this retrieval's label
    pairs = pair_traces(traces, used, window_seconds=120)
    assert len(pairs) == 1
    assert pairs[0].relied_keys == ["k2"] and pairs[0].returned_keys == ["k1", "k2", "k3"]


def test_events_outside_the_window_or_before_the_trace_do_not_label_it() -> None:
    traces = [_trace("q", ["k1"])]
    assert pair_traces(traces, [_used("k1", -1)], window_seconds=120) == []
    assert pair_traces(traces, [_used("k1", 121)], window_seconds=120) == []
    assert len(pair_traces(traces, [_used("k1", 120)], window_seconds=120)) == 1


def test_blank_queries_and_empty_results_never_become_questions() -> None:
    traces = [_trace("", ["k1"]), _trace("q", [])]
    assert pair_traces(traces, [_used("k1", 1)]) == []


def test_min_relied_and_returned_order_are_kept() -> None:
    traces = [_trace("q", ["a", "b", "c"])]
    used = [_used("c", 1), _used("a", 2)]
    (p,) = pair_traces(traces, used, min_relied=2)
    assert p.relied_keys == ["a", "c"]  # returned order, not event order
    assert pair_traces(traces, used, min_relied=3) == []


def test_dedupe_unions_gold_across_repeats_of_the_same_query() -> None:
    pairs = pair_traces(
        [_trace("q", ["a", "b"], 0), _trace("q", ["a", "b"], 300)],
        [_used("a", 1), _used("b", 301)],
    )
    assert len(pairs) == 2
    (d,) = dedupe_pairs(pairs)
    assert d.relied_keys == ["a", "b"] and d.ts == T0


def test_dataset_has_the_retrieval_recall_shape_and_provenance() -> None:
    pairs = pair_traces(
        [_trace("q1", ["a", "b"]), _trace("q2", ["c"])],
        [_used("a", 1), _used("c", 2)],
    )
    ds = to_dataset(
        NamespaceSet("o", "ns", pairs),
        instrument={"embedding_models": ["e"]},
        window_seconds=120,
        days=7,
    )
    assert ds["org"] == "o" and ds["namespace"] == "ns"
    assert [q["gold_keys"] for q in ds["questions"]] == [["a"], ["c"]]
    assert all(set(q) >= {"query", "gold_keys", "note"} for q in ds["questions"])
    assert ds["_built"]["window_seconds"] == 120 and ds["_built"]["embedding_models"] == ["e"]
    assert "lower bound" in ds["_caveat"]
    assert ds["_label_shapes"] == ["s1"] and all(q["shape"] == "s1" for q in ds["questions"])


def test_a_pair_remembers_the_rank_each_relied_key_was_shown_at() -> None:
    (p,) = pair_traces([_trace("q", ["a", "b", "c"])], [_used("c", 1), _used("a", 2)])
    assert p.shown_ranks == {"a": 1, "c": 3}
    # dedupe keeps the BEST rank a key was ever shown at and unions the rest
    pairs = pair_traces(
        [_trace("q", ["x", "a"], 0), _trace("q", ["a", "b"], 300)],
        [_used("a", 1), _used("b", 301), _used("a", 302)],
    )
    (d,) = dedupe_pairs(pairs)
    assert d.shown_ranks == {"a": 1, "b": 2}  # "a": rank 2 in the first trace, 1 in the second


def test_propensity_curve_counts_every_labelled_trace_once() -> None:
    pairs = pair_traces(
        [_trace("q1", ["a", "b"], 0), _trace("q2", ["c", "d"], 10), _trace("q3", ["e", "f"], 20)],
        [_used("a", 1), _used("c", 11), _used("e", 21), _used("f", 22)],
    )
    # rank 1 relied on in 3/3 traces, rank 2 in 1/3
    assert propensity_by_rank(pairs) == {"1": 1.0, "2": 0.3333}
    ds = to_dataset(
        NamespaceSet("o", "n", dedupe_pairs(pairs)),
        instrument={},
        window_seconds=120,
        days=1,
        propensity=propensity_by_rank(pairs),
    )
    assert ds["_propensity_by_rank"] == {"1": 1.0, "2": 0.3333}
    q3 = next(q for q in ds["questions"] if q["query"] == "q3")
    assert q3["gold_shown_ranks"] == {"e": 1, "f": 2}


def _served(run: str, keys: list[str], ns: str = "kb", dt: int = 0) -> dict:
    return {
        "namespace": ns,
        "run_id": run,
        "served_at": T0 + timedelta(seconds=dt),
        "agent": "ask",
        "returned_keys": keys,
    }


def _credited(run: str, keys: list[str], ns: str = "kb") -> dict:
    return {"namespace": ns, "run_id": run, "relied_keys": keys}


def test_a_run_becomes_a_document_pair_when_it_credited_a_document_it_was_served() -> None:
    queries = {"r1": "what is the refund window?", "r2": "who approves refunds?"}
    served = [
        _served("r1", ["kb://acme/a.md", "kb://acme/b.md", "kb://acme/c.md"]),
        _served("r2", ["kb://acme/d.md"], dt=5),
    ]
    # r1 credited two documents it was served and one it was not; r2 credited none.
    credited = [_credited("r1", ["kb://acme/c.md", "kb://acme/a.md", "kb://acme/x.md"])]
    by_ns, dropped = document_pairs(queries, served, credited)
    [pair] = by_ns["kb"]
    assert pair.query == "what is the refund window?"
    # Gold in served order, with no shown ranks: a receipt holds none.
    assert pair.relied_keys == ["kb://acme/a.md", "kb://acme/c.md"]
    assert pair.returned_keys == ["kb://acme/a.md", "kb://acme/b.md", "kb://acme/c.md"]
    assert pair.shown_ranks == {}
    assert dropped == 1


def test_a_document_pair_needs_a_question_and_min_relied_credits() -> None:
    served = [_served("r1", ["kb://acme/a.md"]), _served("r2", ["kb://acme/a.md"])]
    credited = [_credited("r1", ["kb://acme/a.md"]), _credited("r2", ["kb://acme/a.md"])]
    # r2 asked nothing the file records.
    by_ns, _ = document_pairs({"r1": "what is the refund window?"}, served, credited)
    assert [p.query for p in by_ns["kb"]] == ["what is the refund window?"]
    assert document_pairs({"r1": "q"}, served, credited, min_relied=2)[0] == {}
    # A credit in a namespace the run was never served in is dropped.
    _, dropped = document_pairs({"r1": "q"}, served, [_credited("r1", ["kb://acme/a.md"], "hr")])
    assert dropped == 1


def test_a_document_question_names_the_gold_a_run_that_did_not_ask_it_credited() -> None:
    """Fails when the asking runs' own credits read as credits elsewhere, so a citation
    prior's lift would be read again on the label it counts."""
    queries = {"r1": "refund window?", "r2": "refund window?", "r3": "who approves?"}
    served = [
        _served("r1", ["kb://acme/a.md", "kb://acme/b.md", "kb://acme/d.md"]),
        _served("r2", ["kb://acme/a.md", "kb://acme/c.md"], dt=5),
        _served("r3", ["kb://acme/c.md"], dt=9),
    ]
    credited = [
        _credited("r1", ["kb://acme/a.md", "kb://acme/b.md", "kb://acme/d.md"]),
        _credited("r2", ["kb://acme/a.md", "kb://acme/c.md"]),
        _credited("r3", ["kb://acme/c.md"]),
    ]
    # The runs that credited each document within the prior's window. a: the two runs
    # that asked it; b: r1 and a run outside the file; c: r2 and r3, which asked another
    # question; d: r1 alone, since the other run's credit is older than the window.
    runs = {
        ("kb", "kb://acme/a.md"): {"r1", "r2"},
        ("kb", "kb://acme/b.md"): {"r1", "r9"},
        ("kb", "kb://acme/c.md"): {"r2", "r3"},
        ("kb", "kb://acme/d.md"): {"r1"},
    }
    by_ns, _ = document_pairs(queries, served, credited, crediting_runs=runs)
    assert [p.credited_elsewhere for p in by_ns["kb"]] == [
        ["kb://acme/b.md"],
        ["kb://acme/c.md"],
        ["kb://acme/c.md"],
    ]
    # The asking run r2's own credit of e, older than --days but within the prior's
    # window, is no credit elsewhere.
    late, _ = document_pairs(
        {"r1": "q", "r2": "q"},
        [_served("r1", ["kb://acme/e.md"])],
        [_credited("r1", ["kb://acme/e.md"])],
        crediting_runs={("kb", "kb://acme/e.md"): {"r1", "r2"}},
    )
    assert late["kb"][0].credited_elsewhere == []
    [refund, who] = dedupe_pairs(by_ns["kb"])
    assert refund.relied_keys == [
        "kb://acme/a.md",
        "kb://acme/b.md",
        "kb://acme/d.md",
        "kb://acme/c.md",
    ]
    assert refund.credited_elsewhere == ["kb://acme/b.md", "kb://acme/c.md"]
    assert who.credited_elsewhere == ["kb://acme/c.md"]
    ds = to_dataset(
        NamespaceSet("acme", "kb", [refund, who]),
        instrument={"kind": "document"},
        window_seconds=0,
        days=7,
        kind="document",
    )
    assert [q["gold_credited_elsewhere"] for q in ds["questions"]] == [
        ["kb://acme/b.md", "kb://acme/c.md"],
        ["kb://acme/c.md"],
    ]


async def test_the_runs_crediting_gold_are_read_within_the_priors_window() -> None:
    """Fails when other runs' credits are read over another window than the prior's, so a
    credit the prior no longer counts reads as gold credited elsewhere."""
    reads: list[tuple[str, dict]] = []

    class FakeCH:
        async def query_all(self, sql: str, params: dict) -> list[dict]:
            reads.append((sql, params))
            if "read_receipts" in sql:
                return [_served("r1", ["kb://acme/a.md"])]
            if "groupUniqArray(run_id)" in sql:
                return [{"namespace": "kb", "item_key": "kb://acme/a.md", "runs": ["r1", "r2"]}]
            return [_credited("r1", ["kb://acme/a.md"])]

        async def query_one(self, sql: str) -> dict:
            return {"ch_version": "25.8"}

    fetched = await _fetch_documents("acme", None, 7, ["r1"], FakeCH(), prior_days=190)
    assert fetched.crediting_runs == {("kb", "kb://acme/a.md"): {"r1", "r2"}}
    sql, params = reads[-1]
    assert "ts >= now() - toIntervalDay({prior_days:UInt16})" in sql
    assert params["prior_days"] == 190


async def test_the_priors_window_defaults_to_the_deployments_stored_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the default window is this process's started-with value, while a stored
    override of the LIVE setting makes a server's prior read a longer one."""
    from server.core import settings_overrides as so
    from server.settings import settings

    for name, fresh in (("_applied", {}), ("_started_with", {}), ("_derived", set())):
        monkeypatch.setattr(so, name, fresh)
    monkeypatch.setattr(so, "_warned", set())
    monkeypatch.setattr(so, "_adopted", False)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")  # overrides in ClickHouse
    monkeypatch.setattr(settings, "retention_read_receipts_days", 190)

    class FakeCH:
        async def query_all(self, sql: str) -> list[dict]:
            assert "runtime_overrides" in sql
            key = json.dumps(["retention_read_receipts_days"])
            return [{"kind": so.KIND, "key": key, "value": "365", "deleted": 0, "version": 1}]

    assert await _prior_days_in_force(FakeCH()) == 365


def test_the_queries_file_keeps_the_last_question_of_each_run(tmp_path: Path) -> None:
    path = tmp_path / "runs.jsonl"
    path.write_text(
        '{"run_id": "r1", "query": "first"}\n'
        "\n"
        '{"run_id": "r1", "query": " second "}\n'
        '{"run_id": "r2", "query": ""}\n'
        '{"query": "no run"}\n'
    )
    assert read_queries(path) == {"r1": "second"}


def test_a_document_dataset_says_its_gold_is_credits() -> None:
    by_ns, _ = document_pairs(
        {"r1": "q"}, [_served("r1", ["kb://acme/a.md"])], [_credited("r1", ["kb://acme/a.md"])]
    )
    ds = to_dataset(
        NamespaceSet("acme", "kb", by_ns["kb"]),
        instrument={"kind": "document"},
        window_seconds=0,
        days=7,
        kind="document",
    )
    assert "credited" in ds["_about"] and "--kind document" in ds["_about"]
    assert ds["questions"][0]["gold_keys"] == ["kb://acme/a.md"]


def test_each_kind_writes_to_its_own_directory_unless_one_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both kinds name a namespace's file alike, so a document run never overwrites the
    memory sets."""
    out_dirs: list[str] = []

    async def main_async(args: Any) -> int:
        out_dirs.append(args.out_dir)
        return 0

    monkeypatch.setattr(relied_on_set, "main_async", main_async)
    relied_on_set.main(["--org", "acme"])
    relied_on_set.main(["--org", "acme", "--kind", "document", "--queries", "runs.jsonl"])
    relied_on_set.main(["--org", "acme", "--kind", "document", "--queries", "q", "--out-dir", "x"])
    assert out_dirs == ["bench/datasets/relied_on", "bench/datasets/relied_on_documents", "x"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
