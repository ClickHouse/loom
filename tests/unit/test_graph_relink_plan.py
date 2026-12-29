"""The relink pass's plan: the link each kind of row gets, the cursor a pass leaves, and
the worker's place in the registry."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError
from server.memory.app import graph_support
from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.graph_relink import Candidate, Cursor, PairLink
from server.workers import pass_context, status_store

ROW_ID = "7f4d7a5e-3a0e-4c53-9c0c-1f6d2b9d2a11"
JAZZ = ("user", "like", "jazz")
ROCK = ("user", "like", "rock")
SHA = "a" * 64
# When a sweep began, when the one before it did, and when the one after it did.
_BEGAN, _BEFORE, _LATER = "2031-05-01T10:00:00", "2031-05-01T08:00:00", "2031-05-01T11:00:00"


def _key(memory_key: str = "k") -> tfr.SortKey:
    return tfr.SortKey("bot", "u1", "s1", memory_key)


KEY = _key()


def _row(memory_id: str, fact: tuple[str, ...], key: str = "k") -> Candidate:
    return Candidate(memory_id, _key(key), SHA, fact)


def _window(cursor: Cursor) -> datetime | None:
    """Where a pass of `cursor`'s sweep reads from: its `since` less the clock margin
    and the insert bound."""
    from server.core import rmt_carry

    return cursor.written_since(timedelta(seconds=rmt_carry.send_bound_s()))


def test_a_triple_its_row_holds_is_linked_at_the_rows_value_as_the_plane_links_it() -> None:
    # Fails when a held triple is linked as one the row's extractor stated: the row
    # would then read as linked, and hold none of the triples a later page names.
    links = plan.key_triple_links([_row("m1", JAZZ)], {JAZZ: {"m1"}})
    assert links == [tfr.RowLink("m1", SHA, KEY, JAZZ, True)]


def test_a_triple_its_row_does_not_hold_is_linked_at_no_value() -> None:
    # Fails when a triple another row holds, or no row does, is linked at this row's
    # current value, or as a link the triple plane wrote for the row.
    links = plan.key_triple_links([_row("m1", JAZZ), _row("m1", ROCK)], {JAZZ: {"m2"}})
    assert links == [
        tfr.RowLink("m1", "", KEY, JAZZ, False),
        tfr.RowLink("m1", "", KEY, ROCK, False),
    ]


def test_a_row_linked_at_another_value_is_linked_only_for_what_it_holds_by_its_key() -> None:
    # Fails when a triple the row dropped is linked at its current value.
    links = plan.held_triple_links([_row("m1", JAZZ), _row("m1", ROCK)], {JAZZ: {"m1"}})
    assert links == [tfr.RowLink("m1", SHA, KEY, JAZZ, True)]


def test_a_pair_is_linked_at_the_rows_value_only_when_the_row_holds_it() -> None:
    # Fails when a pair the row does not hold is linked at its value, or a held one at
    # no value.
    held = {("m1", "alice", "bob")}
    links = plan.key_pair_links([_row("m1", ("alice", "bob")), _row("m2", ("alice", "bob"))], held)
    assert links == [
        PairLink("m1", SHA, KEY, ("alice", "bob")),
        PairLink("m2", "", KEY, ("alice", "bob")),
    ]


def test_a_pair_linked_at_another_value_is_linked_only_when_the_row_names_both() -> None:
    # Fails when a pair one of whose entities the row no longer names, or a pair of a
    # row that stores no entity, is linked at the row's current value.
    candidates = [
        _row("m1", ("alice", "bob")),
        _row("m1", ("alice", "paris")),
        _row("m2", ("alice", "bob")),
    ]
    links = plan.declared_pair_links(candidates, {"m1": ["alice", "bob"], "m2": []})
    assert links == [PairLink("m1", SHA, KEY, ("alice", "bob"))]


def test_a_planned_link_carries_the_sort_key_of_the_row_it_was_read_from() -> None:
    # Fails when a link the pass plans names another row's key, or none: a read by key
    # would find no row behind it.
    row = Candidate("m1", tfr.SortKey("bot", "u9", "s9", "k9"), SHA, ("alice", "bob"))
    (pair,) = plan.key_pair_links([row], {("m1", "alice", "bob")})
    (declared,) = plan.declared_pair_links([row], {"m1": ["alice", "bob"]})
    triple = Candidate("m1", row.key, SHA, JAZZ)
    (kept,) = plan.key_triple_links([triple], {JAZZ: {"m1"}})
    (held,) = plan.held_triple_links([triple], {JAZZ: {"m1"}})
    assert {pair.key, declared.key, kept.key, held.key} == {row.key}


def test_a_page_that_reads_every_row_of_its_key_links_is_not_cut() -> None:
    rows = [_row("m1", JAZZ, "k1"), _row("m2", JAZZ, "k1"), _row("m3", ROCK, "k2")]
    assert plan.whole_key_links(rows, 3) == (rows, None)
    assert plan.whole_key_links([], 3) == ([], None)


def test_a_page_ends_between_two_key_links() -> None:
    # Fails when a page judges some rows of a key link and leaves the others to the
    # next page: the links the first page wrote would change how the others are judged.
    rows = [
        _row("m1", JAZZ, "k1"),
        _row("m2", ROCK, "k2"),
        _row("m3", ROCK, "k2"),  # one more than the page: its key link is cut
    ]
    kept, after = plan.whole_key_links(rows, 2)
    assert kept == rows[:1]
    assert after == (*JAZZ, "k1", "")  # the next page starts after the last whole key link


def test_a_key_link_with_more_rows_than_a_page_is_read_a_page_at_a_time() -> None:
    # Fails when a key more rows share than a page holds stops the leg, or gives one
    # page all of its rows.
    rows = [_row("m1", JAZZ, "k1"), _row("m2", JAZZ, "k1"), _row("m3", JAZZ, "k1")]
    kept, after = plan.whole_key_links(rows, 2)
    assert kept == rows[:2]
    assert after == (*JAZZ, "k1", "m2")  # the rest of the key link, after its last row read


def test_the_rows_to_complete_are_those_holding_a_pair() -> None:
    held = {("m1", "alice", "bob")}
    candidates = [_row("m1", ("alice", "bob")), _row("m2", ("alice", "cara"))]
    assert plan.rows_to_complete(candidates, held) == {"m1"}


def test_an_insert_never_cuts_a_rows_links() -> None:
    # Fails when two links of one row land in two inserts: between them the row reads
    # as linked and holds only the first.
    links = [PairLink(m, SHA, KEY, ("a", str(i))) for m in ("m1", "m2", "m3") for i in range(3)]
    cut = plan.batches(links, 2)
    assert [[link.memory_id for link in batch] for batch in cut] == [
        ["m1"] * 3,
        ["m2"] * 3,
        ["m3"] * 3,
    ]
    assert plan.batches(links, 100) == [links] and plan.batches([], 2) == []


@pytest.mark.parametrize(
    "cursor",
    [
        Cursor(),
        Cursor(2),
        Cursor(0, "acme", "team"),
        Cursor(0, "acme", "team", plan.PAIR_KEYS, ("alice", "bob", "k1")),
        Cursor(1, "acme", "team", plan.CARRIED, ("7f4d7a5e-3a0e-4c53-9c0c-1f6d2b9d2a11",)),
        Cursor(0, "acme", "team", plan.TRIPLE_KEYS, ("é", 'a"b', "c,d", "k")),
        Cursor(0, "acme", "team", plan.TRIPLE_KEYS, ("user", "like", "jazz", "k", "")),
        Cursor(1, "acme", "team", plan.KEPT, ("bot", "u1", "s1", "k")),
        Cursor(2, "acme", "team", plan.DECLARED, (), "2031-05-01T10:00:00", "2031-05-01T08:00:00"),
        Cursor(3, since="2031-05-01T10:00:00"),
        Cursor(3, since="2031-05-01T10:00:00", keyed=2),
        Cursor(4, "acme", "team", plan.TRIPLE_LINK_KEYS, (ROW_ID,), keyed=1),
        Cursor(0, "acme", "team", plan.PAIR_LINK_KEYS, (ROW_ID,)),
        Cursor(5, "acme", "team", plan.CARRIED, since="2031-05-01T08:00:00", orgs_since=7),
        Cursor(6, began="2031-05-01T10:00:00", keyed=1, orgs_began=9, orgs_since=7),
        Cursor(7, "acme", "team", plan.DECLARED, ("bot", "u1", "s1", "k"), build="1.4.1+abc"),
        Cursor(9, "acme", "team", plan.CARRIED, ("bot", "u1", "s1", "k"), since="2031-05-01"),
        Cursor(8, since="2031-05-01T10:00:00", keyed=3, build="1.4.1+"),
    ],
)
def test_a_cursor_is_read_back_as_it_was_stored(cursor: Cursor) -> None:
    text = cursor.text()
    assert text and len(text) <= plan.MAX_CURSOR
    assert Cursor.parse(text) == cursor


def test_a_key_too_long_to_store_restarts_its_leg_and_keeps_the_namespace() -> None:
    # Fails when a long key cuts the cursor in the store, which would read as no cursor
    # and send the sweep back to its first namespace.
    wide = plan.MAX_CURSOR
    cursor = Cursor(0, "acme", "team", plan.PAIR_KEYS, ("x" * wide, "y", "k"))
    text = cursor.text()
    assert len(text) <= plan.MAX_CURSOR
    assert Cursor.parse(text) == Cursor(0, "acme", "team", plan.PAIR_KEYS)
    # The sweep's times stay when the namespace itself is too long to store.
    lost = Cursor(1, "o" * wide, "team", began="2031-05-01T10:00:00", since="2031-05-01T08:00:00")
    assert Cursor.parse(lost.text()) == Cursor(
        1, began="2031-05-01T10:00:00", since="2031-05-01T08:00:00"
    )
    # So does a row's sort key in a row leg.
    cursor = Cursor(0, "acme", "team", plan.CARRIED, ("x" * wide, "u1", "s1", "k"))
    assert Cursor.parse(cursor.text()) == Cursor(0, "acme", "team", plan.CARRIED)
    # A namespace too long to store leaves the org: the pass starts at its first one.
    assert Cursor.parse(Cursor(1, "acme", "n" * wide, keyed=1).text()) == Cursor(1, "acme", keyed=1)


def _stored_before(cursor: Cursor) -> str:
    """`cursor` as the build before this one stores it: seven elements, no `keyed`."""
    return json.dumps(json.loads(cursor.text())[:7])


@pytest.mark.parametrize(
    "stored",
    [
        Cursor(3, since="2031-05-01T10:00:00"),
        Cursor(
            3, "acme", "team", plan.CARRIED, (ROW_ID,), "2031-05-02T10:00:00", "2031-05-01T10:00:00"
        ),
    ],
)
def test_a_cursor_without_keyed_is_the_start_of_a_sweep_with_nothing_passed(stored: Cursor) -> None:
    # Fails when a cursor written before a sweep keyed links reads as past a
    # namespace: its links have no key, so every walk there would read empty.
    read = Cursor.parse(_stored_before(stored))
    assert read == Cursor(3, since="2031-05-01T10:00:00")
    assert read.keyed == 0 and not read.passed("acme", "a") and not read.passed("", "")


def test_the_stored_cursor_keeps_the_form_of_the_build_before_in_its_first_eight() -> None:
    # Fails when the registry seqs or the build move an element a build before reads by
    # position: it would read another sweep count, time, namespace, `keyed` or seq.
    cursor = Cursor(
        2,
        "acme",
        "team",
        plan.KEPT,
        ("bot", "u1", "s1", "k"),
        "2031-05-02T10:00:00",
        "2031-05-01T10:00:00",
        1,
    )
    parts = json.loads(cursor.text())
    assert parts[:7] == [
        2,
        "2031-05-02T10:00:00",
        "2031-05-01T10:00:00",
        "acme",
        "team",
        plan.KEPT,
        ["bot", "u1", "s1", "k"],
    ]
    assert parts[7:] == [1, 0, 0, "", []]
    # Every stored form has the twelve, the ones cut to fit too.
    wide = plan.MAX_CURSOR
    for long in (Cursor(1, "acme", "team", plan.KEPT, ("x" * wide,)), Cursor(1, "o" * wide)):
        assert len(json.loads(long.text())) == 12
        cut = replace(long, orgs_began=9, orgs_since=7, build="1.4.1+abc")
        assert json.loads(cut.text())[7:] == [0, 9, 7, "1.4.1+abc", []]


@pytest.mark.parametrize("leg", [plan.TRIPLE_LINK_KEYS, plan.PAIR_LINK_KEYS])
def test_a_key_legs_place_is_no_place_inside_a_leg_of_the_build_before(leg: str) -> None:
    # The build before reads an unknown leg as `triple_keys` and keeps its place, and
    # five elements are a place inside that leg: it would skip the key links before it.
    assert plan.LEGS.index(leg) < plan.LEGS.index(plan.TRIPLE_KEYS)
    parts = json.loads(Cursor(0, "acme", "team", leg, (ROW_ID,)).text())
    assert parts[5] == leg and len(parts[6]) < 5


@pytest.mark.parametrize("leg", plan.ROW_LEGS)
def test_a_later_sweeps_place_in_a_row_leg_is_stored_where_the_build_before_reads_none(
    leg: str,
) -> None:
    # Fails when a row's sort key is stored where the build before reads a row leg's
    # place: it reads that place as a row id, and every read of the leg fails on it.
    key = ("bot", "u1", "s1", "k")
    parts = json.loads(Cursor(0, "acme", "team", leg, key, since=_BEFORE).text())
    assert parts[5:7] == [leg, []] and parts[11] == list(key)
    # A full sweep's place there is a row id, which the build before reads as its own.
    parts = json.loads(Cursor(0, "acme", "team", leg, (ROW_ID,)).text())
    assert parts[6] == [ROW_ID] and parts[11] == []


def test_the_stored_cursor_is_as_wide_as_the_status_row_keeps() -> None:
    # Fails when the stored width shrinks: the cursor would be cut in the store, read
    # back as none, and the count of finished sweeps would return to 0.
    assert plan.MAX_CURSOR == pass_context.MAX_CURSOR == status_store._CURSOR_LIMIT


def test_a_first_sweep_reads_every_row_and_a_later_one_those_written_since() -> None:
    # Fails when a first sweep skips rows by their time, or a later sweep reads from
    # the time it began itself, which would miss a row written while it ran, or one
    # whose insert landed after the time it carries.
    none = timedelta()
    assert Cursor().written_since(none) is None
    assert Cursor(0, began="2031-05-01T10:00:00").written_since(none) is None
    later = Cursor(1, began="2031-05-01T10:00:00", since="2031-05-01T08:00:00")
    assert later.written_since(none) == datetime(2031, 5, 1, 7, 55)
    assert later.written_since(timedelta(seconds=80)) == datetime(2031, 5, 1, 7, 53, 40)
    assert Cursor(1, since="not a time").written_since(none) is None


@pytest.mark.parametrize("text", ["", "not json", "{}", "[]", '["a"]', '[0, "acme"]', "[-3]"])
def test_a_cursor_this_pass_did_not_write_starts_a_first_sweep(text: str) -> None:
    assert Cursor.parse(text).sweeps == 0
    assert not Cursor.parse(text).passed("acme", "team")


def test_a_namespace_is_passed_once_the_sweep_is_in_a_later_one() -> None:
    at = Cursor(0, "acme", "team", plan.CARRIED)
    assert at.passed("acme", "a-team") and at.passed("aardvark", "zoo")
    # The namespace the sweep is in, and those after it, are not.
    assert not at.passed("acme", "team") and not at.passed("acme", "team2")
    assert not at.passed("zeta", "a")
    assert Cursor(keyed=1).passed("zeta", "a")
    # Sweeps finished before links were keyed open no namespace.
    assert not Cursor(3).passed("zeta", "a")


@pytest.mark.relink_cursor
async def test_the_gate_never_moves_back(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a lost or older cursor row closes a namespace's gate again.
    stored = [[Cursor(0, "acme", "team").text()], [], [Cursor(0, "acme", "a").text()]]

    async def cursor_rows(worker: str, **_: object) -> list[str]:
        assert worker == plan.WORKER
        return stored.pop(0)

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    assert await graph_support.applies("acme", "b")
    assert not await graph_support.applies("acme", "zoo")  # reads the lost row
    assert not await graph_support.applies("acme", "zoo")  # reads the older row
    assert await graph_support.applies("acme", "b") and not stored


@pytest.mark.relink_cursor
async def test_a_stale_row_newer_than_a_further_one_does_not_move_the_gate_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A pass cancelled at a lease handover writes its row when it stops, after the new
    # holder wrote a later place. Fails when the gate takes the newest row alone: a
    # process started then reads the namespaces between the two as before the sweep.
    stale, further = Cursor(0, "acme", "b").text(), Cursor(0, "acme", "team").text()

    async def cursor_rows(worker: str, **_: object) -> list[str]:
        return [stale, further]  # newest first

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    assert plan.furthest([stale, further]) == further
    assert await graph_support.applies("acme", "c")
    # A finished key sweep is further than any place inside the sweep before it.
    done = Cursor(1, keyed=1).text()
    assert plan.furthest([further, done, stale]) == done
    assert plan.furthest([]) == ""


@pytest.mark.relink_cursor
async def test_a_cursor_that_cannot_be_read_raises_and_is_read_again_by_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a failed read answers as before the sweep, or is trusted for the
    # refresh period: a swept namespace would follow every open pair meanwhile.
    reads: list[str] = []

    async def cursor_rows(worker: str, **_: object) -> list[str]:
        reads.append(worker)
        if len(reads) == 1:
            raise ConnectionError("cursor unread")
        return [Cursor(1, keyed=1).text()]

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    with pytest.raises(ConnectionError, match="cursor unread"):
        await graph_support.applies("acme", "team")
    # The refresh period has not passed: only a read that answered starts it.
    assert await graph_support.applies("acme", "team")
    assert reads == [plan.WORKER, plan.WORKER]


class _Formats:
    """The link formats recorded (`graph_projections`), and the reads of them."""

    def __init__(self, **recorded: int) -> None:
        self.recorded = dict(recorded)
        self.reads: list[str] = []
        self.claims: list[tuple[str, int]] = []
        # The formats kept beside the links (`keep_link_format`), in order.
        self.kept: list[tuple[str, int]] = []

    async def link_format(self, org: str, namespace: str, **_: object) -> int | None:
        self.reads.append(namespace)
        return self.recorded.get(namespace)

    async def claim(self, org: str, namespace: str, value: int, **_: object) -> int:
        self.claims.append((namespace, value))
        return self.recorded.setdefault(namespace, value)

    async def keep(self, org: str, namespace: str, value: int, **_: object) -> None:
        self.kept.append((namespace, value))


@pytest.fixture
def formats(monkeypatch: pytest.MonkeyPatch) -> _Formats:
    from server.memory.store import graph_projections

    async def no_sweep(worker: str, **_: object) -> list[str]:
        return []

    fake = _Formats()
    monkeypatch.setattr(status_store, "read_resume_cursors", no_sweep)
    monkeypatch.setattr(graph_projections, "link_format", fake.link_format)
    monkeypatch.setattr(graph_projections, "claim_link_format", fake.claim)
    monkeypatch.setattr(graph_projections, "keep_link_format", fake.keep)
    return fake


@pytest.mark.relink_cursor
async def test_a_namespace_keyed_from_its_first_link_is_gated_before_any_sweep(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a namespace recorded at the current link format reads as before the
    # sweep, one that is legacy, at a format this build does not know or unrecorded
    # does not, or a recorded format is read again.
    from server.memory.store import graph_projections

    formats.recorded.update(born=graph_projections.LINK_FORMAT, old=graph_projections.LEGACY)
    formats.recorded["later"] = graph_projections.LINK_FORMAT + 1
    assert await graph_support.applies("acme", "born")
    assert not await graph_support.applies("acme", "old")
    assert not await graph_support.applies("acme", "later")
    assert not await graph_support.applies("acme", "none")
    for _ in range(2):
        assert await graph_support.applies("acme", "born")
        assert not await graph_support.applies("acme", "old")
    assert formats.reads == ["born", "old", "later", "none"]

    # That a namespace has none recorded is never kept: the next read sees the format
    # another replica's first write recorded, and from then on it is not read again.
    assert not await graph_support.applies("acme", "none")
    formats.recorded["none"] = graph_projections.LINK_FORMAT
    assert await graph_support.applies("acme", "none")
    assert await graph_support.applies("acme", "none")
    assert formats.reads[4:] == ["none", "none"]


@pytest.mark.relink_cursor
async def test_a_first_write_claims_the_format_the_namespaces_links_allow_once(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a namespace that holds links is claimed keyed, an empty one is not, or a
    # process probes or claims a namespace whose format it already read.
    from server.memory.store import graph_projections
    from server.memory.store import graph_relink as relink_store

    held = {"old": True, "new": False}
    probes: list[str] = []

    async def holds_links(ch: object, *, org: str, namespace: str) -> bool:
        probes.append(namespace)
        return held[namespace]

    monkeypatch.setattr(relink_store, "holds_links", holds_links)
    for _ in range(2):
        await graph_support.claim("acme", "old", ch=object())
        await graph_support.claim("acme", "new", ch=object())
    assert formats.claims == [
        ("old", graph_projections.LEGACY),
        ("new", graph_projections.LINK_FORMAT),
    ]
    assert probes == ["old", "new"]
    assert formats.kept == formats.claims
    assert await graph_support.applies("acme", "new")
    assert not await graph_support.applies("acme", "old")
    assert formats.reads == ["old", "new"]  # the claims' reads; applies read nothing


@pytest.mark.relink_cursor
async def test_a_first_write_keeps_a_format_another_process_claimed(formats: _Formats) -> None:
    # Fails when a process that read a recorded format, or finds one at its first write,
    # writes links without keeping the format beside them: a claimer that stopped before
    # it kept the format would leave a restore of the links with none.
    from server.memory.store import graph_projections

    formats.recorded["n"] = graph_projections.LINK_FORMAT
    assert await graph_support.applies("acme", "n")
    for _ in range(2):
        await graph_support.claim("acme", "n", ch=object())
    assert formats.claims == [] and formats.kept == [("n", graph_projections.LINK_FORMAT)]


@pytest.mark.relink_cursor
async def test_a_claim_that_fails_raises_and_records_nothing(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a claim that could not reach the store returns, so its caller writes a
    # link into a namespace with no format, or leaves the namespace read as keyed, or is
    # never tried again.
    from server.memory.store import graph_relink as relink_store

    tries: list[str] = []

    async def holds_links(ch: object, *, org: str, namespace: str) -> bool:
        tries.append(namespace)
        if len(tries) == 1:
            raise ConnectionError("store down")
        return False

    monkeypatch.setattr(relink_store, "holds_links", holds_links)
    with pytest.raises(ConnectionError, match="store down"):
        await graph_support.claim("acme", "n", ch=object())
    assert formats.claims == [] and not await graph_support.applies("acme", "n")
    assert formats.kept == []
    await graph_support.claim("acme", "n", ch=object())
    assert len(tries) == 2 and len(formats.claims) == 1 and formats.kept == formats.claims


_LINK_TABLES = (
    "loom.entity_triple_memories",
    "loom.entity_triple_rows",
    "loom.entity_edge_memories",
    "loom.entity_edge_rows",
)


class _Links:
    """A ClickHouse that keeps what a write inserts, and the probe of a namespace's links
    (`graph_relink.holds_links`) answered from the link rows it holds."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, formats: _Formats) -> None:
        from server.memory.store import graph_relink as relink_store

        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.formats = formats
        # The formats recorded when each link table first took a row.
        self.recorded_at_first_link: dict[str, dict[str, int]] = {}
        self.probe_fails = 0
        monkeypatch.setattr(relink_store, "holds_links", self.holds_links)

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if table in _LINK_TABLES:
            self.recorded_at_first_link.setdefault(table, dict(self.formats.recorded))
        self.rows.setdefault(table, []).extend(rows)

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return []

    async def holds_links(self, ch: object, *, org: str, namespace: str) -> bool:
        if self.probe_fails:
            self.probe_fails -= 1
            raise ConnectionError("store down")
        return any(
            row["org"] == org and row["namespace"] == namespace
            for table in _LINK_TABLES
            for row in self.rows.get(table, [])
        )

    def links(self) -> int:
        return sum(len(self.rows.get(table, [])) for table in _LINK_TABLES)


