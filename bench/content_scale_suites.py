"""The suites rung H1 runs on the services its run kept (`content_scale.py run --rung H1
--keep-services`): `content_scale.py suite NAME --results F --out S` writes the section NAME,
which `judge` reads with `--section NAME=S`. What each suite measures and needs, and when it
writes its section: docs/benchmarks/running.md#rung-h1. The fault gate's content cases run on
the same services (`scripts/gates/fault_gate.py --target kept`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import heapq
import itertools
import json
import multiprocessing
import os
import secrets
import subprocess
import sys
import time
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID, uuid4

from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_main as cm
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
from server.core.naming import new_mirror_name
from server.core.schema import content_migrate
from server.core.vectors.prefix import parse_prefix_label
from server.embedding import get_embedder
from server.knowledge.app import (
    access_scope,
    content_cutover,
    content_cutover_run,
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
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    mirror_uri,
    source_tag,
)
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import mirrors, shard_writes, sources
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
    Postgres authority, and what the suite itself needs: the migration suite, a load of the
    real corpus that ended, whose deal it reads, with no document left out at a cap and at
    most `content_scale_gates.UNLANDED_SHARE` of its documents recorded as not landed
    whole."""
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
        loaded = results.get("loaded")
        if (results.get("deal") or {}).get("corpus") != "real" or loaded is None:
            return (
                "the migration suite writes the documents the run's load landed: --results "
                "names a run whose load of the real corpus ended"
            )
        # Only a shard's cap leaves a document out, and H1's one shard has none.
        if loaded.get("left_out"):
            return (
                "the migration suite writes the documents the run's load dealt, and the load "
                f"left {loaded['left_out']:,} out at its caps"
            )
        # The recorded ones are left out (`skipped`); one the load did not record stops its
        # writer at its batch (`write_part`).
        documents, lost = loaders.documents_sent(results["deal"], loaded), unlanded(results)
        if len(lost) > (bound := gates.UNLANDED_SHARE * documents):
            causes = ", ".join(f"{len(loaded['unlanded'][c]):,} {c}" for c in gates.UNLANDED)
            return (
                f"the run's load recorded {len(lost):,} of its {documents:,} documents as not "
                f"landed whole ({causes}), more than the {bound:,.0f} its gate allows"
            )
        return migration_refusal(services, args)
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


