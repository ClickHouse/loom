"""Under the Postgres authority a search's overlay, and each wait it makes, follow the
revisions the caller's read scope reads alone: under `own_user` the user's, under
`own_session` the session's. Another user's, or another session's, owed, parked or marked
write neither pushes a namespace past `LOOM_PG_SEARCH_OVERLAY_ROWS`, nor names
`writes_parked`, nor is waited for, confirmed or overlaid (`pg_memory.gap`'s `read`,
`pg_validation.admit_readable`'s `read`)."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

import server.embedding
from server.core import diagnostics, label_scope, pg, unconfirmed
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    read_filters_bound,
    row_in_read_scope,
)
from server.memory.app.search import pg_validation
from server.memory.store import pg_memory
from server.settings import settings
from tests.unit.test_search_overlay import (
    _HIDES,
    _MEMORY,
    _SELF_MANAGED,
    _marker,
    _record,
    _row,
    _Search,
)

# The caller reads every row of "n" by its labels; its read scope narrows it.
_WHOLE = label_scope.LabelScope(targets=("n",))
_OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)
_OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s")


@pytest.fixture(autouse=True)
def _embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    """The embedder's model is the one the writers staged vectors under."""
    monkeypatch.setattr(server.embedding, "get_embedder", lambda: SimpleNamespace(model_name="m"))


def _of(key: str, version: int, user: str, session: str, **over: Any) -> dict[str, Any]:
    return _row(key, version, user_id=user, session_id=session, **over)


