"""The access sets of an access mirror (`server/core/vectors/index/access_sets.py`, its
writes in `server/knowledge/app/mirror_access_sets.py` and their statements in
`server/knowledge/store/access_sets.py`): the set a mirror's copy row carries, the key
ranges a reader's search reads, and the set rows a write, a list change and a sync turn
keep.

A defect these fail on: a set id that is not the one set id of `set_ids`; a set row that
holds an access key rather than its hash; a copy row outside a mirror or a shadow, or a
mirror's before every live process runs the sets' migration, with a set, or a shadow's
row in another set than its label set; a shadow's ranges without set 0, or read by
ranges past the cap, or several shadows' ranges bound past a request's field limit; a
memory read of a shadow's copy bound by other ranges than a documents read; ranges read
past the cut or past the set cap, or without set 0; a mirror no turn has
counted read by ranges; a reader's read of every set row of a mirror rather than set 0's
and those the bloom filter keeps; a fresh set row written again; a count that writes
when nothing changed, deletes an orphan by a subquery or by the server's clock at the
delete, keeps a set a write wrote since its read, binds more orphans to one statement
than its URL carries, skips the count after a failed delete, writes set 0's row while a
set a copy row carries has none, or runs with no time bound; a mirror counted again by a
process within `COUNT_EVERY_S`; an audit that reads another source's documents; a list
change whose copy rows stay in the old set, or one of a changed text moved; a re-stamp
that leaves set 0 behind, copies or deletes a row of a version newer than the one its
move follows, deletes other rows than it copies, sends a statement pair for each set
where one carries the moves, or binds a list past one form field; a retry of a copy that
drops its first blocks; a set write under the Postgres authority or before the fleet
runs the migration, or a move skipped silently while the fleet is unread; an upkeep or a
re-stamp whose failure fails the write or the turn, a failed or timed-out audit that
skips the count, or an audit whose move is not bound to end its room before the turn's
lease lapses, or a move statement sent with less than a second of its end left or bound
past it, or retried with less than its bound left; a set row written without a column
its set holds, which reads as the column's default; and a module that names the table
outside those that serve no set row.
"""

from __future__ import annotations

import contextlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import ch_params, naming, set_ids
from server.core.ch import decision_settings
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import access_sets as sets
from server.core.vectors.index.domain import copy_set_id, copy_set_id_sql
from server.knowledge.app import mirror_access_sets as app
from server.knowledge.domain import access_list
from server.knowledge.domain.vector_copy import COPY_COLUMNS
from server.knowledge.store import access_sets as store
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from tests.unit import schema_ddl
from tests.unit.clock_fake import ManualClock

ORG = "acme"
MIRROR = "acl-0123456789abcdef01234567"
OTHER_MIRROR = "acl-89abcdef0123456789abcdef"
OWNER = "team"
SHADOW = "team~derived"
OTHER_SHADOW = "ops~derived"
CAPPED = "eng~derived"
URI = "drive:plan#src-1"


class _CH:
    """Every statement sent, with its parameters and settings; `rows` answers each read
    in order. An execute runs its block's attempt check (`ch.checked_attempts`) first,
    as the client does before each attempt. The executes that went without a
    deduplication token are in `undeduped`; an execute of a statement in `failing`
    raises."""

    def __init__(self, *rows: list[dict[str, Any]]) -> None:
        self.rows = list(rows)
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.undeduped: list[str] = []
        self.failing: tuple[str, ...] = ()

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, dict(params or {}), settings))
        return self.rows.pop(0) if self.rows else []

    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        dedup: bool = True,
    ) -> int:
        ch_mod._check_attempt()
        self.sent.append((sql, dict(params or {}), settings))
        if not dedup:
            self.undeduped.append(sql)
        if any(sql.startswith(f) for f in self.failing):
            raise RuntimeError("down")
        return 0

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.append((table, rows))


def _list(**access: Any) -> str:
    """A stored access list (`access_list.to_json`)."""
    return json.dumps({"unread": False, **access})


def _keys(**access: Any) -> list[str]:
    return access_list.access_keys(access_list.from_json(_list(**access)))


# --- The set id and the ranges ---


def test_the_access_set_id_is_the_one_set_id() -> None:
    assert sets.access_set_id is set_ids.set_id
    assert sets.access_set_id_sql is set_ids.set_id_sql


def test_a_set_row_holds_each_key_as_the_set_id_of_that_key_alone() -> None:
    keys = _keys(emails=["Ana@Example.com"], anyone=True)
    assert "e:ana@example.com" in keys
    assert sets.key_hashes([*keys, keys[0]]) == sorted(set_ids.set_id([k]) for k in keys)
    assert sets.key_hashes([]) == []


def test_an_observed_copy_is_in_set_0_which_every_readers_ranges_hold() -> None:
    """Fails when a list that names only a presenter set takes a set of its own: it has no
    access key a reader's keys could match, so no ranged search would find the copy."""
    stored = access_list.to_json(access_list.AccessList(presenters="a" * 32))
    assert app.set_of(stored) == (0, [])
    assert sets.set_ranges([], 1, 1, cut=1.0).set_ids == (0,)


def test_a_copy_row_with_no_access_set_carries_its_label_set_in_a_shadow_alone() -> None:
    """A mirror's row takes the access set its write gives it, else set 0 until an audit
    stamps it; a shadow's row its label set; any other row set 0."""
    assert copy_set_id(SHADOW, label_set_id=9) == 9
    assert copy_set_id(SHADOW) == 0
    assert copy_set_id(MIRROR, label_set_id=9) == 0
    assert copy_set_id(OWNER, label_set_id=9) == 0


