"""The embedding drain (server/knowledge/app/embed_drain.py, server/knowledge/domain/
embed_drain.py, docs/architecture/content-shards.md#the-embedding-drain), over a fake shard
store, directory, key table, embedder and writer: deficit round-robin gives each org its
weight's share of the tokens within a quantum; a turn takes each org's newest chunks first
and unwraps a batch's keys in one statement; a version that ended after it was queued is
neither opened nor sent; each chunk is sent once and lands under every model in one call;
the tokens sent are metered per namespace; a dropped vector takes its count back; a chunk
queued under a model its cached row does not name is decided on a fresh read; a model this
process cannot embed with, a writer's batch still landing, an org whose model calls are held
and an org past its daily budget hold no other chunk back; an embedder that fails leaves
every row queued.
tests/integration/test_embed_drain_pg.py runs the statements on a shard and Postgres."""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import content_directory, embed_controls, leases, org_registry, pg
from server.core.content_directory import Entry, Resolution
from server.core.errors import ProviderUnavailableError
from server.embedding.prefix import PrefixEmbedder
from server.knowledge.app import content_writer, embed_drain
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain import segments as sg
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_batch import Embedded
from server.knowledge.domain.embed_drain import Fair
from server.knowledge.domain.segments import Segment
from server.knowledge.store import embed_queue as store
from server.knowledge.store import source_keys
from server.knowledge.store.content_vectors import unembedded_metric
from server.knowledge.store.embed_queue import ChunkKey, Queued, RowKey, VersionKey
from server.llm import customer

SERVING = "prefix:4:m"
NEW = "prefix:2:m"
CANNOT = "prefix:4:other"
ACME, GLOBEX, INITECH = ("acme", 7), ("globex", 8), ("initech", 9)


# -- the round-robin ----------------------------------------------------------------------


def _run(weights: Mapping[int, float], cost: Mapping[int, int], batches: int) -> Counter[int]:
    """Tokens each org of `cost` (its tokens a chunk) takes over `batches` batches of 50,
    every org always holding more than a batch."""
    fair, quantum, taken = Fair(), 1000, Counter[int]()
    for _ in range(batches):
        queued = {org: [org] * 100 for org in cost}
        estimate = fair.estimate(quantum)
        picked = fair.pick(
            queued, weights, quantum=quantum, estimate=estimate, limit=50, whole=lambda _o: False
        )
        tokens = Counter[int]()
        for org in picked:
            tokens[org] += cost[org]
        fair.charge(Counter(picked), tokens, estimate)
        fair.count(len(picked), sum(tokens.values()))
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


def test_a_pick_keeps_each_orgs_order_and_starts_after_the_org_it_served_last() -> None:
    fair = Fair()
    queued = {1: ["1a", "1b", "1c"], 2: ["2a", "2b"]}
    picked = fair.pick(queued, {}, quantum=10, estimate=10, limit=3, whole=lambda _o: False)
    assert picked == ["1a", "2a", "1b"] and fair.last == 1
    rest = {1: ["1c"], 2: ["2b"]}
    assert fair.pick(rest, {}, quantum=10, estimate=10, limit=1, whole=lambda _o: False) == ["2b"]
    # An org whose every queued chunk was taken keeps no deficit.
    fair.pick({1: ["1c"]}, {}, quantum=100, estimate=10, limit=5, whole=lambda _o: True)
    assert 1 not in fair.deficits


# -- the drain, over fakes -----------------------------------------------------------------


class _Base:
    """The served embedder: a call per `embed_many`, a token a word."""

    model_name = "m"
    dim = 8
    max_input_tokens = None

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.down = False

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise ProviderUnavailableError("the embedder did not answer", model="m")
        self.calls.append(list(texts))
        return [[float(len(t)), 1.0, -1.0, 0.5, 2.0, 0.0, 1.0, 1.0] for t in texts]

    def count_tokens(self, text: str) -> int:
        return len(text.split())


