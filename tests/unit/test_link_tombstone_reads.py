"""The reads of `loom.memory_belief_sources` and `loom.memory_evidence` that take a key's
newest row with no `FINAL` judge a link or a turn by that row's tombstone flag, a tie in
the second going to the tombstone (`link_rows.TIE_TO_TOMBSTONE`), or to the live row in a
read for which a tie read as deleted would do what cannot be undone, a link retirement's or
a label erasure's (`link_rows.TIE_TO_LIVE`).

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
from server.memory.store import apart_turns, reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run
from tests.unit.sql_strings import Literal, statements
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


# A read that takes `TIE_TO_LIVE` reads a tie as the live row until a merge keeps one.
RETIRED_LIVE = {**LIVE, "tied": True, "tied_live_last": True}


@needs_clickhouse
@pytest.mark.parametrize("case", CASES)
def test_a_retirement_reads_a_tie_as_live(case: str) -> None:
    """The links a retirement takes (`apart_turns._LIVE_LINKS`), in `link_rows.TIE_TO_LIVE`:
    a tie in the second reads as the live row before a merge, so a retirement takes the link
    again rather than skip it and leave a merge to serve it. Fails under `tied_live_last`
    while the read takes the flag by `created_at` alone, and under `tied` while it takes it
    in `TIE_TO_TOMBSTONE`."""
    rows = run(
        _links(case),
        apart_turns._LIVE_LINKS,
        {"org": "o", "ns": NS, "rows": [(KEY, MEMORY)]},
        settings={"max_threads": 1},
    )
    assert [row["eid"] for row in rows] == ([TURN] if RETIRED_LIVE[case] else [])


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
    """Search's source passages (`payload._source_passages`), the links read, which takes
    each link's latest row through `named_memories.latest_links_sql`, in the two terms of
    `TIE_TO_TOMBSTONE`: the same answer in every case as the turn reads give."""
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
    """`memory.ask`'s deep pass (`deep_evidence._links_sql`), through the same latest-row
    pick: a tie goes to the tombstone by the order itself, not by where a sort on
    `created_at` alone happens to leave two equal rows."""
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


# `argMax` with any combinator (`argMaxIf`, `argMaxOrNull`, ...) whose value is the bare
# nullable column, under a table qualifier or none.
_BARE = re.compile(r"\bargMax\w*\s*\(\s*(?:\w+\.)?tombstoned_at\s*,")
_LINK_TABLES = re.compile(r"\bloom\.memory_(?:belief_sources|evidence)\b")
_TOMBSTONE = re.compile(r"\btombstoned_at\b")
# One of the two orders of `link_rows`, as the f-string field that names it.
_TIE = re.compile(r"\{(?:\w+\.)?TIE_TO_(?:TOMBSTONE|LIVE)\}")
_TIE_DESC = re.compile(_TIE.pattern + r"\s+DESC", re.IGNORECASE)
# `TIE_TO_TOMBSTONE` spelled as the two terms it orders as, in a `LIMIT 1 BY`'s `ORDER BY`.
_TOMBSTONE_PAIR = (
    re.compile(r"(?:\w+\.)?created_at\s+DESC", re.IGNORECASE),
    re.compile(r"(?:\w+\.)?tombstoned_at\s+IS\s+NOT\s+NULL\s+DESC", re.IGNORECASE),
)
_TIE_ALIAS = re.compile(_TIE.pattern + r"\s+AS\s+(\w+)", re.IGNORECASE)
_AS = re.compile(r"\s+AS\s+(\w+)$", re.IGNORECASE)
# `argMax` with any combinator.
_FLAG_AGG = re.compile(r"\bargMax\w*\s*\(")
# An aggregate or window function other than `argMax`, with any combinator: over a key's
# rows it judges the tombstone by every row, or by whichever it meets first or last.
_OTHER_AGG = re.compile(
    r"\b(?:min|max|any|anyLast|anyHeavy|argMin|first_value|last_value|nth_value|count|sum"
    r"|avg|groupArray|groupUniqArray|groupConcat|uniq\w*|singleValueOrNull|lagInFrame"
    r"|leadInFrame)(?:If|Distinct|OrNull|OrDefault|Array|State|Merge)*\s*\(",
    re.IGNORECASE,
)
_SELECT_LIST = re.compile(r"\bSELECT\b(?P<list>.*?)\bFROM\b", re.IGNORECASE | re.DOTALL)
_ROW_PICK = re.compile(r"\bLIMIT\s+1\b(?:\s+BY\s+(?P<by>[\w.]+(?:\s*,\s*[\w.]+)*))?", re.IGNORECASE)
_ORDER_BY = re.compile(r"ORDER\s+BY\b", re.IGNORECASE)
_SUBQUERY = re.compile(r"\(\s*SELECT\b", re.IGNORECASE)
_FROM_SUBQUERY = re.compile(r"\bFROM\s*\(\s*SELECT\b", re.IGNORECASE)
_UNION = re.compile(r"\bUNION\b", re.IGNORECASE)
# The clauses of a query: a filter runs from `WHERE` or `PREWHERE` to the next one.
_CLAUSE = re.compile(
    r"\b(?:PREWHERE|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|SETTINGS|WINDOW|UNION)\b",
    re.IGNORECASE,
)
# Session search's dedup keeps one row of each text, its tombstones filtered first: the
# functions that hold it (`path:function`), whose `LIMIT 1 BY` keys end in `_DEDUP_KEY`.
_DEDUP_KEY = "content_sha256"
_DEDUP_READS = frozenset(
    {
        "server/knowledge/store/session_lexical.py:_evidence_turns",
        "server/knowledge/store/session_lexical.py:evidence_page",
        "server/knowledge/store/session_lexical.py:rank_evidence",
    }
)
_LINK_ROWS = "server/memory/domain/link_rows.py"
# The reads for which a tie read as deleted would do what cannot be undone, the only ones
# that may take `TIE_TO_LIVE` (`path:function`, or `path:name` for a module-level statement
# or class): a retirement would leave a link unretired that a merge then serves, and a
# label erasure would delete a turn a live link still names.
_IRREVERSIBLE_READS = frozenset(
    {
        "server/erasure/store/steps_labels.py:_reached_turns",
        "server/memory/store/apart_turns.py:_LIVE_LINKS",
    }
)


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


def _query_span(text: str, at: int) -> tuple[int, int]:
    """Where the query that holds `at` starts and ends: the parenthesised `SELECT` around
    it, past any function's parentheses, or the whole text, cut to the arm of a `UNION`
    that holds `at`."""
    start, depth = 0, 0
    for i in range(at - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(text[i], 0)
        if depth < 0:
            if _SUBQUERY.match(text, i):
                start = i + 1
                break
            depth = 0
    end, depth = len(text), 0
    for i in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth < 0:
            end = i
            break
    arm = start
    for union in _top_level(text[start:end], _UNION):
        if start + union.start() >= at:
            return arm, start + union.start()
        arm = start + union.end()
    return arm, end


def _query_at(text: str, at: int) -> str:
    """The text of the query that holds `at` (`_query_span`)."""
    start, end = _query_span(text, at)
    return text[start:end]


def _top_level(query: str, pattern: re.Pattern[str]) -> list[re.Match[str]]:
    """The matches of `pattern` that start outside every parenthesis of `query`."""
    found, depth = [], 0
    for i, char in enumerate(query):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0 and (match := pattern.match(query, i)):
            found.append(match)
    return found


def _blank_subqueries(query: str) -> str:
    """`query` with the inside of each parenthesised `SELECT` blanked."""
    out, opened = list(query), []
    for i, char in enumerate(query):
        if char == "(":
            opened.append(i)
        elif char == ")" and opened:
            start = opened.pop()
            if _SUBQUERY.match(query, start):
                out[start + 1 : i] = " " * (i - start - 1)
    return "".join(out)


def _source(query: str) -> str | None:
    """The subquery `query` reads `FROM`, or None when it reads a table."""
    for found in _top_level(query, _FROM_SUBQUERY):
        open_at = query.index("(", found.start())
        return _query_at(query, open_at + 1)
    return None


def _picks(query: str) -> bool:
    """Whether `query` itself, its subqueries left out, takes a row of each key or
    aggregates one."""
    own = _blank_subqueries(query)
    return bool(_ROW_PICK.search(own) or _FLAG_AGG.search(own))


def _filters(query: str) -> str:
    """The `WHERE` and `PREWHERE` conditions that run before `query` picks: its own, the
    subqueries inside them left out, and those of the subquery it reads `FROM` when that
    one picks no row itself."""
    blanked = _blank_subqueries(query)
    filters, opened = [], None
    for clause in _top_level(blanked, _CLAUSE):
        if opened is not None:
            filters.append(blanked[opened : clause.start()])
        opened = clause.end() if clause.group(0).upper().endswith("WHERE") else None
    if opened is not None:
        filters.append(blanked[opened:])
    source = _source(query)
    if source is not None and not _picks(source):
        filters.append(_filters(source))
    return " ".join(filters)


def _select_list(query: str) -> str:
    """What `query` itself selects, its subqueries left out; '' when it selects nothing."""
    found = _top_level(_blank_subqueries(query), _SELECT_LIST)
    return found[0].group("list") if found else ""


def _bare_name(term: str) -> str:
    return term.rsplit(".", 1)[-1]


def _in_a_tie_order(terms: list[str]) -> bool:
    """Whether `terms` order as one of `link_rows`' two orders, descending: one of them as
    its field, or `TIE_TO_TOMBSTONE`'s two terms in its order."""
    if len(terms) == 1:
        return bool(_TIE_DESC.fullmatch(terms[0]))
    return len(terms) == 2 and all(
        term.fullmatch(found) for term, found in zip(_TOMBSTONE_PAIR, terms, strict=True)
    )


