"""The reads of `loom.memory_belief_sources` and `loom.memory_evidence` that take a key's
newest row with no `FINAL` judge a link or a turn by that row's tombstone flag, a tie in
the second going to the tombstone (`link_rows.TIE_TO_TOMBSTONE`).

An aggregate skips a NULL argument, so `argMax(tombstoned_at, created_at)` answers the
key's newest tombstone, not its newest row's value: a live row written after a tombstone
reads as deleted until a merge keeps it alone. `created_at` is whole seconds. Of two rows
in one second, `argMax` keeps the first it meets, a sort leaves them in no set order, and a
merge keeps the one written last. So a read ordered by `created_at` alone serves a tie
whichever row it happens to meet first. Under `TIE_TO_TOMBSTONE` a served read hides a tie
until a merge keeps one row, and then serves the row the merge kept.

Each read runs on clickhouse-local, on one thread, which meets a table's parts in the order
they were written, over a key's two rows in two parts: unmerged, with merges stopped, as a
read sees them before a merge, and merged."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.app import evidence_reads
from server.memory.domain.link_rows import TIE_TO_LIVE
from server.memory.store import reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run
from tests.unit.sql_strings import literals
from tests.unit.test_labelled_source_turns import NS, _deep, _hit, _labels, _memory, _passages

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ROOT = Path(__file__).resolve().parents[2]
KEY = "home"
MEMORY = "00000000-0000-0000-0000-0000000000a1"
TURN = "00000000-0000-0000-0000-0000000000e1"
OLDER, NEWER = "2026-01-01 08:00:00", "2026-01-02 08:00:00"
# (created_at, tombstoned_at) of the key's two rows, in the order they are written, and
# whether the table is merged before the read: `relinked` writes the live row after the
# tombstone, `deleted` the tombstone after it, `tied` the tombstone after it in the same
# second, `tied_live_last` the live row after the tombstone in the same second. A merge
# keeps the row written last (`tied_merged`, `tied_live_last_merged`).
CASES: dict[str, tuple[tuple[tuple[str, str | None], ...], bool]] = {
    "relinked": (((OLDER, OLDER), (NEWER, None)), False),
    "deleted": (((OLDER, None), (NEWER, NEWER)), False),
    "tied": (((OLDER, None), (OLDER, OLDER)), False),
    "tied_merged": (((OLDER, None), (OLDER, OLDER)), True),
    "tied_live_last": (((OLDER, OLDER), (OLDER, None)), False),
    "tied_live_last_merged": (((OLDER, OLDER), (OLDER, None)), True),
}
LIVE = {
    "relinked": True,
    "deleted": False,
    "tied": False,
    "tied_merged": False,
    # Hidden until a merge, then served: the merge kept the live row.
    "tied_live_last": False,
    "tied_live_last_merged": True,
}


class _OneThread(LocalCH):
    """A `LocalCH` that reads on one thread, which meets a table's parts in the order they
    were written."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(self.setup, sql, params, settings={"max_threads": 1})

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


def _at(tombstoned_at: str | None) -> str:
    return f"'{tombstoned_at}'" if tombstoned_at else "NULL"


def _written(table: str, case: str, rows: list[str]) -> list[str]:
    """`table` and `rows` inserted one statement each, each its own part, then merged or
    with merges stopped, as `case` says."""
    merged = CASES[case][1]
    return [
        ddl(table),
        *([] if merged else [f"SYSTEM STOP MERGES loom.{table}"]),
        *rows,
        *([f"OPTIMIZE TABLE loom.{table} FINAL"] if merged else []),
    ]


def _links(case: str) -> list[str]:
    """The link of `MEMORY` to `TURN`, written twice as `case` says."""
    return _written(
        "memory_belief_sources",
        case,
        [
            "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
            " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at)"
            f" VALUES ('o', '{NS}', '{KEY}', '{MEMORY}', '{TURN}', 'extracted_from', 0, 10,"
            f" '{created}', {_at(tomb)})"
            for created, tomb in CASES[case][0]
        ],
    )


def _live_link() -> list[str]:
    return [
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at) VALUES"
        f" ('o', '{NS}', '{KEY}', '{MEMORY}', '{TURN}', 'extracted_from', 0, 10, '{OLDER}')",
    ]


