"""The memory heads read at their stored identities beside a code answer, a search hit's
code links and the out-of-date marks (`code_links.heads_by_identity`, `served_heads`,
`path_hint_heads`) are read under the request's label scope of the targets of the names
they are stored under, which applies the condition after the merge, so the rows and bytes
such a read takes grow with a row at an identity its caller is not served that shares a
granule with a row the read takes: a version of another label set in the derived shadow.
`Server-Timing` and the request's ledger row would tell that row from no row. So each read
holds the request's store figures back by its scope and the org
(`request_work.withhold_store_parts_under`), before the read, whatever it finds. Under the
Postgres authority each of them asks the authority alone, after the same hold.

The reads that pick those memories from the links they find (a symbol's lessons and a code
answer's path hints through `code_plane_reads.lesson_names`, and `memory.for_file`'s links)
decide the same way before their first statement: a link of a hidden memory is read too, and
whether the heads read runs after it would otherwise tell that memory from none. The refs
read of the out-of-date marks (`event_ref_reads.marked_memories`) holds them by the
namespace's scope and the org itself before it reads (`event_refs._shown`).

The link read of the hits a search annotates, a session start lists and `memory.ask`
grounds (`code_links.live_links`) holds them the same way, by the scope of the hits'
targets and the org: it finds links by the ids of the memories served at the hits'
identities, a shadow's kept version's among them, and the reads after it run on links the
answer leaves out (into a repository the caller may not read). In an org that holds no
labelled row it holds nothing back, and it reads the link of another namespace's memory
stored under a hit's key only when that memory shares the id (a restored copy) or links
code beside a hit's link. Under the Postgres authority the ids and the heads are the
authority's, and the request holds the figures of both stores back the same way.

A defect these fail on: a heads read, or a caller path to one, whose `Server-Timing` or
ledger row differs between two worlds that differ by one memory its caller is not served,
or by one link an annotated hit leaves out,
under a scope that reads a label set of the shadow or under the plain filter in an org that
may hold a labelled row; one that holds the figures back in an org that holds none; and a
link read whose figures there grow with the link of another namespace's memory of
another id at a hit's key, to code in a file of its own.
"""

from __future__ import annotations

import dataclasses
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import (
    code_link_reads,
    code_plane_reads,
    event_ref_reads,
    for_file,
    path_lessons,
)
from server.memory.domain.event_refs import ItemState
from server.memory.store import code_links
from server.memory.store import event_refs as ref_store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run, summarized

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
CODE_NS = "code-widgets"
PATH = "src/app.py"
COMMIT = "c" * 40
# The shadow memory the worlds differ by, of a label set the caller does not read.
LINKED = code_links.StoredAt(SHADOW, "a", "-", "-", "k", MID)

# The scopes a reader of NS may hold: its shadow's label set 1, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

