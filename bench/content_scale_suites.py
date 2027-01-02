"""The suites rung H1 runs on the services its run kept (`content_scale.py run --rung H1
--keep-services`): `content_scale.py suite NAME --results F --out S` writes the section NAME,
which `judge` reads with `--section NAME=S`. What each suite measures and needs, and when it
writes its section: docs/benchmarks/running.md#rung-h1. The fault gate's content cases run on
the same services (`scripts/gates/fault_gate.py --target kept`).
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID, uuid4

from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench.content_scale_corpus import uri_of
from server.auth.reader_identity import ReaderIdentity
from server.clients import gdrive
from server.core import (
    ch,
    ch_params,
    content_directory,
    content_placement,
    pg,
    retention_stamps,
)
from server.core.hashing import sha256_document_text
from server.core.naming import new_mirror_name
from server.core.schema import content_migrate
from server.core.vectors.index.domain import copy_set_id
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import (
    access_scope,
    content_cutover,
    permission_feeds,
    source_access,
    source_sync,
)
from server.knowledge.app.source_sync_mirror import drive_access
from server.knowledge.domain import access_groups
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import MirroredCopy
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.permission_feeds import DriveReads
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
from server.knowledge.store import mirrors, pg_documents, shard_writes, sources
from server.knowledge.store import permission_feeds as feed_store
from server.settings import settings

ROOT = Path(__file__).resolve().parents[1]
SUITES = ("permissions", "migration", "leakage")


@dataclass(frozen=True)
class Kept:
    """The services a run kept: its writer and search endpoints and its shard's database."""

    writer: str
    search: str
    database: str

    @property
    def stack(self) -> load.Stack:
        return load.Stack(self.writer, self.search, self.database, 0)


def kept(results: Mapping[str, Any]) -> Kept | None:
    """The services a run's results name as kept, None where it kept none, a drop took
    every one (`content_scale_hosted.drop_kept`), or the record holds only what the run's
    own drop left standing, which names no endpoints."""
    found = results.get("kept") or {}
    if not all(found.get(k) for k in ("writer", "search", "database")):
        return None
    return Kept(found["writer"], found["search"], found["database"])


def refusal(args: argparse.Namespace) -> str | None:
    """Why suite `args.name` may not start: no kept services in `--results`, a spend over
    its estimated hours that would pass what is left of the run's cap (`cap_refusal`), no
    Postgres authority, and what the suite itself needs."""
    try:
        results = json.loads(Path(args.results).read_text())
        others = hosted.spend_files(args.spend_file or ())
    except (OSError, ValueError) as e:
        return str(e)
    services = kept(results)
    if services is None:
        return (
            "the suites run on the services a run kept: --results names a run with "
            "--keep-services whose services are not dropped yet"
        )
    if why := cap_refusal(results, others, args.hours, time.time()):
        return why
    if not pg.enabled():
        return "the content shards run under the Postgres authority: set LOOM_PG_DSN"
    if args.name == "migration":
        if not args.texts:
            return "the migration suite writes the corpus the run loaded: --texts"
        return migration_refusal(services)
    if args.name == "leakage":
        return leakage_refusal(services)
    return None


def cap_refusal(
    results: Mapping[str, Any], others: Sequence[Mapping[str, Any]], hours: float, now: float
) -> str | None:
    """Why a suite of `hours` may not start on a run's kept services: no cap recorded, or
    those hours at the kept services' prices past what the cap leaves of the run's spend,
    its kept hours so far and the spend in `others` (`content_scale_hosted.metered`)."""
    cap = (results.get("spend_cap") or {}).get("usd")
    if cap is None:
        return "the run recorded no spend cap: --results names a run of --spend-cap-usd"
    left = cap - hosted.metered(results, others, now)
    price = sum(results["kept"]["services"].values())
    if hours * price > left:
        return (
            f"its {hours:g} h at the kept services' ${price:,.2f} an hour, "
            f"${hours * price:,.2f}, pass the ${max(left, 0.0):,.2f} left of the spend cap"
        )
    return None


def run(args: argparse.Namespace) -> int:
    """Suite `args.name` on the kept services, its section written to `args.out`."""
    services = kept(json.loads(Path(args.results).read_text()))
    assert services is not None
    if args.name == "leakage":
        return leakage(args.out)
    measure = permissions if args.name == "permissions" else migration
    section = asyncio.run(_connected(measure, services, args))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(section, indent=2) + "\n")
    print(f"wrote {args.out}")
    return 0