def test_the_sql_set_id_takes_the_label_set_in_a_shadow_alone() -> None:
    """The statements' form of the rule: the row's label set in a shadow, the statement's
    own rule elsewhere."""
    term = copy_set_id_sql("ns", label="label_set_id", other="7")
    assert term == f"if({naming.shadow_name_sql('ns')}, label_set_id, 7)"


def test_a_shadows_ranges_hold_set_0_and_each_readable_set() -> None:
    """Set 0 holds rows no writer stamped; a shadow past the cap, or whose sets the loader
    could not read whole, is read whole; one with no readable set is in neither."""
    readable = {SHADOW: (11, 9, 9), OTHER_SHADOW: (), CAPPED: (5,)}
    pairs, whole = sets.shadow_ranges(readable, [SHADOW, OTHER_SHADOW, CAPPED], capped={CAPPED})
    assert pairs == [(SHADOW, 0), (SHADOW, 9), (SHADOW, 11)]
    assert whole == [CAPPED]
    many = {SHADOW: tuple(range(1, sets.MAX_SET_RANGES + 2))}
    assert sets.shadow_ranges(many, [SHADOW]) == ([], [SHADOW])
    at_cap = {SHADOW: tuple(range(1, sets.MAX_SET_RANGES + 1))}
    pairs, whole = sets.shadow_ranges(at_cap, [SHADOW])
    assert (len(pairs), whole) == (sets.MAX_SET_RANGES + 1, [])


async def test_many_shadows_near_the_cap_bind_their_ranges_within_the_field_limit() -> None:
    """One shadow's ranges stop at the set cap, but several such shadows of one search
    would pass ClickHouse's field limit as one parameter: the ranges are bound over as
    many parameters as fit it, joined with OR, every pair once, and so are a mirror
    search's."""
    shadows = [naming.shadow_of(f"team-{i}") for i in range(4)]
    readable = {s: tuple(range(2**63, 2**63 + sets.MAX_SET_RANGES)) for s in shadows}
    pairs, whole = sets.shadow_ranges(readable, shadows)
    assert not whole and len(pairs) == len(shadows) * (sets.MAX_SET_RANGES + 1)
    params: dict[str, Any] = {}
    term = copy_repo.shadow_ranges_sql(pairs, [], params)
    assert len(params) > 1 and all(ch_params.fits(v) for v in params.values())
    assert sorted(p for v in params.values() for p in v) == sorted(pairs)
    assert term.count(" OR ") == len(params) - 1
    assert all(f"(namespace, set_id) IN {{{name}:" in term for name in params)

    params = {}
    assert copy_repo.shadow_ranges_sql(pairs[:3], [], params) == (
        "((namespace, set_id) IN {shadow_ranges:Array(Tuple(String, UInt64))})"
    )
    assert params == {"shadow_ranges": pairs[:3]}

    class _Reads:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            self.sql, self.params = sql, params
            return []

    reads = _Reads()
    mirrors = [(MIRROR, s) for _, s in pairs]
    await copy_repo.set_candidates([], {}, ranges=mirrors, source_ids=["s"], count=5, ch=reads)  # type: ignore[arg-type]
    ranges = {k: v for k, v in reads.params.items() if k.startswith("set_ranges")}
    assert len(ranges) > 1 and all(ch_params.fits(v) for v in ranges.values())
    assert all(f"(namespace, set_id) IN {{{name}:" in reads.sql for name in ranges)


async def test_both_classes_read_a_shadow_s_copy_within_one_ranges_term() -> None:
    """The documents and the memory read of shadows' coded copies keep it to the same
    key ranges and routed clusters, bound alike, through the one term of the key ranges
    (`access_sets.shadow_ranges_sql`); only the documents read adds the shadows it reads
    whole, since a memory copy row carries no label column."""
    from server.memory.store import vector_copy as memory_copy

    class _Reads:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            self.sql, self.params = sql, params
            return []

    pairs, clusters = [(SHADOW, 0), (SHADOW, 3)], [(SHADOW, 5, 12)]
    params: dict[str, Any] = {}
    term = sets.shadow_ranges_sql(pairs, clusters, params)
    assert term == (
        "((namespace, set_id) IN {shadow_ranges:Array(Tuple(String, UInt64))} "
        "OR (namespace, set_id, cid) IN {shadow_clusters:Array(Tuple(String, UInt64, UInt32))})"
    )
    assert params == {"shadow_ranges": pairs, "shadow_clusters": clusters}
    assert sets.shadow_ranges_sql([], [], {}) == ""

    reads = _Reads()
    await memory_copy.shadow_candidates(
        ORG,
        model="m",
        scope="shared",
        vector=[0.0, 1.0],
        pairs=pairs,
        clusters=clusters,
        count=10,
        multiplier=None,
        seconds=1,
        ch=reads,  # type: ignore[arg-type]
    )
    assert term in reads.sql and "whole_shadows" not in reads.params

    documents: dict[str, Any] = {}
    whole = copy_repo.shadow_ranges_sql(pairs, [CAPPED], documents, clusters=clusters)
    assert whole == f"{term[:-1]} OR namespace IN {{whole_shadows:Array(String)}})"
    assert documents == {**params, "whole_shadows": [CAPPED]}


@pytest.mark.parametrize(
    ("rows", "total", "share"),
    [
        pytest.param([256], 2560, 0.2, id="one full granule and the one it may start in"),
        pytest.param([0], 2560, 0.1, id="an empty set still reads a granule"),
        pytest.param([1, 1], 256 * 100, 0.04, id="two small sets"),
        pytest.param([2560], 2560, 1.0, id="never past the whole mirror"),
        pytest.param([0], 0, 1.0, id="an empty mirror"),
    ],
)
def test_the_granule_share_of_a_readers_ranges(rows: list[int], total: int, share: float) -> None:
    assert sets.granule_share(rows, total) == pytest.approx(share)


