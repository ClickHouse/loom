"""A single labelled document write over a head its writer is not served that stores its
row sends, outside private work, the statements a write at the same address holding
nothing sends, and answers and stores the same: what depends on the hidden document (its removal,
under the write's name or the other one, the whole-row read of a head that names a person,
its open drafts, the retirement of its held rows, the reads its parse record would add to
the anchoring of the write, of a retry of it or of the reconcile of a row still to
publish, the read of its label set by id) runs as private work or not at all, and none of
its held values is placed again in the new document. A live document a hold keeps refuses
the write 422 `row_key_held`, and one an erasure under way leaves live at the address,
under either name, refuses it 409, as it refuses a `knowledge.bulk_add` entry the batch
writes over it; neither stores anything. That private work runs apart from the request:
the request's memos it fills are copies, its notes reach no `degraded`, and its lines,
a failure's included, are logged from no request. A `knowledge.bulk_add` batch over such
a head does the same as a single write. In an org that may hold a labelled row, the
`Server-Timing` of `knowledge.upsert` and `knowledge.bulk_add` carries no store part,
whatever the address holds. A `knowledge.bulk_add` batch whose entry lands over such a
head does the same: its removal, the re-read after it, the whole-row read and the
retirement run as private work, and none of the head's held values is placed again; the
entry's answer, row, held rows, `Server-Timing` and ledger figures are those at an empty
address.

Statements are counted at the client seam (`_Seam`): each statement a store sends to the
ClickHouse client, and each one a pooled Postgres connection reports
(`request_work.note_pg_statement`), with whether it ran as private work. The document and
chunk stores are in memory (`DocumentWrites`), with no client below them: a call of one of
them counts as the statements its store function sends, none for a call whose list of
addresses, rows or hashes is empty, since each such function returns before its first
statement (`_MODELLED`). The confirm reads the Postgres authority adds for a head in its
state are not modelled: a request counts none of them, whatever the head
(`documents._confirm`, `test_shadow_document_reads_work.py`). Each write runs with its own
request work, so a memo one read fills serves the request's later reads.

A defect these fail on: a write that removes a live hidden head, under its own name or the
other one, or re-reads its address after, re-reads a hidden head whole because it names a
person, reads a hidden head's label set by id, reads the address under the other name
under its claim only over a kept version, outdates the hidden document's open drafts or
retires its held rows, as counted work; one that skips the chunk count a write at an empty
address sends; anchoring, by the write, a retry of it or the reconcile of its row once
published, that reads anchor rows or edges because the address holds a hidden document's
parse record, or carries that record's section keys, and a `marks.confirm` or a move
before that reconcile that keys the text or carries code state from that record; an end
that leaves that record at another instant than its delete's, so a restore finds none of
the anchor rows, edges and marks that delete left; a write whose row is known not to have
landed that leaves it as one no parse carries on from, an end cut before it stores that
record that leaves it a tombstone, so the reconcile no longer runs the effects of a delete
that did not land, and a parse past the revive window or after a failed revive, or the
owner's next write after a row that may have landed, that carries its section keys; one
that places a hidden document's held row again, retires the write's own held row with the
hidden document's, or retires held rows when its own row did not land; one over a live
hidden document a hold keeps, or an erasure under way leaves live under either name, that
stores a document row or a parse record, or that removes the other name's document after
the head's removal met such an erasure, and a batch entry over such a head that stores its
row; an answer whose store part tells the statements or bytes a hidden document cost;
private work over a hidden head that fills a memo of the request, notes a `degraded` note
or logs a line with the request id; and the same in a bulk batch: a removal, re-read,
whole-row read or retirement as counted work, a held row placed again, the entry's own
held row retired, the held rows of its hidden heads retired in one delete per entry, or a
served head's held rows retired as private work."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest

from server.auth import namespace_labels
from server.core import (
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
    secrets_at_rest,
    set_ids,
)
from server.core.datetimes import naive_utc_now_ms
from server.core.diagnostics import codes_only
from server.core.errors import ValidationError, classified
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.logging_config import request_id_var
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeAddOutput,
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeBulkDeleteInput,
    KnowledgeBulkDeleteOutput,
    KnowledgeDeleteInput,
    KnowledgeDeleteOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import (
    anchor_reconcile,
    anchoring,
    document_effects,
    mark_writes,
    marks_confirm,
    screening,
    writes,
)
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks, screen
from server.knowledge.domain.anchor_rows import anchor_row
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import (
    document_drafts,
    document_links,
    document_marks,
    document_parses,
    held_items,
    pg_documents,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentRow, ReconcileRow
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.observability import degradations, event_args
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH, write_attempt
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.test_label_one_document import ANOTHER, CALLER, _read_as
from tests.unit.test_link_effects import (
    AT,
    HIDDEN,
    NS,
    ORG,
    _anchoring_reads,
    _doc,
    _publication_pending,
)

UNSERVED = label_scope.LabelScope(targets=(NS,), shadows={})  # admits no labelled document
# admits the shadow's documents of no label (the write's own), and none of another label
OWN = label_scope.LabelScope(targets=(NS,), shadows={HIDDEN[0]: (0,)})
MINE = "# Mine\n\nMy own text.\n"
THEIRS = "# Mine\n\nTheir text.\n"  # the hidden document's text (`_their_parse`)
_DIFFER = {"doc_id", "revision"}  # the hidden head's revision still numbers the write's
_TABLE = re.compile(r"\bloom\.(\w+)")
_LINKS = document_parses._LINK_FIELDS  # an `md_links` element's fields, in column order

Sent = list[tuple[str, bool]]  # (what each statement was, whether it ran as private work)


def _size(answer: Any) -> int:
    """The bytes a statement's answer reads, as its summary would count them."""
    return len(json.dumps(answer, default=str))


def _names_decisions(r: dict[str, Any]) -> bool:
    """Whether a record names the decisions property, as `document_parses.currency` reads it."""
    warned = json.loads(r.get("link_warnings") or "[]")
    return (
        "decisions" in r.get("properties", {})
        or any(s.startswith("decisions:") for s in r.get("properties_skipped", ()))
        or any(w.get("key") == "decisions" for w in warned)
    )


