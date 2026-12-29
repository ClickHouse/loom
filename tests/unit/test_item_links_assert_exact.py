"""`item_links_write.assert_exact`: a writer that owns single keys, such as one person's
confirmation of an owner's link, writes and retracts its own keys and no other row, even
where another asserter's name starts with its own, unless it asks to relabel the owner's
rows, over the in-memory store of test_item_links_write."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth.machines import ROLLOUT_INCOMPLETE
from server.core.errors import OverloadedError
from server.knowledge.app import item_links_write
from server.knowledge.app.item_links_write import assert_exact
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    OwnedKey,
    Writer,
    person_asserter,
)
from tests.fixtures.links.relation_seed_world import world
from tests.unit.test_item_links_write import Store

ORG, NS = "acme", "pub"
OWNER = "record:pub/finding/k1"
ITEM = ItemRef(ORG, NS, OWNER, 0)
WRITER = Writer(actor="al@example.com", source_class="user", user_id="bo@example.com")


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> Store:
    async def opened() -> bool:
        return True

    async def registry(org: str, namespace: str) -> Any:
        return world()

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "load_relations", registry)
    return Store().install(monkeypatch)


def confirmation(asserter: str, item: str = "issue://example/app/2") -> LinkAssertion:
    return LinkAssertion("references", item, OWNER, Basis.DECIDED, Authority.STRONG, asserter)


def live(store: Store) -> dict[str, str]:
    """The live rows' asserters, each with the item it links."""
    return {
        r["asserter"]: r["from_address"]
        for r in store.newest_links().values()
        if r["owner_uri"] == OWNER and not r["removed"]
    }


def key_of(store: Store, asserter: str) -> OwnedKey:
    (row,) = [r for r in store.newest_links().values() if r["asserter"] == asserter]
    return OwnedKey(row["asserter"], row["relation"], row["to_key"], row["from_key"])


def test_a_persons_confirmation_writes_and_retracts_only_its_own_key(links: Store) -> None:
    al, alice = person_asserter("al"), person_asserter("alice")
    asyncio.run(assert_exact(ITEM, [confirmation(alice)], writer=WRITER))
    first = asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER))

    assert first.written == 1
    assert live(links) == {al: "issue://example/app/2", alice: "issue://example/app/2"}

    again = asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER))
    assert (again.written, again.retracted) == (0, 0)

    gone = asyncio.run(assert_exact(ITEM, (), retract=[key_of(links, al)], writer=WRITER))
    assert gone.retracted == 1
    assert live(links) == {alice: "issue://example/app/2"}


def test_a_new_link_leaves_the_other_keys_of_the_same_asserter(links: Store) -> None:
    """Only the keys named are touched: a confirmation of another item adds its row, and
    the asserter's confirmation of the first item stays until a call retracts it."""
    al = person_asserter("al")
    asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER))
    asyncio.run(assert_exact(ITEM, [confirmation(al, "issue://example/app/3")], writer=WRITER))

    rows = {
        r["from_address"]
        for r in links.newest_links().values()
        if r["asserter"] == al and not r["removed"]
    }
    assert rows == {"issue://example/app/2", "issue://example/app/3"}


def test_each_row_carries_the_writer_identity_tuple(links: Store) -> None:
    asyncio.run(assert_exact(ITEM, [confirmation(person_asserter("al"))], writer=WRITER))

    ((row),) = links.newest_links().values()
    assert (row["actor"], row["user_id"], row["basis"], row["authority"]) == (
        "al@example.com",
        "bo@example.com",
        "decided",
        "strong",
    )


def test_before_the_link_store_opens_it_refuses_and_writes_nothing(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(assert_exact(ITEM, [confirmation(person_asserter("al"))], writer=WRITER))

    assert (refused.value.message, refused.value.extra) == (
        ROLLOUT_INCOMPLETE,
        {"retry_after_s": 30, "reason": "rollout_incomplete"},
    )
    assert links.calls == []


def test_relabel_writes_every_other_row_again_under_the_items_label_columns(
    links: Store,
) -> None:
    """Fails when a row an equal assertion leaves keeps the label columns it was written
    under. Without `relabel` nothing else is written; with it every other row of the owner,
    a tombstone too, is written again at a new version with the item's, its writer and
    payload kept, counted nowhere, and a row already under them is not written again."""
    al, alice, bo = (person_asserter(p) for p in ("al", "alice", "bo"))
    old = ItemRef(ORG, NS, OWNER, 0, reach_removed=("ops#1:everyone",))
    asyncio.run(
        assert_exact(old, [confirmation(al), confirmation(alice), confirmation(bo)], writer=WRITER)
    )
    asyncio.run(assert_exact(old, (), retract=[key_of(links, bo)], writer=WRITER))
    before = {r["asserter"]: r for r in links.newest_links().values()}
    calls = len(links.calls)

    asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER))
    assert len(links.calls) == calls
    counts = asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER, relabel=True))

    assert (counts.written, counts.retracted) == (0, 0)
    after = {r["asserter"]: r for r in links.newest_links().values()}
    kept = ("actor", "user_id", "from_address", "basis", "authority", "removed")
    for a in (al, alice, bo):
        assert after[a]["reach_removed"] == [] and after[a]["version"] > before[a]["version"]
        assert [after[a][c] for c in kept] == [before[a][c] for c in kept]
    assert after[bo]["removed"]
    calls = len(links.calls)
    asyncio.run(assert_exact(ITEM, [confirmation(al)], writer=WRITER, relabel=True))
    assert len(links.calls) == calls