def test_ranges_under_the_cut_read_set_zero_and_the_readers_sets() -> None:
    # Five of the mirror's hundred granules: under a quarter.
    ranges = sets.set_ranges([(7, 256), (9, 100)], 0, 256 * 100, cut=0.25)
    assert ranges == sets.SetRanges((0, 7, 9), fallback=False)


@pytest.mark.parametrize(
    ("matched", "unstamped", "cut"),
    [
        pytest.param([(7, 256 * 30)], 0, 0.25, id="past the share"),
        pytest.param([(7, 0)], 256 * 30, 0.25, id="set zero counts toward the share"),
        pytest.param(
            [(s, 0) for s in range(1, sets.MAX_SET_RANGES + 2)], 0, 1.0, id="past the set cap"
        ),
    ],
)
def test_past_the_cut_the_whole_mirror_is_read(
    matched: list[tuple[int, int]], unstamped: int, cut: float
) -> None:
    assert sets.set_ranges(matched, unstamped, 256 * 100, cut=cut).fallback


def _set_row(namespace: str, set_id: int, rows: int, total: int = 0) -> dict[str, Any]:
    """A row of the reader-set read: set 0's, with the mirror's rows, or a matched set's."""
    return {"namespace": namespace, "set_id": set_id, "rows": rows, "total": total}


async def test_a_readers_sets_are_read_once_for_every_mirror() -> None:
    third = "acl-" + "f" * 24
    # The mirror's set 0, then a set the reader's keys meet; the third mirror's set
    # alone, no turn having counted it.
    ch = _CH([_set_row(MIRROR, 0, 10, 256 * 100), _set_row(MIRROR, 7, 256), _set_row(third, 7, 1)])

    found = await sets.reader_sets(ORG, [OTHER_MIRROR, MIRROR, third], ["owner", "anyone"], ch=ch)

    assert found[MIRROR] == sets.SetRanges((0, 7), fallback=False)
    assert found[OTHER_MIRROR] is sets.WHOLE  # no set row: the whole mirror
    assert found[third] is sets.WHOLE  # no turn has counted it: its sets may miss a copy row
    [(sql, params, settings)] = ch.sent
    assert params == {
        "org": ORG,
        "nss": [MIRROR, OTHER_MIRROR, third],
        "keys": sets.key_hashes(["anyone", "owner"]),
    }
    assert sets.range_pairs({MIRROR: found[MIRROR]}) == [(MIRROR, 0), (MIRROR, 7)]
    # Set 0 by its key, then the reader's sets through the bloom filter, which FINAL uses
    # without re-reading the ranges the kept granules intersect: every version of a set
    # holds the same hashes.
    zero, matched = sql.split(" UNION ALL ")
    assert zero.endswith("AND set_id = 0") and "FINAL" in zero
    assert "AND hasAny(key_hashes, {keys:Array(UInt64)}) " in matched and "FINAL" in matched
    assert matched.endswith(f"LIMIT {sets.MAX_SET_RANGES + 1} BY namespace")
    assert settings == {
        **decision_settings(),
        "use_skip_indexes_if_final": 1,
        "use_skip_indexes_if_final_exact_mode": 0,
    }


async def test_no_mirror_reads_nothing() -> None:
    ch = _CH()
    assert await sets.reader_sets(ORG, [], ["anyone"], ch=ch) == {}
    assert ch.sent == []


# --- The set rows and the re-stamp ---


async def test_a_write_adds_the_sets_it_has_not_and_those_gone_stale() -> None:
    held = [
        {"set_id": 7, "rows": 40, "stale": False},
        {"set_id": 9, "rows": 12, "stale": True},
    ]
    ch = _CH(held)

    await store.ensure(ORG, MIRROR, {0: [], 7: ["owner"], 9: ["group"], 11: ["anyone"]}, ch=ch)

    [(table, rows)] = ch.inserted
    assert table == sets.TABLE
    assert [(r["set_id"], r["key_hashes"], r["rows"]) for r in rows] == [
        (9, sets.key_hashes(["group"]), 12),
        (11, sets.key_hashes(["anyone"]), 0),
    ]
    [(_sql, params, settings)] = ch.sent
    assert params["ids"] == [7, 9, 11] and params["fresh_ns"] == store.FRESH_S * 10**9
    assert settings == decision_settings()


async def test_set_zero_alone_writes_no_set_row() -> None:
    ch = _CH()
    await store.ensure(ORG, MIRROR, {0: []}, ch=ch)
    assert ch.sent == [] and ch.inserted == []


async def test_a_restamp_moves_every_document_in_one_pair_never_onto_its_own_set() -> None:
    ch = _CH()
    await store.restamp(ORG, MIRROR, {URI: store.Move({7}, 7, 10)}, ch=ch)
    await store.restamp(ORG, MIRROR, {}, ch=ch)
    assert ch.sent == []

    other = "drive:b#src-1"
    moves = {URI: store.Move({9, 0, 7}, 9, 12), other: store.Move({0}, 7, 10)}
    await store.restamp(ORG, MIRROR, moves, ch=ch)

    # One pair of statements moves both documents: copied first, then deleted.
    assert [sql for sql, _, _ in ch.sent] == [store.RESTAMP_COPY, store.RESTAMP_DELETE]
    moved = {
        "org": ORG,
        "ns": MIRROR,
        "moved": [(other, 0), (URI, 0), (URI, 7)],
        "uris": [other, URI],
        "tops": [10, 12],
    }
    assert ch.sent[0][1] == {**moved, "to": [7, 9]}
    assert ch.sent[1][1] == moved
    assert [bound for _, _, bound in ch.sent] == [None, None]  # no end: the class bounds
    # A retry of the copy selects again what a cut attempt left: no token drops it.
    assert ch.undeduped == [store.RESTAMP_COPY]


