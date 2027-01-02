"""The embedding drain under the Postgres authority
(docs/architecture/content-shards.md#the-embedding-drain): it sends each content shard's
queued chunks to the content embedder and returns their vectors to their namespaces'
writers.

A pass gives every shard of the cell but those a restore replaced a turn, each an even share
of the time the pass has left, from a shard this process's holder name picks, so the workers
pods spread over them. A turn holds the shard's drain lease (`content-drain:<shard>`) and
runs batches until its time is spent or the queue is empty; a shard another process drains
is passed over.

A turn's round-robin (`embed_drain.Fair`) runs over a window of the shard's orgs with queued
chunks (`embed_queue.next_org`), from the org after the one it served last, as many as
`content_embed_drain_read_chunks` holds a batch of, leaving out the orgs the cell takes no
work from and those past their daily token budget. It reads each org's chunks newest first,
a share of that setting at a time, and reads more as soon as they run out, each read
starting below the org's last pick (`embed_queue.queued`). An org the turn drained, or that
passed its budget, leaves the window, and the next org with queued chunks takes its place.
While the window has room for more orgs, each pick looks over the shard's orgs again once
the last look went round, so an org that queued chunks since joins it at the next batch. An
org the turn drained is read again only above the newest row the turn found of it. Once the
window has handed out `content_embed_drain_read_chunks` chunks, or emptied, the next one
opens. Each batch picks up to `content_embed_drain_batch_chunks` and:

1. reads the heads of its versions beside the segments their windows reach, then unwraps the
   live versions' document keys with the source keys one Postgres statement reads for the
   batch, a deleted source key a legal hold keeps included; a version whose source key is
   gone opens through `shard_holds.held_document_keys`. A version whose head is no longer
   `live`, or that neither opens, is opened for nothing, and its queue rows are deleted with
   their counts;
2. rebuilds each chunk's embedding input from its window's segments
   (`segments.stored_input`) and sends it once to each provider call its models need, a call
   of each org: the served embedder once for every prefix model, each cut from that one
   vector, and the endpoint once for its model, the cuts and their int8 codes built off the
   event loop (`_landing`). Each call's tokens are metered and charged to its org's budget
   as it returns; an input the embedder refuses as too long is that chunk's alone, which
   stays lexical under that model (`_refuse`);
3. returns each namespace's vectors in one `content_writer.submit_vectors` call, so a
   chunk's vectors under both models of a switch land in one insert unless an org's route
   carries one of the two calls (below), then deletes that namespace's settled queue rows,
   meters how many of them were its org's backlog (the org's share of the drain, which a
   sync turn's backpressure reads, `content_sync`) and takes back the count of each vector
   the writer dropped.

The groups an org's embedding route carries go to the turn's route lane instead
(docs/architecture/embedding-routes.md#route-lanes), a group by namespace and route role:
a chunk whose two models go through two routes, or a route and the deployment's embedder,
is sent and lands once in each group. The turn hands each group to the lane as it picks it
and keeps picking, the lane sends and lands it in parts of one request of its route, at
most the route's concurrency at once, and the turn passes over an org while its route for
any role its next chunk's models need (`route_role`) has no call free. A route's failure
leaves that route's chunks queued and never ends the pass; a route call still running when
the turn ends is cut, its chunks left queued, and what the part's earlier calls brought
back still lands.

An embedder that fails ends the pass once what it already sent has landed: the rest stays
queued, the queue grows while it is down and drains once it answers. A writer that fails
leaves its namespace's rows for a later turn. A model this process cannot embed with
(`settings.content_model_refusal`) is left out of its reads, so its chunks wait for a
process that can, or for the switch that retires the model, and hold no other chunk back.
ClickHouse-only and Lite have no content shard and run no drain.
"""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final

from server.clients.embedding_route import calls_at_once, route_inputs
from server.core import ch, content_directory, embed_controls, leases, org_registry, pg
from server.core.content_directory import Entry
from server.core.errors import ProviderUnavailableError
from server.core.ttl_cache import TtlCache
from server.embedding import length_refusal
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.content import content_embedder, route_role
from server.embedding.embedder import Embedder
from server.embedding.prefix import PrefixEmbedder
from server.knowledge.app import content_writer
from server.knowledge.app.model_switch import queued_models, serving_model
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.content_backpressure import backlog_models
from server.knowledge.domain.content_batch import Embedded
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.domain.content_vectors import int8_of
from server.knowledge.domain.embed_drain import Fair
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_metering, shard_holds, source_keys
from server.knowledge.store import embed_queue as store
from server.knowledge.store.content_vectors import unembedded_metric
from server.knowledge.store.embed_queue import ChunkKey, Cursor, Queued, QueueRow, VersionKey
from server.llm import customer, embedding_route
from server.llm.embedding_route import Route
from server.llm.identity import Attribution
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

LEASE = "content-drain"
LEASE_KINDS: Final = (LEASE,)

# Each shard's round-robin, kept while this process drains it.
_fair: dict[int, Fair] = {}
# The models this process cannot embed with, found as their chunks were picked: its reads
# leave them out until it restarts.
_cannot: set[str] = set()
# Builds each batch's vectors of record (`_landing`), one batch at a time in a process: the
# GIL runs one thread anyway, and the loop then waits on one thread for it.
_VECTORS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-drain-vectors")


@dataclass
class Result:
    # Batches run, and the chunks they sent to the embedder.
    batches: int = 0
    embedded: int = 0
    # Vectors the writers inserted, and those they dropped: their version ended meanwhile.
    landed: int = 0
    dropped: int = 0
    # Queued chunks of versions no longer live, deleted unsent.
    ended: int = 0
    # Chunks the embedder refused as too long, left lexical: their rows under the serving
    # model deleted from the queue, those under the model a switch moves to parked.
    refused: int = 0
    # Tokens sent to the embedder.
    tokens: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


