"""The `labelled_output` lister alone: one item per run and target of a label namespace's
rows in a target that asks for review, for a holder of its declassify role, whatever label
sets hold the namespace;
one per run with a Declared complete write since its last review, for the target's admins
and declassify-role holders, a run of '' included; nothing for anyone else, for a caller
under the bot rules or for a target that does not ask. The backlog counts the items the
lister lists, whoever reviews them: none for a set of a person's entry alone or of an
earlier incarnation's. The label sets are read for the review targets' shadows alone, and
a read at its bound answers `capped`, as does a cut of the org's review names, whose read
takes a shadow's person entries as one."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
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
        "sets": {7: ("legal#0",)},
        "incarnation": {},
        "waiting": {},
        "declared": [],
        "groups": [],
    }

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return state["reach"].get((ns, role), False)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(incarnation=state["incarnation"].get(n, 0)) for n in names}

    async def settings_of(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def review_names(org: str) -> ReviewNames:
        return state["names"]

    async def sets_naming(
        org: str, entries: Any, *, shadows: Any = None
    ) -> tuple[dict[str, dict[int, tuple[str, ...]]], bool]:
        state["shadows_read"] = sorted(shadows)
        held = {i: e for i, e in state["sets"].items() if set(e) & set(entries)}
        found = {"team~derived": held} if held and "team~derived" in shadows else {}
        return found, state.get("sets_cut", False)

    async def waiting_runs(org: str, sets: Any) -> tuple[dict[Any, datetime], bool]:
        read = set(sets.get("team~derived", ()))
        found = {
            ("team~derived", run, set_id): at
            for (run, set_id), at in state["waiting"].items()
            if set_id in read
        }
        return found, state.get("waiting_capped", False)

    async def declared_runs(org: str, targets: Any, **kw: Any) -> tuple[list[Any], bool]:
        assert list(targets) == ["team"]
        return [("team", run, at) for run, at in state["declared"]], False

    for module in (labelled_list, declassify):
        monkeypatch.setattr(module.authz, "row_reach", row_reach)
    monkeypatch.setattr(labelled_list, "is_bot", lambda: state.get("bot", False))
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "settings_of", settings_of)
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


async def test_one_item_per_run_and_target(world: dict[str, Any]) -> None:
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


async def test_a_run_under_two_sets_of_the_namespace_is_one_item_waiting_since_the_older(
    world: dict[str, Any],
) -> None:
    world["sets"] = {7: ("legal#0",), 8: ("eng#0", "legal#0"), 9: ("eng#0",)}
    world["waiting"] = {("r1", 7): SINCE, ("r1", 8): datetime(2026, 1, 1), ("r2", 9): SINCE}
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    total, _, entries = await labelled_list.labelled_outputs_waiting("acme", "legal", 50, None)
    assert total == 1
    assert [(e.target_key, e.ref, e.waiting_since) for e in entries] == [
        ("team", "r1", datetime(2026, 1, 1))
    ]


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


async def test_a_waiting_read_at_its_bound_answers_capped(world: dict[str, Any]) -> None:
    world["reach"].update({("legal", Role.VIEWER): True, ("legal", Role.ADMIN): True})
    world["reach"][("team", Role.VIEWER)] = True
    world["waiting"] = {("r1", 7): SINCE}
    world["waiting_capped"] = True
    total, capped, entries = await labelled_list.labelled_outputs_waiting("acme", "legal", 50, None)
    assert (total, capped, len(entries)) == (1, True, 1)


async def test_a_label_set_read_at_its_bound_answers_capped(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    world["reach"].update({("legal", Role.VIEWER): True, ("legal", Role.ADMIN): True})
    world["reach"][("team", Role.VIEWER)] = True
    world["waiting"] = {("r1", 7): SINCE}
    world["sets_cut"] = True
    total, capped, _ = await labelled_list.labelled_outputs_waiting("acme", "legal", 50, None)
    assert (total, capped) == (1, True)
    with caplog.at_level("INFO", logger=labelled_list.log.name):
        assert await labelled_list.backlog("acme") == (1, SINCE)
    assert "counted to its read bound" in caplog.text


async def test_a_cut_of_the_review_names_answers_capped(world: dict[str, Any]) -> None:
    world["waiting"] = {("r1", 7): SINCE}
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["names"] = replace(world["names"], cut=True)
    total, capped, _ = await labelled_list.labelled_outputs_waiting("acme", "legal", 50, None)
    assert (total, capped) == (1, True)


async def test_the_review_names_take_a_shadows_people_as_one_entry_and_say_when_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However many people a shadow's sets name, they take one place of the read's bound,
    and a shadow whose sets name only people still names its target."""
    rows = [
        {"namespace": "ops~derived", "entry": "user:"},
        {"namespace": "team~derived", "entry": "legal#0"},
    ]
    client = _Client(rows)

    async def org_state(org: str) -> Any:
        return SimpleNamespace(settings={})

    monkeypatch.setattr(namespace_labels.ch, "get_client", lambda: client)
    monkeypatch.setattr(namespace_labels.pg, "enabled", lambda: False)
    monkeypatch.setattr(namespace_labels, "_state", org_state)
    names = await namespace_labels._load_review("acme")
    assert (names.label_namespaces, names.shadowed, names.cut) == (
        {"legal"},
        {"ops", "team"},
        False,
    )
    ((sql, _, sequential),) = client.seen
    assert "arrayMap(e -> if(startsWith(e, 'user:'), 'user:', e), input_namespaces)" in sql
    assert sequential
    assert "starts_with(e.name, 'user:') THEN 'user:'" in namespace_labels._NAMES_PG
    client.answer = rows * namespace_labels.REVIEW_NAMES_MAX
    assert (await namespace_labels._load_review("acme")).cut