class _Scoped(_Search):
    """`_Search` by a caller whose read scope is `read`, over "n", which its label scope
    `scope` reads whole unless it is `_HIDES`. The gap statement answers every delivery and
    marker of its namespaces; the read scope's statement (`_read_gap_sql`) those whose
    revision's journal row lies inside `read` or is not found, and a direct write's marker;
    the wait over the revisions a caller reads keeps those `scope` admits inside `read`.
    Counts the statements sent outside private work."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        read: ReadFilters,
        scope: label_scope.LabelScope = _WHOLE,
    ) -> None:
        super().__init__(monkeypatch, scope)
        self.read = read
        self.public: list[str] = []
        # The identity of a write outside the read scope: another user's under `own_user`,
        # the caller's user's in another session under `own_session`.
        self.other = ("v", "-") if read.scope == "own_user" else ("u", "s2")

    def mine(self, key: str, version: int, **over: Any) -> dict[str, Any]:
        return _of(key, version, "u", self.read.session_id or "-", **over)

    def theirs(self, key: str, version: int, **over: Any) -> dict[str, Any]:
        return _of(key, version, *self.other, **over)

    def owe(
        self,
        seq: int,
        row: dict[str, Any] | None,
        *,
        namespace: str = "n",
        parked: bool = False,
        **over: Any,
    ) -> None:
        """An owed or parked delivery whose writer staged its vectors under its row's own
        identity, so the overlay scores it."""
        if row is not None:
            over = {"staged_user_id": row["user_id"], "staged_session_id": row["session_id"]} | over
        super().owe(seq, row, namespace=namespace, parked=parked, **over)

    async def outcome(
        self, namespaces: tuple[str, ...] = ("n",), cap_s: float | None = None
    ) -> tuple[Any, ...]:
        with read_filters_bound(None, self.read):
            *answer, _ = await super().outcome(namespaces, cap_s)
        return (*answer, len(self.public))

    def _inside(self, namespace: str, seq: int | None) -> bool:
        rows = [r for n, s, r, _, _ in self.revisions if (n, s) == (namespace, seq)]
        row = rows[0] if rows else None
        return row is None or row_in_read_scope(self.read, row["user_id"], row["session_id"])

    async def _fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if not diagnostics.codes_only():
            self.public.append(sql)
        if "AS past" not in sql:
            return await super()._fetch(sql, *args)
        out: list[dict[str, Any]] = []
        for namespace in args[1]:
            kept = [
                r
                for r in self.store.records
                if r["namespace"] == namespace
                and (r["seq"] is not None or r["marker"] is not None)
                and self._inside(namespace, r["seq"])
            ]
            deliveries = [r for r in kept if r["marker"] is None]
            owing = any(not r["parked"] for r in deliveries)
            out += [{**r, "owing": owing, "past": False} for r in deliveries] or [
                _record(namespace, None, None)
            ]
            out += [{**r, "past": False} for r in kept if r["marker"] is not None]
        return out

    async def _unpublished(
        self,
        org: str,
        namespaces: Any,
        owed: int,
        *,
        marked: bool,
        scope: label_scope.LabelScope,
        parked: Any = None,
        read: ReadFilters = WHOLE_NAMESPACE,
    ) -> pg_memory.Pending:
        """The revisions the wait keeps: those `scope` admits inside `read`, or whose row
        is not found."""
        kept = [
            (n, s, row, p, m)
            for n, s, row, p, m in self.revisions
            if n in namespaces
            and (
                row is None
                or label_scope.admits(row, scope, table=_MEMORY)
                and row_in_read_scope(read, row["user_id"], row["session_id"])
            )
        ]
        found = [
            pg_memory.Unpublished(n, s, m) for n, s, _, p, m in kept if not p and (marked or not m)
        ]
        held = parked is not None and any(p and row is not None for _, _, row, p, _ in kept)
        return pg_memory.Pending(found, held)


# What a world holds beside the caller's own writes.
Write = Callable[[_Scoped], None]


def _owed_within_the_cap(search: _Scoped) -> None:
    search.owe(1, search.theirs("h1", 1))


def _owed_past_the_cap(search: _Scoped) -> None:
    for seq in (1, 2, 3):
        search.owe(seq, search.theirs(f"h{seq}", seq))


def _parked_head_unserved(search: _Scoped) -> None:
    """A parked live head the overlay gets no document of: its writer staged no vectors."""
    search.owe(1, search.theirs("h1", 1), parked=True, embedding=None, key_embedding=None)


def _parked_past_the_cap(search: _Scoped) -> None:
    for seq in (1, 2, 3):
        search.owe(seq, search.theirs(f"h{seq}", seq), parked=True)
    search.store.value = True  # the probe finds a parked live head, whoever's it is


def _marked_stage_lost(search: _Scoped) -> None:
    """A published revision whose marker stands and whose staged vectors are gone, while
    its key's head serves a live embedded row from it."""
    search.mark(7, 1, search.theirs("h1", 1), embedding=None, key_embedding=None)


_OUTSIDE = [
    pytest.param(_owed_within_the_cap, id="owed-within-the-cap"),
    pytest.param(_owed_past_the_cap, id="owed-past-the-cap"),
    pytest.param(_parked_head_unserved, id="parked-head-unserved"),
    pytest.param(_parked_past_the_cap, id="parked-past-the-cap"),
    pytest.param(_marked_stage_lost, id="marked-stage-lost"),
]


def _none(search: _Scoped) -> None:
    """The caller wrote nothing that is still owed."""


def _own_owed(search: _Scoped) -> None:
    """The caller's own write, still owed: beside three deliveries of another, the
    deliveries of "n" pass the cap of two together, and alone they do not."""
    search.owe(9, search.mine("mine", 9))


_READS = [
    pytest.param(_OWN_USER, id="own_user"),
    pytest.param(_OWN_SESSION, id="own_session"),
]


async def _world(
    monkeypatch: pytest.MonkeyPatch,
    read: ReadFilters,
    *writes: Write,
    scope: label_scope.LabelScope = _WHOLE,
) -> tuple[Any, ...]:
    search = _Scoped(monkeypatch, read, scope)
    for write in writes:
        write(search)
    return await search.outcome()


