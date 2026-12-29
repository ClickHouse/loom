"""The embedding drain under the Postgres authority
(docs/architecture/content-shards.md#the-embedding-drain): it sends each content shard's
queued chunks to the content embedder and returns their vectors to their namespaces'
writers.

A pass gives the cell's shards turns, each an even share of the time the pass has left,
from a shard this process's holder name picks, so the workers pods spread over them. A
turn holds the shard's drain lease (`content-drain:<shard>`) and runs batches until its
time is spent or the queue is empty; a shard another process drains is passed over.

A turn reads the shard's queue: the next orgs with queued chunks (`embed_queue.queued_orgs`),
leaving out the orgs the cell takes no work from, the orgs past their daily token budget and
the models this process cannot embed with, then each one's newest chunks
(`embed_queue.queued`). Each batch picks up to `content_embed_drain_batch_chunks` of them by
deficit round-robin (`embed_drain.Fair`) and:

1. reads its versions' segments beside each one's newest head, in one statement: a version
   whose head is no longer `live` is opened for nothing, and its queue rows are deleted;
2. unwraps the live versions' document keys from one key statement for the whole batch;
3. rebuilds each chunk's embedding input from its version's segments
   (`segments.stored_input`) and sends it once to each embedder its models need: the
   served embedder once for every prefix model, each cut from that one vector, and the
   endpoint once for its model;
4. returns each namespace's vectors in one `content_writer.submit_vectors` call, so a
   chunk's vectors under both models of a switch land in one insert;
5. inserts its `metering` rows: the tokens it sent per namespace and provider model, and
   -1 on a model's count of chunks without a vector for each chunk whose vector the writer
   dropped or whose version ended (the writer counts a landed vector's);
6. deletes the queue rows it settled: landed, dropped, ended, or under a model the
   namespace no longer embeds with, as its directory row reads again from Postgres.

An embedder that fails ends the pass with every row still queued: the queue grows while it
is down and drains once it answers. A writer that fails leaves its namespace's rows for a
later batch. A model this process cannot embed with (`settings.content_model_refusal`) is
left out of its reads, so its chunks wait for a process that can, or for the switch that
retires the model, and hold no other chunk back. ClickHouse-only and Lite have no content
shard and run no drain.
"""

from __future__ import annotations

import logging
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from server.core import content_directory, embed_controls, leases, org_registry, pg
from server.core.content_directory import Entry
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    ProviderUnavailableError,
)
from server.core.ttl_cache import TtlCache
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.content import content_embedder
from server.embedding.prefix import PrefixEmbedder
from server.knowledge.app import content_writer
from server.knowledge.app.model_switch import queued_models
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.content_batch import Embedded
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.domain.content_vectors import int8_of
from server.knowledge.domain.embed_drain import Fair
from server.knowledge.domain.segments import Segment
from server.knowledge.store import embed_queue as store
from server.knowledge.store import source_keys
from server.knowledge.store.content_vectors import unembedded_metric
from server.knowledge.store.embed_queue import Queued, RowKey, VersionKey
from server.llm import customer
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
    # Tokens sent to the embedder.
    tokens: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "batches": self.batches,
            "embedded": self.embedded,
            "landed": self.landed,
            "dropped": self.dropped,
            "ended": self.ended,
            "tokens": self.tokens,
        }


class EmbedderDown(Exception):
    """The embedder failed a batch's call: the pass ends, every row still queued."""


@dataclass
class _Pace:
    """The longest batch of the pass so far, in seconds. A new batch or turn starts only
    when twice that is left."""

    longest: float = 0.0

    def room(self, left: float) -> bool:
        return left > 2 * self.longest


@dataclass
class _Read:
    """A turn's read of its shard's queue: each org's chunks not picked yet, newest first,
    and the orgs whose every queued chunk the read holds."""

    by_org: dict[int, list[Queued]] = field(default_factory=dict)
    whole: set[int] = field(default_factory=set)

    def left(self) -> bool:
        return any(self.by_org.values())

    def take(self, picked: Iterable[Queued]) -> None:
        for org_id, n in Counter(q.org_id for q in picked).items():
            del self.by_org[org_id][:n]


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
        org_id, shards = await content_directory.org_shards(org)
        read = 0
        if org_id is not None:
            for shard in shards:
                read += await store.spent(await content_directory.writer_client(shard), org_id, day)
        found = _Spend(read)
        _spend.put((org, day), found)
    return found