def test_a_restamp_deletes_the_rows_it_copied_and_none_a_newer_write_stored() -> None:
    """A write that stores a document's copy rows in an old set between the move's two
    statements stores a newer version than the move's: the delete keeps to the rows of
    the pairs up to each document's version, the very rows the copy selected, so a
    row it did not copy is left for the next audit, never deleted."""
    bound = "doc_version <= transform(source_uri, {uris:Array(String)}, {tops:Array(UInt64)}"
    assert bound in store._MOVED
    assert store.RESTAMP_DELETE == (
        f"DELETE FROM loom.chunk_ivf WHERE {store._MIRROR} AND {store._MOVED} "
        "SETTINGS lightweight_deletes_sync = 2"
    )
    assert f"FROM loom.chunk_ivf WHERE {store._MIRROR} AND {store._MOVED} AND " in (
        store.RESTAMP_COPY
    )


async def test_a_restamp_with_an_end_bounds_each_statement_by_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each statement of a move that must end by `until` is sent with its class's bound
    cut to the time left; the first with under a second left is not sent, here the
    delete, which leaves the copied rows in both sets, as any move cut short."""
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    # Each statement reads the clock for its bound, then at its attempt.
    ticks = iter([0.0, 0.0, 900.0, 900.0, 0.0, 0.0, 9.5, 9.5])
    monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    move = {URI: store.Move({0}, 7, 12)}
    ch = _CH()

    await store.restamp(ORG, MIRROR, move, until=1000.0, ch=ch)
    with pytest.raises(TimeoutError):
        await store.restamp(ORG, MIRROR, move, until=10.0, ch=ch)

    assert [(sql, bound) for sql, _, bound in ch.sent] == [
        (store.RESTAMP_COPY, {"max_execution_time": 60.0}),  # the class's, under the time left
        (store.RESTAMP_DELETE, {"max_execution_time": 100.0}),  # the time left, under the class's
        (store.RESTAMP_COPY, {"max_execution_time": 10.0}),
    ]


class _Dropped:
    """The driver behind a real client: its first statement's connection drops `late`
    seconds on the move's clock (`now`), which the client retries; every other answers."""

    def __init__(self, now: list[float], late: float) -> None:
        self.now, self.late = now, late
        self.sent: list[str] = []

    async def command(self, sql: str, **_: Any) -> Any:
        self.sent.append(sql)
        if len(self.sent) == 1:
            self.now[0] += self.late
            raise ConnectionResetError("peer closed the connection")
        return SimpleNamespace(summary={})


@pytest.mark.parametrize("late", [5.0, 50.0])
async def test_a_move_statement_is_retried_only_while_its_bound_is_left(
    monkeypatch: pytest.MonkeyPatch, late: float
) -> None:
    """The client retries a statement whose connection dropped inside one call: the copy
    cut after 5 s is sent again, its 60 s bound still left before the move's end, and
    the move ends; one cut after 50 s is not, and the move raises TimeoutError with the
    delete unsent, so no copy or delete starts too late to end before the lease the move
    runs under lapses."""
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    now = [0.0]
    monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=lambda: now[0]))
    driver = _Dropped(now, late)

    async def unguarded(*_a: Any, **_k: Any) -> None:
        return None

    async def reconnected(seen: int | None = None) -> None:
        return None

    client = ch_mod.CHClient()
    monkeypatch.setattr(type(client), "client", property(lambda self: driver))
    monkeypatch.setattr(ch_mod, "guard_pending_schema", unguarded)
    monkeypatch.setattr(client, "_reconnect", reconnected)
    move = {URI: store.Move({0}, 7, 12)}
    retried = late <= 100.0 - 60.0  # the copy's bound is still left before the move's end

    with contextlib.nullcontext() if retried else pytest.raises(TimeoutError):
        await store.restamp(ORG, MIRROR, move, until=100.0, ch=client)
    copy, delete = store.RESTAMP_COPY, store.RESTAMP_DELETE
    assert driver.sent == ([copy, copy, delete] if retried else [copy])


async def test_a_restamp_binds_no_list_past_one_form_field() -> None:
    """An audit's every pair, of documents whose addresses run long and percent-encode
    longer, is moved once, by statement pairs each of whose lists fits one form field
    of their URL."""
    long = "drive:" + "x/" * 200
    moves = {f"{long}{i}#src-1": store.Move({0, 7}, 9, 2**64 - 1) for i in range(store.AUDIT_PAIRS)}
    ch = _CH()

    await store.restamp(ORG, MIRROR, moves, ch=ch)

    copies = [params for sql, params, _ in ch.sent if sql == store.RESTAMP_COPY]
    assert len(copies) > 1
    assert [sql for sql, _, _ in ch.sent] == [store.RESTAMP_COPY, store.RESTAMP_DELETE] * len(
        copies
    )
    assert sorted(u for params in copies for u in params["uris"]) == sorted(moves)
    for params in copies:
        for name in ("moved", "uris", "to", "tops"):
            assert ch_params.fits(params[name])
            assert sum(map(ch_params.url_width, params[name])) <= ch_params.FIELD_BYTES


def _state(**over: Any) -> dict[str, Any]:
    """A count's read of a mirror where nothing changed."""
    return {
        "changed": 0,
        "counted": 1,
        "zero_rows": 4,
        "zero_total": 40,
        "unstamped": 4,
        "copy_rows": 40,
        "unlisted": 0,
        "cut": 1_700_000_000 * 10**9,
        "orphans": [],
        **over,
    }


_BOUNDED = {"max_execution_time": store.COUNT_SECONDS}