class EmbedderDown(Exception):
    """The embedder failed a batch's call: the pass ends once what it sent has landed."""


@dataclass
class _Pace:
    """The longest batch of the pass so far, in seconds. A new batch or turn starts only
    when twice that is left."""

    longest: float = 0.0

    def room(self, left: float) -> bool:
        return left > 2 * self.longest


# -- daily budgets ------------------------------------------------------------------------


@dataclass
class _Spend:
    """An org's tokens sent today: as read from its shards, and sent by this process since."""

    read: int
    sent: int = 0


_spend: TtlCache[tuple[str, datetime], _Spend] = TtlCache(
    lambda: settings.content_embed_budget_read_seconds,
    name="knowledge.content_embed_spend",
    # not a setting: a guard on process memory; an org dropped from it is only read again
    maxsize=10_000,
)


def _today() -> datetime:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def _spent(org: str, day: datetime) -> _Spend:
    """`org`'s tokens sent since `day` began, read from each shard of its namespaces at most
    every `content_embed_budget_read_seconds`."""
    found = _spend.get((org, day))
    if found is None:
        org_id, places = await content_directory.org_places(org)
        read = 0
        if org_id is not None:
            for shard, ns_ids in places.items():
                client = await content_directory.writer_client(shard)
                read += await store.spent(client, org_id, ns_ids, day)
        found = _Spend(read)
        _spend.put((org, day), found)
    return found


async def budget_spent(org: str) -> bool:
    """Whether `org`'s daily token budget is spent, so its chunks wait for the next UTC day.
    Raises when the spend cannot be read: a sync turn's backpressure pauses the org then
    (`content_sync`)."""
    budget = embed_controls.of(org).daily_tokens
    if budget is None:
        return False
    spend = await _spent(org, _today())
    return spend.read + spend.sent >= budget


async def _over_budget(org: str) -> bool:
    """`budget_spent`, with a spend that cannot be read counted as spent, for that org
    alone."""
    try:
        return await budget_spent(org)
    except Exception as e:  # noqa: BLE001 — an unreadable spend holds back its own org alone
        pass_context.note_failure(e, "content embedding budget")
        return True


def _charge(org: str, tokens: int) -> None:
    found = _spend.get((org, _today()))
    if found is not None:
        found.sent += tokens


# -- the pass -----------------------------------------------------------------------------


def _rotated(shards: Sequence[int]) -> list[int]:
    """`shards` from the one this process's holder name picks."""
    if not shards:
        return []
    at = zlib.crc32(leases.default_holder().encode()) % len(shards)
    return [*shards[at:], *shards[:at]]


