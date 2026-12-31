"""The label item upkeep under the Postgres memory authority
(`server/memory/store/label_item_upkeep_pg.py`), on a database of the test's own
(LOOM_PG_DSN) beside the ClickHouse the run names (LOOM_CH_HOST), which keeps the sets
found gone (`loom.label_items_gone`).

The orgs read takes an org that holds a label set carrying items and leaves out one it
refuses. A walk of an org's label sets a page at a time reads each live set that carries
items once, in the table's key order, an id past the signed range included, and no set
without items. The live heads of a shadow that carry some sets come those of a set before
those of the sets after it in the order asked, each set's oldest first, at most the bound
asked; a tombstoned head and a head of another shadow are left out. A check of the walked
sets stores as gone the set of an item whose mirror is not live: x's row kept under it is
listed to x and to no other reader, deleted by x and by nobody else, and the next listing
is empty.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import namespace_labels
from server.core import background, label_scope, pg
from server.core.label_scope import ItemRef, label_identity
from server.core.pg_lease import PublicationPending
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_unreadable import MemoryDeleteUnreadableInput
from server.memory.app import items_gone, labels
from server.memory.app.write import handle_memory_set
from server.memory.domain.worklist import Caller
from server.memory.store import label_item_upkeep as store
from server.memory.store import label_sets_pg
from server.settings import settings
from tests.integration._in_process import stores
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ENG = "eng"
SHADOW = f"{ENG}~derived"
ACTOR = "sa:w"
TEXT = "The list price rises four percent next quarter."
# An item of a mirror no registration names: it left Loom.
LEFT = ItemRef("mirror-gone", "notes/pricing.md")


@pytest.fixture
async def authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The Postgres authority on a database of the test's own, with this process's stores
    open; a write's detached work ends before they close."""
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        try:
            async with stores():
                yield
                assert await background.drain_task_sets(timeout_s=10)
        finally:
            await pg.close_pool()


async def _carried(org: str, shadow: str, entries: tuple[str, ...], *items: ItemRef) -> int:
    """Store the label set of `entries` carrying the item set of `items` in `shadow`, the
    item set first, as a labelled write stores them; the label set's id."""
    item_set = await labels.record_item_set(org, items)
    label_set_id = label_identity(entries, item_set)
    await label_sets_pg.insert_set(
        org,
        shadow,
        label_set_id,
        entries,
        actor=ACTOR,
        item_set_id=item_set,
        item_count=len(items),
    )
    return label_set_id


async def _head(
    org: str, shadow: str, key: str, label_set_id: int, at: datetime, *, tombstoned: bool = False
) -> str:
    """A head of `shadow` that carries `label_set_id`, first written `at`; its memory id."""
    memory_id = uuid.uuid4()
    written = at.isoformat(sep=" ")
    row = {"label_set_id": label_set_id, "created_at": written}
    row["tombstoned_at"] = written if tombstoned else None
    await pg.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, version, seq, content_sha256, row)"
        " VALUES ($1, $2, 'a', '-', '-', $3, $4, 1, 1, '', $5)",
        org,
        shadow,
        key,
        memory_id,
        row,
    )
    return str(memory_id)


def _item_past_signed_range(entries: tuple[str, ...], high: bool) -> ItemRef:
    """An item whose label set of `entries` has an id past the signed range, or one within
    it."""
    for n in range(256):
        item = ItemRef("mirror-a", f"notes/{n}.md")
        label = label_identity(entries, label_scope.item_set_id([item]))
        if (label >= 2**63) == high:
            return item
    raise AssertionError("no such item")


