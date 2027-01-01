"""The held values of a document the caller's labels hide reach no part of a held list or
of a source list's `held_now`. The read of the held rows judges each row's document in
the statement (`held_items.listed`, `held_items.held_counts`), so such rows fill no page
of the list, end no run of its pages, place no cursor and add nothing to the count.

The cases run the statements on clickhouse-local. Two worlds, one without and one with a
hidden document's held rows, answer alike: the items, the cursor, `held_now`, the
statements sent, `Server-Timing` and the ledger row's store figures, which the request
holds back because the statements read past the hidden rows (`documents.judged_scope`).
That holds where the hidden rows fill five pages of the list, and where they sit between
the readable values of a full page and the cursor it issues. A document is judged by its
newest row, a deleted one included, wherever its versions are stored, and a held value
whose document has no row keeps none. A scope that leaves no row of the namespace out
sends the statements it sent before, with no read of `loom.documents`."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch, label_scope, pg, request_work
from server.core.errors import ScopeTooLargeError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_held import HELD_LIST_MAX, KnowledgeSourceHeldInput
from server.knowledge.app import copy_freshness, source_access, source_documents, sources
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items as store
from server.knowledge.store import pg_documents
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run
from tests.unit.held_items_world import MIRROR, World, source

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

# The readers the world stands in for, as the store defines them.
REAL_LISTED = store.listed
REAL_HEAD_COLUMNS = documents_repo.head_columns
REMOVED = "legal#0:r"
TAG = "knowledge.source.held req-1"
# The document every world holds, and the one only the second holds, which sorts before it
# and whose held rows fill five pages of the list.
OPEN = "kb://acme/open.md"
HIDDEN = "kb://acme/hidden.md"
HIDDEN_ROWS = 5 * (HELD_LIST_MAX + 1)
HELD_AT = "2026-11-02 10:00:00"
STORED_AT = datetime.fromisoformat(HELD_AT)
_DATED = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def _document(
    home: str,
    uri: str,
    removed: list[str],
    *,
    version: int = 50,
    stored: str = HELD_AT,
    deleted: bool = False,
) -> str:
    """One row of the document at `uri` in its own insert, stored at `stored`, whose month
    is its partition."""
    gone = f"'{stored}'" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, "
        "version, superseded_at, ingested_at, revision, reach_removed) VALUES "
        f"('acme', '{home}', '{uri}', 'Runbook', 'text', [], {version}, {gone}, '{stored}', "
        f"2, {removed!r})"
    )


def _held(home: str, uri: str, rows: int, first: int, name: str = "wiki") -> str:
    """`rows` held rows of the document at `uri`, at its revision, numbered from `first`,
    of the source `name`."""
    return (
        "INSERT INTO loom.knowledge_held_items (org, namespace, source_uri, match_hmac, "
        "item_id, placeholder_ref, kind, source_name, revision, preview, sealed_span, state, "
        "held_at, version) "
        f"SELECT 'acme', '{home}', '{uri}', leftPad(hex(number), 64, '0'), "
        f"leftPad(hex(number), 24, '0'), '0a1b2c3d', 'github_token', '{name}', 2, "
        f"'deploy with [secret held]', 'sealed', 'held', toDateTime64('{HELD_AT}', 3), 10 "
        f"FROM numbers({first}, {rows})"
    )


def _built(path: Path, *rows: str) -> Path:
    """A database under `path` that holds `rows`, each insert its own part."""
    run([ddl("knowledge_held_items"), ddl("documents"), *rows], "SELECT 1", path=path)
    return path


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, bool], Path]:
    """Each world's database, by its home namespace and whether it holds the hidden
    document: the document at OPEN with one held value, and in the second world the
    document at HIDDEN, which carries REMOVED, with five pages of values. Read only, so
    every case shares them."""
    if CLICKHOUSE is None:
        return {}
    out = {}
    for home in ("docs", MIRROR):
        open_rows = (_document(home, OPEN, []), _held(home, OPEN, 1, 1))
        hidden_rows = (_document(home, HIDDEN, [REMOVED]), _held(home, HIDDEN, HIDDEN_ROWS, 1000))
        for hidden in (False, True):
            path = tmp_path_factory.mktemp("held")
            out[(home, hidden)] = _built(path, *open_rows, *(hidden_rows if hidden else ()))
    return out


# The documents of the world of versions, each with one held value of its own source and
# one of the source `wiki`: its newest row, stored in a later month than the row before it,
# carries REMOVED over a readable row; the reverse; deleted, carrying REMOVED over a
# readable row; deleted, carrying none over a row that carries REMOVED; and an address
# with no row.
NEWEST_HIDDEN = "kb://acme/a.md"
NEWEST_READ = "kb://acme/b.md"
DELETED_HIDDEN = "kb://acme/c.md"
DELETED_READ = "kb://acme/d.md"
NO_DOCUMENT = "kb://acme/e.md"
# The source of each document's own held value.
OWN_SOURCE = {
    NEWEST_HIDDEN: "newest-hidden",
    NEWEST_READ: "newest-read",
    DELETED_HIDDEN: "deleted-hidden",
    DELETED_READ: "deleted-read",
    NO_DOCUMENT: "no-document",
}
LATER = "2026-12-02 10:00:00"


@pytest.fixture(scope="module")
def versions(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    if CLICKHOUSE is None:
        return None
    rows = [
        _document("docs", NEWEST_HIDDEN, []),
        _document("docs", NEWEST_HIDDEN, [REMOVED], version=60, stored=LATER),
        _document("docs", NEWEST_READ, [REMOVED]),
        _document("docs", NEWEST_READ, [], version=60, stored=LATER),
        _document("docs", DELETED_HIDDEN, []),
        _document("docs", DELETED_HIDDEN, [REMOVED], version=60, stored=LATER, deleted=True),
        _document("docs", DELETED_READ, [REMOVED]),
        _document("docs", DELETED_READ, [], version=60, stored=LATER, deleted=True),
    ]
    for n, (uri, name) in enumerate(OWN_SOURCE.items()):
        rows += [_held("docs", uri, 1, 10 * n, name=name), _held("docs", uri, 1, 10 * n + 5)]
    return _built(tmp_path_factory.mktemp("versions"), *rows)


# The documents of the paged worlds: two readable ones whose values fill a page and
# begin the next, and between them, in the second world, a hidden one.
FIRST = "kb://acme/p1.md"
BETWEEN = "kb://acme/p2.md"
LAST = "kb://acme/p3.md"


@pytest.fixture(scope="module")
def paged(tmp_path_factory: pytest.TempPathFactory) -> dict[bool, Path]:
    if CLICKHOUSE is None:
        return {}
    readable = (
        _document("docs", FIRST, []),
        _held("docs", FIRST, 150, 1),
        _document("docs", LAST, []),
        _held("docs", LAST, 100, 2000),
    )
    hidden = (_document("docs", BETWEEN, [REMOVED]), _held("docs", BETWEEN, HIDDEN_ROWS, 5000))
    return {
        False: _built(tmp_path_factory.mktemp("paged"), *readable),
        True: _built(tmp_path_factory.mktemp("paged"), *readable, *hidden),
    }


class _Local:
    """The store's client over a world's database: each statement's rows, under the
    settings it is sent with, its rows read noted on the bound work with 100 bytes a row,
    as the server's client notes a statement's summary, and the statement kept. A
    statement ClickHouse refuses raises the driver's error with ClickHouse's text."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[str] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append(sql)
        try:
            rows, read = rows_read(sql, params, path=self.path, settings=settings)
        except AssertionError as e:
            raise DatabaseError(str(e)) from None
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 100 * read, "elapsed_ns": 1_000_000}
        )
        return [
            {
                k: datetime.fromisoformat(v) if isinstance(v, str) and _DATED.match(v) else v
                for k, v in r.items()
            }
            for r in rows
        ]


