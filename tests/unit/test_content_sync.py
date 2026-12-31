"""The sync of a source in a content namespace (server/knowledge/app/content_sync.py,
docs/architecture/content-shards.md#backpressure): an org's embedding backlog in hours of
its share of the drain, the pause its embedding or extraction backlog past its bound, or a
backlog that cannot be read, puts on its turns, recorded on each source and dropped by the
next turn that runs, and its turn slots; a source in any other namespace keeps the sync as
it is, with no slot and no pause, and a pass never pauses a mirrored source. The sync pass
runs over the in-memory world of test_knowledge_source_sync.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from collections.abc import AsyncIterator, Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import content_directory, embed_controls, leases, pg
from server.knowledge.app import content_sync, embed_drain, source_sync
from server.knowledge.domain import content_backpressure as bp
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import embed_queue, pg_jobs
from server.knowledge.store.ingestions import Lane
from server.settings import settings
from tests.unit.test_knowledge_source_sync import (
    DOCS,
    NS,
    ORG,
    _ask,
    _detail,
    _file,
    _listings,
    _request_worker,
    _source,
    _uri,
    _World,
)
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

REV1 = "2026-01-01T00:00:00.000Z"
# The backlog reads' clock, and a drain pass: the least time a shard's rate is read over.
NOW = datetime(2026, 3, 4, 10, 0, tzinfo=UTC)
PASS_S = 300
MODEL = "prefix:4:m"
# A model of another served embedder, which the settings `backlogs` sets refuse.
CANNOT = "prefix:4:other"
EMBEDDING = bp.Pause(bp.EMBEDDING, math.inf, 6.0)
EXTRACTION = bp.Pause(bp.EXTRACTION, 3.5, 1.0)


def _at(minutes: float) -> datetime:
    """`NOW` in naive UTC, `minutes` on from it (back from it when negative)."""
    return NOW.replace(tzinfo=None) + timedelta(minutes=minutes)


def test_the_embedding_backlog_is_the_queue_over_the_rows_the_drain_settled_an_hour() -> None:
    now = _at(0)
    assert bp.backlog_hours([], now, PASS_S) == 0.0
    # 600 rows queued for three hours, 400 settled over the last hour: 1.5 hours.
    assert bp.backlog_hours([(600, 400, _at(-180))], now, PASS_S) == pytest.approx(1.5)
    # Each shard at its own rate: 600 an hour on both, the second's over its half hour.
    shards = [(600, 600, _at(-180)), (300, 300, _at(-30))]
    assert bp.backlog_hours(shards, now, PASS_S) == pytest.approx(0.75)
    # A shard read over less than a drain pass is left out, whatever it holds.
    shards = [(600, 600, _at(-180)), (10_000, 0, _at(-4))]
    assert bp.backlog_hours(shards, now, PASS_S) == pytest.approx(1.0)
    assert bp.backlog_hours([(10_000, 0, _at(-4))], now, PASS_S) == 0.0
    # Rows the drain settles none of take forever.
    assert math.isinf(bp.backlog_hours([(5, 0, _at(-10))], now, PASS_S))


def test_a_backlog_counts_the_minutes_since_its_oldest_row_an_hour_back_at_most() -> None:
    now = _at(0.5)
    assert bp.read_from(now) == _at(-60)
    assert bp.counted_from(_at(-10), now) == _at(-10)
    assert bp.counted_from(_at(-10) + timedelta(seconds=10), now) == _at(-9)
    assert bp.counted_from(_at(-180), now) == _at(-60)
    # A bulk import queued at 9:50, drained at 100 rows a second: at 10:00:30 its 630 s
    # settled 63,000 of its 1,500,000 rows, whatever the drain settled before it began.
    found = bp.backlog_hours([(1_437_000, 63_000, _at(-10))], now, PASS_S)
    assert found == pytest.approx(1_437_000 / 100 / 3600)
    # Ten minutes on, the same rate reads the same: no step at the hour.
    found = bp.backlog_hours([(1_377_000, 123_000, _at(-10))], _at(10.5), PASS_S)
    assert found == pytest.approx(1_377_000 / 100 / 3600)


def test_a_namespace_serving_a_model_this_process_cannot_embed_is_judged_by_its_writes() -> None:
    """Its rows under that model wait for the switch's flip, which no pause brings sooner:
    its backlog is the rows the writer queued under the model it switches to, each beside
    one under the serving model, and none without a switch to a model this process
    embeds."""

    def refusal(model: str) -> str | None:
        return "another served model" if model.endswith(":other") else None

    assert bp.backlog_models((MODEL,), (), refusal) == bp.BacklogModels(MODEL, None)
    assert bp.backlog_models((MODEL, CANNOT), (), refusal) == bp.BacklogModels(MODEL, None)
    assert bp.backlog_models((CANNOT, MODEL), (), refusal) == bp.BacklogModels(MODEL, CANNOT)
    # Waiting for its switch, deleting the new model's old space, or switching to another
    # model this process cannot embed.
    assert bp.backlog_models((CANNOT,), (), refusal) is None
    assert bp.backlog_models((CANNOT, MODEL), (MODEL,), refusal) is None
    assert bp.backlog_models((CANNOT, "prefix:2:other"), (), refusal) is None
    assert bp.backlog_models((), (), refusal) is None


def test_a_pause_records_an_unbounded_backlog_as_none() -> None:
    assert EMBEDDING.stored("2026-01-02T00:00:00+00:00") == {
        "reason": "embedding_backlog",
        "backlog_hours": None,
        "bound_hours": 6.0,
        "since": "2026-01-02T00:00:00+00:00",
    }
    assert EXTRACTION.stored("t")["backlog_hours"] == 3.5


class _Backlogs:
    """What the backlog reads answer: each lane's oldest open job by org, each org's shards
    and their queue and drain counts and tokens spent today."""

    def __init__(self) -> None:
        self.oldest: dict[Lane, dict[str, datetime]] = {Lane.INGEST: {}, Lane.TRANSCRIBE: {}}
        self.shards: dict[str, tuple[int | None, list[int]]] = {}
        self.counts: dict[tuple[int, int], embed_queue.Backlog] = {}
        self.spend: dict[tuple[int, int], int] = {}
        # The models and retired models of the namespace on each org's shard, by (org,
        # shard): serving MODEL alone where none is named.
        self.models: dict[tuple[str, int], tuple[tuple[str, ...], tuple[str, ...]]] = {}
        # The orgs whose shards were looked up, and the org id and first minute of each
        # queue read, and the backlog rows it asked for.
        self.reads: list[str] = []
        self.queues: list[tuple[int, datetime]] = []
        self.counted: list[dict[int, bp.BacklogModels]] = []
        # The orgs each extraction read named, the orgs whose shard reads fail and the org
        # ids whose spend reads do.
        self.lane_orgs: list[list[str]] = []
        self.failing: set[str] = set()
        self.spend_failing: set[int] = set()
        self.lanes_fail = False

    async def oldest_open(
        self, lane: Lane, *, refused: Any, orgs: Collection[str]
    ) -> dict[tuple[str, str], datetime]:
        if self.lanes_fail:
            raise OSError("the jobs table is unreachable")
        self.lane_orgs.append(sorted(orgs))
        return {("pdf", org): at for org, at in self.oldest[lane].items() if org in orgs}

    def _shards(self, org: str) -> tuple[int | None, list[int]]:
        if org in self.failing:
            raise TimeoutError("a shard of the org did not answer")
        return self.shards.get(org, (None, []))

    async def org_places(self, org: str) -> tuple[int | None, dict[int, list[int]]]:
        # One namespace on each shard, its id the shard's.
        org_id, shards = self._shards(org)
        return org_id, {shard: [shard] for shard in shards}

    async def org_models(
        self, org: str
    ) -> tuple[int | None, dict[int, list[content_directory.NamespaceModels]]]:
        self.reads.append(org)
        org_id, shards = self._shards(org)
        return org_id, {
            shard: [(shard, *self.models.get((org, shard), ((MODEL,), ())))] for shard in shards
        }

    async def writer_client(self, shard: int) -> int:
        return shard

    async def backlog(
        self, client: int, org_id: int, counted: Mapping[int, bp.BacklogModels], since: datetime
    ) -> embed_queue.Backlog:
        self.queues.append((org_id, since))
        self.counted.append(dict(counted))
        return self.counts.get((client, org_id), embed_queue.Backlog(0, 0))

    async def spent(self, client: int, org_id: int, ns_ids: Collection[int], day: datetime) -> int:
        if org_id in self.spend_failing:
            raise TimeoutError("the shard did not answer the spend read")
        return self.spend.get((client, org_id), 0)


@pytest.fixture
def backlogs(monkeypatch: pytest.MonkeyPatch) -> _Backlogs:
    b = _Backlogs()
    monkeypatch.setattr(pg_jobs, "oldest_open", b.oldest_open)
    monkeypatch.setattr(content_directory, "org_places", b.org_places)
    monkeypatch.setattr(content_directory, "org_models", b.org_models)
    monkeypatch.setattr(content_directory, "writer_client", b.writer_client)
    monkeypatch.setattr(embed_queue, "backlog", b.backlog)
    monkeypatch.setattr(embed_queue, "spent", b.spent)
    monkeypatch.setattr(embed_controls, "_controls", {})
    embed_drain._spend.clear()
    monkeypatch.setattr(settings, "content_embed_backlog_pause_hours", 6.0)
    monkeypatch.setattr(settings, "content_extract_backlog_pause_hours", 1.0)
    monkeypatch.setattr(settings, "content_embed_drain_pass_seconds", PASS_S)
    monkeypatch.setattr(content_sync, "utc_now", lambda: NOW)
    # The served model is MODEL's, so the settings refuse CANNOT.
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "m")
    monkeypatch.setattr(settings, "embedding_dim", 8)
    monkeypatch.setattr(settings, "content_embedding_provider", "")
    return b


def _budget(org: str, tokens: int) -> None:
    embed_controls.set_controls(org, embed_controls.Controls(daily_tokens=tokens))


async def test_an_org_whose_oldest_extraction_job_waited_past_its_bound_pauses(
    backlogs: _Backlogs,
) -> None:
    backlogs.oldest[Lane.INGEST] = {"acme": _at(-30), "globex": _at(-12)}
    backlogs.oldest[Lane.TRANSCRIBE] = {"acme": _at(-120), "initech": _at(-300)}
    found = await content_sync.pauses({"acme", "globex"})
    assert list(found) == ["acme"]
    assert (found["acme"].reason, found["acme"].bound) == (bp.EXTRACTION, 1.0)
    assert found["acme"].hours == 2.0
    # Paused for its extraction backlog, its embedding backlog is not read.
    assert backlogs.reads == ["globex"]
    # Each lane's read names the orgs it asks for.
    assert backlogs.lane_orgs == [["acme", "globex"], ["acme", "globex"]]


async def test_an_org_whose_embedding_backlog_passes_its_bound_pauses_unless_its_budget_is_spent(
    backlogs: _Backlogs,
) -> None:
    backlogs.shards = {"acme": (7, [1, 2]), "globex": (8, [1]), "initech": (9, [2])}
    # acme: 9,000 rows on two shards at 1,200 settled an hour, 7.5 hours.
    backlogs.counts[1, 7] = embed_queue.Backlog(5_000, 1_000, _at(-120))
    backlogs.counts[2, 7] = embed_queue.Backlog(4_000, 200, _at(-120))
    # globex: rows the drain settled none of, while its daily budget is spent.
    backlogs.counts[1, 8] = embed_queue.Backlog(50, 0, _at(-60))
    _budget("globex", 100)
    backlogs.spend[1, 8] = 100
    # initech: 100 rows at 1,000 an hour, its budget not spent.
    backlogs.counts[2, 9] = embed_queue.Backlog(100, 1_000, _at(-120))
    _budget("initech", 100)
    found = await content_sync.pauses({"acme", "globex", "initech"})
    assert list(found) == ["acme"]
    assert (found["acme"].reason, found["acme"].bound) == (bp.EMBEDDING, 6.0)
    assert found["acme"].hours == pytest.approx(7.5)
    # globex's queue is not read; each read sums the minutes from an hour back, of the rows
    # under each namespace's serving model.
    assert backlogs.queues == [(7, _at(-60)), (7, _at(-60)), (9, _at(-60))]
    served = bp.BacklogModels(MODEL)
    assert backlogs.counted == [{1: served}, {2: served}, {2: served}]
    # Unbounded: the drain settles none of an org's rows with its budget left.
    embed_controls.clear_controls("globex")
    assert math.isinf((await content_sync.pauses({"globex"}))["globex"].hours)
    # An org with no namespace placed has no backlog.
    assert await content_sync.pauses({"hooli"}) == {}
    assert await content_sync.pauses(()) == {}


async def test_an_embedding_backlog_counts_the_rows_settled_since_its_oldest_queued_row(
    backlogs: _Backlogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Just past the hour: a bulk import queued at 9:50 and drained at 100 rows a second has
    # 1,437,000 rows left, 3.99 hours, under the bound, whatever the drain settled before it
    # began. The other shard's rows, queued two minutes ago, are not judged yet.
    monkeypatch.setattr(content_sync, "utc_now", lambda: NOW + timedelta(seconds=30))
    backlogs.shards = {"acme": (7, [1, 2])}
    backlogs.counts[1, 7] = embed_queue.Backlog(1_437_000, 63_000, _at(-10))
    backlogs.counts[2, 7] = embed_queue.Backlog(800_000, 0, _at(-2))
    assert await content_sync.pauses({"acme"}) == {}
    assert await content_sync._embedding_backlog("acme") == pytest.approx(3.99, abs=0.01)
    # Six minutes after they were queued, still unsettled, they count at no rate: 2,216,000
    # rows at 100 a second, 6.16 hours.
    monkeypatch.setattr(content_sync, "utc_now", lambda: NOW + timedelta(minutes=4))
    backlogs.counts[1, 7] = embed_queue.Backlog(1_416_000, 84_000, _at(-10))
    found = await content_sync.pauses({"acme"})
    assert found["acme"].hours == pytest.approx(2_216_000 / 100 / 3600)


async def test_a_switch_from_a_model_this_process_cannot_embed_is_judged_by_the_writes(
    backlogs: _Backlogs,
) -> None:
    """The rows under the serving model wait for the switch's flip: the read asks for the
    rows the writer queued under the new model, and the shard of a namespace waiting for its
    switch is not read."""
    backlogs.shards = {"acme": (7, [1, 2])}
    backlogs.models["acme", 1] = ((CANNOT, MODEL), ())
    backlogs.models["acme", 2] = ((CANNOT,), ())
    backlogs.counts[1, 7] = embed_queue.Backlog(100, 1_000, _at(-120))
    assert await content_sync.pauses({"acme"}) == {}
    assert backlogs.counted == [{1: bp.BacklogModels(MODEL, CANNOT)}]
    # Its writes settled none of: unbounded, as for any backlog.
    backlogs.counts[1, 7] = embed_queue.Backlog(100, 0, _at(-120))
    assert math.isinf((await content_sync.pauses({"acme"}))["acme"].hours)


async def test_an_unread_backlog_pauses_its_org_alone(backlogs: _Backlogs) -> None:
    backlogs.shards = {"acme": (7, [1]), "globex": (8, [1]), "initech": (9, [1])}
    backlogs.failing = {"acme"}
    found = await content_sync.pauses({"acme", "globex"})
    assert list(found) == ["acme"]
    assert (found["acme"].reason, found["acme"].bound) == (bp.UNREAD, 6.0)
    assert math.isinf(found["acme"].hours) and backlogs.reads == ["acme", "globex"]
    # A daily budget whose spend is unread: its org waits too, as for an unread backlog,
    # while the drain counts that spend as spent.
    _budget("initech", 1_000)
    backlogs.spend_failing = {9}
    found = await content_sync.pauses({"globex", "initech"})
    assert {o: p.reason for o, p in found.items()} == {"initech": bp.UNREAD}
    assert backlogs.queues == [(8, _at(-60)), (8, _at(-60))]
    assert await embed_drain._over_budget("initech")
    # The extraction lanes unread: every org waits.
    backlogs.lanes_fail = True
    found = await content_sync.pauses({"acme", "globex"})
    assert {o: p.reason for o, p in found.items()} == {"acme": bp.UNREAD, "globex": bp.UNREAD}


def test_an_unread_backlog_holds_no_source_of_another_org_or_namespace(
    world: _World, backlogs: _Backlogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard that does not answer pauses its org's sources in content namespaces; the
    pass goes on, and a source outside them turns as it did."""
    world.sources = [_source(), _source("specs", namespace="content-ns")]

    async def placed(sources: Iterable[KnowledgeSource]) -> set[tuple[str, str]]:
        return {(s.org, s.namespace) for s in sources} & {(ORG, "content-ns")}

    monkeypatch.setattr(content_sync, "placed", placed)
    backlogs.failing = {ORG}
    _feed(world)
    world.files = [_file("doc1", DOCS, REV1)]
    result = asyncio.run(source_sync.run_sync(content_gate=content_sync))
    assert (result.synced, result.changed, result.paused) == (1, 1, 1)
    assert _detail(world, "specs")[bp.PAUSE_KEY]["reason"] == bp.UNREAD
    assert bp.PAUSE_KEY not in _detail(world)