async def test_a_count_where_nothing_changed_writes_nothing() -> None:
    ch = _CH([_state()])

    await store.refresh(ORG, MIRROR, model="m1", ch=ch)

    [(sql, params, settings)] = ch.sent
    assert sql == store.SET_STATE and settings == {**decision_settings(), **_BOUNDED}
    assert params == {"org": ORG, "ns": MIRROR, "model": "m1", "grace_ns": 3600 * 10**9}
    assert ch.inserted == []


@pytest.mark.parametrize(
    ("over", "zero"),
    [
        pytest.param({"unstamped": 3}, (3, 40), id="set 0's rows changed"),
        pytest.param({"copy_rows": 41}, (4, 41), id="the mirror's rows changed"),
        pytest.param({"copy_rows": 41, "unlisted": 1}, (4, 41), id="once counted, always"),
    ],
)
async def test_set_zeros_row_is_written_again_when_its_rows_or_the_mirrors_change(
    over: dict[str, Any], zero: tuple[int, int]
) -> None:
    ch = _CH([_state(**over)])
    await store.refresh(ORG, MIRROR, model="m1", ch=ch)
    [(_table, [row])] = ch.inserted
    assert (row["set_id"], row["key_hashes"], row["rows"], row["total"]) == (0, [], *zero)


async def test_a_count_writes_what_changed_and_deletes_the_orphans_it_read() -> None:
    state = _state(changed=2, counted=0, unstamped=4, orphans=[11, 9])
    ch = _CH([state])

    await store.refresh(ORG, MIRROR, model="m1", ch=ch)

    # The orphans first, so the count writes none of them again.
    (read, _, _), (delete, deleted, _), (count, counted, _) = ch.sent
    assert (read, count) == (store.SET_STATE, store.COUNT_SETS)
    assert delete.startswith(f"DELETE FROM {sets.TABLE} ")
    # The orphans of the read, before the cut its server clock gave: a set a write wrote
    # again since is newer, and stays.
    assert deleted == {"org": ORG, "ns": MIRROR, "ids": [9, 11], "cut": state["cut"]}
    assert counted == {"org": ORG, "ns": MIRROR, "model": "m1"}
    assert ch.sent[-1][2] == _BOUNDED
    # A retry of the count selects again what a cut attempt left: no token drops it.
    assert ch.undeduped == [store.COUNT_SETS]
    [(table, [zero])] = ch.inserted
    assert table == sets.TABLE
    assert zero == {
        "org": ORG,
        "namespace": MIRROR,
        "set_id": 0,
        "key_hashes": [],
        "rows": 4,
        "total": 40,
    }


async def test_the_widest_orphans_a_count_reads_fit_its_deletes() -> None:
    """The most orphans one count reads, each id at its widest, are deleted every one,
    by deletes each of whose lists fits one form field, as their URL encodes it."""
    widest = [2**64 - 1 - i for i in range(store.ORPHANS_A_TURN)]
    ch = _CH([_state(orphans=widest)])

    await store.refresh(ORG, MIRROR, model="m1", ch=ch)

    bound = [
        ids
        for sql, params, _ in ch.sent
        if sql.startswith("DELETE")
        for name, ids in params.items()
        if name.startswith("ids")
    ]
    assert sorted(i for ids in bound for i in ids) == sorted(widest)
    for ids in bound:
        assert ch_params.fits(ids)
        assert sum(map(ch_params.url_width, ids)) <= 2 * ch_params.FIELD_BYTES


async def test_a_failed_orphan_delete_still_counts_the_sets() -> None:
    """The orphans stay a turn longer; the sets whose rows changed are counted and set
    0's first row is written all the same."""
    ch = _CH([_state(changed=1, counted=0, unstamped=3, orphans=[11])])
    ch.failing = ("DELETE",)

    await store.refresh(ORG, MIRROR, model="m1", ch=ch)

    assert ch.sent[-1][0] == store.COUNT_SETS
    assert [(r["set_id"], r["rows"]) for _, rows in ch.inserted for r in rows] == [(0, 3)]


def test_the_count_writes_no_set_but_zero_from_its_read() -> None:
    """Set 0's row comes from the count's read alone, with the mirror's rows, so the
    rewrite of the sets whose rows changed leaves it out."""
    assert "AND set_id != 0) AS s LEFT JOIN" in store.COUNT_SETS
    assert "countIf(s.listed AND set_id != 0 AND s.rows != c.n) AS changed" in store.SET_STATE


async def test_each_set_write_carries_every_column_its_set_holds() -> None:
    """Fails when a set row is written without a column of loom.vector_access_sets its set
    holds: under FINAL the new version would serve that column's DEFAULT. The table stamps
    `version`. Only set 0's row holds a `total`, and the count writes it with one; `ensure`
    and the count's rewrite of the other sets (`COUNT_SETS`) leave `total` to its DEFAULT
    of 0, and neither writes set 0."""
    schema = schema_ddl.columns("vector_access_sets", materialized=False)
    ch = _CH([], [_state(unstamped=3)])

    await store.ensure(ORG, MIRROR, {0: [], 11: ["anyone"]}, ch=ch)
    await store.refresh(ORG, MIRROR, model="m1", ch=ch)

    (_, [added]), (_, [zero]) = ch.inserted
    assert (added["set_id"], set(added)) == (11, set(schema) - {"total", "version"})
    assert (zero["set_id"], set(zero)) == (0, set(schema) - {"version"})
    rewritten = store.COUNT_SETS.split("(", 1)[1].split(")", 1)[0].split(", ")
    assert set(rewritten) == set(schema) - {"total", "version"}
    assert f"FROM {sets.TABLE} FINAL WHERE {store._MIRROR} AND set_id != 0)" in store.COUNT_SETS
    assert schema["total"] == "UInt64 DEFAULT 0"
    assert schema["version"] == "UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))"