class _Seam(RecordingCH):
    """The ClickHouse client every store reaches (`ch.get_client`), answering a read no
    route names with no rows. Each statement is noted in the request's work as the client
    notes its summary, its bytes those of its answer, and kept in `sent`; each insert
    lands in `tables`, from which the routes answer each address's newest parse record,
    each draft's newest version, the held rows and a document's anchor rows, edges, open
    marks and the episodes its delete closed (`_OF_DOCUMENTS`), and the retirement of
    held rows deletes from it."""

    def __init__(self) -> None:
        super().__init__(strict=False)
        self.sent: Sent = []
        self.tables: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        self.on("FROM loom.document_parses FINAL", self._parses)
        self.on("FROM loom.document_drafts FINAL", self._drafts)
        self.on("placeholder_ref IN {refs:Array(String)}", self._held_by_ref)
        for needle, table in _OF_DOCUMENTS.items():
            self.on(needle, self._of_documents(table))

    def note(self, what: str, answer: Any = None) -> None:
        self.sent.append((what, codes_only()))
        summary = {"read_rows": 1, "read_bytes": _size(answer), "elapsed_ns": 1000}
        request_work.note_ch_summary(summary)

    def _read(
        self,
        kind: str,
        sql: str,
        params: dict[str, Any] | None,
        external_data: Any = None,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        rows = super()._read(kind, sql, params, external_data, settings)
        self.note(f"read {_table(sql)}", rows)
        return rows

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        self.note(f"execute {_table(sql)}")
        if sql.startswith(f"DELETE FROM {held_items.TABLE} "):
            self._retire(params or {})
        return await super().execute(sql, params, **kw)

    def _retire(self, params: dict[str, Any]) -> None:
        """`held_items.retire_absent`'s DELETE, applied: each held row of the documents
        named whose reference their text does not keep goes."""
        kept = {tuple(pair) for pair in params["kept"]}

        def goes(r: dict[str, Any]) -> bool:
            return (
                (r["org"], r["namespace"]) == (params["org"], params["ns"])
                and r["source_uri"] in params["uris"]
                and r["state"] == "held"
                and (r["source_uri"], r["placeholder_ref"]) not in kept
            )

        self.tables["knowledge_held_items"] = [
            r for r in self.tables["knowledge_held_items"] if not goes(r)
        ]

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        **kw: Any,
    ) -> None:
        name = table.removeprefix("loom.")
        self.note(f"insert {name}")
        self.tables[name] += [dict(r) for r in rows]
        await super().insert(table, rows, settings, **kw)

    def newest(self, table: str, keep: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
        """The newest version of each row of `table` that `keep` keeps, by the table's sort
        key (`_KEYS`), as a FINAL read keeps it."""
        key = _KEYS[table]
        found: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in self.tables[table]:
            k = tuple(str(r.get(c, "")) for c in key)
            if keep(r) and (k not in found or found[k]["version"] <= r["version"]):
                found[k] = r
        return list(found.values())

    def _parses(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """`document_parses.records` of `ns`'s `uris`, or the `currency` of the records of
        `keys`, its named tuples as the driver reads them (dicts); only the live ones when
        the read says so."""
        keys = {tuple(k) for k in params.get("keys", ())}
        named = {(params.get("ns"), u) for u in params.get("uris", ())} | keys
        rows = self.newest(
            "document_parses",
            lambda r: r["org"] == params["org"] and (r["namespace"], r["source_uri"]) in named,
        )
        if "tombstoned_at IS NULL" in sql:
            rows = [r for r in rows if r["tombstoned_at"] is None]
        return [
            r
            | {
                "sections": [s._asdict() for s in r["sections"]],
                "fm_links": [{"kind": k, "address": a} for k, a in r["fm_links"]],
                "md_links": [dict(zip(_LINKS, x, strict=True)) for x in r["md_links"]],
            }
            | ({"names_decisions": _names_decisions(r)} if keys else {})
            for r in rows
        ]

    def _drafts(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The open drafts of documents (`document_drafts.open_of_documents`), drafts by
        id (`full_rows`, or `get` of one document's `id`), or the drafts of `ns`'s `uris`
        (`of_documents`) or of its `uri` (`of_document`) kept open or changed since
        `since`."""
        docs = {tuple(d) for d in params.get("docs", ())}
        docs |= {(params.get("ns"), u) for u in params.get("uris", [params.get("uri")])}
        keys = {(ns, uri, str(i)) for ns, uri, i in params.get("keys", ())}
        if "id" in params:
            keys, docs = {(params["ns"], params["uri"], str(params["id"]))}, set()

        def keep(r: dict[str, Any]) -> bool:
            at = (r["namespace"], r["source_uri"])
            return r["org"] == params["org"] and (at in docs or (*at, str(r["draft_id"])) in keys)

        rows = self.newest("document_drafts", keep)
        if "since" in params:
            rows = [r for r in rows if r["state"] == "open" or r["updated_at"] >= params["since"]]
        elif "state = 'open'" in sql:
            rows = [r for r in rows if r["state"] == "open"]
        return [r | {"bytes": len(r["content"].encode())} for r in rows]

    def _of_documents(self, table: str) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
        """A read of `table`'s rows of the documents it names (`docs`, or the `uris` of
        `ns`, or its `uri`): each row's newest version in the code namespaces and of the
        edge kinds it names, then only the live ones when it says so, or the episodes
        closed `document_deleted` since its instant; live rows first."""

        def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            named = {tuple(d) for d in params.get("docs", ())} | {
                (params.get("ns"), u) for u in params.get("uris", [params.get("uri")])
            }

            def keep(r: dict[str, Any]) -> bool:
                return (
                    r["org"] == params["org"]
                    and (r["namespace"], r["source_uri"]) in named
                    and r.get("code_namespace") in params.get("cns", [r.get("code_namespace")])
                    and r.get("kind") in params.get("kinds", [r.get("kind")])
                )

            rows = self.newest(table, keep)
            if "tombstoned_at IS NULL" in sql:
                rows = [r for r in rows if r["tombstoned_at"] is None]
            if "since" in params:
                rows = [
                    r
                    for r in rows
                    if r["closed_how"] == "document_deleted"
                    and r["closed_at"] is not None
                    and r["closed_at"] >= params["since"]
                ]
            return sorted(rows, key=lambda r: r.get("tombstoned_at") is not None)

        return read

    def _held_by_ref(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """`held_items.held_by_ref`: the address's held rows of the references asked for,
        one page."""
        return [
            r
            for r in self.tables["knowledge_held_items"]
            if (r["org"], r["namespace"], r["source_uri"])
            == (params["org"], params["ns"], params["uri"])
            and r["placeholder_ref"] in params["refs"]
            and r["state"] == "held"
        ]


# Each table's sort key: a FINAL read keeps the newest version of each.
_KEYS = {
    "document_parses": ("org", "namespace", "source_uri"),
    "document_drafts": ("org", "namespace", "source_uri", "draft_id"),
    "document_anchors": (
        "org",
        "code_namespace",
        "path",
        "qualified_name",
        "namespace",
        "source_uri",
        "anchor_key",
    ),
    "document_links": ("org", "namespace", "source_uri", "kind", "edge_id"),
    "document_marks": ("org", "namespace", "source_uri", "cause", "mark_id"),
    "document_open_marks": ("org", "namespace", "source_uri", "section_key", "cause"),
}
# The reads of a document's code state the seam answers from what was stored: the anchor
# rows (`document_anchors.for_documents`), the edges (`document_links.of_documents`), the
# open marks (`document_marks.open_rows_of_documents`) and the episodes a delete closed
# (`document_marks.closed_by_delete`). Any other read of those tables answers no rows.
_OF_DOCUMENTS = {
    "FROM loom.document_anchors FINAL WHERE 1 AND org = {org:String}"
    " AND code_namespace IN {cns:Array(String)} AND namespace = {ns:String}"
    " AND source_uri IN {uris:Array(String)}": "document_anchors",
    "FROM loom.document_links FINAL WHERE org = {org:String}"
    " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
    " AND kind IN {kinds:Array(String)}": "document_links",
    "FROM loom.document_open_marks FINAL WHERE org = {org:String}"
    " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
    " AND tombstoned_at IS NULL LIMIT": "document_open_marks",
    " AND closed_how = 'document_deleted' AND closed_at >= {since:DateTime64(3)}": (
        "document_marks"
    ),
}


def _table(sql: str) -> str:
    found = _TABLE.search(sql)
    return found.group(1) if found else " ".join(sql.split()[:2])


def _seam(monkeypatch: pytest.MonkeyPatch) -> _Seam:
    """The seam installed, and every statement a pooled Postgres connection reports
    counted in it too."""
    seam = cast(_Seam, _Seam().install(monkeypatch))
    noted = request_work.note_pg_statement

    def pg_statement(ms: float) -> None:
        seam.sent.append(("postgres statement", codes_only()))
        noted(ms)

    monkeypatch.setattr(request_work, "note_pg_statement", pg_statement)
    return seam


Sends = Callable[[tuple[Any, ...], dict[str, Any]], bool]


def _given(at: int, name: str) -> Sends:
    """Sends its statements when the argument at position `at`, or named `name`, is not
    empty."""
    return lambda a, k: bool(a[at] if len(a) > at else k.get(name))


def _always(a: tuple[Any, ...], k: dict[str, Any]) -> bool:
    return True


# The functions of the stores `DocumentWrites` holds in memory that a write calls, and when
# each real one sends a statement: never for an empty list it is given.
_MODELLED: tuple[tuple[Any, str, Sends], ...] = (
    (documents_repo, "get_many_by_uris", _given(2, "source_uris")),
    (documents_repo, "document_heads", _given(2, "source_uris")),
    (documents_repo, "head_columns", _given(2, "uris")),
    (documents_repo, "live_versions", _given(2, "uris")),
    (documents_repo, "head_versions", lambda a, k: pg.enabled() and _given(2, "uris")(a, k)),
    (documents_repo, "get_one", _always),
    (documents_repo, "insert_one", _always),
    (documents_repo, "insert_many", _given(0, "rows")),
    (knowledge_repo, "insert_chunks", _given(0, "rows")),
    (knowledge_repo, "live_versions_by_uri", _given(2, "uris")),
    (knowledge_repo, "retire_versions", _given(2, "versions")),
    (knowledge_repo, "count_active_for_doc", _always),
    (knowledge_repo, "find_doc_by_content_sha256", _given(2, "content_sha256")),
    (
        knowledge_repo,
        "count_matching_chunk_hashes",
        lambda a, k: any(a[2] if len(a) > 2 else k.get("chunk_hashes", ())),
    ),
)
_INSIDE: contextvars.ContextVar[bool] = contextvars.ContextVar("modelled_call", default=False)


def _counted_as(
    seam: _Seam, what: str, sends: Sends, fake: Callable[..., Awaitable[Any]]
) -> Callable[..., Awaitable[Any]]:
    async def call(*a: Any, **k: Any) -> Any:
        if _INSIDE.get():  # a fake's own call of another: its caller counted the statement
            return await fake(*a, **k)
        token, answer = _INSIDE.set(True), None
        try:
            answer = await fake(*a, **k)
            return answer
        finally:  # a statement answered by a failure was sent too
            _INSIDE.reset(token)
            if sends(a, k):
                seam.note(f"store {what}", answer)

    return call


async def _counting(docs: DocumentWrites, seam: _Seam, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each in-memory store function a write calls counts at the seam (`_MODELLED`), set
    over every fake the test installed; then a labelled write at another address, left
    out, reads what a process reads once and keeps (the schema's migrations, the org's
    vector state), so neither write a test compares reads it."""
    for module, name, sends in _MODELLED:
        what = f"{module.__name__.rsplit('.', 1)[1]}.{name}"
        monkeypatch.setattr(module, name, _counted_as(seam, what, sends, getattr(module, name)))
    warm = KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri="kb/warm.md", title="Warm", content=MINE
    )
    await writes.handle_knowledge_upsert(warm, scope=UNSERVED)
    _emptied(docs, seam)


def _counted(sent: Sent) -> Counter[str]:
    """How many statements of each kind ran outside private work."""
    return Counter(what for what, private in sent if not private)


def _body(content: str = MINE, **fields: Any) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri=HIDDEN[1], title="Mine", content=content, **fields
    )


async def _sent[T](seam: _Seam, op: Callable[[], Awaitable[T]]) -> tuple[T, Sent]:
    """`op`'s answer and the statements it sent, run as one HTTP request with its own work
    (`request_work.http_owner`, `request_work.RequestWork`): a memo one of its reads fills
    serves its later reads, as in a served request."""
    start = len(seam.sent)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        out = await op()
    return out, seam.sent[start:]


async def _write(
    seam: _Seam, content: str = MINE, *, scope: label_scope.LabelScope = UNSERVED, **fields: Any
) -> tuple[KnowledgeUpsertOutput, Sent]:
    """The labelled write of `content` (and `fields`) at the hidden document's address,
    under `scope`, and the statements it sent."""
    body = _body(content, **fields)
    return await _sent(seam, lambda: writes.handle_knowledge_upsert(body, scope=scope))


def _removal_runs(monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> None:
    """The removal of a live hidden head runs as stored: no hold, and its tombstone lands,
    its delete's effects run; under Postgres the tombstone commits and is still to publish
    (`PublicationPending`), so its effects are the publication's."""
    if postgres:
        _publication_pending(monkeypatch)
        return

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: False)

    @asynccontextmanager
    async def removal(path: str, **_: Any) -> Any:
        yield []

    async def forget_published(org: str, namespace: str, versions: Any) -> None:
        return None

    async def no_late_chunks(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", no_late_chunks)


def _world(
    monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False
) -> tuple[DocumentWrites, _Seam]:
    """The documents in memory, under either authority, a removal that lands, and the
    seam; `_counting` is the caller's, once its own fakes are in. Under Postgres the
    label sets are Postgres's: a read of some by id is one statement there, and finds
    none. So is a read of the heads a label read of an address takes first
    (`pg_documents.heads`): as `DocumentWrites.head_versions`, no head stands above the
    rows ClickHouse holds."""
    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    _removal_runs(monkeypatch, postgres=postgres)
    if postgres:

        async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
            request_work.note_pg_statement(0.0)
            return {}

        async def heads(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, Any]:
            request_work.note_pg_statement(0.0)
            return {}

        monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
        monkeypatch.setattr(pg_documents, "heads", heads)
    return docs, _seam(monkeypatch)


def _hidden(docs: DocumentWrites, *, removed: bool, **over: Any) -> DocumentRow:
    """Another label's document at the address: live for the write to remove, else
    deleted before."""
    fields = {"namespace": HIDDEN[0], "label_set_id": 7, "user_id": "hid"} | over
    row = _doc(HIDDEN[1], superseded_at=None if removed else AT, **fields)
    docs.documents[HIDDEN[1]] = row
    return row


def _emptied(
    docs: DocumentWrites, seam: _Seam, names: dict[str, dict[str, DocumentRow]] | None = None
) -> None:
    """The address as one that never held a document, under either name (`_two_names`)."""
    docs.documents.clear()
    for held in (names or {}).values():
        held.clear()
    docs.chunks.clear()
    seam.tables.clear()


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "names-a-person"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_write_removes_a_hidden_head_as_private_work(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, named: bool
) -> None:
    """Fails when a write over a live document its writer is not served removes it, reads
    the address again after, or reads it whole under the claim because it names a person
    (`published_by`), as counted work: its tombstone's statements, its delete's effects,
    its chunk counts and the whole row would show in the request's counted statements,
    which a write at an empty address does not send. The removal lands, as private work,
    before the row, and the row names no person of the hidden one."""
    docs, seam = _world(monkeypatch, postgres=postgres)
    await _counting(docs, seam, monkeypatch)
    hidden = _hidden(docs, removed=True, published_by="human:hid" if named else "")
    out, over_hidden = await _write(seam)
    mine = docs.documents[HIDDEN[1]]
    _emptied(docs, seam)
    first, at_empty = await _write(seam)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    assert (mine.label_set_id, mine.content, mine.published_by) == (0, MINE, "")
    assert mine.version > hidden.version + 1  # over the removal's tombstone
    tombstones = [w for w, private in over_hidden if w == "store documents.insert_one" and private]
    assert tombstones == ["store documents.insert_one"]


HELD_REF = "0123abcd"  # a placeholder reference, `screen.REF_CHARS` hex digits
AHEAD_NS = 10**15  # about eleven days, in nanoseconds
HELD = screen.HELD_TEMPLATE.format(kind="api_key", ref=HELD_REF)


def _retirements(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict[str, Any], bool]]:
    """Each retirement of held rows, as (the references kept by address, whether it ran
    as private work), sent on to the store."""
    retired: list[tuple[dict[str, Any], bool]] = []
    real = held_items.retire_absent

    async def retire_absent(org: str, namespace: str, kept: Any, **kw: Any) -> None:
        retired.append(({u: sorted(r) for u, r in kept.items()}, codes_only()))
        await real(org, namespace, kept, **kw)

    monkeypatch.setattr(held_items, "retire_absent", retire_absent)
    return retired


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_retires_its_held_rows_as_private_work(
    monkeypatch: pytest.MonkeyPatch, removed: bool, postgres: bool
) -> None:
    """Fails when a write over a document its writer is not served, whose text held a
    value the screen held, retires that document's held rows as counted work: the DELETE
    would run only because the hidden text held a placeholder the new text drops, which a
    write at an empty address never sends. They go as private work once the row is in, as
    a write over a served document retires them, the new text's own references kept;
    under the Postgres authority the removal's tombstone, still to publish, is read back
    with the hidden text, whose placeholder the retirement reads."""
    docs, seam = _world(monkeypatch, postgres=postgres)
    await _counting(docs, seam, monkeypatch)
    retired = _retirements(monkeypatch)
    _hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    out, over_hidden = await _write(seam)
    _emptied(docs, seam)
    first, at_empty = await _write(seam)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    # The hidden document's, as private work, the new text keeping no reference; none
    # for the write at an empty address.
    assert retired == [({HIDDEN[1]: []}, True)]
    assert ("execute knowledge_held_items", True) in over_hidden


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_whose_row_did_not_land_retires_no_held_row(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write over a hidden document whose held rows its text would retire
    retires them though its own row did not land: the document keeps its text's held
    rows until a row replaces it."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    retired = _retirements(monkeypatch)
    _hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    cut = RuntimeError("the insert was cut off")

    async def fails(row: Any, **_: Any) -> None:
        if row["superseded_at"] is None:  # the write's row; a removal's tombstone lands
            raise cut
        await docs.insert_many([row], admission=None, over={})

    monkeypatch.setattr(writes.documents_repo, "insert_one", fails)
    with pytest.raises(RuntimeError, match="cut off"):
        await _write(seam)
    assert retired == []


def _draft(head: DocumentRow) -> dict[str, Any]:
    """An open draft of `head`'s revision, by its writer, as stored."""
    row = DraftRow(
        org=ORG,
        namespace=head.namespace,
        source_uri=head.source_uri,
        draft_id=str(uuid.uuid4()),
        agent="-",
        user_id=head.user_id,
        session_id="-",
        actor="human:hid",
        token_creator="",
        title="Theirs",
        description="",
        content="Their draft.",
        tags=(),
        metadata="{}",
        source_class="asserted",
        content_sha256="",
        change_note="",
        base_revision=head.revision,
        replaces=(),
        derived_from="",
        state="open",
        state_note="",
        decided_by="",
        decided_channel="",
        decided_at=None,
        published_revision=0,
        clears=(),
        keeps_open=(),
        anchor_commits=(),
        created_at=AT,
        updated_at=AT,
        version=1,
        bytes=0,
    )
    return document_drafts.encoded(row)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.document_drafts  # the drafts store runs, on the seam
@pytest.mark.parametrize("case", ["postgres-removed", "delete-effects-deferred"])
async def test_a_write_over_a_hidden_head_outdates_its_drafts_as_private_work(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a write over a document its writer is not served, whose delete's effects
    have not run (a tombstone under the Postgres authority still to publish, or a delete
    whose effects were deferred), outdates that document's open drafts as counted work:
    the drafts' full read and the insert of their outdated versions run only because the
    hidden document left an open draft, which a write at an empty address never finds.
    They are outdated as its delete outdates them, as private work, before the row."""
    postgres = case == "postgres-removed"
    docs, seam = _world(monkeypatch, postgres=postgres)
    await _counting(docs, seam, monkeypatch)
    hidden = _hidden(docs, removed=postgres)
    theirs = _draft(hidden)
    seam.tables["document_drafts"].append(theirs)
    out, over_hidden = await _write(seam)
    (after,) = seam.newest("document_drafts", lambda r: r["draft_id"] == theirs["draft_id"])
    _emptied(docs, seam)
    first, at_empty = await _write(seam)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    assert (after["state"], after["state_note"]) == ("outdated", "the document was deleted")
    assert [p for w, p in over_hidden if w == "insert document_drafts"] == [True]


async def _their_parse(docs: DocumentWrites, seam: _Seam, *, removed: bool) -> dict[str, Any]:
    """The hidden document, live for the write to remove or else deleted before, whose
    own write recorded its parse: its section has its own key, and its record counts
    anchors, was written by an older parse version and by a clock ahead of this one.
    Returns that record."""
    await writes.handle_knowledge_upsert(_body(THEIRS))
    (theirs,) = seam.tables["document_parses"]
    theirs |= {
        "sections": [s._replace(key="their-section") for s in theirs["sections"]],
        "explicit_anchors": 2,
        "parse_version": 1,
        "version": theirs["version"] + AHEAD_NS,
    }
    row = docs.documents[HIDDEN[1]]
    gone = {} if removed else {"version": row.version + 1, "superseded_at": AT}
    docs.documents[HIDDEN[1]] = row.model_copy(update={"label_set_id": 7, **gone})
    return theirs


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_anchors_as_over_no_parse_record(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write over a document its writer is not served anchors over that
    document's parse record, which the address still holds (tombstoned): a record that
    counted anchors adds a read of the anchor rows, one an older parse version wrote adds
    a read of the edges (`older_record`), and its section keys carry to the new
    document's sections. None of that happens at an empty address: the write plans as
    over no record, and its record goes past the hidden one's version."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    await _their_parse(docs, seam, removed=removed)
    out, over_hidden = await _write(seam)
    mine = docs.documents[HIDDEN[1]]
    (record,) = seam.newest("document_parses", lambda r: r["source_uri"] == HIDDEN[1])
    _emptied(docs, seam)
    first, at_empty = await _write(seam)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    # The address's newest record is the write's own, past the hidden one's tombstone,
    # with the section keys a write at an empty address gives its text.
    assert (record["doc_version"], record["tombstoned_at"]) == (mine.version, None)
    (fresh,) = seam.newest("document_parses", lambda r: r["source_uri"] == HIDDEN[1])
    assert [s.key for s in record["sections"]] == [s.key for s in fresh["sections"]]


def _held_by_a_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hold of the target covers the address, under every read of the target's holds."""

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: True)

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
async def test_a_write_over_a_live_head_a_hold_keeps_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write over a live document its writer is not served, which a hold of
    the target covers, stores its row above that document or writes anything over it:
    the document stays under the hold with its anchors, open marks and edges at the
    address, which a row above it would put under a document its readers are served. The
    write is refused 422 `row_key_held`, which names no hold, and stores no document row
    and no parse record: the hidden document's live record is still the address's
    newest, with no tombstoned version past it."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    theirs = await _their_parse(docs, seam, removed=True)
    before, parses = docs.documents[HIDDEN[1]], list(seam.tables["document_parses"])
    _held_by_a_hold(monkeypatch)
    written = len(docs.log)
    with pytest.raises(ValidationError) as refused:
        await _write(seam)
    assert refused.value.extra == {"reason": "row_key_held"}
    assert "row written" not in docs.log[written:]
    assert docs.documents[HIDDEN[1]] == before
    assert seam.tables["document_parses"] == parses
    assert _record(seam) == theirs and theirs["tombstoned_at"] is None


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
async def test_a_write_over_a_live_head_an_erasure_refuses_the_removal_of_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write over a live document its writer is not served, whose removal an
    erasure of that document refuses (`DocumentErased` at the tombstone's commit under
    the Postgres authority: the erasure's Postgres step ran, its ClickHouse step not yet,
    so the address still reads the live row), lands above that row or ends what that
    document left: the end would outdate its drafts and store versions of its record,
    anchors, marks and edges for a document under erasure, and the row would land above
    a document still live in ClickHouse. The write is refused 409 (`HeadMoved`) and
    writes nothing."""
    docs, seam = _world(monkeypatch, postgres=True)
    await _their_parse(docs, seam, removed=True)
    before, chunks = docs.documents[HIDDEN[1]], len(docs.chunks)
    stored = {table: len(rows) for table, rows in seam.tables.items() if rows}
    committed = documents_repo.insert_one

    async def erased(row: Any, **kw: Any) -> None:
        if row["superseded_at"] is not None and row["source_uri"] == HIDDEN[1]:
            raise DocumentErased()
        await committed(row, **kw)

    monkeypatch.setattr(documents_repo, "insert_one", erased)
    written = len(docs.log)
    with pytest.raises(HeadMoved):
        await _write(seam)
    assert "row written" not in docs.log[written:]
    assert docs.documents[HIDDEN[1]] == before
    assert {table: len(rows) for table, rows in seam.tables.items() if rows} == stored
    assert len(docs.chunks) == chunks


EFFECTS_FAILED = "the effects failed"


def _rows_pending(monkeypatch: pytest.MonkeyPatch, *, effects: bool = False) -> list[bool]:
    """While the switch it returns holds True, each live row stored at the hidden
    document's address commits under the Postgres authority, which the caller's world
    holds, and is still to publish (`PublicationPending`). The write runs what follows
    its row before it answers that refusal (`writes._after_text_commit`), its effects
    among them, which fail unless `effects`: the address is then not yet anchored, as
    after effects cut or failed, and the delivery worker's reconcile, or a retry of the
    write, anchors it later. Set before `_counting` or after it: the counting wrapper
    notes an insert that raises too."""
    switch = [False]
    committed = documents_repo.insert_one
    published = document_effects.after_publish

    async def insert_one(row: Any, **kw: Any) -> None:
        await committed(row, **kw)
        if switch[0] and row["superseded_at"] is None and row["source_uri"] == HIDDEN[1]:
            raise PublicationPending()

    async def after_publish(ctx: WriteContext) -> Any:
        if switch[0] and not effects and ctx.source_uri == HIDDEN[1]:
            raise RuntimeError(EFFECTS_FAILED)
        return await published(ctx)

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(document_effects, "after_publish", after_publish)
    return switch


async def _still_to_publish(seam: _Seam, switch: list[bool]) -> int | None:
    """The write with `derived_from`, by a writer served its own documents, its row
    committed and still to publish and its effects failed, which its refusal holds for
    its caller to raise (`PublicationPending.unapplied`). Returns the `doc_version` of
    the address's parse record, None for none: over a hidden document the end's marker
    (`document_parses.LEFT_BEHIND`), at an empty address none, as no effect of the write
    ran."""
    switch[0] = True
    try:
        with pytest.raises(PublicationPending) as refused:
            await _write(seam, scope=OWN, derived_from=[])
    finally:
        switch[0] = False
    assert str(refused.value.unapplied) == EFFECTS_FAILED
    records = seam.newest("document_parses", lambda r: r["source_uri"] == HIDDEN[1])
    return int(records[0]["doc_version"]) if records else None


async def _reconciled(docs: DocumentWrites, seam: _Seam) -> Sent:
    """The anchor reconcile of the address's document, as it runs once the delivery
    worker published the row (`anchor_reconcile.focus`), and the statements it sent."""
    row = docs.documents[HIDDEN[1]]
    behind = ReconcileRow(
        namespace=row.namespace,
        source_uri=row.source_uri,
        version=row.version,
        revision=row.revision,
        content_sha256=row.content_sha256,
        tags=list(row.tags),
        actor=row.actor,
        superseded_at=row.superseded_at,
        auto_anchors_off=row.auto_anchors_off,
        hidden_json=row.hidden_json,
        content_bytes=len(row.content.encode()),
    )
    start = len(seam.sent)
    await anchor_reconcile._reconcile_rows(ORG, [behind], AnchorPassResult(), links_open=False)
    return seam.sent[start:]


def _record(seam: _Seam) -> dict[str, Any]:
    (record,) = seam.newest("document_parses", lambda r: r["source_uri"] == HIDDEN[1])
    return record


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_retry_of_a_write_still_to_publish_anchors_as_over_no_parse_record(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write over a document its writer is not served, whose own row commits
    under the Postgres authority and is still to publish and whose effects failed, so the
    address is not yet anchored, is sent again with its `derived_from`, and the retry,
    which stores no text and applies the links (`writes._rebuild`), anchors over that
    document's parse record: it counts a read of the record's anchor rows and of the
    edges, and the record's section keys carry to the new document's sections. The retry
    plans as over no record, as at an empty address, and its record goes past the hidden
    one's version."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    theirs = await _their_parse(docs, seam, removed=removed)
    assert await _still_to_publish(seam, switch) == document_parses.LEFT_BEHIND
    out, over_hidden = await _write(seam, scope=OWN, derived_from=[])
    record = _record(seam)
    _emptied(docs, seam)
    assert await _still_to_publish(seam, switch) is None
    first, at_empty = await _write(seam, scope=OWN, derived_from=[])
    assert out.outcome == "unchanged"
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    assert [s.key for s in record["sections"]] == [s.key for s in _record(seam)["sections"]]
    assert record["tombstoned_at"] is None and record["version"] > theirs["version"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_the_reconcile_of_a_write_still_to_publish_anchors_as_over_no_parse_record(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the anchor reconcile of a write over a document its writer is not
    served, whose own row committed under the Postgres authority and was published later
    by the delivery worker, and whose effects failed, so the address is not yet anchored,
    plans over that document's parse record: it reads the record's anchor rows and the
    edges, and the record's section keys carry to the new document's sections. It plans as
    over no record, as at an empty address, with the same statements, and its record goes
    past the hidden one's version."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    theirs = await _their_parse(docs, seam, removed=removed)
    assert await _still_to_publish(seam, switch) == document_parses.LEFT_BEHIND
    mine = docs.documents[HIDDEN[1]]
    over_hidden = await _reconciled(docs, seam)
    record = _record(seam)
    _emptied(docs, seam)
    assert await _still_to_publish(seam, switch) is None
    at_empty = await _reconciled(docs, seam)
    assert Counter(w for w, _ in over_hidden) == Counter(w for w, _ in at_empty)
    assert (record["doc_version"], record["tombstoned_at"]) == (mine.version, None)
    assert [s.key for s in record["sections"]] == [s.key for s in _record(seam)["sections"]]
    assert record["version"] > theirs["version"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_confirm_before_the_reconcile_keys_the_text_as_over_no_parse_record(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when `marks.confirm`, on a document written over one its writer is not served
    and not yet anchored (its row still to publish, the write's effects failed), keys the
    text from that document's parse record (`marks_confirm._sections`): it would resolve a
    section by the hidden document's key, which the record the reconcile writes does not
    hold. It keys the text as at an empty address."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    await _their_parse(docs, seam, removed=removed)
    assert await _still_to_publish(seam, switch) == document_parses.LEFT_BEHIND
    over_hidden = await marks_confirm._sections(docs.documents[HIDDEN[1]])
    _emptied(docs, seam)
    assert await _still_to_publish(seam, switch) is None
    at_empty = await marks_confirm._sections(docs.documents[HIDDEN[1]])
    assert [s.key for s in over_hidden] == [s.key for s in at_empty]


async def _moved(seam: _Seam, src: DocumentRow) -> Sent:
    """The statements carrying `src`'s code state to another address sends
    (`anchoring.carry_code_state`, as `knowledge.move` runs it)."""
    dst = src.model_copy(update={"source_uri": "kb/moved.md"})
    at = naive_utc_now_ms()
    _, sent = await _sent(
        seam, lambda: anchoring.carry_code_state(src, dst, actor=src.actor, at=at)
    )
    return sent


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_move_before_the_reconcile_carries_as_from_no_parse_record(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a move of a document written over one its writer is not served and not
    yet anchored (its row still to publish, the write's effects failed) carries code state
    from that document's parse record: the record counts anchors, so the move reads the
    address's anchor rows, which a move from an address that holds no record does not. It
    carries as from no record."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    await _their_parse(docs, seam, removed=removed)
    assert await _still_to_publish(seam, switch) == document_parses.LEFT_BEHIND
    over_hidden = await _moved(seam, docs.documents[HIDDEN[1]])
    _emptied(docs, seam)
    assert await _still_to_publish(seam, switch) is None
    at_empty = await _moved(seam, docs.documents[HIDDEN[1]])
    assert _counted(over_hidden) == _counted(at_empty)


def _code_mark(at: datetime) -> Mark:
    """An open code mark of the hidden document's section, one part for a symbol."""
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=HIDDEN[0],
        source_uri=HIDDEN[1],
        cause="code",
        section_key="their-section",
        section_path=("Mine",),
        section_sha256="h1",
        at=at,
        mark_id="their-mark",
    )
    assert m is not None
    return m


async def _their_code_state(docs: DocumentWrites, seam: _Seam, *, effects_ran: bool) -> DocumentRow:
    """The hidden document of `_their_parse`, with an anchor row, a rests_on edge and an
    open code mark its own write stored, then deleted: its delete's effects tombstoned the
    row and the record, ended the edge and closed the mark `document_deleted`, at one
    instant, or they did not run, and all of it is live. Returns the deleted document."""
    await _their_parse(docs, seam, removed=True)
    live = docs.documents[HIDDEN[1]]
    at = naive_utc_now_ms()
    anchor = anchor_row(
        version=1,
        org=ORG,
        namespace=HIDDEN[0],
        source_uri=HIDDEN[1],
        anchor_key="k1",
        code_namespace="",
        path="src/billing.py",
        qualified_name="charge",
        anchored_commit="a" * 40,
        baseline_commit="a" * 40,
    )
    edge = document_links.link_row(
        org=ORG,
        namespace=HIDDEN[0],
        source_uri=HIDDEN[1],
        kind="rests_on",
        edge_id=str(uuid.uuid4()),
        target_namespace="team-arch",
        target_uri="decision:" + "a" * 16,
        target_revision=3,
    )
    wave = WavePlan(anchors=[anchor], links=[edge])
    identity = DocIdentity(live.agent, live.user_id, live.session_id)
    wave.marks.add(ORG, identity, before=None, after=_code_mark(at), actor=live.actor)
    await mark_writes.write_wave(wave, at=at)
    deleted_at = naive_utc_now_ms().replace(microsecond=0)  # stored to the second
    gone = live.model_copy(update={"version": live.version + 1, "superseded_at": deleted_at})
    docs.documents[HIDDEN[1]] = gone
    if effects_ran:
        await document_effects.after_delete(
            WriteContext.deleted(live, route="knowledge.delete", actor=live.actor)
        )
    return gone


async def _stored_nothing(
    monkeypatch: pytest.MonkeyPatch, seam: _Seam, *, sent: bool, found_absent: bool = False
) -> None:
    """The labelled write at the address, its row's insert cut off once the end of the
    hidden document ran: refused before the client sent it, so the row is known not to
    have landed, or sent and answered by a failure (`ch.write_attempts`). The write then
    reads the row back (`writes.RowSent.unlanded`): `found_absent`, the read finds none,
    so the row is known not to have landed; else the read fails, so it may have, and did
    not."""
    stored = writes.documents_repo.insert_one
    live_versions = writes._live_versions

    async def unread(*_: Any) -> Any:
        raise RuntimeError("the row was not read back")

    async def fails(row: Any, **_: Any) -> None:
        with write_attempt() if sent else nullcontext():
            raise RuntimeError("the insert was cut off")

    monkeypatch.setattr(writes.documents_repo, "insert_one", fails)
    if not found_absent:
        monkeypatch.setattr(writes, "_live_versions", unread)
    with pytest.raises(RuntimeError, match="cut off"):
        await _write(seam)
    monkeypatch.setattr(writes, "_live_versions", live_versions)
    monkeypatch.setattr(writes.documents_repo, "insert_one", stored)


async def _end_cut(monkeypatch: pytest.MonkeyPatch, seam: _Seam, *, marker: bool) -> None:
    """The labelled write at the address, the end of the hidden document cut off: at its
    first insert, of the episodes of the marks it closes (`document_marks.insert`), before
    anything of its wave lands, or once the insert of the record it stores as one no
    parse carries on from landed and was answered by a failure. Only that one insert
    fails, so what the end takes back lands. The end refuses the write, which stores
    nothing."""
    module = document_parses if marker else document_marks
    inserted = module.insert
    left = [1]  # the inserts still to cut

    async def cut(*a: Any, **kw: Any) -> None:  # (table, rows) of the marks, (rows) of a record
        if left and not marker and a[0] == document_marks.EPISODES:
            left.pop()
            raise RuntimeError("the insert was cut off")
        await inserted(*a, **kw)
        if left and marker and any(r["doc_version"] == document_parses.LEFT_BEHIND for r in a[0]):
            left.pop()
            raise RuntimeError("the insert was cut off")

    monkeypatch.setattr(module, "insert", cut)
    with pytest.raises(RuntimeError, match="cut off"):
        await _write(seam)
    monkeypatch.setattr(module, "insert", inserted)


async def _first_keys(docs: DocumentWrites, seam: _Seam) -> list[str]:
    """The section keys a first write of the hidden document's text gives, the address
    then emptied."""
    await writes.handle_knowledge_upsert(_body(THEIRS))
    keys = [s.key for s in _record(seam)["sections"]]
    _emptied(docs, seam)
    return keys


def _code_state(seam: _Seam) -> tuple[datetime | None, datetime | None, datetime | None]:
    """When the hidden document's anchor row was tombstoned, its edge ended and its mark
    closed: None for each that is live (open)."""
    (anchor,) = seam.newest("document_anchors", lambda r: r["source_uri"] == HIDDEN[1])
    (edge,) = seam.newest("document_links", lambda r: r["source_uri"] == HIDDEN[1])
    (mark,) = seam.newest("document_open_marks", lambda r: r["source_uri"] == HIDDEN[1])
    return anchor["tombstoned_at"], edge["tombstoned_at"], mark["tombstoned_at"]


def _revive_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The restore's read of the episodes its delete closed fails: `anchoring.revive`
    raises, which the restore logs and stands (`document_effects.guarded`)."""

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the episodes read failed")

    monkeypatch.setattr(document_marks, "closed_by_delete", fails)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize(
    ("effects_ran", "later", "revive_fails"),
    [
        (True, timedelta(0), False),
        (False, timedelta(0), False),
        (True, anchoring._REVIVE_WITHIN, False),
        (True, timedelta(0), True),
    ],
    ids=["delete-effects-ran", "delete-effects-deferred", "past-the-revive-window", "revive-fails"],
)
async def test_a_restore_after_a_write_that_did_not_land_finds_what_the_delete_left(
    monkeypatch: pytest.MonkeyPatch, effects_ran: bool, later: timedelta, revive_fails: bool
) -> None:
    """Fails when the parse record that ending a hidden document stores as one no parse
    carries on from (`document_parses.left_behind`) takes an instant other than the one
    the document's delete tombstoned it at, whether that delete's effects ran or the end
    ran them: once a write whose row may have landed, and did not, leaves the document at
    its address and it is restored, the restore (`anchoring.revive`) would find none of
    the anchor rows, edges and marks that delete tombstoned, ended or closed at that
    instant. Within the revive window all of them come back with the record, at the
    restored version, and the restored document's parse carries the record's section
    keys. Past it, or when the revive fails, the record stays as the end left it, none of
    them comes back, and that parse keys the text as a first write does."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    first = await _first_keys(docs, seam)
    hidden = await _their_code_state(docs, seam, effects_ran=effects_ran)
    await _stored_nothing(monkeypatch, seam, sent=True)
    left = _record(seam)
    restored = hidden.model_copy(update={"version": hidden.version + 1, "superseded_at": None})
    docs.documents[HIDDEN[1]] = restored
    ctx = WriteContext(
        ORG,
        HIDDEN[0],
        HIDDEN[1],
        "knowledge.restore",
        "human:hid",
        hidden,
        restored,
        inert_edges="revive",
    )
    if revive_fails:
        _revive_fails(monkeypatch)
    revive = anchoring.revive(hidden, restored, actor="human:hid", at=naive_utc_now_ms() + later)
    ran = await document_effects.guarded(revive, ctx)
    revived, state = _record(seam), _code_state(seam)
    await document_effects.after_publish(ctx)
    keys = [s.key for s in _record(seam)["sections"]]
    gone_at = left["tombstoned_at"]
    assert gone_at is not None and not document_parses.carried_on(left)
    assert ran is not revive_fails
    if later or revive_fails:
        assert revived == left
        assert state == (gone_at, gone_at, gone_at)
        assert keys == first != ["their-section"]
    else:
        assert (revived["doc_version"], revived["tombstoned_at"]) == (restored.version, None)
        assert document_parses.carried_on(revived)
        assert state == (None, None, None)
        assert keys == ["their-section"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize(
    "cut",
    [
        "known-not-landed",
        "found-absent",
        "may-have-landed",
        "end-cut-before-its-record",
        "end-cut-after-its-record",
    ],
)
async def test_the_owners_next_write_after_a_write_that_stored_nothing_keys_as_its_record_says(
    monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when the next write at a hidden document's address by that document's own
    writer, once a write over the deleted document that stored nothing ended it, keys its
    text other than the record that end left says. The record of this document, whose
    delete's effects never ran, is live. A write whose row is known not to have landed
    (never sent, or found absent when read back) puts back the record the end stored as
    one no parse carries on from, a tombstone once the end ran the delete's effects
    (`EndedLineage.take_back`), and an end cut before that record leaves it live, so the
    owner's write carries its section keys. A row that may have landed, or an end whose
    record insert may have landed, leaves it as one no parse carries on from
    (`document_parses.left_behind`), so the owner's write keys its text as a first write
    does. Its record is current, at its version."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    first = await _first_keys(docs, seam)
    theirs = await _their_parse(docs, seam, removed=False)
    if cut.startswith("end-cut-"):
        await _end_cut(monkeypatch, seam, marker=cut == "end-cut-after-its-record")
    else:
        await _stored_nothing(
            monkeypatch,
            seam,
            sent=cut != "known-not-landed",
            found_absent=cut == "found-absent",
        )
    left = _record(seam)
    await writes.handle_knowledge_upsert(_body(THEIRS))
    record = _record(seam)
    marked = cut in ("may-have-landed", "end-cut-after-its-record")
    assert (left == theirs) is (cut == "end-cut-before-its-record")
    assert (left["tombstoned_at"] is None) is (cut == "end-cut-before-its-record")
    assert document_parses.carried_on(left) is not marked
    assert left["doc_version"] == (document_parses.LEFT_BEHIND if marked else theirs["doc_version"])
    assert [s.key for s in record["sections"]] == (first if marked else ["their-section"])
    assert (record["doc_version"], record["tombstoned_at"]) == (
        docs.documents[HIDDEN[1]].version,
        None,
    )


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_an_end_cut_before_its_record_leaves_the_delete_effects_to_the_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write over a deleted document its writer is not served, whose delete's
    effects never ran (its anchor row, edge, open mark and record still live), and whose
    end is cut off before the record it stores (here at its first insert, the episode of
    the mark it closes), leaves that record a tombstone: the reconcile runs a deleted
    document's effects only while its record is live, so that document's anchor row
    would stay live, its edge live and its mark open. The record, the row, the edge and
    the mark still read as the delete left them, and the reconcile then runs the
    delete's effects: the anchor row tombstoned, the edge ended, the mark closed and the
    record a tombstone."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    await _their_code_state(docs, seam, effects_ran=False)
    theirs = _record(seam)
    await _end_cut(monkeypatch, seam, marker=False)
    left, state = _record(seam), _code_state(seam)
    await _reconciled(docs, seam)
    after = _record(seam)
    assert left == theirs and left["tombstoned_at"] is None
    assert state == (None, None, None)
    assert None not in _code_state(seam)
    assert after["tombstoned_at"] is not None and after["version"] > left["version"]
    assert document_parses.carried_on(after)


def _held_row(head: DocumentRow) -> dict[str, Any]:
    """The held row of the value `head`'s text keeps the placeholder of (`HELD`)."""
    return {
        "org": ORG,
        "namespace": head.namespace,
        "source_uri": head.source_uri,
        "item_id": "",
        "match_hmac": "f" * 64,
        "placeholder_ref": HELD_REF,
        "kind": "api_key",
        "source_name": "",
        "sealed_span": "sealed:their-value",
        "held_at": AT,
        "agent": "-",
        "user_id": head.user_id,
        "session_id": "-",
        "actor": "human:hid",
        "source_class": "asserted",
        "revision": head.revision,
        "chunk_idx": 0,
        "char_starts": [0],
        "preview": "The key: …",
        "state": "held",
        "decided_by": "",
        "decided_at": None,
        "removed": 0,
        "version": 1,
    }


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_places_none_of_its_held_values_again(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write over a document its writer is not served, whose text keeps the
    placeholder of a value that document held, places that held row again in its own
    document (`held_items.held_by_ref`): the sealed value, which its writer never read,
    and who held it would carry into the new document, and its insert into the request's
    counted work, where a write at an empty address finds no row for the placeholder.
    The new document holds no row of it, and the hidden document's row goes with its
    other held rows, as private work."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    retired = _retirements(monkeypatch)
    theirs = _held_row(_hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n"))
    seam.tables["knowledge_held_items"].append(theirs)
    seam.on("max(version) + 1) AS v", lambda sql, params: [{"v": 2}])  # `next_version`
    text = f"# Mine\n\nThe key: {HELD}\n"
    out, over_hidden = await _write(seam, text)
    placed = [r for r in seam.tables["knowledge_held_items"] if r is not theirs]
    _emptied(docs, seam)
    first, at_empty = await _write(seam, text)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    assert placed == []
    assert retired == [({HIDDEN[1]: []}, True)]


CLOUD = "AKIA" + "Q7" * 8  # a cloud key's shape, which the screen finds
HOLD_KEY = b"k" * 32


def _holding(monkeypatch: pytest.MonkeyPatch, *, at: tuple[str, str] = HIDDEN) -> str:
    """The screen open under the hold policy, with its hold key and no decisions; returns
    the reference of `CLOUD`'s placeholder at `at`, the hidden document's address."""

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return HOLD_KEY

    async def no_decisions(*_: Any, **__: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "hold")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", no_decisions)
    return screen.ref(screen.span_key(HOLD_KEY, CLOUD), screen.document_key(ORG, *at))


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_keeps_the_held_rows_of_its_own_values(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the retirement of a deleted hidden document's held rows, once a write's
    row is in over it, retires the write's own held row too: the new text holds a value
    the screen held, whose row the write stored, and only the hidden document's rows go.
    The retirement deletes each held row at the address whose reference it does not
    keep, as private work."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    own = _holding(monkeypatch)
    seam.on("max(version) + 1) AS v", lambda sql, params: [{"v": 2}])  # `next_version`
    theirs = _held_row(_hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n"))
    seam.tables["knowledge_held_items"].append(theirs)
    out, sent = await _write(seam, f"# Mine\n\nMy key: {CLOUD}\n")
    assert out.outcome == "published"
    # What the address holds once the retirement ran: the write's own row alone.
    (mine,) = seam.tables["knowledge_held_items"]
    held = (mine["source_uri"], mine["placeholder_ref"], mine["state"], mine["removed"])
    assert held == (HIDDEN[1], own, "held", 0)
    assert [private for what, private in sent if what == "execute knowledge_held_items"] == [True]


SHADOW = HIDDEN[0]
PLAIN = LabelSet((), (), "bot", "service_account")  # names no namespace: stored in the target
APART = LabelSet(("r1#0",), (), "bot", "service_account")  # names one: stored in the shadow
LONG = "# Theirs\n\n" + "Their own long text. " * 400


def _two_names(
    docs: DocumentWrites, monkeypatch: pytest.MonkeyPatch
) -> dict[str, dict[str, DocumentRow]]:
    """The target's documents kept apart from its shadow's, by name: each document store
    function `DocumentWrites` holds reads and writes those of the name it is given, an
    insert those of its row's name. Set over `_counting`'s."""
    names: dict[str, dict[str, DocumentRow]] = {NS: docs.documents, SHADOW: {}}

    def name_of(fn: str, a: tuple[Any, ...], k: dict[str, Any]) -> str:
        if fn == "insert_one":
            return str((a[0] if a else k["row"])["namespace"])
        if fn == "insert_many":
            return str((a[0] if a else k["rows"])[0]["namespace"])
        return str(a[1] if len(a) > 1 else k["namespace"])

    def under_name(fn: str, real: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def call(*a: Any, **k: Any) -> Any:
            if k.get("ch", "") is None:  # the default client, which the fakes stand for
                del k["ch"]
            held, docs.documents = docs.documents, names[name_of(fn, a, k)]
            try:  # none of the fakes awaits anything that suspends
                return await real(*a, **k)
            finally:
                docs.documents = held

        return call

    for module, fn, _ in _MODELLED:
        if module is documents_repo:
            monkeypatch.setattr(module, fn, under_name(fn, getattr(module, fn)))
    return names


def _labelled_as(monkeypatch: pytest.MonkeyPatch, label: LabelSet) -> None:
    """The op's label steps: each write labelled `label`, its label set's rows left
    unstored, under a scope that reads the target and no label set of its shadow, none
    of whose sets its loader read (as for a capped shadow); no audit row."""

    async def label_for_write(ctx: Any, declared: Any, *, replaced: Any = None) -> LabelSet:
        return label

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={})

    monkeypatch.setattr(write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(write_labels, "record_write", nothing)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(writes.audit, "emit", nothing)
    monkeypatch.setattr(writes.audit, "emit_unawaited", nothing)


async def _upsert_op(uri: str = HIDDEN[1]) -> KnowledgeUpsertOutput:
    return await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=uri, title="Mine", content=MINE)
    )


async def _add_op(uri: str = HIDDEN[1]) -> KnowledgeAddOutput:
    """A `knowledge.add` run in the shadow, whose other label sets its caller's label
    scope reads none of (`_labelled_as`'s loader). No wire caller names a derived shadow
    (`authz.check_preamble`), but the store-part hold depends on the org alone, which
    this case pins beside the upsert's; `_wire_add_op` is the add a caller sends."""
    return await writes.handle_knowledge_add(
        KnowledgeAddInput(org=ORG, namespace=SHADOW, source_uri=uri, title="Mine", content=MINE)
    )


async def _wire_add_op(uri: str = HIDDEN[1]) -> KnowledgeAddOutput:
    """A `knowledge.add` in the namespace, as a caller sends one."""
    return await writes.handle_knowledge_add(
        KnowledgeAddInput(org=ORG, namespace=NS, source_uri=uri, title="Mine", content=MINE)
    )


async def _bulk_op(uri: str = HIDDEN[1]) -> KnowledgeBulkAddOutput:
    """A bulk add of one entry whose label stores it apart, which refuses its `replaces`
    (`writes._apart`) once the entry has read its address under both names."""
    entry = {"source_uri": uri, "title": "Mine", "content": MINE, "replaces": ["kb/other.md"]}
    return await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=[entry])
    )


async def _op_world(
    monkeypatch: pytest.MonkeyPatch,
    label: LabelSet,
    op: Callable[[str], Awaitable[Any]],
    *,
    postgres: bool = False,
) -> tuple[DocumentWrites, _Seam, dict[str, dict[str, DocumentRow]]]:
    """`_world`, under either authority, with the target's and the shadow's documents
    apart and the op's label steps; then `op` at another address, left out, reads what
    the op reads once."""
    docs, seam = _world(monkeypatch, postgres=postgres)
    await _counting(docs, seam, monkeypatch)
    names = _two_names(docs, monkeypatch)
    _labelled_as(monkeypatch, label)
    await op("kb/warm-op.md")
    _emptied(docs, seam, names)
    return docs, seam, names


def _theirs(**over: Any) -> DocumentRow:
    """Another label's live document at the address, in the shadow."""
    fields = {"namespace": SHADOW, "label_set_id": 7, "user_id": "hid", "superseded_at": None}
    return _doc(HIDDEN[1], **(fields | over))


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_write_removes_a_hidden_document_under_the_other_name_as_private_work(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a `knowledge.upsert` stored in the target over another label's document
    in its derived shadow, which its writer is not served, removes that document, or reads
    the shadow again after for a row an erasure under way left live, as counted work under
    its claim before its row (`writes._head_after_removing_unserved`): its removal and
    that read run only because it is there, and a write at an empty address sends none of
    it. It goes as private work, under either authority."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op, postgres=postgres)
    theirs = _theirs()
    names[SHADOW][HIDDEN[1]] = theirs
    out, over_hidden = await _sent(seam, _upsert_op)
    gone, mine = names[SHADOW][HIDDEN[1]], names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    first, at_empty = await _sent(seam, _upsert_op)
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude={"doc_id"}) == first.model_dump(exclude={"doc_id"})
    assert gone.superseded_at is not None and gone.version > theirs.version
    assert (mine.namespace, mine.superseded_at, mine.label_set_id) == (NS, None, 0)
    assert ("store documents.insert_one", True) in over_hidden  # its tombstone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_hidden_documents_removal_records_what_a_write_at_an_empty_address_does(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when what a `knowledge.upsert` stored in the target over another label's
    document in its derived shadow leaves on the run's record of the reply's reads
    (`request_work.collect_served`) differs from a write at an empty address: the
    document's removal runs apart from the request, its effects' wave over the shadow
    included under the ClickHouse authority (`writes._remove_landed_over`,
    `document_effects._wave`; under Postgres its effects are its publication's), and the
    open marks that wave judges take the target's label scope, whose shadows it lets in
    are noted as a read under it notes them; the write's own read of the address takes
    the same scope. The writer reads another set of each target's shadow, so the record
    names the shadow of each namespace a scope was taken over, and a scope of another
    namespace taken only beside the hidden document would be noted."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op, postgres=postgres)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): (5,) for t in targets or () if not naming.is_shadow(t)}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def recorded() -> request_work.Served:
        with request_work.collect_served() as served:
            await _sent(seam, _upsert_op)
        return served

    names[SHADOW][HIDDEN[1]] = _theirs()
    over_hidden = await recorded()
    assert names[SHADOW][HIDDEN[1]].superseded_at is not None
    _emptied(docs, seam, names)
    assert over_hidden == await recorded()
    assert over_hidden.admitted == {SHADOW: {5}}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_a_hidden_documents_removal_logs_notes_and_learns_nothing_of_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when what the removal of another label's document under the other name, which
    a `knowledge.upsert`'s writer is not served, logs, notes or learns reaches the request
    (`writes._head_after_removing_unserved`): a line with the request id, a `degraded`
    note or a memo of the request, none of which a write at an empty address leaves. Its
    line is logged for the operator once the removal ends, from no request."""
    from server.observability import degradations
    from tests.unit.test_hidden_removals_private import _call, _Running

    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op)
    remove = writes._remove_landed_over

    async def noted(org: str, ns: str, doc: DocumentRow, held: Any) -> DocumentRow | None:
        writes.log.warning("the removal's line")
        degradations.note("documents", "removal", "its note", health=False)
        request_work.memo("removal")["learned"] = doc.version
        return await remove(org, ns, doc, held)

    monkeypatch.setattr(writes, "_remove_landed_over", noted)

    async def upsert() -> tuple[dict[str, Any], dict[str, list[str]]]:
        """The answer, and what each memo of the request learned, by key."""
        out = await _upsert_op()
        bag = request_work.current()
        assert bag is not None
        learned = {name: sorted(map(repr, memo)) for name, memo in bag.memos.items()}
        return out.model_dump(exclude={"doc_id"}), learned

    running = _Running()
    names[SHADOW][HIDDEN[1]] = _theirs()
    hidden = await _call(running, upsert, caplog)
    gone = names[SHADOW][HIDDEN[1]]
    _emptied(docs, seam, names)
    none = await _call(running, upsert, caplog)
    assert hidden.answer == none.answer
    assert "removal" not in hidden.answer[1]
    # The harness has no fleet to read: both writes log that alike, with the request id.
    assert (hidden.logs, hidden.notes, hidden.scheduled) == (none.logs, none.notes, none.scheduled)
    assert hidden.notes == [] and hidden.withheld is none.withheld
    assert hidden.apart.count("the removal's line") == 1
    assert gone.superseded_at is not None


async def _pending_op() -> None:
    """`_upsert_op`, its row committed and still to publish (`_rows_pending`), which it
    answers."""
    with pytest.raises(PublicationPending):
        await _upsert_op()


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_a_pending_write_removes_a_hidden_document_under_the_other_name_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.upsert` stored in the target over another label's document
    in its derived shadow, which its writer is not served, whose row commits under the
    Postgres authority and is still to publish, removes that document as counted work
    under its claim before its row (`writes._head_after_removing_unserved`): its removal
    runs only because it is there, and a write at an empty address sends none of it. It
    goes as private work, and the write's effects store its parse record before the
    refusal."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op, postgres=True)
    switch = _rows_pending(monkeypatch, effects=True)
    switch[0] = True
    theirs = _theirs()
    names[SHADOW][HIDDEN[1]] = theirs
    _, over_hidden = await _sent(seam, _pending_op)
    gone, mine = names[SHADOW][HIDDEN[1]], names[NS][HIDDEN[1]]
    parsed = seam.newest(
        "document_parses", lambda r: (r["namespace"], r["source_uri"]) == (NS, HIDDEN[1])
    )
    _emptied(docs, seam, names)
    _, at_empty = await _sent(seam, _pending_op)
    assert _counted(over_hidden) == _counted(at_empty)
    assert [r["doc_version"] for r in parsed] == [mine.version]
    assert gone.superseded_at is not None and gone.version > theirs.version
    assert (mine.namespace, mine.superseded_at, mine.label_set_id) == (NS, None, 0)
    assert ("store documents.insert_one", True) in over_hidden  # its tombstone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
async def test_a_write_beside_a_hidden_document_an_erasure_refuses_the_removal_of_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    """Fails when a `knowledge.upsert` stored in the target over another label's live
    document in its derived shadow, which its writer is not served and whose removal an
    erasure of that document refuses (`DocumentErased` at the tombstone's commit under the
    Postgres authority: the erasure's Postgres step ran, its ClickHouse step not yet, so
    the shadow still reads the live row), stores its row beside that row: the address
    would hold two current documents, one of them under erasure. The write is refused 409
    as a head moved under the other name, a guarded one too, whose conflict would name the
    target's head, which did not move; it stores nothing and the shadow's row stays."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op, postgres=True)
    theirs = _theirs()
    names[SHADOW][HIDDEN[1]] = theirs
    stored = {table: len(rows) for table, rows in seam.tables.items() if rows}
    committed = documents_repo.insert_one

    async def erased(row: Any, **kw: Any) -> None:
        if row["superseded_at"] is not None and row["namespace"] == SHADOW:
            raise DocumentErased()
        await committed(row, **kw)

    monkeypatch.setattr(documents_repo, "insert_one", erased)
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace=NS,
        source_uri=HIDDEN[1],
        title="Mine",
        content=MINE,
        expected_revision=0 if guarded else None,
    )
    written = len(docs.log)
    with pytest.raises(HeadMoved) as refused:
        await writes.handle_knowledge_upsert_op(body)
    assert (refused.value.status_code, refused.value.to_detail()) == (
        409,
        HeadMoved(HIDDEN[1]).to_detail(),
    )
    assert "row written" not in docs.log[written:]
    assert (names[NS], names[SHADOW]) == ({}, {HIDDEN[1]: theirs})
    assert {table: len(rows) for table, rows in seam.tables.items() if rows} == stored
    assert docs.chunks == []


def _labels_possible(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org may hold a labelled row (`label_scope.may_hold_labelled_rows`), as one with
    a label set does: the requests that read at an address hold their store figures back
    (`request_work.withhold_store_parts_in`)."""

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_labels_possible", possible)


# The store figures of a request's ledger row (`event_args.request_work_columns`).
_LEDGER_FIGURES = {
    event_args.RESULT_PREFIX + name
    for name in (
        "ch_statements",
        "ch_read_rows",
        "ch_read_bytes",
        "ch_elapsed_ms",
        "ch_refused",
        "pg_statements",
        "pg_elapsed_ms",
        "pg_wait_ms",
    )
} | {STORE_PARTS_WITHHELD}


async def _timed(
    op: Callable[[], Awaitable[Any]],
) -> tuple[Any, str, int, dict[str, str]]:
    """`op`'s answer, its `Server-Timing`, how many ClickHouse statements its work
    counted, and the store figures of its ledger row, run as one HTTP request."""
    work = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(work):
        out = await op()
        timing = server_timing_header(0, narrowed=False)
    ledger = event_args.request_work_columns(work)
    return out, timing, work.ch_statements, {k: ledger[k] for k in _LEDGER_FIGURES & set(ledger)}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
@pytest.mark.parametrize("op", [_upsert_op, _add_op], ids=["upsert", "add"])
async def test_a_labelled_write_answers_no_store_part_whatever_its_address_holds(
    monkeypatch: pytest.MonkeyPatch, removed: bool, op: Callable[..., Awaitable[Any]]
) -> None:
    """Fails when the `Server-Timing` of a `knowledge.upsert` or a `knowledge.add` in an
    org that may hold a labelled row carries a `ch` or `pg` part, or its ledger row a
    statement figure: the bytes its reads read, and the statements it counts, follow the
    document at its address, here a long one its writer is not served, which a write at
    an empty address does not read. The request still counts its statements; the answer
    and the ledger row leave them out, whatever the address holds."""
    docs, seam, names = await _op_world(monkeypatch, APART, op)
    _labels_possible(monkeypatch)
    names[SHADOW][HIDDEN[1]] = _theirs(superseded_at=None if removed else AT, content=LONG)
    _, over_hidden, counted, ledger_over = await _timed(op)
    _emptied(docs, seam, names)
    _, at_empty, _, ledger_empty = await _timed(op)
    assert over_hidden == at_empty == "app;dur=0"
    assert ledger_over == ledger_empty == {STORE_PARTS_WITHHELD: "true"}
    assert counted  # counted, and left out of the answer


@pytest.mark.asyncio
async def test_a_bulk_entry_refused_before_its_write_answers_no_store_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.bulk_add` in an org that may hold a labelled row, whose
    one entry is refused before its write is prepared (a label that stores it apart
    refuses its `replaces`), answers a `ch` or `pg` part: the entry's read of its address
    under both names read a long document its writer is not served, which a call at an
    empty address does not read, and the read of that document's label set by id (a
    capped shadow's) counts. The call answers the same refusal, and counts the same
    statements."""
    docs, seam, names = await _op_world(monkeypatch, APART, _bulk_op)
    _labels_possible(monkeypatch)
    names[SHADOW][HIDDEN[1]] = _theirs(content=LONG)
    start = len(seam.sent)
    out, over_hidden, _, _ = await _timed(_bulk_op)
    sent_over = seam.sent[start:]
    _emptied(docs, seam, names)
    start = len(seam.sent)
    first, at_empty, counted, _ = await _timed(_bulk_op)
    assert out.model_dump() == first.model_dump()
    assert [(o.outcome, o.refused and o.refused.code) for o in out.outcomes or ()] == [
        ("refused", "VALIDATION_FAILED")
    ]
    assert over_hidden == at_empty == "app;dur=0"
    assert _counted(sent_over) == _counted(seam.sent[start:])
    assert counted


OWN_KEPT, THEIR_KEPT = 8, 9  # the caller's kept set of the shadow, and another person's
# Reads the target and the caller's kept set; its loader read every set of the shadow.
_CLAIM_SCOPE = label_scope.LabelScope(
    targets=(NS,),
    shadows={SHADOW: (OWN_KEPT,)},
    loaded={SHADOW: frozenset({7, OWN_KEPT, THEIR_KEPT})},
    kept={SHADOW: frozenset({OWN_KEPT, THEIR_KEPT})},
)
# A capped shadow, none of whose sets its loader read: under ClickHouse a set of entries the
# caller holds, its own kept entry among them, is admitted by those entries alone. Postgres
# builds no `admit` (`namespace_labels._with_shadows`), so a set there is admitted only by
# its id among the sets its loader read.
_CAPPED_SCOPE = label_scope.LabelScope(
    targets=(NS,),
    capped=frozenset({SHADOW}),
    admit=label_scope.AdmitContext(reader=CALLER.lower()),
)
_OWN_UNREAD, _THEIR_UNREAD = (
    label_scope.label_identity([label_scope.kept_entry(p)], 0) for p in (CALLER, ANOTHER)
)
# The entries of each label set of the shadow, as `loom.label_sets` holds them.
_SETS: dict[int, list[str]] = {
    7: ["r1#0"],
    OWN_KEPT: [label_scope.kept_entry(CALLER)],
    THEIR_KEPT: [label_scope.kept_entry(ANOTHER)],
    _OWN_UNREAD: [label_scope.kept_entry(CALLER)],
    _THEIR_UNREAD: [label_scope.kept_entry(ANOTHER)],
}
# What a read of label sets by id is at the seam, by whether Postgres is the authority.
_BY_ID = {False: "read label_sets", True: "postgres statement"}


def _sets_answered(seam: _Seam, monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> None:
    """A read of label sets by id (`namespace_labels.sets_by_id`) answers `_SETS`: through
    the seam under ClickHouse, and under Postgres, in place of `_world`'s read that finds
    none, as one statement there that the seam records (`request_work.note_pg_statement`)."""

    def by_id(ids: Any) -> list[dict[str, Any]]:
        wanted = {set_ids.u64(int(i)) for i in ids}
        return [{"label_set_id": i, "input_namespaces": e} for i, e in _SETS.items() if i in wanted]

    seam.on("FROM loom.label_sets FINAL", lambda sql, params: by_id(params["ids"]))
    if not postgres:
        return

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        request_work.note_pg_statement(1.0)
        return {r["label_set_id"]: tuple(r["input_namespaces"]) for r in by_id(ids)}

    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)


def _kept_by(person: str, label: int) -> DocumentRow:
    """`person`'s live kept version at the address, in the shadow."""
    return _theirs(label_set_id=label, input_namespaces=[label_scope.kept_entry(person)])


async def _claim_world(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> tuple[_Seam, dict[str, dict[str, DocumentRow]]]:
    """`_world` with the target's and the shadow's documents apart, and label sets read by
    id answered (`_sets_answered`)."""
    docs, seam = _world(monkeypatch, postgres=postgres)
    await _counting(docs, seam, monkeypatch)
    _sets_answered(seam, monkeypatch, postgres=postgres)
    return seam, _two_names(docs, monkeypatch)


async def _judged(
    seam: _Seam,
    names: dict[str, dict[str, DocumentRow]],
    head: DocumentRow | None,
    scope: label_scope.LabelScope,
    rows: Rows = Rows.ADMITTED,
    target: DocumentRow | None = None,
) -> tuple[Any, Sent, dict[str, str]]:
    """The judgement under its claim (`writes._seen_under_claim`) of `head` at the address
    by a write that is not kept, inside an HTTP request, under `scope` and the per-item
    mode `rows`, with `target` the document under the target's name there: what it
    decides (HeadMoved for its 409), the statements it sent, and its request's work
    figures (`event_args.request_work_columns` of its bag), which `cost.summary` and the
    request's spans follow."""
    names[SHADOW] = {HIDDEN[1]: head} if head is not None else {}
    names[NS] = {HIDDEN[1]: target} if target is not None else {}
    body = KnowledgeUpsertInput(
        org=ORG, namespace=SHADOW, source_uri=HIDDEN[1], title="Mine", content=MINE
    )
    work, start = request_work.RequestWork(), len(seam.sent)
    with (
        _read_as(CALLER),
        per_item_scope.bound(PerItemScope(Items.ADMITTED, rows)),
        request_work.http_owner({}),
        request_work.bind(work),
    ):
        try:
            seen: Any = (await writes._seen_under_claim(body, head, scope)).seen
        except HeadMoved as e:
            seen = type(e)
    return seen, seam.sent[start:], event_args.request_work_columns(work)


class _AtClaim(NamedTuple):
    """A head a write that is not kept finds at its address under its claim, which its
    caller is not served under `scope` and the per-item mode `rows`, and whether the write
    is refused 409 over it."""

    head: Callable[[], DocumentRow]
    refused: bool
    rows: Rows = Rows.ADMITTED
    scope: label_scope.LabelScope = _CLAIM_SCOPE


_UNSERVED_AT_CLAIM: dict[str, _AtClaim] = {
    "another's kept version": _AtClaim(lambda: _kept_by(ANOTHER, THEIR_KEPT), True),
    "another's kept version, its set unread": _AtClaim(
        lambda: _kept_by(ANOTHER, _THEIR_UNREAD), True, scope=_CAPPED_SCOPE
    ),
    "own kept version, per-item none": _AtClaim(
        lambda: _kept_by(CALLER, OWN_KEPT), True, Rows.NONE
    ),
    "another label's document": _AtClaim(_theirs, False),
    "another label's document, its set unread": _AtClaim(_theirs, False, scope=_CAPPED_SCOPE),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_UNSERVED_AT_CLAIM))
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_the_claims_judgement_of_a_head_its_writer_is_not_served_counts_nothing(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, case: str
) -> None:
    """Fails when a write's judgement under its claim of the head at its address
    (`writes._seen_under_claim`), one its caller is not served, counts a statement that
    its judgement of an address that holds nothing does not: a read of the address under
    the other name, by a write that is not kept, that depends on the head (one made over
    a live kept version alone, say), or a read by id of a label set its loader did not
    read that counts, or runs more than once; or when that write does not read the other
    name at an empty address too. The request's counted statements and its work figures,
    which `cost.summary` and the request's spans follow, would tell such a head from none,
    and its kind from another label's document. Each answer stays: 409 (HeadMoved) over a
    kept version, and none over another label's document, which the write decides over as
    none."""
    at = _UNSERVED_AT_CLAIM[case]
    # Postgres builds no `admit` for a capped shadow (`namespace_labels._with_shadows`).
    scope = dataclasses.replace(at.scope, admit=None) if postgres else at.scope
    seam, names = await _claim_world(monkeypatch, postgres)
    seen, sent, columns = await _judged(seam, names, at.head(), scope, at.rows)
    none, at_empty, empty_columns = await _judged(seam, names, None, scope, at.rows)
    assert (seen, none) == (HeadMoved if at.refused else None, None)
    assert (_counted(sent), columns) == (_counted(at_empty), empty_columns)
    # The other name is read under the claim at an empty address too.
    assert _counted(at_empty)["store documents.get_one"] == 1
    # A set its loader did not read is read by id once, as private work.
    assert sent.count((_BY_ID[postgres], True)) == int(at.scope is _CAPPED_SCOPE)


@pytest.mark.asyncio
async def test_the_claims_judgement_reads_the_unread_set_of_a_served_kept_version_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write's judgement under its claim of the caller's own kept version,
    one it is served whose label set the loader of a capped shadow did not read, beside
    an older document under the other name, reads that set by id more than once. The
    write splits the address once, decides over that version, and reads the other name
    once as counted work. Under ClickHouse alone: Postgres builds no `admit` for a
    capped shadow (`_CAPPED_SCOPE`), so there a version whose set the loader did not
    read is never served."""
    seam, names = await _claim_world(monkeypatch, postgres=False)
    head = _kept_by(CALLER, _OWN_UNREAD)
    older = _doc(HIDDEN[1], version=head.version - 1)  # the target's, unlabelled
    seen, sent, _ = await _judged(seam, names, head, _CAPPED_SCOPE, target=older)
    assert seen is head
    assert sent.count((_BY_ID[False], True)) == 1
    assert _counted(sent)["store documents.get_one"] == 1  # the other name's


REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold


def _removal_unheld(monkeypatch: pytest.MonkeyPatch) -> None:
    """The op's label scope reads the target but its documents under `REMOVAL`, and no
    label set of its shadow."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={}, unheld={NS: (REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _batch_op(
    uri: str = HIDDEN[1], expected_revision: int | None = None
) -> KnowledgeBulkAddOutput:
    """A bulk add of one entry whose label names no namespace and drops none, which the
    batch writes (`writes.handle_knowledge_bulk_add`), guarded by `expected_revision`."""
    entry = {
        "source_uri": uri,
        "title": "Mine",
        "content": MINE,
        "expected_revision": expected_revision,
    }
    return await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=[entry])
    )


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
async def test_a_bulk_batch_over_a_hidden_head_answers_no_store_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.bulk_add` in an org that may hold a labelled row, whose one
    entry the batch writes over a long head under a removal its caller does not hold,
    answers a `ch` or `pg` part: the batch reads that head and removes it, which a call at
    an empty address does not, and no read of the address under both names
    (`source_claims.document_pair`) holds the figures back for it. The entry lands as at
    an empty address; the request still counts its statements."""
    docs, seam, names = await _batch_world(monkeypatch)
    hidden = _doc(HIDDEN[1], namespace=NS, reach_removed=[REMOVAL], content=LONG)
    names[NS][HIDDEN[1]] = hidden
    out, over_hidden, counted, _ = await _timed(_batch_op)
    stored = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    first, at_empty, _, _ = await _timed(_batch_op)
    assert [o.outcome for o in out.outcomes or ()] == ["published"]
    assert [o.outcome for o in first.outcomes or ()] == ["published"]
    assert (stored.superseded_at, stored.reach_removed) == (None, [])  # not the head's
    assert stored.version > hidden.version
    assert over_hidden == at_empty == "app;dur=0"
    assert counted  # counted, and left out of the answer


async def _batch_world(
    monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False
) -> tuple[DocumentWrites, _Seam, dict[str, dict[str, DocumentRow]]]:
    """`_op_world` for `_batch_op`, under either authority, in an org that may hold a
    labelled row, under a scope that leaves out the target's documents under `REMOVAL`, a
    removal its caller does not hold."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _batch_op, postgres=postgres)
    _labels_possible(monkeypatch)
    _removal_unheld(monkeypatch)
    return docs, seam, names


def _unheld(
    names: dict[str, dict[str, DocumentRow]],
    *,
    removed: bool,
    uri: str = HIDDEN[1],
    **over: Any,
) -> DocumentRow:
    """A document of the target at `uri`, the batch's address, under `REMOVAL`, which its
    caller is not served: live for the batch to remove, else deleted before."""
    fields = {"namespace": NS, "reach_removed": [REMOVAL], "user_id": "hid"} | over
    row = _doc(uri, superseded_at=None if removed else AT, **fields)
    names[NS][uri] = row
    return row


class _Called(NamedTuple):
    """What a `knowledge.bulk_add` call answered and left: its answer, the statements it
    sent, its `Server-Timing` and its ledger row's request work columns."""

    out: KnowledgeBulkAddOutput
    sent: Sent
    timing: str
    ledger: dict[str, str]

    def answer(self) -> dict[str, Any]:
        """The answer but for what follows the address's history: each document's id and
        each outcome's revision, which still numbers past a hidden head."""
        dumped = self.out.model_dump()
        for w in dumped["written"]:
            del w["doc_id"]
        for o in dumped["outcomes"]:
            del o["revision"]
        return dumped


async def _batch(
    seam: _Seam, content: str = MINE, *, uris: tuple[str, ...] = (HIDDEN[1],)
) -> _Called:
    """`_batch_op` of `content` at each of `uris`, run as one HTTP request with its own
    work."""
    entries = [{"source_uri": u, "title": "Mine", "content": content} for u in uris]
    start = len(seam.sent)
    work = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(work):
        out = await writes.handle_knowledge_bulk_add_op(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
        timing = server_timing_header(0, narrowed=False)
    return _Called(out, seam.sent[start:], timing, event_args.request_work_columns(work))


# What a stored row holds apart from its text and settings: its ids, its version and the
# revision that numbers past a hidden head, and the instants it was stored at.
_HISTORY = {"doc_id", "version", "revision", "ingested_at", "updated_at"}


def _alike(over_hidden: _Called, at_empty: _Called) -> None:
    """The two calls answered alike, counted the same statements and wrote the same
    `Server-Timing` and ledger figures, which hold the store parts back."""
    assert over_hidden.answer() == at_empty.answer()
    assert {o.outcome for o in over_hidden.out.outcomes or ()} == {"published"}
    assert _counted(over_hidden.sent) == _counted(at_empty.sent)
    assert over_hidden.timing == at_empty.timing == "app;dur=0"
    assert over_hidden.ledger == at_empty.ledger


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "names-a-person"])
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_bulk_batch_removes_a_hidden_head_as_private_work(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, named: bool
) -> None:
    """Fails when a `knowledge.bulk_add` batch whose entry lands over a live document its
    caller is not served removes it, reads the address again after
    (`writes._remove_unserved_many`, `writes._over_unserved`), or reads it whole under the
    claims because it names a person (`published_by`,
    `source_claims.heads_under_claim`), as counted work: its tombstone's statements, its
    delete's effects, its chunk counts and the whole row would show in the request's
    counted statements, which a call at an empty address does not send. The removal
    lands, as private work, before the row; the row stored and the ledger figures are
    those of the same call at an empty address, and the row names no person of the
    hidden one."""
    docs, seam, names = await _batch_world(monkeypatch, postgres=postgres)
    hidden = _unheld(names, removed=True, published_by="human:hid" if named else "")
    over_hidden = await _batch(seam)
    mine = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    at_empty = await _batch(seam)
    fresh = names[NS][HIDDEN[1]]
    _alike(over_hidden, at_empty)
    assert mine.model_dump(exclude=_HISTORY) == fresh.model_dump(exclude=_HISTORY)
    assert (mine.reach_removed, mine.published_by) == ([], "")
    assert mine.version > hidden.version + 1  # over the removal's tombstone
    assert ("store documents.insert_many", True) in over_hidden.sent  # its tombstone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_bulk_batch_over_a_hidden_head_retires_its_held_rows_as_private_work(
    monkeypatch: pytest.MonkeyPatch, removed: bool, postgres: bool
) -> None:
    """Fails when a `knowledge.bulk_add` batch whose entry lands over a document its
    caller is not served, whose text held a value the screen held, retires that
    document's held rows as counted work (`screening.after_stored` over that head): the
    DELETE would run only because the hidden text held a placeholder the new text drops,
    which a call at an empty address never sends. They go as private work once the row
    is in (`screening.retire_unserved`), as under a single write, the new text's own
    references kept."""
    docs, seam, names = await _batch_world(monkeypatch, postgres=postgres)
    retired = _retirements(monkeypatch)
    _unheld(names, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    over_hidden = await _batch(seam)
    _emptied(docs, seam, names)
    at_empty = await _batch(seam)
    _alike(over_hidden, at_empty)
    # The hidden document's, as private work, the new text keeping no reference; none
    # for the call at an empty address.
    assert retired == [({HIDDEN[1]: []}, True)]
    assert ("execute knowledge_held_items", True) in over_hidden.sent


def _theirs_held(head: DocumentRow) -> dict[str, Any]:
    """`_held_row` of `head` on a label the batch's caller reads: no removal, as an older
    build's relabel in place leaves a held row when it gives its document one."""
    return _held_row(head) | {"label_set_id": 0, "reach_removed": [], "label_carried": 1}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_bulk_batch_over_a_hidden_head_places_none_of_its_held_values_again(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a `knowledge.bulk_add` batch whose entry lands over a document its
    caller is not served, and whose text keeps the placeholder of a value that document
    held, places that held row again in its own document (`held_items.held_by_ref`, here
    a row on a label the caller reads): the sealed value, which its caller never read,
    and who held it would carry into the new document, and its insert into the request's
    counted work, where a call at an empty address finds no row for the placeholder.
    The new document holds no row of it, and the hidden document's row goes with its
    other held rows, as private work."""
    docs, seam, names = await _batch_world(monkeypatch)
    retired = _retirements(monkeypatch)
    theirs = _theirs_held(_unheld(names, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n"))
    seam.tables["knowledge_held_items"].append(theirs)
    seam.on("max(version) + 1) AS v", lambda sql, params: [{"v": 2}])  # `next_version`
    text = f"# Mine\n\nThe key: {HELD}\n"
    over_hidden = await _batch(seam, text)
    placed = [r for r in seam.tables["knowledge_held_items"] if r is not theirs]
    left = list(seam.tables["knowledge_held_items"])
    _emptied(docs, seam, names)
    at_empty = await _batch(seam, text)
    _alike(over_hidden, at_empty)
    assert placed == [] == seam.tables["knowledge_held_items"]
    assert left == []  # the hidden document's row went
    assert retired == [({HIDDEN[1]: []}, True)]


# A batch's addresses beside `HIDDEN[1]`: another live head and one deleted before, both
# under `REMOVAL`, and a served head.
HIDDEN_TOO, GONE, SERVED = "kb/hidden-too.md", "kb/gone.md", "kb/served.md"
THEIR_KEY = f"# Theirs\n\nThe key: {HELD}\n"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_bulk_batch_retires_its_hidden_heads_held_rows_in_one_private_statement(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a `knowledge.bulk_add` batch whose entries land over two live documents
    its caller is not served, one deleted before and one it is served, each of whose texts
    held a value the screen held, retires the hidden documents' held rows as counted work,
    or apart: they go in one private statement, after the served head's rows of the
    placeholders the new text drops, which the call counts as a write over a served
    document does. The batch removes both live heads in one private commit, and the call
    answers, stores and counts what the same call with the served head alone at its
    address does."""
    docs, seam, names = await _batch_world(monkeypatch, postgres=postgres)
    retired = _retirements(monkeypatch)
    uris = (HIDDEN[1], HIDDEN_TOO, GONE, SERVED)

    def served() -> None:
        head = _doc(SERVED, namespace=NS, content=THEIR_KEY)
        names[NS][SERVED] = head
        seam.tables["knowledge_held_items"].append(_held_row(head))

    for uri, removed in ((HIDDEN[1], True), (HIDDEN_TOO, True), (GONE, False)):
        head = _unheld(names, removed=removed, uri=uri, content=THEIR_KEY)
        seam.tables["knowledge_held_items"].append(_held_row(head))
    served()
    over_hidden = await _batch(seam, uris=uris)
    mine = {u: names[NS][u] for u in uris}
    held_over, retired_over = list(seam.tables["knowledge_held_items"]), list(retired)
    _emptied(docs, seam, names)
    retired.clear()
    served()
    at_empty = await _batch(seam, uris=uris)
    _alike(over_hidden, at_empty)
    for u in uris:
        assert mine[u].model_dump(exclude=_HISTORY) == names[NS][u].model_dump(exclude=_HISTORY)
    assert held_over == [] == seam.tables["knowledge_held_items"]
    # The served head's rows as counted work, then the hidden documents' in one private
    # statement; at empty addresses the served head's alone.
    assert retired_over == [
        ({SERVED: []}, False),
        ({HIDDEN[1]: [], HIDDEN_TOO: [], GONE: []}, True),
    ]
    assert retired == [({SERVED: []}, False)]
    retirements = [p for w, p in over_hidden.sent if w == "execute knowledge_held_items"]
    assert retirements == [False, True]
    tombstones = [p for w, p in over_hidden.sent if w == "store documents.insert_many"]
    assert tombstones.count(True) == 1  # both live heads in one commit


def _held_value(row: dict[str, Any]) -> dict[str, Any]:
    """A held row as stored, its value unsealed (each seal draws its own nonce), but for
    the revision that numbers past a hidden head and the instant it was held at."""
    value = secrets_at_rest.unseal(screening.HELD_SPAN_PURPOSE, row["sealed_span"])
    kept = {k: v for k, v in row.items() if k not in ("revision", "held_at")}
    return kept | {"sealed_span": value}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_bulk_batch_over_a_hidden_head_keeps_the_held_rows_of_its_own_values(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the retirement of a deleted hidden document's held rows, once a
    `knowledge.bulk_add` entry's row is in over it, retires the entry's own held row too,
    or retires them as counted work: the new text holds a value the screen held, whose
    row the batch stored, and only the hidden document's rows go, as private work. The
    held row stored is the one the same call stores at an empty address."""
    docs, seam, names = await _batch_world(monkeypatch)
    own = _holding(monkeypatch, at=(NS, HIDDEN[1]))
    seam.on("max(version) + 1) AS v", lambda sql, params: [{"v": 2}])  # `next_version`
    head = _unheld(names, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    seam.tables["knowledge_held_items"].append(_theirs_held(head))
    text = f"# Mine\n\nMy key: {CLOUD}\n"
    over_hidden = await _batch(seam, text)
    # What the address holds once the retirement ran: the entry's own row alone.
    (mine,) = seam.tables["knowledge_held_items"]
    _emptied(docs, seam, names)
    at_empty = await _batch(seam, text)
    _alike(over_hidden, at_empty)
    (fresh,) = seam.tables["knowledge_held_items"]
    held = (mine["source_uri"], mine["placeholder_ref"], mine["state"], mine["removed"])
    assert held == (HIDDEN[1], own, "held", 0)
    assert _held_value(mine) == _held_value(fresh)
    retirements = [p for w, p in over_hidden.sent if w == "execute knowledge_held_items"]
    assert retirements == [True]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects would run
@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
async def test_a_bulk_batch_over_a_hidden_head_an_erasure_refuses_the_removal_of_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    """Fails when a `knowledge.bulk_add` entry the batch writes over a live head its
    caller is not served, whose removal an erasure of that document refuses
    (`DocumentErased` at the tombstone's commit under the Postgres authority: the
    erasure's Postgres step ran, its ClickHouse step not yet, so the address still reads
    the live row), stores its row above that row or ends what that document left. The
    entry is refused 409, as a single write is, and one that sends `expected_revision`
    answers the `conflict` naming no head, as over a head moved since; the batch stores
    nothing for it."""
    docs, seam, names = await _batch_world(monkeypatch, postgres=True)
    hidden = _doc(HIDDEN[1], namespace=NS, reach_removed=[REMOVAL])
    names[NS][HIDDEN[1]] = hidden
    stored = {table: len(rows) for table, rows in seam.tables.items() if rows}
    committed = documents_repo.insert_many

    async def erased(rows: Any, **kw: Any) -> int:
        if any(r["superseded_at"] is not None for r in rows):
            raise DocumentErased()
        return await committed(rows, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", erased)
    written = len(docs.log)
    out = await _batch_op(expected_revision=0 if guarded else None)
    (outcome,) = out.outcomes or ()
    if guarded:
        assert (outcome.outcome, outcome.revision, outcome.refused) == ("conflict", 0, None)
    else:
        assert (outcome.outcome, outcome.refused and outcome.refused.code) == (
            "refused",
            HeadMoved(HIDDEN[1]).to_detail()["code"],
        )
    assert "row written" not in docs.log[written:]
    assert (names[NS], names[SHADOW]) == ({HIDDEN[1]: hidden}, {})
    assert {table: len(rows) for table, rows in seam.tables.items() if rows} == stored
    assert docs.chunks == []


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
async def test_a_write_over_a_head_under_erasure_is_refused_before_it_removes_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.upsert` stored in the target over a live head there that
    its caller is not served, whose removal an erasure of that head refuses
    (`DocumentErased` under the Postgres authority, its ClickHouse step not yet run, so
    the target still reads it live), goes on to remove another label's live document in
    the derived shadow before it is refused: the write stores nothing, so that removal
    would delete a document no row replaces. The write is refused 409 right after the
    head's removal, and the shadow's document stays, with no tombstone sent for it."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op, postgres=True)
    _removal_unheld(monkeypatch)
    hidden, theirs = _doc(HIDDEN[1], namespace=NS, reach_removed=[REMOVAL]), _theirs()
    names[NS][HIDDEN[1]], names[SHADOW][HIDDEN[1]] = hidden, theirs
    committed = documents_repo.insert_one
    tombstones: list[str] = []

    async def erased(row: Any, **kw: Any) -> None:
        if row["superseded_at"] is not None:
            tombstones.append(str(row["namespace"]))
            if row["namespace"] == NS:
                raise DocumentErased()
        await committed(row, **kw)

    monkeypatch.setattr(documents_repo, "insert_one", erased)
    with pytest.raises(HeadMoved) as refused:
        await _upsert_op()
    assert (refused.value.status_code, refused.value.to_detail()) == (
        409,
        HeadMoved(HIDDEN[1]).to_detail(),
    )
    assert tombstones == [NS]  # the head's, refused; none in the shadow
    assert (names[NS], names[SHADOW]) == ({HIDDEN[1]: hidden}, {HIDDEN[1]: theirs})


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_an_add_over_a_head_under_a_removal_answers_no_store_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.add` in an org that may hold a labelled row, over a long
    head in its namespace under a removal its caller does not hold, answers a `ch` or `pg`
    part, or its ledger row a statement figure: its reads of the address take that head
    (the head versions, the head row, the claim's version read), which an add at an empty
    address does not read. The add lands as at an empty address; the request still counts
    its statements."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _wire_add_op)
    _labels_possible(monkeypatch)
    _removal_unheld(monkeypatch)
    hidden = _doc(HIDDEN[1], namespace=NS, reach_removed=[REMOVAL], content=LONG)
    names[NS][HIDDEN[1]] = hidden
    out, over_hidden, counted, ledger_over = await _timed(_wire_add_op)
    stored = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    first, at_empty, _, ledger_empty = await _timed(_wire_add_op)
    differ = {"doc_id", "revision"}
    assert out.model_dump(exclude=differ) == first.model_dump(exclude=differ)
    assert out.outcome == "published"
    assert (stored.superseded_at, stored.reach_removed) == (None, [])  # not the head's
    assert stored.version > hidden.version
    assert over_hidden == at_empty == "app;dur=0"
    assert ledger_over == ledger_empty == {STORE_PARTS_WITHHELD: "true"}
    assert counted  # counted, and left out of the answer


def _noted(what: str) -> None:
    """Log a line, note a `degraded` note and fill a memo of the request, each named
    `what`."""
    writes.log.warning("%s's line", what)
    degradations.note("documents", what, f"{what}'s note", health=False)
    request_work.memo(what)["learned"] = True


def _noting_in_private(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    name: str,
    what: str,
    when: Callable[[dict[str, Any]], bool] = lambda k: True,
) -> None:
    """`module.name`, run as private work with keyword arguments `when` keeps, first logs,
    notes and learns `what` (`_noted`); run counted, as written."""
    real = getattr(module, name)

    async def noted(*a: Any, **k: Any) -> Any:
        if codes_only() and when(k):
            _noted(what)
        return await real(*a, **k)

    monkeypatch.setattr(module, name, noted)


class _Apart(logging.Handler):
    """Each line logged at INFO or above, with the request id it carries (None for none)."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[tuple[str, str | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.getMessage(), request_id_var.get()))


async def _in_request(
    seam: _Seam,
    op: Callable[[], Awaitable[Any]],
    caplog: pytest.LogCaptureFixture,
    *,
    marked: bool = False,
) -> tuple[Any, Counter[str], list[tuple[str, str | None]]]:
    """`op` as one HTTP request whose bag counts its statements and whose request id its
    log lines carry, which a mirror leg marked first when `marked`
    (`test_hidden_removals_private._call`): its world, whose answer is the op's (or its
    error) with the names of the memos the request filled, the statements it counted, and
    every line logged at INFO or above, with its request id."""
    from tests.unit.test_hidden_removals_private import _call, _Running

    async def call() -> tuple[Any, list[str]]:
        try:
            out = await op()
            answer = out.model_dump(exclude=_DIFFER)
        except Exception as e:  # noqa: BLE001 — the answer compared: the error, by its text
            answer = repr(e)
        bag = request_work.current()
        assert bag is not None
        return answer, sorted(bag.memos)

    start, lines = len(seam.sent), _Apart()
    caplog.set_level(logging.INFO, logger=writes.log.name)
    logging.getLogger().addHandler(lines)
    try:
        world = await _call(_Running(), call, caplog, marked=marked)
    finally:
        logging.getLogger().removeHandler(lines)
    return world, _counted(seam.sent[start:]), lines.lines


def _whole_reads_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole-row read under the claim (`heads_under_claim`, an own write's read by
    argument) learns and logs, as private work."""
    _noting_in_private(
        monkeypatch, documents_repo, "get_many_by_uris", "whole read", lambda k: "own_write" in k
    )


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_the_work_over_a_hidden_head_logs_notes_and_learns_nothing_of_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, removed: bool
) -> None:
    """Fails when what a `knowledge.upsert` over a document its writer is not served, under
    the name it lands in, logs, notes or learns reading that document whole under the
    claim because it names a person (`source_claims.heads_under_claim`), ending what it
    left (`document_effects.end_left_behind`) or retiring its held rows
    (`screening.retire_unserved`) reaches the request: a line with the request id, a
    `degraded` note or a memo of the request, none of which a write at an empty address
    leaves. Each line is logged for the operator once the work ends, from no request; the
    request answers, learns and counts what a write at an empty address does."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op)
    _labels_possible(monkeypatch)
    _removal_unheld(monkeypatch)
    _noting_in_private(monkeypatch, document_effects.drafts, "outdate_after", "end")
    _noting_in_private(monkeypatch, held_items, "retire_absent", "retirement")
    _whole_reads_noted(monkeypatch)
    content = f"# Theirs\n\nThe key: {HELD}\n"
    _unheld(names, removed=removed, content=content, published_by="human:hid")
    hidden, over_hidden, _ = await _in_request(seam, _upsert_op, caplog)
    _emptied(docs, seam, names)
    none, at_empty, _ = await _in_request(seam, _upsert_op, caplog)
    assert hidden.answer == none.answer  # the answer, and the memos the request filled
    assert over_hidden == at_empty
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)
    assert hidden.notes == []
    assert {"whole read's line", "end's line", "retirement's line"} <= set(hidden.apart)


def _take_back_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The take-back of what the end of a hidden document wrote learns and logs, then
    fails (`EndedLineage.take_back`'s wave)."""

    async def fails(*_: Any, **__: Any) -> None:
        _noted("take-back")
        raise RuntimeError("the take-back was cut off")

    monkeypatch.setattr(mark_writes, "write_wave", fails)


def _retirement_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retirement of a hidden document's held rows learns and logs, then fails; the
    write's own counted retirement runs."""
    real = held_items.retire_absent

    async def fails(*a: Any, **k: Any) -> None:
        if codes_only():
            _noted("retirement")
            raise RuntimeError("the retirement was cut off")
        await real(*a, **k)

    monkeypatch.setattr(held_items, "retire_absent", fails)


async def _their_record(names: dict[str, dict[str, DocumentRow]]) -> None:
    """The hidden document at the address under the target, written with its parse record
    and deleted since, under the removal entry the caller does not hold."""
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=HIDDEN[1], title="Theirs", content=THEIRS
    )
    await writes.handle_knowledge_upsert(body)
    row = names[NS][HIDDEN[1]]
    gone = {"version": row.version + 1, "superseded_at": AT, "reach_removed": [REMOVAL]}
    names[NS][HIDDEN[1]] = row.model_copy(update=gone)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("marked", [False, True], ids=["unmarked", "mirror-marked"])
@pytest.mark.parametrize(
    ("fails", "said"),
    [
        ("take-back", "what a write over a hidden document ended stays"),
        ("retirement", "screen: the held rows of a document a write replaced stay until its purge"),
    ],
)
async def test_a_failure_over_a_hidden_head_is_logged_from_no_request(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fails: str,
    said: str,
    marked: bool,
) -> None:
    """Fails when what a failed take-back of what a `knowledge.upsert` ended over a hidden
    document (`EndedLineage.take_back`, once the write's row is known not to have landed),
    or a failed retirement of that document's held rows (`screening.retire_unserved`),
    logs, notes or learns reaches the request: its failure line with the request id, a
    `degraded` note or a memo of the request. A write at an empty address leaves none of
    them, so they would tell the address held a document its writer cannot read. The
    lines are logged for the operator from no request, and the request answers, learns,
    notes and logs as at an empty address. In a request a mirror leg marked, whose
    diagnostics withhold lines, it fails when the failure line names the error's type:
    there it is the fixed text alone."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op)
    _labels_possible(monkeypatch)
    _removal_unheld(monkeypatch)
    if fails == "take-back":
        _take_back_fails(monkeypatch)
        await _their_record(names)

        async def cut(row: Any, **_: Any) -> None:  # refused before it was sent
            raise RuntimeError("the insert was cut off")

        monkeypatch.setattr(writes.documents_repo, "insert_one", cut)
    else:
        _retirement_fails(monkeypatch)
        _unheld(names, removed=False, content=f"# Theirs\n\nThe key: {HELD}\n")
    hidden, _, lines = await _in_request(seam, _upsert_op, caplog, marked=marked)
    _emptied(docs, seam, names)
    none, _, _ = await _in_request(seam, _upsert_op, caplog, marked=marked)
    assert hidden.answer == none.answer  # the answer, and the memos the request filled
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)
    assert hidden.notes == []
    failed = [(line, rid) for line, rid in lines if said in line]
    assert failed == [(said if marked else f"{said}: RuntimeError", None)]
    # Where the diagnostics withhold lines, the private work's own lines are dropped.
    assert (f"{fails}'s line" in hidden.apart) is not marked


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
async def test_a_bulk_batch_removal_of_a_hidden_head_logs_notes_and_learns_nothing_of_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a `knowledge.bulk_add` whose one entry the batch writes over a live head
    its caller is not served (here under a removal it does not hold) removes that head, or
    reads the address again after, as counted work (`writes._over_unserved`), or when what
    that removal logs, notes or learns reaches the request: a write at an empty address
    sends none of it and leaves no such line, note or memo. Its lines are logged for the
    operator once it ends, from no request."""
    docs, seam, names = await _batch_world(monkeypatch)
    real = writes._delete_stored

    async def noted(*a: Any, **k: Any) -> Any:
        _noted("removal")
        return await real(*a, **k)

    monkeypatch.setattr(writes, "_delete_stored", noted)
    hidden_row = _unheld(names, removed=True)
    hidden, over_hidden, _ = await _in_request(seam, _batch_op, caplog)
    stored = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    none, at_empty, _ = await _in_request(seam, _batch_op, caplog)
    outcomes = [[o["outcome"] for o in w.answer[0]["outcomes"]] for w in (hidden, none)]
    assert outcomes == [["published"], ["published"]]
    assert hidden.answer[1] == none.answer[1]  # the memos the request filled
    assert over_hidden == at_empty
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)
    assert hidden.notes == []
    assert hidden.apart.count("removal's line") == 1
    assert (stored.superseded_at, stored.reach_removed) == (None, [])
    assert stored.version > hidden_row.version + 1  # over the removal's tombstone


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
async def test_a_bulk_batch_logs_a_hidden_head_that_stays_from_no_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the line a `knowledge.bulk_add` logs for a head its caller is not served
    that a hold placed since the claim's read keeps (`writes._removed_unserved`) carries
    the request id: it is logged for the operator from no request, and the call logs and
    notes as one at an empty address. The entry is refused 422 `row_key_held`, as a single
    write's."""
    docs, seam, names = await _batch_world(monkeypatch)

    async def held(*_: Any, **__: Any) -> None:
        raise writes.LegalHoldError("held", namespace=NS, source_uri=HIDDEN[1])

    monkeypatch.setattr(writes, "_delete_stored", held)
    _unheld(names, removed=True)
    hidden, _, lines = await _in_request(seam, _batch_op, caplog)
    _emptied(docs, seam, names)
    none, _, _ = await _in_request(seam, _batch_op, caplog)
    outcomes = hidden.answer[0]["outcomes"]
    assert [(o["outcome"], o["refused"]["reason"]) for o in outcomes] == [
        ("refused", "row_key_held")
    ]
    assert [rid for line, rid in lines if "another label's document stays" in line] == [None]
    # The harness has no fleet to read: both calls log that alike, with the request id.
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
async def test_a_bulk_batch_builds_no_label_scope_in_its_private_work(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a `knowledge.bulk_add` whose one entry the batch writes over a live head
    its caller is not served builds a label scope inside the private work that removes
    that head (`writes._delete_stored` and the effects it runs) or reads it again: the
    scope the loader builds there (`namespace_labels.request_scope`, the loader a served
    process installs) would fill the request's scope memo (`namespace_labels.scope_memo`,
    which no copy of the request's memos keeps apart) and note what it admits on the
    request, which a call at an empty address does not. Every scope the call takes is
    built outside private work, and the call's scope memo holds the same scopes whatever
    its address holds."""
    from server.auth import context
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    docs, seam, names = await _op_world(monkeypatch, PLAIN, _batch_op)
    _labels_possible(monkeypatch)
    auth = AuthInfo(
        subject="ada", org=ORG, namespaces=(NS,), roles=(Role.WRITER,), is_service_account=False
    )
    built: list[bool] = []  # each scope the loader built: whether it ran as private work
    taken: list[bool] = []  # each scope the call took: whether it ran as private work

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(None)

    async def scope_of(auth: Any, org: str, targets: Any, removals: Any) -> label_scope.LabelScope:
        built.append(codes_only())
        return label_scope.LabelScope(targets=targets, unheld={NS: (REMOVAL,)})

    async def with_shadows(
        org: str, scope: label_scope.LabelScope, **_: Any
    ) -> label_scope.LabelScope:
        return scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        taken.append(codes_only())
        return await namespace_labels.request_scope(org, targets)

    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", scope_of)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(label_scope, "_loader", loader)
    real = writes._delete_stored
    removed: list[bool] = []

    async def delete_stored(*a: Any, **k: Any) -> Any:
        removed.append(codes_only())
        return await real(*a, **k)

    monkeypatch.setattr(writes, "_delete_stored", delete_stored)

    async def op() -> Any:
        """The batch as `auth`, then the scopes its memo holds, by key."""
        namespace_labels.scope_memo.set(None)
        token = context.current_auth_var.set(auth)
        try:
            out = await _batch_op()
            memo = namespace_labels.scope_memo.get()
            scopes.append(sorted(map(repr, memo[1])) if memo is not None else [])
            return out
        finally:
            context.current_auth_var.reset(token)

    scopes: list[list[str]] = []
    hidden_row = _unheld(names, removed=True)
    hidden, _, _ = await _in_request(seam, op, caplog)
    stored = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    none, _, _ = await _in_request(seam, op, caplog)
    outcomes = [[o["outcome"] for o in w.answer[0]["outcomes"]] for w in (hidden, none)]
    assert outcomes == [["published"], ["published"]]
    assert removed == [True]  # the removal ran, as private work
    assert stored.version > hidden_row.version + 1  # over the removal's tombstone
    assert built and taken and not any(built) and not any(taken)
    assert scopes[0] == scopes[1]
    assert hidden.answer[1] == none.answer[1]  # the memos the request filled


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the batch's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_bulk_batch_reads_a_hidden_head_that_names_a_person_as_private_work(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, removed: bool
) -> None:
    """Fails when a `knowledge.bulk_add` whose one entry the batch writes over a head its
    caller is not served (under a removal it does not hold), live for the batch to remove
    or deleted before, reads that head whole under the claim as counted work because it
    names a person (`published_by`, `source_claims.heads_under_claim`'s `unserved`), or
    when what that read logs, notes or learns reaches the request: a call at an empty
    address sends no such read. The entry lands as at an empty address, naming no person
    of the hidden head."""
    docs, seam, names = await _batch_world(monkeypatch)
    _whole_reads_noted(monkeypatch)
    hidden_row = _unheld(names, removed=removed, published_by="human:hid")
    hidden, over_hidden, _ = await _in_request(seam, _batch_op, caplog)
    stored = names[NS][HIDDEN[1]]
    _emptied(docs, seam, names)
    none, at_empty, _ = await _in_request(seam, _batch_op, caplog)
    outcomes = [[o["outcome"] for o in w.answer[0]["outcomes"]] for w in (hidden, none)]
    assert outcomes == [["published"], ["published"]]
    assert hidden.answer[1] == none.answer[1]  # the memos the request filled
    assert over_hidden == at_empty
    assert (hidden.logs, hidden.notes) == (none.logs, none.notes)
    assert "whole read's line" in hidden.apart
    assert (stored.published_by, stored.superseded_at) == ("", None)
    assert stored.version > hidden_row.version


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_an_add_in_an_org_with_no_labelled_row_keeps_its_store_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.add` in an org that holds no labelled row
    (`label_scope.may_hold_labelled_rows` answers no) holds its store figures back: no
    document there is hidden from any reader, so its `Server-Timing` keeps its `ch` part
    and its ledger row its statement figures."""
    await _op_world(monkeypatch, PLAIN, _wire_add_op)

    async def none_possible(org: str) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_labels_possible", none_possible)
    _, timing, counted, ledger = await _timed(_wire_add_op)
    assert counted
    assert re.search(rf'ch;dur=[0-9.]+;desc="{counted} statements?, ', timing)
    assert STORE_PARTS_WITHHELD not in ledger
    assert ledger[event_args.RESULT_PREFIX + "ch_statements"] == str(counted)


# Scopes that cannot tell the documents their caller reads from those it does not: the
# org's removals unread, a gate check of a lapsed entry unverified, or more removals than
# one read takes. Each hides a row carrying an entry its caller may hold.
UNJUDGED = pytest.mark.parametrize(
    ("unjudged", "refusal"),
    [
        (
            {"summary_unread": True, "removals_unverified": True},
            namespace_labels.LabelStateUnavailable,
        ),
        (
            {"unheld": {NS: (REMOVAL,)}, "removals_unverified": True},
            namespace_labels.LabelStateUnavailable,
        ),
        ({"summary_unread": True}, namespace_labels.LabelSetsPastBound),
    ],
    ids=["unread", "unverified", "past-bound"],
)


def _unjudged(monkeypatch: pytest.MonkeyPatch, unjudged: dict[str, Any]) -> None:
    """The op's label scope of the target, built with `unjudged`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={}, **unjudged)

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _refused[E: Exception](
    seam: _Seam, op: Callable[[], Awaitable[Any]], refusal: type[E]
) -> tuple[E, Sent]:
    """The refusal `op` answers, of exactly the type `refusal`, and the statements it
    sent first."""
    start = len(seam.sent)
    with pytest.raises(refusal) as refused:
        await _sent(seam, op)
    assert type(refused.value) is refusal
    return refused.value, seam.sent[start:]


async def _delete_op(uri: str = HIDDEN[1]) -> KnowledgeDeleteOutput:
    """A knowledge.delete of `uri`, as its op runs it."""
    return await writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=uri)
    )


