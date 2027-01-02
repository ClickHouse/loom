"""`memory.for_file`'s reads of `loom.memory`, of the request's namespace and each extra one
(`for_file._rows_for`), of the caller's other namespaces (`_read_own`), and of the taken-up
namespaces and the caller's private notes (`_read_taken_up`), read the keys that name the
file from `files` by the names alone and judge each key's newest version after the merge,
so the rows and bytes each reads grow with a version its caller is not served: a row of
another label set in the derived shadow, or a row that carries a removal the caller does
not hold. A table sorts by namespace name, so once its parts merge, a granule at the edge
of a namespace's rows can hold rows of a derived shadow sorted beside it, which a read
under the plain filter takes too. So each holds the request's store figures back before its
first statement, decided by the scope it reads under and the org alone
(`request_work.withhold_store_parts_under`), whatever it finds. The read of the file's links
to code beside them (`_linked`) takes every link to the file, of whatever memory namespace:
the link table carries no label column and sorts by code path before memory namespace. So
it counts in none of the request's figures (`ch.uncounted_in_request`), in any org. Under
either memory authority, `Server-Timing` and the ledger row's `out_ch_*` columns are then
the same with and without a hidden row, and with and without another namespace's links to
the file; in an org with no labelled row the answer keeps the figures of its reads of
`loom.memory`.

A defect these fail on: any of these reads that sends a statement before the request holds
its figures back under a scope whose condition reads a label column, or under the plain
filter in an org that may hold a labelled row; one that holds them back under the plain
filter in an org that holds none; a links read counted in the request's figures; and a
`memory.for_file` whose `Server-Timing` or ledger row tells a file a hidden row names from a
file no row names, or a file only the caller's namespaces link to from one another
namespace's rows link to as well."""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import for_file as mff
from server.memory.domain.fact_scope import ServeLine
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS, PATH = "acme", "session", "src/a.cpp"
OTHER, TAKEN, HOME = "records", "team-pay", "home"
ME = "human:me"


def _reads_a_set(targets: tuple[str, ...]) -> LabelScope:
    """Each target's shadow holds a label set the reader reads."""
    return LabelScope(targets=targets, shadows={naming.shadow_of(t): (1,) for t in targets})


def _leaves_removed_out(targets: tuple[str, ...]) -> LabelScope:
    """Each target holds rows that carry a removal the reader does not hold."""
    return LabelScope(targets=targets, unheld={t: ("other",) for t in targets})


def _plain(targets: tuple[str, ...]) -> LabelScope:
    return LabelScope(targets=targets)


Scope = Callable[[tuple[str, ...]], LabelScope]
LEAVING_OUT = [
    pytest.param(_reads_a_set, id="reads a set"),
    pytest.param(_leaves_removed_out, id="leaves removed rows out"),
]