def _turns(case: str) -> list[str]:
    """The evidence row `TURN`, written twice under one sort key as `case` says."""
    return _written(
        "memory_evidence",
        case,
        [
            "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role,"
            " content, content_sha256, observed_at, created_at, tombstoned_at, source_class)"
            f" VALUES ('{TURN}', 'o', '{NS}', 'a', 'user', 'the turn', '', '{OLDER}',"
            f" '{created}', {_at(tomb)}, 'extracted')"
            for created, tomb in CASES[case][0]
        ],
    )


def _live_turn() -> list[str]:
    return [
        ddl("memory_evidence"),
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, created_at, source_class) VALUES"
        f" ('{TURN}', 'o', '{NS}', 'a', 'user', 'the turn', '', '{OLDER}', '{OLDER}',"
        " 'extracted')",
    ]


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_the_belief_support_count_counts_a_link_by_its_newest_row(case: str) -> None:
    """Search's support count (`reads.count_belief_support`). Fails under `relinked` while
    the count takes the newest tombstone for the newest row, and under a tie while it takes
    the flag by `created_at` alone."""
    found = await reads.count_belief_support(_OneThread(*_links(case)), "o", [(NS, KEY)])
    assert found == int(LIVE[case])


# A read that decides what to retire, by `TIE_TO_LIVE`, reads a tie as the live row until a
# merge keeps one.
RETIRED_LIVE = {**LIVE, "tied": True, "tied_live_last": True}


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
def test_the_retirement_order_reads_a_tie_as_live(case: str) -> None:
    """`link_rows.TIE_TO_LIVE`, the order of a read that decides what to retire: a tie in
    the second reads as the live row before a merge, so a retirement takes the link again
    rather than skip it. Fails under `tied` while the order is `TIE_TO_TOMBSTONE`."""
    [row] = run(
        _links(case),
        f"SELECT argMax(tombstoned_at IS NULL, {TIE_TO_LIVE}) AS live"
        " FROM loom.memory_belief_sources",
        settings={"max_threads": 1},
    )
    assert bool(row["live"]) is RETIRED_LIVE[case]


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_memory_evidence_lists_a_link_by_its_newest_row(case: str) -> None:
    """`memory.evidence`'s links of the memory read (`evidence_reads._belief_links`). Fails
    under `relinked` while the read takes the newest tombstone for the newest row, and
    under `tied` while it takes the flag by `created_at` alone."""
    asked = MemoryEvidenceInput(org="o", namespace=NS, agent="a", memory_key=KEY)
    links = await evidence_reads._belief_links(_OneThread(*_links(case)), asked, MEMORY, NS)
    assert [link["eid"] for link in links] == ([TURN] if LIVE[case] else [])


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_memory_evidence_opens_a_turn_by_its_newest_row(case: str) -> None:
    """`memory.evidence`'s turns of the links (`reads.evidence_turn_rows`). Evidence ids are
    minted per insert and no writer tombstones a turn, so this holds the read to the rule
    the link reads keep. Fails under `relinked` while the read takes the newest tombstone
    for the newest row, and under `tied` while it takes the flag by `created_at` alone."""
    rows = await reads.evidence_turn_rows(
        _OneThread(*_turns(case)), "o", [NS], [TURN], WHOLE_NAMESPACE
    )
    assert [r["eid"] for r in rows] == ([TURN] if LIVE[case] else [])


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_a_source_passage_follows_a_link_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Search's source passages (`payload._source_passages`), the links read. Fails under
    `relinked` while the read takes the newest tombstone for the newest row, and under
    `tied` while it takes the flag by `created_at` alone."""
    _labels(monkeypatch, "reading")
    ch = _OneThread(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_links(case), *_live_turn())
    passages = await _passages(monkeypatch, ch, _hit(KEY, "alice"))
    assert passages == ({f"{NS}/{KEY}": "the turn"} if LIVE[case] else {})


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_a_source_passage_opens_a_turn_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Search's source passages, the turns read. Fails under `relinked` while the read takes
    the newest tombstone for the newest row, and under `tied` while it takes the flag by
    `created_at` alone."""
    _labels(monkeypatch, "reading")
    ch = _OneThread(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_live_link(), *_turns(case))
    passages = await _passages(monkeypatch, ch, _hit(KEY, "alice"))
    assert passages == ({f"{NS}/{KEY}": "the turn"} if LIVE[case] else {})


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_the_deep_pass_follows_a_link_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """`memory.ask`'s deep pass (`deep_evidence._links_sql`), which takes a key's newest row
    with `LIMIT 1 BY`, in the same order: a tie goes to the tombstone by the order itself,
    not by where a sort on `created_at` alone happens to leave two equal rows. Fails under
    `tied_live_last` while the read sorts by `created_at` alone."""
    _labels(monkeypatch, "reading")
    ch = _OneThread(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_links(case), *_live_turn())
    opened = await _deep(ch, _hit(KEY, "alice"))
    assert opened == ([((KEY,), "the turn")] if LIVE[case] else [])


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
async def test_the_deep_pass_opens_a_turn_by_its_newest_row(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The deep pass's turns (`deep_evidence._evidence_sql`), in the same order. Fails under
    `tied_live_last` while the read sorts by `created_at` alone."""
    _labels(monkeypatch, "reading")
    ch = _OneThread(ddl("memory"), _memory(NS, "alice", KEY, MEMORY), *_live_link(), *_turns(case))
    opened = await _deep(ch, _hit(KEY, "alice"))
    assert opened == ([((KEY,), "the turn")] if LIVE[case] else [])


# `argMax` or `argMaxIf` whose value is the bare nullable column, under a table qualifier
# or none.
_BARE = re.compile(r"\bargMax(?:If)?\(\s*(?:\w+\.)?tombstoned_at\s*,")
_LINK_TABLES = re.compile(r"\bloom\.memory_(?:belief_sources|evidence)\b")
# One of the two orders of `link_rows`, as the f-string field that names it.
_TIE = re.compile(r"\{(?:\w+\.)?TIE_TO_(?:TOMBSTONE|LIVE)\}")
_AS = re.compile(r"\s+AS\s+(\w+)$")
_FLAG_AGG = re.compile(r"\bargMax(?:If)?\(")
_ROW_PICK = re.compile(r"\bLIMIT\s+1\b(?:\s+BY\s+(?P<by>[\w.]+(?:\s*,\s*[\w.]+)*))?")
_ORDER_BY = re.compile(r"ORDER\s+BY\b")
# Session search's dedup keeps the earliest row of each text, its tombstones filtered first.
_DEDUP_KEY = "content_sha256"


def _args(text: str, open_at: int) -> list[str]:
    """The top-level arguments of the call whose `(` is at `open_at`."""
    args: list[str] = []
    depth, start = 0, open_at + 1
    for i in range(open_at, len(text)):
        if text[i] in "({[":
            depth += 1
        elif text[i] in ")}]":
            depth -= 1
            if depth == 0:
                return [*args, text[start:i].strip()]
        elif text[i] == "," and depth == 1:
            args.append(text[start:i].strip())
            start = i + 1
    return [*args, text[start:].strip()]


def _order_before(text: str, at: int) -> list[str] | None:
    """The terms of the `ORDER BY` that ends at `at` in the same query, or None for none."""
    depth = 0
    for i in range(at - 1, -1, -1):
        if text[i] in ")}]":
            depth += 1
        elif text[i] in "({[":
            if depth == 0:
                return None
            depth -= 1
        elif depth == 0 and (order_by := _ORDER_BY.match(text, i)):
            return _args(f"({text[order_by.end() : at]})", 0)
    return None


def _bare_name(term: str) -> str:
    return term.rsplit(".", 1)[-1]


def _untied(text: str) -> list[str]:
    """What in `text` takes a link's or turn's newest row in another order than one of
    `link_rows`' two: an `argMax` of the tombstone flag by anything but `{TIE_TO_TOMBSTONE}`,
    `{TIE_TO_LIVE}` or an alias of one, and a `LIMIT 1` or `LIMIT 1 BY` whose `ORDER BY`
    holds anything but its keys and one of the two, descending. An unordered `LIMIT 1` is an
    existence test and picks no row by age."""
    aliases = {m.group(1) for m in re.finditer(_TIE.pattern + r"\s+AS\s+(\w+)", text)}
    found = []
    for call in _FLAG_AGG.finditer(text):
        args = _args(text, call.end() - 1)
        if len(args) < 2 or "tombstoned_at" not in args[0]:
            continue
        by = _AS.sub("", args[1])
        if not (_TIE.fullmatch(by) or by in aliases):
            found.append(f"argMax({args[0]}, {args[1]})")
    for pick in _ROW_PICK.finditer(text):
        keys = [k.strip() for k in (pick.group("by") or "").split(",") if k.strip()]
        if keys and _bare_name(keys[-1]) == _DEDUP_KEY:
            continue
        order = _order_before(text, pick.start())
        if order is None and not keys:
            continue
        rest = [term for term in order or [] if _bare_name(term) not in map(_bare_name, keys)]
        tied = len(rest) == 1 and re.fullmatch(_TIE.pattern + r"\s+DESC", rest[0])
        if not tied:
            found.append(f"ORDER BY {', '.join(order or [])} {pick.group(0)}")
    return found


def _statements() -> list[tuple[str, str]]:
    """(where, text) of every string literal under server/, docstrings left out."""
    return [
        (f"{path.relative_to(ROOT)}:{literal.line}", literal.text)
        for path in sorted((ROOT / "server").rglob("*.py"))
        for literal in literals(ast.parse(path.read_text(encoding="utf-8")))
    ]


def test_no_statement_takes_the_newest_tombstone_for_the_newest_row() -> None:
    """No statement under server/ aggregates `tombstoned_at` itself with `argMax`: it takes
    the flag (`tombstoned_at IS NULL` or `IS NOT NULL`), whose value is never NULL. Fails on
    a statement that names the bare column."""
    assert [where for where, text in _statements() if _BARE.search(text)] == []


def test_a_link_or_turn_read_takes_a_newest_row_in_one_of_the_two_orders() -> None:
    """Every statement that names the link or turn table takes a key's newest row in one of
    `link_rows`' two orders, so the order breaks a tie in the second, not the row read
    first: each `argMax` of the tombstone flag is by `{TIE_TO_TOMBSTONE}`, `{TIE_TO_LIVE}` or
    an alias of one, and each `ORDER BY … LIMIT 1` or `LIMIT 1 BY` orders by its keys and one
    of the two, descending. Session search's dedup, whose keys end in `content_sha256`, is
    left out. Fails on any other order, `created_at` alone included."""
    found = [
        f"{where} {piece}"
        for where, text in _statements()
        if _LINK_TABLES.search(text)
        for piece in _untied(" ".join(text.split()))
    ]
    assert found == []


def test_the_lints_read_each_form() -> None:
    assert _BARE.search("argMax(tombstoned_at, created_at) AS t")
    assert _BARE.search("argMaxIf( tombstoned_at , version, x)")
    assert _BARE.search("argMax(l.tombstoned_at, l.created_at)")
    assert not _BARE.search("argMax(tombstoned_at IS NOT NULL, created_at)")
    assert not _BARE.search("argMax(tuple(tombstoned_at), version).1")
    for untied in (
        "argMax(tombstoned_at IS NULL, created_at) AS live",
        "argMax(l.tombstoned_at IS NOT NULL, l.created_at)",
        "argMax(isNull(tombstoned_at), created_at)",
        "argMax(tombstoned_at IS NULL, toUInt64(created_at) * 2 + (tombstoned_at IS NOT NULL))",
        "argMax(tombstoned_at IS NULL, {order})",
        "argMax(memory_id, created_at AS stamp), argMax(tombstoned_at IS NULL, stamp)",
        "ORDER BY evidence_id, created_at DESC LIMIT 1 BY evidence_id",
        "ORDER BY created_at DESC, evidence_id LIMIT 1 BY evidence_id",
        "ORDER BY k, l.created_at DESC LIMIT 1 BY k",
        "ORDER BY evidence_id, {TIE_TO_TOMBSTONE} ASC LIMIT 1 BY evidence_id",
        "ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC, observed_at LIMIT 1 BY evidence_id",
        "SELECT * FROM (SELECT evidence_id ORDER BY created_at DESC) LIMIT 1 BY evidence_id",
        "WHERE evidence_id = {id:UUID} ORDER BY created_at DESC LIMIT 1",
    ):
        assert _untied(untied), untied
    for tied in (
        "argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live",
        "argMax(tombstoned_at IS NULL, {link_rows.TIE_TO_LIVE}) AS live",
        "argMax(memory_id, {TIE_TO_TOMBSTONE} AS stamp), argMax(tombstoned_at IS NOT NULL, stamp)",
        "argMax(content, created_at) AS body",
        "ORDER BY namespace, evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY namespace, evidence_id",
        "ORDER BY {TIE_TO_LIVE} DESC, l.evidence_id LIMIT 1 BY evidence_id",
        "WHERE evidence_id = {id:UUID} ORDER BY {TIE_TO_TOMBSTONE} DESC LIMIT 1",
        "ORDER BY created_at, idx, evidence_id LIMIT 1 BY namespace, role, content_sha256",
        "SELECT 1 FROM loom.memory_evidence WHERE org = {org:String} LIMIT 1",
        "ORDER BY evidence_id LIMIT 10",
    ):
        assert _untied(tied) == [], tied
