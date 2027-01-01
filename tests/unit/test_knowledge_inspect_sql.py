"""knowledge.inspect's statements, run on clickhouse-local against the real tables.

One namespace holds a document written twice (an older row of it collapses under
FINAL, its first version's chunks retired), a PDF with a query string in its URI, a
deleted document, a site URI whose host is not an extension, a document with no chunks,
one embedded under another model, one with two live versions and one unembedded chunk;
another namespace holds a document that must not be counted. Decision rows cite the
documents' sections, one through a longer URI that starts with a shorter one's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.domain.screen import HELD_UNEMBEDDED
from server.knowledge.store import inspect as store
from server.memory.store.document_decisions import decisions_by_document
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, LocalCH, ddl, run
from tests.unit.test_knowledge_inspect_ingest_sql import _job

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"


def _doc(uri: str, version: int, **kw: Any) -> str:
    cols = {
        "org": "'o'",
        "namespace": f"'{kw.pop('ns', 'ns')}'",
        "source_uri": f"'{uri}'",
        "title": f"'{uri} title'",
        "content": "'text'",
        "version": str(version),
        "ingested_at": f"toDateTime('2026-01-0{version} 00:00:00')",
        **{k: f"'{v}'" if isinstance(v, str) else str(v) for k, v in kw.items()},
    }
    return f"INSERT INTO loom.documents ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


def _chunk(
    uri: str,
    version: int,
    idx: int,
    text: str,
    *,
    model: str = MODEL,
    dim: int = 3072,
    keys: str = "[]",
    error: str = "",
) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version, "
        f"embedding_model, embedding_dim, embedding, keys, embed_last_error) VALUES ('o', 'ns', "
        f"'{uri}', {idx}, '{text}', {version}, '{model}', {dim}, "
        f"arrayWithConstant(3072, toBFloat16(0)), {keys}, '{error}')"
    )


# A document knowledge.ingest published as revision 2 (chunk version 6, with keys). Its
# version 5 chunks are still live (an insert it could not confirm), and version 7 is an
# attempt that never published: retired, numbered by no revision.
INGEST = "files/report.pdf"


SETUP = [
    "SET enable_quantized_codec = 1",
    ddl("documents"),
    ddl("chunks"),
    ddl("chunk_supersessions"),
    _doc("docs/a.md", 1),
    _doc("docs/a.md", 2, revision=2),
    _doc(
        INGEST,
        6,
        revision=2,
        format="pdf",
        blob_content_type="application/pdf",
        ingestion_id="job-1",
        parser="ref/1",
        artifact_sha256="a" * 64,
    ),
    _doc(
        "https://x.example/r/report.pdf?dl=1",
        3,
        blob_content_type="application/pdf",
        original_filename="report.pdf",
    ),
    _doc("gdrive://abc", 1, superseded_at="2026-01-05 00:00:00"),
    _doc("https://example.com", 1),
    _doc("docs/empty.md", 1),
    _doc("docs/old.md", 1),
    _doc("docs/twice.md", 4),
    _doc("docs/elsewhere.md", 1, ns="other"),
    # Under the server's model, but with no vector: unembedded, not under another model.
    _doc("docs/flat.md", 1),
    # A deleted document that extends docs/a.md with '#'.
    _doc("docs/a.md#v2", 1, superseded_at="2026-01-05 00:00:00"),
    _chunk("docs/a.md", 1, 0, "first text"),
    _chunk("docs/a.md", 2, 0, "0123456789"),
    _chunk("docs/a.md", 2, 1, "x" * 30),
    _chunk("docs/a.md", 2, 2, "abc", dim=0),
    _chunk("https://x.example/r/report.pdf?dl=1", 3, 0, "pdf text"),
    _chunk("https://example.com", 1, 0, "site"),
    # The deleted document's chunk, retired with it.
    _chunk("gdrive://abc", 1, 0, "drive text"),
    # A held value's placeholder: no vector on purpose, so neither embedded nor unembedded.
    _chunk("https://example.com", 1, 1, "held", dim=0, error=HELD_UNEMBEDDED),
    _chunk("docs/old.md", 1, 0, "old model", model="embed-old"),
    _chunk("docs/twice.md", 1, 0, "one"),
    _chunk("docs/twice.md", 4, 0, "two"),
    _chunk("docs/flat.md", 1, 0, "flat", dim=0),
    _chunk(INGEST, 5, 0, "Sheet1 v1", keys="['Sheet1']"),
    _chunk(INGEST, 6, 0, "Sheet1 v2", keys="['Sheet1']"),
    _chunk(INGEST, 7, 0, "Sheet1 v3", keys="['Sheet1']"),
    "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
    "doc_version, superseded_at) VALUES ('o', 'ns', 'embed-a', 'docs/a.md', 1, now()), "
    "('o', 'ns', 'embed-a', 'docs/a.md', 1, now()), ('o', 'ns', 'embed-a', 'gdrive://abc', 1, now()), "
    f"('o', 'ns', 'embed-a', '{INGEST}', 7, now())",
]


class _Local:
    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(SETUP, sql, params)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = run(SETUP, sql, params)
        return rows[0] if rows else None


def _go(coro: Any) -> Any:
    return asyncio.run(coro)


def test_documents_group_by_format_and_scheme_under_final() -> None:
    rows = _go(store.document_groups("o", "ns", ch=_Local()))
    got = {(r["doc_format"], r["source_scheme"]): (int(r["live"]), int(r["deleted"])) for r in rows}
    assert got == {
        (".md", "(none)"): (5, 1),  # docs/a.md once, despite its two rows
        ("pdf", "(none)"): (1, 0),  # the row's own format before its content type
        ("application/pdf", "https"): (1, 0),
        ("(none)", "gdrive"): (0, 1),
        ("(none)", "https"): (1, 0),  # the host's ".com" is not an extension
    }


def test_a_synced_document_counts_under_the_format_its_source_converted() -> None:
    # A source sync writes through knowledge.upsert, which sets no `format`; it records the
    # converted format in the row's metadata. A recording's URI has no extension.
    meet = "https://meet.googleapis.com/v2/conferenceRecords/abc"
    rows = run(
        [
            ddl("documents"),
            _doc(meet, 1, metadata='{"ingested_format":"transcript"}'),
            _doc("gdrive://doc/1", 1, metadata='{"ingested_format":"markdown"}'),
            _doc("files/own.pdf", 1, format="pdf", metadata='{"ingested_format":"markdown"}'),
            _doc(
                "gdrive://file/2",
                1,
                blob_content_type="application/pdf",
                metadata='{"ingested_format":"pdf"}',
            ),
        ],
        f"SELECT source_uri, {store.FORMAT_SQL} AS f FROM loom.documents FINAL ORDER BY source_uri",
    )
    assert {r["source_uri"]: r["f"] for r in rows} == {
        meet: "transcript",
        "gdrive://doc/1": "markdown",
        "files/own.pdf": "pdf",  # the row's own format first
        "gdrive://file/2": "pdf",  # a synced upload: the converted format before its type
    }


def test_revisions_come_from_the_rows() -> None:
    rows = _go(store.document_groups("o", "ns", ch=_Local()))
    # docs/a.md and the ingested document are each at revision 2; the rest are unnumbered.
    assert sum(int(r["earlier_revisions"]) for r in rows) == 2
    assert sum(int(r["unnumbered"]) for r in rows) == 8


def test_retired_versions_count_each_document_version_once() -> None:
    # docs/a.md's first version, the deleted gdrive document's, and the ingest attempt
    # that never published, which no revision numbers.
    assert _go(store.retired_versions("o", "ns", ch=_Local())) == 3
    assert _go(store.document_retired_versions("o", "ns", [INGEST], ch=_Local())) == {
        ("ns", INGEST): 1
    }
    assert _go(store.document_retired_versions("o", "ns", ["docs/a.md", "x"], ch=_Local())) == {
        ("ns", "docs/a.md"): 1
    }


def test_chunk_models_count_live_and_embedded_chunks() -> None:
    rows = _go(store.chunk_models("o", "ns", ch=_Local()))
    assert {r["model"]: (int(r["live"]), int(r["embedded"]), int(r["held"])) for r in rows} == {
        MODEL: (11, 8, 1),
        "embed-old": (1, 1, 0),
    }


@pytest.mark.parametrize("nulls", [False, True])
def test_chunk_health_names_the_documents_search_cannot_serve(nulls: bool) -> None:
    class _Nulls(_Local):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
            return run(["SET join_use_nulls = 1", *SETUP], sql, params)

    h = _go(store.chunk_health("o", "ns", MODEL, ch=_Nulls() if nulls else _Local()))
    assert int(h["live_docs"]) == 8
    assert (int(h["without_chunks"]), h["without_chunks_uris"]) == (1, ["docs/empty.md"])
    assert int(h["unembedded"]) == 2
    assert sorted(h["unembedded_uris"]) == ["docs/a.md", "docs/flat.md"]
    # docs/flat.md has no searchable chunk, but its chunk is under the server's model.
    assert (int(h["other_model"]), h["other_model_uris"]) == (1, ["docs/old.md"])
    assert int(h["mixed_versions"]) == 2
    assert sorted(h["mixed_versions_uris"]) == ["docs/twice.md", INGEST]
    # The ingested document is named apart, for its knowledge.ingest remedy.
    assert (int(h["mixed_versions_ingested"]), h["mixed_versions_ingested_uris"]) == (1, [INGEST])
    assert int(h["without_chunks_ingested"]) == 0 and h["other_model_ingested_uris"] == []


def test_newest_documents_are_the_live_ones_newest_first() -> None:
    rows = _go(store.newest_documents("o", "ns", limit=3, ch=_Local()))
    assert [(r["source_uri"], int(r["version"])) for r in rows] == [
        (INGEST, 6),
        ("docs/twice.md", 4),
        ("https://x.example/r/report.pdf?dl=1", 3),
    ]
    ingested, _, pdf = rows
    assert (ingested["doc_format"], int(ingested["revision"]), ingested["ingestion_id"]) == (
        "pdf",
        2,
        "job-1",
    )
    assert pdf["doc_format"] == "application/pdf" and pdf["source_scheme"] == "https"
    assert (int(pdf["revision"]), pdf["ingestion_id"]) == (0, "")


def test_newest_documents_fill_their_page_past_the_rows_left_out() -> None:
    """Fails when the rows a term leaves out take places of the page: a listing of the
    newest three would then hold fewer than three while older documents are live."""

    def exclude(params: dict[str, Any]) -> str:
        params["left_out"] = [INGEST, "docs/twice.md"]
        return "NOT has({left_out:Array(String)}, source_uri)"

    whole = _go(store.newest_documents("o", "ns", limit=5, ch=_Local()))
    rows = _go(store.newest_documents("o", "ns", limit=3, exclude=exclude, ch=_Local()))
    assert [r["source_uri"] for r in whole[:2]] == [INGEST, "docs/twice.md"]
    assert [r["source_uri"] for r in rows] == [r["source_uri"] for r in whole[2:5]]
    none = _go(store.newest_documents("o", "ns", limit=3, exclude=lambda _p: "", ch=_Local()))
    assert none == whole[:3]


_SHADOW = "ns~derived"
_MOVED = "docs/moved.md"


def _reads(monkeypatch: pytest.MonkeyPatch, *sets: int, kept: frozenset[int] = frozenset()) -> None:
    """The request reads the namespace and the shadow's label `sets`, in an org that may
    hold labelled rows; the loader found the shadow's `kept` sets, other people's kept
    versions, which it does not read."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        found = {_SHADOW: frozenset(sets) | kept} if kept else {}
        return LabelScope(
            targets=targets,
            shadows={_SHADOW: sets},
            loaded=found,
            kept={_SHADOW: kept} if kept else {},
        )

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)