def _scopes(home: str) -> dict[str, LabelScope]:
    """Scopes whose condition hides a document of `home` that carries REMOVED: one of a
    reader who does not hold it, and one whose removals could not be read."""
    return {
        "leaves a removal out": LabelScope(targets=(home,), unheld={home: (REMOVED,)}),
        "removals unread": LabelScope(targets=(home,), summary_unread=True),
    }


class _Held:
    """The held op over one world's database at a time, read through the store's own
    readers: the held rows and the documents from clickhouse-local, and under the Postgres
    authority each document's committed head at the version ClickHouse holds."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, home: str, scope: LabelScope, postgres: bool
    ) -> None:
        self.monkeypatch = monkeypatch
        self.world = World().install(monkeypatch)
        self.documents: dict[str, list[str]] = {}  # each document's removals
        if home == MIRROR:
            self.world.src, self.world.mirror = source(access=MIRRORED_ACCESS), MIRROR

            async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
                return self.world.plan

            async def admitted(plan: Any, namespace: str, copies: list[tuple[str, str]]) -> Any:
                document = {"version": 50, "revision": 2, "ingested_at": STORED_AT, "tags": []}
                return [
                    Admitted(
                        m,
                        {"namespace": m, "source_uri": u},
                        {**document, "namespace": m, "source_uri": u},
                    )
                    for m, u in copies
                ]

            monkeypatch.setattr(source_access, "prepare", prepare)
            monkeypatch.setattr(source_documents, "admitted_copies", admitted)

        async def heads(
            org: str, namespace: str, uris: list[str], *, columns: Any = ()
        ) -> dict[str, pg_documents.Head]:
            request_work.note_pg_statement(1.0)
            return {
                u: pg_documents.Head(_head(u, self.documents[u]), owed=False)
                for u in uris
                if u in self.documents
            }

        async def served(org: str, ns: str, uris: Any, **_: Any) -> list[str]:
            return list(uris)

        async def scope_of(org: str, names: Any) -> LabelScope:
            assert list(names) == [home]
            return scope

        monkeypatch.setattr(pg, "enabled", lambda: postgres)
        monkeypatch.setattr(store, "listed", REAL_LISTED)
        monkeypatch.setattr(documents_repo, "head_columns", REAL_HEAD_COLUMNS)
        monkeypatch.setattr(pg_documents, "heads", heads)
        monkeypatch.setattr(copy_freshness, "served", served)
        monkeypatch.setattr(label_scope, "scope", scope_of)

    def at(self, path: Path, documents: dict[str, list[str]]) -> _Local:
        """Point both stores at a world's database, whose `documents` carry these
        removals."""
        client = _Local(path)
        self.documents = documents
        self.monkeypatch.setattr(store, "_default_client", lambda: client)
        self.monkeypatch.setattr(documents_repo, "_default_client", lambda: client)
        return client


def _documents(hidden: bool) -> dict[str, list[str]]:
    """The documents of a world of `worlds`, with their removals."""
    return {OPEN: [], **({HIDDEN: [REMOVED]} if hidden else {})}


def _head(uri: str, removed: list[str]) -> dict[str, Any]:
    """A document's committed head as `_document` stores its row."""
    return {
        "source_uri": uri,
        "version": 50,
        "superseded_at": None,
        "revision": 2,
        "title": "Runbook",
        "tags": [],
        "metadata": {},
        "label_set_id": 0,
        "reach_removed": removed,
    }