async def drain(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every content shard no restore replaced by default, each turn
    an even share of the time the pass has left. A shard whose turn failed sits out the rest
    of the pass; an embedder that failed ends it."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = await content_directory.serving_shards()
    turns = _rotated(shards)
    pace = _Pace()
    left_work = failed = False
    for i, shard in enumerate(turns):
        pass_context.check_stop()
        left = pass_context.time_left()
        if not pace.room(left):
            left_work = True
            break
        until = time.monotonic() + left / (len(turns) - i)
        try:
            async with leases.cluster_lease(
                f"{LEASE}:{shard}", ttl_s=settings.content_embed_drain_lease_ttl_seconds
            ):
                left_work |= await _turn(shard, until, refused, pace, result)
        except leases.LeaseBusy:
            continue
        except EmbedderDown as e:
            pass_context.note_failure(e.__cause__ or e, "content embedder")
            return result
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            failed = True
            pass_context.note_failure(e, f"content shard {shard}")
    if left_work:
        pass_context.mark_behind(despite_failures=True)
    elif not (result.batches or failed):
        pass_context.mark_idle()
    return result


@dataclass
class _Org:
    """An org in a turn: its name, its chunks read and not picked yet, newest first, the
    newest queue row the turn found of it, and the range its next read takes, below its last
    pick and above the newest row the turn had found when it last drained the org; and
    whether its chunks are every one queued in that range (`whole`)."""

    name: str
    chunks: list[Queued] = field(default_factory=list)
    below: Cursor | None = None
    above: Cursor | None = None
    newest: Cursor | None = None
    whole: bool = False

    @property
    def done(self) -> bool:
        """Whether the turn has picked every chunk it found queued for the org."""
        return self.whole and not self.chunks

    def let_go(self) -> None:
        """Drop the chunks read and not picked, so the next read starts below the last
        pick."""
        if self.chunks:
            self.chunks, self.whole = [], False

    def reopen(self) -> None:
        """Read the drained org again from its newest row down to the newest the turn found
        of it: the chunks queued since, never one the turn picked."""
        self.below, self.above, self.whole = None, self.newest, False


@dataclass
class _Scan:
    """The shard's orgs with queued chunks, each once, from the org after `start` round to
    it, by the first queue row past the org before (`after`)."""

    start: int
    after: int
    wrapped: bool = False
    ended: bool = False

    async def next(self, client: ch.ContentShardClient) -> tuple[int, str] | None:
        """The next org and its name; None once the scan is round."""
        while not self.ended:
            found = await store.next_org(client, self.after)
            if found is not None and not (self.wrapped and found[0] > self.start):
                self.after = found[0]
                return found
            if self.wrapped or self.start == 0:
                self.ended = True
            else:
                self.wrapped, self.after = True, 0
        return None


@dataclass
class _Lane:
    """A turn's route lane: the parts of routed groups it was handed, each sent and landed
    by a task of its own (`_routed`) once its route, (org, role), has a call free (`width`,
    the route's concurrency) and the process has a reply buffer free (`calls_at_once`). No
    route call starts past `until`, and one still running then is cut."""

    until: float
    room: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(calls_at_once()))
    slots: dict[tuple[str, str], asyncio.Semaphore] = field(default_factory=dict)
    width: dict[tuple[str, str], int] = field(default_factory=dict)
    # Parts handed and not done, by route.
    queued: Counter[tuple[str, str]] = field(default_factory=Counter)
    tasks: list[asyncio.Task[None]] = field(default_factory=list)
    # The first error a part raised.
    error: Exception | None = None
    freed: asyncio.Event = field(default_factory=asyncio.Event)

    def full(self, org: str, roles: Iterable[str]) -> bool:
        """Whether a route of `org` in one of `roles` has no call free for another part."""
        keys = [(org, role) for role in roles]
        return any(key in self.width and self.queued[key] >= self.width[key] for key in keys)

    def blocked(self) -> bool:
        """Whether a route has no call free, so the turn may pass over an org."""
        return any(n >= self.width[key] for key, n in self.queued.items())

    def start(self, route: Route, part: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run `part`, which sends its calls to `route`."""
        key = (route.org, route.role)
        if key not in self.slots:
            self.slots[key] = asyncio.Semaphore(route.concurrency)
            self.width[key] = route.concurrency
        slot = self.slots[key]
        self.queued[key] += 1

        async def run() -> None:
            try:
                async with slot, self.room:
                    await part()
            except Exception as e:  # noqa: BLE001 — raised by `finish`, once every part is done
                self.error = self.error or e
            finally:
                self.queued[key] -= 1
                self.freed.set()

        self.tasks.append(asyncio.ensure_future(run()))

    async def wait_freed(self) -> None:
        """Wait until a part is done since `freed` was cleared, or the turn's time is up."""
        try:
            await asyncio.wait_for(self.freed.wait(), max(0.0, self.until - time.monotonic()))
        except TimeoutError:
            pass

    async def finish(self, *, cut: bool) -> None:
        """Wait for the parts handed, each route call cut at `until`; with `cut`, cut them
        now. Raises the first error a part raised, once every part is done."""
        if cut:
            for task in self.tasks:
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.error is not None and not cut:
            raise self.error


@dataclass
class _Turn:
    """A shard's turn: its client, round-robin and quantum, the orgs the cell takes no work
    from, each org it met, the window of orgs its round-robin runs over, the chunks picked
    since that opened and the scan that fills it, its route lane, and whether a batch left
    chunks queued for a later pass."""

    client: ch.ContentShardClient
    fair: Fair
    quantum: float
    refused: Collection[str]
    lane: _Lane
    orgs: dict[int, _Org] = field(default_factory=dict)
    window: list[int] = field(default_factory=list)
    handed: int = 0
    scan: _Scan = field(default_factory=lambda: _Scan(0, 0, ended=True))
    waiting: bool = False


async def _turn(
    shard: int, until: float, refused: Collection[str], pace: _Pace, result: Result
) -> bool:
    """Drain the shard in batches until the turn has picked every chunk it found queued or
    `until` (monotonic) leaves no room for another batch, then wait for its route lane's
    parts. True when it left chunks queued: for want of time, or chunks that wait (their
    writer's batch still landing, their namespace being restored, their org's calls held,
    their writer or route failing)."""
    fair = _fair.setdefault(shard, Fair())
    fair.start()
    turn = _Turn(
        await content_directory.writer_client(shard),
        fair,
        settings.content_embed_drain_quantum_tokens,
        refused,
        _Lane(until),
    )
    try:
        left = await _batches(turn, until, pace, result)
    except BaseException:
        await turn.lane.finish(cut=True)
        raise
    await turn.lane.finish(cut=False)
    return left or turn.waiting


async def _batches(turn: _Turn, until: float, pace: _Pace, result: Result) -> bool:
    """`_turn`'s batches: True when time ran out. With nothing to pick while an org waits
    for a call of its route, wait for one."""
    while True:
        pass_context.check_stop()
        turn.lane.freed.clear()
        picked = await _pick(turn)
        if not picked:
            # A part done during the pick may have freed an org it passed over.
            if not turn.lane.blocked() and not turn.lane.freed.is_set():
                return False
            await turn.lane.wait_freed()
            if time.monotonic() >= until:
                return True
            continue
        started = time.monotonic()
        await _batch(turn, picked, result)
        pace.longest = max(pace.longest, time.monotonic() - started)
        if not pace.room(until - time.monotonic()):
            return True


async def _pick(turn: _Turn) -> list[Queued]:
    """The next batch's chunks, up to `content_embed_drain_batch_chunks`, by the round-robin
    over the window's orgs, each org read again as its chunks run out. A window opens when
    the last one emptied or handed out `content_embed_drain_read_chunks` chunks, and a pick
    stops once one it opened yields none. A window with room starts a new scan once the last
    went round, for the orgs that queued chunks since."""
    limit = settings.content_embed_drain_batch_chunks
    picked: list[Queued] = []
    opened = False
    # An org the last batch drained leaves the window first, so a new scan can take it
    # back with the chunks it queued during that batch.
    turn.window = [o for o in turn.window if not turn.orgs[o].done]
    if turn.scan.ended and len(turn.window) < _room():
        turn.scan = _Scan(turn.fair.last, turn.fair.last)
    while len(picked) < limit:
        if not turn.window or turn.handed >= settings.content_embed_drain_read_chunks:
            if opened:
                break
            _open_window(turn)
            opened = True
        await _read(turn)
        if not turn.window:
            continue
        # An org whose next chunk goes to a route with no call free waits for one.
        orgs = {o: turn.orgs[o] for o in turn.window if not _waits(turn.lane, turn.orgs[o])}
        got = turn.fair.pick(
            {o: org.chunks for o, org in orgs.items()},
            {o: embed_controls.of(org.name).weight for o, org in orgs.items()},
            quantum=turn.quantum,
            limit=limit - len(picked),
            whole={o for o, org in orgs.items() if org.whole},
        )
        if not got:
            break
        opened = False
        for org_id, n in Counter(q.org_id for q in got).items():
            org = turn.orgs[org_id]
            org.below = org.chunks[n - 1].cursor
            del org.chunks[:n]
        turn.handed += len(got)
        picked += got
    return picked


def _waits(lane: _Lane, org: _Org) -> bool:
    """Whether `org`'s route for a role its next chunk's models need has no call free."""
    return bool(org.chunks) and lane.full(org.name, map(route_role, org.chunks[0].models))


def _open_window(turn: _Turn) -> None:
    """Start the round-robin's next window, from the org after the one it served last. The
    orgs leaving the window let go of the chunks they read."""
    for org_id in turn.window:
        turn.orgs[org_id].let_go()
    turn.window, turn.handed = [], 0
    turn.scan = _Scan(turn.fair.last, turn.fair.last)


def _room() -> int:
    """The orgs a window holds: as many as `content_embed_drain_read_chunks` holds a batch
    of, at least one."""
    return max(
        1, settings.content_embed_drain_read_chunks // settings.content_embed_drain_batch_chunks
    )


async def _read(turn: _Turn) -> None:
    """Fill the window from its scan up to `_room()` orgs, and read each of its orgs whose
    chunks ran out and are not every one queued: up to an even share of
    `content_embed_drain_read_chunks`, at least a batch. An org past its daily budget leaves
    the window, and so does one the turn drained, each replaced by the scan's next org with
    chunks to pick."""
    count = _room()
    while True:
        await _fill(turn, count)
        share = max(
            settings.content_embed_drain_batch_chunks,
            settings.content_embed_drain_read_chunks // max(1, len(turn.window)),
        )
        kept: list[int] = []
        for org_id in turn.window:
            org = turn.orgs[org_id]
            if await _over_budget(org.name):
                org.let_go()
                continue
            if not org.chunks and not org.whole:
                found, org.whole = await store.queued(
                    turn.client,
                    org_id,
                    below=org.below,
                    above=org.above,
                    skip_models=_cannot,
                    rows=share,
                )
                if found and org.below is None:
                    org.newest = found[0].newest
                org.chunks = found
            if not org.done:
                kept.append(org_id)
        left = len(kept) < len(turn.window)
        turn.window = kept
        if not left or turn.scan.ended:
            return


async def _fill(turn: _Turn, count: int) -> None:
    """Add the scan's next orgs outside the window to it until it holds `count`: orgs the
    cell takes work from, within their daily budget. One the turn drained is read again from
    its newest row down to the newest the turn found of it, for the chunks it queued
    since."""
    while len(turn.window) < count:
        found = await turn.scan.next(turn.client)
        if found is None:
            return
        org_id, name = found
        if org_id in turn.window or not org_registry.takes_work(name, turn.refused):
            continue
        if await _over_budget(name):
            continue
        org = turn.orgs.setdefault(org_id, _Org(name))
        if org.done:
            org.reopen()
        turn.window.append(org_id)


# -- a batch ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Chunk:
    """A picked chunk to embed: its queue row, its namespace's row, the segments of its
    window and its version's document key, the models it is embedded under, and its
    embedding input as its write embedded it."""

    queued: Queued
    entry: Entry
    window: list[Segment]
    document: DocumentKey
    models: list[str]
    text: str


@dataclass
class _Batch:
    """One batch on a shard: its client, and by org its chunks picked, the chunks it sent
    and their tokens; and whether it left a chunk queued for a later pass."""

    client: ch.ContentShardClient
    picked: Counter[int]
    sent: Counter[int] = field(default_factory=Counter)
    tokens: Counter[int] = field(default_factory=Counter)
    waiting: bool = False


async def _batch(turn: _Turn, picked: list[Queued], result: Result) -> None:
    """Send one batch (the module's steps 1 to 3). EmbedderDown, once what the embedder sent
    before it failed has landed."""
    batch = _Batch(turn.client, Counter(q.org_id for q in picked))
    work, embedders = await _prepare(batch, _merged(picked), turn.refused, result)
    work = await _hand_routed(turn, work, embedders, result)
    vectors, down = await _send(batch, work, embedders, result)
    for entry, landing in vectors.items():
        await _land(batch, entry, landing, result)
    turn.fair.settle(batch.picked, batch.sent, batch.tokens, turn.quantum)
    turn.waiting |= batch.waiting
    result.batches += 1
    result.embedded += batch.sent.total()
    if down is not None:
        raise EmbedderDown() from down


async def _hand_routed(
    turn: _Turn, work: list[_Chunk], embedders: Mapping[str, ContentEmbedder], result: Result
) -> list[_Chunk]:
    """Hand each group of `work` an org's embedding route carries to the turn's lane, in
    parts of one request of that route; the chunks of the other groups. A group is one
    customer's chunks (`customer.groups`) with their models of one route role (`_by_role`),
    so a chunk whose models go through two routes, or a route and the deployment's
    embedder, is sent and lands in each group apart, and no route waits on another."""
    rest: list[_Chunk] = []
    who = [Attribution(c.queued.org, c.queued.namespace) for c in work]
    for attribution, positions in (await customer.groups(who)).items():
        for role, chunks in _by_role([work[i] for i in positions]).items():
            route = await embedding_route.lane_of(attribution.org, attribution.namespace, role)
            if route is None:
                rest += chunks
                continue
            step = route_inputs(max(_base(embedders[m]).dim for c in chunks for m in c.models))
            for i in range(0, len(chunks), step):
                part = chunks[i : i + step]
                turn.lane.start(route, partial(_routed, turn, part, embedders, result))
    return rest


def _by_role(work: Iterable[_Chunk]) -> dict[str, list[_Chunk]]:
    """`work` by the role of the route each provider call it needs would go to
    (`route_role`), each chunk with its models of that role."""
    out: dict[str, list[_Chunk]] = defaultdict(list)
    for c in work:
        models: dict[str, list[str]] = defaultdict(list)
        for m in c.models:
            models[route_role(m)].append(m)
        for role, named in models.items():
            out[role].append(c if len(models) == 1 else replace(c, models=named))
    return out


async def _routed(
    turn: _Turn, work: list[_Chunk], embedders: Mapping[str, ContentEmbedder], result: Result
) -> None:
    """Send and land one part of a routed group, its route calls cut when the turn's time
    is up: what the calls before the cut brought back lands, and was metered once. A call
    the route did not answer (`embedding_route.isolating`) leaves its chunks queued, and
    the turn goes on."""
    batch = _Batch(turn.client, Counter())
    if time.monotonic() >= turn.lane.until:
        turn.waiting = True
        return
    with embedding_route.isolating():
        vectors, failed = await _send(batch, work, embedders, result, until=turn.lane.until)
    if isinstance(failed, TimeoutError):
        batch.waiting = True
    elif failed is not None:
        pass_context.note_failure(failed, "content embedding route")
        batch.waiting = True
    for entry, landing in vectors.items():
        await _land(batch, entry, landing, result)
    # The org's pick was settled with its batch, as if it took no tokens: its route's
    # calls are its own, beside the deployment's. Its count still sets its estimate.
    turn.fair.settle({}, batch.sent, batch.tokens, turn.quantum)
    turn.waiting |= batch.waiting
    result.embedded += batch.sent.total()


def _merged(picked: Iterable[Queued]) -> list[Queued]:
    """`picked` with the rows of a chunk queued at two times in one `Queued`."""
    out: dict[ChunkKey, Queued] = {}
    for q in picked:
        found = out.get(q.key)
        out[q.key] = q if found is None else Queued(q.key, q.org, q.namespace, found.rows + q.rows)
    return list(out.values())


async def _prepare(
    batch: _Batch, picked: list[Queued], refused: Collection[str], result: Result
) -> tuple[list[_Chunk], dict[str, ContentEmbedder]]:
    """Step 1: the picked chunks to embed, each with the models its namespace embeds with
    that this process can, and those models' embedders. A chunk's row under a model its
    namespace no longer embeds with, as its row reads again from Postgres, or of a version
    that ended, is settled here, an ended one's count taken back; a chunk whose namespace is
    being restored or erased, or whose version's batch is still landing, waits."""
    picked = [q for q in picked if org_registry.takes_work(q.org, refused)]
    entries = await _entries(picked)
    # A model a cached row does not name may be one a switch just started, and an id it does
    # not name one a namespace erasure just gave the name: the rows of those orgs are read
    # again before any chunk is deleted as no longer embedded.
    stale = {q.org for q in picked if _unnamed(q, entries)}
    if stale:
        entries = {k: e for k, e in entries.items() if k[0] not in stale}
        entries |= await _entries([q for q in picked if q.org in stale], fresh=True)
    batch.waiting |= any((q.org, q.namespace) not in entries for q in picked)
    picked = [q for q in picked if (q.org, q.namespace) in entries]
    await _drop_retired(batch, [q for q in picked if q.key[1] != entries[q.org, q.namespace].ns_id])
    picked = [q for q in picked if q.key[1] == entries[q.org, q.namespace].ns_id]
    embeds = {name: _embeds(e) for name, e in entries.items()}
    opened = await _open(batch.client, picked, entries)
    embedders = _embedders(m for q in picked for m in q.models if m in embeds[q.org, q.namespace])
    settled: dict[Entry, list[tuple[Queued, str]]] = defaultdict(list)
    uncounted: dict[Entry, list[tuple[Queued, str]]] = defaultdict(list)
    work: list[_Chunk] = []
    for q in picked:
        entry = entries[q.org, q.namespace]
        named = [m for m in q.models if m in embeds[q.org, q.namespace]]
        # A model the namespace no longer embeds with: its vector would be dropped.
        settled[entry] += [(q, m) for m in q.models if m not in named]
        if q.key not in opened:
            batch.waiting = True
            continue
        version = opened[q.key]
        if version is None:
            settled[entry] += [(q, m) for m in named]
            uncounted[entry] += [(q, m) for m in named]
            result.ended += 1
        elif models := [m for m in named if m in embedders]:
            window, document = version
            work.append(_Chunk(q, entry, window, document, models, segments.stored_input(window)))
    for entry, rows in settled.items():
        await _settle(batch, entry, rows, uncounted.get(entry, []))
    return work, embedders


async def _entries(
    picked: Sequence[Queued], *, fresh: bool = False
) -> dict[tuple[str, str], Entry]:
    """The directory rows of the picked chunks' namespaces that are read, from Postgres
    when `fresh`, else as this process caches them: a namespace being restored or erased is
    left out, its chunks left queued."""
    names: dict[str, set[str]] = defaultdict(set)
    for q in picked:
        names[q.org].add(q.namespace)
    out: dict[tuple[str, str], Entry] = {}
    for org, wanted in sorted(names.items()):
        if fresh:
            content_directory.forget(org)
        found = await content_directory.resolve(org, sorted(wanted))
        out |= {(org, name): e for name, e in found.placed.items()}
    return out


def _embeds(entry: Entry) -> tuple[str, ...]:
    """The models `entry`'s namespace embeds its chunks under."""
    return queued_models(entry) if entry.models else ()


def _unnamed(q: Queued, entries: Mapping[tuple[str, str], Entry]) -> bool:
    """Whether `q` is queued under a model its namespace's row does not embed with, or under
    an id other than the row's."""
    entry = entries.get((q.org, q.namespace))
    if entry is None:
        return False
    return q.key[1] != entry.ns_id or not set(q.models) <= set(_embeds(entry))


async def _drop_retired(batch: _Batch, retired: Sequence[Queued]) -> None:
    """Delete the queue rows of `retired`, chunks of an id their namespace's name no longer
    holds (a namespace erasure gives the name a fresh one), unsent. Their counts stay under
    that id, which no search reads."""
    rows: dict[tuple[int, int], list[QueueRow]] = defaultdict(list)
    for q in retired:
        rows[q.org_id, q.key[1]] += [(at, *q.key[2:], m) for at, m in q.rows]
    for (org_id, ns_id), found in sorted(rows.items()):
        await store.settle(batch.client, org_id, ns_id, found)


async def _open(
    client: ch.ContentShardClient,
    picked: Sequence[Queued],
    entries: Mapping[tuple[str, str], Entry],
) -> dict[ChunkKey, tuple[list[Segment], DocumentKey] | None]:
    """Each picked chunk's window opened, its segments with its version's document key, or
    None where its version ended: its head is no longer `live`, `_documents` finds no
    document key for it, or a segment its window reaches is missing. A chunk whose version
    the shard holds no head of yet, whose writer's batch is still landing, is left out. One
    shard statement reads the heads with each chunk's segment and the next, `_documents`
    opens the document keys, and others read the further segments a window reaches
    (`_windows`)."""
    if not picked:
        return {}
    asked: dict[VersionKey, set[int]] = defaultdict(set)
    for q in picked:
        asked[q.version] |= {q.key[4], q.key[4] + 1}
    rows = await store.segments(client, asked)
    documents = await _documents(client, rows, entries)
    ended: dict[ChunkKey, tuple[list[Segment], DocumentKey] | None] = {
        q.key: None for q in picked if q.version in rows and q.version not in documents
    }
    pending = [q for q in picked if q.version in documents]
    live = {v: got for v, got in rows.items() if v in documents}
    return ended | await _windows(client, pending, asked, live, documents)


async def _documents(
    client: ch.ContentShardClient,
    rows: Mapping[VersionKey, Sequence[Mapping[str, Any]]],
    entries: Mapping[tuple[str, str], Entry],
) -> dict[VersionKey, DocumentKey]:
    """The document key of each version of `rows` whose head is `live`, unwrapped with its
    source key, every source key read in one key statement, a deleted one a legal hold
    keeps included. A version whose source key is gone opens through the `held_keys` row a
    document hold keeps of it, read on the shard behind `client`; with neither, it has
    none."""
    by_ids = {(e.org_id, e.ns_id): e for e in entries.values()}
    heads = {v: found[0] for v, found in rows.items() if found[0]["state"] == "live"}
    refs = {
        v: (by_ids[v[:2]].org, by_ids[v[:2]].namespace, h["source_id"], int(h["key_no"]))
        for v, h in heads.items()
    }
    async with pg.connection() as conn:
        keys = await source_keys.read_org_keys(conn, set(refs.values()))
    documents: dict[VersionKey, DocumentKey] = {}
    missing: dict[tuple[int, int], set[tuple[bytes, int]]] = defaultdict(set)
    for v, ref in refs.items():
        source = keys.get(ref)
        if source is None:
            missing[v[:2]].add(v[2:])
            continue
        wrap_key, _ = content_seal.subkeys(source)
        documents[v] = content_seal.unwrap(wrap_key, bytes.fromhex(heads[v]["wrapped_key"]))
    for ids, versions in sorted(missing.items()):
        held = await shard_holds.held_document_keys(by_ids[ids], client, versions)
        documents |= {(*ids, *version): key for version, key in held.items()}
    return documents


async def _windows(
    client: ch.ContentShardClient,
    pending: Sequence[Queued],
    asked: dict[VersionKey, set[int]],
    rows: Mapping[VersionKey, Sequence[Mapping[str, Any]]],
    documents: Mapping[VersionKey, DocumentKey],
) -> dict[ChunkKey, tuple[list[Segment], DocumentKey] | None]:
    """Each chunk of `pending` with its window's segments and its document key, from the
    segments `rows` read and, while a window reaches past what was `asked`, as many segments
    again as it read (`segments.reach`). None where a segment the window reaches is missing,
    or where the version's head left `live` before a later read."""
    out: dict[ChunkKey, tuple[list[Segment], DocumentKey] | None] = {}
    found: dict[VersionKey, dict[int, Segment]] = defaultdict(dict)
    while pending:
        for v, got in rows.items():
            found[v] |= _opened(got, documents[v], v)
        more: dict[VersionKey, set[int]] = defaultdict(set)
        for q in pending:
            i = q.key[4]
            window, past = segments.reach(found[q.version], i) if i in found[q.version] else ([], i)
            if past is None:
                out[q.key] = window, documents[q.version]
            elif past in asked[q.version]:
                log.warning("embedding drain: a live content version's segments are not whole")
                out[q.key] = None
            else:
                more[q.version] |= set(range(past, 2 * past - i + 1))
        pending = [q for q in pending if q.key not in out]
        if not pending:
            break
        for v, chunks in more.items():
            asked[v] |= chunks
        read = await store.segments(client, more)
        rows = {v: got for v, got in read.items() if got[0]["state"] == "live"}
        out |= {q.key: None for q in pending if q.version not in rows}
        pending = [q for q in pending if q.key not in out]
    return out


def _opened(
    rows: Sequence[Mapping[str, Any]], document: DocumentKey, v: VersionKey
) -> dict[int, Segment]:
    held = [r for r in rows if int(r["chunk_count"])]
    return {s.chunk: s for s in segments.opened(held, document, *v)}


ContentEmbedder = PrefixEmbedder | CompatibleEmbedder


def _embedders(models: Iterable[str]) -> dict[str, ContentEmbedder]:
    """The embedder of each of `models` this process can embed with; the others join
    `_cannot`, which its reads leave out."""
    out: dict[str, ContentEmbedder] = {}
    for model in sorted(set(models) - _cannot):
        try:
            out[model] = content_embedder(model)
        except ProviderUnavailableError:
            log.warning(
                "embedding drain: this process cannot embed with %r; its chunks wait", model
            )
            _cannot.add(model)
    return out


def _base(embedder: ContentEmbedder) -> Embedder:
    """What a provider call of `embedder` is sent through: the served embedder for a
    prefix, which every prefix model shares."""
    return embedder.base if isinstance(embedder, PrefixEmbedder) else embedder


async def _send(
    batch: _Batch,
    work: Sequence[_Chunk],
    embedders: Mapping[str, ContentEmbedder],
    result: Result,
    *,
    until: float | None = None,
) -> tuple[dict[Entry, list[tuple[Queued, Embedded]]], BaseException | None]:
    """Step 2: embed `work`, each customer's chunks (`customer.groups`: a call names one
    org) sent once to each provider call their models need, under that customer. Each call's
    tokens are metered by namespace and provider model and charged to its org as it returns.
    A call the customer's switch or the gateway holds leaves its chunks queued, every model
    of them, so a chunk's vectors still land together; an input refused as too long is taken
    off the drain's reads, its count kept (`_refuse`). The vectors by namespace, and the
    error of a call that failed otherwise, which ends the sending: a TimeoutError for a call
    still running at `until` (monotonic), which is cut."""
    got: dict[tuple[str, ChunkKey], list[float]] = {}
    refused: set[tuple[str, ChunkKey]] = set()
    held: set[ChunkKey] = set()
    down: BaseException | None = None
    who = [Attribution(c.queued.org, c.queued.namespace) for c in work]
    for attribution, positions in (await customer.groups(who)).items():
        for name, (base, chunks) in _calls([work[i] for i in positions], embedders).items():
            cut = None if until is None else max(0.0, until - time.monotonic())
            try:
                with customer.attributed(attribution):
                    async with asyncio.timeout(cut):
                        vectors = await _vectors(base, [c.text for c in chunks])
            except customer.GROUP_HOLDS as e:
                pass_context.note_failure(e, "content embedder customer")
                held |= {c.queued.key for c in chunks}
                batch.waiting = True
                continue
            except Exception as e:  # noqa: BLE001 — what was sent before it still lands
                down = e
                break
            sent = []
            for c, vector in zip(chunks, vectors, strict=True):
                if vector is None:
                    refused.add((name, c.queued.key))
                else:
                    got[name, c.queued.key] = vector
                    sent.append(c)
            await _meter_call(batch, store.tokens_metric(name), base, sent, result)
        if down is not None:
            break
    out, too_long = await asyncio.get_running_loop().run_in_executor(
        _VECTORS, _landing, work, embedders, got, refused, held
    )
    batch.sent = Counter(key[0] for key in {key for _, key in got})
    result.refused += len({key for _, key in refused})
    for entry, rows in too_long.items():
        log.warning("embedding drain: the embedder refused chunks as too long; they stay lexical")
        await _refuse(batch, entry, rows)
    return out, down


def _landing(
    work: Sequence[_Chunk],
    embedders: Mapping[str, ContentEmbedder],
    got: Mapping[tuple[str, ChunkKey], list[float]],
    refused: Collection[tuple[str, ChunkKey]],
    held: Collection[ChunkKey],
) -> tuple[dict[Entry, list[tuple[Queued, Embedded]]], dict[Entry, list[tuple[Queued, str]]]]:
    """By namespace, the vectors of record of `work`'s chunks not `held`, each its provider
    vector in `got` cut to its model's prefix when it names one and coded as int8, and the
    chunks `refused` as too long, each with its model. Run on the vectors thread
    (`_VECTORS`): a full batch under both models of a switch is about 0.4 s of Python, which
    on the event loop would hold every other task of the process, its lease renewals
    included."""
    out: dict[Entry, list[tuple[Queued, Embedded]]] = defaultdict(list)
    too_long: dict[Entry, list[tuple[Queued, str]]] = defaultdict(list)
    for c in work:
        if c.queued.key in held:
            continue
        for m in c.models:
            embedder = embedders[m]
            name = _base(embedder).model_name
            if (name, c.queued.key) in refused:
                too_long[c.entry].append((c.queued, m))
            elif (vector := got.get((name, c.queued.key))) is not None:
                if isinstance(embedder, PrefixEmbedder):
                    vector = embedder.project(vector)
                out[c.entry].append((c.queued, _embedded(c, m, vector)))
    return out, too_long


async def _refuse(batch: _Batch, entry: Entry, rows: Sequence[tuple[Queued, str]]) -> None:
    """Take the queue rows of chunks refused as too long, each a chunk and one of its
    models, off the drain's reads, their counts kept. A row under the serving model is
    deleted; one under the model a switch moves to is parked (`embed_queue.park`), so the
    switch counts its chunk as done in the new space and does not queue it again."""
    serving = serving_model(entry)
    await _settle(batch, entry, [r for r in rows if r[1] == serving], [])
    parked = _queue_rows([r for r in rows if r[1] != serving])
    await store.park(batch.client, entry.org_id, entry.ns_id, parked)


async def _vectors(base: Embedder, texts: list[str]) -> list[list[float] | None]:
    """`texts` embedded in one call, None for an input the embedder refuses as too long
    (`length_refusal`): on such an answer to the call, each input is sent alone to find
    it."""
    try:
        return list(await base.embed_many(texts))
    except Exception as e:  # re-raised unless it is a length answer
        if not length_refusal(e):
            raise
    out: list[list[float] | None] = []
    for text in texts:
        try:
            [vector] = await base.embed_many([text])
        except Exception as e:  # re-raised unless it is a length answer
            if not length_refusal(e):
                raise
            out.append(None)
        else:
            out.append(vector)
    return out


async def _meter_call(
    batch: _Batch, metric: str, base: Embedder, sent: Sequence[_Chunk], result: Result
) -> None:
    """Meter the tokens of one provider call's inputs `sent` by namespace, and charge them
    to their org's daily budget."""
    tokens: Counter[Entry] = Counter()
    for c in sent:
        tokens[c.entry] += base.count_tokens(c.text)
    await store.meter(
        batch.client,
        [
            content_metering.row(e.org_id, e.ns_id, e.org, e.namespace, metric, n)
            for e, n in tokens.items()
        ],
    )
    for e, n in tokens.items():
        batch.tokens[e.org_id] += n
        _charge(e.org, n)
        result.tokens += n


def _calls(
    work: Sequence[_Chunk], embedders: Mapping[str, ContentEmbedder]
) -> dict[str, tuple[Embedder, list[_Chunk]]]:
    """Each provider call `work` needs, by the model it is sent as, with what it is sent
    through and the chunks it takes: each chunk once, however many prefixes it is cut to."""
    calls: dict[str, tuple[Embedder, list[_Chunk]]] = {}
    for c in work:
        for m in c.models:
            base = _base(embedders[m])
            chunks = calls.setdefault(base.model_name, (base, []))[1]
            if not chunks or chunks[-1] is not c:
                chunks.append(c)
    return calls


def _embedded(c: _Chunk, model: str, vector: Sequence[float]) -> Embedded:
    _, _, doc_key, content_version, chunk = c.queued.key
    segment = c.window[0]
    int8 = int8_of(vector)
    return Embedded(
        doc_key,
        content_version,
        chunk,
        model,
        tuple(int(v) for v in int8.values),
        int8.scale,
        content_seal.input_digest(c.document, c.text),
        hidden=bool(segment.hidden),
        hidden_passage=segment.hidden_passage,
    )


async def _land(
    batch: _Batch, entry: Entry, landing: list[tuple[Queued, Embedded]], result: Result
) -> None:
    """Step 3: return one namespace's vectors to its writers in one call, then settle their
    queue rows at once, taking back the count of each vector the writer dropped (a landed
    one's is the writer's). A writer that fails leaves the rows queued for a later pass."""
    if not landing:
        return
    try:
        landed = await content_writer.submit_vectors(entry, [v for _, v in landing])
    except Exception as e:  # noqa: BLE001 — one namespace's writer must not hold back the others
        pass_context.note_failure(e, "content writer")
        batch.waiting = True
        return
    dropped = [(q, v.model) for (q, v), ok in zip(landing, landed, strict=True) if not ok]
    result.landed += len(landing) - len(dropped)
    result.dropped += len(dropped)
    await _settle(batch, entry, [(q, v.model) for q, v in landing], dropped)


async def _settle(
    batch: _Batch,
    entry: Entry,
    rows: Sequence[tuple[Queued, str]],
    uncount: Sequence[tuple[Queued, str]],
) -> None:
    """Delete `rows`, each a chunk and one of its models, from the namespace's queue, then
    meter how many of the queue rows that settled were its org's backlog (`_backlog_rows`),
    in the current minute, and take one off the namespace's count of chunks without a vector
    under the model of each of `uncount`. The delete goes first: a count taken off for rows
    a failed delete left queued would be taken off again when they are."""
    deleted = _queue_rows(rows)
    backlog = await _backlog_rows(batch, entry, deleted)
    await store.settle(batch.client, entry.org_id, entry.ns_id, deleted)
    names = (entry.org_id, entry.ns_id, entry.org, entry.namespace)
    metered = [content_metering.count_row(*names, unembedded_metric(m), -1) for _, m in uncount]
    if backlog:
        minute = content_metering.this_minute()
        metered.append(content_metering.row(*names, store.SETTLED_METRIC, backlog, hour=minute))
    await store.meter(batch.client, metered)


async def _backlog_rows(batch: _Batch, entry: Entry, rows: Sequence[QueueRow]) -> int:
    """How many of the namespace's queue rows `rows` are its org's backlog, which a sync
    turn's backpressure reads (`content_backpressure.backlog_models`): those under its
    serving model, or, while this process cannot embed that model, those under the model it
    switches to that have a row under the serving model at their queued time, read before
    `rows` are deleted. A switch's backfill under its new model alone is none of them."""
    found = backlog_models(entry.models, entry.retired, settings.content_model_refusal)
    if found is None:
        return 0
    mine = [r for r in rows if r[-1] == found.model]
    if found.beside is not None and mine:
        return await store.count_beside(batch.client, entry.org_id, entry.ns_id, mine, found.beside)
    return len(mine)


def _queue_rows(rows: Iterable[tuple[Queued, str]]) -> list[QueueRow]:
    """The queue rows of `rows`, each a chunk and one of its models, by their key after the
    namespace (`QueueRow`)."""
    return [(at, *q.key[2:], m) for q, m in rows for at, model in q.rows if model == m]
