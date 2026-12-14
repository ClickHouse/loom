"""The entity test of `namespace.summary` and `memory.outline`
(`server.memory.app.graph_entities`): which candidates its second read asks about."""

from __future__ import annotations

from typing import Any

from server.memory.app import graph_entities
from server.observability import metrics
from tests.unit.ch_fake import namespace_identity


class _Hops:
    """Answers each statement of the entity test with the next list of rows, and keeps
    the entities each was sent."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.frontiers: list[list[str]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.frontiers.append(list(params["frontier"]))
        return self.answers.pop(0)


async def test_the_second_read_asks_only_about_the_entities_the_first_left_open(
    monkeypatch,
) -> None:
    # Fails when one candidate the first read cannot decide sends every candidate to
    # the statement that tests every pair, or when a short row names its entity.
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))
    ch = _Hops(
        [
            {"src": "alice", "short": 0},
            {"src": "zed", "short": 1},
            {"src": "yan", "short": 1},
        ],
        [{"src": "yan"}],
    )
    named = await graph_entities._named(
        ch, "memory.outline", "o", "n", ["zed", "alice", "yan", "x"]
    )
    assert named == {"alice", "yan"}
    assert ch.frontiers == [["zed", "alice", "yan", "x"], ["yan", "zed"]]
    assert counted == ["memory.outline"]


async def test_a_first_read_that_decides_every_entity_is_the_only_read(monkeypatch) -> None:
    # Fails when the entity test reads twice with no candidate left open.
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))
    ch = _Hops([{"src": "alice", "short": 0}])
    assert await graph_entities._named(ch, "namespace.summary", "o", "n", ["alice", "bob"]) == {
        "alice"
    }
    assert ch.frontiers == [["alice", "bob"]] and counted == []
    assert await graph_entities._named(ch, "namespace.summary", "o", "n", []) == set()


async def test_hubs_list_a_cluster_once_with_its_names_degrees_summed(monkeypatch) -> None:
    # Fails when two names of one cluster are two hubs, a hidden name is a hub, or the
    # ranking is read only as deep as the answer, so a member past it adds nothing.
    asked: list[int] = []
    ranked = [
        {"entity": "ada", "degree": 5},
        {"entity": "todo", "degree": 4},
        {"entity": "babbage", "degree": 3},
        {"entity": "ada lovelace", "degree": 2},
    ]

    class _Ranking:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append(params["lim"])
            return ranked

    async def resolved(*_a: Any, **_k: Any) -> Any:
        return namespace_identity({"ada lovelace": "ada"}, hidden=["todo"])

    async def unrelinked(*_a: Any) -> bool:
        return False

    monkeypatch.setattr(graph_entities.graph_support, "applies", unrelinked)
    monkeypatch.setattr(graph_entities.identity, "resolve_stored", resolved)
    hubs = await graph_entities.hubs(_Ranking(), org="o", namespace="n", limit=2)
    assert hubs == [{"entity": "ada", "degree": 7}, {"entity": "babbage", "degree": 3}]
    assert asked == [6]