async def test_the_backlog_reads_the_label_sets_of_the_review_shadows_alone(
    world: dict[str, Any],
) -> None:
    world["names"] = replace(world["names"], shadowed=frozenset({"team", "ops"}))
    world["waiting"] = {("r1", 7): SINCE}
    assert await labelled_list.backlog("acme") == (1, SINCE)
    assert world["shadows_read"] == ["team~derived"]


class _Client:
    def __init__(self, answer: list[dict[str, Any]] | None = None) -> None:
        self.seen: list[tuple[str, dict[str, Any], bool]] = []
        self.answer = answer or []

    async def query_all(self, sql: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.seen.append((sql, params, store.ch.sequential_reads_active()))
        return self.answer


async def test_the_runs_statement_reads_by_the_targets_and_sequentially(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    assert await store.declared_runs("acme", ["team", "ops"], bound=SINCE, cap=5) == ([], False)
    ((sql, params, sequential),) = client.seen
    assert "namespace IN {targets:Array(String)}" in sql and "ts >= {bound:DateTime64(3)}" in sql
    assert "JSONExtractBool(subject, 'reviewed')" in sql and "USING (namespace, run)" in sql
    # A review marks the writes up to the newest one it hashed, never up to its own time.
    assert "JSONExtractString(subject, 'reviewed_through')" in sql and "max(ts)" not in sql
    # One past the cap a target, to tell a target at the cap from one past it.
    assert "LIMIT {cap:UInt32} BY target" in sql and params["cap"] == 6
    assert (params["targets"], sequential) == (["ops", "team"], True)


async def test_a_target_past_the_runs_cap_is_cut_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"target": "team", "run": f"r{i}", "since": SINCE} for i in range(3)]
    rows.append({"target": "ops", "run": "r9", "since": SINCE})
    monkeypatch.setattr(store.ch, "get_client", lambda: _Client(rows))
    kept, capped = await store.declared_runs("acme", ["team", "ops"], bound=SINCE, cap=2)
    assert ([(t, r) for t, r, _ in kept], capped) == (
        [("team", "r0"), ("team", "r1"), ("ops", "r9")],
        True,
    )


