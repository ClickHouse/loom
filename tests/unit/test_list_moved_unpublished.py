# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A list that keeps deleted documents (`knowledge.list` with `include_superseded`, by time
or by folder, and with `deleted_only`) answers a moved document's address, while the row
a labelled write moved into the derived shadow waits on its publication to ClickHouse, as
it does once that row landed; the stale list's page is checked in
`test_stale_list_moved_address.py`.

Under the Postgres authority the two rows of a move reach ClickHouse apart: when the
write's own publication fails, the tombstone it left under the namespace can land first,
and the moved row waits for the delivery worker. Judged by ClickHouse's rows alone the
tombstone is the address's only row, so a caller who does not read the moved row's set
would be listed a deleted document where, once the row lands, the address holds nothing
for it. The lists judge such an address by the committed heads too
(`documents._moved_in`), read once a request as private work, at most
`documents.MAX_SHADOW_OWED` owed heads of the shadow.

The statements run on clickhouse-local against the production tables; the Postgres
authority's owed heads and committed heads at the moved address are stubs that note a
Postgres statement each, as the server's client does. Each list runs as an HTTP request
runs it, and its answer, every page of it by its cursor, its statements, `Server-Timing`
and ledger row are compared between the world where the moved row landed and the one
where it waits.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Collection, Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.core import naming, pg, request_work
from server.core.label_scope import LabelScope
from server.core.ttl_cache import clear_all
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import document_reads
from server.knowledge.store import documents
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    FieldBoundCH,
    KeptCH,
    LocalCH,
    RecordedCH,
    ddl,
)
from tests.unit.test_knowledge_list_store_figures import (  # noqa: F401 — the fixtures
    NS,
    ORG,
    SHADOW,
    TABLES,
    _request,
    org_labels,
    scope_of,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MOVED = "f/moved.md"
# The set the labelled write moved the document into, and another set of the shadow.
MOVED_SET, OTHER_SET = 7, 8
READS_ANOTHER_SET = LabelScope(targets=(NS,), shadows={SHADOW: (OTHER_SET,)}, org=ORG)
READS_THE_SET = LabelScope(targets=(NS,), shadows={SHADOW: (MOVED_SET,)}, org=ORG)

# Each list that keeps deleted documents, by the fields it sends beside `namespace`; one
# row a page, so a row the caller is not served would take a page and move its cursor.
LISTS: dict[str, dict[str, Any]] = {
    "by time": {"include_superseded": True},
    "folder": {"include_superseded": True, "delimiter": "/"},
    "deleted": {"deleted_only": True},
}


def _doc(
    ns: str, uri: str, version: int, day: int, *, deleted: bool = False, label: int = 0
) -> str:
    """A row of `loom.documents` written on `day` of the month, deleted then when
    `deleted`."""
    at = f"toDateTime('2026-05-{day:02d} 12:00:00', 'UTC')"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, superseded_at, ingested_at) VALUES"
        f" ('{ORG}', '{ns}', '{uri}', '{uri}', 'text', {version}, 'h-{uri}-{version}',"
        f" {label}, {at if deleted else 'NULL'}, {at})"
    )


# The namespace's own documents: two live ones and one deleted. The moved document's first
# version, live under the namespace, and the tombstone the labelled write left there.
SERVED = [
    _doc(NS, "a.md", 1, 10),
    _doc(NS, "f/kept.md", 1, 11),
    _doc(NS, "gone.md", 1, 12, deleted=True),
    _doc(NS, MOVED, 1, 13),
    _doc(NS, MOVED, 2, 14, deleted=True),
]
# The row the labelled write stored in the shadow, under `MOVED_SET`.
MOVED_ROW = _doc(SHADOW, MOVED, 2, 14, label=MOVED_SET)


# The tables a page of deleted documents reads beside the lists' own.
DELETED = ("document_removals", "decision_sources", "audit_log")


