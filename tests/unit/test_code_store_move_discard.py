"""A queued move whose member's membership has been erased is discarded, not resumed.

The sweep chooses its moves from a registry snapshot and runs them later: a forget marks
the member inactive in between, and a move that went on would copy the store's rows into a
namespace being purged and write the member's row active again. The move reads the member's
entry under its entry lease and stops when the entry is gone, inactive or pinned, clearing the
move's toggle; one whose erasure has begun copies nothing until it is over.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.code.app.index import erasing
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import move as store_move
from tests.unit.store_keys_fake import StoreKeysFake

ORG, NS, STORE = "o", "code-b", "crs-" + "f" * 24


class _Fence:
    def switch_started(self) -> None:
        return None

    def switch_written(self, *_a: Any, **_k: Any) -> None:
        return None

    def write_not_landed(self) -> None:
        return None

    async def settle(self, *, wait: bool = True) -> bool:
        return False


class _Repo(StoreKeysFake):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self._ch = None
        self.flags: list[bool] = []
        if rows:
            self.seed([_head(), *rows])

    async def set_store_member_flag(self, org: str, ns: str, flag: bool) -> None:
        self.flags.append(flag)

    def toggle(self) -> Any:
        return self.by_namespace()[NS].get("toggle")


def _head() -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": STORE,
        "row_kind": "repository",
        "store": STORE,
        "active": True,
        "version": 1,
    }


def _row(**kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "row_kind": "member",
        "repository": STORE,
        "store": STORE,
        "pinned": 0,
        "active": True,
        "version": 7,
        **kw,
    }


@pytest.fixture
def copies(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    out: list[str] = []

    async def copy(*_a: Any) -> None:
        out.append("copied")

    @contextlib.asynccontextmanager
    async def fenced(org: str, ns: str, *, wait_s: float) -> AsyncIterator[Any]:
        yield _Fence()

    async def reads_stores(_ch: Any) -> bool:
        return True

    async def not_erased(*_a: Any) -> bool:
        return False

    monkeypatch.setattr(store_move, "copy_member_content", copy)
    monkeypatch.setattr(entry_fence, "fenced", fenced)
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", reads_stores)
    monkeypatch.setattr(erasing, "being_erased", not_erased)
    yield out


@pytest.mark.parametrize("row", [_row(active=False), None], ids=["forgotten", "no row"])
async def test_a_queued_move_of_an_erased_membership_is_discarded(
    copies: list[str], row: dict[str, Any] | None
) -> None:
    repo = _Repo([row] if row else [])
    assert await store_move.move_out(ORG, NS, repo=repo, store=STORE) == ""
    assert copies == [] and repo.writes == [], "nothing is copied and no entry is written active"


async def test_a_recorded_move_of_an_erased_membership_is_discarded(copies: list[str]) -> None:
    toggle = {"kind": "move", "phase": "copy", "store": STORE, "rev": None}
    repo = _Repo([_row(active=False, toggle=toggle)])
    assert await store_move.move_out(ORG, NS, repo=repo) == ""
    assert copies == [] and repo.flags == []
    assert repo.toggle() is None, "the move's toggle is dropped"
    assert repo.by_namespace()[NS]["active"] is False


async def test_a_move_copies_nothing_while_the_erasure_of_its_member_is_under_way(
    copies: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def erasing_now(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(erasing, "being_erased", erasing_now)
    repo = _Repo([_row()])
    assert await store_move.move_out(ORG, NS, repo=repo, store=STORE) == store_move.COPY
    assert copies == [] and repo.flags == []
    assert repo.toggle() == {"kind": "move", "phase": "copy", "store": STORE, "rev": None}
    assert repo.by_namespace()[NS]["store"] == STORE, "the mapping is untouched"


async def test_a_move_copies_then_switches_in_one_write_and_waits_for_the_fleet(
    copies: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch is one write: the entry names no store and the toggle is `switched` with the
    key's revision of that write, which the fleet reports before the member rows go."""
    from server.code.app.index import repo_registry

    async def read(*_a: Any) -> bool:
        return True

    async def unread_by_all(*_a: Any) -> bool:
        return False

    monkeypatch.setattr(repo_registry, "read_registry", read)
    monkeypatch.setattr(store_fleet, "reached", unread_by_all)
    repo = _Repo([_row()])
    assert await store_move.move_out(ORG, NS, repo=repo, store=STORE) == store_move.SWITCHED
    assert copies == ["copied"] and repo.flags == [False]
    row = repo.by_namespace()[NS]
    assert row["store"] == ""
    assert row["toggle"] == {
        "kind": "move",
        "phase": "switched",
        "store": STORE,
        "rev": row["version"],
    }
