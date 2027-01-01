"""The sort keys of loom.memory_code_links and loom.memory_event_refs name the memory row a
link or a ref was made from: its namespace, id and identity (agent, user_id, session_id,
memory_key). Two rows of one id under one name, a copy restored into the namespace under
another agent beside the original, each keep their links and refs through a merge. Run on
clickhouse-local, which merges by the sort key."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import table_rebuild as tool
from server.core.schema import table_rebuild as tr
from server.memory.app import event_refs
from server.memory.app.code_link_pass import PassResult
from server.memory.store import code_links
from server.memory.store import event_refs as refs_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_MID = "00000000-0000-0000-0000-000000000001"
# the original and a copy restored into its namespace under another agent: one id
_ROWS = (("a", "k"), ("b", "k"))


def _link(agent: str, key: str, version: int) -> str:
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, user_id, session_id, inputs_hash, state, "
        f"version) VALUES ('o', 'code-a', 'src/a.py', 'src.a::read', 'n', '{_MID}', "
        f"'{key}', '{agent}', 'u', '-', 'inputs-{agent}', 'fresh', {version})"
    )


def _ref(agent: str, key: str, version: int) -> str:
    return (
        "INSERT INTO loom.memory_event_refs (org, namespace, memory_id, code_namespace, ref, "
        "agent, user_id, session_id, memory_key, inputs_hash, written_at, version) VALUES "
        f"('o', 'n', '{_MID}', 'code-a', '12', '{agent}', 'u', '-', '{key}', "
        f"'inputs-{agent}', '2026-09-01 00:00:00', {version})"
    )


@pytest.mark.parametrize(
    ("table", "row"),
    [("memory_code_links", _link), ("memory_event_refs", _ref)],
    ids=["links", "refs"],
)
def test_a_merge_keeps_the_rows_of_each_memory_of_one_id_under_one_name(table, row) -> None:
    """The link (or ref) of the original and the copy's, at one place: each is its own row
    once the parts merge."""
    inserts = [row(agent, key, version) for version, (agent, key) in enumerate(_ROWS, 1)]
    kept = run(
        [ddl(table), *inserts, f"OPTIMIZE TABLE loom.{table} FINAL"],
        f"SELECT agent, inputs_hash FROM loom.{table} FINAL ORDER BY agent",
    )
    assert kept == [
        {"agent": "a", "inputs_hash": "inputs-a"},
        {"agent": "b", "inputs_hash": "inputs-b"},
    ]


def _status(agent: str, text: str) -> dict[str, Any]:
    """A link worker head of a status note in the namespace `n`, written by `agent`."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": agent,
        "user_id": "u",
        "session_id": "-",
        "memory_key": "k",
        "mid": _MID,
        "value": json.dumps(text),
        "tags": ["repo:a"],
        "files": [],
        "sha": hashlib.sha256(text.encode()).hexdigest(),
        "status": "active",
        "tombstoned_at": None,
        "memory_type": "semantic",
        "updated_at": datetime(2026, 9, 1),
    }


@pytest.mark.asyncio
async def test_the_refs_of_a_restored_copy_of_another_text_leave_the_originals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The original names one PR, its copy restored under another agent another: the pass
    over the copy keeps the original's ref, and a merge keeps both."""
    ch = KeptCH(tmp_path, ddl("memory_event_refs"), ddl("erasure_requests"))
    monkeypatch.setattr(refs_store, "_default_client", lambda: ch)
    monkeypatch.setattr(event_refs, "code_namespace_for", lambda org, ns, tags: "code-a")

    async def first_written(org: str, heads: list[dict[str, Any]]) -> dict[Any, datetime]:
        return {}

    monkeypatch.setattr(refs_store, "first_written", first_written)
    original = _status("a", "Auth refactor in progress, waiting on PR #12.")
    copy = _status("b", "Auth refactor in progress, waiting on PR #34.")
    for head in (original, copy):
        await event_refs.extract_org("o", [head], PassResult())
    await ch.execute("OPTIMIZE TABLE loom.memory_event_refs FINAL")
    live = await ch.query_all(
        "SELECT agent, ref FROM loom.memory_event_refs FINAL "
        "WHERE tombstoned_at IS NULL ORDER BY agent"
    )
    assert live == [{"agent": "a", "ref": "12"}, {"agent": "b", "ref": "34"}]


# ---- the rebuild's step on the old keys ----------------------------------------------------