class Scanned(KeptCH):
    """`KeptCH` whose every statement notes, in the request's work, a summary of every row
    the world stores, as a scan of the namespace reads the rows its condition leaves out
    too: the request's `Server-Timing` and ledger row would tell the worlds apart unless
    it holds its store figures back. The statements sent are kept."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.stored = sum(1 for sql in setup if sql.startswith("INSERT"))
        self.sent: list[str] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[Any]:
        self.sent.append(sql)
        summary = {"read_rows": self.stored, "read_bytes": 100 * self.stored}
        request_work.note_ch_summary({**summary, "elapsed_ns": 1_000_000})
        return await super().query_all(
            sql, params, settings=kw.get("settings"), external_data=kw.get("external_data")
        )

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


@pytest.fixture
def world() -> Iterator[Any]:
    """A database of the tables the lists read, under a directory of its own each call,
    holding the shadow's moved row when `published`."""
    with tempfile.TemporaryDirectory(prefix="loom-moved-list-") as root:
        made = 0

        def make(published: bool) -> Scanned:
            nonlocal made
            made += 1
            path = Path(root) / str(made)
            path.mkdir()
            setup = ["SET enable_quantized_codec = 1", *(ddl(t) for t in (*TABLES, *DELETED))]
            return Scanned(path, *setup, *SERVED, *([MOVED_ROW] if published else []))

        yield make


@dataclasses.dataclass
class Owed:
    """What the Postgres authority's stubs were asked: the owed heads, as (the shadows one
    statement reads, the most it reads), and the addresses its committed heads were read
    at, by name."""

    pages: list[tuple[tuple[str, ...], int]] = dataclasses.field(default_factory=list)
    judged: list[tuple[str, str]] = dataclasses.field(default_factory=list)


def _authority(
    monkeypatch: pytest.MonkeyPatch, owed: Collection[str] | Mapping[str, Collection[str]]
) -> Owed:
    """The Postgres authority, whose heads of a shadow at its `owed` addresses (a list:
    SHADOW's) wait on their publication to ClickHouse: its owed heads
    (`documents.heads_owed_among`) list them, and its committed heads there
    (`documents._newest_rows`) are the tombstone under the shadow's target and the moved
    row, of `MOVED_SET` and live, under the shadow; every other address is read as
    ClickHouse holds it. Each read notes a Postgres statement in the request's work, as the
    server's client does."""
    real = documents._newest_rows
    asked = Owed()
    by_shadow = dict(owed) if isinstance(owed, Mapping) else {SHADOW: owed}
    tombstone = {
        "version": 2,
        "superseded_at": datetime(2026, 5, 14, 12),
        "label_set_id": 0,
        "reach_removed": [],
        "input_namespaces": [],
    }
    moved = {**tombstone, "superseded_at": None, "label_set_id": MOVED_SET}

    async def heads_owed_among(
        org: str, namespaces: Collection[str], *, limit: int
    ) -> list[tuple[str, str, int, bool]]:
        asked.pages.append((tuple(sorted(namespaces)), limit))
        request_work.note_pg_statement(1.0)
        listed = [
            (n, u, 3, False) for n in sorted(namespaces) for u in sorted(by_shadow.get(n, ()))
        ]
        return listed[:limit]

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *a: Any, **kw: Any
    ) -> dict[str, dict[str, Any]]:
        target = naming.target_of(namespace)
        owed_here = set(by_shadow.get(naming.shadow_of(target), ()))
        at = [u for u in uris if u in owed_here]
        asked.judged += [(namespace, u) for u in at]
        request_work.note_pg_statement(1.0)
        rest = await real(org, namespace, [u for u in uris if u not in owed_here], *a, **kw)
        row = tombstone if namespace == target else moved
        return {**rest, **{u: {**row, "source_uri": u} for u in at}}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents, "heads_owed_among", heads_owed_among)
    monkeypatch.setattr(documents, "_newest_rows", newest_rows)
    return asked


@dataclasses.dataclass(frozen=True)
class Walked:
    """Every page of a list, by its cursor, and what each reported."""

    pages: list[dict[str, Any]]
    degraded: list[list[str]]
    statements: list[list[str]]
    timing: list[str]
    ledger: list[dict[str, str]]
    pg_statements: int