async def test_set_zero_waits_for_a_row_of_every_set_a_copy_row_carries() -> None:
    """A mirror whose set rows were deleted while its copy rows kept their sets is read
    whole until its audit has written them again: no row of set 0 before then."""
    ch = _CH([_state(counted=0, unlisted=3)])
    await store.refresh(ORG, MIRROR, model="m1", ch=ch)
    assert ch.inserted == []


def test_the_orphan_delete_binds_its_sets_and_its_cut() -> None:
    """A delete on a replicated table takes no subquery and no clock of its own, and the
    count after it reads none of its sets."""
    sql = store._delete_orphans("set_id IN {ids:Array(UInt64)}")
    assert "SELECT" not in sql and "now64" not in sql
    assert "set_id IN {ids:Array(UInt64)} AND version < {cut:UInt64}" in sql
    assert sql.endswith("SETTINGS lightweight_deletes_sync = 2")


async def test_the_audit_reads_one_sources_copies_within_its_bounds() -> None:
    ch = _CH()
    await store.stamp_drift(ORG, MIRROR, "src-1", ch=ch)
    [(sql, params, settings)] = ch.sent
    assert params == {"org": ORG, "ns": MIRROR, "suffix": "#src-1", "n": store.AUDIT_PAIRS}
    assert settings == {"max_execution_time": store.AUDIT_SECONDS}
    # Each pair with the live document's version, which its move follows.
    assert "any(d.version) AS live_version" in sql


def test_a_restamp_copies_every_column_and_keeps_each_rows_stamps() -> None:
    """Each column is copied as the row holds it, its stamps among them, but its set,
    which is its document's new one."""
    columns = (*COPY_COLUMNS, *STAMP_COLUMNS)
    picked = ", ".join(store._TO if c == "set_id" else c for c in columns)
    assert store.RESTAMP_COPY.startswith(
        f"INSERT INTO loom.chunk_ivf ({', '.join(columns)}) SELECT {picked} FROM loom.chunk_ivf "
    )


# --- What a write, a list change and a turn keep ---