def _stated(key: str, memory_id: str, **entry: Any) -> tuple[Any, list[Any]]:
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetResult

    write = MemoryBulkSetInput(
        org="acme",
        namespace="n",
        agent="bot",
        entries=[{"memory_key": key, "value": "My favourite city is Paris", **entry}],
    )
    return write, [_BulkSetResult(memory_key=key, version=1, memory_id=memory_id)]


@pytest.mark.relink_cursor
async def test_a_facet_written_first_claims_the_namespace_before_its_key_link(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a first write that makes a key link and no row link (a facet) records no
    # format, so the next write finds that link and records the namespace as legacy.
    from server.memory.app.projections import write_entity_triples
    from server.memory.store import graph_projections

    ch = _Links(monkeypatch, formats)
    write, results = _stated("topic", "m1", topics=["travel"])
    await write_entity_triples(write, results, ch=ch)
    assert ch.rows["loom.entity_triple_memories"] and "loom.entity_triple_rows" not in ch.rows
    write, results = _stated("city", "m2", relations=[("user", "favourite_city", "paris")])
    await write_entity_triples(write, results, ch=ch)
    assert ch.rows["loom.entity_triple_rows"]
    keyed = {"n": graph_projections.LINK_FORMAT}
    assert formats.claims == [("n", graph_projections.LINK_FORMAT)]
    assert ch.recorded_at_first_link == {
        "loom.entity_triple_memories": keyed,
        "loom.entity_triple_rows": keyed,
    }
    assert await graph_support.applies("acme", "n")


@pytest.mark.relink_cursor
async def test_a_write_whose_claim_fails_writes_no_link_and_its_replay_claims_keyed(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a write whose claim failed still inserts its links: the next claim finds
    # them in a namespace with no format and records it as legacy for good.
    from server.memory.app.projection_errors import TriplesInsertFailed
    from server.memory.app.projections import write_entity_edges, write_entity_triples
    from server.memory.store import graph_projections

    ch = _Links(monkeypatch, formats)
    write, results = _stated(
        "city", "m1", entities=["alice", "paris"], relations=[("user", "favourite_city", "paris")]
    )
    ch.probe_fails = 2
    with pytest.raises(ConnectionError, match="store down"):
        await write_entity_edges(write, results, ch=ch)
    with pytest.raises(TriplesInsertFailed, match="ConnectionError: store down"):
        await write_entity_triples(write, results, ch=ch)
    assert ch.links() == 0 and formats.claims == []

    # The replay runs the same writers over the links the store holds by then.
    await write_entity_edges(write, results, ch=ch)
    await write_entity_triples(write, results, ch=ch)
    assert formats.claims == [("n", graph_projections.LINK_FORMAT)]
    assert set(ch.recorded_at_first_link) == set(_LINK_TABLES)
    assert all(
        at == {"n": graph_projections.LINK_FORMAT} for at in ch.recorded_at_first_link.values()
    )
    assert await graph_support.applies("acme", "n")


class _HeldLinks(_Links):
    """`_Links` whose rows hold the values a fence asks about, but for the ones `revised`
    names; what a write or a replay runs on it is kept as `_Links` keeps it, a batch whose
    deduplication token its table has seen dropped. The first `fails` (a table, or "names",
    the names' resolution) times out once the edges are in."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, formats: _Formats, fails: str = "") -> None:
        from server.memory.app import edge_links, entity_resolution
        from tests.unit.claims_fake import no_erasure

        super().__init__(monkeypatch, formats)
        self.revised: set[str] = set()
        self.tokens: set[str] = set()
        self.fails = fails
        self.landed = asyncio.Event()

        async def nothing(*_: Any, **__: Any) -> None:
            return None

        async def resolve(*_: Any, **__: Any) -> None:
            await self.fail_once("names")

        no_erasure(monkeypatch)
        monkeypatch.setattr(edge_links, "get_client", lambda: self)
        monkeypatch.setattr(edge_links, "end_overtaken_edges", nothing)
        monkeypatch.setattr(entity_resolution, "resolve_entities_for_write", resolve)

    async def fail_once(self, what: str) -> None:
        if self.fails == what:
            await self.landed.wait()
            self.fails = ""
            raise TimeoutError(f"{what} timed out")

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        await self.fail_once(table)
        token = (settings or {}).get("insert_deduplication_token")
        if not token or token not in self.tokens:
            await super().insert(table, rows, settings)
        if token:
            self.tokens.add(token)
        if table == "loom.entity_edges":
            self.landed.set()

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        versions = (params or {}).get("versions") or []
        return [{"id": mid, "sha": sha} for mid, sha in versions if mid not in self.revised]

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        """A mark of a replayed failure."""

    def pairs(self) -> list[tuple[str, str]]:
        return [(r["entity_a"], r["entity_b"]) for r in self.rows.get("loom.entity_edges", [])]

    def failures(self) -> list[dict[str, Any]]:
        return self.rows.get("loom.memory_projection_failures", [])


async def _point_set(key: str, memory_id: str, ents: list[str], *, high: bool = False) -> None:
    from server.core.hashing import sha256_value
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import set_commit

    write = MemorySetInput(
        org="acme", namespace="n", agent="bot", memory_key=key, value=" met ".join(ents)
    )
    await set_commit._project_set_entities_fail_open(
        write,
        memory_id=memory_id,
        wait_visible=True,
        ents=ents,
        content_sha256=sha256_value(write.value),
        high=high,
    )


def _keep_times_out_once(monkeypatch: pytest.MonkeyPatch, formats: _Formats) -> None:
    from server.memory.store import graph_projections

    left = ["once"]

    async def keep(org: str, namespace: str, value: int, **kw: Any) -> None:
        if left:
            left.pop()
            raise TimeoutError("the format was not kept in time")
        await formats.keep(org, namespace, value, **kw)

    monkeypatch.setattr(graph_projections, "keep_link_format", keep)


@pytest.mark.relink_cursor
@pytest.mark.parametrize("revised", [False, True])
async def test_a_first_point_write_whose_format_was_not_kept_is_replayed_by_the_repair(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch, revised: bool
) -> None:
    # Fails when a memory.set whose claim failed leaves no record of its edges: no later
    # write, extractor or relink pass writes them, so the pair is lost. Revised since, the
    # row no longer states the pair, and the replay writes nothing.
    from server.memory.app.projection_failures import _row_from_ch, retry_failures

    other_id = "0b8e5f0e-6d0a-4a57-8a52-0d6f0c1a7b22"
    ch = _HeldLinks(monkeypatch, formats)
    _keep_times_out_once(monkeypatch, formats)
    await _point_set("k1", ROW_ID, ["alice", "bob"])
    assert ch.links() == 0 and ch.pairs() == []
    (failed,) = ch.failures()
    assert (failed["projection"], failed["source_operation"]) == ("entity_edges", "memory.set")
    assert failed["memory_keys"] == ["k1"] and failed["error_type"] == "TimeoutError"

    await _point_set("k2", other_id, ["carol", "dave"])
    assert ch.pairs() == [("carol", "dave")] and len(ch.failures()) == 1

    if revised:
        ch.revised.add(ROW_ID)
    (replayed,) = await retry_failures([_row_from_ch(failed)], ch=ch)
    assert replayed.resolved and not replayed.error
    linked = {(r["memory_id"], r["entity_a"]) for r in ch.rows["loom.entity_edge_rows"]}
    if revised:
        assert ch.pairs() == [("carol", "dave")] and linked == {(other_id, "carol")}
    else:
        assert ch.pairs() == [("carol", "dave"), ("alice", "bob")]
        assert linked == {(other_id, "carol"), (ROW_ID, "alice")}


@pytest.mark.relink_cursor
@pytest.mark.parametrize("fails", ["loom.entity_edge_memories", "names"])
async def test_a_replay_of_a_point_write_whose_edge_landed_counts_it_once(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    # Fails when the replay sends the edge under a token its write did not: the pair then
    # weighs two for one observation, and a read of `min_co=2` serves it.
    from server.memory.app.projection_failures import _row_from_ch, retry_failures

    ch = _HeldLinks(monkeypatch, formats, fails)
    await _point_set("k1", ROW_ID, ["alice", "bob"])
    assert ch.pairs() == [("alice", "bob")]
    (failed,) = ch.failures()
    (replayed,) = await retry_failures([_row_from_ch(failed)], ch=ch)
    assert replayed.resolved and not replayed.error
    assert ch.pairs() == [("alice", "bob")]
    (link,) = ch.rows["loom.entity_edge_memories"]
    assert (link["memory_key"], link["entity_a"], link["entity_b"]) == ("k1", "alice", "bob")

    # The same value written again is an observation of its own.
    await _point_set("k1", ROW_ID, ["alice", "bob"])
    assert ch.pairs() == [("alice", "bob")] * 2 and len(ch.failures()) == 1


@pytest.mark.relink_cursor
async def test_a_high_rows_failed_point_projection_is_not_recorded(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the value or the entities of a 'high' row reach a failure's payload.
    ch = _HeldLinks(monkeypatch, formats)
    _keep_times_out_once(monkeypatch, formats)
    await _point_set("k1", ROW_ID, ["alice", "bob"], high=True)
    assert ch.links() == 0 and ch.failures() == []


@pytest.mark.relink_cursor
async def test_a_namespace_with_links_of_an_older_build_is_claimed_legacy_by_the_writer(
    formats: _Formats, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a recoverable claim reads links it did not write as keyed.
    from server.memory.app.projection_errors import TriplesInsertFailed
    from server.memory.app.projections import write_entity_triples
    from server.memory.store import graph_projections

    ch = _Links(monkeypatch, formats)
    ch.rows["loom.entity_triple_memories"] = [{"org": "acme", "namespace": "n"}]
    ch.probe_fails = 1
    write, results = _stated("city", "m1", relations=[("user", "favourite_city", "paris")])
    with pytest.raises(TriplesInsertFailed, match="store down"):
        await write_entity_triples(write, results, ch=ch)
    await write_entity_triples(write, results, ch=ch)
    assert formats.claims == [("n", graph_projections.LEGACY)]
    assert not await graph_support.applies("acme", "n")


async def test_the_cursor_read_raises_where_a_loops_read_starts_afresh() -> None:
    # Fails when the read a graph read's switch and the relink pass use swallows a
    # store that cannot answer, or when a worker's loop stops starting afresh on one.
    class _Down:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            raise ConnectionError("store down")

    class _Stored:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            assert sql == status_store.RESUME_CURSOR_SQL and params == {"worker": plan.WORKER}
            return {"cursor": Cursor(2).text()}

    with pytest.raises(ConnectionError, match="store down"):
        await status_store.read_resume_cursor(plan.WORKER, ch=_Down())
    assert await status_store.resume_cursor(plan.WORKER, ch=_Down()) == ""
    for read in (status_store.read_resume_cursor, status_store.resume_cursor):
        assert await read(plan.WORKER, ch=_Stored()) == Cursor(2).text()


async def test_the_read_of_the_newest_cursors_is_one_statement_and_raises() -> None:
    # Fails when the gate's read swallows a store that cannot answer, reads more than
    # once, or stops bounding its wait as the read of one cursor does.
    class _Down:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            raise ConnectionError("store down")

    class _Stored:
        calls = 0

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert sql == status_store.RESUME_CURSORS_SQL and params == {"worker": plan.WORKER}
            _Stored.calls += 1
            return [{"cursor": Cursor(2).text()}, {"cursor": Cursor(1, "acme", "team").text()}]

    class _SlowRows:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            await asyncio.sleep(5.0)
            return []

    with pytest.raises(ConnectionError, match="store down"):
        await status_store.read_resume_cursors(plan.WORKER, ch=_Down())
    assert await status_store.read_resume_cursors(plan.WORKER, ch=_Stored()) == [
        Cursor(2).text(),
        Cursor(1, "acme", "team").text(),
    ]
    assert _Stored.calls == 1
    assert f"LIMIT {status_store._CURSOR_ROWS}" in status_store.RESUME_CURSORS_SQL
    assert "ORDER BY version DESC" in status_store.RESUME_CURSORS_SQL
    with pytest.raises(BackendTimeoutError):
        await status_store.read_resume_cursors(plan.WORKER, ch=_SlowRows(), timeout_s=0.01)


class _Slow:
    """A store whose cursor read does not answer in the time a test gives it."""

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {"cursor": Cursor(2).text()}


async def test_a_cursor_read_past_its_bound_raises_the_stores_timeout() -> None:
    # Fails when the bound of the read raises the builtin `TimeoutError`: a walk would
    # answer 500 where a statement past its deadline answers 504, and the supervisor
    # would take the relink pass for one cut at its deadline.
    with pytest.raises(BackendTimeoutError) as late:
        await status_store.read_resume_cursor(plan.WORKER, ch=_Slow(), timeout_s=0.01)
    assert not isinstance(late.value, TimeoutError)
    assert late.value.to_detail() == {
        "code": "BACKEND_TIMEOUT",
        "message": f"the cursor of {plan.WORKER} was not read in 0.01 s",
        "statement_class": "read",
        "timeout_s": 0.01,
    }
    # The read a worker's loop makes still starts afresh on it.
    assert await status_store.resume_cursor(plan.WORKER, ch=_Slow(), timeout_s=0.01) == ""


async def test_a_cursor_read_cut_from_outside_is_not_the_stores_timeout() -> None:
    # Fails when a deadline around the read, a cancelled task or a timeout the read
    # itself raised is reported as the read's own bound.
    with pytest.raises(TimeoutError) as outer:
        async with asyncio.timeout(0.01):
            await status_store.read_resume_cursor(plan.WORKER, ch=_Slow(), timeout_s=5.0)
    assert not isinstance(outer.value, BackendTimeoutError)

    reading = asyncio.ensure_future(
        status_store.read_resume_cursor(plan.WORKER, ch=_Slow(), timeout_s=5.0)
    )
    await asyncio.sleep(0.01)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading

    class _TimesOut:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            raise TimeoutError("the connection timed out")

    with pytest.raises(TimeoutError, match="the connection timed out"):
        await status_store.read_resume_cursor(plan.WORKER, ch=_TimesOut(), timeout_s=5.0)


def test_the_worker_is_always_on_at_its_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when the worker leaves the registry, gains a switch that defaults off, or
    # stops reading its interval setting.
    from server.settings import settings
    from server.workers import registry

    monkeypatch.setattr(settings, "graph_relink_interval_s", 120)
    (spec,) = [s for s in registry.enabled_workers() if s.name == plan.WORKER]
    # A pass that stopped inside a sweep is followed soon; a finished sweep waits the
    # setting.
    assert spec.idle_interval_seconds == 120
    assert spec.interval_seconds < 120
    assert spec.first_pass_due is not None
    assert registry.worker_meta()[plan.WORKER]["enabled"] is True


class _Store:
    """The relink pass's reads over one namespace: `unlinked` triples its key links name
    and no row link does, `unkeyed` triple links without their row's key of which the
    fill leaves `left`, nothing else to link, no org whose registry row changed, and
    `stored`, the cursor the worker's status row holds."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, unlinked: list[Candidate], *, stored: str = ""
    ) -> None:
        from server.core import org_registry
        from server.memory.app import graph_relink, triple_follow, triple_projections
        from server.memory.store import graph_relink as store

        self.unlinked = {store.TRIPLES: unlinked, store.PAIRS: []}
        self.linked: list[tfr.RowLink] = []
        self.stored = stored
        self.cursor_reads = 0
        self.unkeyed = self.left = 0
        self.fills: list[tuple[str, str]] = []
        # The window of each read of key links, and the slices the key legs read.
        self.windows: list[datetime | None] = []
        self.slices = 0
        monkeypatch.setattr(status_store, "read_resume_cursors", self.read_resume_cursors)
        monkeypatch.setattr(store, "key_slice", self.key_slice)
        monkeypatch.setattr(store, "key_links", self.key_links)
        monkeypatch.setattr(store, "namespaces_from", self.namespaces_from)
        monkeypatch.setattr(store, "unlinked_page", self.unlinked_page)
        monkeypatch.setattr(store, "link_page", self.no_page)
        monkeypatch.setattr(store, "written_keys", self.no_page)
        monkeypatch.setattr(store, "retired_page", self.no_retired)
        monkeypatch.setattr(store, "triple_links_of", self.none)
        monkeypatch.setattr(triple_follow, "kept_links", self.none)
        monkeypatch.setattr(graph_relink, "_triples_held_by_key", self.held)
        monkeypatch.setattr(triple_projections, "link_rows", self.link_rows)
        monkeypatch.setattr(org_registry, "changed_since", self.none)

    async def read_resume_cursors(self, worker: str, **_: Any) -> list[str]:
        assert worker == plan.WORKER
        self.cursor_reads += 1
        return [self.stored] if self.stored else []

    async def key_slice(
        self, ch: Any, tables: Any, *, after: str, limit: int = 0, last: str = "", **_: Any
    ) -> Any:
        from server.memory.store.graph_relink import TRIPLES, KeySlice

        self.slices += 1
        if after or tables is not TRIPLES or not self.unkeyed:
            return KeySlice("", 0)  # one slice holds the namespace's triple links
        return KeySlice(ROW_ID, self.left if last else self.unkeyed)

    async def key_links(self, ch: Any, tables: Any, *, after: str, last: str, **_: Any) -> None:
        self.fills.append((after, last))

    async def namespaces_from(self, ch: Any, *, org: str, namespace: str, limit: int) -> list:
        return [n for n in [("acme", "team")] if n >= (org, namespace)][:limit]

    async def unlinked_page(self, ch: Any, tables: Any, *, since: Any, **_: Any) -> Any:
        from server.memory.store.graph_relink import Page

        self.windows.append(since)
        return Page(False, (), self.unlinked[tables])

    async def no_retired(self, *a: Any, **k: Any) -> Any:
        from server.memory.store.graph_relink import Retired

        return Retired(False, (), [])

    async def none(self, *a: Any, **k: Any) -> list:
        return []

    async def no_page(self, *a: Any, **k: Any) -> tuple[list, bool]:
        return [], False

    async def held(self, ch: Any, at: Cursor, candidates: list[Candidate]) -> dict:
        return {}

    async def link_rows(self, scope: Any, links: list[tfr.RowLink], *, ch: Any) -> None:
        self.linked += links


def _deadline(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    from server.workers import registry

    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: seconds)


async def test_a_pass_stopped_at_its_budget_stores_where_it_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a pass cut at its budget leaves the cursor of its last full page, or
    # none: the next pass would start at the first namespace again.
    from server.memory.workers import graph_relink as worker

    _Store(monkeypatch, [_row("m1", JAZZ)])
    _deadline(monkeypatch, 0.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        outcome = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()

    stopped = Cursor.parse(ctx.cursor)
    assert (stopped.sweeps, stopped.org, stopped.namespace) == (0, "acme", "team")
    assert stopped.began and not ctx.idle
    assert (outcome["items_planned"], outcome["swept"]) == (0, False)


async def test_the_gauge_reads_the_facts_a_pass_found_unlinked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gauge is `items_planned` of the worker's last status row, which the
    # supervisor fills from the pass's outcome. Fails when the outcome stops stating
    # the facts found under that key, or a pass that found none is not `idle` (the
    # gauge reads rows whose status is ok, idle or partial).
    from server.memory.workers import graph_relink as worker

    store = _Store(monkeypatch, [_row("m1", JAZZ), _row("m2", ROCK)])
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        outcome = await worker.run_pass(ch=object())
        assert status_store.counts(outcome) == (2, 2, 2) and len(store.linked) == 2
        assert status_store.classify(success=True, outcome=outcome) == "ok"
        # A finished sweep waits the long interval, and its cursor starts the next.
        after = Cursor.parse(ctx.cursor)
        assert ctx.idle and (after.sweeps, after.org, after.began) == (1, "", "")
        assert after.since and after.keyed == 1

        # The pass after one that linked everything finds nothing.
        store.unlinked = dict.fromkeys(store.unlinked, [])
        ctx = pass_context.begin(plan.WORKER, resume_cursor=ctx.cursor)
        outcome = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert status_store.counts(outcome)[0] == 0
    assert status_store.classify(success=True, outcome=outcome) == "idle"
    assert Cursor.parse(ctx.cursor).sweeps == 2
    # Only the first pass, handed no cursor, read the stored one.
    assert store.cursor_reads == 1


async def test_the_gauge_adds_the_links_a_pass_keyed_and_not_those_it_left(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Fails when a link the pass gave its row's key is not counted on the gauge, when a
    # link it left (its row is gone) is, or when the links left are not logged.
    from server.memory.workers import graph_relink as worker

    store = _Store(monkeypatch, [_row("m1", JAZZ)])
    store.unkeyed, store.left = 5, 2
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        with caplog.at_level("INFO", logger=worker.__name__):
            outcome = await worker.run_pass(ch=object())
        # One fact linked and three links keyed; the fill ran once, over the slice read.
        assert status_store.counts(outcome) == (4, 4, 4)
        assert store.fills == [("", ROW_ID)]
        assert "2 links left without a key" in caplog.text
        assert (outcome["keyed"], Cursor.parse(ctx.cursor).keyed) == (1, 1)

        # A sweep that finds the two it left again keys nothing and reads 0.
        store.unkeyed, store.unlinked = 2, dict.fromkeys(store.unlinked, [])
        ctx = pass_context.begin(plan.WORKER, resume_cursor=ctx.cursor)
        outcome = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert status_store.counts(outcome)[0] == 0
    assert status_store.classify(success=True, outcome=outcome) == "idle"


async def test_a_slice_with_no_link_to_key_costs_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a slice whose links all carry a key runs the fill: its join reads the
    # namespace's key columns on every sweep.
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as relink_store

    reads: list[dict[str, Any]] = []

    async def key_slice(ch: Any, tables: Any, **asked: Any) -> Any:
        reads.append(asked)
        done = bool(asked["after"])
        return relink_store.KeySlice("" if done else ROW_ID, 0)

    async def key_links(*a: Any, **k: Any) -> None:
        raise AssertionError("the fill ran over a slice with nothing to key")

    monkeypatch.setattr(relink_store, "key_slice", key_slice)
    monkeypatch.setattr(relink_store, "key_links", key_links)
    progress = graph_relink.Progress(Cursor(0, "acme", "team"))
    at = progress.cursor
    page = await graph_relink._key_pair_links(object(), at, progress, graph_relink.PAGE)
    assert (page.more, page.after, progress.keyed, progress.left) == (True, (ROW_ID,), 0, 0)
    assert [r["limit"] for r in reads] == [graph_relink.KEY_ROWS]


async def test_a_pass_handed_no_cursor_fails_when_the_stored_one_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A loop that could not read its cursor hands the pass none. Fails when that pass
    # starts a sweep at zero: its status row would carry a sweep count behind one
    # already written, and a new process would read a swept namespace as before the
    # sweep.
    from server.memory.workers import graph_relink as worker

    store = _Store(monkeypatch, [_row("m1", JAZZ)])

    async def unread(name: str, **_: object) -> str:
        raise ConnectionError("cursor unread")

    monkeypatch.setattr(status_store, "read_resume_cursors", unread)
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        with pytest.raises(ConnectionError, match="cursor unread"):
            await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert (ctx.cursor, ctx.idle, store.linked) == ("", False, [])


async def test_a_pass_handed_no_cursor_continues_from_the_stored_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a pass handed no cursor starts at zero where its status row holds
    # one: the fact in a namespace the stored sweep is past would be linked, and the
    # sweeps already finished counted from zero again.
    from server.memory.workers import graph_relink as worker

    store = _Store(monkeypatch, [_row("m1", JAZZ)], stored=Cursor(1, "acme", "zoo", keyed=1).text())
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        outcome = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert (store.cursor_reads, store.linked) == (1, [])
    assert (Cursor.parse(ctx.cursor).sweeps, outcome["sweeps"]) == (2, 2)


async def test_a_pass_handed_no_cursor_starts_at_zero_when_none_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a pass handed no cursor starts its sweep without reading the stored
    # one, or when a worker that has stored none does not start a first sweep.
    from server.memory.workers import graph_relink as worker

    store = _Store(monkeypatch, [_row("m1", JAZZ)])
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER)
    try:
        outcome = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert (store.cursor_reads, len(store.linked)) == (1, 1)
    assert (Cursor.parse(ctx.cursor).sweeps, outcome["sweeps"]) == (1, 1)


async def test_a_build_that_started_no_full_sweep_starts_one_and_then_reads_what_is_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a build's first sweep reads from the window an earlier build left, so a
    # row that build wrote unlinked before it is read by no sweep; when a later sweep
    # reads every key link and row again, or runs the legs that key links; or when the
    # cursor does not name the build that started the full sweep.
    from server.memory.app import graph_relink

    store = _Store(monkeypatch, [])
    monkeypatch.setattr(graph_relink, "_sweep_start", _starts(_BEGAN, _LATER))
    build = graph_relink.this_build()
    earlier = Cursor(4, since=_BEFORE, keyed=2, orgs_since=3, build="1.4.0+0123abc")

    full = await graph_relink.relink(object(), earlier)

    assert full.swept and full.cursor == Cursor(5, since=_BEGAN, keyed=3, build=build)
    assert (store.windows, store.slices) == ([None, None], 2)

    later = await graph_relink.relink(object(), full.cursor)

    assert later.swept and later.cursor == Cursor(6, since=_LATER, keyed=4, build=build)
    window = _window(Cursor(since=_BEGAN))
    assert (store.windows[2:], store.slices) == ([window, window], 2)


async def test_a_sweep_another_build_began_is_finished_and_the_next_one_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a build that takes over a sweep under way starts it again from the
    # first namespace, or records the sweep as its own full one: the namespaces before
    # its place were read by the other build's legs.
    from server.memory.app import graph_relink

    store = _Store(monkeypatch, [])
    monkeypatch.setattr(graph_relink, "_sweep_start", _starts(_LATER))
    other = Cursor(4, "acme", "a", began=_BEGAN, since=_BEFORE, keyed=2, build="1.4.0+0123abc")

    resumed = await graph_relink.relink(object(), other)

    assert resumed.cursor == Cursor(5, since=_BEGAN, keyed=3, build=other.build)
    assert store.windows == [_window(other)] * 2 and store.slices == 0

    full = await graph_relink.relink(object(), resumed.cursor)

    assert full.cursor.build == graph_relink.this_build() and full.cursor.since == _LATER
    assert store.windows[2:] == [None, None] and store.slices == 2


async def test_this_builds_full_sweep_follows_a_sweep_another_build_began_at_the_short_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the pass that finishes a sweep another build began marks the worker
    # idle: this build's full sweep would then start `graph_relink_interval_s` later.
    from server.memory.app import graph_relink
    from server.memory.workers import graph_relink as worker

    _Store(monkeypatch, [])
    monkeypatch.setattr(graph_relink, "_sweep_start", _starts(_LATER))
    other = Cursor(4, "acme", "a", began=_BEGAN, since=_BEFORE, keyed=2, build="1.4.0+0123abc")
    _deadline(monkeypatch, 900.0)
    ctx = pass_context.begin(plan.WORKER, resume_cursor=other.text())
    try:
        resumed = await worker.run_pass(ch=object())
        assert resumed["swept"] and not ctx.idle
        ctx = pass_context.begin(plan.WORKER, resume_cursor=ctx.cursor)
        full = await worker.run_pass(ch=object())
    finally:
        pass_context.clear()
    assert full["swept"] and ctx.idle
    assert Cursor.parse(ctx.cursor).build == graph_relink.this_build()


@pytest.mark.parametrize(
    ("whole", "place", "read_from"),
    [
        # A place the build before stored in a later sweep's row leg: a row id.
        (False, (ROW_ID,), ()),
        # A later sweep's place in a namespace whose org is now read whole: its registry
        # row changed mid-sweep.
        (True, ("bot", "u1", "s1", "k1"), ""),
        # A place of the leg's own kind.
        (False, ("bot", "u1", "s1", "k1"), ("bot", "u1", "s1", "k1")),
        (True, (ROW_ID,), ROW_ID),
    ],
)
async def test_a_row_legs_place_of_the_other_kind_reads_the_leg_from_its_first_key(
    monkeypatch: pytest.MonkeyPatch, whole: bool, place: tuple[str, ...], read_from: Any
) -> None:
    # A full sweep's place in the carried and declared legs is a row id, a later
    # sweep's a row's sort key. Fails when a leg reads on from a place of the other
    # kind: the id page would bind an agent name as a UUID, or the sort-key page take a
    # one-element place, and the pass would fail at the same cursor on every retry.
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store

    asked: list[Any] = []

    async def link_page(ch: Any, tables: Any, *, after: str, **_: Any) -> tuple[list, bool]:
        asked.append(after)
        return [], False

    async def written_keys(ch: Any, *, after: tuple[str, ...], **_: Any) -> tuple[list, bool]:
        asked.append(after)
        return [], False

    monkeypatch.setattr(store, "link_page", link_page)
    monkeypatch.setattr(store, "written_keys", written_keys)
    at = Cursor(2, "acme", "team", plan.CARRIED, place, _BEGAN, _BEFORE, keyed=1)
    progress = graph_relink.Progress(at, whole=frozenset({"acme"} if whole else ()))
    for tables in (store.TRIPLES, store.PAIRS):
        read = await graph_relink._rows_page(object(), tables, at, progress, graph_relink.PAGE)
        assert read == store.Page(False, (), [])
    assert asked == [read_from, read_from]


@pytest.mark.parametrize(
    ("stored", "due"),
    [
        ("", True),
        (Cursor(3, since=_BEFORE).text(), True),
        (Cursor(3, since=_BEFORE, keyed=1, build="1.4.0+0123abc").text(), True),
        (Cursor(3, since=_BEFORE, keyed=1, build="this").text(), False),
        (Cursor(3, "acme", "team", began=_BEGAN, keyed=1, build="this").text(), False),
    ],
)
async def test_the_first_pass_is_due_at_start_until_this_build_started_a_full_sweep(
    monkeypatch: pytest.MonkeyPatch, stored: str, due: bool
) -> None:
    # Fails when a build that has started no full sweep waits out the boot stagger for
    # its first pass, or when every start of a build that started one runs a pass at once.
    from server.memory.app import graph_relink
    from server.memory.workers import graph_relink as worker

    async def newest(worker_name: str, **_: object) -> str:
        assert worker_name == plan.WORKER
        return stored

    monkeypatch.setattr(status_store, "resume_cursor", newest)
    monkeypatch.setattr(graph_relink, "this_build", lambda: "this")
    assert await worker.first_pass_due() is due


def _starts(*times: str) -> Any:
    """A `_sweep_start` that answers `times` in turn."""
    left = list(times)

    async def sweep_start(refused: list[str]) -> str:
        return left.pop(0)

    return sweep_start


@pytest.mark.parametrize(
    ("postgres", "owed", "began"),
    [
        (False, datetime(2031, 5, 1, 9, 0, 7, 250000), "2031-05-01T10:00:00"),
        (True, datetime(2031, 5, 1, 9, 0, 7, 250000), "2031-05-01T09:00:07"),
        (True, datetime(2031, 5, 1, 10, 2), "2031-05-01T10:00:00"),
        (True, None, "2031-05-01T10:00:00"),
    ],
)
async def test_a_sweep_under_postgres_begins_at_the_oldest_row_postgres_owes(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, owed: datetime | None, began: str
) -> None:
    # Fails when a sweep under Postgres begins at its own clock while Postgres still owes
    # ClickHouse an older memory row: published after the sweep passed its namespace, the
    # row is older than the next sweep's window. Under ClickHouse a write is in ClickHouse
    # when it answers: the sweep begins now and asks Postgres nothing.
    from server.core import org_registry, pg
    from server.memory.app import graph_relink
    from server.memory.store import pg_memory

    asked = 0

    async def suspended() -> list[str]:
        return ["paused"]

    async def oldest(refused: list[str]) -> datetime | None:
        nonlocal asked
        assert refused == ["paused"]  # the orgs the sweep passes hold nothing back
        asked += 1
        return owed

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_memory, "oldest_owed_row_commit", oldest)
    monkeypatch.setattr(org_registry, "work_refused", suspended)
    monkeypatch.setattr(graph_relink, "naive_utc_now", lambda: datetime(2031, 5, 1, 10, 0, 0, 5))
    _Store(monkeypatch, [_row("m1", JAZZ)])
    progress = await graph_relink.relink(object(), Cursor(), pages=0)
    assert (progress.cursor.began, asked) == (began, int(postgres))
    # A pass that continues a sweep keeps the time it began.
    progress = await graph_relink.relink(object(), progress.cursor, pages=0)
    assert (progress.cursor.began, asked) == (began, int(postgres))


async def test_a_pass_the_shut_gate_turns_away_asks_postgres_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the sweep's start is read before the cell gate: a pass that may take
    # nothing would fail on an unreachable Postgres instead of returning quietly.
    from server.core import org_registry, pg
    from server.memory.app import graph_relink
    from server.memory.store import pg_memory

    async def unreachable(refused: list[str]) -> datetime | None:
        raise pg.PostgresUnavailableError("Postgres is unreachable")

    async def shut() -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "oldest_owed_row_commit", unreachable)
    monkeypatch.setattr(org_registry, "work_refused", shut)
    progress = await graph_relink.relink(object(), Cursor(), pages=0)
    assert progress.cursor == Cursor()


