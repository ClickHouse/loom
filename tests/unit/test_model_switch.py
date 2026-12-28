"""A content namespace's change of embedding model (server/knowledge/app/model_switch.py,
docs/architecture/content-shards.md#a-change-of-model), over a fake directory and fake
shards that answer the store's statements by their markers: the directory names both
models while the new one leaves a live chunk without a vector, a chunk is queued under
both, the flip names the new model alone and deletes the old model's space of that
namespace only, a space no longer configured is deleted, and a deployment with no content
namespace reads nothing. tests/integration/test_content_vectors_shard.py runs the
statements on a shard."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from server.core import content_directory, governance_journal
from server.core.content_directory import Entry, NamespaceNotPlaced
from server.knowledge.app import model_switch
from server.knowledge.store import content_vectors as store
from server.settings import settings

MODEL = "fake-ngram-3072"
OLD = f"prefix:512:{MODEL}"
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

    def embed(self, model: str) -> None:
        """The writer's drain: each queued chunk gets its vector, and `metering` its -1."""
        for row in self.queued.pop(model, set()):
            self.vectors.setdefault(model, set()).add(row)
            key = (row[0], store.unembedded_metric(model))
            self.metering[key] = self.metering.get(key, 0) - 1

    def _missing(self, ns_id: int, model: str) -> list[Chunk]:
        have = self.vectors.get(model, set())
        return sorted(r for r in self.live if r[0] == ns_id and r not in have)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append((sql, params, None))
        ns_id = params["ns_id"]
        if "/* content:unembedded_chunks */" in sql:
            return [{"n": self.metering.get((ns_id, params["metric"]), 0)}]
        assert "/* content:chunks_without_vector */" in sql
        missing = self._missing(ns_id, params["model"])
        queued = self.queued.get(params["model"], set())
        return [{"missing": len(missing), "unqueued": len(set(missing) - queued)}]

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
            new = set(self._missing(ns_id, model)) - queued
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


class _Directory:
    """The directory rows `set_models` and `start_switches` compare and write."""

    def __init__(self, shards: dict[int, _Shard]) -> None:
        self.rows: dict[tuple[str, str], Entry] = {}
        self.shards = shards
        self.placed_reads = 0

    def place(self, namespace: str, ns_id: int, *models: str, shard: int = 1) -> Entry:
        entry = Entry(
            "acme",
            namespace,
            7,
            ns_id,
            content_directory.one_entry(shard, 1),
            "active",
            1,
            1,
            (),
            models,
        )
        self.rows[(entry.org, namespace)] = entry
        return entry

    def models(self, namespace: str) -> tuple[str, ...]:
        return self.rows[("acme", namespace)].models

    @contextlib.asynccontextmanager
    async def writing(self) -> AsyncIterator[object]:
        yield object()

    async def set_models(self, w: object, entry: Entry, models: Sequence[str]) -> Entry | None:
        row = self.rows.get((entry.org, entry.namespace))
        if row is None or row.ns_id != entry.ns_id or row.models != entry.models:
            return None
        self.rows[(entry.org, entry.namespace)] = new = dataclasses.replace(
            row, models=tuple(models)
        )
        return new

    async def start_switches(self, w: object, model: str, limit: int) -> list[Entry]:
        room = limit - sum(len(e.models) == 2 for e in self.rows.values())
        started: list[Entry] = []
        for key in sorted(self.rows):
            row = self.rows[key]
            if len(started) >= room:
                break
            if row.state == "active" and len(row.models) == 1 and row.models[0] != model:
                self.rows[key] = dataclasses.replace(row, models=(row.models[0], model))
                started.append(self.rows[key])
        return started

    async def client(self, shard: int) -> _Shard:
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
    monkeypatch.setattr(model_switch.pg, "enabled", lambda: True)
    return monkeypatch


@pytest.fixture
def shard() -> _Shard:
    return _Shard()


