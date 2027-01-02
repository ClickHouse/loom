"""The embedding drain (server/knowledge/app/embed_drain.py, server/knowledge/domain/
embed_drain.py, docs/architecture/content-shards.md#the-embedding-drain), over a fake shard
store, directory, key table, embedder and writer: deficit round-robin gives each org its
weight's share of the tokens within a quantum, however small its weight and however few of
its chunks a read holds; a turn takes each org's newest chunks first, each read starting
below its last pick, picks an org that queues chunks while another's backlog drains in the
next batch, and unwraps a batch's keys in one statement; a batch reads only the segments its
chunks' windows reach; a version that ended after it was queued is neither opened nor sent,
and a live one whose source key is gone opens through a document hold's row or ends;
each chunk is sent once and lands under every model in one call, and its namespace's rows
are settled before the next namespace's call; each call's tokens are metered as it returns;
an input refused as too long is that chunk's alone; a dropped vector takes its count back; a
chunk queued under a model or an id its cached row does not name is decided on a fresh read,
and one of an id a namespace erasure retired is deleted unsent; the settled rows metered are
the org's backlog, the writer's rows under the serving model or, while this process cannot
embed that model, under the model a switch moves to; a model this process cannot embed with,
a writer's batch still landing, an org whose model calls are held and an org past its daily
budget or whose spend cannot be read hold no other chunk back; an org's spend is read again
once `content_embed_budget_read_seconds` passed; an embedder that fails leaves every unsent
row queued; a pass leaves out a shard a restore replaced and holds each other shard's lease
with `content_embed_drain_lease_ttl_seconds` to live; a batch's vectors are cut and coded
off the event loop, each as `project` cuts it.
tests/integration/test_embed_drain_pg.py runs the statements on a shard and Postgres."""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import math
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping, Sequence
from datetime import datetime, tzinfo
from typing import Any

import pytest

from server.core import content_directory, embed_controls, leases, org_registry, pg, ttl_cache
from server.core.content_directory import Entry, Resolution
from server.core.errors import ProviderUnavailableError
from server.core.vectors.prefix import CONTENT_DIMS, project
from server.embedding import EmbedderInputTooLarge
from server.embedding import prefix as prefix_embedder
from server.embedding.prefix import PrefixEmbedder
from server.knowledge.app import content_writer, embed_drain
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_batch import Embedded
from server.knowledge.domain.embed_drain import Fair
from server.knowledge.store import content_metering, shard_holds, source_keys
from server.knowledge.store import embed_queue as store
from server.knowledge.store.content_vectors import unembedded_metric
from server.knowledge.store.embed_queue import Cursor, QueueRow, VersionKey
from server.llm import customer
from server.settings import settings
from server.workers import pass_context
from tests.unit.clock_fake import ManualClock
from tests.unit.loop_lag import worst_lag

SERVING = "prefix:4:m"
NEW = "prefix:2:m"
CANNOT = "prefix:4:other"
# The content endpoint's model, which `_Endpoint` embeds.
ENDPOINT = "endpoint-model"
ACME, GLOBEX, INITECH = ("acme", 7), ("globex", 8), ("initech", 9)
# The fake queue's key: (org_id, queued at in milliseconds, ns_id, doc_key, content_version,
# chunk, model): a store `QueueRow` with its org and namespace added.
FakeQueueKey = tuple[int, int, int, bytes, int, int, str]


# -- the round-robin ----------------------------------------------------------------------


def _run(weights: Mapping[int, float], cost: Mapping[int, int], batches: int) -> Counter[int]:
    """Tokens each org of `cost` (its tokens a chunk) takes over `batches` batches of 50,
    every org always holding more than a batch."""
    fair, quantum, taken = Fair(), 1000, Counter[int]()
    for _ in range(batches):
        queued = {org: [org] * 100 for org in cost}
        picked = fair.pick(queued, weights, quantum=quantum, limit=50, whole=())
        tokens = Counter[int]()
        for org in picked:
            tokens[org] += cost[org]
        fair.settle(Counter(picked), Counter(picked), tokens, quantum)
        taken.update(tokens)
    return taken


def test_each_org_takes_its_weights_share_of_the_tokens_within_a_quantum() -> None:
    """Chunks of ten times the tokens take ten times fewer turns: the shares are of tokens,
    to within a quantum and what a batch's estimate missed by (50 chunks of 100 tokens at
    most), however many batches run."""
    bound = 1000 + 50 * 100
    for cost in ({1: 100, 2: 10}, {1: 10, 2: 100}):
        even = _run({1: 1.0, 2: 1.0}, cost, 400)
        assert abs(even[1] - even[2]) <= bound
        assert even[1] + even[2] > 300_000
    weighted = _run({1: 2.0, 2: 1.0}, {1: 10, 2: 10}, 400)
    assert abs(weighted[1] - 2 * weighted[2]) <= bound


def test_a_chunk_is_estimated_at_its_orgs_own_mean_once_the_org_was_counted() -> None:
    fair = Fair()
    assert fair.estimate(1, 8192) == 8192
    fair.settle({1: 2, 2: 1}, {1: 2, 2: 1}, {1: 20, 2: 1000}, 8192)
    assert (fair.estimate(1, 8192), fair.estimate(2, 8192)) == (10, 1000)
    # An org not counted yet: every org's mean.
    assert fair.estimate(3, 8192) == 1020 / 3


def test_an_estimate_that_overcharged_gives_back_at_most_a_quantum_and_a_chunk() -> None:
    """The first batch charges every chunk a whole quantum: an org of 100-token chunks
    takes one a round. What its count gives back is held to a quantum and a chunk, so the
    next batches take turns of about 82 chunks each, not every chunk of one org first."""
    fair, quantum = Fair(), 8192
    queued = {1: [1] * 10_000, 2: [2] * 10_000}
    first = fair.pick(queued, {}, quantum=quantum, limit=100, whole=())
    assert Counter(first) == {1: 50, 2: 50}
    fair.settle(Counter(first), Counter(first), {1: 5000, 2: 5000}, quantum)
    runs = [
        len(list(g))
        for _, g in itertools.groupby(fair.pick(queued, {}, quantum=quantum, limit=1000, whole=()))
    ]
    assert max(runs) <= (quantum + 100) // 100
    # Under a weight of 2 the first batch takes two of 1's chunks a round.
    fair = Fair()
    first = fair.pick(queued, {1: 2.0}, quantum=quantum, limit=999, whole=())
    assert Counter(first) == {1: 666, 2: 333}


def test_a_turn_starts_every_org_from_nothing_and_keeps_the_rotation_and_counts() -> None:
    fair = Fair(deficits={1: 5000.0}, last=1, resume=1)
    fair.settle({1: 1}, {1: 1}, {1: 7}, 10)
    fair.start()
    assert (fair.deficits, fair.resume, fair.last, fair.estimate(1, 10)) == ({}, None, 1, 7)


def test_a_pick_keeps_each_orgs_order_and_starts_after_the_org_it_served_last() -> None:
    fair = Fair()
    queued = {1: ["1a", "1b", "1c"], 2: ["2a", "2b"]}
    picked = fair.pick(queued, {}, quantum=10, limit=3, whole=())
    assert picked == ["1a", "2a", "1b"] and fair.last == 1
    rest = {1: ["1c"], 2: ["2b"]}
    assert fair.pick(rest, {}, quantum=10, limit=1, whole=()) == ["2b"]
    # An org whose every queued chunk was taken keeps no deficit.
    fair.pick({1: ["1c"]}, {}, quantum=100, limit=5, whole={1})
    assert 1 not in fair.deficits


def test_an_org_whose_read_runs_out_ends_the_pick_and_resumes_once_read_again() -> None:
    """An org with more queued than its caller read ends the pick when its read runs out, so
    its visit goes on over its next read rather than end at the read's size."""
    # Both orgs' chunks were counted at 10 tokens each.
    fair = Fair(tokens=Counter({1: 10, 2: 10}), chunks=Counter({1: 1, 2: 1}))
    queued = {1: ["1a"], 2: ["2a", "2b", "2c"]}
    assert fair.pick(queued, {}, quantum=30, limit=10, whole={2}) == ["1a"]
    assert fair.resume == 1
    more = {1: ["1b", "1c", "1d"], 2: ["2a", "2b", "2c"]}
    picked = fair.pick(more, {}, quantum=30, limit=10, whole={2})
    # 1 resumes with what its visit had left, then 2 takes its quantum's worth, every one it
    # has, and 1 runs out again in the next round.
    assert picked == ["1b", "1c", "2a", "2b", "2c", "1d"]
    assert fair.resume == 1 and 2 not in fair.deficits