def test_one_document_is_the_newest_live_row_the_reader_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled write over an unlabelled document leaves the target's tombstone beside
    the derived shadow's live row at one address. Fails when the read answers whichever row
    it meets first: a reader of the label would be told the document is deleted. Fails too
    when a reader who does not read the label is answered the tombstone while the shadow's
    row outranks it, live or deleted after it: the address holds nothing for that reader,
    as one that never held a document. A deleted row of the shadow older than the
    tombstone leaves the tombstone to answer, and so does the tombstone alone."""
    from server.core import naming

    assert naming.shadow_of("ns") == _SHADOW
    tombstone = _doc(_MOVED, 3, superseded_at="2026-01-05 00:00:00")
    live = _doc(_MOVED, 2, ns=_SHADOW, label_set_id=7)
    deleted = _doc(_MOVED, 2, ns=_SHADOW, label_set_id=7, superseded_at="2026-01-04 00:00:00")
    gone_after = _doc(_MOVED, 4, ns=_SHADOW, label_set_id=7, superseded_at="2026-01-06 00:00:00")

    def one(*rows: str) -> list[tuple[int, bool]]:
        found = _go(store.one_document("o", "ns", _MOVED, ch=LocalCH(ddl("documents"), *rows)))
        return [(int(r["version"]), r["superseded_at"] is None) for r in found]

    _reads(monkeypatch, 7)
    assert one(tombstone, live) == [(2, True)]
    assert one(tombstone, deleted) == [(3, False)]
    assert one(tombstone, gone_after) == [(4, False)]
    _reads(monkeypatch, 8)
    assert one(tombstone, live) == one(tombstone, gone_after) == one() == []
    assert one(tombstone, deleted) == one(tombstone) == [(3, False)]


# The moved document's last job, which failed for its format, ended before the labelled
# write moved the document: recent, because the jobs table expires old rows.
_JOB_AT = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
_MOVED_AT = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")


# The row the labelled write published in the shadow.
_MOVED_ROW = _doc(
    f"docs/a.md#{_MOVED}", 2, ns=_SHADOW, revision=3, label_set_id=7, ingested_at=_MOVED_AT
)


def _moved_world(moved: bool, *, published: bool = True) -> list[str]:
    """A namespace with one live document and the moved address's last job, and, when
    `moved`, a document a labelled write moved into the derived shadow under set 7 after
    that job ended: its tombstone under the namespace at its second revision, its first
    version's chunks retired by that tombstone, a chunk of another version left live
    below it that nothing retired, and, when `published`, the row that write published in
    the shadow."""
    at = {"created_at": _JOB_AT, "updated_at": _JOB_AT, "next_attempt_at": _JOB_AT}
    rows = [
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("knowledge_ingestions"),
        ddl("knowledge_ingest_cancels"),
        _doc("docs/a.md", 1),
        _chunk("docs/a.md", 1, 0, "kept"),
        _job(f"docs/a.md#{_MOVED}", 1, "failed", age_s=0, error_code="format_unavailable", **at),
    ]
    if moved:
        rows += [
            _doc(f"docs/a.md#{_MOVED}", 1, revision=1),
            _doc(f"docs/a.md#{_MOVED}", 3, revision=2, superseded_at=_MOVED_AT),
            _chunk(f"docs/a.md#{_MOVED}", 1, 0, "moved"),
            _chunk(f"docs/a.md#{_MOVED}", 2, 0, "left below"),
            "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
            f"doc_version, superseded_at) VALUES ('o', 'ns', '{MODEL}', 'docs/a.md#{_MOVED}', "
            "1, now())",
        ]
    if moved and published:
        rows.append(_MOVED_ROW)
    return rows


def _report(moved: bool, *, published: bool = True, ch: Any = None) -> dict[str, Any]:
    """What the namespace reports of its documents, their retired versions, the documents
    that extend docs/a.md, its live chunks and its sources' jobs, in the world `moved` and
    `published` pick, read through `ch` when given."""
    ch = ch or LocalCH(*_moved_world(moved, published=published))
    jobs = {"lease_s": 120.0, "cancels": []}
    return {
        "groups": _go(store.document_groups("o", "ns", ch=ch)),
        "retired": _go(store.retired_versions("o", "ns", ch=ch)),
        "longer": _go(store.longer_document_uris("o", "ns", ["docs/a.md"], ch=ch)),
        "chunks": _go(store.chunk_models("o", "ns", ch=ch)),
        "ingestion": _go(store.ingestion_health("o", "ns", ch=ch, **jobs)),
        "without_document": _go(store.sources_without_document("o", "ns", limit=5, ch=ch, **jobs)),
        "format_unavailable": _go(store.format_unavailable_sources("o", "ns", ch=ch, **jobs)),
    }


def test_a_moved_documents_tombstone_counts_nowhere_for_a_reader_of_no_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace's report, read by a request that does not read the set a
    labelled write moved a document into the derived shadow under, counts the tombstone
    that write left under the namespace, its revisions, the chunks it retired or the
    chunks left live below it, names it among the documents that extend a listed one, or
    takes it for a write that replaced its source's failed job: the report differs from
    the one of a namespace where the address never held a document, its job alone. A
    reader of the set counts the moved document live, the tombstone deleted and the chunk
    below it live, and the labelled write as one that replaced the failed job, as before."""
    _reads(monkeypatch, 8)
    empty = _report(False)
    assert [r["source_uri"] for r in empty["format_unavailable"]] == [f"docs/a.md#{_MOVED}"]
    assert _report(True) == empty
    _reads(monkeypatch, 7)
    got = _report(True)
    assert [
        (int(g["live"]), int(g["deleted"]), int(g["earlier_revisions"])) for g in got["groups"]
    ] == [(2, 1, 3)]
    assert (got["retired"], got["longer"]) == (1, [f"docs/a.md#{_MOVED}"])
    assert [(c["model"], int(c["live"])) for c in got["chunks"]] == [(MODEL, 2)]
    assert (got["without_document"], got["format_unavailable"]) == ([], [])