async def _walk(shape: str, ch: Scanned, monkeypatch: pytest.MonkeyPatch) -> Walked:
    """Every page of a `shape` list of NS over `ch`, one row a page, each as an HTTP
    request runs it."""
    pages, degraded, statements, timing, ledger, pg_statements = [], [], [], [], [], 0
    monkeypatch.setattr(ch_mod, "_ch", ch)
    cursor = None
    for _ in range(10):
        clear_all()
        sent = len(ch.sent)
        asked = KnowledgeListInput(org=ORG, namespace=NS, limit=1, cursor=cursor, **LISTS[shape])
        with _request() as work, degradations.scoped():
            out = await document_reads.handle_knowledge_list(asked)
            timing.append(server_timing_header(1, narrowed=False))
            degraded.append(degradations.current())
        page = out.model_dump()
        cursor = page["next_cursor"]
        # A list by time's cursor is sealed anew on every answer: compared by its place.
        placed = cursor and shape == "by time"
        filters = document_reads._cursor_filters(asked)
        at = document_reads._list_position(cursor, ORG, [NS], filters=filters) if placed else cursor
        pages.append({**page, "next_cursor": at})
        statements.append(ch.sent[sent:])
        ledger.append(request_work_columns(work))
        pg_statements += work.pg_statements
        if cursor is None:
            break
    return Walked(pages, degraded, statements, timing, ledger, pg_statements)


def _listed(walked: Walked) -> list[tuple[str, str, bool]]:
    """The rows of every page: namespace, address or folder entry, and whether deleted."""
    return [
        (r["namespace"], r["source_uri"], bool(r.get("superseded")))
        for page in walked.pages
        for r in page["rows"]
    ]


@pytest.mark.parametrize("shape", sorted(LISTS))
async def test_a_list_answers_a_moved_address_alike_before_and_after_the_moved_row_lands(
    shape: str,
    world: Any,
    scope_of: Any,
    org_labels: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a caller who does not read the set a labelled write moved a document into the
    derived shadow under, fails when a list that keeps deleted documents lists the
    tombstone that write left under the namespace while the moved row waits on its
    publication to ClickHouse (or counts it under its folder): once the row lands the
    address holds nothing for that caller, so the page, its cursor, its counts, its
    statements, `Server-Timing` and ledger row would tell when a row it cannot read was
    published. The owed heads are read once a request and, like the committed heads at
    the moved address, as private work: no Postgres statement counts in the request."""
    scope_of(READS_ANOTHER_SET)
    org_labels(True)
    walked = []
    for published in (True, False):
        _authority(monkeypatch, [] if published else [MOVED])
        walked.append(await _walk(shape, world(published), monkeypatch))
    landed, waiting = walked
    assert _listed(waiting) == _listed(landed)
    assert waiting == landed
    assert landed.timing[0] == "app;dur=1"
    assert landed.pg_statements == 0
    assert (NS, MOVED, True) not in _listed(landed)


@pytest.mark.parametrize("shape", ["by time", "deleted"])
async def test_a_reader_of_the_set_is_listed_the_tombstone_while_the_moved_row_waits(
    shape: str,
    world: Any,
    scope_of: Any,
    org_labels: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who reads the moved row's set is answered what ClickHouse holds while that
    row waits, as after any write not yet published: fails when the committed heads'
    judgement leaves out the tombstone for a caller it serves the moved row."""
    scope_of(READS_THE_SET)
    org_labels(True)
    asked = _authority(monkeypatch, [MOVED])
    listed = _listed(await _walk(shape, world(False), monkeypatch))
    assert (NS, MOVED, True) in listed
    assert asked.judged


# --- the store reads ------------------------------------------------------------------

_NOW = datetime(2026, 5, 17, 12)


def _reads(ch: Any) -> dict[str, Any]:
    """Each store read that keeps deleted documents, over `ch`, by its name."""
    return {
        "list_deleted": lambda: documents.list_deleted(
            ORG, NS, window_start=_NOW - timedelta(days=30), before=None, ch=ch
        ),
        "list_with_chunk_counts": lambda: documents.list_with_chunk_counts(
            ORG, [NS], include_superseded=True, ch=ch
        ),
        "directory_entries": lambda: documents.directory_entries(
            ORG, [NS], prefix="", limit=50, include_superseded=True, ch=ch
        ),
    }


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    """The request's label scope is `scope`, in an org that may hold labelled rows."""
    from server.core import label_scope

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(scope, targets=targets)

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)