def test_a_pick_under_tiny_weights_takes_its_share_in_as_many_steps() -> None:
    """The rounds in which no org reaches a chunk's estimate are added in one step: a weight
    a millionth of the default would otherwise take a million rounds a chunk."""
    fair = Fair()
    queued = {1: [1] * 100, 2: [2] * 100}
    picked = fair.pick(queued, {1: 2e-9, 2: 1e-9}, quantum=1000, limit=30, whole=())
    assert Counter(picked) == {1: 20, 2: 10}


# -- the drain, over fakes -----------------------------------------------------------------


class _Base:
    """The served embedder: a call per `embed_many`, a token a word; an input holding
    `too_long` is refused as too long."""

    model_name = "m"
    dim = 8
    max_input_tokens = None
    too_long = "enormous"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.down: str | None = None

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if self.down is not None and any(self.down in t for t in texts):
            raise ProviderUnavailableError("the embedder did not answer", model="m")
        if any(self.too_long in t for t in texts):
            raise EmbedderInputTooLarge("an input is past the model's limit")
        self.calls.append(list(texts))
        return [[float(len(t)), 1.0, -1.0, 0.5, 2.0, 0.0, 1.0, 1.0] for t in texts]

    def count_tokens(self, text: str) -> int:
        return len(text.split())


class _Client:
    """A shard's client, which answers the drain's queue reads from the world's queue."""

    def __init__(self, world: _World) -> None:
        self.world = world

    async def query_all(self, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        assert "content:embed_queue_read" in sql
        return self.world.read(params)


class _World:
    """One shard's queue, heads and segments, the orgs' keys, and what the writer landed."""

    def __init__(self) -> None:
        self.queue: dict[FakeQueueKey, tuple[str, str]] = {}
        self.heads: dict[VersionKey, str] = {}
        self.sealed: dict[VersionKey, list[dict[str, Any]]] = {}
        self.metering: list[dict[str, Any]] = []
        self.keys: dict[tuple[str, str, uuid.UUID, int], cs.SourceKey] = {}
        self.texts: dict[VersionKey, list[str]] = {}
        self.documents: dict[VersionKey, cs.DocumentKey] = {}
        self.entries: dict[tuple[str, str], Entry] = {}
        # Rows this process cached before they changed, until it forgets their org.
        self.stale: dict[tuple[str, str], Entry] = {}
        self.forgotten: list[str] = []
        self.reads: list[dict[str, Any]] = []
        self.segment_reads: list[dict[VersionKey, set[int]]] = []
        self.key_reads: list[set[tuple[str, str, uuid.UUID, int]]] = []
        # The document keys the shard's `held_keys` rows keep, and each namespace's read of
        # them: the versions it asked for.
        self.held: dict[VersionKey, cs.DocumentKey] = {}
        self.held_reads: list[tuple[str, set[tuple[bytes, int]]]] = []
        self.submitted: list[tuple[str, list[Embedded]]] = []
        # The queue as each writer call found it.
        self.queued_at_submit: list[set[FakeQueueKey]] = []
        self.places: list[str] = []
        self.unplaced: set[str] = set()
        # Versions the writer finds ended when the vectors reach it.
        self.ended_at_landing: set[VersionKey] = set()
        self.clock = itertools.count(1)

    def place(self, org: tuple[str, int], namespace: str, ns_id: int, *models: str) -> None:
        self.entries[org[0], namespace] = Entry(
            org[0],
            namespace,
            org[1],
            ns_id,
            content_directory.one_entry(1, 1),
            "active",
            1,
            1,
            (),
            models,
            (),
        )

    def write(
        self,
        org: str,
        namespace: str,
        uri: str,
        texts: Sequence[str],
        *,
        models: Iterable[str] | None = None,
        head: str | None = "live",
        context: str | None = None,
        over: int = 0,
        queued: Iterable[int] | None = None,
    ) -> VersionKey:
        """A version of `texts`, a segment each, each window reaching `over` segments past
        its own, chunks `queued` (every one by default) queued under `models` (the
        namespace's) at one time."""
        entry = self.entries[org, namespace]
        version: VersionKey = (entry.org_id, entry.ns_id, cs.doc_address(uri), next(self.clock))
        source = cs.SourceKey(b"s" * 32)
        source_id = uuid.UUID(int=entry.ns_id)
        self.keys[org, namespace, source_id, 1] = source
        document = cs.new_document_key()
        wrap_key, _ = cs.subkeys(source)
        ends = list(itertools.accumulate(len(t) for t in texts))
        starts = [0, *ends[:-1]]
        windows = [
            sg.ChunkWindow(starts[i], ends[min(i + over, len(texts) - 1)])
            for i in range(len(texts))
        ]
        segments = sg.split("".join(texts), windows)
        context = f"ctx {uri}" if context is None else context
        rows = sg.seal(segments, document, *version, [context] * len(texts))
        wrapped = cs.wrap(wrap_key, document).hex()
        self.sealed[version] = [
            {**r, "source_id": source_id, "key_no": 1, "wrapped_key": wrapped} for r in rows
        ]
        self.texts[version] = [
            embedding_text(context, sg.window_text(segments, i)) for i in range(len(texts))
        ]
        self.documents[version] = document
        if head is not None:
            self.heads[version] = head
        at = 1_700_000_000_000 + 1000 * version[3]
        for chunk in range(len(texts)) if queued is None else queued:
            for model in models if models is not None else entry.models:
                self.queue[(entry.org_id, at, *version[1:], chunk, model)] = (org, namespace)
        return version

    def cursor(self, row: FakeQueueKey) -> Cursor:
        return (row[1], *row[2:])

    # store

    def read(self, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        """`_QUEUED` on the world's queue: the org's rows by key, newest first, between the
        cursors it names, a parked row (queued at 0) left out."""
        org_id = params["org_id"]
        rows = sorted(
            (
                r
                for r in self.queue
                if r[0] == org_id and r[1] > 0 and r[6] not in params["skip_models"]
            ),
            reverse=True,
        )
        cursor = ("at", "ns_id", "doc_key", "content_version", "chunk", "model")
        below = above = None
        if "at" in params:
            below = tuple(params[k] for k in cursor)
            rows = [r for r in rows if r[1:] < below]
        if "over_at" in params:
            above = tuple(params[f"over_{k}"] for k in cursor)
            rows = [r for r in rows if r[1:] > above]
        found = rows[: params["rows"]]
        self.reads.append(
            {
                "org": org_id,
                "below": below,
                "above": above,
                "skip_models": set(params["skip_models"]),
                "rows": params["rows"],
                "found": len(found),
            }
        )
        names = ("org_id", "at", "ns_id", "doc_key", "content_version", "chunk", "model")
        return [
            {**dict(zip(names, r, strict=True)), "org": o, "namespace": n}
            for r in found
            for o, n in [self.queue[r]]
        ]

    async def next_org(self, _client: Any, after: int) -> tuple[int, str] | None:
        org_id = min((r[0] for r in self.queue if r[0] > after and r[1] > 0), default=None)
        if org_id is None:
            return None
        return org_id, next(o for r, (o, _) in self.queue.items() if r[0] == org_id)

    async def segments(
        self, _client: Any, chunks: Mapping[VersionKey, Collection[int]]
    ) -> dict[VersionKey, list[dict[str, Any]]]:
        self.segment_reads.append({v: set(c) for v, c in chunks.items()})
        out = {}
        for v, wanted in chunks.items():
            if v not in self.heads:
                continue
            live = self.heads[v] == "live"
            head = {"state": self.heads[v], "wrapped_key": ""}
            rows = [
                {**r, **head, "enc": r["enc"] if live else b""}
                | ({"wrapped_key": r["wrapped_key"]} if live else {})
                for r in self.sealed[v]
                if r["chunk"] in wanted
            ]
            placeholder = {**self.sealed[v][0], **head, "chunk_count": 0, "enc": b""}
            out[v] = rows or [placeholder]
        return out

    async def settle(
        self,
        _client: Any,
        org_id: int,
        ns_id: int,
        rows: Sequence[QueueRow],
    ) -> None:
        for at, doc_key, content_version, chunk, model in rows:
            self.queue.pop((org_id, at, ns_id, doc_key, content_version, chunk, model), None)

    async def park(
        self,
        _client: Any,
        org_id: int,
        ns_id: int,
        rows: Sequence[QueueRow],
    ) -> None:
        for at, doc_key, content_version, chunk, model in rows:
            key = (org_id, at, ns_id, doc_key, content_version, chunk, model)
            self.queue[(org_id, 0, *key[2:])] = self.queue.pop(key)

    async def count_beside(
        self,
        _client: Any,
        org_id: int,
        ns_id: int,
        rows: Sequence[QueueRow],
        model: str,
    ) -> int:
        return len({r[:4] for r in rows if (org_id, r[0], ns_id, *r[1:4], model) in self.queue})

    def parked(self) -> list[FakeQueueKey]:
        return [r for r in self.queue if r[1] == 0]

    async def meter(self, _client: Any, rows: Sequence[dict[str, Any]]) -> None:
        self.metering += rows

    async def spent(self, _client: Any, org_id: int, ns_ids: Collection[int], _since: Any) -> int:
        return sum(
            r["value"]
            for r in self.metering
            if r["org_id"] == org_id
            and r["ns_id"] in ns_ids
            and r["metric"].startswith("embedding_tokens:")
        )

    # keys, directory, writer

    async def org_places(self, org: str) -> tuple[int | None, dict[int, list[int]]]:
        self.places.append(org)
        if org in self.unplaced:
            raise OSError("Postgres did not answer")
        ns_ids = [e.ns_id for (o, _), e in self.entries.items() if o == org]
        org_id = next((e.org_id for (o, _), e in self.entries.items() if o == org), None)
        return org_id, {1: ns_ids}

    async def read_org_keys(
        self, _conn: Any, refs: Iterable[tuple[str, str, uuid.UUID, int]]
    ) -> dict[tuple[str, str, uuid.UUID, int], cs.SourceKey]:
        wanted = set(refs)
        self.key_reads.append(wanted)
        return {r: self.keys[r] for r in wanted if r in self.keys}

    async def held_document_keys(
        self, entry: Entry, _client: Any, versions: Collection[tuple[bytes, int]]
    ) -> dict[tuple[bytes, int], cs.DocumentKey]:
        self.held_reads.append((entry.namespace, set(versions)))
        ids = (entry.org_id, entry.ns_id)
        return {v: self.held[(*ids, *v)] for v in versions if (*ids, *v) in self.held}

    async def resolve(self, org: str, names: Sequence[str]) -> Resolution:
        return Resolution(
            {
                n: self.stale.get((org, n), self.entries[org, n])
                for n in names
                if (org, n) in self.entries
            }
        )

    def forget(self, org: str) -> None:
        self.forgotten.append(org)
        self.stale = {k: e for k, e in self.stale.items() if k[0] != org}

    async def submit(self, entry: Entry, vectors: Sequence[Embedded]) -> list[bool]:
        self.submitted.append((entry.namespace, list(vectors)))
        self.queued_at_submit.append(set(self.queue))
        return [
            (entry.org_id, entry.ns_id, v.doc_key, v.content_version) not in self.ended_at_landing
            for v in vectors
        ]

    def counted(self, metric: str) -> int:
        return sum(r["value"] for r in self.metering if r["metric"] == metric)


@pytest.fixture
def base() -> _Base:
    return _Base()


@pytest.fixture
def failures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda _e, what="": noted.append(what))
    return noted


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, base: _Base) -> Iterator[_World]:
    w = _World()
    for name in ("next_org", "segments", "settle", "park", "meter", "spent", "count_beside"):
        monkeypatch.setattr(store, name, getattr(w, name))
    # The served model is `_Base`'s, so the settings refuse CANNOT alone, as `embedder`
    # does.
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "m")
    monkeypatch.setattr(settings, "embedding_dim", 8)
    monkeypatch.setattr(settings, "content_embedding_provider", "")
    monkeypatch.setattr(source_keys, "read_org_keys", w.read_org_keys)
    monkeypatch.setattr(shard_holds, "held_document_keys", w.held_document_keys)
    monkeypatch.setattr(content_directory, "resolve", w.resolve)
    monkeypatch.setattr(content_directory, "forget", w.forget)
    monkeypatch.setattr(content_directory, "org_places", w.org_places)
    monkeypatch.setattr(content_writer, "submit_vectors", w.submit)
    client = _Client(w)

    async def writer_client(_shard: int) -> _Client:
        return client

    async def refused() -> list[str]:
        return []

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        yield None

    @contextlib.asynccontextmanager
    async def lease(_name: str, *, ttl_s: float) -> AsyncIterator[object]:
        yield object()

    def embedder(model: str) -> PrefixEmbedder:
        if model == CANNOT:
            raise ProviderUnavailableError("this process cannot embed with it", model=model)
        return PrefixEmbedder(base=base, spec=model)  # type: ignore[arg-type]

    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(embed_drain, "content_embedder", embedder)
    embed_drain._fair.clear()
    embed_drain._cannot.clear()
    embed_drain._spend.clear()
    yield w
    for org in ("acme", "globex", "initech"):
        embed_controls.clear_controls(org)


