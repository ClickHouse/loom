"""The ledger columns of a `live.query` answer's composite calls: the composite and its
digest, each part's status and milliseconds, and the count of each status, bounded; a row
of a call no check placed in a namespace keeps the counts alone."""

from __future__ import annotations

from typing import Any

from server.observability.event_args import project_result


def _call(name: str, parts: list[tuple[str, str, int]], **over: Any) -> dict[str, Any]:
    return {
        "id": name,
        "op": f"eng/composite/{name}",
        "status": "ok",
        "composite": {"name": name, "digest": name[0] * 64, "receipt": "r" * 64},
        "coverage": {
            "complete": True,
            "legs": [{"leg": f"part:{p}", "state": "searched", "hits": 1} for p, _, _ in parts],
        },
        "parts": [{"id": p, "kind": "search", "status": s, "elapsed_ms": ms} for p, s, ms in parts],
        **over,
    }


def _composite(out: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in out.items() if k.startswith("out_composite")}


def test_a_composite_call_names_its_digest_and_each_part() -> None:
    answer = {
        "calls": [
            _call("blocker_fixes", [("blockers", "ok", 12), ("fixes", "cut_off", 1500)]),
            {"id": "c1", "op": "eng/events/daily", "status": "ok", "row_count": 2},
            _call("weekly", [("rows", "ok", 3)]),
        ]
    }
    out = project_result(answer, op_name="live.query")
    assert _composite(out) == {
        "out_composite": f"blocker_fixes@{'b' * 12},weekly@{'w' * 12}",
        "out_composite_parts": "blockers=ok:12,fixes=cut_off:1500,rows=ok:3",
        "out_composite_part_states": "cut_off=1,ok=2",
    }
    # A composite call that answered an item is a find, as a live call with rows is.
    assert out["out_hits"] == "3"


def test_the_columns_are_bounded() -> None:
    calls = [_call(f"read{i}", [(f"part{j}", "ok", 7) for j in range(12)]) for i in range(6)]
    out = _composite(project_result({"calls": calls}, op_name="live.query"))
    assert out["out_composite"].count("@") == 4
    assert out["out_composite_parts"].count("=") == 32
    assert len(out["out_composite_parts"]) <= 512
    assert out["out_composite_part_states"] == "ok=72"
    long_ids = [_call("read", [("p" * 32 + str(j), "ok", 7) for j in range(32)])]
    shown = _composite(project_result({"calls": long_ids}, op_name="live.query"))
    assert len(shown["out_composite_parts"]) <= 512
    assert shown["out_composite_parts"].count("=") < 32


def test_an_unplaced_row_keeps_the_counts_alone() -> None:
    answer = {"calls": [_call("blocker_fixes", [("blockers", "ok", 12)])]}
    out = _composite(project_result(answer, op_name="live.query", names=False))
    assert out == {"out_composite_part_states": "ok=1"}


def test_a_refused_composite_call_names_the_composite_and_no_part() -> None:
    refused = _call("blocker_fixes", [], status="refused", reason="param_invalid")
    refused["parts"] = refused["coverage"] = None
    out = project_result({"calls": [refused]}, op_name="live.query")
    assert _composite(out) == {"out_composite": f"blocker_fixes@{'b' * 12}"}
    assert out.get("out_hits", "0") == "0"


def test_another_ops_answer_has_no_composite_columns() -> None:
    answer = {"calls": [_call("blocker_fixes", [("blockers", "ok", 12)])]}
    assert _composite(project_result(answer, op_name="knowledge.search")) == {}