# A read of `loom.memory` under FINAL, and what picks its rows when it does so by the
# whole sort key.
_FINAL_READ = re.compile(r"FROM loom\.memory(?: AS \w+)? FINAL")
_BY_SORT_KEY = re.compile(
    r"\s+PREWHERE org = \{org:String\} AND namespace = \{ns:String\}"
    r"\s+AND \(agent, user_id, session_id, memory_key\) IN"
)


# A page of a full sweep's carried and declared legs, and of a later sweep's.
_LINK_PAGE = "LIMIT {links:UInt32}"
_WRITTEN_PAGE = "ORDER BY agent, user_id, session_id, memory_key\n        LIMIT {limit:UInt32}"
# A slice of a leg that keys row links.
_KEY_SLICE = "AS slice_end"
# A page of key links of each kind, and the read of the rows of its keys that lack a link.
_TRIPLE_KEY_PAGE = "ORDER BY subject, relation, object, memory_key"
_PAIR_KEY_PAGE = "ORDER BY entity_a, entity_b, memory_key"
_JUDGED_KEY_PAGE = "arrayJoin({keys0:Array(Tuple("


@pytest.mark.parametrize("since", ["", "2031-05-01T10:00:00"])
async def test_a_later_sweep_reads_the_key_links_seen_since_and_a_page_its_own_heads(
    since: str,
) -> None:
    # Fails when a sweep after the first reads every key link or row link of a namespace
    # again, runs a leg that keys links, or when a page reads its heads under FINAL by an
    # id or a key name alone: FINAL then merges the namespace's heads, once a page. Each
    # leg finds a candidate, so the page also runs the write path's judgement of it,
    # which reads heads too.
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store
    from tests.unit.ch_fake import RecordingCH

    head = {"agent": "bot", "user_id": "u1", "session_id": "s1", "memory_key": "k1"}
    found = {**head, "id": ROW_ID, "sha": SHA}
    triple = dict(zip(("subject", "relation", "object"), JAZZ, strict=True))
    pair = {"entity_a": "jazz", "entity_b": "user"}
    winner = "0b5e7c1d-2f3a-4b6c-8d9e-0a1b2c3d4e5f"
    ch = (
        RecordingCH(strict=False)
        .on(
            "status = 'superseded'",
            lambda sql, params: (
                [{"id": ROW_ID, "superseded_by": winner}] if "FINAL" in sql else [head]
            ),
        )
        # A page of key links and the rows of their keys that lack a link, then a page
        # of rows, of each kind, and the facts a row links.
        .on(_TRIPLE_KEY_PAGE, lambda sql, params: [{**triple, "memory_key": "k1"}])
        .on(_PAIR_KEY_PAGE, lambda sql, params: [{**pair, "memory_key": "k1"}])
        .on(_JUDGED_KEY_PAGE, lambda sql, params: [{**found, **triple, **pair}])
        .on(_LINK_PAGE, lambda sql, params: [{"id": ROW_ID}])
        .on(_WRITTEN_PAGE, lambda sql, params: [head])
        .on("FROM loom.entity_triple_rows AS l", lambda sql, params: [{**found, **triple}])
        .on("FROM loom.entity_edge_rows AS l", lambda sql, params: [{**found, **pair}])
        .on("SELECT DISTINCT subject, relation, object", lambda sql, params: [triple])
        # A slice of links that all carry their key, then none after it.
        .on(
            _KEY_SLICE,
            lambda sql, params: (
                [] if "after" in params else [{"links": 1, "last": ROW_ID, "unkeyed": 0}]
            ),
        )
    )
    cursor = Cursor(1, "acme", "team", since=since)
    window = _window(cursor)

    progress = await graph_relink.relink_namespace(ch, cursor)

    assert progress.finished
    keys = [*ch.statements(_TRIPLE_KEY_PAGE), *ch.statements(_PAIR_KEY_PAGE)]
    assert len(keys) == 2
    for read in keys:
        assert ("seen_at >= {since:DateTime}" in read.sql) == bool(since)
        assert read.params.get("since") == window
    # The rows of a page's key links are read with the key links bound, not read again.
    judged = ch.statements(_JUDGED_KEY_PAGE)
    assert len(judged) == 2
    assert not any("_memories" in read.sql for read in judged)
    assert [read.params["keys0"] for read in judged] == [[(*JAZZ, "k1")], [("jazz", "user", "k1")]]
    # A full sweep keys the row links and pages through them; a later one reads the
    # rows written since, by `loom.memory`'s sort key.
    assert len(ch.statements(_KEY_SLICE)) == (0 if since else 4)
    assert len(ch.statements(_LINK_PAGE)) == (0 if since else 2)
    written = [read for read in ch.statements(_WRITTEN_PAGE) if "superseded" not in read.sql]
    assert len(written) == (2 if since else 0)
    assert all(read.params["since"] == window for read in written)
    # The judgement of the candidates: the key links of their triples and pairs, the
    # links of the facts their rows carry, and the rows along their retirements.
    for judged in ("live AS (", "held_by_key AS (", "FROM links AS l", "AS holds_facts"):
        assert ch.statements(judged), judged
    # What a page whose pair a row holds reads of the rest of that row's pairs.
    await store.unlinked_of_rows(ch, store.PAIRS, org="acme", namespace="team", rows=[ROW_ID])
    finals = [(s.sql, m.end()) for s in ch.statements() for m in _FINAL_READ.finditer(s.sql)]
    # Seven of the pass's own (both key legs, the carried and declared legs, the retired
    # rows, a row's values and the rest of its pairs) and seven of the judgement's (two
    # of the triples and three of the pairs a row holds by its key's link, the links of
    # what a row carries, the rows along a retirement).
    assert len(finals) == 14
    assert all(_BY_SORT_KEY.match(sql, end) for sql, end in finals), [
        sql[end : end + 120] for sql, end in finals if not _BY_SORT_KEY.match(sql, end)
    ]


