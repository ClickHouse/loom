"""A labelled document write over a head its writer is not served sends, outside private
work, the statements a write at the same address holding nothing sends, and answers and
stores the same: what depends on the hidden document (its removal, under the write's name
or the other one, the whole-row read of a head that names a person, its open drafts, the
retirement of its held rows, the reads its parse record would add to the anchoring of the
write, of a retry of it or of the reconcile of a row still to publish, the read of its
label set by id) runs as private work or not at all, and none of its held values is placed
again in the new document. The exception is a live document whose removal was refused (a
hold, unreadable holds, a moved head), which no case here writes over: its anchors, marks
and held rows stay at the address, and the write, as counted work, answers its open marks
and stores its open drafts `outdated`. The `Server-Timing` of `knowledge.upsert` and
`knowledge.bulk_add` carries no store part, whatever the address holds.

Statements are counted at the client seam (`_Seam`): each statement a store sends to the
ClickHouse client, and each one a pooled Postgres connection reports
(`request_work.note_pg_statement`), with whether it ran as private work. The document and
chunk stores are in memory (`DocumentWrites`), with no client below them: a call of one of
them counts as the statements its store function sends, none for a call whose list of
addresses, rows or hashes is empty, since each such function returns before its first
statement (`_MODELLED`). The confirm reads the Postgres authority adds for a head in its
state are not counted. Each write runs with its own request work, so a memo one read fills
serves the request's later reads.

A defect these fail on: a write that removes a live hidden head, under its own name or the
other one, or re-reads its address after, re-reads a hidden head whole because it names a
person, reads a hidden head's label set by id, outdates the hidden document's open drafts
or retires its held rows, as counted work; one that skips the chunk count a write at an
empty address sends; anchoring, by the write, a retry of it or the reconcile of its row
once published, that reads anchor rows or edges because the address holds a hidden
document's parse record, or carries that record's section keys; one that places a hidden
document's held row again, retires the write's own held row with the hidden document's, or
retires held rows when its own row did not land; and an answer whose store part tells the
statements or bytes a hidden document cost."""

from __future__ import annotations

import contextvars
import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.core import label_scope, pg, request_work
from server.core.datetimes import naive_utc_now_ms
from server.core.diagnostics import codes_only
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import anchor_reconcile, anchoring, screening, writes
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.domain import screen
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import document_drafts, document_parses, held_items
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow, ReconcileRow
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.document_store_fake import DocumentWrites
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
_DIFFER = {"doc_id", "revision"}  # the hidden head's revision still numbers the write's
_TABLE = re.compile(r"\bloom\.(\w+)")
_LINKS = document_parses._LINK_FIELDS  # an `md_links` element's fields, in column order

Sent = list[tuple[str, bool]]  # (what each statement was, whether it ran as private work)


def _size(answer: Any) -> int:
    """The bytes a statement's answer reads, as its summary would count them."""
    return len(json.dumps(answer, default=str))