# each table's sort key before the rebuild, and the column a place of a memory adds to it
_OLD = {
    "memory_code_links": (
        "(org, code_namespace, path, qualified_name, namespace, memory_id)",
        "path",
    ),
    "memory_event_refs": ("(org, namespace, memory_id, code_namespace, ref)", "ref"),
}
_OTHER = "00000000-0000-0000-0000-000000000002"
_NO_MERGES = (
    "max_bytes_to_merge_at_max_space_in_pool = 1, max_bytes_to_merge_at_min_space_in_pool = 1"
)
# (memory id, place, agent, version, tombstoned): the original `a` and its copy `b` at one
# id, with parts not merged. p1: the copy wrote last; p2: the original dropped its own
# link before that; p3: the original wrote last; p4: the copy dropped its link last; p5:
# the original alone; p6: the copy wrote last, below it the original's newest version
# holds a tombstone and, inserted after it, a live row; p7: the copy wrote last, below it
# the original's row stands twice; p8: the copy wrote last, one version after the original;
# p9: a second copy `c` wrote last, after the copy and the original. The other memory has
# one identity.
_PARTS = (
    (_MID, "p1", "a", 10, False),
    (_MID, "p1", "b", 20, False),
    (_MID, "p2", "a", 10, False),
    (_MID, "p2", "a", 11, True),
    (_MID, "p2", "b", 20, False),
    (_MID, "p3", "a", 30, False),
    (_MID, "p3", "b", 20, False),
    (_MID, "p4", "a", 10, False),
    (_MID, "p4", "b", 20, True),
    (_MID, "p5", "a", 5, False),
    (_MID, "p5", "a", 6, False),
    (_MID, "p6", "a", 10, True),
    (_MID, "p6", "a", 10, False),
    (_MID, "p6", "b", 20, False),
    (_MID, "p7", "a", 10, False),
    (_MID, "p7", "a", 10, False),
    (_MID, "p7", "b", 20, False),
    (_MID, "p8", "a", 19, False),
    (_MID, "p8", "b", 20, False),
    (_MID, "p9", "a", 10, False),
    (_MID, "p9", "b", 11, False),
    (_MID, "p9", "c", 20, False),
    (_OTHER, "p1", "a", 7, False),
)


def _part(table: str, mid: str, place: str, agent: str, version: int, tombstoned: bool) -> str:
    gone = "'2026-09-02 00:00:00'" if tombstoned else "NULL"
    if table == "memory_code_links":
        return (
            f"INSERT INTO loom.{table} (org, code_namespace, path, qualified_name, namespace, "
            "memory_id, memory_key, agent, user_id, session_id, inputs_hash, state, "
            f"suggestion, tombstoned_at, version) VALUES ('o', 'c', '{place}', 'q', 'n', "
            f"'{mid}', 'k', '{agent}', 'u', '-', '{agent}{version}', 'changed', 'fix', "
            f"{gone}, {version})"
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, memory_id, code_namespace, ref, agent, "
        "user_id, session_id, memory_key, inputs_hash, written_at, tombstoned_at, version) "
        f"VALUES ('o', 'n', '{mid}', 'c', '{place}', '{agent}', 'u', '-', 'k', "
        f"'{agent}{version}', '2026-09-01 00:00:00', {gone}, {version})"
    )


def _live(table: str, place: str) -> str:
    """Each live row of `table`, by memory id, place and agent."""
    return (
        f"SELECT toString(memory_id) AS mid, {place} AS place, agent, inputs_hash "
        f"FROM loom.{table} FINAL WHERE tombstoned_at IS NULL ORDER BY mid, place, agent"
    )


def _tombstones(table: str, place: str) -> str:
    """Each tombstone `table` stores, merged or not, by memory id, place, agent and
    version."""
    return (
        f"SELECT toString(memory_id) AS mid, {place} AS place, agent, version "
        f"FROM loom.{table} WHERE tombstoned_at IS NOT NULL"
    )


def _layouts(table: str) -> tuple[str, str, str]:
    """`table`'s step, its target, and its old layout, whose parts each process that opens
    the store leaves unmerged, and which stores an insert that repeats an earlier one (p7)."""
    file, target = tr.find_target(table)
    (step,) = tr.find_steps(table, file)
    new_key = tr.layout_of(target).sorting_key
    window = "non_replicated_deduplication_window = "
    old = (
        target.replace(f"ORDER BY ({new_key})", f"ORDER BY {_OLD[table][0]}")
        .replace("SETTINGS ", f"SETTINGS {_NO_MERGES}, ")
        .replace(f"{window}1000", f"{window}0")
    )
    assert f"{window}0" in old
    return step, target, old


def _at(row: dict[str, Any]) -> tuple[str, str, str, int]:
    return (row["mid"][-1], row["place"], row["agent"], int(row["version"]))