class _At(datetime):
    """A clock that reads 10:17:42 UTC."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> _At:
        return cls(2026, 1, 2, 10, 17, 42, 123456, tzinfo=tz)


async def test_each_chunk_is_sent_once_and_lands_under_both_models_of_a_switch_in_one_call(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_metering, "datetime", _At)
    world.place(ACME, "team", 11, SERVING, NEW)
    version = world.write("acme", "team", "doc://a", ["one two three", "four five"])
    result = await embed_drain.drain([1])
    assert result.embedded == 2 and result.landed == 4 and result.tokens == 9
    # One call of the served embedder: each prefix is cut from the one vector.
    assert len(base.calls) == 1 and sorted(base.calls[0]) == sorted(world.texts[version])
    [(namespace, vectors)] = world.submitted
    assert namespace == "team"
    assert sorted((v.chunk, v.model) for v in vectors) == [
        (0, NEW),
        (0, SERVING),
        (1, NEW),
        (1, SERVING),
    ]
    for v in vectors:
        text = world.texts[version][v.chunk]
        assert v.input_hmac == cs.input_digest(world.documents[version], text)
        assert len(v.values) == (4 if v.model == SERVING else 2)
    assert world.queue == {}
    # The tokens it sent, by namespace and provider model, in the hour it sent them, and the
    # queue rows it settled under the serving model, its org's share of the drain, in the
    # minute it settled them; a landed vector's count is the writer's.
    tokens, settled = world.metering
    assert (tokens["metric"], tokens["value"], tokens["ns_id"], tokens["namespace"]) == (
        store.tokens_metric("m"),
        9,
        11,
        "team",
    )
    assert (settled["metric"], settled["value"], settled["ns_id"], settled["org"]) == (
        store.SETTLED_METRIC,
        2,
        11,
        "acme",
    )
    assert tokens["hour"] == datetime(2026, 1, 2, 10)
    assert settled["hour"] == datetime(2026, 1, 2, 10, 17)


async def test_a_switchs_backfill_lands_and_meters_no_settled_row(world: _World) -> None:
    """A chunk queued under the new model alone, as a switch's backfill queues one, is
    embedded and lands, and the org's backlog share counts only the writer's row under the
    serving model."""
    world.place(ACME, "team", 11, SERVING, NEW)
    world.write("acme", "team", "doc://old", ["served before the switch"], models=[NEW])
    world.write("acme", "team", "doc://new", ["written during it"])
    result = await embed_drain.drain([1])
    assert result.landed == 3 and world.queue == {}
    settled = [r["value"] for r in world.metering if r["metric"] == store.SETTLED_METRIC]
    assert settled == [1]


async def test_a_version_that_ended_after_it_was_queued_is_neither_opened_nor_sent(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    erased = world.write("acme", "team", "doc://gone", ["secret words"])
    kept = world.write("acme", "team", "doc://kept", ["kept words"])
    world.heads[erased] = "erased"
    result = await embed_drain.drain([1])
    assert result.ended == 1 and result.landed == 1
    sent = [t for call in base.calls for t in call]
    assert sent == world.texts[kept]
    # Its key was not even read, and its queue row is gone with its count.
    assert all(len(refs) == 1 for refs in world.key_reads)
    assert world.queue == {}
    assert world.counted(unembedded_metric(SERVING)) == -1


async def test_a_live_version_whose_source_key_is_gone_opens_through_a_document_holds_row(
    world: _World, base: _Base
) -> None:
    """A namespace erasure under a hold keeps a held version `live` and deletes its source
    key: the drain opens it through the `held_keys` row a document hold keeps of it and
    sends its chunk, and ends a version neither opens."""
    world.place(ACME, "team", 11, SERVING)
    held = world.write("acme", "team", "doc://held", ["held words"])
    gone = world.write("acme", "team", "doc://gone", ["gone words"])
    world.keys.clear()
    world.held[held] = world.documents[held]
    result = await embed_drain.drain([1])
    assert (result.landed, result.ended) == (1, 1)
    assert [t for call in base.calls for t in call] == world.texts[held]
    # The shard's rows are read once, for the versions no source key opened.
    assert world.held_reads == [("team", {held[2:], gone[2:]})]
    assert world.queue == {}
    assert world.counted(unembedded_metric(SERVING)) == -1


async def test_a_vector_the_writer_drops_takes_its_count_back(world: _World) -> None:
    world.place(ACME, "team", 11, SERVING)
    version = world.write("acme", "team", "doc://a", ["words"])
    world.ended_at_landing.add(version)
    result = await embed_drain.drain([1])
    assert (result.landed, result.dropped) == (0, 1)
    assert world.queue == {}
    # Under the count's one hour, which a read of it names.
    [count] = [r for r in world.metering if r["metric"] == unembedded_metric(SERVING)]
    assert (count["value"], count["hour"]) == (-1, content_metering.COUNT_HOUR)


async def test_a_batch_takes_each_orgs_newest_chunks_and_reads_its_keys_in_one_statement(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 3)
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    old = world.write("acme", "team", "doc://old", ["old"])
    new = world.write("acme", "team", "doc://new", ["new"])
    other = world.write("globex", "wiki", "doc://g", ["globex words"])
    newest = world.write("acme", "team", "doc://newest", ["newest"])
    await embed_drain.drain([1])
    # The first batch takes both orgs' chunks, each org's newest first, in a call for each
    # org: a call names one customer.
    acme, globex, rest = base.calls
    assert acme == [world.texts[newest][0], world.texts[new][0]]
    assert globex == world.texts[other] and rest == world.texts[old]
    # One key statement a batch, naming both orgs' keys.
    assert {r[0] for r in world.key_reads[0]} == {"acme", "globex"}
    assert len(world.key_reads) == 2
    assert world.queue == {}


async def test_a_read_takes_an_even_share_of_the_windows_orgs_from_below_their_last_pick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 2)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 4)
    for (org, org_id), ns_id in ((ACME, 11), (GLOBEX, 12), (INITECH, 13)):
        world.place((org, org_id), "team", ns_id, SERVING)
        world.write(org, "team", f"doc://{org}", ["a", "b", "c"])
    acme = sorted((r for r in world.queue if r[0] == 7), reverse=True)
    await embed_drain.drain([1])
    assert world.queue == {}
    # The window holds the 2 orgs the read holds a batch of, from the org after the one the
    # round-robin served last, each read 2 rows at a time from its newest.
    first, second, third, *_ = world.reads
    assert [(r["org"], r["rows"], r["below"]) for r in (first, second)] == [
        (7, 2, None),
        (8, 2, None),
    ]
    # Acme ran out first: it is read again from below its last pick. The next window lets go
    # of globex's read, reads it again from below its last pick and takes initech in; once
    # globex is drained, initech, left alone in the window, is read 4 rows at a time. A
    # window that opens once initech is drained reads it again above the newest row it
    # found, for the chunks queued since.
    assert (third["org"], third["below"]) == (7, world.cursor(acme[1]))
    assert [(r["org"], r["rows"], r["found"], r["above"] is not None) for r in world.reads] == [
        (7, 2, 2, False),
        (8, 2, 2, False),
        (7, 2, 1, False),
        (8, 2, 2, False),
        (9, 2, 2, False),
        (8, 2, 0, False),
        (9, 4, 1, False),
        (9, 4, 0, True),
    ]
    # A lone org's read holds 4 of its chunks, and stops once it holds them all.
    world.reads.clear()
    world.write("acme", "team", "doc://more", ["d", "e", "f", "g", "h"])
    await embed_drain.drain([1])
    assert [(r["rows"], r["found"], r["above"] is not None) for r in world.reads] == [
        (4, 4, False),
        (4, 1, False),
        (4, 0, True),
    ]


async def test_each_org_takes_its_weights_share_of_the_tokens_however_few_chunks_a_read_holds(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acme, of weight 2, queues chunks of a token, globex chunks of five: a read holds 4 of
    an org's chunks, a batch of acme's tokens, so acme keeps its share only if it is read
    again as soon as its read runs out. Its tokens are twice globex's while both have chunks
    queued, to within a quantum of each and what a batch's estimate missed by."""
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 4)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 8)
    monkeypatch.setattr(settings, "content_embed_drain_quantum_tokens", 20)
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", [f"a{i} " for i in range(300)], context="")
    world.write("globex", "wiki", "doc://g", ["g g g g g "] * 300, context="")
    embed_controls.set_controls("acme", embed_controls.Controls(weight=2.0))
    await embed_drain.drain([1])
    assert world.queue == {}
    sent = Counter[str]()
    chunks = Counter[str]()
    for call in base.calls:
        org = "acme" if call[0].startswith("a") else "globex"
        sent[org] += sum(len(t.split()) for t in call)
        chunks[org] += len(call)
        if max(chunks.values()) == 300:
            break
    assert sent["acme"] > 200
    assert abs(sent["acme"] - 2 * sent["globex"]) <= 2 * 20 + 4 * 5


