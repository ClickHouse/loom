"""A composite call of a `live.query` answer as the projection of a read reads it: a find
when a part answered an item, as a live call is when it answered rows, and no find when
it was refused."""

from __future__ import annotations

from typing import Any

from server.observability.event_args import project_result


def _call(name: str, parts: list[str], **over: Any) -> dict[str, Any]:
    return {
        "id": name,
        "op": f"eng/composite/{name}",
        "status": "ok",
        "composite": {"name": name, "digest": name[0] * 64, "receipt": "r" * 64},
        "coverage": {
            "complete": True,
            "legs": [{"leg": f"part:{p}", "state": "searched", "hits": 1} for p in parts],
        },
        "parts": [{"id": p, "kind": "search", "status": "ok", "elapsed_ms": 3} for p in parts],
        **over,
    }


def test_a_composite_call_that_answered_an_item_is_a_find() -> None:
    answer = {
        "calls": [
            _call("blocker_fixes", ["blockers", "fixes"]),
            {"id": "c1", "op": "eng/events/daily", "status": "ok", "row_count": 2},
            _call("weekly", ["rows"]),
        ]
    }
    out = project_result(answer, op_name="live.query")
    assert out["out_hits"] == "3"
    # The projection names no composite: a `live.query` row keeps its measurements alone.
    assert not [k for k in out if k.startswith("out_composite")]


def test_a_refused_composite_call_is_no_find() -> None:
    refused = _call("blocker_fixes", [], status="refused", reason="param_invalid")
    refused["parts"] = refused["coverage"] = None
    assert project_result({"calls": [refused]}, op_name="live.query").get("out_hits", "0") == "0"
