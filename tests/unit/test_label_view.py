"""The `label` a read serves with a labelled row: none for an unlabelled row, its label
namespaces and a person's entry, and a lapsed removal only when the reader reads its
namespace."""

from __future__ import annotations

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


def _row(**cols: Any) -> dict[str, Any]:
    return {"namespace": "team~derived", "input_namespaces": [], "reach_removed": [], **cols}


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
    reach[("news", Role.VIEWER)] = True
    view = await labels.view_of("acme", row)
    assert view is not None
    assert [(e.namespace, e.reason) for e in view.lapsed] == [("news", "everyone_revoked")]