def _untied(text: str, *, dedup: bool = False) -> list[str]:
    """What in `text` takes a link's or turn's newest row other than in one of `link_rows`'
    two orders with the tombstone tested after the pick:

    - an `argMax`, with any combinator, of the tombstone flag by anything but
      `{TIE_TO_TOMBSTONE}`, `{TIE_TO_LIVE}` or an alias of one; one with the `If` combinator
      whose condition tests the tombstone; any whose query filters the tombstone
      (`_filters`);
    - any other aggregate with an argument that names the tombstone (`_OTHER_AGG`);
    - a `LIMIT 1` or `LIMIT 1 BY` whose `ORDER BY` holds anything but its keys and one of
      the two, descending (`TIE_TO_TOMBSTONE` as its field or its two terms,
      `created_at DESC, tombstoned_at IS NOT NULL DESC`), or whose query filters the
      tombstone; with `dedup`, one whose keys end in `_DEDUP_KEY` is left out.

    A query is the `SELECT` that holds the call or the pick, past a function's parentheses,
    and only the arm of a `UNION` that holds it. An unordered `LIMIT 1` with no keys tests
    that a row exists and picks none by age, so it may not select the tombstone; over a
    subquery that picks, its own filter and what it selects come after that pick."""
    aliases = {m.group(1) for m in _TIE_ALIAS.finditer(text)}
    found = []
    for call in _OTHER_AGG.finditer(text):
        args = _args(text, call.end() - 1)
        if any(_TOMBSTONE.search(arg) for arg in args):
            found.append(f"{call.group(0)}{', '.join(args)}) reads no newest row")
    for call in _FLAG_AGG.finditer(text):
        args = _args(text, call.end() - 1)
        shown = f"{call.group(0)}{', '.join(args)})"
        conditioned = "If" in call.group(0)[len("argMax") :]
        if conditioned and any(_TOMBSTONE.search(a) for a in args[2:]):
            found.append(f"{shown} filters the tombstone first")
        if _TOMBSTONE.search(_filters(_query_at(text, call.start()))):
            found.append(f"{shown} after a filter on the tombstone")
        if len(args) < 2 or not _TOMBSTONE.search(args[0]):
            continue
        by = _AS.sub("", args[1])
        if not (_TIE.fullmatch(by) or by in aliases):
            found.append(f"{call.group(0)}{args[0]}, {args[1]})")
    for pick in _ROW_PICK.finditer(text):
        keys = [k.strip() for k in (pick.group("by") or "").split(",") if k.strip()]
        if dedup and _dedups(pick.group(0)):
            continue
        start, end = _query_span(text, pick.start())
        query = text[start:end]
        order = _order_before(query, pick.start() - start)
        exists = order is None and not keys
        source = _source(query)
        over_a_pick = exists and source is not None and _picks(source)
        if not over_a_pick and _TOMBSTONE.search(_filters(query)):
            found.append(f"{pick.group(0)} after a filter on the tombstone")
        if exists:
            if not over_a_pick and _TOMBSTONE.search(_select_list(query)):
                found.append(f"{pick.group(0)} selects the tombstone of the row it meets first")
            continue
        rest = [term for term in order or [] if _bare_name(term) not in map(_bare_name, keys)]
        if not _in_a_tie_order(rest):
            found.append(f"ORDER BY {', '.join(order or [])} {pick.group(0)}")
    return found