class _World:
    """One shard's queue, heads and segments, the orgs' keys, and what the writer landed."""

    def __init__(self) -> None:
        self.queue: dict[RowKey, tuple[str, str, datetime]] = {}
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
        self.key_reads: list[set[tuple[str, str, uuid.UUID, int]]] = []
        self.submitted: list[tuple[str, list[Embedded]]] = []
        # Versions the writer finds ended when the vectors reach it.
        self.ended_at_landing: set[VersionKey] = set()
        self.clock = itertools.count()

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
    ) -> VersionKey:
        """A version of `texts`, one chunk each, queued under `models` (the namespace's)."""
        entry = self.entries[org, namespace]
        version: VersionKey = (entry.org_id, entry.ns_id, cs.doc_address(uri), next(self.clock) + 1)
        source = cs.SourceKey(b"s" * 32)
        source_id = uuid.UUID(int=entry.ns_id)
        self.keys[org, namespace, source_id, 1] = source
        document = cs.new_document_key()
        wrap_key, _ = cs.subkeys(source)
        at, segments = 0, []
        for i, text in enumerate(texts):
            segments.append(Segment(i, len(texts), at, at + len(text), text))
            at += len(text)
        rows = sg.seal(segments, document, *version, [f"ctx {uri}"] * len(texts))
        wrapped = cs.wrap(wrap_key, document).hex()
        self.sealed[version] = [
            {**r, "source_id": source_id, "key_no": 1, "wrapped_key": wrapped} for r in rows
        ]
        self.texts[version] = [embedding_text(f"ctx {uri}", t) for t in texts]
        self.documents[version] = document
        if head is not None:
            self.heads[version] = head
        queued_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=version[3])
        for chunk in range(len(texts)):
            for model in models if models is not None else entry.models:
                self.queue[(*version, chunk, model)] = (org, namespace, queued_at)
        return version

    # store

    def _chunks(self, skip_orgs: Iterable[str], skip_models: Iterable[str]) -> list[Queued]:
        skipped = set(skip_orgs)
        chunks: dict[ChunkKey, list[str]] = {}
        for row, (org, _ns, _at) in self.queue.items():
            if org not in skipped and row[5] not in skip_models:
                chunks.setdefault(row[:5], []).append(row[5])
        found = []
        for key, models in chunks.items():
            org, namespace, at = self.queue[(*key, models[0])]
            found.append(Queued(key, org, namespace, tuple(sorted(models)), at))
        return sorted(found, key=lambda q: (q.org_id, -q.queued_at.timestamp(), q.key))

    async def queued_orgs(
        self,
        _client: Any,
        *,
        refused: Iterable[str],
        skip_models: Iterable[str],
        after: int,
        limit: int,
    ) -> list[int]:
        read: dict[str, Any] = {"refused": set(refused), "skip_models": set(skip_models)}
        found = self._chunks(read["refused"], skip_models)
        read["orgs"] = sorted({q.org_id for q in found}, key=lambda o: (o <= after, o))[:limit]
        read["taken"] = {}
        self.reads.append(read)
        return list(read["orgs"])

    async def queued(
        self, _client: Any, org_id: int, *, skip_models: Iterable[str], limit: int
    ) -> list[Queued]:
        found = [q for q in self._chunks((), skip_models) if q.org_id == org_id][:limit]
        self.reads[-1]["taken"][org_id] = (limit, len(found))
        return found

    async def versions(
        self, _client: Any, keys: Iterable[VersionKey]
    ) -> dict[VersionKey, list[dict[str, Any]]]:
        out = {}
        for key in keys:
            if key not in self.heads:
                continue
            live = self.heads[key] == "live"
            out[key] = [
                {
                    **r,
                    "state": self.heads[key],
                    "enc": r["enc"] if live else b"",
                    "wrapped_key": r["wrapped_key"] if live else "",
                }
                for r in self.sealed[key]
            ]
        return out

    async def settle(self, _client: Any, rows: Sequence[RowKey]) -> None:
        for row in rows:
            self.queue.pop(row, None)

    async def meter(self, _client: Any, rows: Sequence[dict[str, Any]]) -> None:
        self.metering += rows

    async def spent(self, _client: Any, org_id: int, _since: datetime) -> int:
        return sum(
            r["value"]
            for r in self.metering
            if r["org_id"] == org_id and r["metric"].startswith("embedding_tokens:")
        )

    # keys, directory, writer

    async def read_org_keys(
        self, _conn: Any, refs: Iterable[tuple[str, str, uuid.UUID, int]]
    ) -> dict[tuple[str, str, uuid.UUID, int], cs.SourceKey]:
        wanted = set(refs)
        self.key_reads.append(wanted)
        return {r: self.keys[r] for r in wanted if r in self.keys}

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
def world(monkeypatch: pytest.MonkeyPatch, base: _Base) -> Iterator[_World]:
    w = _World()
    for name in ("queued_orgs", "queued", "versions", "settle", "meter", "spent"):
        monkeypatch.setattr(store, name, getattr(w, name))
    monkeypatch.setattr(source_keys, "read_org_keys", w.read_org_keys)
    monkeypatch.setattr(content_directory, "resolve", w.resolve)
    monkeypatch.setattr(content_directory, "forget", w.forget)
    monkeypatch.setattr(content_writer, "submit_vectors", w.submit)

    async def client(_shard: int) -> object:
        return object()

    async def org_shards(_org: str) -> tuple[int, list[int]]:
        return 7, [1]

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

    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(content_directory, "org_shards", org_shards)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(embed_drain, "content_embedder", embedder)
    embed_drain._fair.clear()
    embed_drain._cannot.clear()
    embed_drain._spend.clear()
    yield w
    embed_controls.clear_controls("globex")


