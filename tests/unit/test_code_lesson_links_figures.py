"""A symbol's lessons (`code_plane_reads._lesson_links`, for `code.symbol` and
`code.edit_context`) and a code answer's path hints (`path_lessons.paths_with_matched_links`,
for `code.read` and `code.grep`'s matches) read the links of a file to code by its path. The
link table sorts by code path, then by symbol, before memory namespace, so each of those
statements reads the links of every memory namespace linked to the file, those of
namespaces the caller cannot read among them, and filters by namespace after. So they count
in none of the request's figures (`ch.uncounted_in_request`), in any org. The links they
answer are those of the names the lesson read may serve a row under, and the reads of those
links' memories after them stay counted.

A defect these fail on: a links read counted in the request's work, so that two requests
that differ only in another namespace's links to the file report different `Server-Timing`
or ledger columns, for a symbol's lessons, and for a code answer's path hints both where the
file's rows are read after them and where the read's bound runs out before that; and a
links read that names a namespace the lesson read may not serve. A code.search passes no
source spans, so its lessons read no path hint."""

from __future__ import annotations

import dataclasses
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_grep import CodeGrepInput
from server.code.api.models_read import CodeReadInput
from server.code.api.models_search import CodeSearchInput
from server.code.app import result_lessons
from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.memory.app import code_plane_reads, path_lessons
from server.memory.app.code_link_reads import inputs_now
from server.memory.store import code_links
from server.memory.store.code_links import LINK_COLS
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.clock_fake import ManualClock
from tests.unit.test_memory_code_plane_reads import _excerpt, _link

ORG, PATH, TRUNK, HOME = "o", "src/a.py", "code-a", "agent-a"
# The caller's lesson namespaces: its memory home and the repository's trunk.
MINE = (HOME, TRUNK)
# A namespace the caller reads none of, whose memories link to code in the file.
ELSEWHERE = "billing"
REV = "c" * 40

POSSIBLE = pytest.mark.parametrize(
    "possible", [True, False], ids=["org may hold labels", "org holds none"]
)


@pytest.fixture(autouse=True)
def plain_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each namespace's scope is its plain filter: no shadow holds a label set it reads."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(LabelScope(targets=targets or ()), org=org)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