async def _bulk_delete_op(uri: str = HIDDEN[1]) -> KnowledgeBulkDeleteOutput:
    """A knowledge.bulk_delete of `uri` alone, as its op runs it."""
    return await writes.handle_knowledge_bulk_delete_op(
        KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[uri])
    )


# Every op that writes or removes a document under its caller's label scope of the target.
SCOPED_WRITES = pytest.mark.parametrize(
    "op",
    [_upsert_op, _wire_add_op, _batch_op, _delete_op, _bulk_delete_op],
    ids=["upsert", "add", "bulk-add", "delete", "bulk-delete"],
)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@SCOPED_WRITES
@UNJUDGED
async def test_a_scope_that_cannot_judge_the_documents_refuses_the_write_first(
    monkeypatch: pytest.MonkeyPatch,
    op: Callable[[], Awaitable[Any]],
    unjudged: dict[str, Any],
    refusal: type[namespace_labels.LabelStateUnavailable],
) -> None:
    """A labelled write or delete at an address whose live document carries a removal
    entry, under a label scope that cannot tell whether its caller holds that entry: the
    scope hides the document though the caller may read it. Fails when the op decides
    over it as a document its caller is not served, removing it unannounced, past its
    protection, and landing its row as at an empty address, or when the refusal reads the
    address first, names it, or differs from the one at an address that holds nothing: it
    is decided on the scope alone, 503 `label_state_unavailable`, the document left live."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, op)
    _unjudged(monkeypatch, unjudged)
    served = _doc(
        HIDDEN[1],
        namespace=NS,
        reach_removed=[REMOVAL],
        superseded_at=None,
        protected_by="human:bob",
        protected_at=AT,
    )
    names[NS][HIDDEN[1]] = served
    refused, over_document = await _refused(seam, op, refusal)
    assert names[NS][HIDDEN[1]] == served and len(names[NS]) == 1
    assert not any("documents." in what for what, _ in over_document)
    assert HIDDEN[1] not in str(refused)
    _emptied(docs, seam, names)
    at_empty, sent = await _refused(seam, op, refusal)
    assert (str(at_empty), at_empty.extra) == (str(refused), refused.extra)
    assert over_document == sent
    assert not names[NS]


# Scopes that may hide a document of the derived shadow its caller reads, which no read of
# the sets at the address by their ids settles: the shadow's label sets went unread, or a
# set that carries items was refused without a check of every item.
SPLIT = pytest.mark.parametrize(
    ("unjudged", "refusal"),
    [
        ({"shadows_unread": True}, namespace_labels.LabelStateUnavailable),
        ({"items_unchecked": True}, namespace_labels.LabelStateUnavailable),
    ],
    ids=["shadows-unread", "items-unchecked"],
)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@SCOPED_WRITES
@SPLIT
async def test_a_scope_that_may_hide_a_shadow_document_refuses_the_write_first(
    monkeypatch: pytest.MonkeyPatch,
    op: Callable[[], Awaitable[Any]],
    unjudged: dict[str, Any],
    refusal: type[namespace_labels.LabelStateUnavailable],
) -> None:
    """A write or delete in the target at an address whose live document, which a person
    protected, is stored in the derived shadow under a label set the scope did not judge,
    so it reads as one the caller is not served though the caller may read it. Fails when
    the op removes it as the other name's document its caller is not served, unannounced
    and past its protection, or when the refusal reads the address first, names it, or
    differs from the one at an address that holds nothing: it is decided on the scope
    alone, marked safe to resend, the document left live."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, op)
    _unjudged(monkeypatch, unjudged)
    theirs = _theirs(protected_by="human:bob", protected_at=AT)
    names[SHADOW][HIDDEN[1]] = theirs
    refused, over_document = await _refused(seam, op, refusal)
    assert names[SHADOW][HIDDEN[1]] == theirs and len(names[SHADOW]) == 1
    assert not names[NS]
    assert not any("documents." in what for what, _ in over_document)
    assert HIDDEN[1] not in str(refused) and "bob" not in str(refused)
    assert refused.extra["retryable"] is True
    _emptied(docs, seam, names)
    at_empty, sent = await _refused(seam, op, refusal)
    assert (str(at_empty), at_empty.extra) == (str(refused), refused.extra)
    assert over_document == sent
    assert not names[SHADOW]


