"""The held values of a document the caller's labels hide reach no part of a held list or
of a source list's `held_now`. The read of the held rows judges each row's document in
the statement (`held_items.listed`, `held_items.held_counts`), so such rows fill no page
of the list, end no run of its pages, place no cursor and add nothing to the count.

Each case runs the statements on clickhouse-local in two worlds, one without and one with
a hidden document whose held rows fill five pages of the list, and checks that both
answer alike: the items, the cursor, `held_now`, the statements sent, `Server-Timing` and
the ledger row's store figures, which the request holds back because the statements read
past the hidden rows (`documents.judged_scope`). A scope that leaves no row of the
namespace out sends the statements it sent before, with no read of `loom.documents`."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch, label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_held import HELD_LIST_MAX, KnowledgeSourceHeldInput
from server.knowledge.app import copy_freshness, source_access, source_documents, sources
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items as store
from server.knowledge.store import pg_documents
from server.observability.event_args import request_work_columns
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


def _document(home: str, uri: str, removed: list[str]) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, "
        "version, superseded_at, ingested_at, revision, reach_removed) VALUES "
        f"('acme', '{home}', '{uri}', 'Runbook', 'text', [], 50, NULL, '{HELD_AT}', 2, "
        f"{removed!r})"
    )


def _held(home: str, uri: str, rows: int, first: int) -> str:
    """`rows` held rows of the document at `uri`, at its revision, numbered from `first`."""
    return (
        "INSERT INTO loom.knowledge_held_items (org, namespace, source_uri, match_hmac, "
        "item_id, placeholder_ref, kind, source_name, revision, preview, sealed_span, state, "
        "held_at, version) "
        f"SELECT 'acme', '{home}', '{uri}', leftPad(hex(number), 64, '0'), "
        "leftPad(hex(number), 24, '0'), '0a1b2c3d', 'github_token', 'wiki', 2, "
        f"'deploy with [secret held]', 'sealed', 'held', toDateTime64('{HELD_AT}', 3), 10 "
        f"FROM numbers({first}, {rows})"
    )


def _world(path: Path, home: str, hidden: bool) -> Path:
    """The database of a world under `path`: the document at OPEN with one held value, and
    in the second world the document at HIDDEN, which carries REMOVED, with its values."""
    setup = [
        ddl("knowledge_held_items"),
        ddl("documents"),
        _document(home, OPEN, []),
        _held(home, OPEN, 1, 1),
    ]
    if hidden:
        setup += [_document(home, HIDDEN, [REMOVED]), _held(home, HIDDEN, HIDDEN_ROWS, 1000)]
    run(setup, "SELECT 1", path=path)
    return path


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, bool], Path]:
    """Each world's database, by its home namespace and whether it holds the hidden
    document; read only, so every case shares them."""
    if CLICKHOUSE is None:
        return {}
    return {
        (home, hidden): _world(tmp_path_factory.mktemp("held"), home, hidden)
        for home in ("docs", MIRROR)
        for hidden in (False, True)
    }


class _Local:
    """The store's client over a world's database: each statement's rows, its rows read
    noted on the bound work with 100 bytes a row, as the server's client notes a
    statement's summary, and the statement kept."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        rows, read = rows_read(sql, params, path=self.path)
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

    def at(self, path: Path, *, hidden: bool) -> _Local:
        """Point both stores at a world's database, `hidden` whether it holds HIDDEN."""
        client = _Local(path)
        self.documents = {OPEN: [], **({HIDDEN: [REMOVED]} if hidden else {})}
        self.monkeypatch.setattr(store, "_default_client", lambda: client)
        self.monkeypatch.setattr(documents_repo, "_default_client", lambda: client)
        return client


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


def _list() -> Any:
    held = KnowledgeSourceHeldInput(org="acme", namespace="docs", name="wiki")
    return app.handle_knowledge_source_held(held)


async def _listed(held: _Held, path: Path, *, hidden: bool) -> tuple[Any, ...]:
    """A held list in one world: its items, where its cursor reads on ('' for none), the
    statements it sent, `Server-Timing`, the ledger row's store figures and whether it
    held them back."""
    client = held.at(path, hidden=hidden)
    out, timing, ledger, withheld = await _answered(_list)
    at = app._after(out.next_cursor, app._digest(held.world.src)) if out.next_cursor else ""
    items = [i.model_dump(mode="json") for i in out.items]
    return items, at, client.sent, timing, ledger, withheld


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
    without = await _listed(held, worlds[(home, False)], hidden=False)
    assert await _listed(held, worlds[(home, True)], hidden=True) == without
    items, at, sent, timing, ledger, withheld = without
    assert [(i["source_uri"], i["revision"]) for i in items] == [(OPEN, 2)] and at == ""
    assert sum("FROM loom.knowledge_held_items FINAL" in s for s in sent) == 1
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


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
        client = held.at(worlds[("docs", hidden)], hidden=hidden)
        entries = [_Entry()]
        _, timing, ledger, withheld = await _answered(
            lambda: sources._count_held("acme", "docs", [source()], entries)  # type: ignore[arg-type]
        )
        return entries[0].sync.held_now, client.sent, timing, ledger, withheld

    without = await count(False)
    assert await count(True) == without
    held_now, sent, timing, ledger, withheld = without
    assert held_now == 1 and len(sent) == 1
    assert (timing, ledger, withheld) == ("app;dur=5", {}, True)


class _Sent:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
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
    list's page and the count read the held rows alone, as they did before."""
    client = _Sent()
    await store.listed("acme", "docs", "wiki", ("", ""), limit=201, scope=scope, ch=client)  # type: ignore[arg-type]
    await store.held_counts("acme", "docs", ["wiki"], cap=201, scope=scope, ch=client)  # type: ignore[arg-type]
    assert len(client.sent) == 2 and not any("loom.documents" in s for s in client.sent)
