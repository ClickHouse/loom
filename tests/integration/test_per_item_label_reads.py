"""Reads of a shadow row whose label carries items, in this process over HTTP on a server
that requires a token (`per_item_world`).

Two rows of `eng~derived`, which bot w wrote, carry the copy `P`, whose list names x and
l. Asked with `include_per_item: true`, `memory.get`, `memory.list` and its count serve
them, and `memory.search` finds them among its candidates, for x and l, and for none of r,
whom the list leaves out, bot b and an admin of every namespace, both of whom the label's
entries admit; under the id bound and past it, once two label sets without items join the
shadow. Once l is taken off `P`'s list, l's next read serves nothing; once `P`'s document
is superseded, nobody's does; and with `Q`, whose list names x alone, beside `P`, the rows
read for x alone. A request loads the item set in one statement and checks each item once,
whatever the number of rows that carry it, and binds the label set to its statements only
for a reader every item admits. A read that does not send the field serves x neither row:
a bulk read, and `memory.get` from a request that names no build, serve the caller's own
rows alone, and that request's `memory.search` ranks no row that carries items, while this
release's SDK is served both.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

import pytest

from server.core import label_scope
from server.knowledge.domain.access_list import AccessList
from tests.integration import _mirrored_copy
from tests.integration.fixtures.access import release_build
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    ROWS,
    PerItemWorld,
    email,
    labelled_reads,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio

ALL = set(ROWS)
REFUSED = ("r", "b", "admin")
# What each read sends besides its own fields: every row the caller's check admits, so the
# rows are judged by the item's list alone, whatever the read's default.
ASKED: Mapping[str, Any] = {"include_per_item": True}


async def _got(
    w: PerItemWorld, who: str, asked: Mapping[str, Any] = ASKED, **headers: str
) -> set[str]:
    """The rows `memory.get` serves `who`, by key."""
    found = set()
    for key in ROWS:
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, **asked}
        if (await w.ok(who, "memory.get", body, **headers))["found"]:
            found.add(key)
    return found


async def _listed(w: PerItemWorld, who: str, asked: Mapping[str, Any] = ASKED) -> set[str]:
    listed = await w.ok(who, "memory.list", {"namespace": ENG, "agent": AGENT, **asked})
    return {e["memory_key"] for e in listed["entries"]}


async def _counted(w: PerItemWorld, who: str, asked: Mapping[str, Any] = ASKED) -> int:
    body = {"namespace": ENG, "agent": AGENT, "count_only": True, **asked}
    return int((await w.ok(who, "memory.list", body))["total"])


async def _found(
    w: PerItemWorld, who: str, asked: Mapping[str, Any] = ASKED, **headers: str
) -> int:
    """How many rows `memory.search` finds for `who`: its candidates, the rows its
    statements let in, which the served hits are taken from."""
    query = {"namespace": ENG, "query": ROWS["pricing"], "read_scope": "namespace", **asked}
    return int((await w.ok(who, "memory.search", query, **headers))["candidates_total"])


async def _reads(
    w: PerItemWorld, who: str, asked: Mapping[str, Any] = ASKED
) -> tuple[set[str], set[str], int, int]:
    """What each read serves `who`: get, list, count and search."""
    return (
        await _got(w, who, asked),
        await _listed(w, who, asked),
        await _counted(w, who, asked),
        await _found(w, who, asked),
    )


async def _bounds(w: PerItemWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Each read under the id bound, then past it: two label sets without items, which no
    row carries, join the shadow and its bound drops to one, so a reader's sets without
    items are read in a subquery, and the per-item set, the shadow's first, is bound beside
    it for a reader every item admits."""
    yield "under the id bound"
    await w.plain(1, 2)
    monkeypatch.setattr(label_scope, "SHADOW_IDS_BOUND_MAX", 1)
    yield "past the id bound"


EVERY = (ALL, ALL, len(ALL), len(ALL))
NONE: tuple[set[str], set[str], int, int] = (set(), set(), 0, 0)


async def test_the_rows_read_for_those_every_item_admits(
    per_item: PerItemWorld,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = per_item
    async for bound in _bounds(w, monkeypatch):
        for who in ("x", "l"):
            assert await _reads(w, who) == EVERY, (who, bound)
        for who in REFUSED:
            assert await _reads(w, who) == NONE, (who, bound)


async def test_listing_by_default_keeps_other_writers_items_out(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    # Both sources admit x. Only an explicit bulk read includes another writer's rows.
    body = {"namespace": ENG, "agent": AGENT}
    listed = await per_item.ok("x", "memory.list", body)
    counted = await per_item.ok("x", "memory.list", {**body, "count_only": True})
    assert not listed["entries"]
    assert counted["total"] == 0
    assert await _listed(per_item, "x") == ALL
    assert await _counted(per_item, "x") == len(ALL)


async def test_a_read_that_does_not_ask_serves_another_writers_rows_to_this_release_alone(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    """Fails when a read that does not send `include_per_item` serves x w's rows from
    `memory.list` and its count, or from `memory.get` of a request that names no build,
    which serve the caller's own rows alone, or that request's `memory.search`, which ranks
    no row that carries items; or when this release's SDK's `memory.get` and
    `memory.search` are not served them."""
    w = per_item
    assert await _reads(w, "x", {}) == NONE
    sent = {"X-Loom-SDK": release_build("loom-py")}
    assert await _got(w, "x", {}, **sent) == ALL
    assert await _found(w, "x", {}, **sent) == len(ALL)


async def test_a_reader_taken_off_the_list_reads_nothing_next(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    assert await _reads(w, "l") == EVERY
    await _mirrored_copy.set_access(w.p, AccessList(emails=(email("x"),)))
    assert await _reads(w, "l") == NONE
    assert await _reads(w, "x") == EVERY


async def test_a_superseded_document_admits_nobody(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    await w.supersede_p()
    for who in ("x", "l"):
        assert await _reads(w, who) == NONE, who


async def test_rows_that_carry_two_items_read_for_those_both_lists_admit(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    await w.carry([w.item_p, w.item_q])
    assert await _reads(w, "x") == EVERY
    for who in ("l", "r"):
        assert await _reads(w, who) == NONE, who


async def test_a_request_loads_and_checks_each_item_once(
    per_item: PerItemWorld,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = per_item
    sent: list[tuple[str, dict[str, Any]]] = []
    checked: list[list[Any]] = []
    select, check = w.store._select, label_scope.item_check()
    assert check is not None

    async def recorded(op: str, sql: str, params: Any, *args: Any, **kw: Any) -> Any:
        sent.append((sql, dict(params or {})))
        return await select(op, sql, params, *args, **kw)

    async def counted(org: str, items: Any, *, as_count: bool = False) -> Any:
        checked.append(list(items))
        return await check(org, items, as_count=as_count)

    monkeypatch.setattr(w.store, "_select", recorded)
    monkeypatch.setattr(label_scope, "_item_check", counted)

    def binds_label() -> bool:
        return any(
            w.label in value
            for sql, params in sent
            if "loom.memory" in sql
            for value in params.values()
            if isinstance(value, list)
        )

    async for bound in _bounds(w, monkeypatch):
        for who, admitted in (("x", True), ("r", False)):
            sent.clear()
            checked.clear()
            assert await _listed(w, who) == (ALL if admitted else set()), (who, bound)
            loads = [sql for sql, _ in sent if "loom.label_item_sets" in sql]
            assert (len(loads), checked) == (1, [[w.item_p]]), (who, bound)
            assert binds_label() is admitted, (who, bound)