@pytest.mark.parametrize("sets", [(), (7,)], ids=["reads no set", "reads another set"])
def test_a_kept_version_the_reader_does_not_read_leaves_the_tombstone_to_answer(
    monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...]
) -> None:
    """The shadow's newest row at an address is another person's kept version (set 9),
    which the request does not read, newer than the namespace's tombstone there. Fails
    when that row outranks the tombstone for this reader: a kept version decides nothing
    for a reader who does not read it, as a restore judges it, so the shared document's
    tombstone still answers the one-document read and counts among the deleted
    documents."""
    world = [
        ddl("documents"),
        _doc("docs/a.md", 1),
        _doc(_MOVED, 3, superseded_at="2026-01-05 00:00:00"),
        _doc(_MOVED, 4, ns=_SHADOW, label_set_id=9),
    ]
    _reads(monkeypatch, *sets, kept=frozenset({9}))
    ch = LocalCH(*world)
    one = _go(store.one_document("o", "ns", _MOVED, ch=ch))
    assert [(int(r["version"]), r["superseded_at"] is None) for r in one] == [(3, False)]
    groups = _go(store.document_groups("o", "ns", ch=ch))
    assert [(int(g["live"]), int(g["deleted"])) for g in groups] == [(1, 1)]


_ADDRESS = f"docs/a.md#{_MOVED}"
# Before the address's last job ended.
_BEFORE_JOB = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")