def _note(rows: int, row_bytes: int = 1024) -> None:
    """Fold one statement's summary into the request, as the client does."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": row_bytes * rows, "elapsed_ns": 1_000_000}
    )


Figures = tuple[Any, str, dict[str, str], tuple[int, int, int]]


def _figures(answer: Any, work: request_work.RequestWork) -> Figures:
    """The answer, `Server-Timing` and the ledger row's work columns of the request `work`
    is the bag of, each by its own builder, and the statements, rows and bytes it counted."""
    timing = server_timing_header(1, narrowed=False)
    counted = (work.ch_statements, work.ch_read_rows, work.ch_read_bytes)
    return answer, timing, request_work_columns(work), counted


class _SymbolLinks:
    """The link table of a repository whose links to `PATH` are `links`: a statement of
    `code_links.for_paths` answers the links of the memory namespaces it names on the column
    it reads by, and notes on the request what it read. The table sorts by code path before
    memory namespace, so each statement reads every link to the file, 1 kB a link, whatever
    namespace the link's memory is in. Records the namespaces each statement named."""

    def __init__(self, links: list[dict[str, Any]]) -> None:
        self.links = links
        self.asked: list[tuple[str, ...]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.memory_code_links" in sql, sql
        self.asked.append(tuple(params["namespace"]))
        _note(len(self.links))
        at = {
            "path": lambda a: a["path"] in params["path"],
            "former_paths": lambda a: any(f["path"] in params["former_paths"] for f in a["former"]),
            "anchored_path": lambda a: a["anchored_path"] in params["anchored_path"],
        }
        (column,) = at.keys() & params.keys()
        return [
            dict(a) for a in self.links if a["namespace"] in params["namespace"] and at[column](a)
        ]


class _Counted:
    """Any other statement: it answers no row and notes one read, counted."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        _note(1)
        return []


def _elsewhere(n: int) -> list[dict[str, Any]]:
    """`n` links of `ELSEWHERE`'s memories to code in the file, each its own symbol."""
    return [
        _link(f"e{i}", qn=f"src.a::Other{i}::run") | {"namespace": ELSEWHERE, "anchored_path": PATH}
        for i in range(n)
    ]


async def _symbol_lessons(
    others: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> tuple[Figures, _SymbolLinks]:
    """A symbol's lessons, read in a request over a repository whose file holds the link of
    one of the caller's memories and `others`. The heads read of the links found and the
    read of their rows each note a row a memory, and the event refs read of the rows served
    a row, counted."""
    from server.code.app import memory_links
    from server.code.domain.anchor import Definition
    from server.memory.store import code_plane_reads as store

    mine = _link("m1") | {"anchored_path": PATH}
    table = _SymbolLinks([mine, *others])

    async def head(org: str, cns: str) -> str:
        return "head"

    async def parsed(org: str, cns: str, commit: str, p: str, *, named: str = "") -> Any:
        here = Definition(PATH, mine["qualified_name"], "read", body_hash="h1")
        return memory_links.FileAt([], [here])

    async def mirror_here(org: str, cns: str, commit: str) -> bool:
        return True

    async def current(org: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        assert {a["namespace"] for a in rows} <= set(MINE), rows
        _note(len(rows))
        return rows

    async def served(org: str, nss: Any, memories: Any, *, limit: int, changed: Any) -> Any:
        _note(len(memories))
        ids = {m[-1] for m in memories}
        return [e for e in [_excerpt("m1", "notes/reader")] if e["mid"] in ids]

    async def for_memories(org: str, ids: Any) -> list[dict[str, Any]]:
        return [mine] if "m1" in ids else []

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Counted())
    monkeypatch.setattr(code_links, "_default_client", lambda: table)
    monkeypatch.setattr(code_links, "for_memories", for_memories)
    monkeypatch.setattr(memory_links, "indexed_head", head)
    monkeypatch.setattr(memory_links, "parsed", parsed)
    monkeypatch.setattr(memory_links, "mirror_here", mirror_here)
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, n: TRUNK)
    monkeypatch.setattr(store, "served_excerpts", served)
    monkeypatch.setattr("server.memory.app.code_link_reads.current_links", current)
    with _request() as work:
        answer = await code_plane_reads.lessons_for_symbol(
            ORG, TRUNK, qualified_name=mine["qualified_name"], paths=[PATH], namespaces=list(MINE)
        )
        return _figures(answer, work), table


@POSSIBLE
async def test_another_namespaces_links_leave_a_symbols_lesson_figures_as_they_are(
    possible: bool, org_labels: Callable[[bool], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two worlds that differ only in another namespace's links to the symbol's file: the
    lessons, `Server-Timing` and the ledger row's columns are the same. The three link
    statements name the caller's namespaces alone and count in no figure; the heads read
    and the rows read after them are counted, in any org."""
    org_labels(possible)
    alone, read_alone = await _symbol_lessons([], monkeypatch)
    beside, read_beside = await _symbol_lessons(_elsewhere(3), monkeypatch)
    assert [lesson["memory_key"] for lesson in alone[0]] == ["notes/reader"]
    # the path, its earlier paths and the path a link was made at
    assert read_alone.asked == read_beside.asked == [MINE] * 3
    assert alone == beside
    _, _, columns, counted = alone
    assert counted == (3, 3, 3072)
    if not possible:
        assert columns["out_ch_statements"] == "3" and columns["out_ch_read_rows"] == "3"


def _hint_link(namespace: str, mid: str, name: str) -> dict[str, Any]:
    """A located link of `namespace`'s memory `mid` to `name` in the file at `REV`."""
    head = _head()
    return LINK_COLS | {
        "code_namespace": TRUNK,
        "path": PATH,
        "qualified_name": name,
        "namespace": namespace,
        "mid": mid,
        "inputs_hash": inputs_now(ORG, head | {"namespace": namespace}),
        "checked_commit": REV,
        "start_line": 3,
        "end_line": 9,
        "state": "fresh",
        "complete": 1,
        "changed_at": datetime(2026, 9, 11, 12),
        "checked_at": datetime(2026, 9, 11, 12),
    }


def _head() -> dict[str, Any]:
    """The head of a linked memory as `code_links.path_hint_heads` reads it."""
    return {
        "user_id": "-",
        "sha": "b" * 64,
        "tags": [],
        "files": [],
        "confirmed_at": None,
        "verified_by": "",
        "verified_at": None,
        "verified_sha256": "",
    }


class _HintStore:
    """The link table and the memory heads behind a code answer's path hints. A statement of
    `code_links.path_hint_links` answers the links of the memory namespaces it names and
    notes on the request what it read: every link to the file, 1 kB a link, whatever
    namespace the link's memory is in. A statement of `path_hint_heads` answers and notes a
    head for each candidate, and then moves `clock` by `spent`. Records the namespaces each
    links statement named."""

    def __init__(self, links: list[dict[str, Any]], clock: ManualClock, spent: float) -> None:
        self.links, self.clock, self.spent = links, clock, spent
        self.asked: list[tuple[str, ...]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_code_links" in sql:
            self.asked.append(tuple(params["nss"]))
            at = [a for a in self.links if (a["path"], a["checked_commit"]) in params["revisions"]]
            _note(len(at))
            return [dict(a) for a in at if a["namespace"] in params["nss"]]
        assert "FROM loom.memory FINAL" in sql, sql
        _note(len(params["candidates"]))
        self.clock.advance(self.spent)
        return [_head() | {"namespace": ns, "mid": mid} for ns, mid in params["candidates"]]


# Each code answer whose lessons read hints, with the matched symbols and the source spans
# its handler hands the read (`result_lessons.WithLessons`); code.search hands no spans.
OPS: dict[str, tuple[Any, Any]] = {
    "code.read": (
        CodeReadInput(org=ORG, namespace=TRUNK, path=PATH),
        path_lessons.SourceSpans({}, {PATH: {REV}}),
    ),
    "code.grep": (
        CodeGrepInput(org=ORG, namespace=TRUNK, pattern="load_rows"),
        path_lessons.SourceSpans({}, {PATH: {REV}}),
    ),
    "code.search": (CodeSearchInput(org=ORG, namespace=TRUNK, query="load_rows"), None),
}


async def _path_lessons(
    op: str, others: list[dict[str, Any]], runs_out: bool, monkeypatch: pytest.MonkeyPatch
) -> tuple[Figures, _HintStore, list[str]]:
    """A code answer's lessons for two files, `PATH` second and the only one with a matched
    symbol, read in a request over a repository where one of the caller's memories links to
    that symbol beside `others`. Each file's rows read notes one statement, counted. With
    `runs_out` the heads read takes the rest of the read's bound."""
    inp, source = OPS[op]
    clock = ManualClock()
    store = _HintStore(
        [_hint_link(HOME, "m1", "src.a::load_rows"), *others],
        clock,
        settings.code_enrich_timeout_s if runs_out else 0.0,
    )
    listed: list[str] = []

    async def lesson_namespaces(org: str, code_ns: str, extra: Any) -> list[str]:
        return list(MINE)

    async def listing(inp: Any, **_: Any) -> tuple[list[dict[str, Any]], bool]:
        listed.append(inp.path)
        _note(1)
        hit = {
            "memory_key": f"notes/{inp.path}",
            "memory_type": "semantic",
            "tags": [],
            "namespace": inp.namespace,
            "value": '"Read rows in order."',
            "code_state": "",
            "memory_id": f"{inp.namespace}/{inp.path}",
        }
        return ([hit] if inp.namespace == HOME else []), False

    monkeypatch.setattr(code_links, "_default_client", lambda: store)
    monkeypatch.setattr(code_plane_reads, "lesson_namespaces", lesson_namespaces)
    monkeypatch.setattr(
        "server.code.app.memory_links.trunk_namespace",
        lambda org, ns: ns if ns.startswith("code-") else "",
    )
    monkeypatch.setattr("server.identity.app.request_scope.request_narrowed", lambda: False)
    monkeypatch.setattr(path_lessons, "listing_rows", listing)
    monkeypatch.setattr(result_lessons, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(settings, "code_result_lessons_paths", 1)
    with _request() as work:
        found = await result_lessons.lessons_for(
            inp,
            ["b.py", PATH],
            clock.monotonic(),
            matched_symbols={PATH: {"load_rows"}},
            source=source,
        )
        return _figures(found, work), store, listed


def _elsewhere_hints(n: int) -> list[dict[str, Any]]:
    """`n` links of `ELSEWHERE`'s memories to code in the file, each its own symbol."""
    return [_hint_link(ELSEWHERE, f"e{i}", f"src.a::other{i}") for i in range(n)]


@POSSIBLE
@pytest.mark.parametrize("op", ["code.read", "code.grep"])
@pytest.mark.parametrize("runs_out", [False, True], ids=["rows read", "bound runs out"])
async def test_another_namespaces_links_leave_a_code_answers_hint_figures_as_they_are(
    op: str,
    runs_out: bool,
    possible: bool,
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds that differ only in another namespace's links to the file the hint reads:
    the lessons, `Server-Timing` and the ledger row's columns are the same, whether the
    file's rows are read after the hint or the bound runs out first. The links statement
    names the caller's namespaces alone and counts in no figure; the heads read of the
    links it found, and each file's rows read, are counted, in any org."""
    org_labels(possible)
    alone, hints_alone, listed = await _path_lessons(op, [], runs_out, monkeypatch)
    beside, hints_beside, _ = await _path_lessons(op, _elsewhere_hints(3), runs_out, monkeypatch)
    assert hints_alone.asked == hints_beside.asked == [MINE]
    assert alone == beside
    found, _, columns, counted = alone
    if runs_out:
        # the bound ran out after the hint: no file's rows are read
        assert (found.rows, listed) == ([], [])
        assert counted == (1, 1, 1024)
    else:
        # the file the hint found first, read for each of the caller's namespaces
        assert [row["memory_key"] for row in found.rows] == [f"notes/{PATH}"]
        assert listed == [PATH]
        assert counted == (2, 2, 2048)
    if not possible:
        assert columns["out_ch_statements"] == str(counted[0])


async def test_a_code_search_reads_no_path_hint(
    org_labels: Callable[[bool], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search hands its lessons read no source spans, so it orders its files by no
    hint and sends no links statement, whatever links the file holds."""
    org_labels(False)
    (found, _, _, counted), hints, listed = await _path_lessons(
        "code.search", _elsewhere_hints(3), False, monkeypatch
    )
    assert hints.asked == [] and listed == ["b.py"]
    assert counted == (1, 1, 1024)


class _Recording:
    """Records each statement and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []


def _links_of(namespace: str, n: int, prefix: str) -> str:
    """`n` located links of `namespace`'s memories to code in the file at `REV`, each its own
    symbol, made there."""
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, state, complete, checked_commit, anchored_path) "
        f"SELECT '{ORG}', '{TRUNK}', '{PATH}', concat('{prefix}', toString(number)), "
        f"'{namespace}', generateUUIDv4(), concat('k', toString(number)), 'fresh', 1, "
        f"'{REV}', '{PATH}' FROM numbers({n})"
    )


async def _statements(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The statements of a symbol's lessons links read and of a code answer's hint links
    read, for the caller's namespaces."""
    ch = _Recording()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    await code_links.for_paths(ORG, [TRUNK], [PATH], include_former=True, namespaces=list(MINE))
    await code_links.path_hint_links(
        ORG, list(MINE), TRUNK, [(PATH, REV)], until=time.monotonic() + 60
    )
    return ch.calls


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_another_namespaces_links_grow_the_rows_the_links_reads_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the links reads count in no figure: their statements, run on clickhouse-local
    over the production table, answer the same links and read more rows beside another
    namespace's links to the file. The table sorts by code path, then by symbol, before
    memory namespace, so the namespace term prunes no granule of the file's: the read by
    path, the read by the path a link was made at and the hint's read each read every one
    of the other namespace's links. The read by earlier paths reads none here: no link was
    moved."""
    others = 3000
    grew = []
    for sql, params in await _statements(monkeypatch):
        answers, read = {}, {}
        for case, rows in {"alone": [], "beside": [_links_of(ELSEWHERE, others, "h")]}.items():
            with tempfile.TemporaryDirectory() as path:
                answer, read[case] = rows_read(
                    sql,
                    params,
                    path=Path(path),
                    setup=[ddl("memory_code_links"), _links_of(HOME, 5, "f"), *rows],
                )
            answers[case] = sorted((r["namespace"], r["qualified_name"]) for r in answer)
        assert answers["alone"] == answers["beside"], sql
        grew.append(read["beside"] >= read["alone"] + others)
    # by path, by earlier path, by the path a link was made at; the hint's read
    assert grew == [True, False, True, True]
