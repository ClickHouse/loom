"""A links read's ledger row, a search's `expand.links` too: its knobs and how many
relations it named, never a name, an address or the cursor; the depth its graph reached
and its nodes."""

from __future__ import annotations

from typing import Any

from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeSearchInput
from server.observability.event_args import project_args, project_result


def _args(raw: dict[str, Any]) -> dict[str, str]:
    """The ledger map of a `knowledge.get` call sending `raw`."""
    return project_args(raw, KnowledgeGetInput)


def test_a_links_request_keeps_its_knobs_and_counts_its_relations() -> None:
    args = _args(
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
    assert _args({"links": {}})["links"] == "default"
    assert "links" not in _args({"links": "text"})


def test_a_knob_sent_with_a_value_the_request_refuses_is_left_out() -> None:
    """Fails when a knob is kept as sent: a refused request's address or other text in
    `direction` or `authority` would reach the ledger row."""
    args = _args(
        {
            "links": {
                "authority": "https://example.com/private", "direction": ["out"],
                "depth": "docs/a.md", "limit": True,
            },
        }
    )  # fmt: skip
    assert args["links"] == "default"
    assert _args({"links": {"authority": "all", "depth": 3}})["links"] == "authority=all,depth=3"


def test_a_search_expand_keeps_its_links_knobs() -> None:
    def search(raw: dict[str, Any]) -> dict[str, str]:
        return project_args(raw, KnowledgeSearchInput)

    args = search({"query": "q", "expand": {"links": {"relations": ["fixes"], "authority": "all"}}})
    assert args["expand"] == "authority=all,relations=1"
    assert "fixes" not in str(args)
    assert search({"expand": {"links": {}}})["expand"] == "default"
    assert "expand" not in search({"expand": {}})
    assert "expand" not in search({"expand": "links"})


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