# each live row the old key reads, by memory id, place and agent
_OLD_READ = [("1", "p1", "b"), ("1", "p2", "b"), ("1", "p3", "a"), ("1", "p5", "a")] + [
    ("1", "p6", "b"),
    ("1", "p7", "b"),
    ("1", "p8", "b"),
    ("1", "p9", "c"),
    ("2", "p1", "a"),
]
# each tombstone the step writes, by memory id, place, agent and version: one version
# below its place's newest, one for each row of its writer at the version it retracts
_STEP_WROTE = [("1", "p1", "a", 19), ("1", "p3", "b", 29), ("1", "p4", "a", 19)] + [
    ("1", "p6", "a", 19),
    ("1", "p6", "a", 19),
    ("1", "p7", "a", 19),
    ("1", "p7", "a", 19),
    ("1", "p8", "a", 19),
    ("1", "p9", "a", 19),
    ("1", "p9", "b", 19),
]


@pytest.mark.parametrize("table", list(_OLD))
def test_the_step_keeps_each_place_reading_as_the_old_key_read_it(
    table: str, tmp_path: Path
) -> None:
    """Rows of two identities at one place, in parts not merged, copied to the new key: with
    the step first, each place reads as the old key read it; without it, the older
    identity's row would read live again. At p6 the copy keeps either of the original's
    two rows at its newest version, so the step ranks the live one first and tombstones
    it, joined back to both rows at that version. At p8 the step's
    tombstone ties with the original's row, one version below the copy's, and ranks above
    it on a rerun. At p9 the tombstones of `a` and `b` share the old key and a version, and
    each is written. The step changes no read under the old key, and a rerun writes
    nothing."""
    place = _OLD[table][1]
    step, target, old = _layouts(table)
    twin = tr.twin_statement(target, table, f"{table}{tr.TWIN_SUFFIX}")
    parts = [_part(table, *p) for p in _PARTS]
    run([old, *parts, twin], "SELECT 1", path=tmp_path)
    before = run([], _live(table, place), path=tmp_path)
    copy = f"INSERT INTO loom.{table}{tr.TWIN_SUFFIX} SELECT * FROM loom.{table}"
    unstepped = run([copy], _live(f"{table}{tr.TWIN_SUFFIX}", place), path=tmp_path)
    count = f"SELECT count() AS n FROM loom.{table}"
    gone = run(
        [f"TRUNCATE TABLE loom.{table}{tr.TWIN_SUFFIX}"], _tombstones(table, place), path=tmp_path
    )
    run([step], "SELECT 1", path=tmp_path)
    wrote = Counter(map(_at, run([], _tombstones(table, place), path=tmp_path)))
    assert sorted((wrote - Counter(map(_at, gone))).elements()) == _STEP_WROTE
    assert run([], _live(table, place), path=tmp_path) == before
    written = run([], count, path=tmp_path)
    assert written == [{"n": len(_PARTS) + len(_STEP_WROTE)}]
    assert run([step], count, path=tmp_path) == written
    stepped = run([copy], _live(f"{table}{tr.TWIN_SUFFIX}", place), path=tmp_path)
    assert [(r["mid"][-1], r["place"], r["agent"]) for r in before] == _OLD_READ
    # at p8 the copy keeps either of the original's two rows at one version
    assert [r for r in stepped if (r["place"], r["agent"]) != ("p8", "a")] == before
    # p6 reads live or not by the row the copy kept
    assert [
        (r["place"], r["agent"]) for r in unstepped if r not in before and r["place"] != "p6"
    ] == [("p1", "a"), ("p3", "b"), ("p4", "a"), ("p7", "a"), ("p8", "a"), ("p9", "a"), ("p9", "b")]


@pytest.mark.parametrize("table", list(_OLD))
def test_the_step_after_the_swap_reads_the_old_table_into_the_new_one(
    table: str, tmp_path: Path
) -> None:
    """After its swap the tool runs the step once more (`reading_from`): it reads the old
    table under its new name wherever the statement reads the live one, and inserts into
    the new table by position. Over a copy taken before any step, each place of the new
    table then reads as the old key read it, and a repeat writes rows the new key
    collapses."""
    place = _OLD[table][1]
    step, target, old = _layouts(table)
    pre = f"{table}{tr.PRE_SUFFIX}"
    after_swap = tool.reading_from(step, table, pre)
    assert after_swap.startswith(f"INSERT INTO loom.{table}\n")
    assert after_swap.count(f"loom.{pre}") == step.count(f"loom.{table}") - 1 > 1
    parts = [_part(table, *p) for p in _PARTS]
    swap = [f"RENAME TABLE loom.{table} TO loom.{pre}", target]
    copy = f"INSERT INTO loom.{table} SELECT * FROM loom.{pre}"
    run([old, *parts, *swap, copy, after_swap], "SELECT 1", path=tmp_path)
    live = run([], _live(table, place), path=tmp_path)
    assert [(r["mid"][-1], r["place"], r["agent"]) for r in live] == _OLD_READ
    assert run([], _live(pre, place), path=tmp_path) == live
    final = f"SELECT count() AS n FROM loom.{table} FINAL"
    counted = run([], final, path=tmp_path)
    assert run([after_swap], final, path=tmp_path) == counted