# Scopes that read the derived shadow short: more label sets than one read loads, whose
# unloaded sets it admits none of that carries items, or past a bound on the items the
# request checks. Each may hide a document of the shadow its caller reads; the op judges
# the sets of the documents at its addresses by their ids instead.
NARROWED = pytest.mark.parametrize(
    "short",
    [{"capped": frozenset({SHADOW})}, {"items_past_bound": True}],
    ids=["capped", "items-past-bound"],
)


def _whole(monkeypatch: pytest.MonkeyPatch, *, reads: bool) -> None:
    """The op's label scope of the target, which loads every set of the shadow and reads
    the set 7 when `reads`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (7,)} if reads else {},
            loaded={SHADOW: frozenset({7})},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


def _checking(
    targets: tuple[str, ...] | None,
    short: dict[str, Any],
    checked: Collection[tuple[str, int]],
    *,
    reads: bool,
) -> label_scope.LabelScope:
    """The op's label scope of the target, built with `short` by a build that checks the
    items of the sets `checked` alone, as a citation's does (`namespace_labels.citing`):
    one that checks the set 7's loads it, as read by its id, and reads it when `reads`;
    one that checks other sets' reads none. Each leaves out the rows of the target that
    `short` leaves out (`unheld`), which no check of the shadow's sets changes."""
    kept = {"capped": short.get("capped", frozenset()), "unheld": short.get("unheld", {})}
    if (SHADOW, 7) not in checked:
        return label_scope.LabelScope(targets=targets, shadows={}, **kept)
    return label_scope.LabelScope(
        targets=targets,
        shadows={SHADOW: (7,)} if reads else {},
        loaded={SHADOW: frozenset({7})},
        items_judged={SHADOW: frozenset({7})},
        **kept,
    )