def _batches(monkeypatch: pytest.MonkeyPatch) -> list[Counter[int]]:
    """The chunks each batch the drain sends picked, by org, in order."""
    found: list[Counter[int]] = []
    real = embed_drain._batch

    async def recorded(turn: Any, picked: list[store.Queued], result: embed_drain.Result) -> None:
        found.append(Counter(q.org_id for q in picked))
        await real(turn, picked, result)

    monkeypatch.setattr(embed_drain, "_batch", recorded)
    return found


@pytest.mark.parametrize("weight", [1.0, 2.0])
async def test_orgs_take_turns_at_the_default_quantum_however_small_their_chunks(
    world: _World, monkeypatch: pytest.MonkeyPatch, weight: float
) -> None:
    """At the default quantum, 8,192 tokens, two orgs of 100-token chunks take turns of
    about 82 chunks, acme's turns as long again under a weight of 2: the whole quantum the
    first batch charges each chunk comes back only up to a quantum and a chunk, so neither
    runs ahead on it. Whenever a batch ends while both have chunks queued, acme's tokens
    are its weight times globex's to within that bound and a batch's turn cut short."""
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 100)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 1000)
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    words = " ".join(["w"] * 99)
    world.write("acme", "team", "doc://a", [f"a {words} "] * 1000, context="")
    world.write("globex", "wiki", "doc://g", [f"g {words} "] * 1000, context="")
    embed_controls.set_controls("acme", embed_controls.Controls(weight=weight))
    batches = _batches(monkeypatch)
    await embed_drain.drain([1])
    assert world.queue == {}
    quantum, chunk = settings.content_embed_drain_quantum_tokens, 100
    taken = Counter[int]()
    for picked in batches:
        taken.update(picked)
        if max(taken.values()) == 1000:
            break
        gap = abs(taken[7] - weight * taken[8]) * chunk
        assert gap <= weight * (quantum + chunk) + quantum + chunk, (batches.index(picked), taken)
    assert min(taken.values()) > 400