async def test_a_mirrored_source_in_a_paused_org_is_not_paused() -> None:
    gate = _Gate(placed={(ORG, NS)})
    gate.paused[ORG] = EMBEDDING
    mirrored = _source("people", access=MIRRORED_ACCESS)
    assert source_sync._mirrored(mirrored)
    run = source_sync.Pass(
        budget=source_sync._budget(), left=10, leg_time=source_sync.LegTime(0), content_gate=gate
    )
    result = source_sync.PassResult()
    kept = await source_sync._unpaused([mirrored], run, {}, result)
    assert kept == [mirrored] and result.paused == 0
    assert run.content == {(ORG, NS)} and gate.reads == []


async def test_a_turn_slot_is_one_of_the_orgs_leases_and_none_while_every_one_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: set[str] = set()
    taken: list[tuple[str, float]] = []

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float) -> AsyncIterator[object]:
        if name in held:
            raise leases.LeaseBusy(name)
        held.add(name)
        taken.append((name, ttl_s))
        try:
            yield object()
        finally:
            held.discard(name)

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(settings, "content_sync_org_turns", 2)
    async with content_sync.turn_slot("acme") as first:
        async with content_sync.turn_slot("acme") as second:
            async with content_sync.turn_slot("acme") as third:
                assert (first, second, third) == (True, True, False)
                assert held == {"content-turn-slot:acme:0", "content-turn-slot:acme:1"}
            # Another org's slots are its own.
            async with content_sync.turn_slot("globex") as other:
                assert other
    assert held == set()
    assert {ttl for _, ttl in taken} == {content_sync.TURN_LEASE_TTL_S}
    async with content_sync.turn_slot("acme") as again:
        assert again


