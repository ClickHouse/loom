"""memory.promote / memory.demote + shared memory plane.

Covers the explicit promotion path:
  - promote inserts a row into loom.shared and a scope='shared' embedding
  - cross-agent visibility: A promotes; B finds the memory under scope='shared'
  - demote tombstones the shared row + embedding (no longer searchable)
  - demote outside the reversal window still works (was_reversible=False)
  - demote of a non-existent shared key is an idempotent no-op
  - source memory's private layer is unaffected by promote/demote
  - audit_log records both events
  - a definition is promoted from its namespace-wide row with the hash memory.get serves
  - a promotion and a demotion move the namespace's memory write mark
  - memory.definitions.list writes no row
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


# ch_client fixture comes from tests/conftest.py (env-aware so Cloud runs work)


@pytest.fixture
async def shared_repair_connection(control_plane_url: str):
    import httpx

    from server.core import pg
    from server.core.ch import get_client

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as client:
        response = await client.get("/v1/health")
        response.raise_for_status()
        authority = response.json()["storage_authority"]
    assert authority == ("postgres" if pg.enabled() else "clickhouse"), (
        "the test process and server must use the same storage authority"
    )
    ch = get_client()
    await ch.connect()
    try:
        yield authority
    finally:
        await pg.close_pool()
        await ch.disconnect()


@pytest.mark.asyncio
async def test_pg_shared_worker_cannot_borrow_a_lossy_clickhouse_projection(
    shared_repair_connection,
    ch_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PG's full head cannot prove a lossy copy using ClickHouse's native projection."""
    from server.core import pg
    from server.core.hashing import served_row_value
    from server.memory.store import pg_memory
    from server.memory.store.rows import identity_key
    from server.memory.workers import embedding
    from tests.integration._resources import unique_org
    from tests.integration.test_embedding_worker import (
        RecordingRepairEmbedder,
        seed_repair_source,
        seed_shared_repair_stub,
        shared_repair_vectors,
    )

    if shared_repair_connection != "postgres":
        pytest.skip("requires the Postgres authority")
    assert pg.enabled() and os.environ.get("LOOM_PG_DSN")
    org, ns = unique_org("pg-shared-copy"), f"copy-{uuid.uuid4().hex[:8]}"
    value = {"keep": 1, "clear": None, "nested": {"ok": 2, "empty": {}, "clear": None}}
    copy = {"keep": 1, "nested": {"ok": 2}}
    source = await seed_repair_source(org, ns, value)
    heads = await pg_memory.heads_by_keys([identity_key(source)], durable=True)
    head = heads[identity_key(source)]
    assert json.loads(head["value"]) == value
    assert served_row_value(head) == value and served_row_value(head) != copy
    native = ch_client.query(
        "SELECT toJSONString(value_json) FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'source/key'",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert json.loads(native[0][0]) == copy
    await seed_shared_repair_stub(org, ns, copy)
    before = shared_repair_vectors(ch_client, org, ns)
    embedder = RecordingRepairEmbedder()
    monkeypatch.setattr(embedding, "get_embedder", lambda: embedder)
    cfg = embedding.EmbeddingWorkerConfig(org_filter=org, namespace_filter=ns)
    for _ in range(2):
        result = await embedding.run_pass(cfg)
        assert result.embedded_count == result.failed_count == result.poisoned_count == 0
    assert embedder.texts == []
    assert shared_repair_vectors(ch_client, org, ns) == before


@pytest.mark.asyncio
async def test_full_promotion_stub_is_repaired_under_the_actual_authority(
    shared_repair_connection,
    ch_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real promote handler saves full content after inline failure; the worker fills it."""
    from server.core.hashing import hash_text, sha256_value
    from server.memory.api.models_lifecycle import MemoryPromoteInput
    from server.memory.app import promote
    from server.memory.domain.excerpt import build_excerpt
    from server.memory.workers import embedding
    from tests.integration._resources import unique_org
    from tests.integration.test_embedding_worker import (
        RecordingRepairEmbedder,
        seed_repair_source,
        shared_repair_vectors,
    )

    class FailingInline(RecordingRepairEmbedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            self.texts.extend(texts)
            raise RuntimeError("controlled inline fake failure")

    org, ns = unique_org("full-shared-copy"), f"copy-{uuid.uuid4().hex[:8]}"
    value = {"keep": 1, "clear": None, "nested": {"ok": 2, "empty": {}, "clear": None}}
    await seed_repair_source(org, ns, value)
    inline = FailingInline()
    inline.model_name = "fake-ngram-1024"
    monkeypatch.setattr(promote, "get_embedder", lambda: inline)
    result = await promote.handle_memory_promote(
        MemoryPromoteInput(
            org=org,
            namespace=ns,
            agent="w",
            user_id="-",
            session_id="-",
            memory_key="source/key",
            target_key="target/key",
        )
    )
    assert result.shared_memory_key == "target/key"
    saved = ch_client.query(
        "SELECT value, promoted_from, version FROM loom.shared FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'target/key'",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert len(saved) == 1 and json.loads(saved[0][0]) == value
    assert saved[0][1] == [f"{org}/{ns}/w/-/-/source/key"]
    before = shared_repair_vectors(ch_client, org, ns)
    assert len(before) == 1 and before[0]["embedding_dim"] == 0
    excerpt = build_excerpt(saved[0][0], memory_key="source/key")
    assert inline.texts == [excerpt]
    assert before[0]["content_excerpt"] == excerpt
    assert hash_text(before[0]["content_sha256"]) == sha256_value(value)
    embedder = RecordingRepairEmbedder()
    monkeypatch.setattr(embedding, "get_embedder", lambda: embedder)
    cfg = embedding.EmbeddingWorkerConfig(org_filter=org, namespace_filter=ns)
    repaired = await embedding.run_pass(cfg)
    assert repaired.embedded == [{"namespace": ns, "memory_key": "target/key"}]
    assert not repaired.failed and not repaired.poisoned
    assert embedder.texts == [excerpt]
    rows = shared_repair_vectors(ch_client, org, ns)
    assert len(rows) == 1
    live = [r for r in rows if r["tombstoned_at"] is None]
    assert len(live) == 1
    vector = live[0]
    assert vector["embedding_model"] == embedder.model_name
    assert vector["embedding_dim"] == embedder.dim
    assert vector["embedding"] == pytest.approx(embedder._embed_raw(excerpt), abs=0.002)
    assert hash_text(vector["content_sha256"]) == sha256_value(value)
    assert vector["content_excerpt"] == excerpt and vector["verified"] == 1
    assert int(vector["version"]) == int(before[0]["version"]) + 1
    assert not any(r["embedding_model"] == inline.model_name for r in rows)
    second = await embedding.run_pass(cfg)
    assert second.embedded_count == second.failed_count == second.poisoned_count == 0
    assert embedder.texts == [excerpt]
    assert shared_repair_vectors(ch_client, org, ns) == rows
    assert (
        ch_client.query(
            "SELECT value, promoted_from, version FROM loom.shared FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'target/key'",
            parameters={"org": org, "ns": ns},
        ).result_rows
        == saved
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", ["existing", "missing"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_pg_shared_admission_blocks_candidate_writes_until_release(
    shared_repair_connection, monkeypatch: pytest.MonkeyPatch, candidate: str, cancel: bool
) -> None:
    """Real PG locks protect existing heads and first inserts; cancellation releases them."""
    from server.core import pg
    from server.core.ch import get_client
    from server.core.hashing import sha256_value
    from server.memory import store as M
    from server.memory.store import pg_memory, refusals, shared
    from server.memory.store.rows import identity_key
    from server.memory.store.shared_target import shared_target
    from server.settings import settings
    from tests.integration._resources import unique_org
    from tests.integration.test_embedding_worker import seed_repair_source, seed_shared_repair_stub

    if shared_repair_connection != "postgres":
        pytest.skip("requires the Postgres authority")
    org, ns = unique_org("pg-shared-lock"), f"lock-{uuid.uuid4().hex[:8]}"
    source = await seed_repair_source(org, ns, {"keep": 1})
    stub = await seed_shared_repair_stub(org, ns, {"keep": 1})
    ch = get_client()
    proof = await shared.shared_embedding_source(stub, ch=ch)
    assert proof is not None
    key = (
        identity_key(source)
        if candidate == "existing"
        else next(key for key, head in proof.heads.items() if head is None)
    )
    row = {
        **source,
        **dict(
            zip(
                ("org", "namespace", "agent", "user_id", "session_id", "memory_key"),
                key,
                strict=True,
            )
        ),
        "memory_id": str(uuid.uuid4()) if candidate == "missing" else source["memory_id"],
        "value": '{"changed":2}',
        "value_json": '{"changed":2}',
        "content_sha256": sha256_value({"changed": 2}),
        "version": M.next_version(),
    }
    admitted, release, writer_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writer_pid = None
    real_lock = refusals.lock_postgres

    async def observe_lock(conn, rows, **kwargs):
        nonlocal writer_pid
        if not kwargs.get("forgetting") and any(r["org"] == org for r in rows):
            writer_pid = conn.get_server_pid()
            writer_started.set()
        await real_lock(conn, rows, **kwargs)

    monkeypatch.setattr(refusals, "lock_postgres", observe_lock)

    async def publication():
        async with refusals.source_publication(
            ch,
            proof.source,
            "target/key",
            shared_copy=proof.shared,
            candidate_heads=proof.heads,
            refusal_users=proof.users,
        ):
            admitted.set()
            await release.wait()

    publisher = asyncio.create_task(publication())
    writer = None
    try:
        await asyncio.wait_for(admitted.wait(), 10)
        # Commit only: no ClickHouse fence can mask the PostgreSQL lock under test.
        writer = asyncio.create_task(M.insert_memory_versions([row], publish_now=False, ch=ch))
        await asyncio.wait_for(writer_started.wait(), 10)
        async with asyncio.timeout(5), pg.dedicated() as conn:
            while not await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_locks"
                " WHERE pid=$1 AND locktype='advisory' AND NOT granted)",
                writer_pid,
            ):
                assert not writer.done()
                await asyncio.sleep(0.01)
        assert not writer.done()
        if cancel:
            publisher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await publisher
        else:
            release.set()
            await publisher
        assert await asyncio.wait_for(writer, 10) == 1
        heads = await pg_memory.heads_by_keys([key], include_tombstoned=True, durable=True)
        assert json.loads(heads[key]["value"]) == {"changed": 2}
        assert heads[key]["version"] == row["version"]
        # The old proof cannot publish after either candidate changed.
        vector = {
            **stub,
            "embedding": [1.0] * settings.embedding_dim,
            "embedding_dim": settings.embedding_dim,
        }
        assert (
            await shared.repair_shared_embeddings(
                [vector], ch=ch, proofs={(org, ns, "target/key"): proof}
            )
            == []
        )
        async with asyncio.timeout(5), shared_target(ch, org, ns, "target/key"):
            pass
    finally:
        release.set()
        for task in (writer, publisher):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (writer, publisher) if t is not None), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_pg_shared_repair_requires_a_successful_durable_read(
    shared_repair_connection, ch_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An actual failed PG durable transaction publishes nothing; retry uses the saved proof."""
    from server.core import pg
    from server.core.ch import get_client
    from server.memory.store import shared
    from server.settings import settings
    from tests.integration._resources import unique_org
    from tests.integration.test_embedding_worker import (
        seed_repair_source,
        seed_shared_repair_stub,
        shared_repair_vectors,
    )

    if shared_repair_connection != "postgres":
        pytest.skip("requires the Postgres authority")
    org, ns = unique_org("pg-shared-durable"), f"durable-{uuid.uuid4().hex[:8]}"
    await seed_repair_source(org, ns, {"keep": 1})
    stub = await seed_shared_repair_stub(org, ns, {"keep": 1})
    ch = get_client()
    proof = await shared.shared_embedding_source(stub, ch=ch)
    assert proof is not None
    before = shared_repair_vectors(ch_client, org, ns)
    vector = {
        **stub,
        "embedding": [1.0] + [0.0] * (settings.embedding_dim - 1),
        "embedding_dim": settings.embedding_dim,
        "embedding_model": "fake-shared-durable",
        "version": stub["version"] + 1,
    }
    proofs = {(org, ns, "target/key"): proof}
    with monkeypatch.context() as patch:
        # Fail the real logical-message transaction after reading the authority heads.
        patch.setattr(pg, "DURABLE_MESSAGE", "SELECT 1 / 0")
        with pytest.raises(pg.PostgresRefusedError):
            await shared.repair_shared_embeddings([vector], ch=ch, proofs=proofs)
    assert shared_repair_vectors(ch_client, org, ns) == before
    assert await shared.repair_shared_embeddings([vector], ch=ch, proofs=proofs) == [vector]
    rows = shared_repair_vectors(ch_client, org, ns)
    assert [r["embedding_dim"] for r in rows if r["embedding_model"] == "fake-shared-durable"] == [
        settings.embedding_dim
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("change_at", ["provider", "transaction"])
async def test_pg_shared_worker_rechecks_full_heads_when_the_mirror_lags(
    shared_repair_connection, ch_client, monkeypatch: pytest.MonkeyPatch, change_at: str
) -> None:
    """A real unmirrored PG edit after provider admission cannot publish the old vector."""
    from server.core.ch import get_client
    from server.core.hashing import sha256_value
    from server.memory import store as M
    from server.memory.store import pg_memory
    from server.memory.store.rows import identity_key
    from server.memory.workers import embedding
    from tests.integration._resources import unique_org
    from tests.integration.test_embedding_worker import (
        RecordingRepairEmbedder,
        seed_repair_source,
        seed_shared_repair_stub,
        shared_repair_vectors,
    )

    if shared_repair_connection != "postgres":
        pytest.skip("requires the Postgres authority")
    org, ns = unique_org("pg-shared-recheck"), f"recheck-{uuid.uuid4().hex[:8]}"
    value = {"keep": 1, "clear": None}
    source = await seed_repair_source(org, ns, value)
    await seed_shared_repair_stub(org, ns, value)
    changed = {**value, "clear": "edited"}
    row = {
        **source,
        "value": json.dumps(changed),
        "value_json": json.dumps(changed),
        "content_sha256": sha256_value(changed),
        "version": M.next_version(),
    }
    before = shared_repair_vectors(ch_client, org, ns)
    sent = False
    moved = False
    heads_by_keys = pg_memory.heads_by_keys

    async def edit():
        nonlocal moved
        assert not moved
        await M.insert_memory_versions([row], publish_now=False, ch=get_client())
        moved = True

    async def move_after_durable_read(keys, **kwargs):
        heads = await heads_by_keys(keys, **kwargs)
        if change_at == "transaction" and sent and not moved and kwargs.get("durable"):
            await edit()
        return heads

    class EditingProvider(RecordingRepairEmbedder):
        async def embed_many(self, texts):
            nonlocal sent
            sent = True
            if change_at == "provider":
                await edit()
            return await super().embed_many(texts)

    provider = EditingProvider()
    monkeypatch.setattr(pg_memory, "heads_by_keys", move_after_durable_read)
    monkeypatch.setattr(embedding, "get_embedder", lambda: provider)
    result = await embedding.run_pass(embedding.EmbeddingWorkerConfig(org_filter=org))
    assert sent and moved and len(provider.texts) == 1
    assert result.embedded_count == result.failed_count == result.poisoned_count == 0
    assert shared_repair_vectors(ch_client, org, ns) == before
    heads = await heads_by_keys([identity_key(source)], durable=True)
    assert json.loads(heads[identity_key(source)]["value"]) == changed
    mirror = ch_client.query(
        "SELECT value FROM loom.memory FINAL WHERE org={org:String} AND namespace={ns:String}"
        " AND memory_key='source/key'",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert json.loads(mirror[0][0]) == value


@pytest.fixture
async def detector(control_plane_url: str, mint_test_token):
    """agent-pipeline's Detector — writes the original learning.

    memory.promote / memory.demote are ADMIN-role ops (the explicit
    sharing path is privileged); both agents in this module use an
    admin token so they can drive the promote/demote/cross-agent flow.
    """
    from loom import Agent

    ns = f"sh-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org="clickhouse", namespaces=["*"], roles=["admin", "writer"])
    async with Agent(
        org="clickhouse",
        namespace=ns,
        agent="detector",
        base_url=control_plane_url,
        api_key=tok,
    ) as a:
        yield a


@pytest.fixture
async def validator(detector, control_plane_url: str, mint_test_token):
    """Different agent in the same namespace — should see the promoted memory."""
    from loom import Agent

    tok = mint_test_token(org="clickhouse", namespaces=["*"], roles=["admin", "writer"])
    async with Agent(
        org="clickhouse",
        namespace=detector.namespace,
        agent="validator",
        base_url=control_plane_url,
        api_key=tok,
    ) as a:
        yield a


# ============================================================
# promote
# ============================================================


@pytest.mark.asyncio
async def test_promote_writes_shared_row(detector, ch_client) -> None:
    """memory.promote inserts into loom.shared with provenance."""
    await detector.memory.set(
        "lesson_x",
        {"pattern": "always guard nullable Maybe<T> with explicit check"},
        memory_type="semantic",
    )
    result = await detector.memory.promote(
        "lesson_x",
        rationale="observed in 3 unrelated PRs",
    )
    assert "shared_memory_key" in result
    assert result["shared_memory_key"] == "lesson_x"
    assert "promotion_event" in result
    assert "reversible_until" in result

    rows = ch_client.query(
        """
        SELECT memory_key, memory_type, promoted_by, rationale
        FROM loom.shared FINAL
        WHERE org = 'clickhouse' AND namespace = {ns:String}
        """,
        parameters={"ns": detector.namespace},
    ).result_rows
    assert len(rows) == 1
    assert rows[0][0] == "lesson_x"
    assert rows[0][1] == "semantic"
    assert "3 unrelated PRs" in rows[0][3]


@pytest.mark.asyncio
async def test_promote_then_cross_agent_search_finds_it(detector, validator) -> None:
    """Agent A promotes; Agent B searches scope='shared' and finds it."""
    await detector.memory.set(
        "shared_finding",
        {"text": "race condition in concurrent MergeTree part removal"},
        memory_type="semantic",
    )
    await detector.memory.promote("shared_finding", rationale="cross-agent learning")

    hits = await validator.memory.search(
        "race condition in concurrent MergeTree part removal",
        memory_type="semantic",
        scope="shared",
        top_k=5,
    )
    keys = {h.memory_key for h in hits}
    assert "shared_finding" in keys


@pytest.mark.asyncio
async def test_promote_does_not_affect_private(detector) -> None:
    """The original private memory still exists after promotion."""
    await detector.memory.set("k1", {"v": 1}, memory_type="semantic")
    await detector.memory.promote("k1", rationale="x")

    private = await detector.memory.get("k1")
    assert private is not None
    assert private["value"] == {"v": 1}


@pytest.mark.asyncio
async def test_promote_nonexistent_source_returns_404(detector) -> None:
    """Promoting a memory that doesn't exist raises NotFound."""
    with pytest.raises(Exception) as ei:
        await detector.memory.promote("never-existed")
    assert "RESOURCE_NOT_FOUND" in str(ei.value)


@pytest.mark.asyncio
async def test_promote_with_target_key_rename(detector, ch_client) -> None:
    """target_key overrides the shared memory_key."""
    await detector.memory.set("private_k", "v1", memory_type="semantic")
    await detector.memory.promote("private_k", target_key="public_k")

    rows = ch_client.query(
        """
        SELECT memory_key FROM loom.shared FINAL
        WHERE org = 'clickhouse' AND namespace = {ns:String}
        """,
        parameters={"ns": detector.namespace},
    ).result_rows
    keys = {r[0] for r in rows}
    assert "public_k" in keys
    assert "private_k" not in keys


# ============================================================
# demote
# ============================================================


@pytest.mark.asyncio
async def test_demote_within_window_tombstones(detector, validator, ch_client) -> None:
    """Demote within reversible_until → was_reversible=True, search no longer finds it."""
    await detector.memory.set(
        "tmp_lesson",
        {"text": "memory leak in materialized view background merge"},
        memory_type="semantic",
    )
    await detector.memory.promote("tmp_lesson", reversible_for_days=7)

    # Before demote: Validator can find it via shared search
    pre = await validator.memory.search("memory leak materialized view", scope="shared", top_k=5)
    assert any(h.memory_key == "tmp_lesson" for h in pre)

    # Demote
    result = await detector.memory.demote("tmp_lesson", rationale="false positive")
    assert result["demoted"] is True
    assert result["was_reversible"] is True
    assert result["tombstoned_at"] is not None

    # After demote: shared search no longer finds it
    post = await validator.memory.search("memory leak materialized view", scope="shared", top_k=5)
    assert not any(h.memory_key == "tmp_lesson" for h in post)

    # The shared row is now tombstoned
    rows = ch_client.query(
        """
        SELECT memory_key, tombstoned_at FROM loom.shared FINAL
        WHERE org = 'clickhouse' AND namespace = {ns:String}
          AND memory_key = 'tmp_lesson'
        """,
        parameters={"ns": detector.namespace},
    ).result_rows
    assert len(rows) == 1
    assert rows[0][1] is not None


@pytest.mark.asyncio
async def test_demote_nonexistent_is_noop(detector) -> None:
    """Demoting a memory that was never promoted is a no-op."""
    result = await detector.memory.demote("never-promoted")
    assert result["demoted"] is False
    assert result["was_reversible"] is False


@pytest.mark.asyncio
async def test_demote_then_re_promote_works(detector) -> None:
    """A demoted key can be re-promoted (new version supersedes the tombstone)."""
    await detector.memory.set("renewable", {"v": 1}, memory_type="semantic")
    await detector.memory.promote("renewable")
    await detector.memory.demote("renewable")
    # Re-promote with new content
    await detector.memory.set("renewable", {"v": 2}, memory_type="semantic")
    result = await detector.memory.promote("renewable")
    assert result["shared_memory_key"] == "renewable"


# ============================================================
# audit
# ============================================================


@pytest.mark.asyncio
async def test_promote_and_demote_emit_audit_rows(detector, ch_client) -> None:
    """Both memory.promote and memory.demote are flagged audit=True."""
    await detector.memory.set("audited", {"v": 1}, memory_type="semantic")
    await detector.memory.promote("audited", rationale="for the audit trail")
    await detector.memory.demote("audited", rationale="rolled back")

    rows = ch_client.query(
        """
        SELECT event_type FROM loom.audit_log
        WHERE namespace = {ns:String} AND event_type IN ('memory.promote', 'memory.demote')
        """,
        parameters={"ns": detector.namespace},
    ).result_rows
    event_types = {r[0] for r in rows}
    assert "memory.promote" in event_types
    assert "memory.demote" in event_types


@pytest.mark.asyncio
async def test_a_definition_is_promoted_with_the_hash_get_serves(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Through the SDK: the namespace-wide row written as agent '-', refused without a
    hash, promoted with the `content_sha256` memory.get serves, by the token's actor."""
    from loom import Agent
    from loom.errors import ValidationError

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="definer")
    value = {"term": "ARR", "aliases": ["annual recurring revenue"], "body": "Yearly revenue."}
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set("definition/arr", value, "definition", agent_id="-")
        got = await a.memory.get("definition/arr", agent_id="-")
        with pytest.raises(ValidationError) as e:  # no approved hash
            await a.memory.promote("definition/arr", agent_id="-")
        assert e.value.code == "VALIDATION_FAILED"
        shared_rows = "SELECT count() FROM loom.shared WHERE org = {org:String}"
        assert ch_client.query(shared_rows, parameters={"org": org}).result_rows == [(0,)]
        out = await a.memory.share(
            "definition/arr",
            agent_id="-",
            approved_sha256=got["content_sha256"],
            approver="lead",
            rationale="the finance glossary",
        )
    assert out["shared_memory_key"] == "definition/arr" and out["ignored_args"] == ["approver"]
    rows = ch_client.query(
        """
        SELECT memory_type, value, promoted_by, promoted_from, promoted_from_candidate_id,
               promotion_event, rationale, confidence
        FROM loom.shared FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'definition/arr'
        """,
        parameters={"org": org, "ns": ns},
    ).result_rows
    (
        (memory_type, stored, promoted_by, promoted_from, candidate, event, rationale, confidence),
    ) = rows
    assert memory_type == "definition" and json.loads(stored) == value
    assert promoted_by == "process:definer"  # the token's actor, not the body's approver
    assert promoted_from == [f"{org}/{ns}/-/-/-/definition/arr"]
    assert candidate is None and str(event) == out["promotion_event"]
    assert rationale == "the finance glossary" and confidence == 1.0


@pytest.mark.asyncio
async def test_a_name_is_held_until_its_definition_is_demoted(
    control_plane_url: str, mint_test_token
) -> None:
    """Through the server: a name another definition holds is refused, the definition's
    own revision is not, and demoting it gives the name back."""
    from loom import Agent
    from loom.errors import LoomError

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-names"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="definer")
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:

        async def promote(key: str, value: dict) -> dict:
            await a.memory.set(key, value, "definition", agent_id="-")
            got = await a.memory.get(key, agent_id="-")
            return await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])

        await promote("definition/arr", {"term": "ARR", "body": "Annual recurring revenue."})
        revenue = {"term": "Revenue", "aliases": ["arr"], "body": "Yearly income."}
        with pytest.raises(LoomError) as e:
            await promote("definition/revenue", revenue)
        assert e.value.code == "DEFINITION_NAME_TAKEN"
        assert e.value.detail["conflicting_keys"] == ["definition/arr"]
        assert e.value.detail["names"] == ["arr"]
        # Its own revision holds the name already.
        await promote("definition/arr", {"term": "ARR", "body": "Yearly recurring revenue."})
        await a.memory.demote("definition/arr")
        out = await promote("definition/revenue", revenue)
    assert out["shared_memory_key"] == "definition/revenue"


@pytest.mark.asyncio
async def test_promotions_racing_for_one_name_leave_one_holder(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Through the server: three definitions sharing a term, promoted at once, leave one
    shared row; the others are refused by name or by the namespace's claim."""
    from loom import Agent
    from loom.errors import LoomError

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-race"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="definer")
    keys = [f"definition/arr-{i}" for i in range(3)]
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:
        hashes = {}
        for key in keys:
            await a.memory.set(key, {"term": "ARR", "body": key}, "definition", agent_id="-")
            hashes[key] = (await a.memory.get(key, agent_id="-"))["content_sha256"]
        results = await asyncio.gather(
            *(a.memory.promote(k, agent_id="-", approved_sha256=hashes[k]) for k in keys),
            return_exceptions=True,
        )
    refused = [r.code for r in results if isinstance(r, LoomError)]
    assert len(refused) == 2, results
    assert set(refused) <= {"DEFINITION_NAME_TAKEN", "OVERLOADED"}
    count = ch_client.query(
        "SELECT count() FROM loom.shared FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows[0][0]
    assert count == 1


@pytest.mark.asyncio
async def test_an_mcp_agent_promotes_a_definition_as_its_description_says(
    control_plane_url: str, mint_test_token
) -> None:
    """Through MCP: memory.get of the namespace-wide row serves the hash, and
    memory.promote with agent='-' and that hash shares it."""
    import httpx
    from loom import Agent

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-mcp"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="definer")
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "definition/arr", {"term": "ARR", "body": "x"}, "definition", agent_id="-"
        )

    async def call(tool: str, arguments: dict) -> dict:
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        rpc["params"] = {"name": tool, "arguments": {"namespace": ns, **arguments}}
        headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
            r = await c.post("/mcp", json=rpc, headers=headers)
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    row = {"memory_key": "definition/arr", "agent": "-"}
    got = await call("loom_memory_get", row)
    out = await call("loom_memory_promote", {**row, "approved_sha256": got["content_sha256"]})
    assert out["shared_memory_key"] == "definition/arr"


@pytest.mark.asyncio
async def test_a_promotion_racing_a_demote_leaves_the_row_and_its_vector_agreeing(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Through the server: a definition's revision and its demote sent at once leave its
    shared row and its shared vector both live or both retired."""
    from loom import Agent

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-demote-race"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="definer")
    key = "definition/arr"
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:

        async def approved(body: str) -> str:
            await a.memory.set(key, {"term": "ARR", "body": body}, "definition", agent_id="-")
            return (await a.memory.get(key, agent_id="-"))["content_sha256"]

        first = await approved("Annual recurring revenue.")
        await a.memory.promote(key, agent_id="-", approved_sha256=first)
        revision = await approved("Yearly recurring revenue.")
        results = await asyncio.gather(
            a.memory.promote(key, agent_id="-", approved_sha256=revision),
            a.memory.demote(key),
            return_exceptions=True,
        )
    # Each answered, or found the other holding the namespace.
    for r in results:
        assert not isinstance(r, Exception) or getattr(r, "code", "") == "OVERLOADED", r
    params = {"org": org, "ns": ns, "k": key}
    live_row = ch_client.query(
        "SELECT tombstoned_at IS NULL FROM loom.shared FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        parameters=params,
    ).result_rows[0][0]
    vectors = ch_client.query(
        "SELECT countIf(tombstoned_at IS NULL), count() FROM loom.memory_embeddings FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND scope = 'shared'"
        " AND memory_key = {k:String}",
        parameters=params,
    ).result_rows[0]
    # Retired mirrors may be physically removed when their source is absent.
    assert bool(vectors[0]) == bool(live_row), (live_row, vectors)


@pytest.mark.asyncio
async def test_the_definitions_list_says_which_are_governed(
    control_plane_url: str, mint_test_token
) -> None:
    """Through the server: a promoted definition is governed until its source is edited,
    and governed again when the edit is reverted; a writer may not list."""
    from loom import Agent
    from loom.errors import AuthInsufficient

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-list"), f"def-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    writer = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="bot")
    key, value = "definition/arr", {"term": "ARR", "body": "Annual recurring revenue."}

    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=admin
    ) as a:

        async def verdict() -> tuple[str, str | None]:
            (entry,) = (await a.client.memory.definitions_list())["definitions"]
            return entry["verdict"], entry["lapse_reason"]

        await a.memory.set(key, value, "definition", agent_id="-")
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        assert await verdict() == ("governed", None)
        await a.memory.set(key, {**value, "body": "Edited."}, "definition", agent_id="-")
        assert await verdict() == ("lapsed", "changed")
        await a.memory.set(key, value, "definition", agent_id="-")
        assert await verdict() == ("governed", None)
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=writer
    ) as w:
        with pytest.raises(AuthInsufficient):
            await w.client.memory.definitions_list()


@pytest.mark.asyncio
async def test_the_definitions_list_changes_no_row(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Through the server: listing a namespace's shared definitions writes no version of
    a memory row or of a shared row."""
    from loom import Agent

    from tests.integration._eventually import eventually
    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-list-read"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key, value = "definition/arr", {"term": "ARR", "body": "Annual recurring revenue."}

    def versions() -> list[tuple[int, int]]:
        # No FINAL: a version written and not merged yet counts.
        return [
            ch_client.query(
                f"SELECT count(), max(version) FROM loom.{table}"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": org, "ns": ns},
            ).result_rows[0]
            for table in ("memory", "shared")
        ]

    async def one_of_each() -> list[tuple[int, int]] | None:
        # The rows the list would have had to write. Under the Postgres authority a first
        # write answers before ClickHouse holds its row.
        found = versions()
        return found if [count for count, _ in found] == [1, 1] else None

    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(key, value, "definition", agent_id="-")
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        before = await eventually(one_of_each, description="the definition's rows in ClickHouse")
        listed = await a.client.memory.definitions_list()
        after = versions()
    (entry,) = listed["definitions"]
    assert (entry["memory_key"], entry["verdict"]) == (key, "governed")
    assert after == before


@pytest.mark.asyncio
async def test_a_promotion_and_a_demotion_move_the_memory_write_mark(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Through the server: the namespace's memory mark reaches each shared write's time."""
    from loom import Agent

    from server.core.datetimes import as_aware_utc
    from tests.integration._resources import unique_org

    org, ns = unique_org("shared-write-mark"), f"wm-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    params = {"org": org, "ns": ns}

    async def mark_reaches(at: datetime) -> None:
        at = as_aware_utc(at)
        at_ns = int(at.timestamp() * 1e9)
        for _ in range(60):
            mark = ch_client.query(
                "SELECT max(last_write) FROM loom.namespace_write_marks"
                " WHERE org = {org:String} AND namespace = {ns:String} AND plane = 'memory'",
                parameters=params,
            ).result_rows[0][0]
            if as_aware_utc(mark) >= at:
                # Nothing else moved it: the namespace's last memory row is older.
                last_row = ch_client.query(
                    "SELECT max(version) FROM loom.memory"
                    " WHERE org = {org:String} AND namespace = {ns:String}",
                    parameters=params,
                ).result_rows[0][0]
                assert last_row < at_ns
                return
            await asyncio.sleep(0.5)
        raise AssertionError(f"the memory mark {mark} never reached {at}")

    def shared(column: str) -> datetime:
        return ch_client.query(
            f"SELECT {column} FROM loom.shared FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'note'",
            parameters=params,
        ).result_rows[0][0]

    async with Agent(
        org=org, namespace=ns, agent="bot", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set("note", "the build runs on Tuesdays", "semantic")
        # Past the mark's second, so only the shared write can move it to the row's time.
        await asyncio.sleep(1.5)
        await a.memory.promote("note")
        await mark_reaches(shared("promoted_at"))
        await asyncio.sleep(1.5)
        await a.memory.demote("note")
        await mark_reaches(shared("tombstoned_at"))


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set"])
async def test_a_definition_is_searched_only_while_its_source_exists_and_is_not_sensitive(
    control_plane_url: str, mint_test_token, op: str
) -> None:
    """Through the server: a promoted definition is found under scope='shared' by
    memory.search and memory.search_trace until its source is written again with its text
    under a `medium` label, again once it is `low`, and no longer once it is deleted."""
    from loom import Agent

    from tests.integration._resources import unique_org

    org, ns = unique_org("definition-relabel"), f"def-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key, value = "definition/arr", {"term": "ARR", "body": "Annual recurring revenue."}
    async with Agent(
        org=org, namespace=ns, agent="detector", base_url=control_plane_url, api_key=tok
    ) as a:

        async def found() -> tuple[bool, bool]:
            shared = await a.memory.search("annual recurring revenue", scope="shared", top_k=5)
            trace = await a.call(
                "memory.search_trace",
                {"namespace": ns, "query": "annual recurring revenue", "scope": "shared"},
            )
            # A withheld definition is not one the authority stopped serving.
            assert trace["stale_dropped"] == 0
            return (
                key in {h.memory_key for h in shared},
                key in {h["memory_key"] for h in trace["results"]},
            )

        async def relabel(level: str) -> None:
            entry = {"memory_key": key, "value": value, "memory_type": "definition"}
            if op == "memory.set":
                body = {"namespace": ns, "agent": "-", "sensitivity": level, **entry}
            else:
                body = {"namespace": ns, "agent": "-", "entries": [{**entry, "sensitivity": level}]}
            await a.call(op, body)

        await a.memory.set(key, value, "definition", agent_id="-")
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        assert await found() == (True, True)
        await relabel("medium")
        assert await found() == (False, False)
        await relabel("low")
        assert await found() == (True, True)
        # Its source deleted, no label says the copy may be served.
        await a.call("memory.delete", {"namespace": ns, "agent": "-", "memory_key": key})
        assert await found() == (False, False)