async def _connected(
    measure: Callable[[Kept, argparse.Namespace], Awaitable[dict[str, Any]]],
    services: Kept,
    args: argparse.Namespace,
) -> dict[str, Any]:
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        async with load.writing():
            return await measure(services, args)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


# --- permissions --------------------------------------------------------------------------
CHANGED_EVERY = 10
# A page of Drive's file list: a listing reads this many files' lists before it writes.
LISTING_PAGE = 1000
# The copies whose admission the gap and reset checks read.
SAMPLE = 20
# Drains in a row a writer may leave unacknowledged before the suite gives up.
HELD_TRIES = 10
# One namespace's documents at H1: each namespace but the first takes 1 in 10 (`load.DEAL`).
PERMISSION_DOCUMENTS = gates.RUNGS["H1"].documents // len(load.DEAL)
KEPT_READER = ReaderIdentity(
    "kept", frozenset({"kept@ladder.invalid"}), frozenset({"ladder.invalid"})
)
GRANTED_READER = ReaderIdentity(
    "granted", frozenset({"granted@ladder.invalid"}), frozenset({"ladder.invalid"})
)


def file_id(n: int) -> str:
    return f"ladder-file-{n}"


def link(file: str) -> str:
    return f"https://drive.google.com/file/d/{file}/view"


def permissions_of(reader: ReaderIdentity) -> list[dict[str, Any]]:
    return [{"type": "user", "role": "reader", "emailAddress": e} for e in sorted(reader.emails)]


@dataclass
class Upstream:
    """A stub Drive change list of one corpus. A page token is `<sequence>-<position>`;
    the list holds the changes of the current sequence in order, each file's permissions
    with it, as Drive gives them for a file the account may share. A token of an earlier
    sequence, or one `refused` names, is refused as an expired one is. `lists` holds each
    file's permissions now, which a listing reads; a change replaces a file's list, so the
    files no change reached may share one."""

    lists: dict[str, list[dict[str, Any]]]
    log: list[dict[str, Any]] = field(default_factory=list)
    sequence: int = 0
    refused: set[str] = field(default_factory=set)

    def token(self, n: int) -> str:
        return f"{self.sequence}-{n}"

    async def start_page_token(self, token: Any, *, drive_id: str = "") -> str:
        return self.token(len(self.log))

    async def changes(
        self, token: Any, page_token: str, *, limit: int, **kw: Any
    ) -> gdrive.ChangePage:
        sequence, _, at = page_token.partition("-")
        if int(sequence) != self.sequence or page_token in self.refused:
            raise gdrive.PageTokenRefused("change list: 410")
        start = int(at)
        found = self.log[start : start + limit]
        end = start + len(found)
        return gdrive.ChangePage(found, self.token(end), end == len(self.log))

    def change(self, file: str, reader: ReaderIdentity) -> None:
        """`file` shared with `reader` alone from now on."""
        self.lists[file] = permissions_of(reader)
        listed = {"id": file, "webViewLink": link(file), "permissions": self.lists[file]}
        self.log.append({"fileId": file, "file": listed})

    def start_again(self) -> None:
        """A new sequence, which refuses every token of the earlier ones."""
        self.sequence += 1
        self.log = []


@dataclass
class Mirror:
    """The suite's mirror namespace on the kept shard, its source and its shard's writer
    client."""

    entry: content_directory.Entry
    src: KnowledgeSource
    client: ch.ContentShardClient

    @property
    def key(self) -> feed_store.FeedKey:
        return feed_store.FeedKey(self.entry.org, self.entry.namespace, self.src.source_id)

    def address(self, file: str) -> str:
        return mirror_uri(link(file), self.src.source_id)

    @property
    def reads(self) -> DriveReads:
        return DriveReads(
            source_sync.source_uri_of, drive_access, sources.copies_of_files, pace_s=0.0
        )