async def _answered(call: Callable[[], Awaitable[Any]]) -> tuple[Any, str, dict[str, str], bool]:
    """One call in its own HTTP request: its answer, its `Server-Timing`, the store figures
    of its ledger row (`out_ch_*`, `out_pg_*`) and whether it held them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await call()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


async def _listed(
    held: _Held, path: Path, documents: dict[str, list[str]], cursor: str = ""
) -> tuple[Any, ...]:
    """A held list in one world: its items, where its cursor reads on ('' for none), the
    cursor itself, the statements it sent, `Server-Timing`, the ledger row's store figures
    and whether it held them back."""
    client = held.at(path, documents)
    body = KnowledgeSourceHeldInput(org="acme", namespace="docs", name="wiki", cursor=cursor)
    out, timing, ledger, withheld = await _answered(lambda: app.handle_knowledge_source_held(body))
    at = app._after(out.next_cursor, app._digest(held.world.src)) if out.next_cursor else ""
    items = [i.model_dump(mode="json") for i in out.items]
    return items, at, out.next_cursor, client.sent, timing, ledger, withheld


def _alike(listed: tuple[Any, ...]) -> tuple[Any, ...]:
    """`_listed` less the cursor itself, which is sealed afresh at each call."""
    return listed[:2] + listed[3:]


@needs_clickhouse
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
@pytest.mark.parametrize("home", ["docs", MIRROR], ids=["namespace", "mirrored"])
async def test_a_hidden_documents_held_rows_fill_no_page_and_place_no_cursor(
    worlds: dict[tuple[str, bool], Path],
    monkeypatch: pytest.MonkeyPatch,
    home: str,
    scope: str,
    postgres: bool,
) -> None:
    """Fails when the list's pages count a hidden document's held rows: five pages of them
    end the run with no item and a cursor, where the world without them lists the open
    document's value and no cursor, after more statements."""
    held = _Held(monkeypatch, home=home, scope=_scopes(home)[scope], postgres=postgres)
    without = await _listed(held, worlds[(home, False)], _documents(False))
    hidden = await _listed(held, worlds[(home, True)], _documents(True))
    assert _alike(hidden) == _alike(without)
    items, at, _, sent, timing, ledger, withheld = without
    assert [(i["source_uri"], i["revision"]) for i in items] == [(OPEN, 2)] and at == ""
    assert sum("FROM loom.knowledge_held_items FINAL" in s for s in sent) == 1
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