async def test_an_org_that_drains_leaves_the_window_to_the_next_org_with_queued_chunks(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch 10, read 100: a window of 10 orgs, heavy and nine orgs of a chunk each; late,
    with as many chunks as heavy, is the 11th. Late takes the place of the small orgs as
    soon as they are drained and shares every batch with heavy, rather than wait for the
    window to hand out 100 chunks."""
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 10)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 100)
    monkeypatch.setattr(settings, "content_embed_drain_quantum_tokens", 2)
    orgs = [(f"org{i}", 100 + i) for i in range(11)]
    heavy, *small, late = orgs
    for name, org_id in orgs:
        world.place((name, org_id), "docs", 1000 + org_id, SERVING)
        count = 1 if (name, org_id) in small else 300
        world.write(name, "docs", f"doc://{name}", [f"{name} words "] * count, context="")
    batches = _batches(monkeypatch)
    await embed_drain.drain([1])
    assert world.queue == {}
    assert batches[0] == Counter({org_id: 1 for _, org_id in orgs[:10]})
    for picked in batches[1:30]:
        assert picked == {heavy[1]: 5, late[1]: 5}


async def test_an_org_that_queues_after_the_window_opened_is_picked_in_the_next_batch(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch 10, read 100: acme's backlog alone in a window with room for 10 orgs, and
    globex queues 5 chunks during the second batch's call. The next pick looks over the
    shard's orgs again, and globex shares the third batch with acme rather than wait for the
    window to hand out 100 chunks."""
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 10)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 100)
    monkeypatch.setattr(settings, "content_embed_drain_quantum_tokens", 2)
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["acme words "] * 300, context="")
    real = base.embed_many

    async def embed_many(texts: list[str]) -> list[list[float]]:
        if len(base.calls) == 1:
            world.write("globex", "wiki", "doc://g", ["globex words "] * 5, context="")
        return await real(texts)

    monkeypatch.setattr(base, "embed_many", embed_many)
    batches = _batches(monkeypatch)
    result = await embed_drain.drain([1])
    assert world.queue == {} and result.landed == 305
    assert batches[:3] == [{ACME[1]: 10}, {ACME[1]: 10}, {ACME[1]: 5, GLOBEX[1]: 5}]


@pytest.mark.parametrize(
    ("queue_at_call", "lands_in"),
    [
        pytest.param(0, 1, id="during-the-batch-that-drained-it"),
        pytest.param(2, 2, id="during-a-later-batch"),
    ],
)
async def test_an_org_drained_in_the_turn_has_chunks_it_queues_since_picked_in_the_next_batch(
    world: _World,
    base: _Base,
    monkeypatch: pytest.MonkeyPatch,
    queue_at_call: int,
    lands_in: int,
) -> None:
    """The first batch drains globex's one chunk and makes one call per org, calls 0 and 1.
    Globex then queues 5 chunks during call 0, in that first batch, or during call 2, acme's
    lone call in the second batch. The next pick reads globex again above the newest row it
    found, so its new chunks share the batch after the one they were queued in with acme's
    backlog."""
    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 10)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 100)
    monkeypatch.setattr(settings, "content_embed_drain_quantum_tokens", 2)
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["acme words "] * 300, context="")
    world.write("globex", "wiki", "doc://g", ["globex words "], context="")
    real = base.embed_many

    async def embed_many(texts: list[str]) -> list[list[float]]:
        if len(base.calls) == queue_at_call:
            world.write("globex", "wiki", "doc://g2", ["globex later "] * 5, context="")
        return await real(texts)

    monkeypatch.setattr(base, "embed_many", embed_many)
    batches = _batches(monkeypatch)
    result = await embed_drain.drain([1])
    assert world.queue == {} and result.landed == 306
    assert batches[0] == {ACME[1]: 9, GLOBEX[1]: 1}
    assert batches[1:lands_in] == [{ACME[1]: 10}] * (lands_in - 1)
    assert batches[lands_in] == {ACME[1]: 5, GLOBEX[1]: 5}


SHORT = "prefix:2:short"


