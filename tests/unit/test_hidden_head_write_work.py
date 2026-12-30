"""A labelled document write over a head its writer is not served sends, outside private
work, the statements a write at the same address holding nothing sends, and answers and
stores the same: what depends on the hidden document (its removal, under the write's name
or the other one, the whole-row read of a head that names a person, its open drafts, the
retirement of its held rows, the reads its parse record would add to the write's
anchoring, the read of its label set by id, the read of the address under the other name
that a kept version would call for under the claim) runs as private work or not at all,
and none of its held values is placed again in the new document. The exception is a live
head a hold keeps, which no case here writes over: its anchors and marks stay at the
address, and the write answers its open marks. The `Server-Timing` of `knowledge.upsert`
and `knowledge.bulk_add` carries no store part, whatever the address holds.

Statements are counted at the client seam (`_Seam`): each statement a store sends to the
ClickHouse client, and each one a pooled Postgres connection reports
(`request_work.note_pg_statement`), with whether it ran as private work. The document and
chunk stores are in memory (`DocumentWrites`), with no client below them: a call of one of
them counts as the statements its store function sends, none for a call whose list of
addresses, rows or hashes is empty, since each such function returns before its first
statement (`_MODELLED`). The confirm reads the Postgres authority adds for a head in its
state are not counted.

A defect these fail on: a write that removes a live hidden head, under its own name or
the other one, or re-reads its address after, re-reads a hidden head whole because it
names a person, reads a hidden head's label set by id, reads the address under the other
name under its claim because a kept version it is not served is there, outdates the
hidden document's open drafts or retires its held rows, as counted work; one that skips
the chunk count a write at an empty address sends; one whose own anchoring reads anchor
rows or edges because the address holds a hidden document's parse record, or carries that
record's section keys; one that places a hidden document's held row again, retires the
write's own held row with the hidden document's, or retires held rows when its own row
did not land; and an answer whose store part tells the statements or bytes a hidden
document cost."""

from __future__ import annotations

import contextvars
import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest

from server.core import label_scope, per_item_scope, pg, request_work, set_ids
from server.core.diagnostics import codes_only
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import screening, writes
from server.knowledge.domain import screen
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import document_drafts, document_parses, held_items
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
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

# Admits no labelled document; its loader read the shadow's sets, the hidden one's (7) too.
UNSERVED = label_scope.LabelScope(targets=(NS,), shadows={}, loaded={HIDDEN[0]: frozenset({7})})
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
    lands in `tables`, from which the routes answer each address's newest parse record
    and each draft's newest version."""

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
        return await super().execute(sql, params, **kw)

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


def _body(content: str = MINE) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri=HIDDEN[1], title="Mine", content=content
    )