async def place_mirror(shard: int) -> Mirror:
    """A mirrored Drive source of the ladder's org in a mirror namespace of its own on
    `shard`, placed with its `placement` row."""
    await load.refuse_shared()
    placed = new_mirror_name()
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, load.ORG, [placed], shard=shard)
    await content_placement.insert_placement(made)
    namespace, name = f"docs-{placed[-6:]}", f"drive-{placed[-6:]}"
    await sources.insert_source(
        KnowledgeSource(
            org=load.ORG,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid4()),
            created_at=datetime.now(UTC),
            items=[{"type": "folder", "id": "ladder-folder"}],
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    await mirrors.add_mirror(load.ORG, namespace, placed)
    src = await sources.get_source(load.ORG, namespace, name)
    if not isinstance(src, KnowledgeSource):
        raise RuntimeError(f"the source {name} was not registered")
    client = await content_directory.writer_client(shard)
    return Mirror(made[0], src, client)


def copy_entry(m: Mirror, file: str, reader: ReaderIdentity) -> cb.Entry:
    """The write of `file`'s copy, shared with `reader`: one short chunk, as the mirror
    turn writes a file it fetched with its list."""
    access = drive_access(m.src, permissions_of(reader))
    group = access_groups.list_group(m.entry.ns_id, UUID(m.src.source_id), access)
    text = f"minutes of {file}"
    checked = datetime.now(UTC).replace(microsecond=0).isoformat()
    return cb.Entry(
        source_uri=m.address(file),
        op=cb.Op.WRITE,
        segments=(Segment(0, 1, 0, len(text), text),),
        contexts=("",),
        group=group,
        revision=1,
        head={"access_checked_at": checked},
    )


async def write_copies(m: Mirror, files: Sequence[str], batch: int, in_flight: int) -> None:
    """Each of `files`' copies written through the namespace's writers, shared with the
    kept reader, `batch` a write and `in_flight` writes at once."""

    async def one(part: Sequence[str]) -> None:
        refused = await hosted.submitted(m.entry, [copy_entry(m, f, KEPT_READER) for f in part])
        if any(refused):
            raise RuntimeError(f"the writer refused copies: {next(r for r in refused if r)}")

    parts = (files[i : i + batch] for i in range(0, len(files), batch))
    await load.bounded((one(p) for p in parts), in_flight)


async def admitted(m: Mirror, reader: ReaderIdentity, files: Sequence[str]) -> set[str]:
    """Those of `files` whose copy a mirrored read admits `reader` to now, reading the
    source's evidence as a search or a fetch does."""
    addresses = {doc_address(m.address(f)): f for f in files}
    found = await shard_writes.heads_of(m.client, m.entry.org_id, m.entry.ns_id, addresses)
    copies: dict[bytes, MirroredCopy] = {}
    for key, versions in cb.by_document(found).items():
        head = cb.current(versions)
        if head is not None and head.state == "live":
            row = head.row
            copies[key] = MirroredCopy(bytes(row["access_group"]), str(row["access_checked_at"]))
    lists = await access_scope.group_lists(
        m.client, m.entry.org_id, m.entry.ns_id, [c.group for c in copies.values()]
    )
    plan = await source_access.probe_plan(m.src, reader, await source_access.registration(m.src))
    kept_keys = await access_scope.mirror_admitted(
        plan, m.entry.namespace, copies, lists, shown=False
    )
    return {addresses[k] for k in kept_keys}


def _never() -> bool:
    return False


async def drained(m: Mirror, feed: permission_feeds.DriveFeed) -> permission_feeds.Drained:
    """The feed drained as a mirror turn drains it, with all the time it needs: a page the
    writer did not acknowledge is read again, up to `HELD_TRIES` drains in a row."""

    async def apply(page: permission_feeds.Page, may_wait: bool) -> bool:
        return await permission_feeds.apply_drive(
            m.src, m.entry, "token", page, m.reads, set(), may_wait=may_wait, out_of_time=_never
        )

    for _ in range(HELD_TRIES):
        found = await permission_feeds.drain(m.key, feed, apply, out_of_time=_never)
        if not found.held:
            return found
    raise RuntimeError(f"the writer acknowledged no page in {HELD_TRIES} drains")


@dataclass(frozen=True)
class Listing:
    """A permissions listing's pages applied: when it started, the cursor it took before
    its first page, and the seconds its pages took."""

    started: datetime
    cursor: str
    seconds: float


async def list_permissions(
    m: Mirror, up: Upstream, feed: permission_feeds.DriveFeed, files: Sequence[str]
) -> Listing:
    """A permissions-only listing of the copies of `files`: every file's list as the
    upstream gives it now, `LISTING_PAGE` files a page, each page's copies brought to it by
    the feed's apply. Its listing row is not written yet (`completed`)."""
    started = datetime.now(UTC)
    cursor = await feed.start()
    t0 = time.monotonic()
    for i in range(0, len(files), LISTING_PAGE):
        listed = tuple(
            {"fileId": f, "file": {"id": f, "webViewLink": link(f), "permissions": up.lists[f]}}
            for f in files[i : i + LISTING_PAGE]
        )
        page = permission_feeds.Page(listed, cursor, None)
        applied = await permission_feeds.apply_drive(
            m.src, m.entry, "token", page, m.reads, set(), may_wait=True, out_of_time=_never
        )
        if not applied:
            raise RuntimeError("the writer did not acknowledge a listing page's head rows")
    return Listing(started, cursor, time.monotonic() - t0)


async def completed(m: Mirror, listing: Listing) -> None:
    """A listing's row, then the feed row, as the mirror turn completes one."""
    org, namespace = m.entry.org, m.entry.namespace
    await mirrors.record_listing(org, namespace, m.src.source_id, m.src.name, listing.started)
    await feed_store.listed(m.key, started_at=listing.started, cursor=listing.cursor)


async def closed_by_a_listing(
    m: Mirror,
    up: Upstream,
    feed: permission_feeds.DriveFeed,
    files: Sequence[str],
    sample: Sequence[str],
) -> tuple[bool, Listing]:
    """Whether a gap the drain finds keeps the sampled copies closed to the reader the
    changes granted until a listing that started after the gap completes, and opens them
    then; with that listing."""
    before = datetime.now(UTC)
    found = await drained(m, feed)
    closed_at_the_gap = not await admitted(m, GRANTED_READER, sample)
    # A listing that started before the gap does not close it.
    await feed_store.listed(m.key, started_at=before, cursor=await feed.start())
    closed_after_an_earlier_listing = not await admitted(m, GRANTED_READER, sample)
    listing = await list_permissions(m, up, feed, files)
    closed_while_listing = not await admitted(m, GRANTED_READER, sample)
    await completed(m, listing)
    opened_once_listed = await admitted(m, GRANTED_READER, sample) == set(sample)
    held = all(
        (
            found.gap,
            closed_at_the_gap,
            closed_after_an_earlier_listing,
            closed_while_listing,
            opened_once_listed,
        )
    )
    return held, listing


async def reset_closed(
    m: Mirror,
    up: Upstream,
    feed: permission_feeds.DriveFeed,
    files: Sequence[str],
    sample: Sequence[str],
) -> tuple[bool, Listing]:
    """Whether an upstream that starts its sequence again closes the sampled copies as a
    gap does, the feed resumes from the cursor the listing took, and it drains the new
    sequence's changes; with the listing."""
    up.start_again()
    closed, listing = await closed_by_a_listing(m, up, feed, files, sample)
    row = await feed_store.read(m.key)
    resumed = row is not None and json.loads(row.cursor) == {"": up.token(0)}
    up.change(sample[0], KEPT_READER)
    found = await drained(m, feed)
    applied = (
        found.pages == 1
        and not await admitted(m, GRANTED_READER, sample[:1])
        and await admitted(m, KEPT_READER, sample[:1]) == {sample[0]}
    )
    return closed and resumed and applied, listing


async def drain_changes(
    m: Mirror,
    up: Upstream,
    feed: permission_feeds.DriveFeed,
    changed: Sequence[str],
    sample: Sequence[str],
) -> float:
    """The seconds from `changed` shared anew upstream to the drain's last acknowledged head
    row. RuntimeError where the drain left a gap or the changes did not reach the heads."""
    started = time.monotonic()
    for f in changed:
        up.change(f, GRANTED_READER)
    found = await drained(m, feed)
    drained_s = time.monotonic() - started
    if found.gap or found.unlisted:
        raise RuntimeError(f"the feed was not drained: {found}")
    granted = await admitted(m, GRANTED_READER, sample)
    if granted != set(sample) or await admitted(m, KEPT_READER, sample):
        raise RuntimeError("the drained changes did not reach the copies' heads")
    return drained_s


async def permissions(services: Kept, args: argparse.Namespace) -> dict[str, Any]:
    """The permissions section (`gates.permissions`) on the kept shard."""
    [shard] = await load.register(services.stack, resume=True)
    m = await place_mirror(shard)
    count = args.documents or PERMISSION_DOCUMENTS
    files = [file_id(n) for n in range(count)]
    up = Upstream(dict.fromkeys(files, permissions_of(KEPT_READER)))
    feed = permission_feeds.DriveFeed("token", [""])
    changed = files[::CHANGED_EVERY]
    sample = changed[:SAMPLE]
    with mock.patch.multiple(gdrive, changes=up.changes, start_page_token=up.start_page_token):
        await write_copies(m, files, args.batch, args.in_flight)
        await completed(m, Listing(datetime.now(UTC), await feed.start(), 0.0))
        drained_s = await drain_changes(m, up, feed, changed, sample)
        # A token the upstream refuses, as an expired one.
        row = await feed_store.read(m.key)
        assert row is not None
        up.refused.add(json.loads(row.cursor)[""])
        gap_held, listing = await closed_by_a_listing(m, up, feed, files, sample)
        reset_held, reset_listing = await reset_closed(m, up, feed, files, sample)
    return {
        "documents": count,
        "changes": len(changed),
        "drained_s": round(drained_s, 3),
        "gap_fails_closed": gap_held,
        "reset_fails_closed": reset_held,
        "listing_rate": round(count / listing.seconds, 1),
        "listing_s": [round(listing.seconds, 3), round(reset_listing.seconds, 3)],
    }


# --- migration ----------------------------------------------------------------------------
MIGRATION_WAREHOUSE = "ladder-migration"
# The ladder's namespaces on the kept shard, by name: the permissions suite's mirror
# namespace, placed in the same org, is not one.
_PLACEMENT = (
    "SELECT org_id, ns_id, namespace FROM placement FINAL WHERE org = {org:String} "
    "AND namespace IN {namespaces:Array(String)} AND state = 'active'"
)
# Of the live versions asked for, each document's chunks the load landed a vector of, read
# where they lie: how many, the first and last chunk, and the vectors' narrowest and widest.
_LANDED = (
    "SELECT doc_key, count() AS n, min(chunk) AS first, max(chunk) AS last, "
    "min(length(vector)) AS narrow, max(length(vector)) AS wide FROM ("
    "SELECT doc_key, chunk, vector FROM vectors "
    "WHERE content_version IN {versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND doc_key IN {doc_keys:Array(FixedString(16))} "
    "ORDER BY doc_key, chunk LIMIT 1 BY doc_key, chunk) GROUP BY doc_key"
)
# The landed vectors of the documents asked for copied into main's vector copy as main
# keeps a provider vector, all inside ClickHouse: the loaded vector, then normal noise of its
# spread to the served width, under each document's address and version in main (`uris[i]`,
# `main_versions[i]` for the document at `doc_keys[i]`), with the columns a chunk write's
# copy row sets (`vector_copy.copy_rows`) and the namespace's retention stamps. Noise, not
# zeros, so main's vectors take as many bytes to store and read as a provider's; `j` gives
# each coordinate its own draw, as randNormal's own arguments must be constants.
_MAIN_VECTORS = (
    "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, set_id, source_uri, "
    "chunk_idx, doc_version, agent, user_id, session_id, embedding, created_at, "
    "retention_days, org_retention_days, warm_days) "
    "SELECT {org:String}, {namespace:String}, {model:String}, {set_id:UInt64}, "
    "{uris:Array(String)}[i], chunk, {main_versions:Array(UInt64)}[i], 'ladder', '-', '-', "
    "arrayConcat(head, arrayMap(j -> toFloat32(sd * randNormal(0, 1, j)), "
    "range({pad:UInt32}))), now(), {retention_days:UInt16}, "
    "{org_retention_days:UInt16}, {warm_days:UInt16} "
    "FROM (SELECT indexOf({doc_keys:Array(FixedString(16))}, doc_key) AS i, chunk, "
    "arrayMap(x -> toFloat32(x * scale), vector) AS head, arrayReduce('stddevPop', head) AS sd "
    "FROM {database:Identifier}.vectors WHERE content_version IN {versions:Array(UInt64)} "
    "AND org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))} "
    "ORDER BY doc_key, chunk LIMIT 1 BY doc_key, chunk)"
)
_TRAINED = (
    "SELECT uniqExact(ns_id) AS n FROM vector_centres WHERE org_id = {org_id:UInt64} "
    "AND complete = 1"
)
_CODES = "SELECT count() AS n FROM vector_codes WHERE org_id = {org_id:UInt64}"
_HEADS = (
    "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
    "deleted, user_id, row, chunks_revision, chunks_version) "
    "VALUES ($1, $2, $3, $4, 1, false, '-', $5, 1, $4)"
)


def pieces(text: str, n: int) -> list[str]:
    """`text` cut into `n` pieces of about equal length that lie end to end: main's chunks
    of a document whose load landed `n` vectors. The cut does not follow the content
    writer's windows, which overlap and drop blank runs, and the copy reads main's chunks as
    they are."""
    cuts = [round(len(text) * k / n) for k in range(n + 1)]
    return [text[a:b] for a, b in zip(cuts, cuts[1:], strict=False)]


@dataclass(frozen=True)
class Landed:
    """A document the load landed whole: its live version, its chunks and their width."""

    version: int
    chunks: int
    width: int


@dataclass(frozen=True)
class Copy:
    """A landed document whose vectors are copied into main: its key on the kept shard,
    its address and version in main, and what the load landed of it."""

    doc_key: bytes
    uri: str
    version: int
    landed: Landed


@dataclass
class Main:
    """The org the suite writes into main's tables, the served model, the content width
    its vectors are cut to and the served width, the version its documents' versions start
    from, the kept shard's database, and what it took and wrote."""

    org: str
    model: str
    dims: int
    width: int
    version: int
    count: int
    database: str
    taken: int = 0
    documents: int = 0
    chunks: int = 0


def main_rows(
    main: Main, namespace: str, uri: str, version: int, text: str, chunks: int
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """One document as main keeps it: its `loom.documents` row, its chunk rows, whose
    vectors are in its copy rows alone, and its head row."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    who = {"agent": "ladder", "user_id": "-", "session_id": "-"}
    rows, start = [], 0
    for i, piece in enumerate(pieces(text, chunks)):
        rows.append(
            {
                "org": main.org,
                "namespace": namespace,
                "source_uri": uri,
                "chunk_idx": i,
                "content": piece,
                "chunk_metadata": json.dumps({"char_start": start, "revision": 1}),
                "embedding_model": main.model,
                "embedding_dim": main.width,
                "embedding": [],
                "doc_version": version,
                "ingested_at": now,
                "created_at": now,
                **who,
            }
        )
        start += len(piece)
    document = {
        "org": main.org,
        "namespace": namespace,
        "source_uri": uri,
        "version": version,
        "content": text,
        "revision": 1,
    }
    head = {
        "org": main.org,
        "namespace": namespace,
        "source_uri": uri,
        "version": version,
        "revision": 1,
        "title": uri,
        "tags": [],
        "reach_removed": [],
        "content_sha256": sha256_document_text(f"{uri}\n{text}"),
        "metadata": "{}",
        **who,
    }
    return document, rows, head


async def landed(
    c: ch.ContentShardClient, ns: tuple[int, int], keys: Sequence[bytes]
) -> dict[bytes, Landed]:
    """Each live document of `keys` whose every chunk the load landed a vector of; a
    document with no live version, or with a chunk whose vector did not land, is left out."""
    org_id, ns_id = ns
    live = {}
    for key, versions in cb.by_document(
        await shard_writes.heads_of(c, org_id, ns_id, keys)
    ).items():
        head = cb.current(versions)
        if head is not None and head.state == "live":
            live[key] = head.content_version
    out = {}
    for part in ch_params.chunks(sorted(live)):
        params = {
            "versions": sorted({live[k] for k in part}),
            "org_id": org_id,
            "ns_id": ns_id,
            "doc_keys": part,
        }
        for r in await c.query_all(_LANDED, params):
            key, n = bytes(r["doc_key"]), int(r["n"])
            if (int(r["first"]), int(r["last"])) == (0, n - 1):
                width = int(r["narrow"]) if r["narrow"] == r["wide"] else 0
                out[key] = Landed(live[key], n, width)
    return out


async def copy_vectors(
    main: Main, namespace: str, ns: tuple[int, int], copies: Sequence[Copy]
) -> None:
    """The landed vectors of `copies` written into main's vector copy by statements on the
    service that holds both, as many documents a statement as a parameter field holds the
    keys of."""
    cell = ch.get_client()
    # The stamps a write of the namespace's rows takes (`ch.insert`), read once. The send-by
    # deadline stamp_rows answers goes unchecked: it guards against a retention change after
    # the read, and the bench org's retention does not change during a suite.
    stamped: dict[str, Any] = {"org": main.org, "namespace": namespace}
    await retention_stamps.stamp_rows(cell, "loom.chunk_ivf", [stamped])
    stamps = {c: int(stamped.get(c) or 0) for c in retention_stamps.STAMP_COLUMNS}
    by_key = {doc.doc_key: doc for doc in copies}
    for keys in ch_params.chunks(sorted(by_key)):
        part = [by_key[k] for k in keys]
        params = {
            "org": main.org,
            "namespace": namespace,
            "model": main.model,
            "set_id": copy_set_id(namespace),
            "pad": main.width - main.dims,
            "database": main.database,
            "org_id": ns[0],
            "ns_id": ns[1],
            "doc_keys": keys,
            "uris": [doc.uri for doc in part],
            "main_versions": [doc.version for doc in part],
            "versions": sorted({doc.landed.version for doc in part}),
            **stamps,
        }
        # No deduplication token: a retry selects every row again, and a reader of the copy
        # takes one row a chunk (`vector_copy.keyed_copy_sql`).
        await cell.execute(_MAIN_VECTORS, params, form_params=True, dedup=False)


async def write_main(
    main: Main,
    c: ch.ContentShardClient,
    namespaces: Mapping[str, tuple[int, int]],
    batch: Sequence[tuple[int, str]],
) -> None:
    """A batch of the corpus written into main's tables, each document with the vectors
    the load landed of it, up to the suite's count; a document the load did not land (a
    held-out query) is skipped."""
    found: list[tuple[str, int, str, Landed]] = []
    for namespace in load.NAMESPACES:
        docs = {
            doc_address(uri_of(i)): (i, t) for i, t in batch if load.namespace_of(i) == namespace
        }
        if docs:
            whole = await landed(c, namespaces[namespace], list(docs))
            found += [(namespace, *docs[k], d) for k, d in whole.items()]
    # Taken with no wait since the check, so batches in flight never pass the count.
    found = sorted(found, key=lambda d: d[1])[: max(0, main.count - main.taken)]
    main.taken += len(found)
    if any(d.width != main.dims for *_, d in found):
        # The cutover cuts the served vector to the content width: only a loaded vector of
        # that width comes out of it as the load landed it.
        raise RuntimeError(f"the load landed vectors other than {main.dims} wide")
    if not found:
        return
    documents, chunks, heads = [], [], []
    copied: dict[str, list[Copy]] = {}
    for namespace, i, text, d in found:
        uri, version = uri_of(i), main.version + i
        document, rows, head = main_rows(main, namespace, uri, version, text, d.chunks)
        documents.append(document)
        chunks += rows
        heads.append(head)
        copied.setdefault(namespace, []).append(Copy(doc_address(uri), uri, version, d))
    cell = ch.get_client()
    await cell.insert("documents", documents)
    # A chunk write takes its copy rows first.
    for namespace, copies in copied.items():
        await copy_vectors(main, namespace, namespaces[namespace], copies)
    await cell.insert("chunks", chunks)
    async with pg.transaction() as conn:
        await conn.executemany(
            _HEADS,
            [
                (
                    h["org"],
                    h["namespace"],
                    h["source_uri"],
                    h["version"],
                    pg_documents.encode_row(h),
                )
                for h in heads
            ],
        )
    main.documents += len(documents)
    main.chunks += len(chunks)


async def load_main(
    main: Main, c: ch.ContentShardClient, path: Path, batch: int, in_flight: int
) -> None:
    """The corpus's first `main.count` documents the load landed written into main's
    tables, `batch` lines of the corpus a write and `in_flight` writes at once."""
    rows = await c.query_all(_PLACEMENT, {"org": load.ORG, "namespaces": list(load.NAMESPACES)})
    namespaces = {str(r["namespace"]): (int(r["org_id"]), int(r["ns_id"])) for r in rows}
    if set(namespaces) != set(load.NAMESPACES):
        raise RuntimeError(
            f"the kept shard holds no load of the ladder's org: it places {sorted(namespaces)}"
        )
    lines = hosted.texts(path)

    def writes() -> Iterator[Awaitable[None]]:
        while main.taken < main.count:
            read = [(i, text) for i, text, _ in itertools.islice(lines, batch)]
            if not read:
                return
            yield write_main(main, c, namespaces, read)

    await load.bounded(writes(), in_flight)


async def fresh_directory() -> None:
    """Refuse a Postgres that already places a content org: the suite's own directory
    places only its org, on the shard it registers."""
    row = await pg.fetchrow("SELECT org FROM loom.content_orgs LIMIT 1")
    if row is not None:
        raise load.SharedStack(
            f"the migration suite runs on a Postgres of its own: this one places org {row['org']!r}"
        )


def migration_refusal(services: Kept) -> str | None:
    """Why the migration suite may not run on the kept services: main's tables elsewhere
    than on the kept writer service, where their vectors are copied from the kept shard's."""
    target = f"{settings.ch_host}:{settings.ch_port}"
    if target != services.writer:
        return (
            "the migration suite writes main's tables on the ClickHouse LOOM_CH_HOST and "
            f"LOOM_CH_PORT name, {target}, beside the kept shard: name the kept writer "
            f"service, {services.writer}"
        )
    return None


async def migration(services: Kept, args: argparse.Namespace) -> dict[str, Any]:
    """The migration section (`gates.migration`): the corpus the run loaded written into
    main's tables as an org, then copied into a content database of its own on the kept
    writer service by the cutover, timed."""
    await fresh_directory()
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None  # always a cut of the served model
    dims, model = parsed
    host, _, port = services.writer.rpartition(":")
    ladder = ch.ContentShardClient(host, int(port), services.database)
    await ladder.connect_once()
    count = args.documents or gates.RUNGS["H1"].documents
    org = f"{load.ORG}-migration-{secrets.token_hex(3)}"
    main = Main(org, model, dims, settings.embedding_dim, time.time_ns(), count, services.database)
    try:
        await load_main(main, ladder, Path(args.texts), args.batch, args.in_flight)
    finally:
        await ladder.disconnect()
    if main.documents < count:
        raise RuntimeError(f"the kept shard holds {main.documents:,} documents of {count:,}")
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(
            w, MIGRATION_WAREHOUSE, services.writer, services.search
        )
        shard = await content_directory.register_shard(
            w, "pooled", "", MIGRATION_WAREHOUSE, args.database, 1 << 42
        )
    await content_migrate.apply_shard(shard)
    started = time.monotonic()
    copied = await content_cutover.cutover_org(main.org)
    hours = (time.monotonic() - started) / 3600
    entries = (await content_directory.resolve(main.org, copied)).placed
    org_id = next(iter(entries.values())).org_id
    c = await content_directory.writer_client(shard)
    trained = await c.query_one(_TRAINED, {"org_id": org_id}) or {"n": 0}
    codes = await c.query_one(_CODES, {"org_id": org_id}) or {"n": 0}
    return {
        "hours": round(hours, 4),
        "trained": int(trained["n"]),
        "codes_written": int(codes["n"]),
        "documents": main.documents,
        "chunks": main.chunks,
        "namespaces": len(copied),
    }


# --- leakage ------------------------------------------------------------------------------
LEAKAGE_SUITE = "tests/integration/test_cross_principal_leakage.py"


def leakage_refusal(services: Kept) -> str | None:
    """Why the leakage suite may not run on the kept services: no server to run against,
    or a ClickHouse other than the kept writer service for its content case's shards."""
    if not os.environ.get("LOOM_BASE_URL"):
        return "the leakage suite runs against a server of this checkout: set LOOM_BASE_URL"
    target = f"{settings.ch_host}:{settings.ch_port}"
    if target != services.writer:
        return (
            "the leakage suite places its content shards on the ClickHouse LOOM_CH_HOST and "
            f"LOOM_CH_PORT name, {target}: name the kept writer service, {services.writer}"
        )
    return None


def leakage_argv(out: str) -> list[str]:
    """The leakage suite's run with the section's plugin, the file named whole and without
    xdist, the cases the ladder's stack cannot serve deselected."""
    deselected = [f"--deselect={LEAKAGE_SUITE}::{case}" for case in gates.LEAKAGE_LEFT_OUT]
    plugin = ["-p", "tests._leakage_section", "--leakage-section", out]
    return [sys.executable, "-m", "pytest", *plugin, *deselected, LEAKAGE_SUITE]


def leakage(out: str, runner: Callable[..., Any] = subprocess.run) -> int:
    """The leakage suite run from the checkout's root, its section written to `out` by the
    plugin once every case ran; the suite's exit code."""
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    found = runner(leakage_argv(str(Path(out).resolve())), cwd=ROOT, check=False)
    return int(found.returncode)