def _judged_by_id(
    monkeypatch: pytest.MonkeyPatch, short: dict[str, Any], *, reads: bool
) -> dict[str, label_scope.LabelScope]:
    """The op's label scope of the target, built with `short`, until the op judges the sets
    at its address (`namespace_labels.citing`): a build that checks the set 7's items alone
    loads it, as read by its id, and reads it when `reads`; one that checks no set's items
    reads none. After that, the request's reads take the last scope the citation built, as
    the request's scopes then serve it (`namespace_labels.judged_at`). The dict holds that
    scope; clear it for a new request."""
    built: dict[str, label_scope.LabelScope] = {}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        checked = per_item_scope.current().checked_sets
        if checked is None:
            return built.get("cited") or label_scope.LabelScope(
                targets=targets, shadows={}, **short
            )
        return _checking(targets, short, checked, reads=reads)

    real = namespace_labels._cited_scope

    async def cited_scope(org: str, namespace: str) -> label_scope.LabelScope:
        built["cited"] = await real(org, namespace)
        return built["cited"]

    async def by_id(org: str, shadow: str, ids: frozenset[int]) -> tuple[Any, ...]:
        return ()

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(namespace_labels, "_cited_scope", cited_scope)
    monkeypatch.setattr(namespace_labels, "_unloaded_sets", by_id)
    return built