async def _over_budget(orgs: Iterable[str]) -> set[str]:
    """The orgs of `orgs` whose daily token budget is spent: their chunks wait for the next
    UTC day."""
    day = _today()
    over = set()
    for org in orgs:
        budget = embed_controls.of(org).daily_tokens
        if budget is not None:
            spend = await _spent(org, day)
            if spend.read + spend.sent >= budget:
                over.add(org)
    return over


def _sent(org: str, tokens: int) -> None:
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
    """One pass over `shards`, every registered content shard by default, each turn an even
    share of the time the pass has left. A shard whose turn failed sits out the rest of the
    pass; an embedder that failed ends it."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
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


async def _turn(
    shard: int, until: float, refused: Collection[str], pace: _Pace, result: Result
) -> bool:
    """Drain the shard in batches until its queue is empty or `until` (monotonic) leaves no
    room for another batch, or a read's chunks all wait. True when it left chunks queued."""
    client = await content_directory.writer_client(shard)
    fair = _fair.setdefault(shard, Fair())
    read, moved = _Read(), True
    while True:
        pass_context.check_stop()
        if not read.left():
            # A read none of whose chunks moved is read again by the next pass.
            if not moved:
                return True
            read, moved = await _read(client, fair, refused), False
            if not read.left():
                return False
        started = time.monotonic()
        moved |= await _batch(client, fair, read, refused, result)
        pace.longest = max(pace.longest, time.monotonic() - started)
        if not pace.room(until - time.monotonic()):
            return True


