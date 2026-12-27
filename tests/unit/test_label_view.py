"""The `label` a read serves with a labelled row: none for an unlabelled row, its label
namespaces and a person's entry, and a lapsed removal only when the reader reads its
namespace; an answer of many rows reads each target's lapsed removals once."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.core.label_scope import Removal
from server.memory.app import labels
from server.operations.base import Role


@pytest.fixture
def reach(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, Role], bool]:
    held: dict[tuple[str, Role], bool] = {}

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return held.get((ns, role), False)

    async def lapses(org: str, target: str) -> dict[str, tuple[Removal, str]]:
        r = Removal(target=target, namespace="news", incarnation=0, rule="everyone")
        return {r.entry: (r, "everyone_revoked")}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "lapses", lapses)
    return held


def _row(**cols: Any) -> SimpleNamespace:
    """A served row as the reads pass it: its namespace and label columns as attributes."""
    return SimpleNamespace(
        **{"namespace": "team~derived", "input_namespaces": [], "reach_removed": [], **cols}
    )


async def test_none_for_an_unlabelled_row(reach: dict[tuple[str, Role], bool]) -> None:
    assert await labels.view_of("acme", _row(namespace="team")) is None


async def test_the_label_namespaces_and_a_person_entry(
    reach: dict[tuple[str, Role], bool],
) -> None:
    view = await labels.view_of("acme", _row(input_namespaces=["legal#0", "user:ana"]))
    assert view is not None
    assert (view.namespaces, view.person_only, view.lapsed) == (["legal"], True, [])


async def test_a_lapsed_entry_only_for_a_reader_of_its_namespace(
    reach: dict[tuple[str, Role], bool],
) -> None:
    row = _row(namespace="team", reach_removed=["news#0:everyone"])
    assert await labels.view_of("acme", row) is None
    assert await labels.view_of("acme", vars(row)) is None
    reach[("news", Role.VIEWER)] = True
    view = await labels.view_of("acme", row)
    assert view is not None
    assert [(e.namespace, e.reason) for e in view.lapsed] == [("news", "everyone_revoked")]
    assert await labels.view_of("acme", vars(row)) == view


async def test_an_answer_of_many_rows_reads_each_targets_lapses_once(
    reach: dict[tuple[str, Role], bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    reach[("news", Role.VIEWER)] = True
    read: list[str] = []
    lapses_of = namespace_labels.lapses

    async def counted(org: str, target: str) -> Any:
        read.append(target)
        return await lapses_of(org, target)

    monkeypatch.setattr(namespace_labels, "lapses", counted)
    lapses: labels.Lapses = {}
    for namespace in ("team", "team~derived", "team", "ops"):
        row = _row(namespace=namespace, reach_removed=["news#0:everyone"])
        view = await labels.view_of("acme", row, lapses)
        assert view is not None and [e.reason for e in view.lapsed] == ["everyone_revoked"]
    assert read == ["team", "ops"]