async def _outcome(seam: _Seam, op: Callable[[], Awaitable[Any]]) -> tuple[Any, Sent]:
    """What `op` answers, less what differs between runs (`_stripped`), or the refusal it
    raises, and the statements it sent, run as a request of its own (in a task, so
    nothing it judged outlives it)."""

    async def run() -> Any:
        return await op()

    start = len(seam.sent)
    try:
        out, _ = await _sent(seam, lambda: asyncio.create_task(run()))
    except Exception as e:  # noqa: BLE001 — a refusal is an outcome to compare
        return (type(e), str(e), getattr(e, "extra", None)), seam.sent[start:]
    return _stripped(out.model_dump()), seam.sent[start:]


def _stripped(value: Any) -> Any:
    """`value`, an answer's fields, less those that differ between runs (`_DIFFER`), at
    any depth."""
    if isinstance(value, dict):
        return {k: _stripped(v) for k, v in value.items() if k not in _DIFFER}
    if isinstance(value, list):
        return [_stripped(v) for v in value]
    return value


def _held(names: dict[str, dict[str, DocumentRow]]) -> dict[str, Any]:
    """What each name holds at each address: whose document, under which set, live or
    not, and its text."""
    return {
        name: {
            uri: (row.label_set_id, row.user_id, row.superseded_at is None, row.content)
            for uri, row in held.items()
        }
        for name, held in names.items()
    }


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@SCOPED_WRITES
@NARROWED
@pytest.mark.parametrize("reads", [True, False], ids=["served", "hidden"])
async def test_a_short_scope_decides_the_address_by_its_own_sets(
    monkeypatch: pytest.MonkeyPatch,
    op: Callable[[], Awaitable[Any]],
    short: dict[str, Any],
    reads: bool,
) -> None:
    """A write or delete in the target at an address whose live document is stored in the
    derived shadow under the set 7, past what the caller's scope reads of the shadow
    (`capped`, where a set that carries items is never admitted unloaded, or
    `items_past_bound`). Fails when the op decides otherwise than under a scope that reads
    the shadow whole: removing a document the caller reads as one it is not served, or
    refusing the write for the namespace's bound; or when, over a document the caller may
    not read, its answer or counted statements differ from those at an address that holds
    nothing. The op reads the heads at its address and judges their sets by their ids
    (`writes.judge_addresses`)."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, op)
    _whole(monkeypatch, reads=reads)
    names[SHADOW][HIDDEN[1]] = _theirs()
    whole, _ = await _outcome(seam, op)
    after_whole = _held(names)
    _emptied(docs, seam, names)
    built = _judged_by_id(monkeypatch, short, reads=reads)
    names[SHADOW][HIDDEN[1]] = _theirs()
    narrowed, over_document = await _outcome(seam, op)
    assert (narrowed, _held(names)) == (whole, after_whole)
    if reads:
        return
    _emptied(docs, seam, names)
    built.clear()
    at_empty, sent = await _outcome(seam, op)
    assert narrowed == at_empty
    assert _counted(over_document) == _counted(sent)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.parametrize(
    "op",
    # `knowledge.bulk_add` leaves a document stored under the other name of its address.
    [_upsert_op, _wire_add_op, _delete_op, _bulk_delete_op],
    ids=["upsert", "add", "delete", "bulk-delete"],
)
async def test_a_document_stored_since_the_write_judged_its_address_refuses_it(
    monkeypatch: pytest.MonkeyPatch, op: Callable[[], Awaitable[Any]]
) -> None:
    """A write or delete under a capped scope, which reads another set of the shadow,
    that judged its address while it held nothing, and then finds a document there in the
    shadow under a set it neither judged nor loaded (one stored since). Fails when the op
    decides over it as one its caller is not served, removing it unannounced though the
    caller may read it, or answering it as missing: it refuses, marked safe to resend, and
    leaves the document live (`write_labels.unjudged`)."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, op)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (5,)},
            loaded={SHADOW: frozenset({5})},
            capped=frozenset({SHADOW}),
        )

    async def by_id(org: str, shadow: str, ids: frozenset[int]) -> tuple[Any, ...]:
        return ()

    def held_nothing(uris: Any, heads: Any, scope: Any) -> write_labels.Judged:
        # The address as the write judged it, before the document was stored.
        return write_labels.Judged(frozenset(uris), ())

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(namespace_labels, "_unloaded_sets", by_id)
    monkeypatch.setattr(write_labels, "judgement", held_nothing)
    theirs = _theirs(label_set_id=9)
    names[SHADOW][HIDDEN[1]] = theirs
    outcome, _ = await _outcome(seam, op)
    assert names[SHADOW][HIDDEN[1]] == theirs and not names[NS]
    assert outcome[0] is namespace_labels.LabelStateUnavailable, outcome
    assert outcome[1] == write_labels.UNJUDGED_DOCUMENT_TEXT
    assert outcome[2]["retryable"] is True


