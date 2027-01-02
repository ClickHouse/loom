"""Live ClickHouse tests for repo-scoped semantic `conversation.search`, rolling-upgrade
catch-up via `backfill_embedding_repos`, peer handoff preserving the surviving peer's `repo`,
and `label_set_id` isolation in derived shadows.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.embedding import get_embedder
from server.knowledge.api.models_conversations import ConversationSearchInput
from server.knowledge.app.conversations import handle_conversation_search
from server.knowledge.store import conversations as conversation_repo
from server.knowledge.store.conversations import MessageInsert, WalkedTurn
from server.settings import settings

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture(autouse=True)
async def _ch(monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.core.ch import get_client

    monkeypatch.setattr(settings, "conversation_search_min_similarity", 0.0)
    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def scope() -> tuple[str, str]:
    suffix = uuid.uuid4().hex[:12]
    return f"itest-repo-sem-{suffix}", f"ns-{suffix}"


async def _register_recording_namespace(ch: Any, org: str, ns: str) -> None:
    await ch.insert(
        "loom.namespaces",
        [
            {
                "org": org,
                "namespace": ns,
                "active": True,
                "conversation_logging_enabled": True,
            }
        ],
    )


async def _append_with_vec(
    ch: Any,
    *,
    org: str,
    ns: str,
    agent: str,
    thread_id: str,
    msg_id: str,
    content: str,
    repo: str,
    emb_repo: str | None = None,
    label_set_id: int = 0,
    ts: datetime | None = None,
) -> datetime:
    stamp = ts or naive_utc_now().replace(microsecond=0)
    embedder = get_embedder()
    vec = await embedder.embed(content)
    meta = json.dumps({"repo": repo}) if repo else "{}"
    await conversation_repo.append(
        MessageInsert(
            org=org,
            namespace=ns,
            agent=agent,
            thread_id=thread_id,
            msg_id=msg_id,
            role="user",
            content=content,
            metadata=meta,
            ts=stamp,
            writer=f"agent:{agent}",
            label_set_id=label_set_id,
        ),
        ch=ch,
    )
    if emb_repo is not None:
        row: conversation_repo.ConversationEmbeddingRow = {
            "org": org,
            "namespace": ns,
            "agent": agent,
            "thread_id": thread_id,
            "msg_id": msg_id,
            "role": "user",
            "content_excerpt": content,
            "embedding_model": embedder.model_name,
            "embedding_dim": len(vec),
            "embedding": vec,
            "user_id": "-",
            "run_id": "-",
            "embed_attempts": 1,
            "embed_last_error": "",
            "embed_failed_at": None,
            "is_saved": False,
            "saved_at": None,
            "ts": stamp,
            "writer": f"agent:{agent}",
            "repo": emb_repo,
        }
        if label_set_id:
            row["label_set_id"] = label_set_id
        await conversation_repo.insert_embedding(row, ch=ch)
    return stamp


async def _search(
    org: str, ns: str, query: str, *, mode: str, repo: str | None, agent: str = "agent-a"
) -> list[Any]:
    out = await handle_conversation_search(
        ConversationSearchInput(
            org=org,
            namespace=ns,
            agent=agent,
            query=query,
            search_mode=mode,  # type: ignore[arg-type]
            repo=repo,
            top_k=10,
            namespace_scope="this",
        )
    )
    return out.hits


@pytest.mark.asyncio
async def test_repo_filter_runs_real_vector_search_without_leakage(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    await _register_recording_namespace(_ch, org, ns)
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-alpha",
        msg_id="m1",
        content="deployment retries use exponential backoff in checkout",
        repo="repo-alpha",
        emb_repo="repo-alpha",
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-beta",
        msg_id="m1",
        content="deployment retries use exponential backoff in billing",
        repo="repo-beta",
        emb_repo="repo-beta",
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-none",
        msg_id="m1",
        content="deployment retries use exponential backoff in search",
        repo="",
        emb_repo="",
    )

    sem_alpha = await _search(
        org, ns, "deployment retries exponential backoff", mode="semantic", repo="repo-alpha"
    )
    assert [(h.ref, h.match) for h in sem_alpha] == [("session:t-alpha#1", "semantic")]

    hyb_alpha = await _search(
        org, ns, "deployment retries exponential backoff", mode="hybrid", repo="repo-alpha"
    )
    assert [(h.ref, h.match) for h in hyb_alpha] == [("session:t-alpha#1", "both")]

    sem_beta = await _search(
        org, ns, "deployment retries exponential backoff", mode="semantic", repo="repo:repo-beta"
    )
    assert [(h.ref, h.match) for h in sem_beta] == [("session:t-beta#1", "semantic")]

    assert (
        await _search(
            org, ns, "deployment retries exponential backoff", mode="semantic", repo="repo-missing"
        )
        == []
    )


@pytest.mark.asyncio
async def test_rollout_window_catchup_stamps_old_build_embeddings(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    await _register_recording_namespace(_ch, org, ns)
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=10)

    # Simulate build N-1: turn carries metadata.repo, embedding has a vector but repo=''.
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-rollout",
        msg_id="m1",
        content="canary rollout halts on elevated error budget burn",
        repo="repo-rollout",
        emb_repo="",
        ts=stamp,
    )

    # turns_to_embed skips it because embedding_dim > 0.
    owed = await conversation_repo.turns_to_embed(
        WalkedTurn(since, "", "", "", "", ""),
        since=since,
        until=now,
        limit=100,
        ch=_ch,
    )
    assert [t for t in owed if t.org == org and t.namespace == ns] == []

    # Before catch-up, repo-scoped semantic search misses the unstamped embedding.
    assert (
        await _search(org, ns, "canary rollout error budget", mode="semantic", repo="repo-rollout")
        == []
    )

    # Catch-up stamps repo without touching the vector; idempotent on a second run.
    written = await conversation_repo.backfill_embedding_repos(since=since, ch=_ch)
    assert written >= 1
    assert await conversation_repo.backfill_embedding_repos(since=since, ch=_ch) == 0

    hits = await _search(
        org, ns, "canary rollout error budget", mode="semantic", repo="repo-rollout"
    )
    assert [(h.ref, h.match) for h in hits] == [("session:t-rollout#1", "semantic")]


@pytest.mark.asyncio
async def test_backfill_embedding_repos_keeps_label_set_id_isolated(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=5)

    # Two copies of the same key with different label_set_id and different repo metadata.
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-shadow",
        msg_id="m1",
        content="shadow copy one",
        repo="repo-label-1",
        emb_repo="",
        label_set_id=101,
        ts=stamp,
    )
    await conversation_repo.append(
        MessageInsert(
            org=org,
            namespace=ns,
            agent="agent-a",
            thread_id="t-shadow",
            msg_id="m1",
            role="user",
            content="shadow copy one",
            metadata=json.dumps({"repo": "repo-label-2"}),
            ts=stamp + timedelta(seconds=1),
            writer="agent:agent-a",
            label_set_id=202,
        ),
        ch=_ch,
    )

    await conversation_repo.backfill_embedding_repos(since=since, ch=_ch)
    row = await _ch.query_one(
        "SELECT repo FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND thread_id = 't-shadow' AND msg_id = 'm1'",
        params={"org": org, "ns": ns},
    )
    assert row is not None and row["repo"] == "repo-label-1"


@pytest.mark.asyncio
async def test_peer_handoff_preserves_surviving_peers_repo(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    now = naive_utc_now().replace(microsecond=0)
    content = "shared turn logged by two agents"

    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-peer",
        msg_id="m1",
        content=content,
        repo="repo-alpha",
        emb_repo="repo-alpha",
        ts=now - timedelta(seconds=10),
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-b",
        thread_id="t-peer",
        msg_id="m1",
        content=content,
        repo="repo-beta",
        emb_repo=None,
        ts=now - timedelta(seconds=5),
    )

    await conversation_repo.tombstone_embeddings(
        org, ns, "agent-a", "t-peer", msg_ids=["m1"], when=now, ch=_ch
    )
    row = await _ch.query_one(
        "SELECT agent, repo, tombstoned_at FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND thread_id = 't-peer' AND msg_id = 'm1'",
        params={"org": org, "ns": ns},
    )
    assert row is not None
    assert row["agent"] == "agent-b"
    assert row["repo"] == "repo-beta"
    assert row["tombstoned_at"] is None


@pytest.mark.asyncio
async def test_backfill_embedding_repos_skips_erasure_held_turn_beside_eligible(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns_held = scope
    ns_ok = f"{ns_held}-ok"
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=5)

    for target_ns, tid, repo in (
        (ns_held, "t-ns-held", "repo-ns-held"),
        (ns_ok, "t-sess-held", "repo-sess-held"),
        (ns_ok, "t-eligible", "repo-eligible"),
    ):
        await _append_with_vec(
            _ch,
            org=org,
            ns=target_ns,
            agent="agent-a",
            thread_id=tid,
            msg_id="m1",
            content=f"turn for {tid}",
            repo=repo,
            emb_repo="",
            ts=stamp,
        )

    await _ch.insert(
        "loom.erasure_requests",
        [
            {
                "id": uuid.uuid4(),
                "org": org,
                "scope_type": "namespace",
                "scope_value": ns_held,
                "requester": "itest",
                "status": "in_progress",
                "version": 1,
            },
            {
                "id": uuid.uuid4(),
                "org": org,
                "scope_type": "session",
                "scope_value": json.dumps({"namespace": ns_ok, "session_id": "t-sess-held"}),
                "requester": "itest",
                "status": "in_progress",
                "version": 1,
            },
        ],
    )

    written = await conversation_repo.backfill_embedding_repos(since=since, ch=_ch)
    assert written == 1
    rows = await _ch.query_all(
        "SELECT namespace, thread_id, repo FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)}",
        params={"org": org, "nss": [ns_held, ns_ok]},
    )
    by_key = {(r["namespace"], r["thread_id"]): r["repo"] for r in rows}
    assert by_key[(ns_held, "t-ns-held")] == ""
    assert by_key[(ns_ok, "t-sess-held")] == ""
    assert by_key[(ns_ok, "t-eligible")] == "repo-eligible"


@pytest.mark.asyncio
async def test_backfill_embedding_repos_pages_past_held_namespaces_beyond_limit(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, base = scope
    held_nss = [f"{base}-h1", f"{base}-h2", f"{base}-h3"]
    ns_ok = f"{base}-ok"
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=5)

    for ns in held_nss:
        await _append_with_vec(
            _ch,
            org=org,
            ns=ns,
            agent="agent-a",
            thread_id="t1",
            msg_id="m1",
            content=f"held turn in {ns}",
            repo=f"repo-{ns}",
            emb_repo="",
            ts=stamp,
        )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-ok",
        msg_id="m1",
        content="eligible turn beyond held namespace cap",
        repo="repo-beyond-cap",
        emb_repo="",
        ts=stamp,
    )
    await _ch.insert(
        "loom.erasure_requests",
        [
            {
                "id": uuid.uuid4(),
                "org": org,
                "scope_type": "namespace",
                "scope_value": ns,
                "requester": "itest",
                "status": "in_progress",
                "version": 1,
            }
            for ns in held_nss
        ],
    )

    # With limit=1 and 3 held namespaces, paging must still find and stamp ns_ok.
    written = await conversation_repo.backfill_embedding_repos(since=since, limit=1, ch=_ch)
    assert written == 1
    rows = await _ch.query_all(
        "SELECT namespace, repo FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)}",
        params={"org": org, "nss": [*held_nss, ns_ok]},
    )
    by_ns = {r["namespace"]: r["repo"] for r in rows}
    for ns in held_nss:
        assert by_ns[ns] == ""
    assert by_ns[ns_ok] == "repo-beyond-cap"
    # Second pass finds no remaining eligible unstamped embeddings.
    assert await conversation_repo.backfill_embedding_repos(since=since, limit=1, ch=_ch) == 0


@pytest.mark.asyncio
async def test_backfill_mixed_workload_and_semantic_search_end_to_end(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns_ok = scope
    ns_held = f"{ns_ok}-held"
    await _register_recording_namespace(_ch, org, ns_ok)
    await _register_recording_namespace(_ch, org, ns_held)
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=8)

    # Eligible turns for two distinct repos, one with no repo, one session-held, one in a held ns,
    # and one tombstoned turn that must never be stamped or returned.
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-alpha",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="repo-alpha",
        emb_repo="",
        ts=stamp,
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-beta",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="repo-beta",
        emb_repo="",
        ts=stamp,
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-norepo",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="",
        emb_repo="",
        ts=stamp,
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-sess-held",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="repo-alpha",
        emb_repo="",
        ts=stamp,
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_held,
        agent="agent-a",
        thread_id="t-ns-held",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="repo-alpha",
        emb_repo="",
        ts=stamp,
    )
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns_ok,
        agent="agent-a",
        thread_id="t-dead",
        msg_id="m1",
        content="postgres failover quorum split brain recovery playbook",
        repo="repo-alpha",
        emb_repo="",
        ts=stamp,
    )
    await conversation_repo.tombstone_embeddings(
        org, ns_ok, "agent-a", "t-dead", msg_ids=["m1"], when=now, ch=_ch
    )
    await _ch.insert(
        "loom.erasure_requests",
        [
            {
                "id": uuid.uuid4(),
                "org": org,
                "scope_type": "namespace",
                "scope_value": ns_held,
                "requester": "itest",
                "status": "in_progress",
                "version": 1,
            },
            {
                "id": uuid.uuid4(),
                "org": org,
                "scope_type": "session",
                "scope_value": json.dumps({"namespace": ns_ok, "session_id": "t-sess-held"}),
                "requester": "itest",
                "status": "in_progress",
                "version": 1,
            },
        ],
    )

    written = await conversation_repo.backfill_embedding_repos(since=since, limit=10, ch=_ch)
    assert written == 2
    assert await conversation_repo.backfill_embedding_repos(since=since, limit=10, ch=_ch) == 0

    alpha_hits = await _search(
        org, ns_ok, "postgres failover quorum recovery", mode="semantic", repo="repo-alpha"
    )
    assert [(h.ref, h.match) for h in alpha_hits] == [("session:t-alpha#1", "semantic")]

    beta_hits = await _search(
        org, ns_ok, "postgres failover quorum recovery", mode="semantic", repo="repo-beta"
    )
    assert [(h.ref, h.match) for h in beta_hits] == [("session:t-beta#1", "semantic")]

    held_ns_hits = await _search(
        org, ns_held, "postgres failover quorum recovery", mode="semantic", repo="repo-alpha"
    )
    assert held_ns_hits == []


@pytest.mark.asyncio
async def test_backfill_embedding_repos_handles_500_long_multibyte_thread_ids(
    _ch: Any, scope: tuple[str, str]
) -> None:
    org, ns = scope
    now = naive_utc_now().replace(microsecond=0)
    since = now - timedelta(hours=1)
    stamp = now - timedelta(minutes=4)
    embedder = get_embedder()
    vec = await embedder.embed("multibyte thread id batch")

    tids = [("測" * 250) + f"{i:04d}" for i in range(500)]
    await _ch.insert(
        "loom.conversations",
        [
            {
                "org": org,
                "namespace": ns,
                "agent": "agent-a",
                "thread_id": tid,
                "msg_id": "m1",
                "role": "user",
                "content": "multibyte thread id batch",
                "metadata": json.dumps({"repo": "repo-cjk"}),
                "ts": stamp,
                "writer": "agent:agent-a",
                "user_id": "-",
                "run_id": "-",
            }
            for tid in tids
        ],
    )
    await _ch.insert(
        "loom.conversation_embeddings",
        [
            {
                "org": org,
                "namespace": ns,
                "agent": "agent-a",
                "thread_id": tid,
                "msg_id": "m1",
                "role": "user",
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vec),
                "embedding": vec,
                "content_excerpt": "multibyte thread id batch",
                "user_id": "-",
                "run_id": "-",
                "embed_attempts": 1,
                "embed_last_error": "",
                "embed_failed_at": None,
                "is_saved": False,
                "saved_at": None,
                "writer": "agent:agent-a",
                "repo": "",
                "ts": stamp,
            }
            for tid in tids
        ],
    )

    written = await conversation_repo.backfill_embedding_repos(since=since, limit=500, ch=_ch)
    assert written >= 500
    cnt = await _ch.query_one(
        "SELECT count() AS n FROM loom.conversation_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND repo = 'repo-cjk'",
        params={"org": org, "ns": ns},
    )
    assert cnt is not None and int(cnt["n"]) == 500


@pytest.mark.asyncio
async def test_clean_pass_backdated_import_and_resumed_org_caught_by_full_sweep(
    _ch: Any, scope: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a clean pass sets the overlap watermark, an N-1 turn imported with a 1h-old
    timestamp (or belonging to a previously refused org that resumes) is skipped by the
    short scan, then stamped by the next full-window sweep and found by semantic search."""
    from server.core import org_registry
    from server.knowledge.workers import conversation_embed_repair as repair
    from server.workers import pass_context

    org, ns = scope
    resumed_org = f"{org}-resumed"
    resumed_ns = f"{ns}-resumed"
    await _register_recording_namespace(_ch, org, ns)
    await _register_recording_namespace(_ch, resumed_org, resumed_ns)

    other_rows = await _ch.query_all(
        "SELECT DISTINCT org FROM loom.conversation_embeddings FINAL "
        "WHERE org NOT IN {ours:Array(String)} AND repo = '' AND embedding_dim > 0",
        params={"ours": [org, resumed_org]},
    )
    other_orgs = [str(r["org"]) for r in other_rows]

    t0 = naive_utc_now().replace(microsecond=0)
    window_s = settings.conversation_embed_repair_window_seconds
    full_since = t0 - timedelta(seconds=window_s)
    state = repair._RepoBackfillState()
    monkeypatch.setattr(repair, "_REPO_BACKFILL_STATE", state)
    monkeypatch.setattr(conversation_repo, "_default_client", lambda: _ch)
    monkeypatch.setattr(pass_context, "stop_requested", lambda: False)
    monkeypatch.setattr(pass_context, "time_left", lambda: 120.0)
    monkeypatch.setattr(org_registry, "gate_shut", lambda: False)

    # Pass 1: clean full scan while `resumed_org` (and any sibling test orgs) are excluded.
    pass1_refused = [*other_orgs, resumed_org]
    counts: dict[str, int] = {"repos_backfilled": 0}
    await repair._run_repo_backfill(t0, full_since, pass1_refused, counts)
    assert state.clean_at == t0
    assert state.full_at == t0
    assert state.refused == frozenset(pass1_refused)

    # Backdated N-1 import (1h ago) in `org` and an older unstamped turn in `resumed_org`.
    one_hour_ago = t0 - timedelta(hours=1)
    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-backdated",
        msg_id="m1",
        content="backdated grpc deadline propagation incident notes",
        repo="repo-backdated",
        emb_repo="",
        ts=one_hour_ago,
    )
    await _append_with_vec(
        _ch,
        org=resumed_org,
        ns=resumed_ns,
        agent="agent-a",
        thread_id="t-resumed",
        msg_id="m1",
        content="resumed tenant shard rebalancing runbook",
        repo="repo-resumed",
        emb_repo="",
        ts=one_hour_ago,
    )

    # Short pass at t0 + 1m (still refusing resumed_org) misses the 1h-old turn.
    counts = {"repos_backfilled": 0}
    t1 = t0 + timedelta(minutes=1)
    await repair._run_repo_backfill(t1, t1 - timedelta(seconds=window_s), pass1_refused, counts)
    assert counts["repos_backfilled"] == 0
    assert state.full_at == t0
    assert (
        await _search(org, ns, "grpc deadline propagation", mode="semantic", repo="repo-backdated")
        == []
    )

    # Once `resumed_org` resumes, the full window runs immediately and stamps BOTH turns.
    counts = {"repos_backfilled": 0}
    t2 = t0 + timedelta(minutes=2)
    await repair._run_repo_backfill(t2, t2 - timedelta(seconds=window_s), other_orgs, counts)
    assert counts["repos_backfilled"] >= 2
    assert state.full_at is None
    assert state.clean_at is None
    backdated_hits = await _search(
        org, ns, "grpc deadline propagation", mode="semantic", repo="repo-backdated"
    )
    assert [(h.ref, h.match) for h in backdated_hits] == [("session:t-backdated#1", "semantic")]
    resumed_hits = await _search(
        resumed_org,
        resumed_ns,
        "tenant shard rebalancing runbook",
        mode="semantic",
        repo="repo-resumed",
    )
    assert [(h.ref, h.match) for h in resumed_hits] == [("session:t-resumed#1", "semantic")]

    # Next scenario: after a clean pass, a backdated turn is caught when the periodic
    # full-window sweep fires.
    t3 = t0 + timedelta(minutes=3)
    counts = {"repos_backfilled": 0}
    await repair._run_repo_backfill(t3, t3 - timedelta(seconds=window_s), other_orgs, counts)
    assert state.full_at == t3

    await _append_with_vec(
        _ch,
        org=org,
        ns=ns,
        agent="agent-a",
        thread_id="t-periodic",
        msg_id="m1",
        content="periodic sweep catches late backdated import",
        repo="repo-periodic",
        emb_repo="",
        ts=t3 - timedelta(hours=1),
    )
    t4 = t3 + timedelta(seconds=repair._repo_backfill_full_sweep_seconds())
    counts = {"repos_backfilled": 0}
    await repair._run_repo_backfill(t4, t4 - timedelta(seconds=window_s), other_orgs, counts)
    assert counts["repos_backfilled"] >= 1
    periodic_hits = await _search(
        org, ns, "late backdated import", mode="semantic", repo="repo-periodic"
    )
    assert [(h.ref, h.match) for h in periodic_hits] == [("session:t-periodic#1", "semantic")]