async def test_no_namespace_is_a_content_namespace_outside_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(*a: Any) -> list[Any]:
        raise AssertionError("no statement outside the Postgres authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", fetch)
    assert await content_directory.placed([("acme", "docs")]) == set()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await content_directory.placed([]) == set()


class _Gate:
    """A content gate over the world: the namespaces it places, the orgs it pauses and how
    many turn slots each org has, with each backlog read and each slot taken."""

    def __init__(self, placed: Collection[tuple[str, str]] = (), slots: int = 1) -> None:
        self.namespaces = set(placed)
        self.paused: dict[str, bp.Pause] = {}
        self.slots = slots
        self.held: dict[str, int] = {}
        self.taken: list[str] = []
        self.reads: list[list[str]] = []

    async def placed(self, sources: Iterable[KnowledgeSource]) -> set[tuple[str, str]]:
        return {(s.org, s.namespace) for s in sources} & self.namespaces

    async def pauses(self, orgs: Collection[str]) -> dict[str, bp.Pause]:
        self.reads.append(sorted(orgs))
        return {o: p for o, p in self.paused.items() if o in orgs}

    @contextlib.asynccontextmanager
    async def turn_slot(self, org: str) -> AsyncIterator[bool]:
        if self.held.get(org, 0) >= self.slots:
            yield False
            return
        self.held[org] = self.held.get(org, 0) + 1
        self.taken.append(org)
        try:
            yield True
        finally:
            self.held[org] -= 1