def _dedups(text: str) -> bool:
    """Whether `text` keeps one row of each text: a `LIMIT 1 BY` whose keys end in
    `_DEDUP_KEY`."""
    return any(
        _bare_name(pick.group("by").split(",")[-1].strip()) == _DEDUP_KEY
        for pick in _ROW_PICK.finditer(text)
        if pick.group("by")
    )


def _server_modules(naming: re.Pattern[str]) -> list[tuple[str, str]]:
    """(path under the root, source) of each module under server/ whose source matches
    `naming`, the only modules a lint for it needs to parse."""
    sources = (
        (path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "server").rglob("*.py"))
    )
    return [(path, source) for path, source in sources if naming.search(source)]


def _bare_in(source: str, where: str) -> list[str]:
    """`where:line` of each statement of `source`, a chain of `+` read whole, that
    aggregates the bare column."""
    return [
        f"{where}:{statement.line}"
        for statement in statements(ast.parse(source))
        if _BARE.search(statement.text)
    ]


def _link_statements_in(source: str, where: str) -> list[tuple[str, str, str]]:
    """(where:line, where:function, text on one line) of each statement of `source`, a
    chain of `+` read whole, of each function in which any statement names the link or
    turn table, and of each statement outside a function that names one."""
    scopes: dict[int, list[Literal]] = {}
    for statement in statements(ast.parse(source)):
        if statement.scope is not None or _LINK_TABLES.search(statement.text):
            scopes.setdefault(id(statement.scope or statement), []).append(statement)
    return [
        (
            f"{where}:{statement.line}",
            f"{where}:{statement.function}",
            " ".join(statement.text.split()),
        )
        for scope in scopes.values()
        if any(_LINK_TABLES.search(statement.text) for statement in scope)
        for statement in scope
    ]


