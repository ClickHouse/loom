"""A writer's read-back of its own rows at an end (`item_links_read.owned_ends`) and its
write of many owners at once (`item_links_write.assert_batch`). The read answers only the
live rows of the asserter class asked, at their stored authority, in the namespace asked,
on every replica's writes, and refuses an empty class; its statement, on clickhouse-local,
keys on the end and leaves another class, another namespace, another relation and a
tombstone out. The batch writes
every row as the writer given, one plan and one write per chunk of owners, nothing for an
unchanged set, and with no assertions tombstones only the class it was given; before the
write gate it refuses as `assert_links` does.

A defect these fail on: a read that returns another writer's, another board's or another
source's rows, a tombstone, or a row of another namespace, or that a replica behind the
writer's last write answers; a batch that writes as another writer, reads the live rows
once per owner, or retracts another class's rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_write import Asserted, assert_batch
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import item_links as store
from server.knowledge.store.item_links import link_row, owned_end_rows
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.item_link_rows import AT, ORG
from tests.unit.test_item_links_write import NS, Store
from tests.unit.test_item_links_write import links as links  # the fixture

BOARD = "github://acme/projects/7"
# A source's listing of a board, of another board, and another source's of the same board.
SEVEN, SEVENTY, THEIRS = "board:widgets/acme/7", "board:widgets/acme/70", "board:tools/acme/7"
WRITER = Writer(actor=SYNC_WORKER_ACTOR, source_class="imported")


def _issue(n: int) -> str:
    return f"github://acme/widgets/issues/{n}"


def _member(n: int, *, asserter: str = SEVEN, to: str = BOARD, **attrs: str) -> LinkAssertion:
    return LinkAssertion(
        "member_of",
        _issue(n),
        to,
        Basis.DECLARED,
        Authority.STRONG,
        asserter,
        attrs,
        authority_rule="default:board_membership",
    )


def _owner(n: int) -> ItemRef:
    return ItemRef(ORG, NS, _issue(n), 1, "widgets")


# ---- the read ----


async def test_an_empty_class_is_refused() -> None:
    for cls in ((), "", (SEVEN, "")):
        with pytest.raises(ValueError):
            await item_links_read.owned_ends(
                ORG, NS, [BOARD], relation="member_of", direction="in", asserters=cls
            )


async def test_the_read_answers_its_rows_by_end(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []

    async def rows(org: str, namespace: str, ends: Any, **kw: Any) -> list[dict[str, Any]]:
        asked.append({"org": org, "namespace": namespace, "ends": list(ends), **kw})
        return [
            {
                "end_address": BOARD,
                "owner_uri": _issue(1),
                "asserter": SEVEN,
                "other_address": _issue(1),
                "authority": "strong",
                "attributes": {"status": "Done"},
                "asserted_revision": 3,
            }
        ]

    monkeypatch.setattr(store, "owned_end_rows", rows)
    found = await item_links_read.owned_ends(
        ORG,
        NS,
        [BOARD, "github://acme/projects/8"],
        relation="member_of",
        direction="in",
        asserters=SEVEN,
        authority=Authority.STRONG,
    )
    assert found["github://acme/projects/8"] == []
    [end] = found[BOARD]
    assert (end.owner_uri, end.authority, dict(end.attributes), end.asserted_revision) == (
        _issue(1),
        Authority.STRONG,
        {"status": "Done"},
        3,
    )
    assert asked[0]["prefixes"] == (SEVEN,) and asked[0]["authority"] == "strong"
    assert asked[0]["limit"] == item_links_read.OWNED_ENDS_MAX


async def test_the_read_sees_every_replicas_writes() -> None:
    """The writer diffs its next write against this read: one a replica behind the last
    write answered would leave rows a deselected board wrote live."""
    sequential: list[bool] = []

    class Client:
        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            sequential.append(sequential_reads_active())
            return []

    await owned_end_rows(
        ORG,
        NS,
        [BOARD],
        relation="member_of",
        direction="in",
        prefixes=[SEVEN],
        limit=10,
        ch=Client(),  # type: ignore[arg-type]
    )
    assert sequential == [True]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statement_keeps_to_its_class_namespace_relation_and_live_rows(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)

    def row(n: int, a: LinkAssertion, *, ns: str = NS, version: int = 1, **kw: Any) -> Any:
        item = ItemRef(ORG, ns, _issue(n), 1, "widgets")
        return link_row(item, a, WRITER, asserted_at=AT, version=version, **kw)

    lead = LinkAssertion(
        "member_of", _issue(6), BOARD, Basis.DECLARED, Authority.LEAD, SEVEN, {"status": "Todo"}
    )
    await item_link_rows.insert(
        ch,
        "loom.item_links",
        [
            row(1, _member(1, status="Done")),
            row(2, _member(2, asserter=SEVENTY)),
            row(7, _member(7, asserter=THEIRS)),
            row(3, _member(3), ns="other"),
            row(4, _member(4), version=1),
            row(4, _member(4), version=2, removed_at=AT),
            row(
                5,
                LinkAssertion(
                    "references", _issue(5), BOARD, Basis.DECLARED, Authority.STRONG, SEVEN
                ),
            ),
            row(6, lead),
        ],
    )

    async def read(**kw: Any) -> list[dict[str, Any]]:
        return await owned_end_rows(
            ORG,
            NS,
            [BOARD],
            relation="member_of",
            direction="in",
            prefixes=[SEVEN],
            limit=100,
            ch=ch,
            **kw,
        )

    found = {r["owner_uri"]: r for r in await read()}
    assert sorted(found) == [_issue(1), _issue(6)]
    assert (found[_issue(1)]["authority"], dict(found[_issue(1)]["attributes"])) == (
        "strong",
        {"status": "Done"},
    )
    assert [r["owner_uri"] for r in await read(authority="strong")] == [_issue(1)]
    assert len(await read(limit=1)) == 1


# ---- the batch write ----


async def test_a_batch_writes_every_row_as_its_writer(links: Store) -> None:
    owned = [Asserted(_owner(n), [_member(n, status="Done")]) for n in (1, 2, 3)]
    counts = await assert_batch(owned, writer=WRITER, asserters=SEVEN)
    assert counts.written == 3
    rows = [r for r in links.newest_links().values() if not r["removed"]]
    assert {(r["actor"], r["source_class"], r["agent"]) for r in rows} == {
        (SYNC_WORKER_ACTOR, "imported", "-")
    }
    assert {r["attributes"]["status"] for r in rows} == {"Done"}
    # Unchanged: nothing more is written.
    mark = links.mark()
    again = await assert_batch(owned, writer=WRITER, asserters=SEVEN)
    assert (again.written, links.since(mark)) == (0, [])


async def test_a_chunk_is_one_plan_and_one_write(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    plans: list[int] = []
    planned = item_links_write.plan

    async def counted(org: str, namespace: str, entries: Any, **kw: Any) -> Any:
        plans.append(len(entries))
        return await planned(org, namespace, entries, **kw)

    monkeypatch.setattr(item_links_write, "plan", counted)
    await assert_batch(
        [Asserted(_owner(n), [_member(n)]) for n in range(1, 4)], writer=WRITER, asserters=SEVEN
    )
    assert plans == [3]
    plans.clear()
    await assert_batch(
        [Asserted(_owner(n), [_member(n)]) for n in range(1, 502)],
        writer=WRITER,
        asserters=SEVEN,
    )
    assert plans == [500, 1]


async def test_no_assertions_tombstone_only_the_class_given(links: Store) -> None:
    other = "github://acme/projects/70"
    await assert_batch([Asserted(_owner(1), [_member(1)])], writer=WRITER, asserters=SEVEN)
    await assert_batch(
        [Asserted(_owner(1), [_member(1, asserter=SEVENTY, to=other)])],
        writer=WRITER,
        asserters=SEVENTY,
    )
    counts = await assert_batch([Asserted(_owner(1), ())], writer=WRITER, asserters=SEVEN)
    assert counts.retracted == 1
    assert list(links.live(_issue(1))) == [(SEVENTY, "member_of", other)]


async def test_before_the_gate_a_batch_refuses_and_writes_nothing(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    with pytest.raises(OverloadedError) as refused:
        await assert_batch([Asserted(_owner(1), [_member(1)])], writer=WRITER, asserters=SEVEN)
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert links.calls == []
    assert (await assert_batch([], writer=WRITER, asserters=SEVEN)).written == 0


async def test_a_batch_of_two_namespaces_is_refused(links: Store) -> None:
    elsewhere = ItemRef(ORG, "other", _issue(2), 1, "widgets")
    with pytest.raises(ValueError):
        await assert_batch(
            [Asserted(_owner(1), [_member(1)]), Asserted(elsewhere, [_member(2)])],
            writer=WRITER,
            asserters=SEVEN,
        )
