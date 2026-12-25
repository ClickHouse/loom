"""An instance transfer keeps a memory's label: an entry naming a namespace the plan lands
names that landing on the target, one naming a namespace the plan does not land keeps its
name and is held by no reader there, and a merge refuses a row it would store unlabelled.

A defect this fails on: an import that lands a labelled row under a source incarnation no
target reader holds, under a name a namespace of the target already serves, or through a
merge that drops its label.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import instance_import as imp
from server.cli.instance_plan import NsDecision


def _head(key: str, **label: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "",
        "memory_key": key,
        "memory_type": "semantic",
        "value": '"v"',
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
        **label,
    }


ROWS = [
    _head("plain"),
    _head("mapped", input_namespaces=["ops#5"], reach_removed=["hr#2:everyone"]),
    _head("kept", input_namespaces=["vault#0", "user:alice@example.com"]),
    # A row of a namespace the plan skips lands nowhere: its label names nothing here.
    _head("skipped", namespace="vault", input_namespaces=["legacy#0"]),
]


def _run(*, held: set[str]) -> Any:
    async def arecords(section: str) -> AsyncIterator[dict[str, Any]]:
        for r in ROWS if section == "memories" else []:
            yield dict(r)

    plan = SimpleNamespace(
        namespaces=[
            NsDecision("acme", "team", "acme", "team", "create"),
            NsDecision("acme", "ops", "acme", "ops-legacy", "create"),
            NsDecision("acme", "hr", "acme", "people", "merge"),
            NsDecision("acme", "vault", "acme", "", "skip"),
        ],
        orgs={"acme": "acme"},
        problems=[],
    )
    return SimpleNamespace(
        bundle=SimpleNamespace(arecords=arecords),
        plan=plan,
        targets={"acme": SimpleNamespace(namespaces={n: {} for n in held})},
        holders={},
        user_id=lambda o, u: u,
        subject=lambda o, s: s,
    )


@pytest.fixture
def incarnations(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], int]]:
    from server.auth import namespace_labels
    from server.auth.namespace_labels import NamespaceLabelFacts

    bumped: list[tuple[str, list[str], int]] = []

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(incarnation=9 if n == "people" else 0) for n in names}

    async def bump(org: str, names: Any, incarnation: int) -> None:
        bumped.append((org, list(names), incarnation))

    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "bump_incarnation", bump)
    return bumped


async def test_a_landed_namespace_is_named_as_its_landing_at_the_targets_incarnation(
    incarnations: list[Any],
) -> None:
    run = _run(held=set())
    await imp._load_labels(run, bump=True)
    assert run.holders == {"acme": {"ops": "ops-legacy#0", "hr": "people#9"}}
    d = run.plan.namespaces[0]
    mapped = imp._row(run, d, dict(ROWS[1]))
    assert mapped.input_namespaces == ["ops-legacy#0"]
    assert mapped.reach_removed == ["people#9:everyone"]
    kept = imp._row(run, d, dict(ROWS[2]))
    assert kept.input_namespaces == ["user:alice@example.com", "vault#0"]
    # The name no landing takes is given a fresh incarnation before any row lands.
    ((org, names, incarnation),) = incarnations
    assert (org, names) == ("acme", ["vault"]) and incarnation > 0
    assert run.plan.problems == []


async def test_a_name_the_plan_does_not_land_and_the_target_holds_is_a_problem(
    incarnations: list[Any],
) -> None:
    run = _run(held={"vault", "legacy"})
    await imp._load_labels(run, bump=False)
    assert run.plan.problems == [
        "acme: rows of the bundle are labelled with 'vault', and the target has a namespace "
        "'vault': map 'vault' (rename or merge it), or skip the namespaces those rows "
        "belong to"
    ]
    assert incarnations == []  # the dry run writes nothing


async def test_a_merge_refuses_a_row_that_carries_a_label_or_removals(
    incarnations: list[Any],
) -> None:
    run = _run(held=set())
    merge = NsDecision("acme", "team", "acme", "team", "merge")
    now = datetime(2026, 2, 1)
    for source in ROWS[1:]:
        why = await imp._landing_problem(merge, imp._row(run, merge, dict(source)), now)
        assert why is not None and why.startswith("it carries a label or removals")


class _Sink:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def __enter__(self) -> _Sink:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def write(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


async def test_an_export_leaves_a_row_whose_label_carries_items_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bundle carries a label as its entries alone, so the target would serve a row whose
    label carries items by them: the export leaves it behind and counts it. It keeps only
    the rows whose label set it read as one that carries none, so a row whose set was
    stored after that read stays behind too."""
    from server.cli import instance_export as exp
    from server.core import pg

    sink = _Sink()
    heads = {
        "team": [{**_head("plain"), "label_set_id": 0}],
        "team~derived": [
            {**_head("labelled"), "label_set_id": 7},
            {**_head("items"), "label_set_id": 8},
            {**_head("items2"), "label_set_id": 8},
            {**_head("stored-since"), "label_set_id": 9},
        ],
    }
    asked: list[tuple[str, dict[str, Any]]] = []

    async def memory_heads(ch: Any, org: str, ns: str) -> AsyncIterator[dict[str, Any]]:
        for r in heads[ns]:
            yield r

    class _CH:
        async def query_all(
            self, sql: str, params: dict[str, Any], settings: dict[str, Any]
        ) -> list[dict[str, Any]]:
            asked.append((sql, params))
            return [{"label_set_id": 7}]

    monkeypatch.setattr(exp, "memory_heads", memory_heads)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    writer = SimpleNamespace(section=lambda name: sink)
    _, _, left = await exp._memories(writer, _CH(), {"acme": ["team"]}, {})  # type: ignore[arg-type]
    assert [r["memory_key"] for r in sink.rows] == ["plain", "labelled"]
    assert left == [{"kind": "memories_with_items", "org": "acme", "namespace": "team", "n": 3}]
    # Only the shadow's label sets are read, those that carry no items.
    ((sql, params),) = asked
    assert "item_set_id = 0" in sql and params == {"org": "acme", "ns": "team~derived"}