def test_a_source_outside_a_content_namespace_keeps_its_sync(world: _World) -> None:
    gate = _Gate(placed={(ORG, "another-namespace")})
    world.files = [_file("doc1", DOCS, REV1)]
    first = asyncio.run(source_sync.run_sync(content_gate=gate))
    world.files.append(_file("doc2", DOCS, "2026-01-05T00:00:00.000Z"))
    second = asyncio.run(source_sync.run_sync(content_gate=gate))
    assert (first.synced, first.changed, second.synced, second.changed) == (1, 1, 1, 1)
    # Its listing as before, by modification time, with no turn slot and no backlog read.
    assert f"modifiedTime > '{REV1}'" in _listings(world)[-1]
    assert not any("/changes" in r.url.path for r in world.requests)
    assert (gate.taken, gate.reads) == ([], [])
    assert (first.paused, second.paused) == (0, 0)
    assert bp.PAUSE_KEY not in _detail(world)


def _feed(world: _World) -> None:
    """The change list's start token, and an empty list from it."""
    import httpx

    world.file_answers["startPageToken"] = httpx.Response(200, json={"startPageToken": "t1"})
    world.file_answers["changes"] = httpx.Response(
        200, json={"changes": [], "newStartPageToken": "t1"}
    )


def test_a_paused_source_does_not_turn_and_records_why_until_a_turn_runs(world: _World) -> None:
    gate = _Gate(placed={(ORG, NS)})
    gate.paused[ORG] = EMBEDDING
    _feed(world)
    world.files = [_file("doc1", DOCS, REV1)]
    paused = asyncio.run(source_sync.run_sync(content_gate=gate))
    assert (paused.synced, paused.paused, world.upserts, _listings(world)) == (0, 1, [], [])
    assert paused.left_to_others == {source_sync._cursor_of(world.sources[0])}
    recorded = _detail(world)[bp.PAUSE_KEY]
    assert {k: recorded[k] for k in ("reason", "backlog_hours", "bound_hours")} == {
        "reason": "embedding_backlog",
        "backlog_hours": None,
        "bound_hours": 6.0,
    }
    assert gate.reads == [[ORG]] and gate.taken == []
    # The same pause again is not written again.
    writes = json.dumps(world.states)
    asyncio.run(source_sync.run_sync(content_gate=gate))
    assert json.dumps(world.states) == writes
    # Another backlog is.
    gate.paused[ORG] = EXTRACTION
    asyncio.run(source_sync.run_sync(content_gate=gate))
    assert _detail(world)[bp.PAUSE_KEY]["reason"] == "extraction_backlog"
    # Once the backlog is under its bound the turn runs, in a turn slot, and drops it.
    gate.paused.clear()
    ran = asyncio.run(source_sync.run_sync(content_gate=gate))
    assert (ran.synced, ran.changed, ran.paused) == (1, 1, 0)
    assert gate.taken == [ORG]
    assert bp.PAUSE_KEY not in _detail(world)


