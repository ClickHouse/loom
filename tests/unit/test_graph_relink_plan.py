"""The relink pass's plan: the link each kind of row gets, the cursor a pass leaves, and
the worker's place in the registry."""

from __future__ import annotations

import pytest

from server.memory.app import graph_support
from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.graph_relink import Candidate, Cursor, PairLink

JAZZ = ("user", "like", "jazz")
ROCK = ("user", "like", "rock")
SHA = "a" * 64


def _row(memory_id: str, fact: tuple[str, ...], key: str = "k") -> Candidate:
    return Candidate(memory_id, "u1", SHA, fact, key)


def test_a_triple_its_row_holds_is_linked_at_the_rows_value_as_the_plane_links_it() -> None:
    # Fails when a held triple is linked as one the row's extractor stated: the row
    # would then read as linked, and hold none of the triples a later page names.
    links = plan.key_triple_links([_row("m1", JAZZ)], {JAZZ: {"m1"}})
    assert links == [tfr.RowLink("m1", SHA, "u1", JAZZ, True)]


def test_a_triple_its_row_does_not_hold_is_linked_at_no_value() -> None:
    # Fails when a triple another row holds, or no row does, is linked at this row's
    # current value, or as a link the triple plane wrote for the row.
    links = plan.key_triple_links([_row("m1", JAZZ), _row("m1", ROCK)], {JAZZ: {"m2"}})
    assert links == [
        tfr.RowLink("m1", "", "u1", JAZZ, False),
        tfr.RowLink("m1", "", "u1", ROCK, False),
    ]


def test_a_row_linked_at_another_value_is_linked_only_for_what_it_holds_by_its_key() -> None:
    # Fails when a triple the row dropped is linked at its current value.
    links = plan.held_triple_links([_row("m1", JAZZ), _row("m1", ROCK)], {JAZZ: {"m1"}})
    assert links == [tfr.RowLink("m1", SHA, "u1", JAZZ, True)]


def test_a_pair_is_linked_at_the_rows_value_only_when_the_row_holds_it() -> None:
    # Fails when a pair the row does not hold is linked at its value, or a held one at
    # no value.
    held = {("m1", "alice", "bob")}
    links = plan.key_pair_links([_row("m1", ("alice", "bob")), _row("m2", ("alice", "bob"))], held)
    assert links == [
        PairLink("m1", SHA, "u1", ("alice", "bob")),
        PairLink("m2", "", "u1", ("alice", "bob")),
    ]


def test_the_rows_to_complete_are_those_holding_a_pair() -> None:
    held = {("m1", "alice", "bob")}
    candidates = [_row("m1", ("alice", "bob")), _row("m2", ("alice", "cara"))]
    assert plan.rows_to_complete(candidates, held) == {"m1"}


def test_an_insert_never_cuts_a_rows_links() -> None:
    # Fails when two links of one row land in two inserts: between them the row reads
    # as linked and holds only the first.
    links = [PairLink(m, SHA, "u1", ("a", str(i))) for m in ("m1", "m2", "m3") for i in range(3)]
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
    ],
)
def test_a_cursor_is_read_back_as_it_was_stored(cursor: Cursor) -> None:
    text = cursor.text()
    assert text and len(text) <= plan.MAX_CURSOR
    assert Cursor.parse(text) == cursor


def test_a_key_too_long_to_store_restarts_its_leg_and_keeps_the_namespace() -> None:
    # Fails when a long key cuts the cursor in the store, which would read as no cursor
    # and send the sweep back to its first namespace.
    cursor = Cursor(0, "acme", "team", plan.PAIR_KEYS, ("x" * 600, "y", "k"))
    text = cursor.text()
    assert len(text) <= plan.MAX_CURSOR
    assert Cursor.parse(text) == Cursor(0, "acme", "team", plan.PAIR_KEYS)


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
    assert Cursor(1).passed("zeta", "a")


async def test_the_gate_never_moves_back(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a lost or older cursor row closes a namespace's gate again.
    from server.workers import status_store

    stored = [Cursor(0, "acme", "team").text(), "", Cursor(0, "acme", "a").text()]

    async def cursor_row(worker: str, **_: object) -> str:
        assert worker == plan.WORKER
        return stored.pop(0)

    monkeypatch.setattr(status_store, "resume_cursor", cursor_row)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    try:
        assert await graph_support.applies("acme", "b")
        assert not await graph_support.applies("acme", "zoo")  # reads the lost row
        assert not await graph_support.applies("acme", "zoo")  # reads the older row
        assert await graph_support.applies("acme", "b") and not stored
    finally:
        graph_support.forget()


def test_the_worker_is_always_on_at_its_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when the worker leaves the registry, gains a switch that defaults off, or
    # stops reading its interval setting.
    from server.settings import settings
    from server.workers import registry

    monkeypatch.setattr(settings, "graph_relink_interval_s", 120)
    (spec,) = [s for s in registry.enabled_workers() if s.name == plan.WORKER]
    assert spec.interval_seconds == 120
    assert spec.first_pass_due is not None
    assert registry.worker_meta()[plan.WORKER]["enabled"] is True