def _jobs(*rows: str) -> dict[str, Any]:
    """The job reads of a namespace whose one source, `_ADDRESS`, has the last job of
    `_moved_world`, failed for its format, with the document rows `rows`."""
    at = {"created_at": _JOB_AT, "updated_at": _JOB_AT, "next_attempt_at": _JOB_AT}
    ch = LocalCH(
        ddl("documents"),
        ddl("knowledge_ingestions"),
        ddl("knowledge_ingest_cancels"),
        _job(_ADDRESS, 1, "failed", age_s=0, error_code="format_unavailable", **at),
        *rows,
    )
    jobs = {"lease_s": 120.0, "cancels": []}
    return {
        "ingestion": _go(store.ingestion_health("o", "ns", ch=ch, **jobs)),
        "listed": _go(store.source_jobs("o", "ns", [_ADDRESS], ch=ch, **jobs)),
        "without_document": _go(store.sources_without_document("o", "ns", limit=5, ch=ch, **jobs)),
        "format_unavailable": _go(store.format_unavailable_sources("o", "ns", ch=ch, **jobs)),
    }


@pytest.mark.parametrize("world", ["moved", "kept"])
def test_a_source_counts_once_by_the_row_its_reader_is_served_at_its_address(
    monkeypatch: pytest.MonkeyPatch, world: str
) -> None:
    """A reader of both names at an address reads two document rows there: for a reader
    of set 7, the tombstone a labelled write left under the namespace and the row it moved
    into the derived shadow; for the person who kept a version of a shared document, the
    shared one and theirs. Fails when the job reads join the source's jobs to each row:
    the source counts twice among the sources, the replaced ones, the job states and the
    checks, and its jobs are listed twice. The jobs are judged by the one row the reader
    is served there, the live one, else the newer, so each read answers as at the address
    holding that row alone. A reader of one name is answered as before: by the shared
    document alone, or, at the moved address, as at one that never held a document."""
    if world == "moved":
        served = _MOVED_ROW
        other = _doc(_ADDRESS, 3, revision=2, superseded_at=_MOVED_AT)
        one_name = ()
        _reads(monkeypatch, 8)
    else:
        served = _doc(_ADDRESS, 4, ns=_SHADOW, revision=2, label_set_id=9, ingested_at=_MOVED_AT)
        other = _doc(_ADDRESS, 2, revision=1, ingested_at=_BEFORE_JOB)
        one_name = (other,)
        _reads(monkeypatch, kept=frozenset({9}))
    assert _jobs(served, other) == _jobs(*one_name)
    if world == "moved":
        _reads(monkeypatch, 7)
    else:
        _reads(monkeypatch, 9, kept=frozenset({9}))
    alone, both = _jobs(served), _jobs(served, other)
    health = alone["ingestion"]
    assert (int(health["sources"]), int(health["replaced"]), int(health["failed"])) == (1, 1, 1)
    assert both == alone