def test_a_source_whose_org_holds_every_turn_slot_waits_for_a_later_pass(world: _World) -> None:
    gate = _Gate(placed={(ORG, NS)}, slots=0)
    _feed(world)
    world.files = [_file("doc1", DOCS, REV1)]
    waited = asyncio.run(source_sync.run_sync(content_gate=gate))
    assert (waited.synced, waited.failed, world.upserts, _listings(world)) == (0, 0, [], [])
    assert len(waited.left_to_others) == 1
    assert "decks" not in world.states
    gate.slots = 1
    ran = asyncio.run(source_sync.run_sync(content_gate=gate))
    assert (ran.synced, ran.changed) == (1, 1)


@pytest.mark.parametrize("content", [True, False])
def test_a_source_in_a_content_namespace_is_not_held_to_the_source_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch, content: bool
) -> None:
    """Its org's quotas hold the documents of a source in a content namespace
    (docs/architecture/content-shards.md#quotas): its turn writes past
    `knowledge_source_max_documents`, and a source in another namespace, under the same
    gate, stops at it."""
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 1)
    gate = _Gate(placed={(ORG, NS if content else "another-namespace")})
    _feed(world)
    world.files = [
        _file("doc1", DOCS, "2026-01-02T00:00:00.000Z"),
        _file("doc2", DOCS, REV1),
    ]
    asyncio.run(source_sync.run_sync(content_gate=gate))
    written = [_uri("doc1"), _uri("doc2")] if content else [_uri("doc1")]
    assert sorted(world.docs) == written
    assert gate.taken == ([ORG] if content else [])


