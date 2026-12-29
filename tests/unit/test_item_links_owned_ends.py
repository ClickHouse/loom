"""A writer's read-back of its own rows at an end (`item_links_read.owned_ends`) and its
write of many owners at once (`item_links_write.assert_batch`). The read answers only the
live rows of the asserter class asked, at their stored authority and with the label
columns they were written with, in the namespace asked, on every replica's writes, and
refuses an empty class; its statement, on clickhouse-local, leaves another class, another
namespace, another relation and a tombstone out, keeps a row whose owner carries a label
set and removals, and reads by the end table's primary key at most the granules of the
end's rows of the relation and direction, those of every namespace, plus one. The batch
writes every row as the writer given, one plan and one write per chunk of owners, nothing
for an unchanged set, the set again for an owner whose label columns changed, and with no
assertions tombstones only the class it was given; before the write gate it refuses as
`assert_links` does.

A defect these fail on: a read that returns another writer's, another board's or another
source's rows, a tombstone, or a row of another namespace, that files a row under no
spelling of its end the caller asked, that leaves out a row a reader's labels would
hide, which a deselected board would leave live, that a replica behind the writer's last
write answers, or that reads past its end's key range; a batch that writes as another
writer, reads the live rows once per owner, keeps a row under label columns its owner no
longer carries, or retracts another class's rows."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_write import Asserted, assert_batch
from server.knowledge.domain.addresses import key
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
                "label_set_id": 9,
                "reach_removed": ["eng#1:legal"],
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
    assert (end.label_set_id, end.reach_removed) == (9, ("eng#1:legal",))
    assert asked[0]["prefixes"] == (SEVEN,) and asked[0]["authority"] == "strong"
    assert asked[0]["limit"] == item_links_read.OWNED_ENDS_MAX


async def test_a_row_is_filed_under_the_callers_spelling_of_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row is filed under its stored end alone: an end asked in another
    spelling of the same address reads no live link."""

    async def rows(org: str, namespace: str, ends: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            {
                "end_address": BOARD,
                "owner_uri": _issue(1),
                "asserter": SEVEN,
                "other_address": _issue(1),
                "authority": "strong",
                "attributes": {},
                "asserted_revision": 1,
            }
        ]

    monkeypatch.setattr(store, "owned_end_rows", rows)
    spelled = f" {BOARD} "
    found = await item_links_read.owned_ends(
        ORG, NS, [spelled], relation="member_of", direction="in", asserters=SEVEN
    )
    assert list(found) == [spelled]
    assert [end.owner_uri for end in found[spelled]] == [_issue(1)]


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

    def row(
        n: int,
        a: LinkAssertion,
        *,
        ns: str = NS,
        version: int = 1,
        label_set_id: int = 0,
        reach_removed: tuple[str, ...] = (),
        **kw: Any,
    ) -> Any:
        item = ItemRef(
            ORG,
            ns,
            _issue(n),
            1,
            "widgets",
            label_set_id=label_set_id,
            reach_removed=reach_removed,
        )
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
            # an owner whose head carries a label set and a removal: the writer reads it too
            row(8, _member(8), label_set_id=9, reach_removed=("eng#1:legal",)),
        ],
    )

    async def read(*, limit: int = 100, **kw: Any) -> list[dict[str, Any]]:
        return await owned_end_rows(
            ORG,
            NS,
            [BOARD],
            relation="member_of",
            direction="in",
            prefixes=[SEVEN],
            limit=limit,
            ch=ch,
            **kw,
        )

    found = {r["owner_uri"]: r for r in await read()}
    assert sorted(found) == [_issue(1), _issue(6), _issue(8)]
    assert (found[_issue(1)]["label_set_id"], list(found[_issue(1)]["reach_removed"])) == (0, [])
    assert (found[_issue(8)]["label_set_id"], list(found[_issue(8)]["reach_removed"])) == (
        9,
        ["eng#1:legal"],
    )
    assert (found[_issue(1)]["authority"], dict(found[_issue(1)]["attributes"])) == (
        "strong",
        {"status": "Done"},
    )
    assert sorted(r["owner_uri"] for r in await read(authority="strong")) == [_issue(1), _issue(8)]
    assert len(await read(limit=1)) == 1


