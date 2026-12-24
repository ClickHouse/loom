"""The `labelled_output` lister alone: one item per run, target and label set of a label
namespace's rows in a target that asks for review, for a holder of its declassify role;
one per run with a Declared complete write since its last review, for the target's admins
and declassify-role holders, a run of '' included; nothing for anyone else, for a caller
under the bot rules or for a target that does not ask."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.memory.app import declassify, labelled_list
from server.memory.store import declassify as store
from server.operations.base import Role

SINCE = datetime(2026, 1, 2)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "reach": {},
        "names": ReviewNames(
            label_namespaces=frozenset({"legal"}),
            shadowed=frozenset({"team"}),
            review=frozenset({"team"}),
        ),
        "waiting": {},
        "declared": [],
        "groups": [],
    }

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return state["reach"].get((ns, role), False)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def review_names(org: str) -> ReviewNames:
        return state["names"]

    async def sets_naming(org: str, entries: Any) -> dict[str, dict[int, tuple[str, ...]]]:
        return {"team~derived": {7: ("legal#0",)}}

    async def waiting_runs(org: str, sets: Any) -> dict[Any, datetime]:
        assert sets == {"team~derived": [7]}
        return {("team~derived", run, set_id): at for (run, set_id), at in state["waiting"].items()}

    async def declared_runs(org: str, targets: Any, **kw: Any) -> list[Any]:
        assert list(targets) == ["team"]
        return [("team", run, at) for run, at in state["declared"]]

    for module in (labelled_list, declassify):
        monkeypatch.setattr(module.authz, "row_reach", row_reach)
    monkeypatch.setattr(labelled_list, "is_bot", lambda: state.get("bot", False))
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "review_names", review_names)
    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "waiting_runs", waiting_runs)
    monkeypatch.setattr(store, "declared_runs", declared_runs)
    return state


async def _items(namespace: str) -> list[tuple[str, str, str]]:
    total, capped, entries = await labelled_list.labelled_outputs_waiting(
        "acme", namespace, 50, None
    )
    assert (total, capped) == (len(entries), False)
    return [(e.target_kind, e.target_key, e.ref) for e in entries]


async def test_nothing_without_the_role(world: dict[str, Any]) -> None:
    world["waiting"] = {("r1", 7): SINCE}
    world["reach"][("legal", Role.VIEWER)] = True
    world["reach"][("team", Role.VIEWER)] = True
    assert await _items("legal") == []


async def test_one_item_per_run_target_and_set(world: dict[str, Any]) -> None:
    world["waiting"] = {("r1", 7): SINCE}
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    total, _, entries = await labelled_list.labelled_outputs_waiting("acme", "legal", 50, None)
    assert total == 1
    (entry,) = entries
    assert (entry.kind, entry.target_kind, entry.target_key, entry.ref, entry.label) == (
        "labelled_output",
        "labelled_rows",
        "team",
        "r1",
        "r1",
    )
    assert (entry.agent, entry.revision, entry.state, entry.waiting_since) == (
        "-",
        None,
        "waiting",
        SINCE,
    )


async def test_a_target_that_does_not_ask_adds_nothing(world: dict[str, Any]) -> None:
    world["waiting"] = {("r1", 7): SINCE}
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["names"] = ReviewNames(
        label_namespaces=frozenset({"legal"}), shadowed=frozenset({"team"})
    )
    assert await _items("legal") == []


async def test_declared_complete_runs_go_to_the_targets_admins(world: dict[str, Any]) -> None:
    world["declared"] = [("r2", SINCE)]
    world["reach"][("team", Role.VIEWER)] = True
    assert await _items("team") == []
    world["reach"][("team", Role.ADMIN)] = True
    assert await _items("team") == [("declared_complete", "team", "r2")]
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}), review=frozenset())
    assert await _items("team") == []


async def test_a_run_of_no_run_is_one_item_too(world: dict[str, Any]) -> None:
    world["declared"] = [("", SINCE)]
    world["reach"][("team", Role.ADMIN)] = True
    assert await _items("team") == [("declared_complete", "team", "")]


async def test_a_caller_under_the_bot_rules_reviews_nothing(world: dict[str, Any]) -> None:
    world["waiting"] = {("r1", 7): SINCE}
    world["declared"] = [("r2", SINCE)]
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
        world["reach"][(ns, Role.ADMIN)] = True
    assert await _items("team") == [("declared_complete", "team", "r2")]
    world["bot"] = True
    assert await _items("team") == [] and await _items("legal") == []


class _Client:
    def __init__(self) -> None:
        self.seen: list[tuple[str, dict[str, Any], bool]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.seen.append((sql, params, store.ch.sequential_reads_active()))
        return []


async def test_the_runs_statement_reads_by_the_targets_and_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    await store.declared_runs("acme", ["team", "ops"], bound=SINCE, cap=5)
    ((sql, params, sequential),) = client.seen
    assert "namespace IN {targets:Array(String)}" in sql and "ts >= {bound:DateTime64(3)}" in sql
    assert "JSONExtractBool(subject, 'reviewed')" in sql and "USING (namespace, run)" in sql
    assert "LIMIT {cap:UInt32} BY target" in sql
    assert (params["targets"], sequential) == (["ops", "team"], True)


async def test_the_waiting_runs_of_every_shadow_are_one_statement_a_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    await store.waiting_runs("acme", {"team~derived": [7], "ops~derived": [9], "hr~derived": []})
    assert len(client.seen) == len(store.TABLES)
    for sql, params, sequential in client.seen:
        assert "GROUP BY namespace, run, label_set_id" in sql and sequential
        assert (params["shadows"], params["sets"]) == (["ops~derived", "team~derived"], [7, 9])