def _link_statements() -> list[tuple[str, str, str]]:
    """`_link_statements_in` of every module under server/."""
    return [
        found
        for path, source in _server_modules(_LINK_TABLES)
        for found in _link_statements_in(source, path)
    ]


def _holders_of(name: str, source: str, where: str) -> list[str]:
    """`where:holder` of each use of `name` in `source`, under its own name, as a module's
    attribute or under a name an import gives it, and of each import that renames it, which
    another module can import under the new name. The holder is the innermost function,
    else the class or the name a module-level statement assigns or imports (its line for
    any other)."""
    tree = ast.parse(source)
    names = {name} | {
        node.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.alias) and node.name == name and node.asname
    }

    def label(top: ast.stmt) -> str:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return top.name
        if isinstance(top, ast.Assign):
            return ", ".join(ast.unparse(target) for target in top.targets)
        if isinstance(top, ast.AnnAssign):
            return ast.unparse(top.target)
        if isinstance(top, (ast.Import, ast.ImportFrom)):
            return ", ".join(alias.asname or alias.name for alias in top.names)
        return str(top.lineno)

    found: set[str] = set()

    def visit(node: ast.AST, held_by: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            held_by = node.name
        if (
            (isinstance(node, ast.Name) and node.id in names)
            or (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.alias) and node.name == name and node.asname)
        ):
            found.add(f"{where}:{held_by}")
        for child in ast.iter_child_nodes(node):
            visit(child, held_by)

    for top in tree.body:
        visit(top, label(top))
    return sorted(found)