GRANULE = 1024  # the end table's index_granularity
# Rows at each of three boards in the namespace, and at the first in another namespace.
OURS, ELSEWHERE = 4 * GRANULE, 2 * GRANULE
_READ = re.compile(r"ReadFromMergeTree \(loom\.item_link_ends\)(.*?)Ranges:", re.S)


class _Statements:
    """A client that keeps each statement sent, and answers no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statement_reads_its_ends_granules_by_the_primary_key(tmp_path: Path) -> None:
    """A board end holds a row per member in each namespace whose source lists it: the
    read prunes by `(org, end_key, relation, direction)`, so it reads that end's granules,
    another namespace's rows on it included, and none of another end's."""
    ch = item_link_rows.kept(tmp_path)
    boards = [BOARD, "github://acme/projects/8", "github://acme/projects/9"]
    keys = ", ".join(str(key(ORG, b)) for b in boards)
    epoch = "toDateTime64(0, 3, 'UTC')"
    mine = 3 * OURS
    # One part: the end's own rows, then another namespace's at the first board.
    await ch.execute(
        "INSERT INTO loom.item_link_ends (org, end_key, relation, direction, namespace,"
        " owner_uri, asserter, other_key, end_address, other_address, basis, authority,"
        " attributes, valid_from, valid_to, asserted_revision, asserted_at, removed,"
        " removed_at, actor, source_class, version)"
        f" SELECT '{ORG}', [{keys}][if(number < {mine}, intDiv(number, {OURS}), 0) + 1],"
        f" 'member_of', 'in', if(number < {mine}, '{NS}', 'other'),"
        f" concat('o', toString(number)), '{SEVEN}', number, '{BOARD}', 'b', 'declared',"
        f" 'strong', map(), {epoch}, {epoch}, 1, toDateTime64('2026-12-01 12:00:00', 3, 'UTC'),"
        f" 0, {epoch}, 'agent:sync', 'imported', 1 FROM numbers({mine + ELSEWHERE})"
    )
    sent = _Statements()
    await owned_end_rows(
        ORG,
        NS,
        [BOARD],
        relation="member_of",
        direction="in",
        prefixes=[SEVEN],
        limit=100,
        ch=sent,  # type: ignore[arg-type]
    )
    ((sql, params),) = sent.sent
    plan = "\n".join(r["explain"] for r in await ch.query_all("EXPLAIN indexes = 1 " + sql, params))
    (section,) = _READ.findall(plan)
    primary = section.split("PrimaryKey", 1)[1]
    listed = primary.split("Keys:", 1)[1].split("Condition:", 1)[0]
    columns = [name for line in listed.splitlines() if (name := line.strip("│└├─ "))]
    kept, total = map(int, re.search(r"Granules: (\d+)/(\d+)", primary).groups())  # type: ignore[union-attr]
    assert columns[:4] == ["org", "end_key", "relation", "direction"], columns
    assert total == (mine + ELSEWHERE) // GRANULE
    assert kept <= math.ceil((OURS + ELSEWHERE) / GRANULE) + 1, (kept, total)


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


async def test_an_owner_whose_label_columns_changed_is_written_again(links: Store) -> None:
    """The batch keeps no record to compare its owners' label columns with: an unchanged
    assertion whose live row carries other label columns than its owner is written again
    with the owner's, and one that already carries them writes nothing."""
    plain = [Asserted(_owner(n), [_member(n)]) for n in (1, 2)]
    await assert_batch(plain, writer=WRITER, asserters=SEVEN)
    labelled = ItemRef(ORG, NS, _issue(1), 1, "widgets", reach_removed=("eng#1:legal",))
    mark = links.mark()
    counts = await assert_batch(
        [Asserted(labelled, [_member(1)]), plain[1]], writer=WRITER, asserters=SEVEN
    )
    [(table, rows)] = links.calls[mark:]
    assert table == "links" and [r["owner_uri"] for r in rows] == [_issue(1)]
    assert list(rows[0]["reach_removed"]) == ["eng#1:legal"] and counts.written == 1
    mark = links.mark()
    await assert_batch([Asserted(labelled, [_member(1)])], writer=WRITER, asserters=SEVEN)
    assert links.since(mark) == []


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
