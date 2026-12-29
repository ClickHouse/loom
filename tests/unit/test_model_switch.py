"""A content namespace's change of embedding model (server/knowledge/app/model_switch.py,
docs/architecture/content-shards.md#a-change-of-model), over a fake directory and fake
shards that answer the store's statements by their markers: the directory names both models
while the new space lacks a live chunk the serving one holds, a chunk is queued under both
and writes between steps do not keep a switch open, the flip names the new model alone and
deletes the old model's space of that namespace only, a step follows the row and never this
process's content model, a boot points every switching row at the configured model, each
step that frees a switch starts the next, a `metering` count that drifted holds no switch
open, two steps at once write the flip's count once, a chunk outside its org's embedding cap
is never queued and holds no flip, a chunk queued under a serving model this process cannot
embed is queued under the new one at the step's time, each drain pass steps every switching
namespace, and a deployment with no content namespace reads nothing.
tests/integration/test_content_vectors_shard.py runs the statements on Postgres and a
shard."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from server.core import content_directory, governance_journal, leases, org_registry, pg
from server.core.content_directory import Entry, NamespaceNotPlaced
from server.knowledge.app import embed_drain, model_switch, org_lists
from server.knowledge.store import content_vectors as store
from server.knowledge.workers import content_embed_drain
from server.settings import settings
from server.workers import pass_context

MODEL = "fake-ngram-3072"
OLD = f"prefix:512:{MODEL}"
MID = f"prefix:768:{MODEL}"
NEW = f"prefix:1024:{MODEL}"

# (ns_id, doc, content_version, chunk)
Chunk = tuple[int, int, int, int]


class _Shard:
    """One shard's rows of the tables a switch reads and deletes, by namespace and model."""

    def __init__(self) -> None:
        self.live: set[Chunk] = set()
        self.vectors: dict[str, set[Chunk]] = {}
        self.queued: dict[str, set[Chunk]] = {}
        self.codes: dict[str, set[Chunk]] = {}
        self.centres: dict[str, set[int]] = {}
        self.metering: dict[tuple[int, str], int] = {}
        self.statements: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

    def put(self, ns_id: int, chunks: int, *models: str) -> None:
        for c in range(chunks):
            row = (ns_id, 1, 1, c)
            self.live.add(row)
            for m in models:
                self.vectors.setdefault(m, set()).add(row)
                self.codes.setdefault(m, set()).add(row)
                self.centres.setdefault(m, set()).add(ns_id)

    def write(self, row: Chunk, *models: str) -> None:
        """A writer batch's chunk: live, and queued and counted under each of `models`."""
        self.live.add(row)
        for model in models:
            self.queued.setdefault(model, set()).add(row)
            self.count(row[0], model, 1)

    def embed(self, model: str) -> None:
        """The writer's drain: each queued chunk gets its vector, and `metering` its -1."""
        for row in self.queued.pop(model, set()):
            self.vectors.setdefault(model, set()).add(row)
            self.count(row[0], model, -1)

    def count(self, ns_id: int, model: str, delta: int) -> None:
        key = (ns_id, store.unembedded_metric(model))
        self.metering[key] = self.metering.get(key, 0) + delta

    def counted(self, ns_id: int, model: str) -> int:
        return self.metering.get((ns_id, store.unembedded_metric(model)), 0)

    def _missing(self, ns_id: int, model: str) -> list[Chunk]:
        have = self.vectors.get(model, set())
        return sorted(r for r in self.live if r[0] == ns_id and r not in have)

    async def query_all(
        self, sql: str, params: dict[str, Any], *, settings: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.statements.append((sql, params, settings))
        rows = self._answer(sql, params)
        # Yield, so two steps run under gather interleave between statements.
        await asyncio.sleep(0)
        return rows

    def _answer(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        ns_id = params["ns_id"]
        if "/* content:unembedded_chunks */" in sql:
            return [{"n": self.metering.get((ns_id, params["metric"]), 0)}]
        queued = self.queued.get(params["model"], set())
        if "/* content:queued_alone */" in sql:
            alone = {r for r in queued if r[0] == ns_id} - self.queued.get(params["serving"], set())
            return [{"queued": 1}] if alone else []
        assert "/* content:chunks_without_vector */" in sql
        missing = self._missing(ns_id, params["model"])
        unserved = self._missing(ns_id, params["serving"])
        serving = self.queued.get(params["serving"], set())
        return [
            {
                "behind": len(set(missing) - set(unserved)),
                "unserved": len(unserved),
                "unembedded": len(missing),
                "unqueued": len(set(missing) - (set(unserved) - serving) - queued),
                "counted_unserved": self.metering.get((ns_id, params["serving_metric"]), 0),
                "counted_unembedded": self.metering.get((ns_id, params["metric"]), 0),
            }
        ]

    async def execute(
        self,
        sql: str,
        params: dict[str, Any],
        *,
        settings: dict[str, Any] | None = None,
        dedup: bool = True,
    ) -> int:
        # As `ContentShardClient.execute` does: a delete outside its journal path raises
        # under the strict guard.
        governance_journal.observe_statement(sql, "content")
        self.statements.append((sql, params, settings))
        ns_id, model = params["ns_id"], params["model"]
        if "/* content:requeue_chunks */" in sql:
            assert dedup is False
            queued = self.queued.setdefault(model, set())
            serving = params["serving"]
            waiting = set(self._missing(ns_id, serving)) - self.queued.get(serving, set())
            new = set(self._missing(ns_id, model)) - waiting - queued
            queued |= new
            return len(new)
        assert "/* content:model_space_delete */" in sql
        table = sql.split("DELETE FROM ")[1].split()[0]
        if table == "vector_centres":
            self.centres.get(model, set()).discard(ns_id)
            return 0
        rows = {"vectors": self.vectors, "embed_queue": self.queued, "vector_codes": self.codes}
        held = rows[table].get(model, set())
        held -= {r for r in held if r[0] == ns_id}
        return 0

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "metering"
        for r in rows:
            key = (r["ns_id"], r["metric"])
            self.metering[key] = self.metering.get(key, 0) + r["value"]

    def sent(self, marker: str) -> list[tuple[str, dict[str, Any], dict[str, Any] | None]]:
        return [s for s in self.statements if marker in s[0]]

    def deleted(self) -> list[tuple[str, str, int]]:
        """(table, model, ns_id) of each delete sent."""
        return [
            (s[0].split("DELETE FROM ")[1].split()[0], s[1]["model"], s[1]["ns_id"])
            for s in self.sent("/* content:model_space_delete */")
        ]


def _switching(e: Entry) -> bool:
    return len(e.models) == 2 or bool(e.retired)


class _Directory:
    """The directory rows `set_models`, `unchanged`, `redirect_switches` and
    `start_switches` compare and write, as their statements do."""

    def __init__(self, shards: dict[int, _Shard]) -> None:
        self.rows: dict[tuple[str, str], Entry] = {}
        self.shards = shards
        self.placed_reads = 0

    def place(
        self, namespace: str, ns_id: int, *models: str, retired: tuple[str, ...] = ()
    ) -> Entry:
        entry = Entry(
            "acme",
            namespace,
            7,
            ns_id,
            content_directory.one_entry(1, 1),
            "active",
            1,
            1,
            (),
            models,
            retired,
        )
        self.rows[(entry.org, namespace)] = entry
        return entry

    def row(self, namespace: str) -> Entry:
        return self.rows[("acme", namespace)]

    def models(self, namespace: str) -> tuple[str, ...]:
        return self.row(namespace).models

    def _same(self, entry: Entry) -> bool:
        row = self.rows.get((entry.org, entry.namespace))
        return row is not None and (row.ns_id, row.models, row.retired) == (
            entry.ns_id,
            entry.models,
            entry.retired,
        )

    @contextlib.asynccontextmanager
    async def writing(self) -> AsyncIterator[object]:
        yield object()

    async def set_models(
        self, w: object, entry: Entry, models: Sequence[str], retired: Sequence[str]
    ) -> Entry | None:
        if not self._same(entry):
            return None
        key = (entry.org, entry.namespace)
        self.rows[key] = new = dataclasses.replace(
            self.rows[key], models=tuple(models), retired=tuple(retired)
        )
        return new

    async def unchanged(self, entry: Entry) -> bool:
        return self._same(entry)

    async def redirect_switches(self, w: object, model: str) -> list[Entry]:
        written: list[Entry] = []
        for key in sorted(self.rows):
            row = self.rows[key]
            if _switching(row) and row.models[-1] != model:
                retired = row.retired + tuple(m for m in row.models[1:] if m not in row.retired)
                models = row.models[:1] if row.models[0] == model else (row.models[0], model)
                self.rows[key] = row = dataclasses.replace(row, models=models, retired=retired)
                written.append(row)
        return written

    async def start_switches(self, w: object, model: str, limit: int) -> list[Entry]:
        written: list[Entry] = []
        room = limit - sum(_switching(e) for e in self.rows.values())
        for key in sorted(self.rows):
            row = self.rows[key]
            if room <= 0:
                break
            if row.state == "active" and not _switching(row) and row.models[0] != model:
                self.rows[key] = row = dataclasses.replace(row, models=(row.models[0], model))
                written.append(row)
                room -= 1
        return written

    async def serving_models(self) -> list[str]:
        return sorted({e.models[0] for e in self.rows.values() if e.models})

    async def writer_client(self, shard: int) -> _Shard:
        return self.shards[shard]

    async def any_placed(self) -> bool:
        self.placed_reads += 1
        return bool(self.rows)


@pytest.fixture
def configured(census_guard: Any, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings, "embedding_model", MODEL)
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "content_embedding_model", NEW)
    monkeypatch.setattr(settings, "content_model_switches", 1)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    return monkeypatch


@pytest.fixture
def shard() -> _Shard:
    return _Shard()


class _OrgSpaces:
    """The org's lists as a retirement sees them: the (namespace, model) spaces a set still
    holds (`org_lists.holds`) and those it deleted the org rows of
    (`org_lists.space_deleted`), whose own cases are in test_org_lists.py."""

    def __init__(self) -> None:
        self.held: set[tuple[str, str]] = set()
        self.deleted: list[tuple[str, str]] = []


@pytest.fixture(autouse=True)
def org_spaces(monkeypatch: pytest.MonkeyPatch) -> _OrgSpaces:
    found = _OrgSpaces()

    async def holds(entry: Entry, model: str) -> bool:
        return (entry.namespace, model) in found.held

    async def space_deleted(entry: Entry, model: str) -> None:
        found.deleted.append((entry.namespace, model))

    monkeypatch.setattr(org_lists, "holds", holds)
    monkeypatch.setattr(org_lists, "space_deleted", space_deleted)
    return found


@pytest.fixture
def directory(configured: pytest.MonkeyPatch, shard: _Shard) -> _Directory:
    found = _Directory({1: shard})
    for name in (
        "writing",
        "set_models",
        "unchanged",
        "redirect_switches",
        "start_switches",
        "serving_models",
        "writer_client",
        "any_placed",
    ):
        configured.setattr(content_directory, name, getattr(found, name))
    return found


async def test_a_switch_names_both_models_until_the_new_one_covers_every_live_chunk(
    directory: _Directory, shard: _Shard
) -> None:
    team = directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 3, OLD)
    shard.put(2, 2, OLD)
    assert model_switch.serving_model(team) == OLD
    assert model_switch.queued_models(team) == (OLD,)

    # One switch at a time (`content_model_switches` = 1): the first namespace by name.
    started = await model_switch.start_at_boot()
    assert [e.namespace for e in started] == ["team"]
    team = started[0]
    assert team.models == (OLD, NEW) and directory.models("wiki") == (OLD,)
    assert model_switch.serving_model(team) == OLD
    assert model_switch.queued_models(team) == (OLD, NEW)

    # `metering` counts nothing yet: the exact read finds the three chunks and queues them,
    # beside a row under OLD where one is queued, as the drain embeds OLD.
    assert await model_switch.advance(team) == team
    assert shard.queued[NEW] == {(1, 1, 1, c) for c in range(3)}
    assert shard.counted(1, NEW) == 3
    assert [s[1]["beside"] for s in shard.sent("/* content:requeue_chunks */")] == [True]
    # While a chunk is queued under NEW and not under OLD, a step reads the queue alone, in
    # key order.
    shard.statements.clear()
    assert await model_switch.advance(team) == team
    assert [(s[0].split(" */")[0], s[2]) for s in shard.statements] == [
        ("/* content:queued_alone", {"optimize_aggregation_in_order": 1})
    ]
    assert directory.models("team") == (OLD, NEW)
    assert shard.vectors[OLD] >= {(1, 1, 1, c) for c in range(3)}

    shard.embed(NEW)
    done = await model_switch.advance(team)
    assert (done.models, done.retired) == ((NEW,), ())
    assert directory.row("team") == done
    # The old model's space of this namespace is gone; the other namespace's stays.
    assert {r[0] for r in shard.vectors[OLD]} == {2}
    assert {r[0] for r in shard.codes[OLD]} == {2}
    assert shard.centres[OLD] == {2}
    assert {r[0] for r in shard.vectors[NEW]} == {1}
    deletes = shard.sent("/* content:model_space_delete */")
    assert shard.deleted() == [
        ("vectors", OLD, 1),
        ("embed_queue", OLD, 1),
        ("vector_centres", OLD, 1),
        ("vector_codes", OLD, 1),
    ]
    assert all(s[1] == {"org_id": 7, "ns_id": 1, "model": OLD} for s in deletes)
    assert deletes[0][2] == {"lightweight_delete_mode": "lightweight_update_force"}
    assert all(s[2] is None for s in deletes[1:])
    # The flip made room: the next namespace starts.
    assert directory.models("wiki") == (OLD, NEW)