@dataclass
class _Owed:
    """What the stubs of `_moved_row_owed` were asked: each read of a name's owed heads,
    as (name, limit), and at addresses, as (name, addresses), and the addresses each label
    read of the shadow judged, in order."""

    pages: list[tuple[str, int]] = field(default_factory=list)
    at: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    judged: list[str] = field(default_factory=list)


def _moved_row_owed(
    monkeypatch: pytest.MonkeyPatch,
    addresses: Sequence[str] = (_ADDRESS,),
    *,
    label_set: int = 7,
    version: int = 2,
    entries: Sequence[str] = (),
) -> _Owed:
    """The Postgres authority's heads where the rows a labelled write moved into the
    derived shadow wait on their publication to ClickHouse after the tombstones the write
    left under the namespace landed there (`_moved_world` with `published` False): the
    shadow's owed heads list `addresses` (`documents.heads_owed_in`, in address order and
    at most `limit`; `documents.heads_owed_at`), and the label reads of each
    (`documents._newest_rows`) answer the tombstone under the namespace, at version 3, and
    the owed row under the shadow, live, of `label_set` and its `entries` at `version`.
    Each read notes in
    the request's work what the server's clients note of a statement
    (`request_work.note_pg_statement`, `note_ch_summary`), its figures growing with the
    heads it answers."""
    from server.core import request_work
    from server.knowledge.store import documents as documents_store

    owed = {
        "version": version,
        "superseded_at": None,
        "label_set_id": label_set,
        "reach_removed": [],
        "input_namespaces": list(entries),
    }
    # The namespace's tombstone carries no label.
    tombstone = {
        **owed,
        "version": 3,
        "superseded_at": datetime(2026, 1, 5),
        "label_set_id": 0,
        "input_namespaces": [],
    }
    listed = sorted(addresses)
    asked = _Owed()

    def noted(answered: int, *, ch: bool = False) -> None:
        request_work.note_pg_statement(1.0 + answered)
        if ch:
            summary = {"read_rows": answered, "read_bytes": 100 * answered, "elapsed_ns": 1000}
            request_work.note_ch_summary(summary)

    async def heads_owed_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
        asked.pages.append((namespace, limit))
        page = [(u, 3, False) for u in listed][:limit] if namespace == _SHADOW else []
        noted(len(page))
        return page

    async def heads_owed_at(org: str, namespace: str, uris: Collection[str]) -> set[str]:
        asked.at.append((namespace, tuple(sorted(uris))))
        found = set(uris) & set(listed) if namespace == _SHADOW else set()
        noted(len(found))
        return found

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        if namespace == _SHADOW:
            asked.judged += uris
        row = tombstone if namespace == "ns" else owed
        found = {u: {**row, "source_uri": u} for u in uris if u in listed}
        noted(len(found), ch=True)
        return found

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents_store, "heads_owed_in", heads_owed_in)
    monkeypatch.setattr(documents_store, "heads_owed_at", heads_owed_at)
    monkeypatch.setattr(documents_store, "_newest_rows", newest_rows)
    return asked