@needs_clickhouse
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
async def test_a_full_page_issues_the_same_cursor_with_hidden_rows_between_its_values(
    paged: dict[bool, Path], monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Fails when a hidden document's held rows count toward a page: with them between the
    readable values, the first page lists fewer of those values and its cursor reads on
    from among the hidden rows. Both worlds list the first 200 readable values, issue a
    cursor at the same position, and list the rest from it."""
    held = _Held(monkeypatch, home="docs", scope=_scopes("docs")[scope], postgres=False)
    readable: dict[str, list[str]] = {FIRST: [], LAST: []}
    worlds = {False: readable, True: {**readable, BETWEEN: [REMOVED]}}
    first = {h: await _listed(held, paged[h], worlds[h]) for h in (False, True)}
    assert _alike(first[True]) == _alike(first[False])
    items, at, cursor, _, timing, ledger, withheld = first[False]
    assert [i["source_uri"] for i in items] == [FIRST] * 150 + [LAST] * 50
    assert at == (LAST, items[-1]["item_id"].rjust(64, "0"))
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)
    rest = {h: await _listed(held, paged[h], worlds[h], first[h][2]) for h in (False, True)}
    assert _alike(rest[True]) == _alike(rest[False])
    assert [i["source_uri"] for i in rest[False][0]] == [LAST] * 50 and rest[False][1] == ""


@needs_clickhouse
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
async def test_a_document_is_judged_by_its_newest_row_a_deleted_one_included(
    versions: Path, scope: str
) -> None:
    """Fails when the statements judge a document by any of its rows, or by its live rows
    alone, or keep a held value whose document has no row: the count and the page keep
    the values of the document whose newest row is readable and of the deleted one whose
    newest row is readable, and none of the others."""
    client = _Local(versions)
    hiding = _scopes("docs")[scope]
    counts = await store.held_counts(
        "acme",
        "docs",
        list(OWN_SOURCE.values()),
        cap=201,
        scope=hiding,
        ch=client,  # type: ignore[arg-type]
    )
    assert counts == {OWN_SOURCE[NEWEST_READ]: 1, OWN_SOURCE[DELETED_READ]: 1}
    rows = await store.listed(
        "acme",
        "docs",
        "wiki",
        ("", ""),
        limit=201,
        scope=hiding,
        ch=client,  # type: ignore[arg-type]
    )
    assert [r["source_uri"] for r in rows] == [NEWEST_READ, DELETED_READ]


async def _admin() -> bool:
    return True


class _Sync:
    held_now: int | None = None


class _Entry:
    def __init__(self) -> None:
        self.sync = _Sync()


@needs_clickhouse
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
async def test_held_now_counts_no_value_of_a_document_the_callers_labels_hide(
    worlds: dict[tuple[str, bool], Path], monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Fails when `held_now` counts a hidden document's values: the world that holds them
    answers the cap, 201, where the other answers 1, and the figures tell them apart."""
    held = _Held(monkeypatch, home="docs", scope=_scopes("docs")[scope], postgres=False)

    async def count(hidden: bool) -> tuple[Any, ...]:
        client = held.at(worlds[("docs", hidden)], _documents(hidden))
        entries = [_Entry()]
        _, timing, ledger, withheld = await _answered(
            lambda: sources._count_held("acme", "docs", [source()], entries, admin=_admin)  # type: ignore[arg-type]
        )
        return entries[0].sync.held_now, client.sent, timing, ledger, withheld

    without = await count(False)
    assert await count(True) == without
    held_now, sent, timing, ledger, withheld = without
    assert held_now == 1 and len(sent) == 1
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


@needs_clickhouse
@pytest.mark.parametrize("scope", ["leaves a removal out", "removals unread"])
async def test_a_read_past_its_rows_budget_refuses_the_list_and_leaves_held_now_null(
    worlds: dict[tuple[str, bool], Path], monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Fails when a statement that judges the held rows' documents runs past its rows
    budget or answers from part of its rows: ClickHouse refuses it past
    `knowledge_source_held_max_rows_to_read`, the list answers 422 `held_list_too_large`
    and lists nothing, and `held_now` is null and noted."""
    monkeypatch.setattr(settings, "knowledge_source_held_max_rows_to_read", 1)
    held = _Held(monkeypatch, home="docs", scope=_scopes("docs")[scope], postgres=False)
    with pytest.raises(ScopeTooLargeError) as refused:
        await _listed(held, worlds[("docs", False)], _documents(False))
    assert refused.value.extra == {"reason": "held_list_too_large"}
    held.at(worlds[("docs", False)], _documents(False))
    entries = [_Entry()]
    degradations.begin()
    await sources._count_held("acme", "docs", [source()], entries, admin=_admin)  # type: ignore[arg-type]
    assert entries[0].sync.held_now is None
    assert degradations.current() == [
        "knowledge.source.list: held_counts_unread (HeldScanTooLarge)"
    ]


@needs_clickhouse
async def test_a_scope_that_leaves_nothing_out_reads_under_no_rows_budget(
    worlds: dict[tuple[str, bool], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget bounds the statements that judge the documents' labels alone: under a
    scope that leaves no row of the namespace out, the list and the count answer past it."""
    monkeypatch.setattr(settings, "knowledge_source_held_max_rows_to_read", 1)
    held = _Held(monkeypatch, home="docs", scope=LabelScope(targets=("docs",)), postgres=False)
    items, at, *_ = await _listed(held, worlds[("docs", False)], _documents(False))
    assert [i["source_uri"] for i in items] == [OPEN] and at == ""
    held.at(worlds[("docs", False)], _documents(False))
    entries = [_Entry()]
    await sources._count_held("acme", "docs", [source()], entries, admin=_admin)  # type: ignore[arg-type]
    assert entries[0].sync.held_now == 1


class _Sent:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.settings: list[Any] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append(sql)
        self.settings.append(settings)
        return []


@pytest.mark.parametrize(
    "scope",
    [
        LabelScope(targets=("docs",)),
        LabelScope(targets=("docs",), shadows={"docs~derived": (8,)}),
        LabelScope(targets=("docs",), unheld={"eng": (REMOVED,)}),
    ],
    ids=["plain", "a readable shadow", "another namespace's removal"],
)
async def test_a_scope_that_hides_no_row_of_the_namespace_reads_no_document(
    scope: LabelScope,
) -> None:
    """A scope that leaves no row of the namespace out admits every document there: the
    list's page and the count read the held rows alone, as they did before, with no rows
    budget."""
    client = _Sent()
    await store.listed("acme", "docs", "wiki", ("", ""), limit=201, scope=scope, ch=client)  # type: ignore[arg-type]
    await store.held_counts("acme", "docs", ["wiki"], cap=201, scope=scope, ch=client)  # type: ignore[arg-type]
    assert len(client.sent) == 2 and not any("loom.documents" in s for s in client.sent)
    assert client.settings == [None, None]