Read = Callable[[], Awaitable[Any]]


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Install a loader whose scope of NS is the one given, on the targets asked. Once
    installed, the scopes a test loads must be of ORG and exactly the target lists named
    (NS alone unless given; sorted, as `label_scope.scope` hands them over): a read that
    decides its hold by another namespace list (the stored shadow's name, a repository,
    the request's namespace in place of its hits', nothing) fails the test, whichever
    scope it is given."""
    asked: list[tuple[str, tuple[str, ...] | None]] = []
    expected: set[tuple[str, tuple[str, ...]]] | None = None

    def install(found: LabelScope, targets: Iterable[tuple[str, ...]] = ((NS,),)) -> None:
        nonlocal expected
        expected = {(ORG, t) for t in targets}

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            asked.append((org, targets))
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    yield install
    if expected is not None:
        assert set(asked) == expected, asked


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


def _note(rows: int) -> None:
    """Fold one statement that read `rows` rows into the request, as the client does."""
    request_work.note_ch_summary(
        {"read_rows": rows + 1, "read_bytes": 4096 * (rows + 1), "elapsed_ns": 1_000_000}
    )


class _HeadsCH:
    """A ClickHouse client over loom.memory at the asked identities: no row, or the hidden
    head, which the read's label condition drops after the merge. Each statement's rows and
    bytes read grow with the rows at the identities."""

    def __init__(self, hidden: bool) -> None:
        self.hidden = hidden
        self.statements = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.statements += 1
        _note(int(self.hidden))
        return []


async def _figures(read: Read) -> tuple[Any, str, dict[str, str]]:
    """The answer of `read` in an HTTP request of its own, its `Server-Timing` and the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`)."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        answer = await read()
        timing = server_timing_header(1, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger


# Each heads read, asked the shadow memory at its stored identity.
HEADS: dict[str, Read] = {
    "heads_by_identity": lambda: code_links.heads_by_identity(ORG, [LINKED], scope=WHOLE_NAMESPACE),
    "served_heads": lambda: code_links.served_heads(ORG, [LINKED[:5]], scope=WHOLE_NAMESPACE),
    "path_hint_heads": lambda: code_links.path_hint_heads(
        ORG, [LINKED], until=time.monotonic() + 60
    ),
}


def _world(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> _HeadsCH:
    ch = _HeadsCH(hidden)
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    return ch


@pytest.mark.parametrize("name", sorted(HEADS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_a_hidden_head_at_an_asked_identity_leaves_the_figures_as_no_head(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A scope that reads a set of the shadow holds the figures back whatever this
    replica's check of the org says; the plain filter names no shadow, but a granule at the
    edge of the target's rows can hold rows of a shadow sorted beside it, so it holds them
    back where the org may hold a labelled row."""
    scope_of(scope)
    org_labels(possible)
    figures = {}
    for hidden in (False, True):
        ch = _world(monkeypatch, hidden)
        figures[hidden] = await _figures(HEADS[name])
        assert ch.statements == 1
    assert figures[False] == figures[True] == ([], "app;dur=1", {})


@pytest.mark.parametrize("name", sorted(HEADS))
async def test_in_an_org_that_holds_no_labelled_row_a_heads_read_keeps_its_figures(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """No row there is hidden from any reader, so the read keeps its `ch` part."""
    scope_of(PLAIN)
    asked = org_labels(False)
    _world(monkeypatch, False)
    _, timing, ledger = await _figures(HEADS[name])
    assert "ch;" in timing and ledger["out_ch_statements"] == "1"
    assert set(asked) == {ORG}


# The link of the shadow memory to code in PATH, as a link read finds it.
_LINK = code_links.link_row(
    namespace=SHADOW,
    agent="a",
    memory_key="k",
    memory_id=MID,
    code_namespace=CODE_NS,
    path=PATH,
    qualified_name="app.f",
    checked_commit=COMMIT,
    start_line=1,
    end_line=5,
)


def _link_read(hidden: bool) -> Callable[..., Awaitable[list[Any]]]:
    """A link read that finds the shadow memory's link, or none."""

    async def read(*_: Any, **__: Any) -> list[Any]:
        _note(int(hidden))
        return [dict(_LINK)] if hidden else []

    return read


def _symbol_lessons(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> Read:
    """A symbol's lessons: its links on PATH, then the heads they name."""
    from server.code.app import memory_links

    async def indexed_head(*_: Any) -> str:
        return COMMIT

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda *_: CODE_NS)
    monkeypatch.setattr(memory_links, "indexed_head", indexed_head)
    monkeypatch.setattr(code_links, "for_paths", _link_read(hidden))
    return lambda: code_plane_reads.lessons_for_symbol(
        ORG, CODE_NS, qualified_name="app.f", paths=[PATH], namespaces=[NS]
    )


def _path_hints(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> Read:
    """A code answer's path hints: the links at the returned source, then their heads."""
    hinted = _link_read(hidden)

    async def links(*args: Any, **kwargs: Any) -> list[Any]:
        return [
            {**a, "mid": a["memory_id"], "checked_commit": COMMIT}
            for a in await hinted(*args, **kwargs)
        ]

    monkeypatch.setattr(code_links, "path_hint_links", links)
    source = path_lessons.SourceSpans(
        unscoped={}, revisions={PATH: {COMMIT}}, windows={PATH: [(1, 10)]}
    )
    return lambda: path_lessons.paths_with_matched_links(
        ORG, [NS], CODE_NS, [PATH], {PATH: {"g"}}, source, timeout_s=60
    )


async def _readable(org: str, namespaces: set[str]) -> set[str]:
    return set(namespaces)


def _for_file_links(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> Read:
    """`memory.for_file`'s links to code in PATH, then the heads they name."""
    monkeypatch.setattr(for_file, "_request_trunks", lambda _: [CODE_NS])
    monkeypatch.setattr(code_links, "for_paths", _link_read(hidden))
    monkeypatch.setattr(code_link_reads, "readable_namespaces", _readable)
    request = SimpleNamespace(org=ORG, namespace=NS)
    return lambda: for_file._linked(request, PATH, [NS])  # type: ignore[arg-type]


_WRITTEN = datetime(2026, 12, 1, tzinfo=UTC)
# A ref of a memory of NS whose PR merged after its text was written; a removal the caller
# does not hold hides the memory.
_REF = ref_store.ref_row(
    org=ORG,
    namespace=NS,
    memory_id=MID,
    agent="a",
    memory_key="k",
    code_namespace=CODE_NS,
    ref="7",
    cue="in_progress",
    cue_version=1,
    written_at=_WRITTEN,
)
_MERGED = ItemState(
    "pr",
    "merged",
    opened_at=datetime(2026, 11, 1, tzinfo=UTC),
    event_at=datetime(2026, 12, 5, tzinfo=UTC),
)


class _RefsCH:
    """A ClickHouse client over loom.memory_event_refs that finds the hidden memory's ref,
    or none."""

    def __init__(self, hidden: bool) -> None:
        self.hidden = hidden

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        _note(int(self.hidden))
        return [dict(_REF)] if self.hidden else []


def _marked(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> Read:
    """The namespace's out-of-date memories: its cued refs, read by the real refs read
    (`event_refs.cued_in_namespace`), then the heads they name."""

    async def items(org: str, refs: Any) -> dict[tuple[str, str], ItemState]:
        return {(CODE_NS, "7"): _MERGED} if refs else {}

    monkeypatch.setattr(ref_store, "_default_client", lambda: _RefsCH(hidden))
    monkeypatch.setattr(event_ref_reads, "_org_trunks", lambda org: {CODE_NS})
    monkeypatch.setattr(event_ref_reads, "readable_namespaces", _readable)
    monkeypatch.setattr(event_ref_reads, "item_states_of", items)
    return lambda: event_ref_reads.marked_memories(ORG, NS)


# Each read that finds memories by their links or refs and then reads their heads, built
# over a link or ref read that finds the hidden memory's row or none; the answer it gives
# in both worlds; and the statements its request counts where nothing holds them back. The
# links reads of a symbol's lessons, of a path hint and of `memory.for_file` take the links
# of every memory namespace linked to the file, so they count in no figure of the request
# (`ch.uncounted_in_request`) and those entries count the heads read alone; the ref read
# of out-of-date marks counts beside its heads read.
CALLERS: dict[str, tuple[Callable[[pytest.MonkeyPatch, bool], Read], Any, int]] = {
    "symbol lessons": (_symbol_lessons, [], 1),
    "path hints": (_path_hints, set(), 1),
    "memory.for_file links": (_for_file_links, {}, 1),
    "out-of-date marks": (_marked, ([], False), 2),
}


@pytest.mark.parametrize("name", sorted(CALLERS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_a_link_or_ref_of_a_hidden_memory_leaves_the_figures_as_none(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The link or ref read finds the hidden memory's row in one world and nothing in the
    other, and the heads read runs only in the first: the request decides its figures by
    the scope and the org before the link or ref read, so both worlds answer the same
    `Server-Timing` and ledger row, with no store figures."""
    scope_of(scope)
    org_labels(possible)
    make, answer, _ = CALLERS[name]
    figures = {}
    for hidden in (False, True):
        ch = _world(monkeypatch, hidden)
        figures[hidden] = await _figures(make(monkeypatch, hidden))
        assert ch.statements == int(hidden), hidden
    assert figures[False] == figures[True] == (answer, "app;dur=1", {})


@pytest.mark.parametrize("name", sorted(CALLERS))
async def test_in_an_org_that_holds_no_labelled_row_a_caller_keeps_its_figures(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """No row there is hidden from any reader, so the heads read after a link or ref read
    that finds a row counts, though it finds none, and so does the ref read. The links read
    of a symbol's lessons, of a path hint and of `memory.for_file` takes the links of every
    memory namespace linked to the file, so it counts in no figure of the request in any
    org (`ch.uncounted_in_request`): those callers count their heads read alone."""
    scope_of(PLAIN)
    asked = org_labels(False)
    make, answer, counted = CALLERS[name]
    _world(monkeypatch, False)
    found, timing, ledger = await _figures(make(monkeypatch, True))
    assert found == answer
    assert "ch;" in timing and ledger["out_ch_statements"] == str(counted)
    assert set(asked) == {ORG}


# One month for every row, so the table's monthly partitions keep each insert in its part.
CREATED = "2026-01-01 00:00:00"
# Other keys of the namespace and its shadow, a part each, as a namespace written over time
# holds them.
_OTHER_KEYS = [
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, version, label_set_id, status, actor, created_at) SELECT "
    f"'{ORG}', if(number % 2 = 0, '{NS}', '{SHADOW}'), 'b', '-', '-', "
    f"concat('f', toString(number * 4 + {part})), generateUUIDv4(), repeat('x', 300), 1, "
    f"number % 2, 'active', 'human:bo', '{CREATED}' FROM numbers(2000)"
    for part in range(4)
]
# The shadow's head of set 1 at key `j`, which the caller reads, asked beside the hidden
# memory.
READABLE = code_links.StoredAt(SHADOW, "a", "-", "-", "j", "00000000-0000-0000-0000-000000000002")


def _heads(*rows: tuple[str, str, str, int]) -> str:
    """One insert of shadow heads, each (key, memory_id, value, label set): written together,
    they share a part and, being few, a granule."""
    values = ", ".join(
        f"('{ORG}', '{SHADOW}', 'a', '-', '-', '{key}', '{mid}', '{value}', 1, {label}, "
        f"['{NS}'], 'active', 'human:ana', '{CREATED}')"
        for key, mid, value, label in rows
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status, actor, created_at) "
        "VALUES " + values
    )


# The two worlds: the readable head alone, and beside it the hidden head of set 2 at the
# other asked identity, in the same part and granule, as a granule the read must take holds
# it on the production table's schema whatever the skip indexes prune.
_SHADOW_HEADS = {
    "no row": _heads(("j", READABLE[5], "readable", 1)),
    "a hidden row": _heads(("j", READABLE[5], "readable", 1), ("k", MID, "h" * 4000, 2)),
}


def _write(path: Path, heads: str) -> None:
    """Write the other keys and `heads` into the database kept under `path`, a part per
    insert that no merge joins, as the worlds compare them."""
    run(
        [
            ddl("memory"),
            "ALTER TABLE loom.memory MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1",
            *_OTHER_KEYS,
            heads,
        ],
        "SELECT 1",
        path=path,
    )
    parts = run(
        [],
        "SELECT toUInt32(count()) AS n FROM system.parts WHERE database = 'loom' "
        "AND table = 'memory' AND active",
        path=path,
    )
    assert parts == [{"n": len(_OTHER_KEYS) + 1}], parts


class _LocalFigures:
    """clickhouse-local over the database kept under `path`, which the caller wrote. Each
    statement's rows and bytes read, as ClickHouse reports them, are folded into the
    request as the client folds them."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, summary = summarized([], sql, params, path=self.path)
        request_work.note_ch_summary(summary | {"elapsed_ns": 1_000_000})
        return rows


async def _asked_heads(ch: Any) -> list[str]:
    """The ids of the heads `heads_by_identity` serves of the readable and hidden memories."""
    heads = await code_links.heads_by_identity(
        ORG, [READABLE, LINKED], scope=WHOLE_NAMESPACE, ch=ch
    )
    return sorted(str(h["mid"]) for h in heads)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_hidden_head_in_a_granule_the_read_takes_grows_the_rows_the_statement_reads(
    scope_of: Callable[[LabelScope], None],
) -> None:
    """Why the figures are held back: `heads_by_identity`'s statement, run on
    clickhouse-local over the production table under a scope that reads set 1 of the
    shadow, serves the readable head either way, and reads more rows and bytes with the
    shadow's head of set 2 at the other asked identity, in the readable head's granule,
    than with no row there."""
    scope_of(READS_A_SET)
    ch = RecordingCH(strict=False)
    await _asked_heads(ch)
    (call,) = ch.calls
    read: dict[str, dict[str, int]] = {}
    for case, heads in _SHADOW_HEADS.items():
        with tempfile.TemporaryDirectory() as path:
            _write(Path(path), heads)
            answer, read[case] = summarized([], call.sql, call.params, path=Path(path))
        assert [str(r["mid"]) for r in answer] == [READABLE[5]], case
    assert read["a hidden row"]["read_rows"] > read["no row"]["read_rows"], read
    assert read["a hidden row"]["read_bytes"] > read["no row"]["read_bytes"], read


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_on_the_production_table_a_hidden_head_leaves_the_figures_as_no_head(
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The same two worlds, each statement's real rows and bytes read folded into the
    request: `Server-Timing` and the ledger row carry no store figures in either, and the
    answer is the readable head in both."""
    scope_of(READS_A_SET)
    org_labels(False)
    figures = {}
    for case, heads in _SHADOW_HEADS.items():
        with tempfile.TemporaryDirectory() as path:
            _write(Path(path), heads)
            ch = _LocalFigures(Path(path))
            figures[case] = await _figures(partial(_asked_heads, ch))
    assert figures["no row"] == figures["a hidden row"] == ([READABLE[5]], "app;dur=1", {})


# A repository the caller may not read, beside CODE_NS, which it reads.
CODE_UNREAD = "code-vault"
# The link of the served memory of NS at the identity the hits name that the answer leaves
# out: its link into a repository the caller may not read.
UNREAD_REPO_LINK = code_links.link_row(
    namespace=NS, agent="a", memory_key="k", memory_id=MID, code_namespace=CODE_UNREAD
)


class _HitLinksCH:
    """A ClickHouse client whose link table holds `link` at the hits' identity, or nothing;
    every other statement (the heads, the policies) answers no row. The link read's rows
    and bytes grow with the link. `asked` holds the identities each link read named."""

    def __init__(self, link: code_links.LinkRow | None) -> None:
        self.link = link
        self.statements = 0
        self.asked: list[tuple[str, ...]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.statements += 1
        if code_links.TABLE in sql:
            self.asked += [tuple(i) for i in params["ids"]]
        if self.link is None or code_links.TABLE not in sql:
            _note(0)
            return []
        _note(1)
        return [dict(self.link)]


async def _readable_code(org: str, namespaces: set[str]) -> set[str]:
    return namespaces - {CODE_UNREAD}


_REQUEST = SimpleNamespace(org=ORG, namespace=NS)


# A second namespace the request searches, whose hit holds no link.
NS_OTHER = "ops"


def _search_hits(stored: str = NS) -> Read:
    """`memory.search`'s annotation of hits read from the memories' own rows, of NS and of
    another namespace searched; NS's row stored under `stored` (its shadow for a labelled
    one)."""
    hits = [
        SimpleNamespace(
            namespace=ns,
            memory_key="k",
            _row_identity=("a", "-", "-"),
            _row_namespace=stored if ns == NS else ns,
            content_excerpt="retry",
        )
        for ns in (NS, NS_OTHER)
    ]

    async def read() -> list[dict[str, Any]]:
        await code_link_reads.annotate_hits(_REQUEST, hits)
        return [vars(h) for h in hits]

    return read


def _startup_listing(stored: str = NS) -> Read:
    """A session start's listed rows, as `context.pack` hands them to the annotation: no
    namespace of their own, the request's, and their row stored under `stored`."""
    hit = SimpleNamespace(
        row=SimpleNamespace(value="retry", namespace=stored),
        memory_key="k",
        _row_identity=("a", "-", "-"),
    )

    async def read() -> list[dict[str, Any]]:
        await code_link_reads.annotate_hits(_REQUEST, [hit])
        return [vars(hit)]

    return read


def _ask_grounding(stored: str = NS) -> Read:
    """`memory.ask`'s grounding note of the hits the search did not annotate, NS's row
    stored under `stored`."""
    from server.memory.app import code_grounding

    hits = [
        SimpleNamespace(
            namespace=ns,
            memory_key="k",
            memory_type="fact",
            _row_identity=("a", "-", "-"),
            _row_namespace=stored if ns == NS else ns,
            _code_links=None,
        )
        for ns in (NS, NS_OTHER)
    ]
    return lambda: code_grounding._annotate_stale_code_memories(hits, _REQUEST)


# The scopes a request loads whose hits are of NS and NS_OTHER: the link read's, of the
# hits' targets, and the heads read's, of the targets of the links it found, in NS.
_TWO_NAMESPACES = (tuple(sorted((NS, NS_OTHER))), (NS,))

# Each reader of the hits' links (`code_links.live_links`), the statements it sends once
# that read finds a link (the heads, and for the annotation the namespaces' policies too),
# and the target lists of the scopes it loads.
HIT_READERS: dict[str, tuple[Callable[..., Read], int, tuple[tuple[str, ...], ...]]] = {
    "memory.search annotation": (_search_hits, 3, _TWO_NAMESPACES),
    "context.pack startup listing": (_startup_listing, 3, ((NS,),)),
    "memory.ask grounding": (_ask_grounding, 2, _TWO_NAMESPACES),
}


def _hit_world(monkeypatch: pytest.MonkeyPatch, link: code_links.LinkRow | None) -> _HitLinksCH:
    from server.code.app import memory_links

    ch = _HitLinksCH(link)
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    monkeypatch.setattr(memory_links, "code_namespaces", lambda: [CODE_NS, CODE_UNREAD])
    monkeypatch.setattr(code_link_reads, "readable_namespaces", _readable_code)
    return ch


@pytest.mark.parametrize("name", sorted(HIT_READERS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_a_link_the_hit_annotation_leaves_out_leaves_the_figures_as_none(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The link read at the hits' identities finds, in one world, a link the answer leaves
    out, and in the other none; the heads read only in the first. The read finds the links
    of the served memories' ids, a shadow's kept version's among them, so the request
    decides its figures by the scope of the hits' targets and the org before it: both
    worlds answer the same body, `Server-Timing` and ledger row, with no store figures."""
    make, statements, targets = HIT_READERS[name]
    scope_of(scope, targets)
    org_labels(possible)
    figures = {}
    for found in (None, UNREAD_REPO_LINK):
        ch = _hit_world(monkeypatch, found)
        figures[found is not None] = await _figures(make())
        assert ch.statements == (statements if found else 1)
    assert figures[False] == figures[True]
    assert figures[True][1:] == ("app;dur=1", {})


def _pg_world(monkeypatch: pytest.MonkeyPatch, served: bool) -> list[str]:
    """Postgres holds live memory: the authority serves the hit's memory, MID, or none, and
    answers no row to any other statement (the heads). Each statement is counted as the
    pool counts it. The statements sent."""
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        request_work.note_pg_statement(1.0)
        return [{"mid": MID}] if served and " AS mid " in sql else []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


@pytest.mark.parametrize("name", sorted(HIT_READERS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_under_postgres_a_link_the_hit_annotation_leaves_out_leaves_the_figures_as_none(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under the Postgres authority one world serves a memory at the hits' identities that
    holds a link the answer leaves out, and the other serves none: the first asks
    ClickHouse for the links alone and the authority for the rest (the ids, the heads and
    for the annotation the namespaces' policies), the second the authority for the ids
    alone. The request decides its figures by the scope of the hits' targets and the org
    before a memory or a link is read from either store: both worlds answer the same body,
    `Server-Timing` and ledger row, with no figures of ClickHouse or Postgres."""
    make, statements, targets = HIT_READERS[name]
    scope_of(scope, targets)
    org_labels(possible)
    figures = {}
    for found in (None, UNREAD_REPO_LINK):
        ch = _hit_world(monkeypatch, found)
        sent = _pg_world(monkeypatch, found is not None)
        figures[found is not None] = await _figures(make())
        assert (ch.statements, len(sent)) == ((1, statements) if found else (0, 1))
    assert figures[False] == figures[True]
    assert figures[True][1:] == ("app;dur=1", {})


@pytest.mark.parametrize("name", sorted(HIT_READERS))
async def test_under_postgres_in_an_org_that_holds_no_labelled_row_both_stores_are_counted(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The request holds nothing back there: the link read counts for ClickHouse and the
    reads of the ids, the heads and the policies for Postgres."""
    make, statements, targets = HIT_READERS[name]
    scope_of(PLAIN, targets)
    org_labels(False)
    _hit_world(monkeypatch, UNREAD_REPO_LINK)
    _pg_world(monkeypatch, True)
    _, timing, ledger = await _figures(make())
    assert "ch;" in timing and "pg;" in timing
    assert (ledger["out_ch_statements"], ledger["out_pg_statements"]) == ("1", str(statements))


@pytest.mark.parametrize("name", sorted(HEADS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_under_postgres_a_heads_read_asks_the_authority_alone_and_leaves_no_figures(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under the Postgres authority each heads read sends the authority one statement and
    ClickHouse none, and the request decides its figures by the scope and the org before
    it: `Server-Timing` and the ledger row hold no figures of either store, whatever head
    the authority holds at the asked identity."""
    scope_of(scope)
    org_labels(possible)
    ch = _world(monkeypatch, True)
    sent = _pg_world(monkeypatch, False)
    assert await _figures(HEADS[name]) == ([], "app;dur=1", {})
    assert (ch.statements, len(sent)) == (0, 1)


@pytest.mark.parametrize("name", sorted(HEADS))
async def test_under_postgres_in_an_org_that_holds_no_labelled_row_a_heads_read_is_counted(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """No row there is hidden from any reader, so the read keeps its figures: one
    statement of Postgres and none of ClickHouse."""
    scope_of(PLAIN)
    asked = org_labels(False)
    ch = _world(monkeypatch, True)
    _pg_world(monkeypatch, False)
    _, timing, ledger = await _figures(HEADS[name])
    assert "pg;" in timing and "ch;" not in timing
    assert (ledger["out_pg_statements"], ledger.get("out_ch_statements", "0")) == ("1", "0")
    assert ch.statements == 0
    assert set(asked) == {ORG}


@pytest.mark.parametrize("name", sorted(HIT_READERS))
async def test_in_an_org_that_holds_no_labelled_row_the_hit_annotation_keeps_its_figures(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The request holds nothing back there, so the link read and the reads after it
    count."""
    make, statements, targets = HIT_READERS[name]
    scope_of(PLAIN, targets)
    asked = org_labels(False)
    _hit_world(monkeypatch, UNREAD_REPO_LINK)
    _, timing, ledger = await _figures(make())
    assert "ch;" in timing and ledger["out_ch_statements"] == str(statements)
    assert set(asked) == {ORG}


@pytest.mark.parametrize("name", sorted(HIT_READERS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (PLAIN, True)],
    ids=["a scope that reads a set", "the plain filter where labels may be"],
)
async def test_a_labelled_hits_links_are_read_in_its_shadow_under_its_targets_hold(
    name: str,
    scope: LabelScope,
    possible: bool,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A labelled hit's links are read at the identity of its row in the derived shadow,
    where the link worker wrote them, and the request still decides its figures by the
    scope of the hit's target, NS, and the org, before the read (`scope_of` fails a hold
    decided by the shadow's name): a link the answer leaves out at the shadow identity and
    none answer the same body, `Server-Timing` and ledger row."""
    make, statements, targets = HIT_READERS[name]
    scope_of(scope, targets)
    org_labels(possible)
    figures = {}
    for found in (None, UNREAD_REPO_LINK | {"namespace": SHADOW}):
        ch = _hit_world(monkeypatch, found)
        figures[found is not None] = await _figures(make(SHADOW))
        assert (SHADOW, "a", "-", "-", "k") in ch.asked
        assert (NS, "a", "-", "-", "k") not in ch.asked
        assert ch.statements == (statements if found else 1)
    assert figures[False] == figures[True]
    assert figures[True][1:] == ("app;dur=1", {})


_LINK_COLUMNS = (
    "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, namespace, "
    "memory_id, memory_key, agent, state)"
)
# Other memories' links in the repository, a part each, as links written over time hold
# them. The ids are fixed, so each world's skip indexes hold the same bits for these rows.
_OTHER_LINKS = [
    f"{_LINK_COLUMNS} SELECT '{ORG}', '{CODE_NS}', concat('src/m', toString(number % 50), '.py'), "
    f"concat('f', toString(number)), if(number % 2 = 0, '{NS}', '{SHADOW}'), "
    f"reinterpretAsUUID(MD5(concat('o', toString(number * 4 + {part})))), "
    f"concat('o', toString(number * 4 + {part})), 'b', 'fresh' FROM numbers(2000)"
    for part in range(4)
]
# The served memory's link, at the identity a hit names, in both worlds.
_SERVED_LINK = (
    f"{_LINK_COLUMNS} VALUES ('{ORG}', '{CODE_NS}', '{PATH}', 'app.f', '{NS}', '{MID}', 'k', 'a', "
    "'fresh')"
)
_SERVED_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    f"memory_id, value, version, status, created_at) VALUES ('{ORG}', '{NS}', 'a', '-', '-', "
    f"'k', '{MID}', 'retry', 1, 'active', '{CREATED}')"
)
# A namespace no hit is read from, which the caller may not read.
NS_UNREAD = "vault"


def _same_id(namespace: str, label_set: int) -> list[str]:
    """A memory of `namespace` that keeps the served memory's id and key, and its link to
    the same code, written together, a part each: no hit names its identity."""
    return [
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version, status, label_set_id, created_at) VALUES ('{ORG}', "
        f"'{namespace}', 'a', '-', '-', 'k', '{MID}', 'retry', 2, 'active', {label_set}, "
        f"'{CREATED}')",
        f"{_LINK_COLUMNS} VALUES ('{ORG}', '{CODE_NS}', '{PATH}', 'app.f', '{namespace}', "
        f"'{MID}', 'k', 'a', 'fresh')",
    ]


# The memories that keep the served memory's id elsewhere: the shadow's kept version, and
# a copy restored into a namespace the caller may not read.
SAME_ID = {"a kept version": _same_id(SHADOW, 1), "a restored copy": _same_id(NS_UNREAD, 0)}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("case", sorted(SAME_ID))
async def test_a_link_of_the_served_id_elsewhere_grows_the_rows_the_link_read_reads(
    case: str,
) -> None:
    """`live_links`' statement, run on clickhouse-local over the production tables,
    answers the served memory's link either way, and reads more rows and bytes with the
    link of another memory that keeps its id, a part of its own, than with none: the id's
    index finds that link's granule, and the identity drops it only after. For the
    shadow's kept version this is why the request holds the figures back where labels may
    be; a copy restored into another namespace in an org that holds no labelled row is
    read the same way, and nothing holds it back there."""
    ch = RecordingCH(strict=False)
    await code_links.live_links(ORG, [(NS, "a", "-", "-", "k")], ch=ch)  # type: ignore[arg-type]
    (call,) = ch.calls
    read: dict[str, dict[str, int]] = {}
    for world, rows in {"none": [], case: SAME_ID[case]}.items():
        setup = [ddl("memory"), ddl("memory_code_links"), "SYSTEM STOP MERGES"]
        setup += [*_OTHER_LINKS, _SERVED_MEMORY, _SERVED_LINK, *rows]
        with tempfile.TemporaryDirectory() as path:
            answer, read[world] = summarized(setup, call.sql, call.params, path=Path(path))
        assert [(r["namespace"], r["memory_id"]) for r in answer] == [(NS, MID)], world
    assert read[case]["read_rows"] > read["none"]["read_rows"], read
    assert read[case]["read_bytes"] > read["none"]["read_bytes"], read


_MEMORY_COLUMNS = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, version, status, actor, created_at)"
)
# An org that holds no labelled row: memories of the namespaces searched and their links,
# the served memory of NS at the hits' identity and its link, the two tables merged as
# links written over time are. The ids are fixed, so each world's skip indexes hold the
# same bits for the rows both hold.
_SEARCHED = [
    f"{_MEMORY_COLUMNS} SELECT '{ORG}', if(number % 2 = 0, '{NS}', '{NS_OTHER}'), 'b', '-', "
    "'-', concat('o', toString(number)), reinterpretAsUUID(MD5(concat('o', toString(number)))), "
    f"repeat('x', 300), 1, 'active', 'human:bo', '{CREATED}' FROM numbers(4000)",
    f"{_LINK_COLUMNS} SELECT org, '{CODE_NS}', "
    "concat('src/m', toString(cityHash64(memory_key) % 50), '.py'), concat('f', memory_key), "
    "namespace, memory_id, memory_key, agent, 'fresh' FROM loom.memory",
    _SERVED_MEMORY,
    _SERVED_LINK,
    "INSERT INTO loom.namespaces (org, namespace, owner_email) VALUES "
    + ", ".join(f"('{ORG}', '{ns}', 'ana@example.com')" for ns in (NS, NS_OTHER, NS_UNREAD)),
]
# The world beside it: a memory of NS_UNREAD of another id stored under the hits' key,
# linked to code in a file of its own, which sorts after every other link and memory, so
# no granule a read takes for the served memory holds it.
OTHER_MID = "00000000-0000-0000-0000-000000000003"
_UNREAD_AT_THE_KEY = [
    f"{_MEMORY_COLUMNS} VALUES ('{ORG}', '{NS_UNREAD}', 'a', '-', '-', 'k', '{OTHER_MID}', "
    f"'vault', 1, 'active', 'human:vi', '{CREATED}')",
    f"{_LINK_COLUMNS} VALUES ('{ORG}', '{CODE_NS}', 'src/zz.py', 'zz.g', '{NS_UNREAD}', "
    f"'{OTHER_MID}', 'k', 'a', 'fresh')",
]
_PARTS_MERGED = ["OPTIMIZE TABLE loom.memory FINAL", "OPTIMIZE TABLE loom.memory_code_links FINAL"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(HIT_READERS))
async def test_another_namespaces_link_at_a_hit_key_leaves_the_figures_as_none(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    scope_of: Callable[..., None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """In an org that holds no labelled row the request holds nothing back, so the link
    read must not read the link of another namespace's memory of another id stored under a
    hit's key, linked to code in a file of its own: each statement run on clickhouse-local
    over the production tables, its real rows and bytes read folded into the request, both
    worlds answer the same body with the same statement count, `Server-Timing` and ledger
    row, and those carry the figures."""
    from server.code.app import memory_links

    make, statements, targets = HIT_READERS[name]
    scope_of(PLAIN, targets)
    org_labels(False)
    monkeypatch.setattr(memory_links, "code_namespaces", lambda: [CODE_NS, CODE_UNREAD])
    monkeypatch.setattr(code_link_reads, "readable_namespaces", _readable_code)
    figures = {}
    for case, rows in {"none": [], "another namespace's": _UNREAD_AT_THE_KEY}.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), ddl("memory_code_links"), ddl("namespaces")]
            run([*setup, *_SEARCHED, *rows, *_PARTS_MERGED], "SELECT 1", path=Path(path))
            ch = _LocalFigures(Path(path))
            monkeypatch.setattr(code_links, "_default_client", lambda ch=ch: ch)
            figures[case] = await _figures(make())
    _, timing, ledger = figures["none"]
    assert "ch;" in timing and ledger["out_ch_statements"] == str(statements)
    assert figures["another namespace's"] == figures["none"]