async def test_the_waiting_runs_of_every_shadow_are_one_statement_a_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client()
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    found = await store.waiting_runs(
        "acme", {"team~derived": [7], "ops~derived": [9], "hr~derived": []}
    )
    assert found == ({}, False)
    assert len(client.seen) == len(store.TABLES)
    for sql, params, sequential in client.seen:
        assert "GROUP BY namespace, run, label_set_id" in sql and sequential
        assert (params["shadows"], params["sets"]) == (["ops~derived", "team~derived"], [7, 9])
        # The longest waiting first, one past the bound.
        assert "ORDER BY since, namespace, run, label_set_id LIMIT {cap:UInt32}" in sql
        assert params["cap"] == store.WAITING_MAX + 1


async def test_the_label_sets_read_is_one_past_its_bound_in_the_shadows_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"namespace": "team~derived", "label_set_id": i, "input_namespaces": ["legal#0"]}
        for i in range(3)
    ]
    client = _Client(rows)
    monkeypatch.setattr(store.ch, "get_client", lambda: client)
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    monkeypatch.setattr(store, "SETS_NAMING_MAX", 2)
    sets, cut = await store.sets_naming("acme", ["legal#0"], shadows={"team~derived"})
    assert (sorted(sets["team~derived"]), cut) == ([0, 1], True)
    ((sql, params, sequential),) = client.seen
    assert "AND namespace IN {shadows:Array(String)}" in sql and "LIMIT {cap:UInt32}" in sql
    assert (params["shadows"], params["cap"], sequential) == (["team~derived"], 3, True)
    # With no shadows named, every shadow's sets; with an empty set of them, no read.
    client.seen.clear()
    assert (await store.sets_naming("acme", ["legal#0"]))[1] is True
    ((sql, params, _),) = client.seen
    assert "/*shadows*/" not in sql and "shadows" not in params
    assert await store.sets_naming("acme", ["legal#0"], shadows=()) == ({}, False)
    assert len(client.seen) == 1


async def test_the_waiting_runs_past_the_bound_keep_the_longest_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "namespace": "team~derived",
            "run": f"r{i}",
            "label_set_id": 7,
            "since": datetime(2026, 1, i + 1),
        }
        for i in range(3)
    ]
    monkeypatch.setattr(store.ch, "get_client", lambda: _Client(rows))
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    found, capped = await store.waiting_runs("acme", {"team~derived": [7]}, cap=2)
    assert (sorted(run for _, run, _ in found), capped) == (["r0", "r1"], True)


async def test_the_backlog_counts_a_run_under_two_sets_once(world: dict[str, Any]) -> None:
    world["sets"] = {7: ("legal#0",), 8: ("eng#0", "legal#0")}
    world["waiting"] = {("r1", 7): SINCE, ("r1", 8): datetime(2026, 1, 1), ("r2", 7): SINCE}
    world["declared"] = [("r1", SINCE)]
    # r1 and r2 of the labelled rows, and r1 of the Declared complete writes.
    assert await labelled_list.backlog("acme") == (3, datetime(2026, 1, 1))


async def test_the_backlog_counts_a_run_once_for_each_namespace_of_its_label(
    world: dict[str, Any],
) -> None:
    """Each label namespace's holders are listed the run: two items, as the lister lists."""
    world["names"] = replace(world["names"], label_namespaces=frozenset({"legal", "eng"}))
    world["sets"] = {8: ("eng#0", "legal#0")}
    world["waiting"] = {("r1", 8): SINCE}
    assert await labelled_list.backlog("acme") == (2, SINCE)


async def test_the_backlog_leaves_out_sets_no_item_lists(world: dict[str, Any]) -> None:
    """A set of a person's entry alone, and one of an earlier incarnation's entry, wait for
    no one: no declassification drops either."""
    world["incarnation"] = {"legal": 1}
    world["sets"] = {7: ("legal#1",), 8: ("user:ana/sa:bot",), 9: ("legal#0",)}
    world["waiting"] = {
        ("r1", 7): SINCE,
        ("r2", 8): datetime(2025, 6, 1),
        ("r3", 9): datetime(2025, 7, 1),
    }
    assert await labelled_list.backlog("acme") == (1, SINCE)