@pytest.mark.parametrize("read", _READS)
@pytest.mark.parametrize("readable", [_none, _own_owed])
@pytest.mark.parametrize("outside", _OUTSIDE)
async def test_a_revision_outside_the_read_scope_changes_neither_the_cap_nor_the_wait(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters, readable: Write, outside: Write
) -> None:
    """Two worlds on self-managed replicas, one holding another user's revision of "n"
    (under `own_session`, one of the caller's user in another session) that ClickHouse
    lacks, whose delivery parked, or whose marker stands with its stage gone. Fails when
    the search overlays it, waits, reads sequentially, asks a replica for a marker, names
    a parked write or sends a statement outside private work in one world and not the
    other. With the caller's own owed write beside three such deliveries, the cap would
    be reached in one world alone."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    expected = await _world(monkeypatch, read, readable)
    assert expected[:2] == (({"n": ["mine"]}, False) if readable is _own_owed else ({}, False))
    assert await _world(monkeypatch, read, readable, outside) == expected


@pytest.mark.parametrize("read", _READS)
@pytest.mark.parametrize("readable", [_none, _own_owed])
@pytest.mark.parametrize("outside", _OUTSIDE)
async def test_a_revision_outside_the_read_scope_holds_no_wait_of_a_name_the_label_scope_narrows(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters, readable: Write, outside: Write
) -> None:
    """The same two worlds, over "n" whose rows the caller's label scope may leave out
    (`_HIDES`), which has no gap read and is waited for by the revisions the caller reads
    (`pg_validation.admit_readable`, with the read scope). Fails when another user's (or
    another session's) revision there is waited for, makes the search read sequentially,
    has its marker confirmed or names a parked write in one world and not the other."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    expected = await _world(monkeypatch, read, readable, scope=_HIDES)
    waits = ({}, True, [("n", 9, [9])]) if readable is _own_owed else ({}, False, [])
    assert expected[:3] == waits
    assert await _world(monkeypatch, read, readable, outside, scope=_HIDES) == expected


@pytest.mark.parametrize("read", _READS)
async def test_past_the_cap_the_search_waits_for_the_revisions_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """Three of the caller's owed writes pass the cap of two, beside three of another's.
    Fails when the search waits at the namespace's barrier, whose generation counts the
    other writes, or for any revision but the caller's."""
    search = _Scoped(monkeypatch, read)
    _owed_past_the_cap(search)
    for seq in (9, 10, 11):
        search.owe(seq, search.mine(f"mine{seq}", seq))
    assert await search.outcome() == ({}, True, [("n", 11, [9, 10, 11])], [], [], 0)