async def test_a_suspended_org_holds_no_other_orgs_window_back_and_is_read_whole_once_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a sweep that passed a suspended org holds the next window back for
    # every org, or when the sweep after the org's registry row changed reads it from
    # that window: what it wrote before it was suspended would then be read by no sweep.
    # Fails too when a sweep keeps the seq of its last pass: the first pass is cut after
    # the suspended org and judges orgs by an older map than the pass after it. Fails
    # when a sweep runs a key leg in an org it reads from a window, or none in the org it
    # reads whole: a link written there without its row's key before the suspension
    # would get it from no sweep.
    from server.core import org_registry
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store
    from server.memory.store.graph_relink import Page

    refusals, seqs = [["paused"], ["paused"], []], [7, 9, 12]
    asked: list[tuple[int, datetime | None]] = []
    reads: list[tuple[str, datetime | None]] = []

    async def work_refused() -> list[str]:
        return refusals.pop(0)

    async def changed_since(seq: int, at: datetime) -> list[str]:
        asked.append((seq, at))
        return ["paused"] if seq == 7 else []

    async def namespaces_from(ch: Any, *, org: str, namespace: str, limit: int) -> list:
        names = [("acme", "team"), ("paused", "team"), ("zeta", "team")]
        return [n for n in names if n >= (org, namespace)][:limit]

    async def unlinked_page(ch: Any, tables: Any, *, org: str, since: Any, **_: Any) -> Page:
        reads.append((org, since))
        return Page(False, (), [])

    async def sweep_start(refused: list[str]) -> str:
        return _LATER

    stub = _Store(monkeypatch, [])
    monkeypatch.setattr(store, "namespaces_from", namespaces_from)
    monkeypatch.setattr(store, "unlinked_page", unlinked_page)
    monkeypatch.setattr(graph_relink, "_sweep_start", sweep_start)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "work_seq", lambda: seqs.pop(0))
    monkeypatch.setattr(org_registry, "changed_since", changed_since)
    window = _window(Cursor(since=_BEFORE))

    # A page per leg in the first namespace, then the cut in the third.
    build = graph_relink.this_build()
    cursor = Cursor(
        1, began=_BEGAN, since=_BEFORE, keyed=1, orgs_began=9, orgs_since=3, build=build
    )
    cut = await graph_relink.relink(object(), cursor, pages=len(plan.LEGS) - len(plan.KEY_LEGS))
    assert (cut.swept, cut.cursor.org) == (False, "zeta")
    done = await graph_relink.relink(object(), Cursor.parse(cut.cursor.text()))

    assert done.swept
    assert done.cursor == Cursor(2, since=_BEGAN, keyed=2, orgs_since=7, build=build)
    assert asked == [(3, window), (3, window)]
    assert reads == [("acme", window)] * 2 + [("zeta", window)] * 2
    assert stub.slices == 0

    # Active again, its row changed past the seq the sweep before judged it by.
    asked.clear()
    reads.clear()
    back = await graph_relink.relink(object(), done.cursor)

    assert back.swept
    assert back.cursor == Cursor(3, since=_LATER, keyed=3, orgs_since=12, build=build)
    window = _window(Cursor(since=_BEGAN))
    assert asked == [(7, window)]
    assert reads == [("acme", window)] * 2 + [("paused", None)] * 2 + [("zeta", window)] * 2
    assert stub.slices == 2  # both key legs, in the org read whole only


