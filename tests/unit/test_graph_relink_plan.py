"""The relink pass's plan: the link each kind of row gets, the cursor a pass leaves, and
the worker's place in the registry."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError
from server.memory.app import graph_support
from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.graph_relink import Candidate, Cursor, PairLink
from server.workers import pass_context, status_store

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


def test_a_pair_linked_at_another_value_is_linked_only_when_the_row_names_both() -> None:
    # Fails when a pair one of whose entities the row no longer names, or a pair of a
    # row that stores no entity, is linked at the row's current value.
    candidates = [
        _row("m1", ("alice", "bob")),
        _row("m1", ("alice", "paris")),
        _row("m2", ("alice", "bob")),
    ]
    links = plan.declared_pair_links(candidates, {"m1": ["alice", "bob"], "m2": []})
    assert links == [PairLink("m1", SHA, "u1", ("alice", "bob"))]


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
        Cursor(0, "acme", "team", plan.TRIPLE_KEYS, ("user", "like", "jazz", "k", "")),
        Cursor(1, "acme", "team", plan.KEPT, ("bot", "u1", "s1", "k")),
        Cursor(2, "acme", "team", plan.DECLARED, (), "2031-05-01T10:00:00", "2031-05-01T08:00:00"),
        Cursor(3, since="2031-05-01T10:00:00"),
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
    # The sweep's times stay when the namespace itself is too long to store.
    lost = Cursor(1, "o" * 600, "team", began="2031-05-01T10:00:00", since="2031-05-01T08:00:00")
    assert Cursor.parse(lost.text()) == Cursor(
        1, began="2031-05-01T10:00:00", since="2031-05-01T08:00:00"
    )


def test_the_stored_cursor_is_as_wide_as_the_status_row_keeps() -> None:
    # Fails when the stored width shrinks: the cursor would be cut in the store, read
    # back as none, and the count of finished sweeps would return to 0.
    assert plan.MAX_CURSOR == pass_context.MAX_CURSOR == status_store._CURSOR_LIMIT


def test_a_first_sweep_reads_every_row_and_a_later_one_those_written_since() -> None:
    # Fails when a first sweep skips rows by their time, or a later sweep reads from
    # the time it began itself, which would miss a row written while it ran.
    assert Cursor().written_since() is None
    assert Cursor(0, began="2031-05-01T10:00:00").written_since() is None
    later = Cursor(1, began="2031-05-01T10:00:00", since="2031-05-01T08:00:00")
    assert later.written_since() == datetime(2031, 5, 1, 7, 55)
    assert Cursor(1, since="not a time").written_since() is None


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


@pytest.mark.relink_cursor
async def test_the_gate_never_moves_back(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when a lost or older cursor row closes a namespace's gate again.
    stored = [Cursor(0, "acme", "team").text(), "", Cursor(0, "acme", "a").text()]

    async def cursor_row(worker: str, **_: object) -> str:
        assert worker == plan.WORKER
        return stored.pop(0)

    monkeypatch.setattr(status_store, "read_resume_cursor", cursor_row)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    assert await graph_support.applies("acme", "b")
    assert not await graph_support.applies("acme", "zoo")  # reads the lost row
    assert not await graph_support.applies("acme", "zoo")  # reads the older row
    assert await graph_support.applies("acme", "b") and not stored


@pytest.mark.relink_cursor
async def test_a_cursor_that_cannot_be_read_raises_and_is_read_again_by_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a failed read answers as before the sweep, or is trusted for the
    # refresh period: a swept namespace would follow every open pair meanwhile.
    reads: list[str] = []

    async def cursor_row(worker: str, **_: object) -> str:
        reads.append(worker)
        if len(reads) == 1:
            raise ConnectionError("cursor unread")
        return Cursor(1).text()

    monkeypatch.setattr(status_store, "read_resume_cursor", cursor_row)
    with pytest.raises(ConnectionError, match="cursor unread"):
        await graph_support.applies("acme", "team")
    # The refresh period has not passed: only a read that answered starts it.
    assert await graph_support.applies("acme", "team")
    assert reads == [plan.WORKER, plan.WORKER]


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
    and no row link does, nothing else to link, and `stored`, the cursor the worker's
    status row holds."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, unlinked: list[Candidate], *, stored: str = ""
    ) -> None:
        from server.memory.app import graph_relink, triple_follow, triple_projections
        from server.memory.store import graph_relink as store

        self.unlinked = {store.TRIPLES: unlinked, store.PAIRS: []}
        self.linked: list[tfr.RowLink] = []
        self.stored = stored
        self.cursor_reads = 0
        monkeypatch.setattr(status_store, "read_resume_cursor", self.read_resume_cursor)
        monkeypatch.setattr(store, "namespaces_from", self.namespaces_from)
        monkeypatch.setattr(store, "unlinked_page", self.unlinked_page)
        monkeypatch.setattr(store, "rows_linking_another_value", self.no_page)
        monkeypatch.setattr(store, "retired_page", self.no_retired)
        monkeypatch.setattr(store, "triple_links_of", self.none)
        monkeypatch.setattr(triple_follow, "kept_links", self.none)
        monkeypatch.setattr(graph_relink, "_triples_held_by_key", self.held)
        monkeypatch.setattr(triple_projections, "link_rows", self.link_rows)

    async def read_resume_cursor(self, worker: str, **_: Any) -> str:
        assert worker == plan.WORKER
        self.cursor_reads += 1
        return self.stored

    async def namespaces_from(self, ch: Any, *, org: str, namespace: str, limit: int) -> list:
        return [n for n in [("acme", "team")] if n >= (org, namespace)][:limit]

    async def unlinked_page(self, ch: Any, tables: Any, **_: Any) -> Any:
        from server.memory.store.graph_relink import Page

        return Page(False, (), self.unlinked[tables])

    async def no_page(self, *a: Any, **k: Any) -> Any:
        from server.memory.store.graph_relink import Page

        return Page(False, (), [])

    async def no_retired(self, *a: Any, **k: Any) -> Any:
        from server.memory.store.graph_relink import Retired

        return Retired(False, (), [])

    async def none(self, *a: Any, **k: Any) -> list:
        return []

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
        assert after.since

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

    monkeypatch.setattr(status_store, "read_resume_cursor", unread)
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

    store = _Store(monkeypatch, [_row("m1", JAZZ)], stored=Cursor(1, "acme", "zoo").text())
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