async def test_the_walk_and_the_heads_read_the_table_in_its_key_order(authority: None) -> None:
    org, refused = unique_org("upkeep-pg"), unique_org("upkeep-pg")
    entries = ("r1#0",)
    high = _item_past_signed_range(entries, high=True)
    low = _item_past_signed_range(entries, high=False)
    a, b = "a~derived", "b~derived"
    first = await _carried(org, a, entries, high)
    second = await _carried(org, a, entries, low)
    other = await _carried(org, b, entries, low)
    assert first >= 2**63 > second
    # A set that carries no item, which the walk leaves out.
    await label_sets_pg.insert_set(org, a, label_identity(entries, 0), entries, actor=ACTOR)
    await _carried(refused, a, entries, low)

    found = await store.orgs(refused={refused})
    assert org in found and refused not in found

    whole = await store.carried_sets(org, ("", 0), store.PAGE)
    assert sorted(s.label_set_id for s in whole) == sorted((first, second, other))
    assert [s.shadow for s in whole] == [a, a, b]
    assert all(s.item_set_id and s.item_count == 1 for s in whole)
    walked: list[store.CarriedSet] = []
    after = ("", 0)
    while page := await store.carried_sets(org, after, 1):
        walked += page
        after = (page[-1].shadow, page[-1].label_set_id)
    assert walked == whole

    t0 = datetime(2026, 1, 5, 9, 0, 0)
    older = await _head(org, a, "k1", second, t0)
    newer = await _head(org, a, "k2", second, t0 + timedelta(minutes=1))
    past = await _head(org, a, "k3", first, t0 + timedelta(minutes=2))
    await _head(org, a, "k4", second, t0 - timedelta(minutes=1), tombstoned=True)
    await _head(org, b, "k5", second, t0)
    rows = await store.rows_carrying(org, a, [first, second])
    assert [(r.memory_id, r.label_set_id, r.agent) for r in rows] == [
        (past, first, "a"),
        (older, second, "a"),
        (newer, second, "a"),
    ]
    assert [r.created_at for r in rows[1:]] == [t0, t0 + timedelta(minutes=1)]
    asked = await store.rows_carrying(org, a, [second, first], 2)
    assert [r.memory_id for r in asked] == [older, newer]


@contextmanager
def _person(org: str, who: str, role: str = "viewer") -> Iterator[Any]:
    """A request of `who`'s own sign-in session, holding `role` on `eng`."""
    auth = principal(
        role, org=org, subject=who, service_account=False, namespaces=(ENG,), session_id=f"s-{who}"
    )
    with acting_as(auth):
        yield auth


async def _listed(org: str, who: str) -> list[tuple[str, str, str]]:
    """The `label_item_gone` entries `who` is listed in `eng`: id, state and label."""
    count, capped, entries = await items_gone.gone_waiting(org, ENG, 100, Caller("viewer", who))
    assert (count, capped) == (len(entries), False)
    return [(e.ref, e.state, e.label) for e in entries]


async def _deleted(org: str, memory_id: str) -> bool:
    out = await items_gone.handle_delete_unreadable(
        MemoryDeleteUnreadableInput(org=org, namespace=ENG, memory_id=memory_id)
    )
    return out.deleted


async def test_a_row_whose_item_left_is_found_listed_to_its_person_and_deleted(
    authority: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_grant(*_: Any) -> None:
        return None

    # The token's claim decides its role: the database holds no grant.
    monkeypatch.setattr("server.auth.authz.grant_role_for", no_grant)
    org = unique_org("upkeep-pg")
    with _person(org, "x", "writer"):
        wrote = await handle_memory_set(
            MemorySetInput(org=org, namespace=ENG, agent="a", memory_key="plan", value=TEXT)
        )
    plain_id = str(wrote.memory_id)
    plain = (await memory_repo.heads_by_ids_for_write(org, ENG, [plain_id], strong=True))[plain_id]
    # x's row of the key kept in the shadow under a set that carries the item that left, as
    # a write after a read of it stores one.
    entries = tuple(sorted((f"{ENG}#0", label_scope.kept_entry("x"))))
    set_id = await _carried(org, SHADOW, entries, LEFT)
    kept = str(uuid.uuid4())
    row = memory_repo.build_memory_version_row(
        plain, namespace=SHADOW, memory_id=kept, label_set_id=set_id, input_namespaces=list(entries)
    )
    # No lane publishes this database's commits; the heads the test reads hold the row.
    with suppress(PublicationPending):
        await memory_repo.insert_memory_versions([row])
    namespace_labels.drop_shadow_sets(org, SHADOW)

    since = int(time.time())
    sets = await store.carried_sets(org, ("", 0), store.PAGE)
    assert [(s.shadow, s.label_set_id) for s in sets] == [(SHADOW, set_id)]
    found = await items_gone.check_sets(org, sets, since)
    assert (found["checked"], found["gone"]) == (1, 1), found
    assert await store.stored_gone(org, ("", 0), store.STORED_MAX) == [(SHADOW, set_id)]
    assert [r.memory_id for r in await store.rows_carrying(org, SHADOW, [set_id])] == [kept]

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    with _person(org, "x"):
        assert await _listed(org, "x") == [(kept, items_gone.KEPT, items_gone.KEPT_FOR_YOU)]
    with _person(org, "r"):
        assert await _listed(org, "r") == []
        assert not await _deleted(org, kept)
    with _person(org, "x"):
        assert await _deleted(org, kept)
        assert not await _deleted(org, kept)
        assert await _listed(org, "x") == []
    assert await store.rows_carrying(org, SHADOW, [set_id]) == []