def test_a_write_judges_a_document_at_its_address_by_what_it_judged_there() -> None:
    """`write_labels.unjudged` over the documents at an address a write judged: the sets
    of 7 (read) and 8 (hidden) were judged there, the scope loads and reads 7. Fails when
    a row the scope reads, one under a set judged hidden, one of the target, one at
    another address or one outside the write is refused, or when one under a set judged
    read that a scope hides, or one under a set stored since that the scope neither loads
    nor judges by its entries, is not."""
    scope = label_scope.LabelScope(
        targets=(NS,),
        shadows={SHADOW: (7,)},
        loaded={SHADOW: frozenset({7})},
        capped=frozenset({SHADOW}),
    )
    entries = ["r1#0"]
    plain_set = label_scope.label_identity(entries, 0)
    loads_plain = dataclasses.replace(scope, loaded={SHADOW: frozenset({7, plain_set})})
    heads = ({"label_set_id": 7}, {"label_set_id": 8})
    with write_labels.deciding_in_block():
        write_labels.deciding(
            NS, write_labels.Judged(frozenset({HIDDEN[1]}), heads, frozenset({7}))
        )
        assert not write_labels.unjudged(_theirs(), scope)
        assert not write_labels.unjudged(_theirs(label_set_id=8), scope)
        assert not write_labels.unjudged(_doc(HIDDEN[1], namespace=NS, label_set_id=0), scope)
        assert not write_labels.unjudged(
            _doc("kb/other.md", namespace=SHADOW, label_set_id=9), scope
        )
        assert not write_labels.unjudged(
            _theirs(label_set_id=plain_set, input_namespaces=entries), loads_plain
        )
        assert write_labels.unjudged(_theirs(), dataclasses.replace(scope, shadows={}))
        assert write_labels.unjudged(_theirs(label_set_id=9), scope)
        assert write_labels.unjudged(
            _theirs(label_set_id=plain_set, input_namespaces=entries), scope
        )
    assert not write_labels.unjudged(_theirs(label_set_id=9), scope)


