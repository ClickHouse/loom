"""Main's document tables as the migration suite seeds them (`content_scale_suites.migration`):
an org's documents written in batches through the row builders and stores main's write path
calls, and the fixture of every kind of row the content cutover carries beside them.

A first write, a superseded version, a delete and an upload are written as `knowledge.add`
and `knowledge.delete` write them (`writes._version_rows`, the copy rows and chunks as
`chunk_writes.insert_chunks` stores them, `documents.insert_many`,
`document_effects.after_publish_many`), a namespace's batch at a time and with none of the
checks a request makes before it stores, so every table a first write fills is filled. A
batch whose commit's lease ended before its publication did is committed, as the op that
answers PUBLICATION_PENDING is: it is counted, never written again, and the product's
delivery publishes it (`deliver_owed`). An upload is a document written with its original's
bytes, which `blobs.put` stores where the deployment keeps originals (the bucket, for the
suite) and `loom.document_catalog` names, as `knowledge.add`'s `original_bytes_b64` does; no
extractor runs, and the text is the corpus text.
tests/integration/test_bench_content_scale_main_pg.py writes one document of each kind
both ways and compares the rows of every table keyed by org.

Nothing is embedded. A chunk's vector copy row (`loom.chunk_ivf`) is built by main's
builder (`vector_copy.copy_rows`) and written by a `Vectors`, which fills in its vector:
the suite's copies the vector the ladder's load landed on its shard, inside ClickHouse.

Each per-document table the guard names (`content_cutover.CARRIED_TABLES`) that no
materialized view fills takes a row for a guarded document, its key and version columns
set as a write keys its document's rows and every other column its default: no one op
writes them all, and the copy carries each by those columns alone. A table whose sort key
does not name the address takes it in the key's String columns, so each document's row
has a key of its own (`Guarded`).

Holds, the source hold and the user erasures that wait on them go through their ops'
handlers (`knowledge.legal_hold.place`, `erasure.request`), in this process.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from bench import content_scale_load as load
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import ch, instances, pg, shard_replaced_tables
from server.core.pg_lease import PublicationPending
from server.embedding.embedder import Embedder
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app.handlers import handle_erasure_request
from server.identity.app import namespace_autoregister
from server.knowledge.api.models_knowledge import KnowledgeAddInput
from server.knowledge.api.models_legal_holds import (
    HoldTargetInput,
    KnowledgeLegalHoldPlaceInput,
)
from server.knowledge.app import (
    content_cutover,
    document_effects,
    document_gate,
    pg_delivery,
    writes,
)
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.legal_holds import handle_knowledge_legal_hold_place
from server.knowledge.domain import vector_copy
from server.knowledge.domain.chunking import TextShape
from server.knowledge.domain.document_gate import NO_NEW_TEXT
from server.knowledge.domain.legal_holds import MAX_TARGETS
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import blobs, sources
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.knowledge.store.chunks import ChunkInsertRow
from server.knowledge.store.documents import DocumentInsertRow, DocumentRow
from server.memory.app.provenance import writer_actor
from server.operations.base import Role
from server.settings import settings

# The ladder's writer: a service account, whose documents are filed under user `-` but the
# held ones, each under one of `ERASED_USERS` users an end-user token names.
WRITER = "ladder-writer"
ADMIN = "ladder-admin@ladder.invalid"
# The fixture's shares, each of the org's documents: a document takes a kind when its place
# (`kinds_of`) modulo its share is its residue, so the kinds fall on documents apart.
SHARES: Mapping[str, tuple[int, int]] = {
    "superseded": (10, 1),
    "deleted": (100, 2),
    "guarded": (10, 3),
    "upload": (10, 4),
    "held": (1000, 5),
}
# The user erasures that wait on the document holds, each of a user whose documents are
# all held: 100, so each waits on its holds' documents.
ERASED_USERS = 100
# An upload's original: its text's bytes, as a text file.
UPLOAD_TYPE = "text/plain"


def _place(i: int) -> int:
    """Document `i` moved on by one place each round of the namespace deal (`load.DEAL`),
    which gives a namespace the documents of some residues of the deal's length: so each
    namespace holds every kind at its share, not one kind each."""
    return i + i // len(load.DEAL)


def kinds_of(i: int) -> frozenset[str]:
    """The fixture kinds document `i` of the org takes (`SHARES`)."""
    at = _place(i)
    return frozenset(k for k, (every, residue) in SHARES.items() if at % every == residue)


def user_of(i: int) -> str:
    """The user a held document `i` is filed under: its erasure waits on its hold."""
    return f"ladder-user-{(_place(i) // SHARES['held'][0]) % ERASED_USERS}"


@dataclass(frozen=True)
class Doc:
    """A document of the fixture: its index in the corpus, namespace, address and text,
    the user it is filed under, its tags, and the kinds it takes."""

    i: int
    namespace: str
    uri: str
    text: str
    user_id: str = "-"
    tags: tuple[str, ...] = ()
    kinds: frozenset[str] = frozenset()

    @property
    def title(self) -> str:
        return self.uri


def fixture_doc(i: int, namespace: str, uri: str, text: str, tags: Sequence[str] = ()) -> Doc:
    """Document `i` of the corpus at `uri`, with the kinds `kinds_of` gives it."""
    kinds = kinds_of(i)
    user = user_of(i) if "held" in kinds else "-"
    return Doc(i, namespace, uri, text, user, tuple(tags), kinds)


class Vectors(Protocol):
    """What writes a batch's vector copy rows, each built by `vector_copy.copy_rows` with
    a placeholder vector, filling in the vector it stores."""

    async def write(self, copies: Sequence[Mapping[str, Any]]) -> None: ...


class PlaceholderVectors:
    """Copy rows stored with their placeholder vector: for a test, which compares their
    other columns."""

    async def write(self, copies: Sequence[Mapping[str, Any]]) -> None:
        await vector_copy_repo.insert_copy_rows([dict(c) for c in copies])


@dataclass
class Written:
    """What a writer stored: its documents by namespace, the chunks main's copy holds and
    the live ones among them (the current versions of the documents not deleted), how many
    documents took each kind, the rows whose commit left their publication to the delivery
    (`pending`), and the addresses a hold is to keep, by namespace, with the users they are
    filed under."""

    documents: Counter[str] = field(default_factory=Counter)
    chunks: int = 0
    live_chunks: int = 0
    kinds: Counter[str] = field(default_factory=Counter)
    pending: int = 0
    held: dict[str, list[str]] = field(default_factory=dict)
    users: set[str] = field(default_factory=set)

    def add(self, other: Written) -> None:
        self.documents += other.documents
        self.chunks += other.chunks
        self.live_chunks += other.live_chunks
        self.kinds += other.kinds
        self.pending += other.pending
        for namespace, uris in other.held.items():
            self.held.setdefault(namespace, []).extend(uris)
        self.users |= other.users


def writer_auth(org: str, namespace: str, user_id: str = "-") -> AuthInfo:
    """The ladder writer's token on `namespace`, naming `user_id` as its end user unless
    `-`."""
    return AuthInfo(
        subject=WRITER,
        org=org,
        namespaces=(namespace,),
        roles=(Role.WRITER,),
        is_service_account=True,
        read_user_id="" if user_id == "-" else user_id,
    )


def admin_auth(org: str, namespaces: Sequence[str]) -> AuthInfo:
    """An org admin's token over `namespaces`, who places the holds and asks the
    erasures."""
    return AuthInfo(
        subject=ADMIN,
        org=org,
        namespaces=tuple(namespaces),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )


@contextlib.contextmanager
def acting(auth: AuthInfo) -> Iterator[None]:
    """In-process calls in this block act as `auth`."""
    before = current_auth()
    set_current_auth(auth)
    try:
        yield
    finally:
        set_current_auth(before)


def last_window_cut(text: str, chunks: int) -> str:
    """`text` without its last window of `chunks` about equal ones: a superseded version,
    which its document's current version extends by that window."""
    if chunks <= 1:
        return text[: len(text) // 2]
    return text[: round(len(text) * (chunks - 1) / chunks)]


@dataclass
class _Version:
    """One version a batch stores: its document, text and original, the row it goes
    over, and its rows once built."""

    doc: Doc
    text: str
    prior: DocumentRow | None
    original: writes.Original = ("", 0, "", "")
    row: DocumentInsertRow | None = None
    chunks: list[ChunkInsertRow] = field(default_factory=list)


class Writer:
    """Main's rows of an org's documents, a namespace's batch at a time, as its write path
    writes them (the module's docstring)."""

    def __init__(self, org: str, embedder: Embedder) -> None:
        self.org = org
        self.embedder = embedder
        # Every chunk's placeholder vector: one list, which no row copies.
        self.placeholder = [0.0] * embedder.dim
        # The guarded tables (`guarded_tables`), read by the first batch that writes them.
        self.guarded: dict[str, Guarded] | None = None

    async def write(
        self, namespace: str, docs: Sequence[Doc], landed: Mapping[str, int], vectors: Vectors
    ) -> Written:
        """`docs` of `namespace`, each `landed` loaded windows long, their vectors written
        by `vectors`: the superseded versions first, then every document's current version,
        the uploads with their originals, then the deletes' tombstones and the guarded
        tables' rows."""
        out = Written()
        await namespace_autoregister.ensure_registered(
            self.org, namespace, auth=writer_auth(self.org, namespace), op_name="knowledge.add"
        )
        superseded = [d for d in docs if "superseded" in d.kinds]
        first = [
            _Version(d, last_window_cut(d.text, landed.get(d.uri, 1)), None) for d in superseded
        ]
        stored = await self._store(namespace, first, vectors, out)
        priors = {v.doc.uri: row for v, row in zip(first, stored, strict=True)}
        # The originals stored at once, a batch's uploads together.
        originals = await asyncio.gather(*(self._original(d) for d in docs))
        current = [
            _Version(d, d.text, priors.get(d.uri), o) for d, o in zip(docs, originals, strict=True)
        ]
        rows = await self._store(namespace, current, vectors, out)
        out.chunks = sum(len(v.chunks) for v in (*first, *current))
        out.live_chunks = sum(len(v.chunks) for v in current if "deleted" not in v.doc.kinds)
        gone = [r for v, r in zip(current, rows, strict=True) if "deleted" in v.doc.kinds]
        await self._delete(namespace, gone, out)
        guarded = [r for v, r in zip(current, rows, strict=True) if "guarded" in v.doc.kinds]
        if guarded:
            if self.guarded is None:
                self.guarded = await guarded_tables()
            await write_guarded(self.guarded, guarded)
        for d in docs:
            if "held" in d.kinds:
                out.held.setdefault(namespace, []).append(d.uri)
                out.users.add(d.user_id)
        out.documents[namespace] = len(docs)
        out.kinds = Counter(k for d in docs for k in d.kinds)
        return out

    async def _original(self, d: Doc) -> writes.Original:
        """An upload's original, its text's bytes stored as `knowledge.add` stores sent
        bytes (`blobs.put`, filed under its writer's user); none for any other document."""
        if "upload" not in d.kinds:
            return ("", 0, "", "")
        data = d.text.encode()
        sha = await blobs.put(self.org, d.namespace, data, uploader=d.user_id)
        return sha, len(data), UPLOAD_TYPE, f"{d.i}.txt"

    async def _store(
        self, namespace: str, versions: Sequence[_Version], vectors: Vectors, out: Written
    ) -> list[DocumentRow]:
        """Each of `versions` stored over its prior row as `knowledge.add` stores it: its
        chunk rows, with their copy rows first, then its document row, the older versions'
        chunks retired, then its effects. The rows stored."""
        if not versions:
            return []
        now = datetime.now(UTC).replace(tzinfo=None)
        await self._build(namespace, versions, now)
        rows = [v.row for v in versions if v.row is not None]
        chunks = [c for v in versions for c in v.chunks]
        await vectors.write(vector_copy.copy_rows(chunks))
        # A chunk whose copy row holds its vector is stored without it, as every live
        # process reads it from the copy (`chunk_writes.insert_chunks`).
        stored = [
            cast("ChunkInsertRow", {**c, "embedding": []})
            if vector_copy.drops_vector(c["namespace"])
            else c
            for c in chunks
        ]
        await chunks_repo.insert_chunks(stored)
        pairs = [(r["source_uri"], r["content_sha256"]) for r in rows]
        admission = await document_gate.admit(self.org, namespace, pairs)
        try:
            await documents_repo.insert_many(
                rows,
                admission=admission,
                over={v.doc.uri: documents_repo.version_of(v.prior) for v in versions},
                retire_older={v.doc.uri for v in versions},
                chunked=True,
            )
        except PublicationPending:
            # Committed, and the delivery publishes it: what follows the commit still runs,
            # as in `knowledge.add`.
            out.pending += len(rows)
        contexts = []
        for v in versions:
            assert v.row is not None
            with acting(writer_auth(self.org, namespace, v.doc.user_id)):
                actor = writer_actor()
            contexts.append(
                WriteContext.stored(
                    v.row, route="knowledge.add", actor=actor, prior=v.prior, keys_digest=""
                )
            )
        await document_effects.after_publish_many(contexts)
        return [documents_repo.row_of(r) for r in rows]

    async def _build(self, namespace: str, versions: Sequence[_Version], now: datetime) -> None:
        """Each version's document row and chunk rows, built by `knowledge.add`'s builder
        over its prior row (`writes._version_rows`), with no key profile and its vectors the
        placeholder."""
        shapes = [
            TextShape(
                title=v.doc.title,
                mime_type=v.original[2],
                name=v.original[3] or v.doc.uri,
            )
            for v in versions
        ]
        cut = await asyncio.to_thread(
            lambda: [
                writes.chunk_text(v.text, shape=shape, counter=self.embedder)
                for v, shape in zip(versions, shapes, strict=True)
            ]
        )
        for v, chunks in zip(versions, cut, strict=True):
            with acting(writer_auth(self.org, namespace, v.doc.user_id)):
                stamp = _stamp()
                kind = await writes.writer_author_kind(stamp)
            body = KnowledgeAddInput(
                org=self.org,
                namespace=namespace,
                source_uri=v.doc.uri,
                title=v.doc.title,
                content=v.text,
                tags=list(v.doc.tags),
            )
            v.row, v.chunks = writes._version_rows(
                self.org,
                namespace,
                body,
                writes._Embedded(chunks, [self.placeholder] * len(chunks)),
                prior=v.prior,
                plan=writes._Plan(writes.next_revision(v.prior), stamp, kind or ""),
                version=documents_repo.version_past(documents_repo.version_of(v.prior)),
                original=v.original,
                embedder=self.embedder,
                now=now,
            )

    async def _delete(self, namespace: str, rows: Sequence[DocumentRow], out: Written) -> None:
        """A tombstone over each of `rows`, as `knowledge.delete` writes one over a live
        document, inside its governance removal, with its effects."""
        if not rows:
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        tombstones = [
            documents_repo.build_document_row(
                r, version=documents_repo.version_past(r.version), superseded_at=now
            )
            for r in rows
        ]
        uris = [r.source_uri for r in rows]
        with acting(writer_auth(self.org, namespace)):
            async with writes._removal("knowledge.delete", self.org, namespace, uris):
                try:
                    await documents_repo.insert_many(
                        tombstones,
                        admission=NO_NEW_TEXT,
                        over={r.source_uri: r.version for r in rows},
                        retire_older=set(uris),
                    )
                except PublicationPending:
                    # Committed with the removal's record, and the delivery publishes it.
                    out.pending += len(tombstones)
        contexts = []
        for r in rows:
            with acting(writer_auth(self.org, namespace, r.user_id)):
                actor = writer_actor()
            contexts.append(WriteContext.deleted(r, route="knowledge.delete", actor=actor))
        await document_effects.after_delete_many(contexts)


def _stamp() -> dict[str, str]:
    """The authorship a write of the acting token stores (`writes.authorship_of`)."""
    return writes.authorship_of(agent="", session_id="", source_class=None)


# The knowledge deliveries of an org still owed, and those parked, which no delivery takes.
_OWED = (
    "SELECT count(*) FILTER (WHERE lease_until < 'infinity') AS owed, "
    "count(*) FILTER (WHERE lease_until = 'infinity') AS parked "
    "FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled"
)
# Seconds between deliveries that published nothing: the commits' own leases still run, or
# ClickHouse is away and the delivery released what it claimed.
_DELIVERY_WAIT_S = 1.0


async def deliver_owed(org: str) -> None:
    """The product's knowledge delivery (`pg_delivery.publish_due`), run until no
    publication of `org`'s writes is owed. RuntimeError for one it parked, which no
    delivery publishes: main would lack its rows."""
    while True:
        found = await pg.fetchrow(_OWED, org)
        assert found is not None  # an aggregate
        if not found["owed"]:
            break
        _, published, _ = await pg_delivery.publish_due(settings.pg_delivery_batch_rows)
        if not published:
            await asyncio.sleep(_DELIVERY_WAIT_S)
    if found["parked"]:
        raise RuntimeError(
            f"{found['parked']:,} of the fixture's publications parked: "
            "loom.knowledge_deliveries' last_error says why"
        )


@contextlib.asynccontextmanager
async def beating() -> AsyncIterator[None]:
    """This process's heartbeat now and every `instance_heartbeat_seconds` while the block
    runs. No server runs on the suite's stores, and a write stores its author kind only
    while every live process runs this release (`writes.writer_author_kind`). A beat that
    fails is logged and the next one tries again, as a server's heartbeat does
    (`instances.tick`): a process stays live three intervals past its last beat."""

    async def beats() -> None:
        ch.set_query_tag("bench.content_scale.beat")
        while True:
            await asyncio.sleep(float(settings.instance_heartbeat_seconds))
            try:
                await _beat()
            except Exception as e:  # noqa: BLE001 — a missed beat must not stop the writes
                print(f"heartbeat failed: {type(e).__name__}: {e}", file=sys.stderr)

    await _beat()
    task = asyncio.create_task(beats())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# -- the guard's per-document tables --------------------------------------------------------

# The guarded tables a materialized view of another fills, which a write never inserts into:
# its statement names the target in whatever database it is.
_FILLED = (
    "SELECT DISTINCT extract(create_table_query, ' TO (?:(?:`[^`]*`|\\w+)\\.)?`?(\\w+)`?') "
    "AS target FROM system.tables "
    "WHERE database = currentDatabase() AND engine = 'MaterializedView'"
)
# A guarded table's columns.
_COLUMNS = (
    "SELECT table, name, type FROM system.columns WHERE database = currentDatabase() "
    "AND table IN {tables:Array(String)} AND default_kind NOT IN ('MATERIALIZED', 'ALIAS')"
)
# A guarded table's sort key.
_KEYS = (
    "SELECT name, sorting_key FROM system.tables WHERE database = currentDatabase() "
    "AND name IN {tables:Array(String)}"
)
# The columns a guarded row sets from its document (`guarded_row`), left out of those that
# take its address.
_DOCUMENT_COLUMNS = ("org", "namespace", "source_uri", "doc_version", "revision")


@dataclass(frozen=True)
class Guarded:
    """A guarded table's columns a write sets, and the String columns of its sort key that
    take a guarded document's address where the key does not name it: the copy pages a
    table in its key order with every row that ties a page's last
    (`content_cutover.rows_page`), so rows of many documents under one key would make one
    page of them all."""

    columns: frozenset[str]
    addressed: tuple[str, ...] = ()


async def guarded_tables() -> dict[str, Guarded]:
    """Each per-document table the guard names that no materialized view fills: read from
    the guard and the cell's schema, not listed here."""
    cell = ch.get_client()
    filled = {str(r["target"]) for r in await cell.query_all(_FILLED)}
    tables = [t for t in content_cutover.CARRIED_TABLES if t not in filled]
    types: dict[str, dict[str, str]] = {t: {} for t in tables}
    for r in await cell.query_all(_COLUMNS, {"tables": tables}):
        types[str(r["table"])][str(r["name"])] = str(r["type"])
    keys = {
        str(r["name"]): [c.strip() for c in str(r["sorting_key"]).split(",")]
        for r in await cell.query_all(_KEYS, {"tables": tables})
    }
    return {t: Guarded(frozenset(types[t]), address_columns(keys[t], types[t])) for t in tables}


def address_columns(key: Sequence[str], types: Mapping[str, str]) -> tuple[str, ...]:
    """The columns of a guarded table's sort `key` that take a guarded document's address:
    its String columns but those the row sets from its document, chosen by name so an org or
    namespace typed String keeps its own value; none where the key names the address."""
    if "source_uri" in key:
        return ()
    return tuple(c for c in key if types.get(c) == "String" and c not in _DOCUMENT_COLUMNS)


def guarded_row(table: Guarded, row: DocumentRow) -> dict[str, Any]:
    """A guarded table's row of the document `row` stores: its address, and the version
    and revision it names where the table keys them; every other column its default."""
    values: dict[str, Any] = {
        "org": row.org,
        "namespace": row.namespace,
        "source_uri": row.source_uri,
        "doc_version": row.version,
        "revision": row.revision,
        **dict.fromkeys(table.addressed, row.source_uri),
    }
    return {c: v for c, v in values.items() if c in table.columns}


async def write_guarded(tables: Mapping[str, Guarded], rows: Sequence[DocumentRow]) -> None:
    """A row of each of the guarded `tables` for each document of `rows`."""
    cell = ch.get_client()
    with shard_replaced_tables.migrating():
        for name, table in sorted(tables.items()):
            await cell.insert(name, [guarded_row(table, r) for r in rows])


# -- holds and erasures, through their ops ----------------------------------------------------


async def _beat() -> None:
    """This process's heartbeat, right before a hold or an erasure: no server runs on the
    suite's stores, and both wait for every live replica to run this release
    (`legal_holds.placement`, `hold_waits.require_holds_rollout`)."""
    await instances.beat(ch.get_client())


async def place_holds(org: str, namespace: str, uris: Sequence[str]) -> int:
    """Document holds over `uris` of `namespace`, `MAX_TARGETS` a hold, placed through
    `knowledge.legal_hold.place`; the holds placed."""
    placed = 0
    with acting(admin_auth(org, [namespace])):
        for start in range(0, len(uris), MAX_TARGETS):
            targets = [
                HoldTargetInput(kind="document", value=u) for u in uris[start : start + MAX_TARGETS]
            ]
            await _beat()
            await handle_knowledge_legal_hold_place(
                KnowledgeLegalHoldPlaceInput(
                    org=org, namespace=namespace, reason="ladder matter", targets=targets
                )
            )
            placed += 1
    return placed


async def register_source(org: str, namespace: str, name: str) -> None:
    """Source `name` of `namespace` in the registry, which a source hold names: its
    documents carry its `source:<name>` tag, and the copy seals them under its key. No
    server runs on the suite's stores, so no sync of it runs."""
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            created_at=datetime.now(UTC),
            items=[{"type": "folder", "id": "ladder-folder"}],
            active=True,
        )
    )


async def place_source_hold(org: str, namespace: str, source: str) -> None:
    """A hold over source `source` of `namespace`, through `knowledge.legal_hold.place`."""
    with acting(admin_auth(org, [namespace])):
        await _beat()
        await handle_knowledge_legal_hold_place(
            KnowledgeLegalHoldPlaceInput(
                org=org,
                namespace=namespace,
                reason="ladder source matter",
                targets=[HoldTargetInput(kind="source", value=source)],
            )
        )


async def erase_users(org: str, namespaces: Sequence[str], users: Sequence[str]) -> None:
    """A user erasure of each of `users` through `erasure.request`, each waiting on the
    holds over its documents."""
    with acting(admin_auth(org, namespaces)):
        for user in users:
            await _beat()
            await handle_erasure_request(
                ErasureRequestInput(
                    org=org, scope_type="user_id", scope_value=user, requester=ADMIN
                )
            )
