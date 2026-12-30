"""A labelled document write over a head its writer is not served sends, outside private
work, the statements a write at the same address holding nothing sends, and answers and
stores the same: what depends on the hidden document (its removal, the whole-row read of
a head that names a person, its open drafts, the retirement of its held rows, the reads
its parse record would add to the write's anchoring) runs as private work or not at all.
The answer's `Server-Timing` carries no store part, wherever the write lands.

Statements are counted at the client seam (`_Seam`): each statement a store sends to the
ClickHouse client, and each one a pooled Postgres connection reports
(`request_work.note_pg_statement`), with whether it ran as private work. The document and
chunk stores are in memory (`DocumentWrites`), with no client below them: a call of one of
them counts as the statements its store function sends, none for a call whose list of
addresses, rows or hashes is empty, since each such function returns before its first
statement (`_MODELLED`). The confirm reads the Postgres authority adds for a head in its
state are not counted.

A defect these fail on: a write that removes a live hidden head or re-reads its address
after, re-reads a hidden head whole because it names a person, outdates the hidden
document's open drafts, retires its held rows, or counts the chunks it supersedes, as
counted work; one whose own anchoring reads anchor rows or edges because the address
holds a hidden document's parse record, or carries that record's section keys; one that
retires held rows when its own row did not land; and an answer whose store part tells
the statements or bytes a hidden document cost."""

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
from server.core.diagnostics import codes_only
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
from server.knowledge.app import writes
from server.knowledge.domain import screen
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import document_drafts, document_parses, held_items
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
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


def _emptied(docs: DocumentWrites, seam: _Seam) -> None:
    """The address as one that never held a document."""
    docs.documents.clear()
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


async def _timed(content: str = MINE) -> tuple[str, int]:
    """The labelled write's `Server-Timing`, and how many ClickHouse statements its work
    counted."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        await writes.handle_knowledge_upsert(_body(content), scope=UNSERVED)
        return server_timing_header(0, narrowed=False), work.ch_statements


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_labelled_write_answers_no_store_part_whatever_its_address_holds(
    monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when the `Server-Timing` of a write a label scope decides carries a `ch` or
    `pg` part: the bytes its head reads read, and the statements it counts, follow the
    document at its address, here a long one its writer is not served, which a write at
    an empty address does not read. The request still counts its statements; the answer
    leaves them out, whatever the address holds."""
    docs, seam = _world(monkeypatch)
    await _counting(docs, seam, monkeypatch)
    _hidden(docs, removed=removed, content="# Theirs\n\n" + "Their own long text. " * 400)
    over_hidden, counted = await _timed()
    _emptied(docs, seam)
    at_empty, _ = await _timed()
    assert over_hidden == at_empty == "app;dur=0"
    assert counted  # counted, and left out of the answer
