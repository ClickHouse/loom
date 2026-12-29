"""The `owner` filter over a collection's per-item decisions (`memory.list` with
`include_per_item`, `server.memory.app.query._read_leg`): a decision whose owner a read
serves as a name alone, the list of its item refusing them, is no decision the filter
finds, though its row's tags still name the owner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import per_item_scope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import decision_mirror, decision_review_rights, query

ORG = "acme"
COLLECTION = "eng"
MIRROR = "acl-" + "12" * 12
T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


def _row(n: int) -> SimpleNamespace:
    return SimpleNamespace(
        memory_key=f"decision:k{n}", memory_type="decision", created_at=T0 + timedelta(hours=n)
    )


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The collection's live mirror, holding three decisions the caller is admitted to, of
    which `decision:k2`'s owner its item's list refuses; returns what `owners_unserved` was
    asked."""
    asked: list[dict[str, Any]] = []

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR

    async def list_by_namespace(ident: Any, **kw: Any) -> list[Any]:
        assert ident.namespace == MIRROR
        return [_row(3), _row(2), _row(1)]

    async def plan(org: str, collection: str, *, counting: bool) -> object:
        return SimpleNamespace(sources={("s1", MIRROR): COLLECTION}, failed=False, unread=False)

    async def records(org: str, ns: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        return {k: {"scope": "room", "origin_item": f"chat://{k}"} for k in keys}

    async def admitted(
        plan: object, collection: str, ns: str, items: Any, *, counting: bool
    ) -> set[str]:
        return set(items)

    async def owners_unserved(org: str, ns: str, records: Any) -> frozenset[str]:
        asked.append(dict(records))
        return frozenset({"decision:k2"})

    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(decision_mirror, "_admitted", admitted)
    monkeypatch.setattr(decision_review_rights, "owners_unserved", owners_unserved)
    return asked


async def _page(**fields: Any) -> list[str]:
    inp = MemoryListInput(
        org=ORG, namespace=COLLECTION, agent="bot", mirror_cursor="", limit=10, **fields
    )
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        leg = await query._per_item_leg(inp, "fold", {}, 0)
    assert leg is not None
    return [str(r.memory_key) for r in query._fold(inp, [], leg.mirror).rows]


async def test_the_owner_filter_leaves_out_a_decision_whose_owner_is_served_as_a_name(
    mirror: list[dict[str, Any]],
) -> None:
    """Fails when the owner filter serves a per-item decision whose owner a read of it
    serves as a name alone, or when a list with no owner filter leaves it out or asks."""
    assert await _page(owner="Quinn Ito") == ["decision:k3", "decision:k1"]
    assert [set(a) for a in mirror] == [{"decision:k3", "decision:k2", "decision:k1"}]
    assert await _page() == ["decision:k3", "decision:k2", "decision:k1"]
    assert len(mirror) == 1


async def test_a_read_on_judges_only_the_owners_of_the_decisions_it_added(
    mirror: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read on under the owner filter asks again after the owners of the
    decisions an earlier read judged, or admits one whose owner that read refused when the
    list moved and serves its row again."""
    # The list moved between the reads: the read on serves decision:k2 again.
    pages = {0: [_row(3), _row(2), _row(1)], 2: [_row(2), _row(1), _row(0)]}

    async def list_by_namespace(ident: Any, *, limit: int, offset: int, **kw: Any) -> list[Any]:
        return pages[offset][:limit]

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    inp = MemoryListInput(
        org=ORG, namespace=COLLECTION, agent="bot", mirror_cursor="", limit=1, owner="Quinn Ito"
    )
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        leg = await query._per_item_leg(inp, "fold", {}, 0)
        assert leg is not None and leg.read_on is not None
        first = leg.mirror
        on = await leg.read_on(first)
    assert first.admitted == {"decision:k3"}
    assert on.admitted == {"decision:k3", "decision:k1", "decision:k0"}
    assert [set(a) for a in mirror] == [
        {"decision:k3", "decision:k2"},
        {"decision:k1", "decision:k0"},
    ]