async def test_a_gate_that_shuts_mid_pass_holds_the_cursor_at_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a pass steps past the namespaces a shut cell gate refuses, as it steps
    # past a suspended org's: it would end the sweep and move the window past what those
    # active orgs wrote, which no later sweep reads.
    from server.core import cell, org_registry
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store
    from server.memory.store.graph_relink import Page
    from server.settings import settings

    reason = {"now": ""}
    reads: list[str] = []

    async def namespaces_from(ch: Any, *, org: str, namespace: str, limit: int) -> list:
        names = [("acme", "team"), ("beta", "team"), ("zeta", "team")]
        return [n for n in names if n >= (org, namespace)][:limit]

    async def unlinked_page(ch: Any, tables: Any, *, org: str, **_: Any) -> Page:
        reads.append(org)
        if org == "acme":  # the cell's rows go unread past the stale bound
            reason["now"] = "the cell's rows were last read 601 s ago"
        return Page(False, (), [])

    _Store(monkeypatch, [])
    monkeypatch.setattr(store, "namespaces_from", namespaces_from)
    monkeypatch.setattr(store, "unlinked_page", unlinked_page)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_holds", True)
    monkeypatch.setattr(org_registry, "_orgs", dict.fromkeys(["acme", "beta", "zeta"], "active"))
    monkeypatch.setattr(org_registry, "_cursor", 9)
    monkeypatch.setattr(cell, "gate_reason", lambda: reason["now"])
    cursor = Cursor(1, began=_BEGAN, since=_BEFORE, keyed=1, orgs_began=9, orgs_since=3)

    held = await graph_relink.relink(object(), cursor)

    assert not held.swept and reads == ["acme"] * 2
    assert held.cursor == replace(cursor, org="beta", namespace="team")
    # Open again: the next pass reads on from there and ends the sweep.
    reason["now"] = ""
    done = await graph_relink.relink(object(), held.cursor)

    assert done.swept and done.cursor == Cursor(2, since=_BEGAN, keyed=2, orgs_since=9)
    assert reads == ["acme"] * 2 + ["beta"] * 2 + ["zeta"] * 2