class _Seam(RecordingCH):
    """The ClickHouse client every store reaches (`ch.get_client`), answering a read no
    route names with no rows. Each statement is noted in the request's work as the client
    notes its summary, its bytes those of its answer, and kept in `sent`; each insert
    lands in `tables`, from which the routes answer each address's newest parse record,
    each draft's newest version and the held rows, and the retirement of held rows
    deletes from it."""

    def __init__(self) -> None:
        super().__init__(strict=False)
        self.sent: Sent = []
        self.tables: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        self.on("FROM loom.document_parses FINAL", self._parses)
        self.on("FROM loom.document_drafts FINAL", self._drafts)
        self.on("placeholder_ref IN {refs:Array(String)}", self._held_by_ref)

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
        """The newest version of each row of `table` that `keep` keeps, by its key: every
        column but the version and what a version changes."""
        key = ("org", "namespace", "source_uri", "draft_id")
        found: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in self.tables[table]:
            k = tuple(str(r.get(c, "")) for c in key)
            if keep(r) and (k not in found or found[k]["version"] <= r["version"]):
                found[k] = r
        return list(found.values())

    def _parses(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """`document_parses.records`, its named tuples as the driver reads them (dicts)."""
        uris = set(params.get("uris", ()))
        rows = self.newest(
            "document_parses",
            lambda r: (
                (r["org"], r["namespace"]) == (params["org"], params.get("ns"))
                and r["source_uri"] in uris
            ),
        )
        return [
            r
            | {
                "sections": [s._asdict() for s in r["sections"]],
                "fm_links": [{"kind": k, "address": a} for k, a in r["fm_links"]],
                "md_links": [dict(zip(_LINKS, x, strict=True)) for x in r["md_links"]],
            }
            for r in rows
        ]

    def _drafts(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The open drafts of documents (`document_drafts.open_of_documents`) or drafts
        by id (`full_rows`)."""
        docs = {tuple(d) for d in params.get("docs", ())}
        keys = {(ns, uri, str(i)) for ns, uri, i in params.get("keys", ())}

        def keep(r: dict[str, Any]) -> bool:
            at = (r["namespace"], r["source_uri"])
            return r["org"] == params["org"] and (at in docs or (*at, str(r["draft_id"])) in keys)

        rows = self.newest("document_drafts", keep)
        if "state = 'open'" in sql:
            rows = [r for r in rows if r["state"] == "open"]
        return [r | {"bytes": len(r["content"].encode())} for r in rows]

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
    """`op`'s answer and the statements it sent, run as one request with its own work
    (`request_work.RequestWork`): a memo one of its reads fills serves its later reads, as
    in a served request."""
    start = len(seam.sent)
    with request_work.bind(request_work.RequestWork()):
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
    seam; `_counting` is the caller's, once its own fakes are in."""
    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    _removal_runs(monkeypatch, postgres=postgres)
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
    await writes.handle_knowledge_upsert(_body("# Mine\n\nTheir text.\n"))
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


def _rows_pending(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """While the switch it returns holds True, each live row stored at the hidden
    document's address commits under the Postgres authority and is still to publish
    (`PublicationPending`): the write runs none of its effects, which the delivery
    worker's reconcile, or a retry of the write, runs later. Set under `_counting`."""
    switch = [False]
    committed = documents_repo.insert_one

    async def insert_one(row: Any, **kw: Any) -> None:
        await committed(row, **kw)
        if switch[0] and row["superseded_at"] is None and row["source_uri"] == HIDDEN[1]:
            raise PublicationPending()

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    return switch


async def _still_to_publish(seam: _Seam, switch: list[bool]) -> None:
    """The write with `derived_from`, by a writer served its own documents, its row
    committed and still to publish."""
    switch[0] = True
    try:
        with pytest.raises(PublicationPending):
            await _write(seam, scope=OWN, derived_from=[])
    finally:
        switch[0] = False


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
    under the Postgres authority and is still to publish, is sent again with its
    `derived_from`, and the retry, which stores no text and applies the links
    (`writes._rebuild`), anchors over that document's parse record: it counts a read of
    the record's anchor rows and of the edges, and the record's section keys carry to
    the new document's sections. The retry plans as over no record, as at an empty
    address, and its record goes past the hidden one's version."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    theirs = await _their_parse(docs, seam, removed=removed)
    await _still_to_publish(seam, switch)
    out, over_hidden = await _write(seam, scope=OWN, derived_from=[])
    record = _record(seam)
    _emptied(docs, seam)
    await _still_to_publish(seam, switch)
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
    by the delivery worker, plans over that document's parse record: it reads the
    record's anchor rows and the edges, and the record's section keys carry to the new
    document's sections. It plans as over no record, as at an empty address, with the
    same statements, and its record goes past the hidden one's version."""
    docs, seam = _world(monkeypatch, postgres=True)
    switch = _rows_pending(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    theirs = await _their_parse(docs, seam, removed=removed)
    await _still_to_publish(seam, switch)
    mine = docs.documents[HIDDEN[1]]
    over_hidden = await _reconciled(docs, seam)
    record = _record(seam)
    _emptied(docs, seam)
    await _still_to_publish(seam, switch)
    at_empty = await _reconciled(docs, seam)
    assert Counter(w for w, _ in over_hidden) == Counter(w for w, _ in at_empty)
    assert (record["doc_version"], record["tombstoned_at"]) == (mine.version, None)
    assert [s.key for s in record["sections"]] == [s.key for s in _record(seam)["sections"]]
    assert record["version"] > theirs["version"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_a_restore_after_a_write_that_did_not_land_carries_the_record_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the parse record that ending a hidden document stores as one no parse
    carries on from (`document_parses.left_behind`) stays so once a write whose row did
    not land leaves that document at its address and it is restored: the restored
    document's next parse would read its own record as none and key its sections anew.
    The restore revives the record as the delete left it, at the restored version."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    await _their_parse(docs, seam, removed=False)
    hidden = docs.documents[HIDDEN[1]]

    async def fails(row: Any, **_: Any) -> None:
        raise RuntimeError("the insert was cut off")

    monkeypatch.setattr(writes.documents_repo, "insert_one", fails)
    with pytest.raises(RuntimeError, match="cut off"):
        await _write(seam)
    left = _record(seam)
    restored = hidden.model_copy(update={"version": hidden.version + 1, "superseded_at": None})
    await anchoring.revive(hidden, restored, actor="human:hid", at=naive_utc_now_ms())
    record = _record(seam)
    assert left["tombstoned_at"] is not None and not document_parses.carried_on(left)
    assert (record["doc_version"], record["tombstoned_at"]) == (restored.version, None)
    assert [s.key for s in record["sections"]] == ["their-section"]
    assert document_parses.carried_on(record)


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


def _holding(monkeypatch: pytest.MonkeyPatch) -> str:
    """The screen open under the hold policy, with its hold key and no decisions; returns
    the reference of `CLOUD`'s placeholder at the hidden document's address."""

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
    return screen.ref(screen.span_key(HOLD_KEY, CLOUD), screen.document_key(ORG, *HIDDEN))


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


async def _bulk_op(uri: str = HIDDEN[1]) -> KnowledgeBulkAddOutput:
    """A bulk add of one entry whose label stores it apart, which refuses its `replaces`
    (`writes._apart`) once the entry has read its address under both names."""
    entry = {"source_uri": uri, "title": "Mine", "content": MINE, "replaces": ["kb/other.md"]}
    return await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=[entry])
    )


async def _op_world(
    monkeypatch: pytest.MonkeyPatch, label: LabelSet, op: Callable[[str], Awaitable[Any]]
) -> tuple[DocumentWrites, _Seam, dict[str, dict[str, DocumentRow]]]:
    """`_world` with the target's and the shadow's documents apart and the op's label
    steps; then `op` at another address, left out, reads what the op reads once."""
    docs, seam = _world(monkeypatch)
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
async def test_a_write_removes_a_hidden_document_under_the_other_name_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.upsert` stored in the target over another label's document
    in its derived shadow, which its writer is not served, removes that document as
    counted work once it is published: the reads of both names under the claim, the
    read of its label set by id (a capped shadow's) and its removal run only because it
    is there, as does that read when the op splits the address's documents, and a write
    at an empty address sends none of them. It goes as private work."""
    docs, seam, names = await _op_world(monkeypatch, PLAIN, _upsert_op)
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


async def _timed(op: Callable[[], Awaitable[Any]]) -> tuple[Any, str, int]:
    """`op`'s answer, its `Server-Timing`, and how many ClickHouse statements its work
    counted."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await op()
        return out, server_timing_header(0, narrowed=False), work.ch_statements


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_labelled_write_answers_no_store_part_whatever_its_address_holds(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the `Server-Timing` of a `knowledge.upsert` carries a `ch` or `pg`
    part: the bytes its reads read, and the statements it counts, follow the document at
    its address, here a long one its writer is not served, which a write at an empty
    address does not read. The request still counts its statements; the answer leaves
    them out, whatever the address holds."""
    docs, seam, names = await _op_world(monkeypatch, APART, _upsert_op)
    names[SHADOW][HIDDEN[1]] = _theirs(superseded_at=None if removed else AT, content=LONG)
    _, over_hidden, counted = await _timed(_upsert_op)
    _emptied(docs, seam, names)
    _, at_empty, _ = await _timed(_upsert_op)
    assert over_hidden == at_empty == "app;dur=0"
    assert counted  # counted, and left out of the answer


@pytest.mark.asyncio
async def test_a_bulk_entry_refused_before_its_write_answers_no_store_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.bulk_add` whose one entry is refused before its write is
    prepared (a label that stores it apart refuses its `replaces`) answers a `ch` or `pg`
    part: the entry's read of its address under both names read a long document its
    writer is not served, which a call at an empty address does not read, and the read of
    that document's label set by id (a capped shadow's) counts. The call answers the
    same refusal, and counts the same statements."""
    docs, seam, names = await _op_world(monkeypatch, APART, _bulk_op)
    names[SHADOW][HIDDEN[1]] = _theirs(content=LONG)
    start = len(seam.sent)
    out, over_hidden, _ = await _timed(_bulk_op)
    sent_over = seam.sent[start:]
    _emptied(docs, seam, names)
    start = len(seam.sent)
    first, at_empty, counted = await _timed(_bulk_op)
    assert out.model_dump() == first.model_dump()
    assert [(o.outcome, o.refused and o.refused.code) for o in out.outcomes or ()] == [
        ("refused", "VALIDATION_FAILED")
    ]
    assert over_hidden == at_empty == "app;dur=0"
    assert _counted(sent_over) == _counted(seam.sent[start:])
    assert counted