def _gate_module(monkeypatch: pytest.MonkeyPatch, gate: _Gate) -> None:
    """`content_sync`, which the request worker passes, answering as `gate` does."""
    for name in ("placed", "pauses", "turn_slot"):
        monkeypatch.setattr(content_sync, name, getattr(gate, name))


@pytest.mark.parametrize("why", ["paused", "slots_held"])
def test_a_prompt_turn_does_not_start_while_its_org_is_paused_or_holds_every_slot(
    world: _World, request_markers: Any, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    prompt_pass = _request_worker(world, monkeypatch)
    gate = _Gate(placed={(ORG, NS)}, slots=0 if why == "slots_held" else 1)
    if why == "paused":
        gate.paused[ORG] = EMBEDDING
    _gate_module(monkeypatch, gate)
    _feed(world)
    world.files = [_file("doc1", DOCS, REV1)]
    _ask(world, request_markers)
    result = prompt_pass()
    assert (result.synced, world.upserts, _listings(world)) == (0, [], [])
    # Its marker stays, tried again after a request gap.
    assert request_markers.pending[(ORG, NS, "decks")]
    assert gate.taken == []


async def test_a_prompt_pass_reads_each_placement_and_backlog_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = _Gate(placed={(ORG, NS)})
    gate.paused[ORG] = EMBEDDING
    placed: list[list[str]] = []
    real = gate.placed

    async def counted(sources: Iterable[KnowledgeSource]) -> set[tuple[str, str]]:
        found = list(sources)
        placed.append([s.name for s in found])
        return await real(found)

    monkeypatch.setattr(gate, "placed", counted)
    run = source_sync.Pass(
        budget=source_sync._budget(),
        left=10,
        leg_time=source_sync.LegTime(0),
        prompt=True,
        content_gate=gate,
    )
    for name in ("decks", "specs", "decks"):
        # As the request worker builds it from a marker (`source_requests._serve`).
        marked = KnowledgeSource(org=ORG, namespace=NS, name=name, kind="", source_id="")
        with pytest.raises(source_sync.NoPromptTurn):
            await source_sync._sync_one(marked, run, source_sync.PassResult(), lease_wait_s=0)
    assert placed == [["decks"]] and gate.reads == [[ORG]]


async def test_the_sync_and_request_workers_pass_the_content_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_requests
    from server.knowledge.workers import source_sync as sync_worker

    gates: list[Any] = []

    async def run_sync(**kw: Any) -> source_sync.PassResult:
        gates.append(kw.get("content_gate"))
        return source_sync.PassResult()

    async def serve(marker: Any, run: source_sync.Pass, *a: Any) -> None:
        gates.append(run.content_gate)

    async def page(after: Any) -> list[tuple[str, str, str]]:
        return [(ORG, NS, "decks")]

    async def nothing(**kw: Any) -> None:
        return None

    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(sync_worker, "run_sync", run_sync)
    monkeypatch.setattr(sync_worker.pg, "enabled", lambda: False)
    await sync_worker.run_pass()
    monkeypatch.setattr(source_requests, "_serve", serve)
    monkeypatch.setattr(source_requests.markers, "page", page)
    monkeypatch.setattr(source_requests.org_registry, "work_refused", none_refused)
    monkeypatch.setattr(source_requests.repo_registry, "refresh_db_repos", nothing)
    monkeypatch.setattr(source_requests, "require_registry_read", lambda: None)
    await source_requests.run_once()
    assert gates == [content_sync, content_sync]