# Each bound a refusal can name: the org's removal entries, then the shadow's sets that
# carry items and their item rows per request, then the shadow's sets per read.
_BOUNDS = ("LOOM_LABEL_REMOVALS_MAX", "(1,000)", "(20,000)", "(50,000)")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refused", "named"),
    [
        ({"summary_unread": True}, {"LOOM_LABEL_REMOVALS_MAX"}),
        ({"items_past_bound": True}, {"(1,000)", "(20,000)"}),
        ({"capped": frozenset({SHADOW})}, {"(50,000)"}),
        ("address", {"(1,000)", "(20,000)"}),
    ],
    ids=["removals", "items", "sets", "address"],
)
async def test_each_refusal_past_a_bound_names_that_bound_and_what_lifts_it(
    monkeypatch: pytest.MonkeyPatch, refused: dict[str, Any] | str, named: set[str]
) -> None:
    """Fails when a refusal past a bound names another bound than the one passed, or not
    what lifts it, or is marked otherwise than below: the org's removal entries past
    `label_removals_max`, which an operator raises (`namespace_labels.short_scope`); the
    shadow's sets that carry items or their item rows past what one request checks, or
    its sets past what one read loads, which no setting raises, each marked safe to
    resend, as raised before the op ran, after `retry_after_s`; and the sets of the
    documents at a write's own addresses past the item bounds
    (`namespace_labels.judged_at`), marked not `retryable`, with no retry hint and of the
    `configuration` category, which no SDK resends, since the same write is refused
    again."""
    done = "nothing was changed."
    if refused == "address":

        @asynccontextmanager
        async def past(*_: Any, **__: Any) -> Any:
            raise namespace_labels.LabelSetsPastBound("past")
            yield

        monkeypatch.setattr(namespace_labels, "citing", past)
        with pytest.raises(namespace_labels.LabelSetsPastBound) as raised:
            await namespace_labels.judged_at(ORG, NS, [_theirs().model_dump()], done)
        error: Exception | None = raised.value
    else:
        assert isinstance(refused, dict)
        error = namespace_labels.short_scope(label_scope.LabelScope(targets=(NS,), **refused), done)
    assert type(error) is namespace_labels.LabelSetsPastBound
    text = str(error)
    assert {b for b in _BOUNDS if b in text} == named, text
    lifts = "an operator raises" if "LOOM_LABEL_REMOVALS_MAX" in named else "no setting raises"
    assert lifts in text and done in text
    resent = refused != "address"
    detail = classified(error.to_detail(), 503)
    assert (detail["retryable"], detail.get("retry_after_s")) == (resent, 5 if resent else None)
    assert (detail["category"] == "configuration") is not resent