async def test_a_chunk_the_serving_space_has_and_the_new_one_lacks_holds_the_flip(
    directory: _Directory, shard: _Shard
) -> None:
    """A chunk written during the switch, queued under both models, whose serving vector
    landed first: `metering` counts it under NEW alone until its NEW vector lands, so the
    flip waits for it."""
    directory.place("team", 1, OLD)
    shard.put(1, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.embed(NEW)
    shard.live.add((1, 2, 1, 0))
    shard.vectors[OLD].add((1, 2, 1, 0))
    shard.queued[NEW] = {(1, 2, 1, 0)}
    shard.count(1, NEW, 1)
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    shard.embed(NEW)
    assert (await model_switch.advance(team)).models == (NEW,)


async def test_a_chunk_outside_the_embedding_cap_is_never_queued_and_holds_no_flip(
    directory: _Directory, shard: _Shard
) -> None:
    """A chunk its org's embedding cap left out has no vector under the serving model: the
    switch queues none for it, and flips once the chunks the serving space holds are
    covered. Its count under each model stays the writer's."""
    directory.place("team", 1, OLD)
    shard.put(1, 2, OLD)
    capped = (1, 2, 1, 0)
    shard.live.add(capped)
    shard.count(1, OLD, 1)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    assert shard.queued[NEW] == {(1, 1, 1, 0), (1, 1, 1, 1)}
    shard.embed(NEW)
    done = await model_switch.advance(team)
    assert done.models == (NEW,)
    assert capped not in shard.queued.get(NEW, set()) | shard.vectors[NEW]
    assert shard.counted(1, NEW) == 1


class _Lease:
    def __init__(self) -> None:
        self.busy = False
        self.taken: list[str] = []

    @contextlib.asynccontextmanager
    async def take(self, name: str, *, ttl_s: float) -> AsyncIterator[object]:
        if self.busy:
            raise leases.LeaseBusy(name)
        self.taken.append(name)
        yield object()


async def test_each_drain_pass_steps_every_switching_namespace_of_an_org_that_takes_work(
    directory: _Directory, shard: _Shard, configured: pytest.MonkeyPatch
) -> None:
    """A namespace no write reaches still steps, under one lease for the cell: its backfill
    is queued, and once the drain filled it, it flips. An org that takes no work waits, and
    a pass that finds the lease held steps nothing."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 2, OLD)
    shard.put(2, 1, OLD)
    configured.setattr(settings, "content_model_switches", 2)
    await model_switch.start_at_boot()
    lease = _Lease()
    configured.setattr(leases, "cluster_lease", lease.take)
    configured.setattr(
        content_directory,
        "switching",
        lambda: _async([e for e in directory.rows.values() if _switching(e)]),
    )
    refused = ["acme"]
    configured.setattr(org_registry, "work_refused", lambda: _async(refused))
    assert await model_switch.step_all() == 0
    assert NEW not in shard.queued

    refused.clear()
    assert await model_switch.step_all() == 2
    assert lease.taken == [model_switch.STEP_LEASE, model_switch.STEP_LEASE]
    assert {r[0] for r in shard.queued[NEW]} == {1, 2}
    shard.embed(NEW)
    assert await model_switch.step_all() == 2
    assert directory.models("team") == directory.models("wiki") == (NEW,)

    lease.busy = True
    assert await model_switch.step_all() == 0


async def test_a_step_that_fails_is_noted_and_the_other_namespaces_step(
    directory: _Directory, shard: _Shard, configured: pytest.MonkeyPatch
) -> None:
    """One namespace's step failing, its shard unreachable say, holds back no other's."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 1, OLD)
    shard.put(2, 1, OLD)
    configured.setattr(settings, "content_model_switches", 2)
    await model_switch.start_at_boot()
    configured.setattr(leases, "cluster_lease", _Lease().take)
    configured.setattr(
        content_directory,
        "switching",
        lambda: _async([e for e in directory.rows.values() if _switching(e)]),
    )
    configured.setattr(org_registry, "work_refused", lambda: _async([]))
    real = model_switch.advance

    async def advance(entry: Entry) -> Entry:
        if entry.namespace == "team":
            raise OSError("shard 1 did not answer")
        return await real(entry)

    noted: list[str] = []
    configured.setattr(model_switch, "advance", advance)
    configured.setattr(pass_context, "note_failure", lambda _e, what="": noted.append(what))
    assert await model_switch.step_all() == 1
    assert noted == ["content model switch"]
    assert {r[0] for r in shard.queued[NEW]} == {2}


async def test_the_steps_lease_lives_the_drain_leases_configured_seconds(
    configured: pytest.MonkeyPatch,
) -> None:
    """The steps' lease takes `content_embed_drain_lease_ttl_seconds` as its time to live."""
    taken: list[tuple[str, float]] = []

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> AsyncIterator[object]:
        taken.append((name, ttl_s))
        yield object()

    configured.setattr(settings, "content_embed_drain_lease_ttl_seconds", 45)
    configured.setattr(leases, "cluster_lease", lease)
    configured.setattr(content_directory, "switching", lambda: _async([]))
    configured.setattr(org_registry, "work_refused", lambda: _async([]))
    assert await model_switch.step_all() == 0
    assert taken == [(model_switch.STEP_LEASE, 45)]


async def test_a_drain_pass_drains_when_the_steps_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails() -> int:
        raise OSError("Postgres did not answer")

    async def drain() -> embed_drain.Result:
        return embed_drain.Result(batches=1, embedded=3)

    noted: list[str] = []
    monkeypatch.setattr(model_switch, "step_all", fails)
    monkeypatch.setattr(embed_drain, "drain", drain)
    monkeypatch.setattr(pass_context, "note_failure", lambda _e, what="": noted.append(what))
    outcome = await content_embed_drain.run_pass()
    assert (outcome["batches"], outcome["embedded"], outcome["switch_steps"]) == (1, 3, 0)
    assert noted == ["content model switch"]


async def _async[T](value: T) -> T:
    return value


async def test_a_count_drifted_down_neither_flips_early_nor_stays_wrong(
    directory: _Directory, shard: _Shard
) -> None:
    """`metering` at zero with two live chunks queued under NEW alone: the step waits on the
    queue and reads nothing exactly. Once the drain embeds them, taking the count to -2, the
    exact read takes it back to 0 and the switch flips."""
    directory.place("team", 1, OLD)
    shard.put(1, 2, OLD)
    (team,) = await model_switch.start_at_boot()
    shard.queued[NEW] = {(1, 1, 1, 0), (1, 1, 1, 1)}
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    assert not shard.sent("/* content:chunks_without_vector */")
    shard.embed(NEW)
    assert shard.counted(1, NEW) == -2
    assert (await model_switch.advance(team)).models == (NEW,)
    assert shard.counted(1, NEW) == 0


async def test_a_count_left_above_zero_with_nothing_queued_is_put_right_and_the_switch_flips(
    directory: _Directory, shard: _Shard
) -> None:
    """Two steps that queued the same chunks at once counted them twice, and the drain took
    back one count each: with nothing queued under the model, a step reads exactly, takes
    the count back to what it found, and flips."""
    directory.place("team", 1, OLD)
    shard.put(1, 3, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.count(1, NEW, 3)  # the second step's count of the same three chunks
    shard.embed(NEW)
    assert shard.counted(1, NEW) == 3
    done = await model_switch.advance(team)
    assert done.models == (NEW,)
    assert shard.counted(1, NEW) == 0


async def test_a_flip_takes_the_old_models_count_back_so_a_switch_back_to_it_flips(
    directory: _Directory, shard: _Shard, configured: pytest.MonkeyPatch
) -> None:
    """At a flip the old model still has a chunk queued and counted, one written during the
    switch and queued under both, with no vector yet: its delete takes the count back to 0,
    so a later switch back to that model reads exactly, requeues and flips."""
    directory.place("team", 1, OLD)
    shard.put(1, 2, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.embed(NEW)
    written = (1, 2, 1, 0)
    shard.write(written, OLD, NEW)
    team = await model_switch.advance(team)
    assert team.models == (NEW,) and shard.counted(1, OLD) == 0
    assert shard.queued[OLD] == set() and shard.counted(1, NEW) == 1

    configured.setattr(settings, "content_embedding_model", OLD)
    (team,) = await model_switch.start_at_boot()
    assert team.models == (NEW, OLD)
    await model_switch.advance(team)
    assert shard.queued[OLD] == {(1, 1, 1, 0), (1, 1, 1, 1), written}
    shard.embed(OLD)
    assert (await model_switch.advance(team)).models == (OLD,)


async def _flip_under_writes(shard: _Shard, team: Entry, *, together: int = 1) -> tuple[Entry, int]:
    """Rounds of a writer batch that queues a new chunk of team under both models and counts
    it under both, then `together` steps at once, then both drains, until the switch flips:
    the row and the rounds run."""
    rounds = 0
    while team.models == (OLD, NEW) and rounds < 20:
        shard.write((1, 10 + rounds, 1, 0), OLD, NEW)
        rows = await asyncio.gather(*(model_switch.advance(team) for _ in range(together)))
        shard.embed(OLD)
        shard.embed(NEW)
        team = next((r for r in rows if r != team), team)
        rounds += 1
    return team, rounds


async def test_writes_between_every_two_steps_do_not_keep_a_switch_open(
    directory: _Directory, shard: _Shard
) -> None:
    """Each step sees the batch's chunk counted and queued under NEW, and the switch still
    flips once the backfill is done, which starts the next."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 2, OLD)
    shard.put(2, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    team, rounds = await _flip_under_writes(shard, team)
    # The first step queues the backfill, the second flips.
    assert (team.models, rounds) == ((NEW,), 2)
    assert {r for r in shard.vectors[NEW] if r[0] == 1} == {r for r in shard.live if r[0] == 1}
    assert directory.models("wiki") == (OLD, NEW)


async def test_two_steps_at_once_leave_the_new_models_count_right_after_the_flip(
    directory: _Directory, shard: _Shard
) -> None:
    """Two steps run at once in every round under steady writes. In the first both count
    the three chunks they queue, so NEW's count is three too high after the drains. In the
    second both find the space complete and only the step whose compare-and-set flips the
    row writes its delta, so NEW's count ends right and the flip starts wiki."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 3, OLD)
    shard.put(2, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    team, rounds = await _flip_under_writes(shard, team, together=2)
    assert (team.models, rounds) == ((NEW,), 2)
    # Both steps read exactly in both rounds, so the first round counted the backfill twice.
    assert len(shard.sent("/* content:chunks_without_vector */")) == 4
    assert shard.counted(1, NEW) == 0
    assert directory.models("wiki") == (OLD, NEW)


async def test_a_drain_that_ends_before_the_exact_read_leaves_both_counts_right(
    directory: _Directory, shard: _Shard
) -> None:
    """The OLD drain embeds the batch's chunk between a step's queue read and its exact
    read. Its vector and its -1 both land before the exact read starts, which sees them
    together, so the drain's -1 stands; under steady writes the next step flips, which
    starts wiki, and NEW's count is right."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 3, OLD)
    shard.put(2, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    shard.write((1, 9, 1, 0), OLD, NEW)
    backfill = store.backfill

    async def drained_first(*args: Any) -> store.Backfill:
        shard.embed(OLD)
        return await backfill(*args)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(store, "backfill", drained_first)
        assert await model_switch.advance(team) == team
    assert (shard.counted(1, OLD), shard.counted(1, NEW)) == (0, 4)
    shard.embed(NEW)
    team, rounds = await _flip_under_writes(shard, team)
    assert (team.models, rounds) == ((NEW,), 1)
    assert directory.models("wiki") == (OLD, NEW)
    assert shard.counted(1, NEW) == 0


async def test_an_exact_read_puts_both_models_counts_right(
    directory: _Directory, shard: _Shard
) -> None:
    """`metering` counts four chunks without an OLD vector where one, written during the
    switch and queued under both, has none: the exact read moves OLD's count to 1 and NEW's
    to the three chunks without a NEW vector, and queues the two not queued."""
    directory.place("team", 1, OLD)
    shard.put(1, 2, OLD)
    written = (1, 2, 1, 0)
    shard.live.add(written)
    shard.queued = {OLD: {written}, NEW: {written}}
    shard.count(1, OLD, 4)
    (team,) = await model_switch.start_at_boot()
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    assert (shard.counted(1, OLD), shard.counted(1, NEW)) == (1, 3)
    assert shard.queued[NEW] == {(1, 1, 1, 0), (1, 1, 1, 1), written}


async def test_a_step_follows_the_row_and_not_this_processs_content_model(
    directory: _Directory, shard: _Shard, configured: pytest.MonkeyPatch
) -> None:
    """While a new content model reaches the replicas one restart at a time, a step on a
    replica still configured with the old one builds and flips to the model the row
    names, and deletes nothing it builds."""
    directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 2, OLD)
    shard.put(2, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    configured.setattr(settings, "content_embedding_model", OLD)
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    assert shard.queued[NEW] == {(1, 1, 1, 0), (1, 1, 1, 1)}
    assert not shard.sent("/* content:model_space_delete */")
    shard.embed(NEW)
    done = await model_switch.advance(team)
    assert done.models == (NEW,) and {r[0] for r in shard.vectors[NEW]} == {1}
    assert {m for _, m, _ in shard.deleted()} == {OLD}
    # The next switch is toward the model the row now serves, not this process's.
    assert directory.models("wiki") == (OLD, NEW)


async def test_a_step_on_a_row_read_before_another_step_changed_it_deletes_nothing(
    directory: _Directory, shard: _Shard, org_spaces: _OrgSpaces
) -> None:
    directory.place("team", 1, OLD)
    shard.put(1, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.embed(NEW)
    # Another process flipped it first: this step's compare fails.
    directory.rows[("acme", "team")] = dataclasses.replace(team, models=(NEW,), retired=(OLD,))
    assert await model_switch.advance(team) == team
    assert not shard.sent("/* content:model_space_delete */")
    assert shard.vectors[OLD] == {(1, 1, 1, 0)}
    assert org_spaces.deleted == []


@pytest.mark.parametrize(
    ("read", "now"),
    [
        # Read mid-switch; the switch has since flipped and deleted the old space.
        (((OLD, NEW), ()), ((NEW,), ())),
        # Read while it retired an abandoned NEW; its switch to NEW has since started again.
        (((OLD,), (NEW,)), ((OLD, NEW), ())),
    ],
)
async def test_a_step_on_a_stale_row_never_deletes_a_space_the_row_names_now(
    directory: _Directory,
    shard: _Shard,
    configured: pytest.MonkeyPatch,
    read: tuple[tuple[str, ...], tuple[str, ...]],
    now: tuple[tuple[str, ...], tuple[str, ...]],
) -> None:
    """Whatever this process's content model, a step confirms the row it read, by a read
    or a compare-and-set, before any delete, so NEW's space stays."""
    configured.setattr(settings, "content_embedding_model", MID)
    stale = directory.place("team", 1, *read[0], retired=read[1])
    directory.place("team", 1, *now[0], retired=now[1])
    shard.put(1, 2, OLD, NEW)
    assert await model_switch.advance(stale) == stale
    assert not shard.sent("/* content:model_space_delete */")
    assert {r[0] for r in shard.vectors[NEW]} == {1}
    assert (directory.models("team"), directory.row("team").retired) == now


async def test_a_boot_that_changes_the_model_points_each_switching_row_at_it(
    directory: _Directory, shard: _Shard, configured: pytest.MonkeyPatch
) -> None:
    """A boot configured with MID while team switches to NEW: team switches to MID and
    retires NEW, keeping its switch, so MID's switch runs at once. A step deletes NEW's
    space before it builds MID's."""
    team = directory.place("team", 1, OLD)
    directory.place("wiki", 2, OLD)
    shard.put(1, 2, OLD)
    shard.put(2, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    configured.setattr(settings, "content_embedding_model", MID)
    (team,) = await model_switch.start_at_boot()
    assert (team.models, team.retired) == ((OLD, MID), (NEW,))
    assert directory.models("wiki") == (OLD,)
    # A chunk the writer inserts now goes to the serving model and to MID, never to NEW.
    assert model_switch.queued_models(team) == (OLD, MID)
    team = await model_switch.advance(team)
    assert (team.models, team.retired) == ((OLD, MID), ())
    assert shard.deleted() == [
        ("vectors", NEW, 1),
        ("embed_queue", NEW, 1),
        ("vector_centres", NEW, 1),
        ("vector_codes", NEW, 1),
    ]
    assert shard.queued[NEW] == set() and shard.counted(1, NEW) == 0
    await model_switch.advance(team)
    shard.embed(MID)
    assert (await model_switch.advance(team)).models == (MID,)
    assert directory.models("wiki") == (OLD, MID)


async def test_a_boot_that_sets_the_serving_model_back_retires_the_switch_and_frees_it(
    directory: _Directory,
    shard: _Shard,
    configured: pytest.MonkeyPatch,
    org_spaces: _OrgSpaces,
) -> None:
    """A boot configured with OLD again while team switches to NEW and wiki already serves
    NEW: team serves OLD alone and retires NEW, holding its switch until a step deletes
    NEW's space, which then starts wiki's switch back to OLD."""
    directory.place("team", 1, OLD, NEW)
    directory.place("wiki", 2, NEW)
    shard.put(1, 2, OLD, NEW)
    shard.put(2, 1, NEW)
    configured.setattr(settings, "content_embedding_model", OLD)
    (team,) = await model_switch.start_at_boot()
    assert (team.models, team.retired) == ((OLD,), (NEW,))
    assert directory.models("wiki") == (NEW,)
    assert model_switch.queued_models(team) == (OLD,)
    team = await model_switch.advance(team)
    assert (team.models, team.retired) == ((OLD,), ())
    assert {r[0] for r in shard.vectors[NEW]} == {2}
    assert {r[0] for r in shard.vectors[OLD]} == {1}
    assert directory.models("wiki") == (NEW, OLD)
    # The org's lists lose team's rows of NEW with its space.
    assert org_spaces.deleted == [("team", NEW)]


async def test_a_flip_a_step_did_not_finish_is_finished_and_starts_the_next(
    directory: _Directory, shard: _Shard
) -> None:
    """A process that named the new model and retired the old one, then stopped: the next
    step deletes the old space, clears it and starts the next switch."""
    team = directory.place("team", 1, NEW, retired=(OLD,))
    directory.place("wiki", 2, OLD)
    shard.put(1, 1, OLD, NEW)
    shard.put(2, 1, OLD)
    done = await model_switch.advance(team)
    assert (done.models, done.retired) == ((NEW,), ())
    assert {r[0] for r in shard.vectors[OLD]} == {2}
    assert {r[0] for r in shard.vectors[NEW]} == {1}
    assert directory.models("wiki") == (OLD, NEW)
    assert not shard.sent("/* content:chunks_without_vector */")


async def test_a_retired_space_waits_while_an_org_set_holds_its_members(
    directory: _Directory, shard: _Shard, org_spaces: _OrgSpaces
) -> None:
    """The masking pass takes a retired space's members out of the org's sums before its
    vectors go: until no set holds them, a step deletes nothing and keeps the row."""
    team = directory.place("team", 1, NEW, retired=(OLD,))
    shard.put(1, 1, OLD, NEW)
    org_spaces.held.add(("team", OLD))
    assert await model_switch.advance(team) == team
    assert not shard.sent("/* content:model_space_delete */")
    assert {r[0] for r in shard.vectors[OLD]} == {1} and org_spaces.deleted == []
    org_spaces.held.clear()
    done = await model_switch.advance(team)
    assert (done.models, done.retired) == ((NEW,), ())
    assert shard.vectors[OLD] == set() and org_spaces.deleted == [("team", OLD)]


async def test_a_model_retired_and_switched_to_is_built_once_its_old_space_is_gone(
    directory: _Directory, shard: _Shard
) -> None:
    """A row that switches to NEW while an earlier, abandoned space of NEW is being
    deleted: the writer queues nothing under NEW until the delete ends, then NEW is built
    from an exact read."""
    team = directory.place("team", 1, OLD, NEW, retired=(NEW,))
    shard.put(1, 2, OLD)
    shard.vectors[NEW] = {(1, 1, 1, 0)}
    shard.count(1, NEW, 5)
    assert model_switch.queued_models(team) == (OLD,)
    team = await model_switch.advance(team)
    assert (team.models, team.retired) == ((OLD, NEW), ())
    assert shard.vectors[NEW] == set() and shard.counted(1, NEW) == 0
    assert model_switch.queued_models(team) == (OLD, NEW)
    await model_switch.advance(team)
    assert shard.queued[NEW] == {(1, 1, 1, 0), (1, 1, 1, 1)}


@pytest.mark.parametrize("state", ["moving", "restoring", "dropping"])
async def test_a_namespace_that_is_not_active_waits(
    directory: _Directory, shard: _Shard, state: str
) -> None:
    team = dataclasses.replace(directory.place("team", 1, OLD, NEW), state=state)
    assert await model_switch.advance(team) == team
    assert shard.statements == []


async def test_a_namespace_serving_one_model_takes_no_step(
    directory: _Directory, shard: _Shard
) -> None:
    team = directory.place("team", 1, NEW)
    assert await model_switch.advance(team) == team
    assert await model_switch.start_at_boot() == []
    assert shard.statements == []


def test_a_row_naming_no_model_serves_none() -> None:
    entry = Entry("acme", "team", 7, 1, content_directory.one_entry(1, 1), "active", 1, 1)
    with pytest.raises(NamespaceNotPlaced):
        model_switch.serving_model(entry)


async def test_clickhouse_only_reads_nothing_and_never_resolves_the_content_model(
    directory: _Directory, configured: pytest.MonkeyPatch
) -> None:
    configured.setattr(pg, "enabled", lambda: False)
    configured.setattr(settings, "content_embedding_model", "not-a-prefix")
    configured.setattr(settings, "content_embedding_previous_model", "org/embed-1024@rev1")
    assert await model_switch.start_at_boot() == []
    assert directory.placed_reads == 0


async def test_a_cell_with_no_content_namespace_never_resolves_the_content_model(
    directory: _Directory, configured: pytest.MonkeyPatch
) -> None:
    configured.setattr(settings, "content_embedding_model", "not-a-prefix")
    assert await model_switch.start_at_boot() == []
    assert directory.placed_reads == 1


async def test_a_cell_with_content_namespaces_refuses_a_content_model_it_cannot_serve(
    directory: _Directory, configured: pytest.MonkeyPatch
) -> None:
    directory.place("team", 1, OLD)
    configured.setattr(settings, "content_embedding_model", f"prefix:4096:{MODEL}")
    with pytest.raises(ValueError, match="wider than"):
        await model_switch.start_at_boot()


@pytest.mark.parametrize("old", ["prefix:1024:text-embedding-3-large", "org/embed-1024@rev1"])
async def test_a_boot_switches_a_namespace_serving_a_model_it_cannot_embed_with(
    directory: _Directory,
    shard: _Shard,
    configured: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    old: str,
) -> None:
    """A change of `embedding_model`, or a move off the endpoint's model, leaves a namespace
    serving a model no embedder of this process can embed a query or a queued chunk with:
    the boot logs it and starts its switch to the configured model, and the process boots.
    A chunk queued under that model, whose row the drain never takes, is queued under the
    new one at the step's time, not beside that row."""
    directory.place("team", 1, old)
    shard.write((1, 1, 1, 0), old)
    with caplog.at_level("WARNING", logger=model_switch.__name__):
        (team,) = await model_switch.start_at_boot()
    assert team.models == (old, NEW) and directory.models("team") == (old, NEW)
    (record,) = caplog.records
    assert old in record.getMessage() and "no vector leg" in record.getMessage()
    await model_switch.advance(team)
    assert shard.queued[NEW] == {(1, 1, 1, 0)}
    assert [s[1]["beside"] for s in shard.sent("/* content:requeue_chunks */")] == [False]


async def test_a_namespace_serving_the_previous_model_switches_and_logs_nothing(
    directory: _Directory, configured: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A move off an endpoint model that `content_embedding_previous_model` keeps: the
    namespace's queries still embed with it, so the boot only starts its switch."""
    old = "org/embed-1024@rev1"
    configured.setattr(settings, "content_embedding_previous_model", old)
    configured.setattr(settings, "content_embedding_previous_base_url", "http://previous:8080/v1")
    directory.place("team", 1, old)
    with caplog.at_level("WARNING", logger=model_switch.__name__):
        (team,) = await model_switch.start_at_boot()
    assert team.models == (old, NEW) and not caplog.records


@pytest.mark.parametrize("placed", [True, False])
@pytest.mark.parametrize(
    ("url", "refusal"),
    [("", "set together"), ("content-embedder-previous:8080/v1", "HTTP\\(S\\) API root")],
)
async def test_a_previous_model_without_a_valid_endpoint_stops_the_boot(
    directory: _Directory, configured: pytest.MonkeyPatch, placed: bool, url: str, refusal: str
) -> None:
    """The boot refuses the previous model before it reads whether the cell has content
    namespaces."""
    if placed:
        directory.place("team", 1, OLD)
    configured.setattr(settings, "content_embedding_previous_model", "org/embed-1024@rev1")
    configured.setattr(settings, "content_embedding_previous_base_url", url)
    with pytest.raises(ValueError, match=refusal):
        await model_switch.start_at_boot()
    assert directory.placed_reads == 0
    if placed:
        assert directory.models("team") == (OLD,)