@pytest.fixture
def directory(configured: pytest.MonkeyPatch, shard: _Shard) -> _Directory:
    found = _Directory({1: shard})
    for name in ("writing", "set_models", "start_switches", "client", "any_placed"):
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

    # `metering` counts nothing yet: the exact read finds the three chunks and queues them.
    assert await model_switch.advance(team) == team
    assert shard.queued[NEW] == {(1, 1, 1, c) for c in range(3)}
    assert shard.metering[(1, store.unembedded_metric(NEW))] == 3
    # While it counts chunks to embed, a step reads `metering` alone.
    shard.statements.clear()
    assert await model_switch.advance(team) == team
    assert [s[0].split(" */")[0] for s in shard.statements] == ["/* content:unembedded_chunks"]
    assert directory.models("team") == (OLD, NEW)
    assert shard.vectors[OLD] >= {(1, 1, 1, c) for c in range(3)}

    shard.embed(NEW)
    done = await model_switch.advance(team)
    assert done.models == (NEW,) and directory.models("team") == (NEW,)
    # The old model's space of this namespace is gone; the other namespace's stays.
    assert {r[0] for r in shard.vectors[OLD]} == {2}
    assert {r[0] for r in shard.codes[OLD]} == {2}
    assert shard.centres[OLD] == {2}
    assert {r[0] for r in shard.vectors[NEW]} == {1}
    deletes = shard.sent("/* content:model_space_delete */")
    assert [s[0].split("DELETE FROM ")[1].split()[0] for s in deletes] == [
        "vectors",
        "embed_queue",
        "vector_centres",
        "vector_codes",
    ]
    assert all(s[1] == {"org_id": 7, "ns_id": 1, "model": OLD} for s in deletes)
    assert deletes[0][2] == {"lightweight_delete_mode": "lightweight_update_force"}
    assert all(s[2] is None for s in deletes[1:])
    # The flip made room: the next namespace starts.
    assert directory.models("wiki") == (OLD, NEW)


async def test_a_chunk_written_during_a_switch_is_counted_before_the_flip(
    directory: _Directory, shard: _Shard
) -> None:
    """A chunk the writer queues under both models after the exact read counts in
    `metering` until its vector lands, so the flip waits for it."""
    directory.place("team", 1, OLD)
    shard.put(1, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.embed(NEW)
    shard.live.add((1, 2, 1, 0))
    shard.vectors[OLD].add((1, 2, 1, 0))
    shard.queued[NEW] = {(1, 2, 1, 0)}
    key = (1, store.unembedded_metric(NEW))
    shard.metering[key] += 1
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    shard.embed(NEW)
    assert (await model_switch.advance(team)).models == (NEW,)


async def test_a_namespace_whose_metering_drifted_is_read_exactly_before_the_flip(
    directory: _Directory, shard: _Shard
) -> None:
    """`metering` at zero with a live chunk lacking its vector: the exact read finds it
    queued already, and the flip waits."""
    directory.place("team", 1, OLD)
    shard.put(1, 2, OLD)
    (team,) = await model_switch.start_at_boot()
    shard.queued[NEW] = {(1, 1, 1, 0), (1, 1, 1, 1)}
    assert (await model_switch.advance(team)).models == (OLD, NEW)
    assert not shard.sent("/* content:requeue_chunks */")


@pytest.mark.parametrize(
    ("models", "serving", "deleted"),
    [
        # A flip whose delete did not finish: the old space, named second.
        ((NEW, OLD), NEW, OLD),
        # A setting changed back during a switch: the space it was building.
        ((OLD, f"prefix:768:{MODEL}"), OLD, f"prefix:768:{MODEL}"),
    ],
)
async def test_a_space_the_settings_no_longer_name_is_deleted(
    directory: _Directory,
    shard: _Shard,
    configured: pytest.MonkeyPatch,
    models: tuple[str, str],
    serving: str,
    deleted: str,
) -> None:
    configured.setattr(settings, "content_embedding_model", NEW if serving == NEW else OLD)
    team = directory.place("team", 1, *models)
    directory.place("wiki", 2, *models)
    shard.put(1, 2, *models)
    shard.put(2, 2, *models)
    done = await model_switch.advance(team)
    assert done.models == (serving,)
    assert {r[0] for r in shard.vectors[deleted]} == {2}
    assert {r[0] for r in shard.vectors[serving]} == {1, 2}
    assert directory.models("wiki") == models
    assert not shard.sent("/* content:chunks_without_vector */")


async def test_a_step_another_step_overtook_writes_and_deletes_nothing(
    directory: _Directory, shard: _Shard
) -> None:
    directory.place("team", 1, OLD)
    shard.put(1, 1, OLD)
    (team,) = await model_switch.start_at_boot()
    await model_switch.advance(team)
    shard.embed(NEW)
    # Another process flipped it first: this step's compare fails.
    directory.rows[("acme", "team")] = dataclasses.replace(team, models=(NEW, OLD))
    assert await model_switch.advance(team) == team
    assert not shard.sent("/* content:model_space_delete */")
    assert shard.vectors[OLD] == {(1, 1, 1, 0)}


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
    configured.setattr(model_switch.pg, "enabled", lambda: False)
    configured.setattr(settings, "content_embedding_model", "not-a-prefix")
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