def test_no_statement_takes_the_newest_tombstone_for_the_newest_row() -> None:
    """No statement under server/ aggregates `tombstoned_at` itself with `argMax`, under any
    combinator: it takes the flag (`tombstoned_at IS NULL` or `IS NOT NULL`), whose value is
    never NULL. Fails on a statement that names the bare column."""
    found = [
        where for path, source in _server_modules(_TOMBSTONE) for where in _bare_in(source, path)
    ]
    assert found == []


def test_a_link_or_turn_read_takes_a_newest_row_in_one_of_the_two_orders() -> None:
    """Every statement of a function that names the link or turn table, and every statement
    outside a function that names one, takes a key's newest row in one of `link_rows`' two
    orders and tests the tombstone after the pick, so the order breaks a tie in the second,
    not the row read first (`_untied`). Session search's dedup in the functions that hold
    it (`_DEDUP_READS`), whose keys end in `content_sha256`, is left out. Fails on any other
    order, `created_at` alone included, on a tombstone filtered before the pick, on another
    aggregate of the tombstone, and on an entry of that list whose function holds no
    dedup."""
    read = _link_statements()
    found = [
        f"{where} {piece}"
        for where, holder, text in read
        for piece in _untied(text, dedup=holder in _DEDUP_READS)
    ]
    assert found == []
    assert _DEDUP_READS <= {holder for _where, holder, text in read if _dedups(text)}


def test_only_an_irreversible_read_breaks_a_tie_toward_the_live_row() -> None:
    """`TIE_TO_LIVE` is for a read for which a tie read as deleted would do what cannot be
    undone (`_IRREVERSIBLE_READS`): a retirement's, and a label erasure's read of the links
    that keep a turn. A read that serves what it finds, or writes from it, takes
    `TIE_TO_TOMBSTONE`. Fails on a use of `TIE_TO_LIVE` anywhere else, and on an entry of
    the list that names no use."""
    held = [
        holder
        for path, source in _server_modules(re.compile(r"\bTIE_TO_LIVE\b"))
        if path != _LINK_ROWS
        for holder in _holders_of("TIE_TO_LIVE", source, path)
    ]
    assert [holder for holder in held if holder not in _IRREVERSIBLE_READS] == []
    assert _IRREVERSIBLE_READS <= set(held)
    planted = (
        "from server.memory.domain import link_rows\n"
        "from server.memory.domain.link_rows import TIE_TO_LIVE\n"
        "from server.memory.domain.link_rows import TIE_TO_LIVE as LIVE_FIRST\n"
        '_LIVE = f"argMax(tombstoned_at IS NULL, {TIE_TO_LIVE}) AS live"\n'
        "class Q:\n"
        '    SQL = f"argMax(tombstoned_at IS NULL, {TIE_TO_LIVE}) AS live"\n'
        "    def sql(self):\n"
        '        return f"ORDER BY k, {link_rows.TIE_TO_LIVE} DESC LIMIT 1 BY k"\n'
        "def read(table):\n"
        '    return f"SELECT * FROM {table} ORDER BY k, {LIVE_FIRST} DESC LIMIT 1 BY k"\n'
    )
    assert _holders_of("TIE_TO_LIVE", planted, "m.py") == [
        "m.py:LIVE_FIRST",
        "m.py:Q",
        "m.py:_LIVE",
        "m.py:read",
        "m.py:sql",
    ]