# ---- pages in key order ------------------------------------------------------------------


def _placed(path: str, agent: str) -> str:
    """A link at `path` of the memory `_MID`, made from the row `agent` wrote, no pass has
    covered and fingerprinted under other rules."""
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, user_id, session_id, state, "
        f"fingerprint_version, version) VALUES ('o', 'c', '{path}', 'q', 'n', '{_MID}', 'k', "
        f"'{agent}', 'u', '-', 'fresh', 'old', 1)"
    )


# each read that pages the links in key order, from the start `after`, `limit` at a time
_PAGED = {
    "uncovered": lambda ch, after, limit: code_links.uncovered(
        "o", "c", "head", after=after, limit=limit, ch=ch
    ),
    "stale_fingerprints": lambda ch, after, limit: code_links.stale_fingerprints(
        "o", "c", "new", after=after, limit=limit, ch=ch
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(_PAGED))
async def test_a_page_of_links_ends_after_every_writers_link_of_its_last_place(
    read: str, tmp_path: Path
) -> None:
    """The original's and the copy's links at one place share the key a page starts after:
    a page ends before them or after both, so each link is read once."""
    ch = KeptCH(tmp_path, ddl("memory_code_links"))
    links = [("p1", "a"), ("p2", "a"), ("p2", "b"), ("p3", "a"), ("p4", "a"), ("p4", "b")]
    for path, agent in links:
        await ch.execute(_placed(path, agent))
    pages: list[list[tuple[str, str]]] = []
    after: tuple[str, ...] | None = None
    while not pages or after is not None:
        rows, after = await _PAGED[read](ch, after, 2)
        pages.append(sorted((r["path"], r["agent"]) for r in rows))
    assert pages == [[("p1", "a")], [("p2", "a"), ("p2", "b")], [("p3", "a")], links[4:], []]


def _pending(path: str, agent: str, version: int) -> str:
    """A pending link at `path` of the memory `_MID`, made from the row `agent` wrote, at
    `version`."""
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, user_id, session_id, state, version) "
        f"VALUES ('o', 'c', '{path}', 'q', 'n', '{_MID}', 'k', '{agent}', 'u', '-', "
        f"'pending', {version})"
    )


@pytest.mark.asyncio
async def test_a_page_of_pending_names_ends_after_every_writers_row_at_its_last_version(
    tmp_path: Path,
) -> None:
    """The original's and the copy's pending links at one place and version share the
    cursor a page of pending names starts after (its version and a digest of the place
    and memory): a page that reaches one of them takes both, so neither is passed over."""
    ch = KeptCH(tmp_path, ddl("memory_code_links"))
    links = [("p1", "a", 1), ("p2", "a", 2), ("p2", "b", 2), ("p3", "a", 3)]
    for link in links:
        await ch.execute(_pending(*link))
    pages: list[list[tuple[str, str, int]]] = []
    after: tuple[int, str] | None = None
    while not pages or after is not None:
        rows, after = await code_links.pending(
            "o", "c", days=1, after=after, before=10, limit=2, ch=ch
        )
        pages.append(sorted((r["path"], r["agent"], int(r["version"])) for r in rows))
    assert pages == [links[:3], links[3:]]


class _ReadCounted:
    """A client over `kept` that notes the rows ClickHouse read for each read of the
    links."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept, self.reads = kept, []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        if "loom.memory_code_links" in sql:
            self.reads.append(self.kept.rows_read(sql, params, settings={"max_threads": 8}))
        return await self.kept.query_all(sql, params)

    async def execute(self, sql: str, params: Any = None, **_: Any) -> int:
        return await self.kept.execute(sql, params)


@pytest.mark.asyncio
async def test_a_sweep_page_reads_its_key_range_not_the_tables_rest(tmp_path: Path) -> None:
    """A sweep page of 10 links of a table of 500 000 reads in key order and stops at its
    last row: a few granules, not the rows after it."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_code_links"))
    await ch.execute(
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, user_id, session_id, state, version) "
        "SELECT 'o', 'c', leftPad(toString(number), 6, '0'), 'q', 'n', "
        f"'{_MID}', 'k', 'a', 'u', '-', 'fresh', 1 FROM numbers(500000)"
    )
    counted = _ReadCounted(ch)
    await code_links.sweep_page(None, 1, ch=counted)
    assert counted.reads and max(counted.reads) < 20_000, counted.reads