async def test_a_chunk_the_switchs_model_refuses_as_too_long_is_parked_out_of_the_reads(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace switches to a model at an endpoint of a shorter input limit, which
    refuses a chunk its serving model embeds. The chunk's serving vector lands and its row
    under the new model is parked at queued time zero, which the switch counts as done in
    the new space and no later read of the drain reaches; its count is kept."""
    short = _Base()
    short.model_name, short.too_long = "short", "long"

    def embedder(model: str) -> Any:
        served = short if model == SHORT else base
        return PrefixEmbedder(base=served, spec=model)  # type: ignore[arg-type]

    monkeypatch.setattr(embed_drain, "content_embedder", embedder)
    world.place(ACME, "team", 11, SERVING, SHORT)
    version = world.write("acme", "team", "doc://a", ["fits ", "a long input "])
    result = await embed_drain.drain([1])
    assert (result.refused, result.landed) == (1, 3)
    assert sorted((v.chunk, v.model) for _, vs in world.submitted for v in vs) == [
        (0, SHORT),
        (0, SERVING),
        (1, SERVING),
    ]
    assert world.parked() == [(7, 0, *version[1:], 1, SHORT)] and len(world.queue) == 1
    assert not [r for r in world.metering if r["metric"].startswith("unembedded_chunks")]
    world.reads.clear()
    assert (await embed_drain.drain([1])).batches == 0
    assert all(r["found"] == 0 for r in world.reads)


async def test_a_batch_reads_only_the_segments_its_chunks_windows_reach(
    world: _World, base: _Base
) -> None:
    """A chunk's segment and the next are read with its head; a window that reaches past
    them reads as many again, and no other segment of its version is read."""
    world.place(ACME, "team", 11, SERVING)
    texts = [f"part {i} " for i in range(8)]
    version = world.write("acme", "team", "doc://a", texts, over=2, queued=[3])
    result = await embed_drain.drain([1])
    assert result.landed == 1
    assert world.segment_reads == [{version: {3, 4}}, {version: {5, 6, 7}}]
    assert base.calls == [[world.texts[version][3]]]
    assert world.texts[version][3].endswith("part 3 part 4 part 5 ")


async def test_a_live_version_missing_a_segment_its_window_reaches_is_not_sent(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    version = world.write("acme", "team", "doc://a", ["one ", "two ", "three "], over=1)
    world.sealed[version] = [r for r in world.sealed[version] if r["chunk"] != 1]
    result = await embed_drain.drain([1])
    # Chunks 0 and 1 reach the missing segment; chunk 2 is whole.
    assert (result.ended, result.landed) == (2, 1)
    assert base.calls == [[world.texts[version][2]]]
    assert world.queue == {} and world.counted(unembedded_metric(SERVING)) == -2


async def test_each_namespaces_rows_are_settled_before_the_next_namespaces_call(
    world: _World,
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.place(ACME, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://t", ["team words"])
    world.write("acme", "wiki", "doc://w", ["wiki words"])
    await embed_drain.drain([1])
    (_, _), (second_namespace, _) = world.submitted
    first, second = world.queued_at_submit
    assert {r[2] for r in first} == {11, 12}
    assert {r[2] for r in second} == {world.entries["acme", second_namespace].ns_id}
    assert world.queue == {}


async def test_an_input_refused_as_too_long_is_that_chunks_alone(
    world: _World, base: _Base
) -> None:
    """The call that holds it is sent again an input at a time: the refused chunk leaves the
    queue, keeps its count (it stays without a vector) and costs no tokens; the others
    land."""
    world.place(ACME, "team", 11, SERVING)
    version = world.write("acme", "team", "doc://a", ["fits here", "an enormous input"])
    result = await embed_drain.drain([1])
    assert (result.refused, result.landed, result.embedded) == (1, 1, 1)
    assert base.calls == [[world.texts[version][0]]]
    assert world.queue == {} and world.counted(unembedded_metric(SERVING)) == 0
    assert world.counted(store.tokens_metric("m")) == len(world.texts[version][0].split())


async def test_each_calls_tokens_are_metered_and_charged_as_it_returns(
    world: _World, base: _Base, failures: list[str]
) -> None:
    """Acme's call returns before globex's fails: acme's tokens are metered and charged to
    its budget, and its vectors land; globex's chunk stays queued and costs nothing."""
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    acme = world.write("acme", "team", "doc://a", ["one two"])
    world.write("globex", "wiki", "doc://g", ["globex words"])
    embed_controls.set_controls("acme", embed_controls.Controls(daily_tokens=1000))
    base.down = "globex"
    result = await embed_drain.drain([1])
    tokens = len(world.texts[acme][0].split())
    assert (result.landed, result.tokens) == (1, tokens)
    assert [k[0] for k in world.queue] == [8]
    # Acme's tokens, then its one settled queue row; globex's queued chunk meters neither.
    assert [(r["org_id"], r["value"]) for r in world.metering] == [(7, tokens), (7, 1)]
    assert world.metering[1]["metric"] == store.SETTLED_METRIC
    spend = embed_drain._spend.get(("acme", embed_drain._today()))
    assert spend is not None and spend.sent == tokens
    assert failures == ["content embedder"]


async def test_a_model_this_process_cannot_embed_with_holds_no_other_chunk_back(
    world: _World,
) -> None:
    world.place(ACME, "team", 11, SERVING, CANNOT)
    world.write("acme", "team", "doc://a", ["words"])
    result = await embed_drain.drain([1])
    assert result.landed == 1
    assert [v.model for _, vs in world.submitted for v in vs] == [SERVING]
    # Its row stays for a process that can embed with it, and later reads leave it out.
    assert [k[6] for k in world.queue] == [CANNOT]
    await embed_drain.drain([1])
    assert world.reads[-1]["skip_models"] == {CANNOT} and world.reads[-1]["found"] == 0
    assert len(world.submitted) == 1


async def test_a_switch_from_a_model_this_process_cannot_embed_meters_the_writes_it_lands(
    world: _World,
) -> None:
    """The serving model's rows wait for the switch's flip. The writer's rows under the new
    model, each beside one under the serving model, are the org's backlog, so the settled
    rows metered are theirs; a backfill row under the new model alone is not."""
    world.place(ACME, "team", 11, CANNOT, NEW)
    world.write("acme", "team", "doc://old", ["served before the switch"], models=[NEW])
    world.write("acme", "team", "doc://new", ["written during it", "and after"])
    result = await embed_drain.drain([1])
    assert result.landed == 3
    assert [v.model for _, vs in world.submitted for v in vs] == [NEW] * 3
    assert sorted(k[6] for k in world.queue) == [CANNOT, CANNOT]
    settled = [r["value"] for r in world.metering if r["metric"] == store.SETTLED_METRIC]
    assert settled == [2]


async def test_a_queued_model_the_namespace_no_longer_embeds_with_is_deleted_unsent(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"], models=["prefix:4:retired"])
    result = await embed_drain.drain([1])
    assert result.embedded == 0 and base.calls == [] and world.queue == {}
    # No tokens, and no settled row: a row under a model the namespace does not serve is no
    # backlog's.
    assert world.metering == []
    # Decided on the org's rows read again, not on this process's cache.
    assert world.forgotten == ["acme"]


async def test_a_model_a_cached_row_does_not_name_is_checked_against_a_fresh_read(
    world: _World,
) -> None:
    world.place(ACME, "team", 11, SERVING, NEW)
    world.write("acme", "team", "doc://a", ["words"])
    # This process cached the row before its switch started.
    world.stale["acme", "team"] = dataclasses.replace(
        world.entries["acme", "team"], models=(SERVING,)
    )
    result = await embed_drain.drain([1])
    assert world.forgotten == ["acme"]
    assert (result.embedded, result.landed) == (1, 2) and world.queue == {}


async def test_the_rows_of_an_id_a_namespace_erasure_retired_are_deleted_unsent(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://old", ["old words"])
    # The erasure gave the name a fresh id after this process cached its row.
    world.stale["acme", "team"] = world.entries["acme", "team"]
    world.place(ACME, "team", 12, SERVING)
    new = world.write("acme", "team", "doc://new", ["new words"])
    result = await embed_drain.drain([1])
    # Decided on the org's rows read again, not on this process's cache.
    assert world.forgotten == ["acme"]
    assert (result.embedded, result.landed) == (1, 1) and world.queue == {}
    assert base.calls == [[world.texts[new][0]]]
    assert [v.doc_key for _, vectors in world.submitted for v in vectors] == [new[2]]
    # The retired id's count stays under it, where no search reads.
    assert not [r for r in world.metering if r["metric"] == unembedded_metric(SERVING)]


async def test_a_chunk_whose_writers_batch_is_still_landing_waits_and_ends_the_turn(
    world: _World,
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"], head=None)
    result = await embed_drain.drain([1])
    assert result.embedded == 0 and len(world.queue) == 1
    # The turn picks a chunk once: its org is read again only above the newest row it found.
    [row] = world.queue
    [first, *again] = world.reads
    assert first["above"] is None and again
    assert all((r["above"], r["found"]) == (world.cursor(row), 0) for r in again)


async def test_an_embedder_that_fails_ends_the_pass_with_every_row_queued(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"])
    base.down = "words"
    result = await embed_drain.drain([1, 2])
    assert result.batches == 1 and result.embedded == 0
    assert len(world.queue) == 1 and world.metering == []
    # The second shard took no turn: only shard 1's turn read the org from its newest row.
    assert [r["above"] is None for r in world.reads] == [True, False]
    base.down = None
    assert (await embed_drain.drain([1])).landed == 1 and world.queue == {}


async def test_a_pass_walks_every_shard_but_one_a_restore_replaced(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = {1: "active", 2: content_directory.REPLACED, 3: "closed"}
    shards = {
        n: content_directory.Shard(n, "pooled", "", "w1", f"db{n}", s, 1 << 30)
        for n, s in states.items()
    }
    turns: list[int] = []

    async def registry() -> content_directory._Registry:
        return content_directory._Registry(0, 0.0, shards, {})

    async def turn(shard: int, *_args: Any) -> bool:
        turns.append(shard)
        return False

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(embed_drain, "_turn", turn)
    await embed_drain.drain()
    assert sorted(turns) == [1, 3]


async def test_an_org_whose_model_calls_are_held_waits_while_the_others_drain(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.place(ACME, "team", 11, SERVING, NEW)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["one two"])
    world.write("globex", "wiki", "doc://g", ["three"])
    real = customer.attributed

    @contextlib.contextmanager
    def attributed(a: Any) -> Iterator[None]:
        if a.org == "acme":
            raise customer.ModelCallsDisabled("acme switched its model calls off")
        with real(a):
            yield

    monkeypatch.setattr(customer, "attributed", attributed)
    result = await embed_drain.drain([1])
    assert (result.embedded, result.landed, result.tokens) == (1, 1, 3)
    # Every model of acme's chunk stays queued, and the turn picks it once: each org is read
    # from its newest row once, and again only above it.
    assert sorted(k[6] for k in world.queue if k[0] == 7) == [NEW, SERVING]
    assert [r["org"] for r in world.reads if r["above"] is None] == [7, 8]


async def test_an_org_past_its_daily_budget_waits_while_the_others_drain(world: _World) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["one two"])
    world.write("globex", "wiki", "doc://g", ["three four five"])
    embed_controls.set_controls("globex", embed_controls.Controls(daily_tokens=2))
    first = await embed_drain.drain([1])
    # Globex had spent nothing: both drained, and globex's five tokens pass its budget.
    assert first.tokens == 9 and world.queue == {}
    world.write("globex", "wiki", "doc://g2", ["six"])
    world.write("acme", "team", "doc://a2", ["seven"])
    world.reads.clear()
    second = await embed_drain.drain([1])
    assert second.landed == 1 and [k[0] for k in world.queue] == [8]
    assert {r["org"] for r in world.reads} == {7}


async def test_an_org_whose_spend_cannot_be_read_waits_alone(
    world: _World, failures: list[str]
) -> None:
    """Only the orgs with queued chunks have their spend read; one whose read fails counts
    as past its budget, and the others drain."""
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.place(INITECH, "docs", 13, SERVING)
    world.write("acme", "team", "doc://a", ["one two"])
    world.write("globex", "wiki", "doc://g", ["three"])
    for org in ("acme", "globex", "initech"):
        embed_controls.set_controls(org, embed_controls.Controls(daily_tokens=1000))
    world.unplaced.add("acme")
    result = await embed_drain.drain([1])
    assert result.landed == 1 and [k[0] for k in world.queue] == [7]
    assert "initech" not in world.places
    assert failures and set(failures) == {"content embedding budget"}


@pytest.mark.parametrize("seconds", [5.0, 300.0])
async def test_an_orgs_spend_is_read_again_once_the_budget_read_seconds_passed(
    seconds: float, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of an org's spend answers its budget check for
    `content_embed_budget_read_seconds`, here below and above the default: tokens another
    process sent after that read are counted from the next read on."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(embed_drain, "datetime", _At)
    monkeypatch.setattr(settings, "content_embed_budget_read_seconds", seconds)
    world.place(ACME, "team", 11, SERVING)
    embed_controls.set_controls("acme", embed_controls.Controls(daily_tokens=10))
    assert not await embed_drain.budget_spent("acme")
    # Another process's call: its tokens are on the shard and not in this process's count.
    world.metering.append(
        {"org_id": 7, "ns_id": 11, "metric": store.tokens_metric("m"), "value": 10}
    )
    clock.advance(seconds - 1)
    assert not await embed_drain.budget_spent("acme") and world.places == ["acme"]
    clock.advance(1)
    assert await embed_drain.budget_spent("acme") and world.places == ["acme", "acme"]


async def test_a_shard_another_process_drains_is_passed_over(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"])

    @contextlib.asynccontextmanager
    async def busy(name: str, *, ttl_s: float) -> AsyncIterator[object]:
        raise leases.LeaseBusy(name)
        yield object()

    monkeypatch.setattr(leases, "cluster_lease", busy)
    assert (await embed_drain.drain([1])).batches == 0 and len(world.queue) == 1


async def test_each_shards_drain_lease_lives_the_configured_seconds(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass holds each shard's lease with `content_embed_drain_lease_ttl_seconds` as its
    time to live, and drains under it."""
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"])
    taken: list[tuple[str, float]] = []

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> AsyncIterator[object]:
        taken.append((name, ttl_s))
        yield object()

    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(settings, "content_embed_drain_lease_ttl_seconds", 45)
    assert (await embed_drain.drain([1, 2])).landed == 1 and world.queue == {}
    assert sorted(taken) == [(f"{embed_drain.LEASE}:1", 45), (f"{embed_drain.LEASE}:2", 45)]


# -- the route lane ----------------------------------------------------------------------


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """acme's chunks go to its route's lane, one chunk a request and one call at once; the
    orgs whose lanes were asked for, in order."""
    from server.llm import embedding_route
    from tests.unit.test_embedding_route import _route

    asked: list[str] = []

    async def lane_of(org: str, namespace: str, role: str = "served") -> Any:
        asked.append(org)
        return _route(org="acme", concurrency=1) if org == "acme" else None

    monkeypatch.setattr(embedding_route, "lane_of", lane_of)
    monkeypatch.setattr(embed_drain, "route_inputs", lambda dim: 1)
    return asked


async def test_a_routed_orgs_chunks_land_through_its_lane_beside_the_others(
    world: _World, base: _Base, routed: list[str]
) -> None:
    """Fails when a routed org's chunks go in parts bigger than one route request, or are
    lost or sent twice on the way through the lane."""
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["one", "two", "three"])
    world.write("globex", "wiki", "doc://g", ["four five"])
    result = await embed_drain.drain([1])
    assert (result.embedded, result.landed) == (4, 4) and world.queue == {}
    # acme's three chunks in a request each; globex's one in the deployment's batch.
    assert [len(call) for call in base.calls] == [1, 1, 1, 1]
    assert {"acme", "globex"} <= set(routed)


async def test_a_route_that_fails_leaves_its_chunks_queued_and_never_stops_the_drain(
    world: _World, base: _Base, routed: list[str], failures: list[str]
) -> None:
    """Fails when a route that did not answer ends the pass as a deployment outage does
    (the next shard takes no turn), or settles the chunks it failed."""
    world.place(ACME, "team", 11, SERVING)
    world.place(GLOBEX, "wiki", 12, SERVING)
    world.write("acme", "team", "doc://a", ["routed words"])
    world.write("globex", "wiki", "doc://g", ["served words"])
    base.down = "routed"
    result = await embed_drain.drain([1, 2])
    assert (result.embedded, result.landed) == (1, 1)
    assert [k[0] for k in world.queue] == [7]  # acme's chunk waits
    assert "content embedding route" in failures
    # Shard 2 took its turn: it read acme from its newest row again.
    assert [r["org"] for r in world.reads if r["above"] is None] == [7, 8, 7]


async def test_a_lane_runs_each_routes_calls_and_the_processs_buffers_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a route's parts run more calls at once than its concurrency, one org's
    two routes share one width, or the lane runs more than the process's reply buffers."""
    import asyncio
    import time

    from tests.unit.test_embedding_route import _route

    monkeypatch.setattr(embed_drain, "calls_at_once", lambda: 4)
    lane = embed_drain._Lane(time.monotonic() + 30)
    running: Counter[str] = Counter()
    most: Counter[str] = Counter()
    gate = asyncio.Event()

    def part(name: str) -> Any:
        async def run() -> None:
            running[name] += 1
            running["*"] += 1
            most[name] = max(most[name], running[name])
            most["*"] = max(most["*"], running["*"])
            await gate.wait()
            running[name] -= 1
            running["*"] -= 1

        return run

    served, content = _route(org="a", concurrency=1), _route(org="a", concurrency=2, role="content")
    for _ in range(4):
        lane.start(served, part("served"))
        lane.start(content, part("content"))
        lane.start(_route(org="b", concurrency=3), part("b"))
    assert lane.full("a", ["served"]) and lane.full("a", ["content"]) and lane.blocked()
    # b has no content route in the lane: nothing of it waits for one.
    assert lane.full("b", ["served"]) and not lane.full("b", ["content"])
    await asyncio.sleep(0)
    gate.set()
    await lane.finish(cut=False)
    assert (most["served"], most["content"], most["*"]) == (1, 2, 4)
    assert not lane.blocked() and lane.freed.is_set()


class _Endpoint(_Base):
    """The content endpoint's embedder, which an org's `content` route stands in for."""

    model_name = ENDPOINT
    dim = CONTENT_DIMS

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(t))] + [1.0] * (self.dim - 1) for t in texts]


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch, world: _World) -> _Endpoint:
    """ENDPOINT is the content endpoint's model, embedded through `_Endpoint`; every other
    model embeds as `world` embeds it."""
    monkeypatch.setattr(settings, "content_embedding_provider", "compatible")
    monkeypatch.setattr(settings, "content_embedding_model", ENDPOINT)
    monkeypatch.setattr(settings, "content_embedding_base_url", "https://embedder.example/v1")
    found = _Endpoint()
    others = embed_drain.content_embedder
    monkeypatch.setattr(
        embed_drain, "content_embedder", lambda m: found if m == ENDPOINT else others(m)
    )
    return found


async def test_a_two_role_orgs_chunks_go_to_each_route_in_its_own_parts(
    world: _World, base: _Base, endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a group whose chunks need a call of each of the org's two routes goes to
    the lane as one, under the first route found: its other route's calls then run beside
    that route's width and in parts sized for that route."""
    from server.llm import embedding_route
    from tests.unit.test_embedding_route import _route

    async def lane_of(org: str, namespace: str, role: str = "served") -> Any:
        return _route(org=org, role=role, concurrency=1 if role == "served" else 2)

    handed: list[tuple[str, int]] = []
    start = embed_drain._Lane.start

    def recorded(lane: embed_drain._Lane, route: Any, part: Any) -> None:
        handed.append((route.role, len(part.args[1])))
        start(lane, route, part)

    monkeypatch.setattr(embedding_route, "lane_of", lane_of)
    # A request of the served width carries one input, one of the endpoint's two.
    monkeypatch.setattr(embed_drain, "route_inputs", lambda dim: 1 if dim == _Base.dim else 2)
    monkeypatch.setattr(embed_drain._Lane, "start", recorded)
    world.place(ACME, "team", 11, SERVING, ENDPOINT)  # a switch to the endpoint's model
    world.write("acme", "team", "doc://a", ["one", "two", "three"])
    result = await embed_drain.drain([1])
    assert sorted(handed) == [("content", 1), ("content", 2), *[("served", 1)] * 3]
    assert [len(call) for call in base.calls] == [1, 1, 1]
    assert sorted(len(call) for call in endpoint.calls) == [1, 2]
    assert result.landed == 6 and world.queue == {}


async def test_an_org_waits_only_for_the_route_its_next_chunk_goes_to(
    world: _World, endpoint: _Endpoint
) -> None:
    """Fails when an org is passed over while one of its routes has no call free, though its
    next chunk goes to its other route, which has one; or when it is picked once that route
    has none."""
    import asyncio
    import time

    from tests.unit.test_embedding_route import _route

    world.place(ACME, "team", 11, ENDPOINT)
    world.write("acme", "team", "doc://a", ["one"])
    lane = embed_drain._Lane(time.monotonic() + 30)
    content = _route(org="acme", concurrency=2, role="content")
    lane.start(_route(org="acme", concurrency=1), asyncio.Event().wait)
    lane.start(content, asyncio.Event().wait)
    client = await content_directory.writer_client(1)
    turn = embed_drain._Turn(client, Fair(), 1000.0, [], lane)
    assert [q.org for q in await embed_drain._pick(turn)] == ["acme"]
    world.write("acme", "team", "doc://b", ["two"])
    lane.start(content, asyncio.Event().wait)
    turn = embed_drain._Turn(client, Fair(), 1000.0, [], lane)
    assert await embed_drain._pick(turn) == []
    await lane.finish(cut=True)


async def test_an_org_waits_for_its_full_route_whatever_model_filled_it(world: _World) -> None:
    """Fails when the turn knows a model's route only from the parts it was handed: a chunk
    queued under another prefix of the served embedder, whose calls go through the same
    full route, is picked."""
    import asyncio
    import time

    from tests.unit.test_embedding_route import _route

    world.place(ACME, "team", 11, NEW)
    world.write("acme", "team", "doc://a", ["one"])
    lane = embed_drain._Lane(time.monotonic() + 30)
    lane.start(_route(org="acme", concurrency=1), asyncio.Event().wait)
    turn = embed_drain._Turn(await content_directory.writer_client(1), Fair(), 1000.0, [], lane)
    assert await embed_drain._pick(turn) == []
    await lane.finish(cut=True)


async def test_a_lane_raises_a_parts_error_however_early_the_part_failed() -> None:
    """Fails when a part that failed before the turn waits on the lane is forgotten, so the
    turn reports success, or when a cut lane waits on its parts."""
    import asyncio
    import time

    from tests.unit.test_embedding_route import _route

    async def broken() -> None:
        raise RuntimeError("the landing failed")

    lane = embed_drain._Lane(time.monotonic() + 30)
    lane.start(_route(org="a"), broken)
    for _ in range(3):
        await asyncio.sleep(0)  # the part fails and is done before `finish`
    assert all(task.done() for task in lane.tasks)
    with pytest.raises(RuntimeError, match="landing failed"):
        await lane.finish(cut=False)
    cut = embed_drain._Lane(time.monotonic() + 30)
    cut.start(_route(org="a"), asyncio.Event().wait)
    await cut.finish(cut=True)  # cut at once, not waited on


async def test_a_route_part_past_the_turns_end_lands_what_its_call_brought_back(
    world: _World, base: _Base, routed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn's end cuts a part after its route call returned, so the chunk
    stays queued with its tokens metered and charged, to be embedded and charged again."""
    import asyncio
    import time

    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["routed words"])
    metered = world.meter

    async def slow_meter(client: Any, rows: Sequence[dict[str, Any]]) -> None:
        if any(r["metric"] == store.tokens_metric("m") for r in rows):
            await asyncio.sleep(0.3)  # past the turn's end
        await metered(client, rows)

    monkeypatch.setattr(store, "meter", slow_meter)
    result = embed_drain.Result()
    await embed_drain._turn(1, time.monotonic() + 0.1, [], embed_drain._Pace(), result)
    assert (result.embedded, result.landed) == (1, 1) and world.queue == {}
    tokens = [r for r in world.metering if r["metric"] == store.tokens_metric("m")]
    assert len(tokens) == 1


# -- a batch's vectors, off the event loop -------------------------------------------------


class _Answers:
    """The served embedder, answering a batch at once with `vectors` in turn."""

    model_name = "m"
    max_input_tokens = None

    def __init__(self, vectors: list[list[float]], dim: int) -> None:
        self.vectors = vectors
        self.dim = dim

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self.vectors[i % len(self.vectors)] for i in range(len(texts))]

    def count_tokens(self, text: str) -> int:
        return 1


def _picked(world: _World, count: int, models: list[str]) -> list[embed_drain._Chunk]:
    """`count` chunks of one version, queued under `models`, as a batch picks them."""
    world.place(ACME, "team", 11, *models)
    entry = world.entries["acme", "team"]
    document, doc_key = cs.new_document_key(), cs.doc_address("doc://a")
    out = []
    for chunk in range(count):
        text = f"chunk {chunk}"
        queued = store.Queued(
            (entry.org_id, entry.ns_id, doc_key, 1, chunk),
            "acme",
            "team",
            tuple((1, m) for m in models),
        )
        window = [sg.Segment(chunk, count, 0, len(text), text)]
        out.append(embed_drain._Chunk(queued, entry, window, document, models, text))
    return out


async def test_a_batchs_vectors_are_cut_and_coded_without_holding_the_event_loop(
    world: _World,
) -> None:
    """A full batch under both models of a switch: two thousand 3,072-dimension vectors
    cut to their prefixes and coded as int8."""
    served = [math.sin(i) for i in range(3072)]
    models = [f"prefix:{CONTENT_DIMS}:m", "prefix:512:m"]
    embedders = {m: PrefixEmbedder(base=_Answers([served], 3072), spec=m) for m in models}
    work = _picked(world, 1000, models)
    batch = embed_drain._Batch(_Client(world), Counter())
    start = time.perf_counter()
    (vectors, down), lag = await worst_lag(
        embed_drain._send(batch, work, embedders, embed_drain.Result())
    )
    took = time.perf_counter() - start
    assert down is None and [len(v) for v in vectors.values()] == [2000]
    # Built on the loop, the batch's vectors would stall it for as long as they took.
    assert lag < max(0.1, took / 2), f"the loop stalled {lag * 1000:.0f} ms"


async def test_a_batchs_vectors_are_projects_cuts_and_a_bad_one_is_refused_as_before(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = [
        [0.6, 0.8, 0.0, 0.0],
        [3.0, -4.0, 12.0, 1.5],
        [0.0, -0.0, 0.0, 0.0],
    ]
    threads: list[threading.Thread] = []

    def cut(vec: list[float], dim: int) -> list[float]:
        threads.append(threading.current_thread())
        return project(vec, dim)

    monkeypatch.setattr(prefix_embedder, "project", cut)
    model = "prefix:3:m"
    work = _picked(world, 3, [model])
    embedders = {model: PrefixEmbedder(base=_Answers(served, 4), spec=model)}
    batch = embed_drain._Batch(_Client(world), Counter())
    vectors, down = await embed_drain._send(batch, work, embedders, embed_drain.Result())
    assert down is None
    assert vectors == {
        work[0].entry: [
            (c.queued, embed_drain._embedded(c, model, project(v, 3)))
            for c, v in zip(work, served, strict=True)
        ]
    }
    assert len(threads) == 3 and threading.current_thread() not in threads
    # A vector shorter than the prefix, and a placeholder, which no vector of record holds.
    for vector, error in (
        ([1.0, 2.0], "vector of 2 dims cannot be cut to a 3-prefix"),
        ([], "0 values are not a vector of 'prefix:3:m'"),
    ):
        embedders = {model: PrefixEmbedder(base=_Answers([vector], 4), spec=model)}
        with pytest.raises(ValueError, match=re.escape(error)):
            await embed_drain._send(batch, work[:1], embedders, embed_drain.Result())