def test_the_tie_lint_reads_a_statement_joined_with_plus_whole() -> None:
    """A chain of `+` reads as one statement, its other operands as fields, in a function
    and at module level; a function's statements are read when any names a table, and a
    module-level statement when it does."""
    planted = (
        "def read(scope, params):\n"
        "    return (\n"
        '        "SELECT evidence_id, content FROM loom.memory_evidence"\n'
        '        " WHERE org = {o:String} AND tombstoned_at IS NULL"\n'
        "        + scope_and(scope, params)\n"
        '        + f" ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id"\n'
        "    )\n"
        "def newest():\n"
        '    return "SELECT content FROM loom.memory_evidence ORDER BY created_at DESC"'
        ' + " LIMIT 1"\n'
        "def other():\n"
        '    return "SELECT * FROM t ORDER BY created_at DESC LIMIT 1 BY k"\n'
        '_PICK = "SELECT * FROM t ORDER BY created_at DESC LIMIT 1 BY k"\n'
        "_SQL = (\n"
        '    "SELECT evidence_id FROM loom.memory_evidence WHERE org = {o:String}"\n'
        "    + _SCOPE\n"
        '    + " ORDER BY evidence_id, created_at DESC LIMIT 1 BY evidence_id"\n'
        ")\n"
        '_LINKS = "SELECT memory_id FROM loom.memory_belief_sources"'
        ' " ORDER BY k, created_at DESC LIMIT 1 BY k"\n'
    )
    read = _link_statements_in(planted, "m.py")
    found = [f"{w} {p}" for w, _holder, text in read for p in _untied(text)]
    assert found == [
        "m.py:3 LIMIT 1 BY evidence_id after a filter on the tombstone",
        "m.py:9 ORDER BY created_at DESC LIMIT 1",
        "m.py:14 ORDER BY evidence_id, created_at DESC LIMIT 1 BY evidence_id",
        "m.py:18 ORDER BY k, created_at DESC LIMIT 1 BY k",
    ]
    assert {holder for _w, holder, _text in read} == {"m.py:read", "m.py:newest", "m.py:"}
    bare = '_SQL = "SELECT argMax(" + "tombstoned_at, created_at) AS t FROM loom.memory_evidence"\n'
    assert _bare_in(bare, "m.py") == ["m.py:1"]