async def _connected[T](
    measure: Callable[[Kept, argparse.Namespace], Awaitable[T]],
    services: Kept,
    args: argparse.Namespace,
) -> T:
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
# The source whose documents one namespace holds, under the source hold: the smallest.
MIGRATION_SOURCE = "ladder-source"
SOURCE_NAMESPACE = load.NAMESPACES[-1]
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
# Main's vector copy rows of some documents (`{rows}`, a table as `ch_params.bound_rows`
# binds one), each as main's builder made it (`vector_copy.copy_rows`) beside the document
# key and chunk of the vector the load landed that takes its placeholder's place, all inside
# ClickHouse: that vector, then normal noise of its spread to the served width. Noise, not
# zeros, so main's vectors take as many bytes to store and read as a provider's; `j` gives
# each coordinate its own draw, as randNormal's own arguments must be constants.
_SHARD_VECTORS = (
    "INSERT INTO loom.chunk_ivf ({names}, embedding) SELECT {names}, "
    "arrayConcat(head, arrayMap(j -> toFloat32(sd * randNormal(0, 1, j)), "
    "range({{pad:UInt32}}))) FROM ({rows}) AS r INNER JOIN ("
    "SELECT doc_key, chunk, arrayMap(x -> toFloat32(x * scale), vector) AS head, "
    "arrayReduce('stddevPop', head) AS sd FROM {{database:Identifier}}.vectors "
    "WHERE content_version IN {{versions:Array(UInt64)}} AND org_id = {{org_id:UInt64}} "
    "AND ns_id = {{ns_id:UInt64}} AND doc_key IN {{doc_keys:Array(FixedString(16))}} "
    "ORDER BY doc_key, chunk LIMIT 1 BY doc_key, chunk) AS v USING (doc_key, chunk)"
)
_COPY_TYPES = (
    "SELECT name, type FROM system.columns WHERE database = currentDatabase() "
    "AND table = 'chunk_ivf'"
)
_TRAINED = (
    "SELECT uniqExact(ns_id) AS n FROM vector_centres WHERE org_id = {org_id:UInt64} "
    "AND complete = 1"
)
_CODES = "SELECT count() AS n FROM vector_codes WHERE org_id = {org_id:UInt64}"
_HELD_KEYS = (
    "SELECT count() AS n FROM held_keys WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)
_WAITING = (
    "SELECT count() AS n FROM loom.erasure_hold_waits FINAL "
    "WHERE org = {org:String} AND state = 'waiting'"
)


@dataclass(frozen=True)
class Landed:
    """A document the load landed whole: its live version, its chunks and their width."""

    version: int
    chunks: int
    width: int


@dataclass(frozen=True)
class Main:
    """The org the suite writes into main's tables, the content width the served vectors
    are cut to and the served width, and the kept shard's database."""

    org: str
    dims: int
    width: int
    database: str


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


async def copy_types() -> dict[str, str]:
    """The type of each column of main's vector copy."""
    rows = await ch.get_client().query_all(_COPY_TYPES)
    return {str(r["name"]): str(r["type"]) for r in rows}


@dataclass(frozen=True)
class ShardVectors:
    """Main's vector copy rows of a batch with the vectors the load landed of its
    documents (`found`, by address) on the kept shard: a chunk takes its loaded chunk's
    vector, or the last one's past them, as main's chunker cuts windows of its own.
    `types`: the copy's column types (`copy_types`)."""

    main: Main
    ns: tuple[int, int]
    found: Mapping[str, tuple[bytes, Landed]]
    types: Mapping[str, str]

    async def write(self, copies: Sequence[Mapping[str, Any]]) -> None:
        if not copies:
            return
        cell = ch.get_client()
        rows = [{k: v for k, v in c.items() if k != "embedding"} for c in copies]
        # The stamps a write of the namespace's rows takes (`ch.insert`), read as it reads
        # them. The send-by deadline stamp_rows answers goes unchecked: it guards against a
        # retention change after the read, and the bench org's retention does not change
        # during a suite.
        await retention_stamps.stamp_rows(cell, "loom.chunk_ivf", rows)
        names = list(rows[0])
        bound: dict[bytes, list[tuple[Any, ...]]] = {}
        versions: dict[bytes, int] = {}
        for r in rows:
            key, d = self.found[str(r["source_uri"])]
            chunk = min(int(r["chunk_idx"]), d.chunks - 1)
            bound.setdefault(key, []).append((*(r[c] for c in names), key, chunk))
            versions[key] = d.version
        columns = [*names, "doc_key", "chunk"]
        types = [*(self.types[c] for c in names), "FixedString(16)", "UInt32"]
        # A statement for the documents whose keys and versions fit a parameter each.
        for part in ch_params.chunks_multi(sorted(versions.items()), widths=ch_params.pair_widths):
            params = {
                "doc_keys": [key for key, _ in part],
                "versions": sorted({v for _, v in part}),
                "pad": self.main.width - self.main.dims,
                "database": self.main.database,
                "org_id": self.ns[0],
                "ns_id": self.ns[1],
            }
            table = ch_params.bound_rows(
                params, "r", columns, types, [t for key, _ in part for t in bound[key]]
            )
            sql = _SHARD_VECTORS.format(names=", ".join(f"`{c}`" for c in names), rows=table)
            # No deduplication token: a retry selects every row again, and a reader of the
            # copy takes one row a chunk (`vector_copy.keyed_copy_sql`).
            await cell.execute(sql, params, form_params=True, dedup=False)


@dataclass(frozen=True)
class Piece:
    """A writer process's documents: the corpus's lines from `first`, which starts at byte
    `offset`, up to `end`, less those of them the run left out (`skipped`)."""

    first: int
    offset: int
    end: int
    skipped: frozenset[int]


@contextlib.asynccontextmanager
async def kept_shard(
    services: Kept,
) -> AsyncIterator[tuple[ch.ContentShardClient, dict[str, tuple[int, int]]]]:
    """A client of the kept shard, and where it places each of the ladder's namespaces."""
    host, _, port = services.writer.rpartition(":")
    c = ch.ContentShardClient(host, int(port), services.database)
    await c.connect_once()
    try:
        namespaces = list(load.NAMESPACES)
        rows = await c.query_all(_PLACEMENT, {"org": load.ORG, "namespaces": namespaces})
        placed = {str(r["namespace"]): (int(r["org_id"]), int(r["ns_id"])) for r in rows}
        if set(placed) != set(namespaces):
            raise RuntimeError(
                f"the kept shard holds no load of the ladder's org: it places {sorted(placed)}"
            )
        yield c, placed
    finally:
        await c.disconnect()


def deal_folder(args: argparse.Namespace) -> Path:
    """The folder of the run's load's deal: the run's `--deal-dir`, beside its results by
    default (`content_scale_loaders.deal_folder`)."""
    return Path(args.deal_dir) if args.deal_dir else Path(args.results).with_suffix(".deal")


def deleted(results: Mapping[str, Any]) -> set[int]:
    """The load's documents the run's erasure leg deleted, saved before it ended them
    (`content_scale_hosted.ERASURE_ENDS`)."""
    return set((results.get(hosted.ERASURE_ENDS) or {}).get("deleted", ()))


def unlanded(results: Mapping[str, Any]) -> set[int]:
    """The documents the run's load recorded as not landed whole, whatever the cause
    (`content_scale_loaders.tallied`)."""
    return {i for found in results["loaded"]["unlanded"].values() for i in found}


def skipped(results: Mapping[str, Any]) -> set[int]:
    """The load's documents the run left out: those its load recorded as not landed whole,
    and those its erasure leg deleted."""
    return unlanded(results) | deleted(results)


def live_documents(results: Mapping[str, Any]) -> int:
    """The documents the run's load sent its writers
    (`content_scale_loaders.documents_sent`), less those the run left out (`skipped`)."""
    return loaders.documents_sent(results["deal"], results["loaded"]) - len(skipped(results))


def skipped_by_cause(results: Mapping[str, Any], runs: Sequence[Piece]) -> dict[str, int]:
    """The documents the run left out (`skipped`) before the last of `runs` ends, each
    counted once under the first of its causes: deleted by the erasure leg, then each cause
    the load recorded (`gates.UNLANDED`) in turn. Those before the first run's first
    document count too: the window the runs write starts at the deal's first."""
    end = runs[-1].end
    causes = {"deleted": deleted(results)}
    causes |= {cause: set(results["loaded"]["unlanded"][cause]) for cause in gates.UNLANDED}
    counts: dict[str, int] = {}
    seen: set[int] = set()
    for cause, found in causes.items():
        mine = {d for d in found if d < end} - seen
        counts[cause] = len(mine)
        seen |= mine
    return counts


def deal_files(folder: Path, sizes: Sequence[Sequence[Any]]) -> list[loaders.BucketKey]:
    """The buckets of the run's deal (`sizes`, its `[namespace, bucket, documents]`), each
    with its file in `folder` as the run dealt it. RuntimeError where a file is missing or
    holds other than the documents the run dealt its bucket, as the deal of another run
    does."""
    keys = []
    for ns, b, n in sizes:
        key = (ns, int(b))
        path = loaders.deal_path(folder, key)
        if not path.is_file():
            raise RuntimeError(f"{path} is missing: --deal-dir names the --results run's deal")
        size = path.stat().st_size
        if size != n * loaders.PAIR.size:
            raise RuntimeError(
                f"{path} holds {size:,} bytes, not the {n * loaders.PAIR.size:,} of the "
                f"{n:,} documents the --results run dealt it"
            )
        keys.append(key)
    return keys


def pieces(folder: Path, results: Mapping[str, Any], count: int, parts: int) -> list[Piece]:
    """The first `count` of the documents the run's load left live, cut into `parts` runs of
    as many of them as each other within one. The load's deal in `folder` holds each of its
    documents as its line and the line's offset, each bucket's file in the corpus's order
    (`content_scale_loaders.deal_texts`, `deal_files`): merged, they are the load's
    documents in that order, and a run's lines that hold none are those the load skipped,
    blank or with no text. The documents the run left out are not counted (`skipped`): a
    run's lines hold them, and each piece names its own for its writer to skip. RuntimeError
    where the deal holds fewer."""
    gone = skipped(results)
    keys = deal_files(folder, results["deal"]["sizes"])
    dealt = (
        pair
        for pair in heapq.merge(*(loaders.dealt_pairs(folder, key) for key in keys))
        if pair[0] not in gone
    )
    starts = [count * p // parts for p in range(parts)]
    wanted = set(starts)
    firsts: dict[int, loaders.Pair] = {}
    held, last = 0, -1
    for i, offset in itertools.islice(dealt, count):
        if held in wanted:
            firsts[held] = (i, offset)
        held, last = held + 1, i
    if held < count:
        raise RuntimeError(
            f"the load's deal in {folder} holds {held:,} documents the run left live, fewer "
            f"than the {count:,} to write"
        )
    runs = [firsts[n] for n in starts]
    ends = [i for i, _ in runs[1:]] + [last + 1]
    return [
        Piece(i, offset, end, frozenset(d for d in gone if i <= d < end))
        for (i, offset), end in zip(runs, ends, strict=True)
    ]


async def write_part(
    main: Main, services: Kept, args: argparse.Namespace, piece: Piece
) -> cm.Written:
    """The documents of `piece`'s lines written into main's tables as the fixture's
    documents (`content_scale_main`), `args.batch` of a namespace's a write and
    `args.in_flight` writes at once, skipping those the run left out (`Piece.skipped`). Only
    the piece's lines of the corpus are read. RuntimeError at the first batch that holds any
    other document whose live version the load did not land whole."""
    async with kept_shard(services) as (c, placed):
        types = await copy_types()
        writer = cm.Writer(main.org, get_embedder())
        out = cm.Written()
        lines = hosted.texts(Path(args.texts), piece.first, piece.offset, piece.end)

        async def write(namespace: str, read: list[tuple[int, str]]) -> None:
            docs = {doc_address(uri_of(i)): (i, t) for i, t in read}
            ns = placed[namespace]
            whole = await landed(c, ns, list(docs))
            # A document the load lost and did not record fails the suite at its batch, rather
            # than at the count once every process has written.
            if lost := [i for k, (i, _) in docs.items() if k not in whole]:
                raise RuntimeError(
                    f"the load did not land line {min(lost) + 1} of --texts whole and did not "
                    f"record it ({len(lost):,} documents of a batch of {namespace})"
                )
            found = sorted((docs[k], k, d) for k, d in whole.items())
            if any(d.width != main.dims for *_, d in found):
                # The cutover cuts the served vector to the content width: only a loaded
                # vector of that width comes out of it as the load landed it.
                raise RuntimeError(f"the load landed vectors other than {main.dims} wide")
            tags = (source_tag(MIGRATION_SOURCE),) if namespace == SOURCE_NAMESPACE else ()
            batch = [cm.fixture_doc(i, namespace, uri_of(i), t, tags) for (i, t), _, _ in found]
            vectors = ShardVectors(main, ns, {uri_of(i): (k, d) for (i, _), k, d in found}, types)
            chunks = {uri_of(i): d.chunks for (i, _), _, d in found}
            out.add(await writer.write(namespace, batch, chunks, vectors))

        def jobs() -> Iterator[Awaitable[None]]:
            reading: dict[str, list[tuple[int, str]]] = {}
            for i, text, _ in lines:
                if i in piece.skipped:
                    continue
                namespace = load.namespace_of(i)
                read = reading.setdefault(namespace, [])
                read.append((i, text))
                if len(read) == args.batch:
                    yield write(namespace, reading.pop(namespace))
            for namespace, read in reading.items():
                yield write(namespace, read)

        async with cm.beating():
            await load.bounded(jobs(), args.in_flight)
        return out


def write_process(main: Main, services: Kept, args: argparse.Namespace, piece: Piece) -> cm.Written:
    """`write_part` in a process of its own, wired as the suite command wires its own
    (`content_scale.suite`), with its own connections."""
    from server.wiring import wire

    wire()

    async def measure(services: Kept, args: argparse.Namespace) -> cm.Written:
        return await write_part(main, services, args, piece)

    return asyncio.run(_connected(measure, services, args))


async def run_all[T](
    pool: ProcessPoolExecutor, calls: Sequence[tuple[Callable[..., T], tuple[Any, ...]]]
) -> list[T]:
    """Each call's result, each run in `pool`. The first to fail stops the others at
    once, its processes terminated, and raises: the kept services bill until the suite
    ends."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.gather(*(loop.run_in_executor(pool, f, *a) for f, a in calls))
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        # The suite process starts no other process of its own.
        for child in multiprocessing.active_children():
            child.terminate()
            child.join()
        raise


async def write_main(
    main: Main, services: Kept, args: argparse.Namespace, runs: Sequence[Piece]
) -> cm.Written:
    """The org's documents written into main's tables, each of `runs` (`pieces`) by a
    process of its own; in this process for one."""
    if len(runs) == 1:
        return await write_part(main, services, args, runs[0])
    spawn = multiprocessing.get_context("spawn")
    out = cm.Written()
    with ProcessPoolExecutor(len(runs), mp_context=spawn) as pool:
        calls = [(write_process, (main, services, args, piece)) for piece in runs]
        for written in await run_all(pool, calls):
            out.add(written)
    return out


async def hold_and_erase(org: str, written: cm.Written) -> int:
    """The fixture's holds and erasures, through their ops: the held documents under
    document holds, `SOURCE_NAMESPACE` under the source hold, then a user erasure of each
    user a held document is filed under, which waits on its holds. The users erased."""
    for namespace, uris in sorted(written.held.items()):
        await cm.place_holds(org, namespace, sorted(uris))
    await cm.place_source_hold(org, SOURCE_NAMESPACE, MIGRATION_SOURCE)
    await cm.erase_users(org, list(load.NAMESPACES), sorted(written.users))
    return len(written.users)


async def timed_run() -> tuple[content_cutover_run.Report, dict[str, float]]:
    """`content_cutover_run.run` with the seconds steps 8 and 9 took, as `backup_s` and
    `drop_s`."""
    took: dict[str, float] = {}

    def timed(name: str, step: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def call(*a: Any, **kw: Any) -> Any:
            started = time.monotonic()
            try:
                return await step(*a, **kw)
            finally:
                took[name] = round(time.monotonic() - started, 3)

        return call

    backup = timed("backup_s", content_cutover_run.back_up_all)
    drop = timed("drop_s", content_cutover_run.finish)
    with (
        mock.patch.object(content_cutover_run, "back_up_all", backup),
        mock.patch.object(content_cutover_run, "finish", drop),
    ):
        report = await content_cutover_run.run()
    return report, took


async def copied_rows(org: str, namespaces: Sequence[str]) -> dict[str, int]:
    """What the copy wrote on the shards of the fixture's rows, by the step that copies
    them (`gates.MIGRATION_COPIED`)."""
    copied: Counter[str] = Counter()
    for e in (await content_directory.resolve(org, list(namespaces))).placed.values():
        c = await content_directory.writer_client(e.shard_ids()[0])
        found = await cutover_store.counts(c, e.org_id, e.ns_id, content_cutover.CARRIED_TABLES)
        held = await c.query_one(_HELD_KEYS, {"org_id": e.org_id, "ns_id": e.ns_id})
        copied["documents"] += found["documents"]
        copied["versions"] += sum(found["heads"].values())
        copied["carried"] += sum(found["carried"].values())
        copied["codes"] += sum(found["vector_codes"].values())
        copied["held_keys"] += int((held or {"n": 0})["n"])
        copied["originals"] += found["originals"][0]
        copied["hold_waits"] += sum(found["hold_waits"].values())
    return dict(copied)


async def fresh_directory() -> None:
    """Refuse a Postgres that already places a content org: the suite's own directory
    places only its org, on the shard it registers."""
    row = await pg.fetchrow("SELECT org FROM loom.content_orgs LIMIT 1")
    if row is not None:
        raise load.SharedStack(
            f"the migration suite runs on a Postgres of its own: this one places org {row['org']!r}"
        )


def migration_refusal(services: Kept, args: argparse.Namespace) -> str | None:
    """Why the migration suite may not run on the kept services: main's tables elsewhere
    than on the kept writer service, where their vectors are copied from the kept shard's,
    originals stored elsewhere than in a bucket, or no ClickHouse Cloud service and key
    through which step 8 reads its backups."""
    target = f"{settings.ch_host}:{settings.ch_port}"
    if target != services.writer:
        return (
            "the migration suite writes main's tables on the ClickHouse LOOM_CH_HOST and "
            f"LOOM_CH_PORT name, {target}, beside the kept shard: name the kept writer "
            f"service, {services.writer}"
        )
    if settings.document_object_store != "s3" or not settings.document_s3_bucket:
        return (
            "the fixture's uploads keep their originals in a bucket, as a hosted deployment "
            "does: set LOOM_DOCUMENT_OBJECT_STORE=s3 and LOOM_DOCUMENT_S3_BUCKET"
        )
    if not args.cloud_service:
        return "the cutover's step 8 waits for the kept writer service's backup: --cloud-service"
    if not (settings.content_cloud_api_key and settings.content_cloud_organization):
        return (
            "the cutover's step 8 reads the writer service's backups: set "
            "LOOM_CONTENT_CLOUD_API_KEY and LOOM_CONTENT_CLOUD_ORGANIZATION"
        )
    return None


async def migration(services: Kept, args: argparse.Namespace) -> dict[str, Any]:
    """The migration section (`gates.migration`): the documents the run's load left live
    and whole, or the first `--documents` of them (`pieces`), with those the run left out
    among them counted by cause (`skipped_by_cause`), written into main's tables as an org
    with the fixture's shares (`content_scale_main`), every publication its writes left owed
    delivered, then the cutover's run (`content_cutover_run.run`) onto a content database of
    its own on the kept writer service, whose warehouse names its ClickHouse Cloud service,
    timed."""
    await fresh_directory()
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None  # always a cut of the served model
    dims, _ = parsed
    results = json.loads(Path(args.results).read_text())
    count = args.documents or live_documents(results)
    parts = max(1, args.processes)
    runs = await asyncio.to_thread(pieces, deal_folder(args), results, count, parts)
    org = f"{load.ORG}-migration-{secrets.token_hex(3)}"
    main = Main(org, dims, settings.embedding_dim, services.database)
    await cm.register_source(org, SOURCE_NAMESPACE, MIGRATION_SOURCE)
    written = await write_main(main, services, args, runs)
    documents = sum(written.documents.values())
    if documents < count:
        raise RuntimeError(f"the kept shard holds {documents:,} documents of {count:,}")
    erased = await hold_and_erase(org, written)
    waiting = await ch.get_client().query_one(_WAITING, {"org": org}) or {"n": 0}
    # Before the copy, which reads what main holds: no server runs on these stores.
    delivering = time.monotonic()
    await cm.deliver_owed(org)
    delivery_s = round(time.monotonic() - delivering, 3)
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(
            w,
            MIGRATION_WAREHOUSE,
            services.writer,
            services.search,
            cloud_service=args.cloud_service,
        )
        shard = await content_directory.register_shard(
            w, "pooled", "", MIGRATION_WAREHOUSE, args.database, 1 << 42
        )
    await content_migrate.apply_shard(shard)
    started = datetime.now(UTC)
    report, took = await timed_run()
    assert report.copied_at is not None  # under the Postgres authority
    c = await content_directory.writer_client(shard)
    entries = (await content_directory.resolve(org, list(load.NAMESPACES))).placed
    org_id = next(iter(entries.values())).org_id
    trained = await c.query_one(_TRAINED, {"org_id": org_id}) or {"n": 0}
    codes = await c.query_one(_CODES, {"org_id": org_id}) or {"n": 0}
    return {
        "hours": round((report.copied_at - started).total_seconds() / 3600, 4),
        **took,
        "copied": await copied_rows(org, load.NAMESPACES),
        "shares": {
            **{k: written.kinds[k] for k in cm.SHARES},
            "source_held": written.documents[SOURCE_NAMESPACE],
            "erasures": erased,
            "waiting": int(waiting["n"]),
        },
        "publication_pending": written.pending,
        "delivery_s": delivery_s,
        "trained": int(trained["n"]),
        "codes_written": int(codes["n"]),
        "documents": documents,
        "skipped": skipped_by_cause(results, runs),
        "chunks": written.chunks,
        "live_chunks": written.live_chunks,
        "namespaces": len(report.copied),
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