def _row(namespace: str = MIRROR, uri: str = URI) -> dict[str, Any]:
    return {"org": ORG, "namespace": namespace, "source_uri": uri}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The live processes' migration (`at`, None while they cannot be read), the gates
    asked of it (`asked`), and the authority (`pg`): every process runs the sets'
    migration, outside Postgres."""
    state: dict[str, Any] = {"at": sets.MIGRATION, "asked": [], "pg": False}

    async def fleet_state_cached(migration: int) -> bool | None:
        state["asked"].append(migration)
        return None if state["at"] is None else state["at"] >= migration

    monkeypatch.setattr(app.instances, "fleet_state_cached", fleet_state_cached)
    monkeypatch.setattr(app.pg, "enabled", lambda: state["pg"])
    return state


@pytest.mark.parametrize(
    ("at", "pg", "kept"),
    [
        pytest.param(sets.MIGRATION, False, True, id="every process runs the migration"),
        pytest.param(sets.MIGRATION - 1, False, False, id="a process runs a build before it"),
        pytest.param(None, False, False, id="the processes cannot be read"),
        pytest.param(sets.MIGRATION, True, False, id="the Postgres authority"),
    ],
)
async def test_the_sets_are_kept_once_every_process_runs_their_migration(
    fleet: dict[str, Any], at: int | None, pg: bool, kept: bool
) -> None:
    fleet.update(at=at, pg=pg)
    assert await app.kept() is kept


async def test_a_mirror_documents_copy_rows_take_the_set_of_its_stored_list(
    fleet: dict[str, Any],
) -> None:
    listed = _list(emails=["ana@example.com"])
    lists = {(ORG, MIRROR, URI): listed, (ORG, OWNER, URI): listed}
    rows = [_row(), _row(), _row(OWNER), _row(uri="drive:other#src-1")]

    found = await app.copy_sets(rows, lists)

    keys = _keys(emails=["ana@example.com"])
    assert found == {(ORG, MIRROR, URI): (set_ids.set_id(keys), keys)}
    assert fleet["asked"] == [sets.MIGRATION]

    # A batch with no mirror document asks no fleet; one before the fleet runs the
    # migration takes set 0.
    fleet["asked"].clear()
    assert await app.copy_sets([_row(OWNER)], lists) == {}
    assert fleet["asked"] == []
    fleet["at"] = sets.MIGRATION - 1
    assert await app.copy_sets(rows, lists) == {}


async def test_a_writes_sets_are_added_per_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    added: list[tuple[str, str, dict[int, list[str]]]] = []

    async def ensure(org: str, namespace: str, wanted: dict[int, list[str]]) -> None:
        added.append((org, namespace, wanted))

    monkeypatch.setattr(store, "ensure", ensure)
    found = {
        (ORG, MIRROR, URI): (7, ["owner"]),
        (ORG, MIRROR, "drive:b#src-1"): (0, []),
        (ORG, OTHER_MIRROR, URI): (9, ["anyone"]),
    }
    await app.ensure(found)
    # Set 0 is passed on: `store.ensure` writes no row for it.
    assert added == [
        (ORG, MIRROR, {7: ["owner"], 0: []}),
        (ORG, OTHER_MIRROR, {9: ["anyone"]}),
    ]


def _ctx(
    *, namespace: str = MIRROR, old: dict[str, Any], new: dict[str, Any], same_text: bool = True
) -> Any:
    def doc(access: dict[str, Any], sha: str, version: int) -> Any:
        return SimpleNamespace(access_json=_list(**access), content_sha256=sha, version=version)

    return SimpleNamespace(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        prior=doc(old, "a", 10),
        row=doc(new, "a" if same_text else "b", 12),
    )


@pytest.fixture
def restamps(monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def ensure(org: str, namespace: str, wanted: dict[int, list[str]]) -> None:
        if wanted:
            calls.append(("ensure", namespace, wanted))

    async def restamp(org: str, namespace: str, moves: dict[str, store.Move], **_: Any) -> None:
        moved = {u: (sorted(m.olds), m.new, m.version) for u, m in moves.items()}
        calls.append(("restamp", namespace, moved))

    monkeypatch.setattr(store, "ensure", ensure)
    monkeypatch.setattr(store, "restamp", restamp)
    return calls


async def test_a_list_change_moves_the_kept_copy_rows_to_the_new_set(
    restamps: list[tuple[Any, ...]],
) -> None:
    old, new = {"owner": "ana@example.com"}, {"emails": ["bo@example.com"]}
    old_id, new_keys = set_ids.set_id(_keys(**old)), _keys(**new)

    await app.after_lists([_ctx(old=old, new=new)])

    # The rows up to the version the write stored, the one whose list they follow.
    assert restamps == [
        ("ensure", MIRROR, {set_ids.set_id(new_keys): new_keys}),
        ("restamp", MIRROR, {URI: (sorted({0, old_id}), set_ids.set_id(new_keys), 12)}),
    ]


async def test_one_write_moves_its_documents_in_one_move_for_each_mirror(
    restamps: list[tuple[Any, ...]],
) -> None:
    to_anyone = _ctx(old={"owner": "ana@example.com"}, new={"anyone": True})
    other = _ctx(old={"owner": "ana@example.com"}, new={"emails": ["bo@example.com"]})
    other.source_uri = "drive:b#src-1"
    await app.after_lists([to_anyone, other])
    [_ensure, (_, namespace, moves)] = restamps
    assert namespace == MIRROR and sorted(moves) == ["drive:b#src-1", URI]


async def test_a_move_skipped_while_the_processes_are_unread_is_logged(
    fleet: dict[str, Any], restamps: list[tuple[Any, ...]], caplog: pytest.LogCaptureFixture
) -> None:
    """Their rows may hold sets the move would leave: the log names the mirror. A build
    before the migration stamps no set, so its skip moves nothing and logs nothing."""
    changed = _ctx(old={"anyone": True}, new={"owner": "a@example.com"})
    fleet["at"] = sets.MIGRATION - 1
    await app.after_lists([changed])
    assert restamps == [] and "kept its old sets" not in caplog.text

    fleet["at"] = None
    await app.after_lists([changed])
    assert restamps == []
    assert f"{MIRROR} kept its old sets: the live processes are unread" in caplog.text


@pytest.mark.parametrize(
    "ctx",
    [
        pytest.param(
            _ctx(old={"owner": "a@example.com"}, new={"anyone": True}, same_text=False),
            id="new text: new chunks, written in the new set",
        ),
        pytest.param(_ctx(old={"anyone": True}, new={"anyone": True}), id="the same list"),
        pytest.param(
            _ctx(namespace=OWNER, old={"anyone": True}, new={"owner": "a@example.com"}),
            id="not a mirror",
        ),
    ],
)
async def test_no_move_without_a_new_list_over_kept_text_in_a_mirror(
    restamps: list[tuple[Any, ...]], ctx: Any
) -> None:
    await app.after_lists([ctx])
    assert restamps == []


async def test_no_move_before_the_sets_are_kept(
    fleet: dict[str, Any], restamps: list[tuple[Any, ...]]
) -> None:
    fleet["at"] = sets.MIGRATION - 1
    await app.after_lists([_ctx(old={"anyone": True}, new={"owner": "a@example.com"})])
    assert restamps == []


async def test_a_failed_move_leaves_the_write_standing(
    monkeypatch: pytest.MonkeyPatch, restamps: list[tuple[Any, ...]]
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(store, "restamp", down)
    await app.after_lists([_ctx(old={"anyone": True}, new={"owner": "a@example.com"})])


@pytest.fixture
def upkept(monkeypatch: pytest.MonkeyPatch, restamps: list[tuple[Any, ...]]) -> dict[str, Any]:
    """The audit's answer (`drift`, or an error to raise) and the sources it was asked
    for (`asked`); each count joins `restamps`. No mirror counted yet."""
    world: dict[str, Any] = {"drift": [], "asked": []}

    async def stamp_drift(org: str, namespace: str, source_id: str) -> list[dict[str, Any]]:
        world["asked"].append(source_id)
        if isinstance(world["drift"], Exception):
            raise world["drift"]
        return world["drift"]

    async def refresh(org: str, namespace: str, *, model: str) -> None:
        restamps.append(("refresh", namespace, model))

    monkeypatch.setattr(store, "stamp_drift", stamp_drift)
    monkeypatch.setattr(store, "refresh", refresh)
    monkeypatch.setattr(app, "get_embedder", lambda: SimpleNamespace(model_name="m1"))
    return world


async def test_a_turns_upkeep_moves_its_sources_drifted_rows_then_counts_the_sets(
    upkept: dict[str, Any], restamps: list[tuple[Any, ...]]
) -> None:
    def drift(uri: str, held: int, want: int, keys: list[str]) -> dict[str, Any]:
        return {"source_uri": uri, "held": held, "want": want, "keys": keys, "live_version": 12}

    upkept["drift"] = [
        drift(URI, 0, 7, ["owner"]),
        drift("drive:b#src-1", 0, 7, ["owner"]),
        # A set no row names: its row is written, and its copy rows stay.
        drift("drive:c#src-1", 9, 9, ["group"]),
    ]

    await app.upkeep(ORG, MIRROR, "src-1")

    assert upkept["asked"] == ["src-1"]
    assert restamps == [
        ("ensure", MIRROR, {7: ["owner"], 9: ["group"]}),
        (
            "restamp",
            MIRROR,
            {URI: ([0], 7, 12), "drive:b#src-1": ([0], 7, 12), "drive:c#src-1": ([9], 9, 12)},
        ),
        ("refresh", MIRROR, "m1"),
    ]


async def test_a_timed_out_audit_repairs_nothing_and_still_counts_the_sets(
    upkept: dict[str, Any], restamps: list[tuple[Any, ...]], caplog: pytest.LogCaptureFixture
) -> None:
    """The audit's read runs past its time and raises: the turn moves no row, logs the
    mirror it left unaudited, and counts the sets all the same."""
    upkept["drift"] = RuntimeError("Code: 159. Timeout exceeded: elapsed 30 seconds")
    await app.upkeep(ORG, MIRROR, "src-1")
    assert restamps == [("refresh", MIRROR, "m1")]
    assert f"{MIRROR} not audited" in caplog.text


async def test_an_audits_move_ends_its_room_before_the_leases_lapse(
    monkeypatch: pytest.MonkeyPatch,
    upkept: dict[str, Any],
    restamps: list[tuple[Any, ...]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The turn's lease, never renewed, lapses at `lapses_at`: the audit's move is to end
    `MOVE_ROOM_S` before it (`store.restamp`'s `until`), and one that runs out of time
    leaves the mirror unaudited, logged, and counts the sets all the same. A write's
    move has no end."""
    upkept["drift"] = [
        {"source_uri": URI, "held": 0, "want": 7, "keys": ["owner"], "live_version": 12}
    ]
    ends: list[float] = []

    async def restamp(org: str, namespace: str, moves: Any, *, until: float) -> None:
        ends.append(until)
        raise TimeoutError("a move statement would end past the move's end")

    monkeypatch.setattr(store, "restamp", restamp)
    await app.upkeep(ORG, MIRROR, "src-1", lapses_at=1000.0)
    assert ends == [1000.0 - app.MOVE_ROOM_S]
    assert [call[0] for call in restamps] == ["ensure", "refresh"]
    assert f"{MIRROR} not audited" in caplog.text

    await app.after_lists([_ctx(old={"anyone": True}, new={"owner": "a@example.com"})])
    assert ends[1:] == [math.inf]