def test_the_lints_read_each_form() -> None:
    assert _BARE.search("argMax(tombstoned_at, created_at) AS t")
    assert _BARE.search("argMaxIf( tombstoned_at , version, x)")
    assert _BARE.search("argMax(l.tombstoned_at, l.created_at)")
    assert _BARE.search("argMax (tombstoned_at, created_at)")
    assert _BARE.search("argMaxOrNull(tombstoned_at, created_at)")
    assert _BARE.search("argMaxIfOrNull (l.tombstoned_at, created_at, x)")
    assert not _BARE.search("argMax(tombstoned_at IS NOT NULL, created_at)")
    assert not _BARE.search("argMax(tuple(tombstoned_at), version).1")
    for untied in (
        "argMax(tombstoned_at IS NULL, created_at) AS live",
        "argMax(l.tombstoned_at IS NOT NULL, l.created_at)",
        "argMax(isNull(tombstoned_at), created_at)",
        "argMax(tombstoned_at IS NULL, toUInt64(created_at) * 2 + (tombstoned_at IS NOT NULL))",
        "argMax(tombstoned_at IS NULL, {order})",
        "argMax(memory_id, created_at AS stamp), argMax(tombstoned_at IS NULL, stamp)",
        "argMaxIf(content, {TIE_TO_TOMBSTONE}, tombstoned_at IS NULL) AS body",
        "argMax (tombstoned_at IS NULL, created_at) AS live",
        "argMaxOrNull(tombstoned_at IS NULL, created_at) AS live",
        "argMaxOrNull(tombstoned_at, created_at)",
        "argMaxOrNullIf(content, {TIE_TO_TOMBSTONE}, tombstoned_at IS NULL) AS body",
        "SELECT evidence_id, argMaxOrNull(content, {TIE_TO_TOMBSTONE}) AS body FROM t"
        " WHERE tombstoned_at IS NULL GROUP BY evidence_id",
        "SELECT evidence_id, max (tombstoned_at) AS gone FROM t GROUP BY evidence_id",
        "SELECT evidence_id FROM t GROUP BY evidence_id HAVING countIf (tombstoned_at IS NULL)",
        "ORDER BY evidence_id, created_at DESC LIMIT 1 BY evidence_id",
        "ORDER BY created_at DESC, evidence_id LIMIT 1 BY evidence_id",
        "ORDER BY k, l.created_at DESC LIMIT 1 BY k",
        "order by evidence_id, created_at desc limit 1 by evidence_id",
        "ORDER BY evidence_id, {TIE_TO_TOMBSTONE} ASC LIMIT 1 BY evidence_id",
        "ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC, observed_at LIMIT 1 BY evidence_id",
        "ORDER BY k, created_at DESC, tombstoned_at IS NULL DESC LIMIT 1 BY k",
        "ORDER BY k, tombstoned_at IS NOT NULL DESC, created_at DESC LIMIT 1 BY k",
        "ORDER BY k, created_at DESC, tombstoned_at IS NOT NULL LIMIT 1 BY k",
        "SELECT * FROM (SELECT evidence_id ORDER BY created_at DESC) LIMIT 1 BY evidence_id",
        "WHERE evidence_id = {id:UUID} ORDER BY created_at DESC LIMIT 1",
        "SELECT evidence_id FROM t WHERE tombstoned_at IS NULL"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id",
        "SELECT evidence_id FROM t PREWHERE isNull(tombstoned_at) WHERE org = 'o'"
        " ORDER BY {TIE_TO_TOMBSTONE} DESC LIMIT 1",
        "SELECT 1 FROM t WHERE evidence_id = {id:UUID} AND tombstoned_at IS NULL LIMIT 1",
        "SELECT * FROM (SELECT evidence_id, tombstoned_at FROM t WHERE tombstoned_at IS NULL)"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id",
        "SELECT * FROM (SELECT * FROM (SELECT evidence_id FROM t PREWHERE tombstoned_at IS NULL))"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id",
        "SELECT 1 FROM (SELECT evidence_id FROM t WHERE tombstoned_at IS NULL) LIMIT 1",
        "SELECT evidence_id, argMax(content, {TIE_TO_TOMBSTONE}) AS body FROM t"
        " WHERE tombstoned_at IS NULL GROUP BY evidence_id",
        "SELECT evidence_id, argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live FROM t"
        " PREWHERE isNull(tombstoned_at) GROUP BY evidence_id HAVING live",
        "SELECT evidence_id, toString(argMax(content, {TIE_TO_TOMBSTONE})) AS body FROM t"
        " WHERE tombstoned_at IS NULL GROUP BY evidence_id",
        "SELECT * FROM (SELECT evidence_id, tombstoned_at FROM t WHERE tombstoned_at IS NULL"
        " AND org IN (SELECT org FROM u LIMIT 1))"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id",
        "SELECT evidence_id FROM (SELECT evidence_id FROM t"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id)"
        " UNION ALL SELECT evidence_id FROM loom.memory_evidence WHERE tombstoned_at IS NULL"
        " LIMIT 1",
        "SELECT evidence_id, max(tombstoned_at) AS gone FROM t GROUP BY evidence_id",
        "SELECT anyLast(tombstoned_at) FROM loom.memory_evidence",
        "SELECT argMin(tombstoned_at IS NULL, created_at) FROM t",
        "SELECT evidence_id FROM t GROUP BY evidence_id HAVING max(tombstoned_at IS NULL)",
        "SELECT evidence_id FROM t GROUP BY evidence_id HAVING countIf(tombstoned_at IS NULL) > 0",
        "SELECT evidence_id, MAX(l.tombstoned_at IS NOT NULL) FROM t AS l GROUP BY evidence_id",
        "SELECT tombstoned_at FROM loom.memory_evidence WHERE evidence_id = {id:UUID} LIMIT 1",
        "SELECT content, isNull(l.tombstoned_at) AS live FROM t AS l WHERE org = 'o' LIMIT 1",
        "ORDER BY created_at DESC LIMIT 1 BY evidence_id, content_sha256",
    ):
        assert _untied(untied), untied
    for tied in (
        "argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live",
        "argMax(tombstoned_at IS NULL, {link_rows.TIE_TO_LIVE}) AS live",
        "argMax (tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live",
        "argMaxOrNull(tombstoned_at IS NULL, {TIE_TO_LIVE}) AS live",
        "argMax(memory_id, {TIE_TO_TOMBSTONE} as stamp), argMax(tombstoned_at IS NOT NULL, stamp)",
        "argMax(content, created_at) AS body",
        "argMaxIf(content, {TIE_TO_TOMBSTONE}, role = 'user') AS body",
        "ORDER BY namespace, evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY namespace, evidence_id",
        "order by evidence_id, {TIE_TO_TOMBSTONE} desc limit 1 by evidence_id",
        "ORDER BY org, namespace, memory_key, evidence_id, created_at DESC,"
        " tombstoned_at IS NOT NULL DESC LIMIT 1 BY org, namespace, memory_key, evidence_id",
        "ORDER BY {TIE_TO_LIVE} DESC, l.evidence_id LIMIT 1 BY evidence_id",
        "WHERE evidence_id = {id:UUID} ORDER BY {TIE_TO_TOMBSTONE} DESC LIMIT 1",
        "SELECT * FROM (SELECT evidence_id, tombstoned_at FROM t WHERE org = 'o'"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id)"
        " WHERE tombstoned_at IS NULL",
        "SELECT evidence_id FROM t WHERE (evidence_id) IN (SELECT evidence_id FROM u"
        " WHERE tombstoned_at IS NULL) ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC"
        " LIMIT 1 BY evidence_id",
        "SELECT 1 FROM loom.memory_evidence WHERE org = {org:String} LIMIT 1",
        "ORDER BY evidence_id LIMIT 10",
        "SELECT 1 FROM (SELECT evidence_id, tombstoned_at FROM t"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id)"
        " WHERE tombstoned_at IS NULL LIMIT 1",
        "SELECT 1 FROM (SELECT evidence_id, argMax(tuple(tombstoned_at), {TIE_TO_TOMBSTONE}).1"
        " AS tombstoned_at FROM t GROUP BY evidence_id) WHERE tombstoned_at IS NULL LIMIT 1",
        "SELECT evidence_id, argMax(content, {TIE_TO_TOMBSTONE}) AS body,"
        " argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live FROM t"
        " WHERE org = 'o' AND evidence_id IN (SELECT evidence_id FROM u"
        " WHERE tombstoned_at IS NULL) GROUP BY evidence_id HAVING live",
        "SELECT evidence_id, max(created_at) AS at, count() AS n FROM t GROUP BY evidence_id",
        "SELECT tombstoned_at FROM (SELECT evidence_id, tombstoned_at FROM t"
        " ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC LIMIT 1 BY evidence_id)"
        " WHERE evidence_id = {id:UUID} LIMIT 1",
    ):
        assert _untied(tied) == [], tied
    dedup = (
        "WHERE tombstoned_at IS NULL ORDER BY created_at, idx, evidence_id"
        " LIMIT 1 BY namespace, role, content_sha256"
    )
    assert _dedups(dedup)
    assert not _dedups("ORDER BY content_sha256 LIMIT 1 BY content_sha256, evidence_id")
    assert _untied(dedup, dedup=True) == []
    assert _untied(dedup) == [
        "LIMIT 1 BY namespace, role, content_sha256 after a filter on the tombstone",
        "ORDER BY created_at, idx, evidence_id LIMIT 1 BY namespace, role, content_sha256",
    ]