def test_a_moved_documents_tombstone_counts_nowhere_while_the_moved_row_waits_on_its_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the row a labelled write moved into the derived shadow
    can wait on its publication to ClickHouse after the tombstone the write left under the
    namespace landed there: the write's own publication failed, and the delivery worker
    has not published its row yet. Fails when the report, read by a request that does not
    read set 7, judges the tombstone by ClickHouse's rows alone, which hold no row of the
    shadow at the address yet: it names the tombstone among the longer addresses, counts
    the chunk left below it and takes it for a write that replaced the address's failed
    job, where the writes, which read the committed heads too (`documents.moved_away`),
    find the address empty. The report is the one of the namespace where the address
    never held a document, and so is the one-document read, which reads the head at its
    address alone."""
    _reads(monkeypatch, 8)
    empty = _report(False)
    asked = _moved_row_owed(monkeypatch)
    assert _report(True, published=False) == empty
    assert {name for name, _ in asked.pages} == {_SHADOW}
    ch = LocalCH(*_moved_world(True, published=False))
    assert _go(store.one_document("o", "ns", _ADDRESS, ch=ch)) == []
    assert asked.at == [(_SHADOW, (_ADDRESS,))]


def test_a_kept_version_owed_in_the_shadow_leaves_the_tombstone_to_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority another person's kept version (set 9), which the
    request does not read, waits on its publication in the derived shadow above a plain
    tombstone of the namespace. Fails when the reads leave that tombstone out for a reader
    of no set: a kept version decides nothing for a reader who does not read it, so the
    tombstone counts among the deleted documents and answers the one-document read, as
    where nothing is owed, and the reader's figures follow no one else's kept version."""
    _reads(monkeypatch, kept=frozenset({9}))
    counted = _report(True, published=False)
    ch = LocalCH(*_moved_world(True, published=False))
    alone = _go(store.one_document("o", "ns", _ADDRESS, ch=ch))
    assert [(int(r["version"]), r["superseded_at"] is None) for r in alone] == [(3, False)]
    from server.core import label_scope

    kept = (label_scope.kept_entry("pat"),)
    asked = _moved_row_owed(monkeypatch, label_set=9, version=4, entries=kept)
    assert _report(True, published=False) == counted
    assert _go(store.one_document("o", "ns", _ADDRESS, ch=ch)) == alone
    assert _ADDRESS in asked.judged


def _backlog(count: int) -> list[str]:
    """`count` owed addresses beside `_ADDRESS`, each about 100 bytes: 1,000 of them pass
    what one form field carries."""
    return sorted([_ADDRESS, *(f"docs/owed/{n:05d}-{'x' * 80}.md" for n in range(count - 1))])