async def test_each_chunk_is_sent_once_and_lands_under_both_models_of_a_switch_in_one_call(
    world: _World, base: _Base
) -> None:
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
    # The tokens it sent, by namespace and provider model; a landed vector's count is the
    # writer's.
    [tokens] = world.metering
    assert (tokens["metric"], tokens["value"], tokens["ns_id"], tokens["namespace"]) == (
        store.tokens_metric("m"),
        9,
        11,
        "team",
    )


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


async def test_a_vector_the_writer_drops_takes_its_count_back(world: _World) -> None:
    world.place(ACME, "team", 11, SERVING)
    version = world.write("acme", "team", "doc://a", ["words"])
    world.ended_at_landing.add(version)
    result = await embed_drain.drain([1])
    assert (result.landed, result.dropped) == (0, 1)
    assert world.queue == {}
    assert world.counted(unembedded_metric(SERVING)) == -1


async def test_a_batch_takes_each_orgs_newest_chunks_and_reads_its_keys_in_one_statement(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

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


async def test_a_read_takes_an_even_share_of_each_of_the_next_orgs_at_least_a_batch(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "content_embed_drain_batch_chunks", 2)
    monkeypatch.setattr(settings, "content_embed_drain_read_chunks", 4)
    for (org, org_id), ns_id in ((ACME, 11), (GLOBEX, 12), (INITECH, 13)):
        world.place((org, org_id), "team", ns_id, SERVING)
        world.write(org, "team", f"doc://{org}", ["a", "b", "c"])
    await embed_drain.drain([1])
    assert world.queue == {}
    # A read holds 4 chunks: of the 2 orgs it holds a batch of, an even share each, from the
    # org after the one the round-robin served last.
    first, second, *_ = world.reads
    assert first["orgs"] == [7, 8] and first["taken"] == {7: (2, 2), 8: (2, 2)}
    assert second["orgs"][0] == 9
    # A lone org's read holds 4 of its chunks.
    world.reads.clear()
    world.write("acme", "team", "doc://more", ["d", "e", "f", "g", "h"])
    await embed_drain.drain([1])
    assert [r["taken"] for r in world.reads] == [{7: (4, 4)}, {7: (4, 1)}, {}]


async def test_a_model_this_process_cannot_embed_with_holds_no_other_chunk_back(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING, CANNOT)
    world.write("acme", "team", "doc://a", ["words"])
    result = await embed_drain.drain([1])
    assert result.landed == 1
    # Its row stays for a process that can embed with it, and later reads leave it out.
    assert [k[5] for k in world.queue] == [CANNOT]
    assert world.reads[-1]["skip_models"] == {CANNOT}
    assert [v.model for _, vs in world.submitted for v in vs] == [SERVING]


async def test_a_queued_model_the_namespace_no_longer_embeds_with_is_deleted_unsent(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"], models=["prefix:4:retired"])
    result = await embed_drain.drain([1])
    assert result.embedded == 0 and base.calls == [] and world.queue == {}
    assert world.metering == []
    # Decided on the org's rows read again, not on this process's cache.
    assert world.forgotten == ["acme"]


async def test_a_model_a_cached_row_does_not_name_is_checked_against_a_fresh_read(
    world: _World, base: _Base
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


async def test_a_chunk_whose_writers_batch_is_still_landing_waits_and_ends_the_turn(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"], head=None)
    result = await embed_drain.drain([1])
    assert result.embedded == 0 and len(world.queue) == 1
    # One read: a read none of whose chunks moved is left to the next pass.
    assert len(world.reads) == 1


async def test_an_embedder_that_fails_ends_the_pass_with_every_row_queued(
    world: _World, base: _Base
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"])
    base.down = True
    result = await embed_drain.drain([1, 2])
    assert result.batches == 0 and len(world.queue) == 1 and world.metering == []
    assert len(world.reads) == 1
    base.down = False
    assert (await embed_drain.drain([1])).landed == 1 and world.queue == {}


async def test_an_org_whose_model_calls_are_held_waits_while_the_others_drain(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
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
    # Every model of acme's chunk stays queued, and the turn ends at the read that moved
    # nothing.
    assert sorted(k[5] for k in world.queue if k[0] == 7) == [NEW, SERVING]
    assert len(world.reads) == 2


async def test_an_org_past_its_daily_budget_waits_while_the_others_drain(
    world: _World, base: _Base
) -> None:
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
    second = await embed_drain.drain([1])
    assert second.landed == 1 and [k[0] for k in world.queue] == [8]
    assert "globex" in world.reads[-1]["refused"]


async def test_a_shard_another_process_drains_is_passed_over(
    world: _World, base: _Base, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.place(ACME, "team", 11, SERVING)
    world.write("acme", "team", "doc://a", ["words"])

    @contextlib.asynccontextmanager
    async def busy(name: str, *, ttl_s: float) -> AsyncIterator[object]:
        raise leases.LeaseBusy(name)
        yield object()

    monkeypatch.setattr(leases, "cluster_lease", busy)
    assert (await embed_drain.drain([1])).batches == 0 and len(world.queue) == 1