async def test_the_pair_leg_reads_a_row_s_value_of_any_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pair leg does not read a stored value of any depth the parser
    reads: the leg links the pair the value names and returns its page."""
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store

    value: Any = "alice wrote to bob"
    for level in range(5_000):
        value = [value] if level % 2 else {"note": value}
    found = [_row(ROW_ID, ("alice", "bob"))]
    inserted: list[PairLink] = []

    async def ids(*_a: Any, **_k: Any) -> tuple[list[str], bool]:
        return [ROW_ID], False

    async def candidates(*_a: Any, **_k: Any) -> list[Candidate]:
        return found

    async def values_of(*_a: Any, **_k: Any) -> dict[str, tuple[Any, list[str]]]:
        return {ROW_ID: (json.dumps(value), ["alice", "bob"])}

    async def insert(ch: Any, at: Cursor, links: list[PairLink]) -> None:
        inserted.extend(links)

    monkeypatch.setattr(store, "link_page", ids)
    monkeypatch.setattr(store, "rows_linking_another_value", candidates)
    monkeypatch.setattr(store, "values_of", values_of)
    monkeypatch.setattr(graph_relink, "_insert_pair_links", insert)
    at = Cursor(org="acme", namespace="team")
    progress = graph_relink.Progress(at)
    read = await graph_relink._link_declared_pairs(None, at, progress, 10)
    assert read == store.Page(False, (ROW_ID,), found)
    assert inserted == [PairLink(ROW_ID, SHA, KEY, ("alice", "bob"))]
    assert progress.found == 1


class _Read:
    """A client whose first read answers `rows`, in its table's order, and whose later
    reads answer none; `params` holds each read's parameters."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.params.append(dict(params or {}))
        return self.rows if len(self.params) == 1 else []