def test_a_backlog_at_the_cap_binds_within_one_form_field_each(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under the Postgres authority the derived shadow can owe ClickHouse as many heads as
    the moved addresses are judged over (`MAX_SHADOW_OWED`), each where the caller reads
    the target's head as none. Fails when the reads that judge a moved document's
    tombstone bind them in one parameter longer than a form field carries, which
    ClickHouse refuses ("Field value too long"), so every such section of the report
    would fail. The report is the one of the namespace where the address never held a
    document, and the owed heads are read once for the request."""
    from server.core import request_work
    from server.knowledge.store import documents as documents_store

    _reads(monkeypatch, 8)
    (tmp_path / "empty").mkdir()
    (tmp_path / "moved").mkdir()
    empty = _report(False, ch=FieldBoundCH(tmp_path / "empty", *_moved_world(False)))
    backlog = _backlog(documents_store.MAX_SHADOW_OWED)
    asked = _moved_row_owed(monkeypatch, backlog)
    ch = FieldBoundCH(tmp_path / "moved", *_moved_world(True, published=False))
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        assert _report(True, published=False, ch=ch) == empty
    assert asked.pages == [(_SHADOW, documents_store.MAX_SHADOW_OWED + 1)]
    assert asked.judged == backlog


def test_a_backlog_past_the_cap_fails_the_reads_that_judge_a_move_read_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One owed head of the derived shadow past `MAX_SHADOW_OWED`. Fails when a read that
    judges a moved document's tombstone answers from a part of the owed heads, which could
    leave a moved document's tombstone counted, or when each such read of one request
    reads them again: each fails with `ShadowOwedTooMany`, which the report names in
    `skipped` as a reason of its own, and none is judged."""
    from server.core import request_work
    from server.knowledge.store import documents as documents_store

    _reads(monkeypatch, 8)
    asked = _moved_row_owed(monkeypatch, _backlog(documents_store.MAX_SHADOW_OWED + 1))
    ch = LocalCH(*_moved_world(True, published=False))
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        for read in (store.document_groups, store.chunk_models, store.retired_versions):
            with pytest.raises(documents_store.ShadowOwedTooMany):
                _go(read("o", "ns", ch=ch))
    assert (asked.pages, asked.judged) == ([(_SHADOW, documents_store.MAX_SHADOW_OWED + 1)], [])


def test_under_clickhouse_the_reads_bind_no_moved_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the ClickHouse authority a write lands before it answers, so no moved row
    waits on its publication. Fails when a read that judges a moved document's tombstone
    reads the shadow's owed heads there, or binds the moved addresses' term, which can
    never hold: the deployment decides it is left out, never a row."""
    from server.core import label_scope
    from server.knowledge.store import documents as documents_store

    async def heads_owed_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
        raise AssertionError("the owed heads are not read under the ClickHouse authority")

    _reads(monkeypatch, 8)
    monkeypatch.setattr(documents_store, "heads_owed_in", heads_owed_in)
    params: dict[str, Any] = {"org": "o"}
    term = _go(documents_store.moved_and(params, "o", "ns"))
    assert "jd_moved" not in term and not any(p.startswith("jd_moved") for p in params)
    label = _go(label_scope.scope("o", ["ns"]))
    bound: dict[str, Any] = {}
    moved = documents_store._moved_sql(bound, {"ns": []})
    listed = documents_store._judged_sql(bound, ["ns"], "", label, deleted_term="1", moved=moved)
    assert "jd_moved" in listed


@pytest.mark.parametrize(
    "error", [pg.PostgresUnavailableError, pg.PgPoolBusyError], ids=["unavailable", "busy"]
)
@pytest.mark.parametrize("first", ["read", "said"], ids=["found here", "found before"])
def test_an_authority_that_does_not_answer_fails_the_reads_that_judge_a_move_asked_once(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception], first: str
) -> None:
    """Under the Postgres authority, fails when a read that judges a moved document's
    tombstone answers from ClickHouse's rows alone while the shadow's owed heads could
    not be read, which counts the tombstone of a move whose row waits on its publication;
    when each such read of one request asks the authority again, or asks it at all once
    another read of the request found it not answering (`authority_unanswered`); or when
    a later read names another cause than the first."""
    from server.core import request_work
    from server.knowledge.store import documents as documents_store

    asked: list[str] = []

    async def heads_owed_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
        asked.append(namespace)
        raise error("Postgres did not answer")

    _reads(monkeypatch, 8)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents_store, "heads_owed_in", heads_owed_in)
    ch = LocalCH(*_moved_world(True, published=False))
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        if first == "said":
            documents_store.authority_unanswered("o", "ns", error("Postgres did not answer"))
        for read in (store.document_groups, store.chunk_models, store.retired_versions):
            with pytest.raises(error):
                _go(read("o", "ns", ch=ch))
    assert asked == ([_SHADOW] if first == "read" else [])


def test_document_chunks_measure_the_live_chunks_of_the_listed_documents() -> None:
    rows = _go(
        store.document_chunks(
            "o",
            "ns",
            ["docs/a.md", "docs/old.md", "docs/empty.md", "docs/flat.md"],
            MODEL,
            ch=_Local(),
        )
    )
    by = {r["source_uri"]: r for r in rows}
    assert set(by) == {"docs/a.md", "docs/old.md", "docs/flat.md"}
    # The health read and the listing agree: an unembedded chunk under the server's model
    # is not under another model.
    flat = by["docs/flat.md"]
    assert (int(flat["unembedded"]), int(flat["other_model"]), int(flat["searchable"])) == (1, 0, 0)
    a = by["docs/a.md"]
    assert (int(a["live"]), int(a["searchable"]), int(a["unembedded"]), int(a["versions"])) == (
        3,
        2,
        1,
        1,
    )
    assert (int(a["min_chars"]), int(a["median_chars"]), int(a["max_chars"])) == (3, 10, 30)
    old = by["docs/old.md"]
    assert (int(old["other_model"]), int(old["searchable"]), old["models"]) == (1, 0, ["embed-old"])


def test_longer_documents_are_the_ones_extending_a_listed_uri_with_a_hash() -> None:
    got = _go(store.longer_document_uris("o", "ns", ["docs/a.md", "docs/old.md"], ch=_Local()))
    assert got == ["docs/a.md#v2"]  # deleted, still a document a citation can name
    assert _go(store.longer_document_uris("o", "ns", [], ch=_Local())) == []


def _decision(key: str, resource: str, **kw: Any) -> str:
    cols = {
        "org": "'o'",
        "namespace": f"'{kw.pop('ns', 'ns')}'",
        "agent": "'loom-decisions'",
        "user_id": f"'{kw.pop('user_id', '-')}'",
        "session_id": "'-'",
        "memory_key": f"'{key}'",
        "memory_type": "'decision'",
        "value": "'v'",
        "version": "1",
        "source_resource_id": f"'{resource}'",
        **{k: str(v) for k, v in kw.items()},
    }
    return f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


SHA = "a" * 64
DECISIONS = [
    ddl("memory"),
    _decision("d1", "knowledge:ns/docs/a.md#Intro", pinned=1),
    _decision(
        "d2",
        "knowledge:ns/docs/a.md#v2#Intro",
        content_sha256=f"'{SHA}'",
        verified_by="'human:x'",
        verified_sha256=f"'{SHA}'",
    ),
    # Checked by a service account at its content: unconfirmed, and counted apart.
    _decision(
        "d9",
        "knowledge:ns/docs/a.md#v2#Plan",
        content_sha256=f"'{SHA}'",
        verified_by="'process:ci'",
        verified_sha256=f"'{SHA}'",
    ),
    _decision("d3", "knowledge:ns/docs/a.md#Plan", tags="['decision', 'source-changed']"),
    _decision("d4", "knowledge:ns/docs/other.md#S", tags="['decision:outcome-known']"),
    _decision("d5", "knowledge:ns/docs/a.md#Gone", tombstoned_at="now()"),
    _decision("d6", "knowledge:ns/docs/a.md#U2", user_id="u2"),
    _decision("d7", "knowledge:other/docs/a.md#Intro"),
    _decision("d8", "knowledge:ns/docs/a.md#Intro", ns="other"),
    _decision("n1", "knowledge:ns/docs/a.md#Intro", memory_type="'semantic'"),
    _decision("n2", "knowledge:ns/docs/a.md#Intro", memory_type="'semantic'", tags="['decision']"),
    # A proposal: pinned, and its document has since changed.
    _decision(
        "p1",
        "knowledge:ns/docs/a.md#Plan",
        pinned=1,
        tags="['decision', 'decision:proposed', 'source-changed']",
    ),
    _decision("p2", "knowledge:ns/docs/a.md#Plan", tags="['decision', 'decision:proposed']"),
]


class _Memory:
    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(DECISIONS, sql, params)


@pytest.mark.parametrize(
    ("scope", "a_decided"),
    [
        (WHOLE_NAMESPACE, 4),  # d1, d3, d6 and the tagged n2
        (ReadFilters(scope="own_user", user_id="u2", session_id=None), 1),
    ],
)
def test_decisions_go_to_the_longest_uri_their_citation_names_by_stage(
    scope: ReadFilters, a_decided: int
) -> None:
    rows = _go(
        decisions_by_document("o", "ns", ["docs/a.md", "docs/a.md#v2"], scope=scope, ch=_Memory())
    )
    by = {(r["source_uri"], int(r["proposed"])): r for r in rows}
    assert int(by["docs/a.md", 0]["total"]) == a_decided
    if scope is WHOLE_NAMESPACE:
        a, v2, rest = by["docs/a.md", 0], by["docs/a.md#v2", 0], by["", 0]
        # d1 is pinned with no person's confirmation: pinned, not confirmed.
        assert (int(a["confirmed"]), int(a["pinned_unconfirmed"])) == (0, 1)
        assert int(a["source_changed"]) == 1
        # d2 a person attested in its content; d9 only a service account checked.
        assert (int(v2["total"]), int(v2["confirmed"]), int(v2["process_checked"])) == (2, 1, 1)
        assert int(v2["pinned_unconfirmed"]) == 0
        assert (int(rest["total"]), int(rest["outcome_known"])) == (1, 1)
        # The two proposals are their own row: one pinned, one source-changed.
        p = by["docs/a.md", 1]
        assert (int(p["total"]), int(p["pinned_unconfirmed"]), int(p["source_changed"])) == (
            2,
            1,
            1,
        )
        assert set(by) == {("docs/a.md", 0), ("docs/a.md", 1), ("docs/a.md#v2", 0), ("", 0)}
    else:
        assert set(by) == {("docs/a.md", 0)}
