"""A links read's ledger row: its knobs and how many relations it named, never a name, an
address or the cursor; the depth its graph reached and its nodes."""

from __future__ import annotations

from server.observability.event_args import project_args, project_result


def test_a_links_request_keeps_its_knobs_and_counts_its_relations() -> None:
    args = project_args(
        {
            "source_uri": "docs/a.md",
            "links": {
                "relations": ["fixes", "mentions"], "direction": "out", "limit": 50,
                "depth": 2, "cursor": "secret-cursor", "derived": True,
            },
        }
    )  # fmt: skip
    assert args["links"] == "depth=2,direction=out,limit=50,relations=2"
    assert "fixes" not in str(args) and "secret-cursor" not in str(args)
    assert project_args({"links": {}})["links"] == "default"
    assert "links" not in project_args({"links": "text"})


def test_a_graph_reports_its_depth_and_nodes() -> None:
    answer = {
        "found": True,
        "graph": {
            "nodes": [
                {"address": "a", "hop": 0},
                {"address": "b", "hop": 1},
                {"address": "c", "hop": 1},
            ],
            "edges": [],
        },
    }
    out = project_result(answer, op_name="knowledge.get")
    assert (out["out_links_depth"], out["out_links_nodes"]) == ("1", "3")
    assert "out_links_nodes" not in project_result({"found": True}, op_name="knowledge.get")
    assert "out_links_nodes" not in project_result(answer, op_name="knowledge.search")