class _StoreCH:
    """A `loom.memory` statement answers no row and notes on the request what it read, as
    the client folds a statement's summary: 4 kB a row, the `hidden` rows of a shadow
    beside the namespace's and one more. Each records whether the request held its figures
    back when it was sent."""

    def __init__(self, hidden: int = 0) -> None:
        self.hidden = hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.memory" in sql, sql
        self.held.append(request_work.store_parts_withheld())
        read = self.hidden + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[Scope], None]:
    """Install a loader whose scope of the targets asked is the one `make` builds."""

    def install(make: Scope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(make(targets or ()), org=org)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller (`ME`) also writes in `OTHER` under the deployment's `all_mine` scope,
    took up `TAKEN`, and keeps private notes about `NS` in `HOME`; the request names no
    repository with code links, so the links read reads none."""
    from server.auth import fanout
    from server.identity.app import namespace_membership
    from server.memory.app import private_notes, provenance
    from server.memory.app.search import trace

    async def fan_out(org: str, namespace: str, scope: str | None, **_: Any) -> fanout.Split:
        return fanout.Split([namespace, OTHER], [])

    async def spellings(org: str, me: str) -> list[str]:
        return [me]

    async def taken_up(org: str, home: str) -> list[str]:
        return [TAKEN]

    async def held(org: str, team: str) -> Any:
        return SimpleNamespace(home=HOME, team=team)

    monkeypatch.setattr(fanout, "namespaces_to_search", fan_out)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": ME)
    monkeypatch.setattr(trace, "reader_actors", spellings)
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    monkeypatch.setattr(namespace_membership, "taken_up_memory_namespaces", taken_up)
    monkeypatch.setattr(private_notes, "held", held)
    monkeypatch.setattr(mff, "_request_trunks", lambda input: [])


def _input(**over: Any) -> MemoryForFileInput:
    fields = {"org": ORG, "namespace": NS, "path": PATH, "tags": ["repo:x"]}
    return MemoryForFileInput(**(fields | over))


Read = Callable[[], Awaitable[Any]]
# Each read of `loom.memory` a `memory.for_file` makes, as it is called.
READS: dict[str, Read] = {
    "the request's namespace": lambda: mff._merged_rows(_input(), PATH, line=ServeLine()),
    "a listing beside a code answer": lambda: mff._merged_rows(
        _input(), PATH, line=ServeLine(), standing_only=True, full_values=True, requested=False
    ),
    "the caller's other namespaces": lambda: mff._read_own(_input(), PATH, ["repo:x"], ServeLine()),
    "the taken-up namespaces": lambda: mff._read_taken_up(
        _input(), PATH, [TAKEN], ServeLine(), private_tag=""
    ),
    "the caller's private notes": lambda: mff._read_taken_up(
        _input(), PATH, [HOME], ServeLine(), private_tag="private:" + NS
    ),
}
AUTHORITIES = [pytest.param(False, id="clickhouse"), pytest.param(True, id="postgres")]


async def _run(read: Read, ch: _StoreCH, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Whether the request bag holds its store figures back once `read` ran in it."""
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read()
    assert ch.held, "the read sent no statement"
    return work.store_parts_withheld


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("postgres", AUTHORITIES)
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("make", LEAVING_OUT)
async def test_a_read_under_a_scope_that_leaves_rows_out_holds_its_figures_before_it_reads(
    name: str,
    make: Scope,
    postgres: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever this replica knows yet of the org's labels: the scope decides, before the
    first statement."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    scope_of(make)
    org_labels(False)
    ch = _StoreCH()
    assert await _run(READS[name], ch, monkeypatch)
    assert all(ch.held), ch.held


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("postgres", AUTHORITIES)
@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_under_the_plain_filter_holds_them_where_labels_may_be(
    name: str,
    possible: bool,
    postgres: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plain filter names no shadow, but a granule at the edge of a namespace's rows
    can hold rows of a derived shadow sorted beside it: the org decides. In an org with no
    label set and no removal entry no shadow holds a row, and the read keeps its figures."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    scope_of(_plain)
    org_labels(possible)
    ch = _StoreCH()
    assert await _run(READS[name], ch, monkeypatch) is possible
    assert ch.held == [possible] * len(ch.held)


class _LinkCH:
    """The link table of a repository whose links are `links`, each to `PATH`: a statement
    answers the links of the memory namespaces it names and notes on the request what it
    read, as the client folds a statement's summary. The table sorts by code path before
    memory namespace, so a read of the file takes each of its links, 1 kB a link, whatever
    namespace the link's memory is in. Records the namespaces each statement named. The
    read of the found links' memories at their identity (`code_links.heads_by_identity`)
    answers `heads` and notes one 4 kB row, and is counted in `heads_read`."""

    def __init__(self, links: list[dict[str, Any]], heads: list[dict[str, Any]]) -> None:
        self.links = links
        self.heads = heads
        self.asked: list[tuple[str, ...]] = []
        self.heads_read = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_code_links" not in sql:
            assert "FROM loom.memory FINAL" in sql, sql
            self.heads_read += 1
            request_work.note_ch_summary(
                {"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 1_000_000}
            )
            return [dict(h) for h in self.heads]
        assert params["path"] == [PATH], params
        self.asked.append(tuple(params["namespace"]))
        read = len(self.links)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 1024 * read, "elapsed_ns": 1_000_000}
        )
        return [dict(a) for a in self.links if a["namespace"] in params["namespace"]]


# A namespace the caller reads none of, whose rows link to the file.
ELSEWHERE = "billing"


def _links_elsewhere(n: int) -> list[dict[str, Any]]:
    """`n` links of `ELSEWHERE`'s memories to code in the file, each its own symbol."""
    return [
        {"namespace": ELSEWHERE, "path": PATH, "qualified_name": f"f{i}", "memory_id": str(i)}
        for i in range(n)
    ]


def _linked_repository(
    links: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    heads: list[dict[str, Any]] | None = None,
) -> _LinkCH:
    """The request is about a repository whose trunk holds `links` to the file, made from
    the memories whose heads are `heads`."""
    from server.memory.store import code_links

    ch = _LinkCH(links, heads or [])
    monkeypatch.setattr(mff, "_request_trunks", lambda input: ["code-x"])
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    return ch


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_links_read_counts_in_no_figure_of_the_request(
    possible: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a file's links takes those of every memory namespace linked to it: its
    statement counts in none of the request's figures, in any org. The request holds the
    other reads' figures back by the scope of the namespaces and the org alone, for the
    heads read after it: only where labels may be."""
    scope_of(_plain)
    org_labels(possible)
    ch = _linked_repository(_links_elsewhere(3), monkeypatch)
    with _request() as work:
        assert await mff._linked(_input(), PATH, [NS]) == {}
    assert ch.asked == [(NS,)]
    assert (work.ch_statements, work.ch_read_rows, work.ch_read_bytes) == (0, 0, 0)
    assert work.store_parts_withheld is possible


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _answered(hidden: int, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, str]]:
    """`Server-Timing` and the ledger row's work columns of a `memory.for_file` that reads
    every namespace, over a store where each read takes `hidden` rows it does not serve."""
    ch = _StoreCH(hidden)
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    with _request() as work:
        out = await mff.handle_memory_for_file(_input(include_taken_up=True))
        timing = server_timing_header(1, narrowed=False)
    assert out.total == 0 and out.rendered == ""
    # the request's namespace, the caller's other namespaces, the taken-up ones and the
    # private notes, each read once
    assert len(ch.held) == 4, ch.held
    return timing, request_work_columns(work)


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("postgres", AUTHORITIES)
@pytest.mark.parametrize(
    "make", [*LEAVING_OUT, pytest.param(_plain, id="plain, org may hold labels")]
)
async def test_a_file_a_hidden_row_names_reads_as_one_no_row_names(
    make: Scope,
    postgres: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer, `Server-Timing` and the ledger row's columns, built by their own
    builders, are the same with and without rows the caller is not served."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    scope_of(make)
    org_labels(make is _plain)
    alone = await _answered(0, monkeypatch)
    beside = await _answered(2, monkeypatch)
    assert alone == beside
    timing, columns = alone
    assert timing == "app;dur=1"
    assert not any(k.startswith("out_ch_") for k in columns), columns
    assert columns.get("store_parts_withheld") == "true"


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("postgres", AUTHORITIES)
async def test_an_org_with_no_labelled_row_keeps_its_figures(
    postgres: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No row is hidden from any reader: `Server-Timing` keeps its `ch` part and the
    ledger row its statement figures, each of the four reads counted."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    scope_of(_plain)
    org_labels(False)
    timing, columns = await _answered(0, monkeypatch)
    assert 'ch;dur=4.0;desc="4 statements, 16 kB"' in timing, timing
    assert columns["out_ch_statements"] == "4" and columns["out_ch_read_bytes"] == "16384"
    assert "store_parts_withheld" not in columns


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("postgres", AUTHORITIES)
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_another_namespaces_links_to_the_file_leave_the_figures_as_they_are(
    possible: bool,
    postgres: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds that differ only in the links of a namespace the caller reads none of to
    the file the request names: the answer, `Server-Timing` and the ledger row's columns
    are the same. In an org with no labelled row they keep the figures of the four reads of
    `loom.memory`, and of no read of the links."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    scope_of(_plain)
    org_labels(possible)
    answered, asked = {}, {}
    for case, links in {"alone": [], "beside": _links_elsewhere(3)}.items():
        ch = _linked_repository(links, monkeypatch)
        answered[case] = await _answered(0, monkeypatch)
        # the request's namespace, and the caller's other namespaces
        asked[case] = sorted(ch.asked)
    assert asked["alone"] == asked["beside"] == sorted([(NS,), (OTHER,)])
    assert answered["alone"] == answered["beside"]
    timing, columns = answered["alone"]
    if possible:
        assert timing == "app;dur=1" and columns.get("store_parts_withheld") == "true"
    else:
        assert 'ch;dur=4.0;desc="4 statements, 16 kB"' in timing, timing
        assert columns["out_ch_statements"] == "4" and columns["out_ch_read_rows"] == "4"


MID = "00000000-0000-0000-0000-0000000000a1"
# The head of the caller's memory `k` in `NS`, which names the file, as the read at its
# identity answers it.
OWN_HEAD: dict[str, Any] = {
    "org": ORG,
    "namespace": NS,
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "mid": MID,
    "sha": "s",
    "files": [PATH],
    "tags": [],
    "status": "active",
}


def _own_link() -> dict[str, Any]:
    """A link of `OWN_HEAD`'s memory to code in the file, made from it as it is now."""
    from server.memory.app.code_link_reads import inputs_hash
    from server.memory.store import code_links

    return dict(
        code_links.link_row(
            org=ORG,
            code_namespace="code-x",
            path=PATH,
            qualified_name="f",
            namespace=NS,
            memory_id=MID,
            memory_key="k",
            agent="a",
            state="fresh",
            inputs_hash=inputs_hash("s", [PATH], "code-x", "-"),
        )
    )


async def _own_link_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_LinkCH, _StoreCH, str, dict[str, str]]:
    """A `memory.for_file` of the file the caller's own memory links to: the link table, the
    store, `Server-Timing` and the ledger row's work columns."""
    from server.memory.app import code_link_reads

    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda org, ns, tags: "code-x")
    links = _linked_repository([_own_link()], monkeypatch, heads=[OWN_HEAD])
    store = _StoreCH()
    monkeypatch.setattr(mff, "get_client", lambda: store)
    with _request() as work:
        out = await mff.handle_memory_for_file(_input(include_taken_up=True))
        timing = server_timing_header(1, narrowed=False)
    assert out.total == 0
    assert sorted(links.asked) == sorted([(NS,), (OTHER,)])
    # the four reads of `loom.memory` with the row the link reaches in the request's namespace
    assert len(store.held) == 5, store.held
    return links, store, timing, request_work_columns(work)


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_file_the_callers_own_rows_link_to_holds_its_figures_where_labels_may_be(
    possible: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's namespace links to the file, so the links read is followed by counted
    reads: the head of the memory the link is made from, at its identity, and the row it
    reaches, under the plain filter of the namespace, whose granules can hold a derived
    shadow's rows. In an org that may hold a labelled row the request holds its figures
    back, as `_linked` and the reads of `loom.memory` beside it decide by their scope and
    the org; in one that holds none it keeps the figures of both, and of no read of the
    links."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(_plain)
    org_labels(possible)
    links, store, timing, columns = await _own_link_answered(monkeypatch)
    assert links.heads_read == 1
    if possible:
        assert all(store.held), store.held
        assert timing == "app;dur=1"
        assert not any(k.startswith("out_ch_") for k in columns), columns
        assert columns.get("store_parts_withheld") == "true"
    else:
        assert 'ch;dur=6.0;desc="6 statements, 25 kB"' in timing, timing
        assert columns["out_ch_statements"] == "6" and columns["out_ch_read_rows"] == "6"
        assert "store_parts_withheld" not in columns


def _authority_holds_own_head(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres holds live memory, and of the caller's memory the head `OWN_HEAD` names, as
    a writer stores it: it answers that head to the read of the heads that hold the link's
    id, and counts the statement as the pool counts it. The statements sent."""
    from server.memory.domain.head_row import TYPED_HEAD_FIELDS
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import CONTENT_KEY, projection_row, sealed

    row = projection_row(
        org=ORG,
        namespace=NS,
        agent="a",
        memory_key="k",
        memory_id=MID,
        content_sha256="s",
        files=[PATH],
    )
    del row["value_text"]
    head = {c: row[c] for c in TYPED_HEAD_FIELDS} | {
        "row": sealed(pg_memory.slim_row(pg_memory.encode_row(row))),
        "content_key": CONTENT_KEY,
    }
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "c.memory_id = ANY(" in sql, sql
        sent.append(sql)
        request_work.note_pg_statement(1.0)
        return [head]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


@pytest.mark.usefixtures("world")
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_under_postgres_the_head_of_the_callers_link_is_read_from_the_authority(
    possible: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the head of the memory the caller's link is made from
    is the authority's: one statement of Postgres, and none of ClickHouse for it. Fails
    when that head is read from `loom.memory` in ClickHouse, which holds it as it was last
    published. The request decides its figures as under ClickHouse: held back in an org
    that may hold a labelled row, and in one that holds none those of the five reads of
    `loom.memory` and of the authority's statement."""
    scope_of(_plain)
    org_labels(possible)
    sent = _authority_holds_own_head(monkeypatch)
    links, store, timing, columns = await _own_link_answered(monkeypatch)
    assert (links.heads_read, len(sent)) == (0, 1)
    if possible:
        assert all(store.held), store.held
        assert timing == "app;dur=1"
        assert not any(k.startswith(("out_ch_", "out_pg_")) for k in columns), columns
        assert columns.get("store_parts_withheld") == "true"
    else:
        assert 'ch;dur=5.0;desc="5 statements, 20 kB"' in timing and "pg;" in timing, timing
        assert columns["out_ch_statements"] == "5" and columns["out_ch_read_rows"] == "5"
        assert columns["out_pg_statements"] == "1"
        assert "store_parts_withheld" not in columns


class _Recording:
    """Records each statement and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []


def _stored(namespace: str, label_set: int, key: str, value: str) -> str:
    """A row of `namespace` under `label_set` that names the file."""
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, files, version, label_set_id, input_namespaces) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', 'semantic', '{value}', "
        f"['{PATH}'], 1, {label_set}, {entries})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("make", "key", "merged"),
    [(_reads_a_set, "k", False), (_plain, "zz", True)],
    ids=["reads a set", "plain, parts merged"],
)
async def test_a_hidden_row_grows_the_rows_the_file_read_reads(
    make: Scope,
    key: str,
    merged: bool,
    scope_of: Callable[[Scope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the figures are held back: the statement the request's namespace is read by,
    run on clickhouse-local over the production table, answers the same row and reads more
    rows beside a shadow's row of a label set its caller does not read. Under a scope that
    reads a set of the shadow, the keys read first name the shadow's row and the merged
    read reads it; under the plain filter, once the parts merge, the shadow's row shares a
    granule with the namespace's, at another key."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(mff, "_request_trunks", lambda input: [])
    scope_of(make)
    org_labels(True)
    ch = _Recording()
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    await mff._merged_rows(_input(tags=[]), PATH, line=ServeLine())
    ((sql, params),) = ch.calls
    served = _stored(NS, 0, "k", "shared")
    hidden = _stored(naming.shadow_of(NS), 2, key, "hidden " + "h" * 4000)
    tail = ["OPTIMIZE TABLE loom.memory FINAL"] if merged else []
    answers, read = {}, {}
    for case, rows in {"alone": [served], "beside a hidden row": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read[case] = rows_read(
                sql, params, path=Path(path), setup=[ddl("memory"), *rows, *tail]
            )
        # each world inserts at its own clock time
        answers[case] = [(r["namespace"], r["memory_key"], r["value"]) for r in answer]
    assert answers["alone"] == answers["beside a hidden row"] == [(NS, "k", "shared")]
    assert read["beside a hidden row"] > read["alone"], read


def _links_of(namespace: str, n: int, prefix: str) -> str:
    """`n` links of `namespace`'s memories to code in the file, each its own symbol."""
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        f"namespace, memory_id, memory_key, state) SELECT '{ORG}', 'code-x', '{PATH}', "
        f"concat('{prefix}', toString(number)), '{namespace}', generateUUIDv4(), "
        f"concat('k', toString(number)), 'fresh' FROM numbers({n})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_another_namespaces_links_grow_the_rows_the_links_read_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the links read counts in no figure: its statement, run on clickhouse-local over
    the production table, answers the same links and reads more rows beside another
    namespace's links to the file. The table sorts by code path, then by symbol, before
    memory namespace, so the namespace term prunes no granule of the file's: each of the
    other namespace's links is read."""
    from server.memory.store import code_links

    ch = _Recording()
    monkeypatch.setattr(mff, "_request_trunks", lambda input: ["code-x"])
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    assert await mff._linked(_input(), PATH, [NS]) == {}
    ((sql, params),) = ch.calls
    others = 3000
    answers, read = {}, {}
    for case, rows in {"alone": [], "beside": [_links_of(ELSEWHERE, others, "h")]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read[case] = rows_read(
                sql,
                params,
                path=Path(path),
                setup=[ddl("memory_code_links"), _links_of(NS, 5, "f"), *rows],
            )
        answers[case] = sorted((r["namespace"], r["qualified_name"]) for r in answer)
    assert answers["alone"] == answers["beside"] == [(NS, f"f{i}") for i in range(5)]
    assert read["beside"] >= read["alone"] + others, read