def _rows(found: Any) -> list[tuple[str, str, int]]:
    """Each row a read found: its namespace, its address or folder entry, and the
    documents the entry counts (1 for a document)."""
    return sorted(
        (r.namespace, r.entry, r.documents)
        if isinstance(r, documents.DirectoryEntry)
        else (str(r["namespace"]), str(r["source_uri"]), 1)
        for r in found
    )


def _backlog(count: int) -> list[str]:
    """`count` owed addresses beside `MOVED`, each about 100 bytes: 1,000 of them pass what
    one form field carries."""
    return sorted([MOVED, *(f"f/owed/{n:05d}-{'x' * 80}.md" for n in range(count - 1))])


@pytest.mark.parametrize("read", sorted(_reads(None)))
async def test_a_backlog_at_the_cap_binds_within_one_form_field_each(
    read: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under the Postgres authority the derived shadow can owe ClickHouse as many heads as
    the moved addresses are judged over (`MAX_SHADOW_OWED`), each where the caller reads
    the namespace's head as none. Fails when a list binds them in one parameter longer
    than a form field carries, which ClickHouse refuses ("Field value too long"), or lists
    the moved tombstone: the list answers as the one where the moved row landed."""
    _scoped(monkeypatch, READS_ANOTHER_SET)
    setup = ["SET enable_quantized_codec = 1", ddl("documents"), ddl("chunks")]
    setup += [ddl("chunk_supersessions"), *SERVED]
    (tmp_path / "landed").mkdir()
    (tmp_path / "waiting").mkdir()
    landed = FieldBoundCH(tmp_path / "landed", *setup, MOVED_ROW)
    _authority(monkeypatch, [])
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        expected = _rows(await _reads(landed)[read]())
    backlog = _backlog(documents.MAX_SHADOW_OWED)
    asked = _authority(monkeypatch, backlog)
    waiting = FieldBoundCH(tmp_path / "waiting", *setup)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        assert _rows(await _reads(waiting)[read]()) == expected
    assert asked.pages == [((SHADOW,), documents.MAX_SHADOW_OWED + 1)]
    assert sorted(uri for _, uri in asked.judged if _ == NS) == backlog


# A second namespace, whose own document at MOVED was deleted with no labelled write.
NS2 = f"{NS}-b"
SHADOW2 = naming.shadow_of(NS2)
SERVED2 = [_doc(NS2, "b.md", 1, 10), _doc(NS2, MOVED, 1, 13), _doc(NS2, MOVED, 2, 14, deleted=True)]


def _long(tag: str, count: int) -> list[str]:
    """`count` owed addresses of about 140 bytes: 500 of them pass what one form field
    carries."""
    return [f"f/owed-{tag}/{n:05d}-{'x' * 120}.md" for n in range(count)]


@pytest.mark.parametrize("read", ["list_with_chunk_counts", "directory_entries"])
async def test_a_moved_address_of_one_namespace_leaves_the_others_tombstone_listed(
    read: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A list of two namespaces, each of whose derived shadows owes ClickHouse 500 heads,
    each list longer than one form field and the two at the cap together. MOVED is owed in
    NS's shadow alone, where a labelled write moved NS's document; NS2 deleted its own
    document at MOVED with no labelled write. Fails when the owed heads of the two shadows
    are read in more than one statement, when a list binds one of them in one parameter
    longer than a form field carries, or when a namespace's moved address leaves out the
    other namespace's tombstone there, or keeps its own: the list answers as the one where
    the moved row landed, NS2's tombstone listed."""
    _scoped(monkeypatch, READS_ANOTHER_SET)
    setup = ["SET enable_quantized_codec = 1", ddl("documents"), ddl("chunks")]
    setup += [ddl("chunk_supersessions"), *SERVED, *SERVED2]
    (tmp_path / "landed").mkdir()
    (tmp_path / "waiting").mkdir()
    both = [NS, NS2]
    reads = {
        "list_with_chunk_counts": lambda ch: documents.list_with_chunk_counts(
            ORG, both, include_superseded=True, ch=ch
        ),
        "directory_entries": lambda ch: documents.directory_entries(
            ORG, both, prefix="", limit=50, include_superseded=True, ch=ch
        ),
    }
    _authority(monkeypatch, {})
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        expected = _rows(await reads[read](FieldBoundCH(tmp_path / "landed", *setup, MOVED_ROW)))
    owed = {SHADOW: sorted([MOVED, *_long("a", 499)]), SHADOW2: _long("b", 500)}
    asked = _authority(monkeypatch, owed)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        assert _rows(await reads[read](FieldBoundCH(tmp_path / "waiting", *setup))) == expected
    assert asked.pages == [(tuple(sorted((SHADOW, SHADOW2))), documents.MAX_SHADOW_OWED + 1)]
    if read == "list_with_chunk_counts":
        assert (NS2, MOVED, 1) in expected and (NS, MOVED, 1) not in expected
    else:
        assert (NS2, "f/", 1) in expected and (NS, "f/", 1) in expected


@pytest.mark.parametrize("read", ["list_with_chunk_counts", "directory_entries"])
@pytest.mark.parametrize("count", [1, 200])
async def test_a_list_of_many_namespaces_reads_their_owed_heads_in_one_statement(
    read: str, count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list of `count` namespaces, no head of their shadows owed. Fails when it sends
    Postgres more than one statement, one a shadow, or binds the moved addresses in more
    than two lists, a term a namespace: the owed heads of every shadow are read at once,
    and the statement's moved term does not grow with the namespaces it lists."""
    names = [NS, *(f"{NS}-{n:03d}" for n in range(count - 1))]
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    _scoped(monkeypatch, READS_ANOTHER_SET)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = RecordedCH(ddl("documents"), ddl("chunks"), ddl("chunk_supersessions"), *SERVED)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        if read == "list_with_chunk_counts":
            await documents.list_with_chunk_counts(ORG, names, include_superseded=True, ch=ch)
        else:
            await documents.directory_entries(
                ORG, names, prefix="", limit=50, include_superseded=True, ch=ch
            )
    assert len(sent) == 1 and "knowledge_deliveries" in sent[0][0]
    assert sent[0][1][1] == sorted(naming.shadow_of(n) for n in names)
    params = ch.answers[0][1]
    assert {p: v for p, v in params.items() if p.startswith("jd_moved")} == {
        "jd_moved": [],
        "jd_moved_at": [],
    }


async def test_the_owed_heads_read_each_namespaces_key_range_in_order_to_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the owed-heads statement filters the namespaces with `= ANY`, which
    Postgres 16 reads as no ordered range of the deliveries' key, so its `LIMIT` stops
    bounding the read under a backlog, or sorts its answer, which reads every namespace's
    range to the limit first: each namespace takes a lateral read of its own range in
    address order to the limit, the same limit stops the read over them all, and the rows
    are sorted by (namespace, address) once read. A name Postgres cannot store is not
    asked."""
    from server.knowledge.store import pg_documents

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return [
            {"namespace": SHADOW, "source_uri": MOVED, "revision": 2, "deleted": False},
            {"namespace": SHADOW2, "source_uri": MOVED, "revision": 3, "deleted": True},
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    heads = await pg_documents.owed_heads_among(ORG, [SHADOW, SHADOW2, "x\x00"], limit=7)
    assert SHADOW2 < SHADOW
    assert heads == [(SHADOW2, MOVED, 3, True), (SHADOW, MOVED, 2, False)]
    ((sql, args),) = sent
    assert args == (ORG, sorted([SHADOW, SHADOW2]), 7)
    flat = " ".join(sql.split())
    assert "= ANY" not in flat
    assert flat.startswith(
        "SELECT o.namespace, o.source_uri, o.revision, o.deleted"
        " FROM unnest($2::text[]) AS n(namespace) CROSS JOIN LATERAL ("
    )
    assert (
        "WHERE d.org = (SELECT $1::text) AND d.namespace = n.namespace"
        " ORDER BY d.source_uri LIMIT $3) o"
    ) in flat
    assert flat.endswith("ORDER BY d.source_uri LIMIT $3) o LIMIT $3")
    assert "ORDER BY o." not in flat


@pytest.mark.parametrize("read", sorted(_reads(None)))
async def test_a_backlog_past_the_cap_fails_the_lists_read_once(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One owed head of the derived shadow past `MAX_SHADOW_OWED`. Fails when a list
    answers from a part of the owed heads, which could list a moved document's tombstone,
    fails otherwise than as a store that cannot answer now (503 `BACKEND_UNAVAILABLE`,
    reason `shadow_owed_too_many`), or reads the owed heads again for a second list of
    the request; no head is judged."""
    from server.core.errors import BackendUnavailableError

    _scoped(monkeypatch, READS_ANOTHER_SET)
    asked = _authority(monkeypatch, _backlog(documents.MAX_SHADOW_OWED + 1))
    ch = LocalCH(ddl("documents"), ddl("chunks"), ddl("chunk_supersessions"), *SERVED)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        for _ in range(2):
            with pytest.raises(BackendUnavailableError) as refused:
                await _reads(ch)[read]()
            assert refused.value.extra["reason"] == "shadow_owed_too_many"
            assert refused.value.status_code == 503
    assert (asked.pages, asked.judged) == ([((SHADOW,), documents.MAX_SHADOW_OWED + 1)], [])


@pytest.mark.parametrize("read", sorted(_reads(None)))
async def test_under_clickhouse_the_lists_bind_no_moved_addresses(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the ClickHouse authority a write lands before it answers, so no moved row
    waits on its publication. Fails when a list reads the shadow's owed heads there, or
    binds the moved addresses' term, which can never hold: the deployment decides it is
    left out, never a row."""
    _scoped(monkeypatch, READS_ANOTHER_SET)
    asked = _authority(monkeypatch, [MOVED])
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordedCH(ddl("documents"), ddl("chunks"), ddl("chunk_supersessions"), *SERVED)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        await _reads(ch)[read]()
    assert ch.answers and "jd_shadows" in ch.answers[0][0]
    for sql, params, _ in ch.answers:
        assert "jd_moved" not in sql and not any(p.startswith("jd_moved") for p in params)
    assert (asked.pages, asked.judged) == ([], [])


@pytest.mark.parametrize(
    "error", [pg.PostgresUnavailableError, pg.PgPoolBusyError], ids=["unavailable", "busy"]
)
@pytest.mark.parametrize("first", ["read", "said"], ids=["found here", "found before"])
async def test_an_authority_that_does_not_answer_fails_the_lists_asked_once(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception], first: str
) -> None:
    """Under the Postgres authority, fails when a list that keeps deleted documents answers
    from ClickHouse's rows alone while the shadow's owed heads could not be read, which
    lists the tombstone of a move whose row waits on its publication; when each list of
    one request asks the authority again, or asks it at all once another read of the
    request found it not answering (`documents.authority_unanswered`)."""
    asked: list[tuple[str, ...]] = []

    async def heads_owed_among(
        org: str, namespaces: Collection[str], *, limit: int
    ) -> list[tuple[str, str, int, bool]]:
        asked.append(tuple(namespaces))
        raise error("Postgres did not answer")

    _scoped(monkeypatch, READS_ANOTHER_SET)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents, "heads_owed_among", heads_owed_among)
    ch = LocalCH(ddl("documents"), ddl("chunks"), ddl("chunk_supersessions"), *SERVED)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        if first == "said":
            documents.authority_unanswered(ORG, NS, error("Postgres did not answer"))
        for call in _reads(ch).values():
            with pytest.raises(error):
                await call()
    assert asked == ([(SHADOW,)] if first == "read" else [])