async def _read(client: Any, fair: Fair, refused: Collection[str]) -> _Read:
    """The shard's queued chunks the turn takes next, by org, newest first: of as many orgs
    as `content_embed_drain_read_chunks` holds a batch of, from the org after the one its
    round-robin served last, an even share of the read each, at least a batch."""
    per_org = settings.content_embed_drain_batch_chunks
    total = settings.content_embed_drain_read_chunks
    over = await _over_budget(embed_controls.budgeted())
    orgs = await store.queued_orgs(
        client,
        refused=[*refused, *over],
        skip_models=_cannot,
        after=fair.last,
        limit=max(1, total // per_org),
    )
    read = _Read()
    share = max(per_org, total // max(1, len(orgs)))
    for org_id in orgs:
        found = await store.queued(client, org_id, skip_models=_cannot, limit=share)
        if found:
            read.by_org[org_id] = found
        if len(found) < share:
            read.whole.add(org_id)
    return read


# -- a batch ------------------------------------------------------------------------------


@dataclass
class _Batch:
    """What one batch settles, meters and counts: its queue rows settled, its `metering`
    rows, its chunks picked and the tokens sent by org, and the chunks sent."""

    settled: list[RowKey] = field(default_factory=list)
    metering: list[dict[str, Any]] = field(default_factory=list)
    picked: Counter[int] = field(default_factory=Counter)
    tokens: Counter[int] = field(default_factory=Counter)
    sent: int = 0

    def uncount(self, q: Queued, models: Iterable[str]) -> None:
        """-1 on the namespace's count of chunks without a vector under each of `models`."""
        org_id, ns_id = q.key[:2]
        for model in models:
            self.metering.append(
                store.metering_row(org_id, ns_id, q.org, q.namespace, unembedded_metric(model), -1)
            )

    def settle(self, q: Queued, models: Iterable[str]) -> None:
        self.settled += [(*q.key, m) for m in models]


async def _batch(
    client: Any, fair: Fair, read: _Read, refused: Collection[str], result: Result
) -> bool:
    """Pick the next batch of `read` and send it (the module's steps 1 to 6). Whether it
    settled a queue row: one whose every chunk waits (its writer's batch still landing, its
    namespace being restored, its org's calls held, its writer failing) settled none."""
    quantum = settings.content_embed_drain_quantum_tokens
    orgs = {org_id: qs[0].org for org_id, qs in read.by_org.items() if qs}
    for org in await _over_budget(orgs.values()):
        read.by_org.update({org_id: [] for org_id, name in orgs.items() if name == org})
    weights = {org_id: embed_controls.of(org).weight for org_id, org in orgs.items()}
    estimate = fair.estimate(quantum)
    picked = fair.pick(
        read.by_org,
        weights,
        quantum=quantum,
        estimate=estimate,
        limit=settings.content_embed_drain_batch_chunks,
        whole=read.whole.__contains__,
    )
    read.take(picked)
    batch = _Batch(picked=Counter(q.org_id for q in picked))
    picked = [q for q in picked if org_registry.takes_work(q.org, refused)]
    entries = await _entries(picked)
    # A model a cached row does not name may be one a switch just started: the rows of
    # those orgs are read again before any chunk is deleted as no longer embedded.
    stale = {q.org for q in picked if _unnamed(q, entries)}
    if stale:
        entries = {k: e for k, e in entries.items() if k[0] not in stale}
        entries |= await _entries([q for q in picked if q.org in stale], fresh=True)
    picked = [q for q in picked if (q.org, q.namespace) in entries]
    opened = await _open(client, {q.version for q in picked}, entries)
    embeds = {name: _embeds(e) for name, e in entries.items()}
    embedders = _embedders(m for q in picked for m in q.models if m in embeds[q.org, q.namespace])
    work: list[_Chunk] = []
    for q in picked:
        entry = entries[q.org, q.namespace]
        # A model the namespace no longer embeds with: its vector would be dropped.
        batch.settle(q, [m for m in q.models if m not in embeds[q.org, q.namespace]])
        named = [m for m in q.models if m in embeds[q.org, q.namespace]]
        if q.version not in opened:
            continue
        version = opened[q.version]
        if version is None:
            batch.settle(q, named)
            batch.uncount(q, named)
            result.ended += 1
        elif models := [m for m in named if m in embedders]:
            work.append(_Chunk(q, entry, version, models))
    vectors = await _embed(work, embedders, batch)
    by_key = {c.queued.key: c.queued for c in work}
    for entry, sent in vectors.items():
        await _submit(entry, sent, by_key, batch, result)
    fair.charge(batch.picked, batch.tokens, estimate)
    fair.count(batch.sent, sum(batch.tokens.values()))
    for org_id, tokens in batch.tokens.items():
        _sent(orgs[org_id], tokens)
    await store.meter(client, batch.metering)
    await store.settle(client, batch.settled)
    result.batches += 1
    result.embedded += batch.sent
    result.tokens += sum(batch.tokens.values())
    return bool(batch.settled)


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
    """Whether `q` is queued under a model its namespace's row does not embed with."""
    entry = entries.get((q.org, q.namespace))
    return entry is not None and not set(q.models) <= set(_embeds(entry))


@dataclass(frozen=True)
class _Version:
    """A live version opened: its segments in chunk order, and its document key."""

    segments: list[Segment]
    document: DocumentKey


async def _open(
    client: Any, versions: Collection[VersionKey], entries: Mapping[tuple[str, str], Entry]
) -> dict[VersionKey, _Version | None]:
    """Each live version opened, and None for one that ended (its head is no longer `live`,
    or its source key was erased): one shard statement, one key statement. A version the
    shard holds no head of yet, whose writer's batch is still landing, is left out, its
    chunks left queued. A live version whose segments are not whole is ended: its chunks
    stay lexical."""
    if not versions:
        return {}
    rows = await store.versions(client, versions)
    names = {(e.org_id, e.ns_id): (e.org, e.namespace) for e in entries.values()}
    out: dict[VersionKey, _Version | None] = {}
    live: dict[VersionKey, list[dict[str, Any]]] = {}
    for key, found in rows.items():
        if found[0]["state"] == "live":
            live[key] = found
        else:
            out[key] = None
    refs = {(*names[k[:2]], r[0]["source_id"], int(r[0]["key_no"])) for k, r in live.items()}
    async with pg.connection() as conn:
        keys = await source_keys.read_org_keys(conn, refs)
    for key, found in live.items():
        head = found[0]
        source = keys.get((*names[key[:2]], head["source_id"], int(head["key_no"])))
        if source is None:
            out[key] = None
            continue
        wrap_key, _ = content_seal.subkeys(source)
        document = content_seal.unwrap(wrap_key, bytes.fromhex(head["wrapped_key"]))
        opened = segments.opened(found, document, *key)
        if not segments.whole(opened, len(found)):
            log.warning("embedding drain: a live content version's segments are not whole")
            out[key] = None
            continue
        out[key] = _Version(opened, document)
    return out


@dataclass
class _Chunk:
    """A picked chunk to embed: its queue row, its namespace's row, its version opened and
    the models it is embedded under, and its embedding input as its write embedded it."""

    queued: Queued
    entry: Entry
    version: _Version
    models: list[str]
    text: str = ""

    def __post_init__(self) -> None:
        self.text = segments.stored_input(self.version.segments, self.queued.key[4])


Embedder = PrefixEmbedder | CompatibleEmbedder


def _embedders(models: Iterable[str]) -> dict[str, Embedder]:
    """The embedder of each of `models` this process can embed with; the others join
    `_cannot`, which its reads leave out."""
    out: dict[str, Embedder] = {}
    for model in sorted(set(models) - _cannot):
        try:
            out[model] = content_embedder(model)
        except ProviderUnavailableError:
            log.warning(
                "embedding drain: this process cannot embed with %r; its chunks wait", model
            )
            _cannot.add(model)
    return out


def _base(embedder: Embedder) -> Any:
    """What a provider call of `embedder` is sent through: the served embedder for a
    prefix, which every prefix model shares."""
    return embedder.base if isinstance(embedder, PrefixEmbedder) else embedder


async def _embed(
    work: Sequence[_Chunk], embedders: Mapping[str, Embedder], batch: _Batch
) -> dict[Entry, list[Embedded]]:
    """Embed `work` and answer its vectors by namespace. Each customer's chunks
    (`customer.groups`: a call names one org) are sent once to each provider call their
    models need, under that customer. A call the customer's switch or the gateway holds
    leaves its chunks queued, every model of them, so a chunk's vectors still land
    together; any other failure is EmbedderDown. The tokens sent are counted by org and
    metered by namespace and provider model."""
    got: dict[tuple[str, int], list[float]] = {}
    held: set[int] = set()
    tokens: Counter[tuple[int, int, str, str, str]] = Counter()
    who = [Attribution(c.queued.org, c.queued.namespace) for c in work]
    for attribution, positions in (await customer.groups(who)).items():
        for name, (base, chunks) in _calls([work[i] for i in positions], embedders).items():
            try:
                with customer.attributed(attribution):
                    vectors = await base.embed_many([c.text for c in chunks])
            except customer.GROUP_HOLDS as e:
                pass_context.note_failure(e, "content embedder customer")
                held.update(id(c) for c in chunks)
                continue
            except Exception as e:
                raise EmbedderDown(name) from e
            for c, vector in zip(chunks, vectors, strict=True):
                got[name, id(c)] = vector
                n = base.count_tokens(c.text)
                org_id, ns_id = c.queued.key[:2]
                batch.tokens[org_id] += n
                tokens[org_id, ns_id, c.queued.org, c.queued.namespace, name] += n
    for (org_id, ns_id, org, namespace, name), n in sorted(tokens.items()):
        batch.metering.append(
            store.metering_row(org_id, ns_id, org, namespace, store.tokens_metric(name), n)
        )
    out: dict[Entry, list[Embedded]] = defaultdict(list)
    for c in work:
        if id(c) in held:
            continue
        batch.sent += 1
        for m in c.models:
            embedder = embedders[m]
            vector = got[_base(embedder).model_name, id(c)]
            if isinstance(embedder, PrefixEmbedder):
                vector = embedder.project(vector)
            out[c.entry].append(_embedded(c, m, vector))
    return out


def _calls(
    work: Sequence[_Chunk], embedders: Mapping[str, Embedder]
) -> dict[str, tuple[Any, list[_Chunk]]]:
    """Each provider call `work` needs, by the model it is sent as, with what it is sent
    through and the chunks it takes: each chunk once, however many prefixes it is cut to."""
    calls: dict[str, tuple[Any, list[_Chunk]]] = {}
    for c in work:
        for m in c.models:
            base = _base(embedders[m])
            chunks = calls.setdefault(base.model_name, (base, []))[1]
            if not chunks or chunks[-1] is not c:
                chunks.append(c)
    return calls


def _embedded(c: _Chunk, model: str, vector: Sequence[float]) -> Embedded:
    _, _, doc_key, content_version, chunk = c.queued.key
    segment = c.version.segments[chunk]
    int8 = int8_of(vector)
    return Embedded(
        doc_key,
        content_version,
        chunk,
        model,
        tuple(int(v) for v in int8.values),
        int8.scale,
        content_seal.input_digest(c.version.document, c.text),
        hidden=bool(segment.hidden),
        hidden_passage=segment.hidden_passage,
    )


async def _submit(
    entry: Entry,
    vectors: list[Embedded],
    by_key: Mapping[tuple[int, int, bytes, int, int], Queued],
    batch: _Batch,
    result: Result,
) -> None:
    """Return `vectors` to `entry`'s writers in one call and settle each one's queue row: a
    landed vector's count is the writer's, a dropped one's is taken back here. A writer
    that fails leaves the rows queued for a later batch."""
    try:
        landed = await content_writer.submit_vectors(entry, vectors)
    except (BackendUnavailableError, ErasureRunningError) as e:
        pass_context.note_failure(e, "content writer")
        return
    for v, ok in zip(vectors, landed, strict=True):
        q = by_key[entry.org_id, entry.ns_id, v.doc_key, v.content_version, v.chunk]
        batch.settle(q, [v.model])
        if ok:
            result.landed += 1
        else:
            result.dropped += 1
            batch.uncount(q, [v.model])