async def _write(seam: _Seam, content: str = MINE) -> tuple[KnowledgeUpsertOutput, Sent]:
    """The labelled write of `content` at the hidden document's address, and the
    statements it sent."""
    start = len(seam.sent)
    out = await writes.handle_knowledge_upsert(_body(content), scope=UNSERVED)
    return out, seam.sent[start:]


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
    # The hidden document's own write recorded its parse; its section has its own key.
    await writes.handle_knowledge_upsert(_body("# Mine\n\nTheir text.\n"))
    (theirs,) = seam.tables["document_parses"]
    seam.tables["document_parses"] = [
        theirs
        | {
            "sections": [s._replace(key="their-section") for s in theirs["sections"]],
            "explicit_anchors": 2,
            "parse_version": 1,
            "version": theirs["version"] + AHEAD_NS,  # stored by a clock ahead of this one
        }
    ]
    row = docs.documents[HIDDEN[1]]
    gone = {} if removed else {"version": row.version + 1, "superseded_at": AT}
    docs.documents[HIDDEN[1]] = row.model_copy(update={"label_set_id": 7, **gone})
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
    keep."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    own = _holding(monkeypatch)
    retired = _retirements(monkeypatch)
    seam.on("max(version) + 1) AS v", lambda sql, params: [{"v": 2}])  # `next_version`
    theirs = _held_row(_hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n"))
    seam.tables["knowledge_held_items"].append(theirs)
    out, _ = await _write(seam, f"# Mine\n\nMy key: {CLOUD}\n")
    assert out.outcome == "published"
    (mine,) = [r for r in seam.tables["knowledge_held_items"] if r is not theirs]
    assert (mine["placeholder_ref"], mine["state"], mine["removed"]) == (own, "held", 0)
    assert retired == [({HIDDEN[1]: [own]}, True)]
    kept = retired[0][0][HIDDEN[1]]
    assert mine["placeholder_ref"] in kept and theirs["placeholder_ref"] not in kept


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
    with request_work.http_owner({}):
        await op("kb/warm-op.md")
    _emptied(docs, seam, names)
    return docs, seam, names


def _theirs(**over: Any) -> DocumentRow:
    """Another label's live document at the address, in the shadow."""
    fields = {"namespace": SHADOW, "label_set_id": 7, "user_id": "hid", "superseded_at": None}
    return _doc(HIDDEN[1], **(fields | over))


async def _sent(seam: _Seam, op: Callable[[], Awaitable[Any]]) -> tuple[Any, Sent]:
    """`op`'s answer inside an HTTP request, as the op runs, and the statements it sent."""
    start = len(seam.sent)
    with request_work.http_owner({}):
        out = await op()
    return out, seam.sent[start:]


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
    with request_work.http_owner({}), request_work.bind(work):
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
# its id among the loaded ones.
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


def _sets_answered(seam: _Seam, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read of label sets by id (`namespace_labels.sets_by_id`) answers `_SETS`: through
    the seam under ClickHouse, and under Postgres as one pooled statement the seam counts
    (`request_work.note_pg_statement`)."""

    def by_id(ids: Any) -> list[dict[str, Any]]:
        wanted = {set_ids.u64(int(i)) for i in ids}
        return [{"label_set_id": i, "input_namespaces": e} for i, e in _SETS.items() if i in wanted]

    seam.on("FROM loom.label_sets FINAL", lambda sql, params: by_id(params["ids"]))
    fetch_rows = pg.fetch_rows

    async def pg_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.label_sets" not in sql:
            return await fetch_rows(sql, *args)
        request_work.note_pg_statement(1.0)
        return [r | {"label_set_id": set_ids.pg_int64(r["label_set_id"])} for r in by_id(args[2])]

    monkeypatch.setattr(pg, "fetch_rows", pg_rows)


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
    _sets_answered(seam, monkeypatch)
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
            seen: Any = await writes._seen_under_claim(body, head, scope)
        except HeadMoved as e:
            seen = type(e)
    return seen, seam.sent[start:], request_work_columns(work)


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
    its judgement of an address that holds nothing does not: a write that is not kept,
    over a live kept version, that reads the address under the other name to compare
    against, though a kept version its caller is not served refuses it 409 whatever that
    name holds; or a read by id of a label set its loader did not read that counts, or
    runs more than once. The request's counted statements and its work figures, which
    `cost.summary` and the request's spans follow, would tell such a head from none, and
    its kind from another label's document. Each answer stays: 409 (HeadMoved) over a kept
    version, and none over another label's document, which the write decides over as
    none."""
    at = _UNSERVED_AT_CLAIM[case]
    seam, names = await _claim_world(monkeypatch, postgres)
    seen, sent, columns = await _judged(seam, names, at.head(), at.scope, at.rows)
    none, at_empty, empty_columns = await _judged(seam, names, None, at.scope, at.rows)
    assert (seen, none) == (HeadMoved if at.refused else None, None)
    assert (_counted(sent), columns) == (_counted(at_empty), empty_columns)
    # A set its loader did not read is read by id once, as private work.
    assert sent.count((_BY_ID[postgres], True)) == int(at.scope is _CAPPED_SCOPE)


@pytest.mark.asyncio
async def test_the_claims_judgement_reads_the_unread_set_of_a_served_kept_version_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write's judgement under its claim of the caller's own kept version,
    one it is served whose label set the loader of a capped shadow did not read, reads
    that set by id more than once: to split the head, and again to split it beside the
    older document under the other name. The write decides over that version, and reads
    the other name as counted work. Under ClickHouse alone: Postgres builds no `admit`
    for a capped shadow (`_CAPPED_SCOPE`), so there a version whose set the loader did
    not read is never served."""
    seam, names = await _claim_world(monkeypatch, postgres=False)
    head = _kept_by(CALLER, _OWN_UNREAD)
    older = _doc(HIDDEN[1], version=head.version - 1)  # the target's, unlabelled
    seen, sent, _ = await _judged(seam, names, head, _CAPPED_SCOPE, target=older)
    assert seen is head
    assert sent.count((_BY_ID[False], True)) == 1
    assert _counted(sent)["store documents.get_one"] == 1  # the other name's