async def test_a_process_counts_a_mirror_once_however_many_sources_feed_it(
    upkept: dict[str, Any], restamps: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each source's turn audits its own copies; the mirror's count runs on the first
    and then once `COUNT_EVERY_S` has passed, keyed on the mirror."""
    clock = ManualClock(1000.0)
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", clock.monotonic)
    for source in ("src-1", "src-2"):
        await app.upkeep(ORG, MIRROR, source)
    await app.upkeep(ORG, OTHER_MIRROR, "src-3")
    # A second short of `COUNT_EVERY_S` after the mirror's last count, then that long after.
    clock.advance(app.COUNT_EVERY_S - 1)
    await app.upkeep(ORG, MIRROR, "src-1")
    clock.advance(1)
    await app.upkeep(ORG, MIRROR, "src-2")

    assert upkept["asked"] == ["src-1", "src-2", "src-3", "src-1", "src-2"]
    assert [call for call in restamps if call[0] == "refresh"] == [
        ("refresh", MIRROR, "m1"),
        ("refresh", OTHER_MIRROR, "m1"),
        ("refresh", MIRROR, "m1"),
    ]


async def test_a_failed_count_holds_the_mirrors_next_count_off_all_the_same(
    upkept: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count that fails still starts the mirror's `COUNT_EVERY_S`: the next turn within
    it counts nothing."""
    tries: list[str] = []

    async def refresh(org: str, namespace: str, *, model: str) -> None:
        tries.append(namespace)
        raise RuntimeError("down")

    monkeypatch.setattr(store, "refresh", refresh)
    await app.upkeep(ORG, MIRROR, "src-1")
    await app.upkeep(ORG, MIRROR, "src-2")
    assert upkept["asked"] == ["src-1", "src-2"]
    assert tries == [MIRROR]


async def test_an_upkeep_never_fails_the_turn_and_waits_for_the_kept_sets(
    monkeypatch: pytest.MonkeyPatch,
    fleet: dict[str, Any],
    upkept: dict[str, Any],
    restamps: list[tuple[Any, ...]],
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(store, "refresh", down)
    upkept["drift"] = RuntimeError("down")
    await app.upkeep(ORG, MIRROR, "src-1")
    for over in ({"pg": True}, {"pg": False, "at": sets.MIGRATION - 1}):
        fleet.update(over)
        await app.upkeep(ORG, MIRROR, "src-1")
    assert upkept["asked"] == ["src-1"] and restamps == []


# --- No op serves a set ---

# Each module that names the table, and why it serves no set row to a caller.
_NAMED_BY: dict[str, str] = {
    "server/core/vectors/index/access_sets.py": "the search's read: set ids, never rows",
    "server/knowledge/store/access_sets.py": "the writes' and the upkeep's own statements",
    "server/erasure/store/steps_access_sets.py": "the namespace erasure's delete",
    "server/erasure/store/census.py": "the erasure's residue count",
    "server/erasure/store/mutations.py": "the tables an erasure's delete may name",
    "server/erasure/app/saga_steps.py": "the erasure step's name",
    "server/core/governance_journal.py": "the removal path's tables",
    "server/core/label_scope.py": "the unlabelled tables",
    "server/cli/cell_move_inventory.py": "a move's class of the table: its rows copied unread",
}


def test_no_op_reads_the_access_sets() -> None:
    """A set row is search state: no op returns one (`_NAMED_BY`)."""
    root = Path(__file__).resolve().parents[2]
    named = {
        str(path.relative_to(root))
        for path in (root / "server").rglob("*.py")
        if "vector_access_sets" in path.read_text(encoding="utf-8")
    }
    assert named == set(_NAMED_BY)
