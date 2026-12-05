"""Shared repairs preserve the published copy and its admission evidence."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.promotion_source import promotion_source
from server.memory.store import shared
from server.memory.store.rows import build_embedding_row, build_memory_version_row, identity_key
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_memory_verify import _row

pytestmark = [pytest.mark.asyncio, pytest.mark.copy_head_check]


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, value: Any, copy: Any):
        self.source = _row(
            org="o",
            namespace="n",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="source/key",
            value=value,
            value_json=json.dumps(copy),
        )
        self.sources = {identity_key(self.source): self.source}
        self.canonical = {
            "value": json.dumps(copy),
            "tombstoned_at": None,
            "promoted_from": [promotion_source(*identity_key(self.source))],
            "version": 100,
            "promotion_event": "promotion",
        }
        self.stub = build_embedding_row(
            org="o",
            namespace="n",
            agent="_shared",
            user_id="-",
            session_id="-",
            memory_key="target/key",
            scope="shared",
            memory_type="semantic",
            content_excerpt=build_excerpt(self.canonical["value"], memory_key="source/key"),
            content_sha256=sha256_value(copy),
            embedding_model="fake",
            embedding_dim=0,
            embedding=[],
            version=100,
            created_at=datetime.now(UTC),
        )
        self.ch = RecordingCH()
        self.ch.on("FROM loom.shared FINAL", lambda *_: [dict(self.canonical)])
        self.ch.on(
            "FROM loom.memory FINAL",
            lambda _sql, params: [
                build_memory_version_row(self.sources[key])
                for key in params["keys"]
                if key in self.sources
            ],
        )
        self.ch.on("FROM loom.memory_refusals", [])
        self.ch.install(monkeypatch)

    def track_embedding_heads(self, monkeypatch):
        heads = {self.stub["embedding_model"]: dict(self.stub)}
        insert, execute = self.ch.insert, self.ch.execute

        async def write(table, rows, **kwargs):
            await insert(table, rows, **kwargs)
            if table == "loom.shared":
                self.canonical = dict(rows[0])
            elif table == "loom.memory_embeddings":
                for row in rows:
                    model = row["embedding_model"]
                    previous = heads.get(model)
                    if previous is None or row["version"] >= previous["version"]:
                        heads[model] = dict(row)

        async def delete(sql, params=None, **kwargs):
            assert sql.startswith("DELETE FROM loom.memory_embeddings")
            assert kwargs["settings"]["lightweight_deletes_sync"] == 2
            await execute(sql, params=params, **kwargs)
            model = params["embedding_model"]
            previous = heads.get(model)
            if previous is not None:
                assert all(
                    previous[key] == params[key]
                    for key in (
                        "org",
                        "namespace",
                        "agent",
                        "user_id",
                        "session_id",
                        "scope",
                        "memory_key",
                    )
                )
                if previous["version"] < params["version"]:
                    del heads[model]

        self.ch.on(
            "SELECT max(version) AS version FROM loom.memory_embeddings",
            lambda *_: [{"version": max((row["version"] for row in heads.values()), default=0)}],
        )
        self.ch.on(
            "FROM loom.memory_embeddings FINAL",
            lambda *_: [row for row in heads.values() if row["tombstoned_at"] is None],
        )
        monkeypatch.setattr(self.ch, "insert", write)
        monkeypatch.setattr(self.ch, "execute", delete)
        return heads


@pytest.mark.parametrize("copy", [{"keep": 1}, {"keep": 1, "nested": {"ok": 2}}])
async def test_legacy_copy_proof_and_vector_metadata_use_saved_content(monkeypatch, copy):
    value = {**copy, "clear": None, "empty": {}}
    world = World(monkeypatch, value, copy)
    world.source = world.source.model_copy(
        update={
            "verified_by": "human:writer",
            "verified_sha256": sha256_value(value),
        }
    )
    world.sources[identity_key(world.source)] = world.source
    assert await shared.shared_embedding_source(world.stub, ch=world.ch) is not None
    vector = {**world.stub, "embedding_dim": 3, "embedding": [1, 2, 3], "version": 101}
    assert await shared.repair_shared_embeddings([vector], ch=world.ch) == [vector]
    inserted = world.ch.inserted("memory_embeddings")
    assert len(inserted) == 1
    assert inserted[0]["content_sha256"] == sha256_value(copy)
    assert inserted[0]["content_excerpt"] == world.stub["content_excerpt"]
    assert inserted[0]["verified"] == 0
    assert json.loads(world.canonical["value"]) == copy


async def test_matching_excerpt_cannot_admit_wrong_stub_hash(monkeypatch):
    world = World(monkeypatch, {"keep": 1}, {"keep": 1})
    world.stub["content_sha256"] = sha256_value({"different": 2})
    assert await shared.shared_embedding_source(world.stub, ch=world.ch) is None


@pytest.mark.parametrize("restricted", [{"sensitivity": "high"}, {"requires_review": True}])
async def test_ambiguous_source_does_not_borrow_approved_neighbors_head(monkeypatch, restricted):
    world = World(monkeypatch, {"keep": 1}, {"keep": 1})
    actual = world.source.model_copy(
        update={
            "agent": "a/alice",
            "user_id": "team",
            "memory_key": "k",
            **restricted,
        }
    )
    neighbor = world.source.model_copy(
        update={
            "agent": "a",
            "user_id": "alice/team",
            "memory_key": "k",
        }
    )
    world.sources = {identity_key(row): row for row in (actual, neighbor)}
    world.canonical["promoted_from"] = [promotion_source(*identity_key(actual))]
    world.stub["content_excerpt"] = build_excerpt(world.canonical["value"], memory_key="k")
    assert await shared.shared_embedding_source(world.stub, ch=world.ch) is None


async def test_refused_shared_copy_is_dropped_before_provider(monkeypatch):
    from server.memory.store import refusals
    from server.memory.workers.embedding import _stubs_still_served

    world = World(monkeypatch, {"keep": 1}, {"keep": 1})

    async def refused(*_args, **_kwargs):
        return True

    monkeypatch.setattr(refusals, "_matches_clickhouse", refused)
    kept, _ = await _stubs_still_served([world.stub], [], datetime.now(UTC))
    assert kept == []


@pytest.mark.parametrize("value", ["hello", 4, True, {}, {"keep": None}])
async def test_empty_projection_and_scalars_use_the_complete_value(monkeypatch, value):
    world = World(monkeypatch, value, value)
    world.sources[identity_key(world.source)] = world.source.model_copy(update={"value_json": "{}"})
    assert await shared.shared_embedding_source(world.stub, ch=world.ch) is not None


@pytest.mark.parametrize("projection", ["{}", "broken", "null", "[]", '{"keep":2}'])
async def test_only_an_actual_nonempty_native_object_proves_a_lossy_copy(monkeypatch, projection):
    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    world.sources[identity_key(world.source)] = world.source.model_copy(
        update={"value_json": projection}
    )
    assert await shared.shared_embedding_source(world.stub, ch=world.ch) is None


async def test_complete_copy_keeps_current_attestation_and_fixedstring_hash(monkeypatch):
    world = World(monkeypatch, {"keep": 1}, {"keep": 1})
    world.sources[identity_key(world.source)] = world.source.model_copy(
        update={
            "verified_by": "human:writer",
            "verified_sha256": sha256_value(world.source.value),
        }
    )
    world.stub["content_sha256"] = world.stub["content_sha256"].encode()
    vector = {**world.stub, "embedding_dim": 3, "embedding": [1, 2, 3], "version": 101}
    assert await shared.repair_shared_embeddings([vector], ch=world.ch) == [vector]
    assert world.ch.inserted("memory_embeddings")[0]["verified"] == 1


@pytest.mark.parametrize("change", ["source", "projection", "candidate", "shared", "demote"])
async def test_original_proof_is_rechecked_after_provider_work(monkeypatch, change):
    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    proof = await shared.shared_embedding_source(world.stub, ch=world.ch)
    assert proof is not None
    if change == "source":
        world.sources[identity_key(world.source)] = world.source.model_copy(
            update={"value": {"keep": 1, "empty": {"new": 1}}, "version": 99}
        )
    elif change == "projection":
        world.sources[identity_key(world.source)] = world.source.model_copy(
            update={"value_json": '{"keep":2}'}
        )
    elif change == "candidate":
        missing = next(key for key, head in proof.heads.items() if head is None)
        fields = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
        world.sources[missing] = world.source.model_copy(
            update=dict(zip(fields, missing, strict=True))
        )
    elif change == "shared":
        world.canonical["promotion_event"] = "replaced"
    else:
        world.canonical["tombstoned_at"] = datetime.now(UTC)
    vector = {**world.stub, "embedding_dim": 3, "embedding": [1, 2, 3], "version": 101}
    assert (
        await shared.repair_shared_embeddings(
            [vector],
            ch=world.ch,
            proofs={("o", "n", "target/key"): proof},
        )
        == []
    )
    assert not world.ch.inserted("memory_embeddings")


@pytest.mark.parametrize("refuse", ["full", "copy", "other_user"])
async def test_policy_checks_both_values_and_all_possible_users(monkeypatch, refuse):
    from server.memory.store import refusals

    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    seen = []
    real = refusals.check_clickhouse

    async def check(ch, rows):
        seen.extend(rows)
        if refuse == "full":
            assert any(json.loads(row["value"]) == world.source.value for row in rows)
        elif refuse == "copy":
            assert any(json.loads(row["value"]) == {"keep": 1} for row in rows)
        else:
            assert {row["user_id"] for row in rows} >= {"u", "u/s"}
        await real(ch, rows)

    async def denied(*_args, **_kwargs):
        return True

    monkeypatch.setattr(refusals, "check_clickhouse", check)
    monkeypatch.setattr(refusals, "_matches_clickhouse", denied)
    assert await shared.repair_shared_embeddings([world.stub], ch=world.ch) == []
    assert seen and not world.ch.inserted("memory_embeddings")


async def run_world_worker(monkeypatch, world, provider, *, find_stubs=None):
    import server.memory.store as repo
    from server.memory.workers import embedding as worker

    async def stubs(**_kwargs):
        return [dict(world.stub)]

    async def empty(**_kwargs):
        return []

    async def no_copies(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(repo, "find_embedding_stubs", find_stubs or stubs)
    monkeypatch.setattr(repo, "find_memories_without_embedding_rows", empty)
    monkeypatch.setattr(repo, "retire_copies_under_unembedded_heads", no_copies)
    monkeypatch.setattr(repo, "index_late_rows", no_copies)
    monkeypatch.setattr(worker, "_refresh_entities", no_copies)
    monkeypatch.setattr(worker, "get_embedder", lambda: provider)
    return await worker.run_pass(worker.EmbeddingWorkerConfig(batch_size=10))


@pytest.mark.parametrize("change", [None, "source", "shared", "refusal"])
async def test_complete_worker_uses_the_provider_before_proof_at_publication(monkeypatch, change):
    from server.memory.store import refusals

    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    calls = []

    class Provider:
        model_name, dim = "fake", 3

        async def embed_many(self, texts):
            calls.extend(texts)
            if change == "source":
                world.sources[identity_key(world.source)] = world.source.model_copy(
                    update={"sensitivity": "high"}
                )
            elif change == "shared":
                world.canonical["promotion_event"] = "replacement"
            elif change == "refusal":

                async def denied(*_args, **_kwargs):
                    return True

                monkeypatch.setattr(refusals, "_matches_clickhouse", denied)
            return [[1.0, 2.0, 3.0] for _ in texts]

    result = await run_world_worker(monkeypatch, world, Provider())
    assert calls == [world.stub["content_excerpt"]]
    assert result.embedded_count == int(change is None)
    assert len(world.ch.inserted("memory_embeddings")) == int(change is None)
    if change is None:
        row = world.ch.inserted("memory_embeddings")[0]
        assert row["content_sha256"] == sha256_value({"keep": 1})
        assert row["verified"] == 0 and row["embedding_dim"] == 3


async def test_withheld_cross_model_fill_keeps_its_old_stub_for_retry(monkeypatch):
    from server.memory.store.inserts import insert_embedding_rows
    from server.memory.workers.embedding import _replacement_rows

    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    proof = await shared.shared_embedding_source(world.stub, ch=world.ch)
    assert proof is not None
    world.canonical["promotion_event"] = "replaced"

    class NewModel:
        model_name, dim = "new-model", 3

    rows = _replacement_rows(world.stub, [1, 2, 3], NewModel(), [], datetime.now(UTC))
    assert len(rows) == 2
    assert (
        await insert_embedding_rows(
            rows,
            ch=world.ch,
            shared_proofs={("o", "n", "target/key"): proof},
        )
        == []
    )
    assert not world.ch.inserted("memory_embeddings")
    assert not [call for call in world.ch.calls if call.kind == "execute"]


@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
@pytest.mark.parametrize("cleanup_landed", [False, True])
async def test_cross_model_cleanup_unknown_outcome_converges_on_worker_retry(
    monkeypatch, memory_insert_keeper, failure, cleanup_landed
):
    from server.core import lease_writes
    from server.memory.store.shared_target import _name

    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    heads = world.track_embedding_heads(monkeypatch)
    delete = world.ch.execute
    calls, cleanup_attempts = [], []
    cleanup_started = asyncio.Event()

    async def uncertain_delete(sql, params=None, **kwargs):
        cleanup_attempts.append(dict(params))
        assert params["embedding_model"] == world.stub["embedding_model"]
        assert params["version"] == world.stub["version"] + 1
        assert heads["new-model"]["embedding_dim"] == 3
        if cleanup_landed:
            await delete(sql, params=params, **kwargs)
        if failure is asyncio.CancelledError:
            cleanup_started.set()
            await asyncio.Event().wait()
        raise failure("old model cleanup outcome unknown")

    async def stubs(**_kwargs):
        return [
            dict(row)
            for row in heads.values()
            if row["embedding_dim"] == 0 and row["tombstoned_at"] is None
        ]

    class Provider:
        model_name, dim = "new-model", 3

        async def embed_many(self, texts):
            calls.extend(texts)
            return [[1.0, 2.0, 3.0] for _ in texts]

    monkeypatch.setattr(world.ch, "execute", uncertain_delete)
    worker = asyncio.create_task(run_world_worker(monkeypatch, world, Provider(), find_stubs=stubs))
    try:
        if failure is asyncio.CancelledError:
            async with asyncio.timeout(3):
                await cleanup_started.wait()
            worker.cancel("old model cleanup outcome unknown")
        with pytest.raises(failure, match="cleanup outcome unknown"):
            await worker
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert calls == [world.stub["content_excerpt"]]
    assert len(cleanup_attempts) == 1
    assert len(world.ch.inserted("memory_embeddings")) == 1
    vector = dict(heads["new-model"])
    assert vector["content_sha256"] == sha256_value({"keep": 1})
    assert vector["content_excerpt"] == world.stub["content_excerpt"]
    assert vector["embedding"] == [1.0, 2.0, 3.0]
    assert vector["version"] == 101 and vector["verified"] == 0
    assert ("fake" in heads) is not cleanup_landed
    assert memory_insert_keeper.holder(_name("o", "n", "target/key")) is None
    assert memory_insert_keeper.keys
    retained = dict(memory_insert_keeper.keys)

    monkeypatch.setattr(world.ch, "execute", delete)
    memory_insert_keeper.advance(
        lease_writes.lease_ttl_s(lease_writes.rmt_carry.send_bound_s()) + 1
    )
    retry = await run_world_worker(monkeypatch, world, Provider(), find_stubs=stubs)
    assert retry.embedded_count == int(not cleanup_landed)
    assert retry.failed_count == retry.poisoned_count == 0
    assert calls == [world.stub["content_excerpt"]] * (1 if cleanup_landed else 2)
    assert heads == {"new-model": vector}
    assert len(world.ch.inserted("memory_embeddings")) == (1 if cleanup_landed else 2)
    assert len(world.ch.statements("DELETE FROM loom.memory_embeddings")) == 1
    if cleanup_landed:
        # An idle pass does not sweep expired holders; the next writer can take them.
        assert memory_insert_keeper.keys == retained
        assert all(
            row["renewed"] + row["ttl"] < memory_insert_keeper.now() for row in retained.values()
        )
        async with lease_writes.fenced_many(list(retained), ch=memory_insert_keeper):
            assert all(
                memory_insert_keeper.holder(name) != row["holder"] for name, row in retained.items()
            )
    assert memory_insert_keeper.keys == {}

    idle = await run_world_worker(monkeypatch, world, Provider(), find_stubs=stubs)
    assert idle.embedded_count == idle.failed_count == idle.poisoned_count == 0
    assert calls == [world.stub["content_excerpt"]] * (1 if cleanup_landed else 2)
    assert heads == {"new-model": vector}
    assert len(world.ch.statements("DELETE FROM loom.memory_embeddings")) == 1


@pytest.mark.parametrize("unavailable", [False, True])
async def test_complete_worker_never_sends_an_observed_refusal_or_unreadable_policy(
    monkeypatch, unavailable
):
    from server.core.errors import BackendUnavailableError
    from server.memory.store import refusals

    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})

    async def denied(*_args, **_kwargs):
        if unavailable:
            raise BackendUnavailableError("policy unavailable")
        return True

    class Provider:
        model_name, dim = "fake", 3

        async def embed_many(self, texts):
            pytest.fail("Refused bytes reached the provider")

    monkeypatch.setattr(refusals, "_matches_clickhouse", denied)
    result = await run_world_worker(monkeypatch, world, Provider())
    assert result.embedded_count == 0 and not world.ch.inserted("memory_embeddings")


@pytest.mark.parametrize("attempts", [0, 4])
async def test_complete_worker_retry_and_poison_preserve_the_saved_copy(monkeypatch, attempts):
    world = World(monkeypatch, {"keep": 1, "empty": {}}, {"keep": 1})
    world.stub["embed_attempts"] = attempts
    calls = []

    class Provider:
        model_name, dim = "fake", 3

        async def embed_many(self, texts):
            calls.extend(texts)
            raise RuntimeError("deterministic provider rejection")

    result = await run_world_worker(monkeypatch, world, Provider())
    assert calls == [world.stub["content_excerpt"]]
    assert result.embedded_count == 0
    assert result.failed_count == int(attempts == 0)
    assert result.poisoned_count == int(attempts == 4)
    row = world.ch.inserted("memory_embeddings")[0]
    assert row["content_sha256"] == world.stub["content_sha256"]
    assert row["content_excerpt"] == world.stub["content_excerpt"]
    assert row["embed_attempts"] == attempts + 1
    assert row["embedding_dim"] == 0 and row["version"] == world.stub["version"] + 1


@pytest.mark.parametrize("change", [None, "durable", "transaction"])
async def test_postgres_admission_locks_missing_candidates_and_rechecks_authority(
    monkeypatch, change
):
    from contextlib import asynccontextmanager

    from server.core import pg
    from server.memory.store import pg_memory

    world = World(monkeypatch, {"keep": 1}, {"keep": 1})
    proof = await shared.shared_embedding_source(world.stub, ch=world.ch)
    assert proof is not None
    calls = []

    class Connection:
        async def execute(self, sql, *args):
            calls.append((sql, args))

        async def fetch(self, *_args):
            return []

        async def fetchval(self, *_args):
            return None

    @asynccontextmanager
    async def transaction():
        yield Connection()

    async def heads(keys, **kwargs):
        assert kwargs.get("durable") is True
        return snapshots(change == "durable")

    async def locked(conn, keys, **kwargs):
        assert kwargs.get("lock") is True
        assert set(keys) == set(proof.heads)
        return snapshots(change == "transaction")

    def snapshots(moved):
        source = world.source.model_copy(update={"version": 999}) if moved else world.source
        return {identity_key(source): build_memory_version_row(source)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_memory, "heads_on_connection", locked)
    vector = {**world.stub, "embedding_dim": 3, "embedding": [1, 2, 3], "version": 101}
    result = await shared.repair_shared_embeddings(
        [vector],
        ch=world.ch,
        proofs={("o", "n", "target/key"): proof},
    )
    assert result == ([vector] if change is None else [])
    if change != "durable":
        exclusive = [args[0] for sql, args in calls if "pg_advisory_xact_lock(" in sql]
        assert {json.loads(scope)[2] for scope in exclusive} >= {"u", "u/s"}
        assert all(json.loads(scope)[0] == "user_id" for scope in exclusive)