@pytest.mark.parametrize("read", _READS)
async def test_a_parked_head_of_the_caller_past_the_cap_is_named(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """Three of the caller's parked writes pass the cap. Fails when the parked write the
    caller reads is not named, where nothing waits for it, or when the statements that
    find it are counted on the request."""
    search = _Scoped(monkeypatch, read)
    for seq in (9, 10, 11):
        search.owe(seq, search.mine(f"mine{seq}", seq), parked=True)
    search.store.value = True  # a parked live head, as the namespace-wide probe finds it
    assert await search.outcome() == ({}, False, [], [], ["parked"], 0)


class _Backlog(_Scoped):
    """`_Scoped` over "n" holding more unconfirmed markers than a read takes, all another
    user's with their journal rows. The probe reads the newest of them; the read scope's
    statement keeps none of the newest `UNPUBLISHED_MAX` and returns the oldest it read,
    the row past the bound; and a lane's clear lands one marker more once the gap is read.
    A confirm deletes those up to the id it confirms, and the wait over the caller's
    revisions reads none of them (`unpublished` returns None) while more than
    `UNPUBLISHED_MAX` stand."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, read: ReadFilters) -> None:
        super().__init__(monkeypatch, read)
        self.backlog = set(range(4000, 4001 + pg_memory.UNPUBLISHED_MAX))

    def _theirs(self, marker: int) -> dict[str, Any]:
        return _marker("n", marker, marker, pg_memory.SEARCH_DOC, self.theirs(f"b{marker}", 1))

    async def _fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        rows = await super()._fetch(sql, *args)
        newest = sorted(self.backlog, reverse=True)
        if "AS past" in sql:
            rows.append({**self._theirs(newest[pg_memory.UNPUBLISHED_MAX]), "past": True})
            self.backlog.add(newest[0] + 1)
        elif "ORDER BY u.id DESC LIMIT $5" in sql:
            rows += [self._theirs(m) for m in newest[: args[4]]]
        return rows

    async def _confirm(self, org: str, namespaces: Any, marked: int, *_: Any, **__: Any) -> None:
        await super()._confirm(org, namespaces, marked)
        self.backlog = {m for m in self.backlog if m > marked}

    async def _unpublished(self, *args: Any, **kwargs: Any) -> pg_memory.Pending | None:
        if len(self.backlog) > pg_memory.UNPUBLISHED_MAX:
            return None
        return await super()._unpublished(*args, **kwargs)


@pytest.mark.parametrize("read", _READS)
async def test_a_namespace_past_the_cap_holding_more_markers_than_a_read_takes_answers(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """On self-managed replicas, three of the caller's owed writes pass the cap in "n",
    which holds 1,001 unconfirmed markers of another user, and one more lands after the gap
    read. The search confirms the markers first, up to the newest the probe read, then waits
    for the caller's writes alone, on one deadline. Fails when the wait runs before the
    confirm, or the confirm stops at the oldest marker the read scope's statement read,
    where the wait reads more markers than it takes until its deadline and answers 503
    PROJECTION_BEHIND."""
    monkeypatch.setattr(unconfirmed, "_listing", _SELF_MANAGED)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 200)
    search = _Backlog(monkeypatch, read)
    for seq in (9, 10, 11):
        search.owe(seq, search.mine(f"mine{seq}", seq))
    overlays, sequential, waited, confirmed, *_ = await search.outcome()
    assert (overlays, sequential, waited) == ({}, True, [("n", 11, [9, 10, 11])])
    newest = 4000 + pg_memory.UNPUBLISHED_MAX
    assert confirmed == [("confirm", ["n"], newest), ("kept", {}, {"n": frozenset({9, 10, 11})})]


@pytest.mark.parametrize("read", _READS)
async def test_on_shared_merge_tree_past_the_cap_the_search_waits_for_the_callers_revisions(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """On SharedMergeTree, three of the caller's owed writes pass the cap beside three of
    another's and that other's published write whose marker stands. The search waits for
    the caller's revisions alone and reads sequentially; it confirms no marker, as no
    search there does. Fails when it waits at the namespace's barrier, for another's
    revision, or asks for a confirm."""
    monkeypatch.setattr(unconfirmed, "_listing", unconfirmed.Listing("c", True, {}))
    search = _Scoped(monkeypatch, read)
    _owed_past_the_cap(search)
    search.mark(20, 20, search.theirs("h20", 20))
    for seq in (9, 10, 11):
        search.owe(seq, search.mine(f"mine{seq}", seq))
    assert await search.outcome() == ({}, True, [("n", 11, [9, 10, 11])], [], [], 0)


@pytest.mark.parametrize("read", _READS)
async def test_the_readable_wait_refuses_a_row_outside_the_read_scope(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """`admit_readable` over a name whose only owed revision is another user's (another
    session's): nothing is waited for. With the caller's own beside it, that one alone
    is. Fails when the wait follows a row outside the read scope."""
    search = _Scoped(monkeypatch, read)
    search.owe(1, search.theirs("h1", 1))
    deadline = pg_validation.wait_deadline(None, None)
    found = await pg_validation.admit_readable(
        "o", ["n"], owed=pg_memory.SEARCHED, scope=_WHOLE, deadline=deadline, read=read
    )
    assert (found, search.waited) == (False, [])
    search.owe(9, search.mine("mine", 9))
    found = await pg_validation.admit_readable(
        "o", ["n"], owed=pg_memory.SEARCHED, scope=_WHOLE, deadline=deadline, read=read
    )
    assert (found, [w[:3] for w in search.waited]) == (True, [("n", 9, [9])])


class _Statements:
    """Records each statement and answers it from `answers`, in turn."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return self.answers.pop(0) if self.answers else []


@pytest.mark.parametrize(
    ("read", "binds", "condition"),
    [
        (_OWN_USER, ("u",), "j.user_id = $6"),
        (_OWN_SESSION, ("u", "s"), "j.user_id = $6 AND j.session_id = $7"),
    ],
)
async def test_the_read_scopes_gap_is_read_after_a_probe_each_row_one_journal_probe(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters, binds: tuple[str, ...], condition: str
) -> None:
    """The gap statement runs as a probe. Only the namespaces where it found a delivery or
    a marker are read again, each delivery and marker judged by the journal row it points
    at, one probe each through a lateral `LIMIT 1` subquery, no further than
    `UNPUBLISHED_MAX` + 1 rows of a kind; the journal statement follows. A row the journal
    statement returns outside the read scope, as for a revision the read scope's statement
    kept because it found no journal row, is no gap row. Fails when a namespace the probe
    found empty is read again, or the read scope's binds or bounds are missing."""
    monkeypatch.setattr(pg, "unstorable", lambda *_: False)
    found = _record("n", 3, _row("k", 10, user_id="v"), generation=7)
    read_again = {**found, "past": False}
    statements = _Statements(
        [found, _record("m", None, None), _marker("m", 4, None, 0)],
        [read_again, _record("m", None, None)],
        [found],
    )
    monkeypatch.setattr(pg, "fetch", statements.fetch)
    gap = await pg_memory.gap("o", ["n", "m", "q"], 64, _SELF_MANAGED, read=read)
    (probe, probed), (again, args), (journal, _) = statements.calls
    assert "memory_journal" not in probe and probed[1] == ["n", "m", "q"]
    assert args == ("o", ["m", "n"], pg_memory.SEARCHED, 65, 129, *binds)
    # Each leg keeps the row past its bound, a revision whose journal row is not found, and
    # the caller's; the owed leg counts its rows by seq, the parked one in index order, the
    # markers newest first.
    kept = f"OR j.seq IS NULL OR ({condition}) ORDER BY"
    assert again.count(f"WHERE d.past {kept} d.seq LIMIT $4") == 2
    assert again.count(f"WHERE u.past {kept} u.id DESC LIMIT $5") == 1
    assert again.count(" OR (") == 3
    most = pg_memory.UNPUBLISHED_MAX
    for order in ("ORDER BY d.seq", "", "ORDER BY u.id DESC"):
        assert again.count(f"row_number() OVER ({order}) > {most} AS past") == 1
    assert again.count("LEFT JOIN LATERAL (SELECT * FROM loom.memory_journal j WHERE") == 3
    assert again.count(f"LIMIT {most + 1}") == 3
    assert f"d.last_error <> '{pg_memory.PAYLOAD_CLEARED}'" in again
    assert "memory_journal" in journal
    assert gap.rows == {} and gap.over == {} and gap.parked == []


async def test_a_namespace_holding_more_deliveries_than_the_read_takes_is_waited_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read scope's statement returns the row past `UNPUBLISHED_MAX` beside one of the
    caller's deliveries: the namespace is past the cap, where the search waits for the
    revisions the caller reads, and no journal statement is sent."""
    monkeypatch.setattr(pg, "unstorable", lambda *_: False)
    first = _record("n", 3, _row("k", 10), generation=7)
    statements = _Statements(
        [first], [{**first, "past": False}, {**first, "seq": 1500, "past": True}]
    )
    monkeypatch.setattr(pg, "fetch", statements.fetch)
    gap = await pg_memory.gap("o", ["n"], 64, None, read=_OWN_USER)
    assert gap.over == {"n": 7} and gap.rows == {} and len(statements.calls) == 2


async def test_a_namespace_holding_more_markers_than_the_read_takes_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On self-managed replicas the read scope's statement returns one marker of the
    caller's, which fits the cap, beside the row past the newest `UNPUBLISHED_MAX`
    markers. The markers older than those it read, the caller's among them, are not stood
    for, so the namespace's markers are confirmed (`unread`) and none is overlaid. Fails
    when the markers are overlaid, which the journal statement would then answer."""
    monkeypatch.setattr(pg, "unstorable", lambda *_: False)
    mine = _marker("n", 1500, 3, pg_memory.SEARCH_DOC, _row("k", 3))
    beyond = _marker("n", 499, 2, pg_memory.SEARCH_DOC, _row("j", 2, user_id="v"))
    statements = _Statements(
        [mine],
        [
            {**_record("n", None, None), "past": None},
            {**mine, "past": False},
            {**beyond, "past": True},
        ],
        [mine, beyond],
    )
    monkeypatch.setattr(pg, "fetch", statements.fetch)
    gap = await pg_memory.gap("o", ["n"], 64, _SELF_MANAGED, read=_OWN_USER)
    assert (gap.unread, gap.rows, gap.markers) == ({"n"}, {}, {"n": 1500})
    assert len(statements.calls) == 2


@pytest.mark.parametrize("read", _READS)
async def test_a_gap_the_probe_finds_empty_is_one_statement(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters
) -> None:
    """Under a read scope, a probe that finds no delivery and no marker in any namespace
    is the gap's only statement, private work included. Fails when the read scope's
    statement is sent anyway."""
    monkeypatch.setattr(pg, "unstorable", lambda *_: False)
    statements = _Statements([_record("n", None, None), _record("m", None, None)])
    monkeypatch.setattr(pg, "fetch", statements.fetch)
    gap = await pg_memory.gap("o", ["n", "m"], 64, _SELF_MANAGED, read=read)
    assert (gap.rows, gap.over, gap.parked, gap.unread) == ({}, {}, [], frozenset())
    assert len(statements.calls) == 1


@pytest.mark.parametrize(
    ("read", "condition", "binds"),
    [
        (_OWN_USER, ") AND j.user_id = $5)", ["u"]),
        (_OWN_SESSION, ") AND j.user_id = $5 AND j.session_id = $6)", ["u", "s"]),
    ],
)
async def test_the_readable_waits_statement_keeps_a_row_inside_the_read_scope(
    monkeypatch: pytest.MonkeyPatch, read: ReadFilters, condition: str, binds: list[str]
) -> None:
    """`pg_memory.unpublished` under a read scope keeps a revision whose journal row its
    label scope admits and whose user (and session) the read scope names, or whose row is
    not found, each row one probe of the journal through a lateral `LIMIT 1` subquery.
    Fails when the condition or its binds are missing, or the journal is joined, where a
    condition on the user made the planner hash every partition."""
    monkeypatch.setattr(pg, "unstorable", lambda *_: False)
    statements = _Statements()
    monkeypatch.setattr(pg, "fetch", statements.fetch)
    for scope in (read, ReadFilters("namespace", None, None)):
        await pg_memory.unpublished(
            "o", ["n"], pg_memory.SEARCHED, marked=True, scope=_WHOLE, parked="heads", read=scope
        )
    (narrowed, args), (whole, _) = statements.calls
    assert narrowed.count("(j.seq IS NULL OR (") == 2 and narrowed.count(condition) == 3
    assert f"{condition} THEN 'parked'" in narrowed
    assert list(args[4 : 4 + len(binds)]) == binds
    assert "j.user_id" not in whole
    for sql in (narrowed, whole):
        assert "LEFT JOIN loom.memory_journal" not in sql
        assert sql.count("LEFT JOIN LATERAL (SELECT * FROM loom.memory_journal j WHERE") == 3