def _copies(
    *keys: tuple[str, ...], columns: tuple[str, ...], copies: int = 2
) -> list[dict[str, Any]]:
    """Each of `keys` as `copies` rows, as a key's stored copies are read."""
    return [dict(zip(columns, key, strict=True)) for key in keys for _ in range(copies)]


_PAIR = ("entity_a", "entity_b", "memory_key")
_SORT = ("agent", "user_id", "session_id", "memory_key")


@pytest.mark.parametrize(("limit", "more"), [(6, True), (7, False)])
async def test_a_page_of_key_links_names_each_key_once_and_reads_on_after_a_full_read(
    limit: int, more: bool
) -> None:
    # Fails when a key's stored copies (one for each month it was seen in) land in the
    # page twice, or when the leg ends at a page whose keys are fewer than its size
    # although its read filled it: a later sweep reads only the key links seen since, so
    # the keys after it would wait for the next full sweep.
    from server.memory.store import graph_relink as store

    keys = [("a", "b", "k1"), ("a", "b", "k2"), ("a", "c", "k1")]
    ch = _Read(_copies(*keys, columns=_PAIR))

    page = await store.unlinked_page(
        ch, store.PAIRS, org="acme", namespace="team", after=(), limit=limit, since=None
    )

    assert (page.more, page.after) == (more, (*keys[-1], ""))
    # The rows of the page's keys are read with each key bound once.
    assert ch.params[1]["keys0"] == keys


@pytest.mark.parametrize(
    ("ids", "limit", "links", "page", "more"),
    [
        # A row's links are read together: each row once, and more follow a full read.
        (["r1", "r1", "r1", "r2", "r3", "r3"], 5, 6, ["r1", "r2", "r3"], True),
        (["r1", "r1", "r1", "r2", "r3", "r3"], 5, 7, ["r1", "r2", "r3"], False),
        # More rows than the page holds: cut at its size, and the rest follow.
        (["r1", "r1", "r2", "r3", "r3"], 2, 7, ["r1", "r2"], True),
    ],
)
async def test_a_page_of_row_ids_names_each_row_once_and_holds_at_most_its_size(
    ids: list[str], limit: int, links: int, page: list[str], more: bool
) -> None:
    # Fails when a row of many links fills a page with its id, when a page binds more ids
    # than its size, or when the leg ends at a page that holds fewer than its size
    # although its read filled it.
    from server.memory.store import graph_relink as store

    ch = _Read([{"id": i} for i in ids])

    read = await store.link_page(
        ch, store.PAIRS, org="acme", namespace="team", after="", limit=limit, links=links
    )

    assert read == (page, more)


@pytest.mark.parametrize(("limit", "more"), [(4, True), (5, False)])
async def test_a_page_of_sort_keys_names_each_key_once_and_reads_on_after_a_full_read(
    limit: int, more: bool
) -> None:
    # Fails when two stored versions of one key land in a page of written keys, or of
    # retired rows, twice, or when the leg ends at a page whose keys are fewer than its
    # size although its read filled it.
    from server.memory.store import graph_relink as store

    keys = [("bot", "u", "-", "k1"), ("bot", "u", "-", "k2")]
    scope: dict[str, Any] = {"org": "acme", "namespace": "team", "after": (), "limit": limit}

    written = await store.written_keys(
        _Read(_copies(*keys, columns=_SORT)), **scope, since=datetime(2031, 5, 1)
    )
    ch = _Read(_copies(*keys, columns=_SORT))
    retired = await store.retired_page(ch, **scope, since=None)

    assert written == (keys, more)
    assert (retired.more, retired.after) == (more, keys[-1])
    # The heads of the page's keys are read with each key bound once.
    assert ch.params[1]["keys"] == keys


@pytest.mark.parametrize("whole", [True, False])
async def test_a_row_legs_page_reads_on_when_its_read_filled_however_few_rows_it_names(
    monkeypatch: pytest.MonkeyPatch, whole: bool
) -> None:
    # Fails when the carried or declared leg decides whether more follow from the rows a
    # page names rather than from the read: a page of rows with many links each, or of
    # keys read in several versions, names fewer than its size, and the leg would end there.
    from server.memory.app import graph_relink
    from server.memory.store import graph_relink as store

    key = ("bot", "u1", "s1", "k1")

    async def link_page(*_a: Any, **_k: Any) -> tuple[list[str], bool]:
        return [ROW_ID], True

    async def written_keys(*_a: Any, **_k: Any) -> tuple[list[tuple[str, ...]], bool]:
        return [key], True

    async def none(*_a: Any, **_k: Any) -> list[Candidate]:
        return []

    monkeypatch.setattr(store, "link_page", link_page)
    monkeypatch.setattr(store, "written_keys", written_keys)
    monkeypatch.setattr(store, "rows_linking_another_value", none)
    monkeypatch.setattr(store, "written_rows_linking_another_value", none)
    at = Cursor(2, "acme", "team", plan.CARRIED, (), _BEGAN, _BEFORE, keyed=1)
    progress = graph_relink.Progress(at, whole=frozenset({"acme"} if whole else ()))

    read = await graph_relink._rows_page(object(), store.PAIRS, at, progress, 10)

    assert read == store.Page(True, (ROW_ID,) if whole else key, [])
