"""memory.consolidate_apply end to end: a dry run of `memory.consolidate` previews two
clusters, and the apply writes the one chosen as previewed, with no model named on its
run; a member edited, pinned or locked since the preview skips its cluster; a hash made
for another namespace or agent applies nothing; a resend writes nothing more; two
applies at once write one summary; and fifty clusters are applied by resending the ones
a call did not reach inside its bound.

Rows are written with `memory.set` over HTTP, each with an entity its cluster shares,
and previewed with `min_age_seconds: 0`. The server runs the fake providers: the fake
model merges a cluster by joining its values.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._consolidation import Call, caller, process_stores
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

log = logging.getLogger(__name__)

AGENT = "t"
# Rows of one cluster share an entity, so they cluster at this cosine; rows of different
# clusters share none and stay apart below 0.92.
_THRESHOLD = 0.3
_DEPLOY = {
    "deploy_day": "The billing service deploys on Tuesday at 09:00 UTC.",
    "deploy_owner": "The billing service deploy is owned by the payments team.",
    "deploy_window": "The billing service deploy window lasts 45 minutes.",
}
_CAT = {
    "cat_name": "The office cat is named Mog.",
    "cat_food": "The office cat Mog eats 60 g of kibble at 08:00.",
    "cat_vet": "The office cat Mog sees the vet every March.",
}
# A call's bound: no cluster starts after 30 s, and the claim ends its work at 48 s.
_CALL_BOUND_S = 48.0


@pytest.fixture
def org() -> str:
    return unique_org("merge-apply")


@pytest.fixture
def namespace() -> str:
    return f"apply-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any, org: str) -> Call:
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"])
    return caller(control_plane_url, token, org)


@pytest.fixture
async def stores(control_plane_url: str) -> AsyncIterator[Any]:
    async with process_stores(control_plane_url) as ch:
        yield ch


async def _ok(call: Call, op: str, namespace: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await call(op, {"namespace": namespace, "agent": AGENT, **body})
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
    out: dict[str, Any] = r.json()
    return out


async def _set(call: Call, namespace: str, key: str, value: str, entity: str) -> None:
    body = {"memory_key": key, "value": value, "memory_type": "semantic", "entities": [entity]}
    sent = {"namespace": namespace, "agent": AGENT, **body, "classify": False, "labels": []}
    for _ in range(20):
        r = await call("memory.set", sent)
        # Under Postgres, writes sent at once to one namespace are told to retry: one
        # contended for the admission, or one whose commit would wait past its admission
        # deadline for the namespace's publication; neither stored anything.
        retry = ("ADMISSION_CONTENDED", "PROJECTION_BEHIND")
        if r.status_code != 503 or r.json()["detail"].get("code") not in retry:
            break
        await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    assert r.status_code == 200, f"memory.set: {r.status_code} {r.text}"


async def _seed(call: Call, namespace: str) -> None:
    for key, value in _DEPLOY.items():
        await _set(call, namespace, key, value, "billing")
    for key, value in _CAT.items():
        await _set(call, namespace, key, value, "mog")


async def _preview(
    call: Call, org: str, namespace: str, *, rows: int, agent: str = AGENT
) -> dict[str, dict[str, Any]]:
    """The clusters a dry run answers once `rows` rows are candidates (their vectors, and
    under Postgres their rows, reach ClickHouse after the write answers), by the first
    key of each."""
    from server.core import pg
    from server.memory.app.pg_delivery import deliver_namespace

    async def _ready() -> dict[str, Any] | None:
        if pg.enabled():
            # A write may answer at its commit, before the server's lanes publish it:
            # publish what is due here too, as a lane would.
            await deliver_namespace(org, namespace)
        body = {"dry_run": True, "min_age_seconds": 0, "similarity_threshold": _THRESHOLD}
        r = await call(
            "memory.consolidate", {"namespace": namespace, "agent": agent, "limit": 1000, **body}
        )
        assert r.status_code == 200, r.text
        out: dict[str, Any] = r.json()
        return out if out["examined"] == rows else None

    out = await eventually(_ready, max_wait=90, description=f"{rows} rows to be candidates")
    assert out["clusters_failed"] == 0, out
    return {min(c["merged_keys"]): c for c in out["consolidated"]}


async def _apply(call: Call, namespace: str, clusters: list[dict[str, Any]]) -> list[dict]:
    out = await _ok(call, "memory.consolidate_apply", namespace, {"clusters": clusters})
    answers: list[dict] = out["clusters"]
    assert [a["cluster_hash"] for a in answers] == [c["cluster_hash"] for c in clusters]
    return answers


async def _live(call: Call, namespace: str) -> dict[str, dict[str, Any]]:
    """The namespace's live rows by key: what a reader is served."""
    out = await _ok(call, "memory.list", namespace, {"limit": 1000})
    return {e["memory_key"]: e for e in out["entries"]}


def _as_read(rows: dict[str, dict[str, Any]], keys: Any) -> dict[str, tuple[str, str]]:
    return {k: (rows[k]["version_text"], rows[k]["content_sha256"]) for k in keys}


async def _runs(call: Call, namespace: str, *, count: int) -> list[dict[str, Any]]:
    """The namespace's consolidation runs, of every agent, once `count` are there: the
    ledger's insert is not waited for by the write."""

    async def _rows() -> list[dict[str, Any]] | None:
        out = await _ok(call, "consolidations.list", namespace, {"agent": "*", "limit": 500})
        return out["rows"] if len(out["rows"]) >= count else None

    rows: list[dict[str, Any]] = await eventually(_rows, max_wait=30, description="the runs")
    return rows


async def test_choosing_one_of_two_clusters_stores_its_text_and_leaves_the_other(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """Six rows in two clusters, one chosen. Fails when the other cluster's rows change,
    when the chosen one's members stay beside its summary, or when its run names a
    model or counts a token."""
    await _seed(call, namespace)
    clusters = await _preview(call, org, namespace, rows=6)
    assert sorted(clusters) == ["cat_food", "deploy_day"], clusters
    cat = clusters["cat_food"]
    assert sorted(m["memory_key"] for m in cat["members"]) == sorted(_CAT)
    assert {m["value"] for m in cat["members"]} == set(_CAT.values())
    before = await _live(call, namespace)

    [answer] = await _apply(call, namespace, [cat])
    assert (answer["status"], answer["reason"]) == ("applied", ""), answer
    assert sorted(answer["retired_keys"]) == sorted(_CAT)

    after = await _live(call, namespace)
    assert sorted(after) == sorted([*_DEPLOY, answer["canonical_key"]])
    summary = after[answer["canonical_key"]]
    assert (summary["value"], summary["source_trace"]) == (
        cat["canonical_value"],
        "memory.consolidate",
    )
    assert _as_read(after, _DEPLOY) == _as_read(before, _DEPLOY)
    [run] = await _runs(call, namespace, count=1)
    assert (run["status"], run["output_memory_key"]) == ("written", answer["canonical_key"])
    assert (run["llm_provider"], run["llm_model"], run["tokens_in"], run["tokens_out"]) == (
        "",
        "",
        0,
        0,
    )
    assert sorted(run["source_memory_ids"]) == sorted(m["memory_id"] for m in cat["members"])


async def _weekend_pair(
    call: Call, org: str, namespace: str, weekend_key: str
) -> tuple[dict[str, Any], str, str]:
    await _seed(call, namespace)
    base = (await _preview(call, org, namespace, rows=6))["cat_food"]
    first = next(m["memory_id"] for m in base["members"] if m["memory_key"] == "cat_food")
    second = (
        await _ok(
            call,
            "memory.set",
            namespace,
            {
                "memory_key": weekend_key,
                "session_id": "weekends",
                "value": "The office cat Mog eats 90 g of kibble at 08:00 on weekends.",
                "entities": ["mog"],
                "classify": False,
                "memory_type": "semantic",
                "labels": [],
                "wait_for_verdict": True,
            },
        )
    )["memory_id"]
    assert first != second
    before = await _preview(call, org, namespace, rows=7)
    assert {first, second} <= {m["memory_id"] for c in before.values() for m in c["members"]}
    return base, first, second


async def _check_preview(call: Call, namespace: str, first: str, second: str) -> None:
    after = await _ok(
        call,
        "memory.consolidate",
        namespace,
        {
            "dry_run": True,
            "min_age_seconds": 0,
            "similarity_threshold": _THRESHOLD,
            "limit": 1000,
        },
    )
    proposed = {m["memory_id"] for c in after["consolidated"] for m in c["members"]}
    assert proposed and proposed.isdisjoint({first, second})


async def _other_ration(call: Call, namespace: str) -> str:
    other = await _ok(
        call,
        "memory.set",
        namespace,
        {
            "memory_key": "daily_ration",
            "memory_type": "semantic",
            "value": "The office cat Mog eats 90 g of kibble on weekdays.",
            "classify": False,
            "labels": [],
            "wait_for_verdict": True,
        },
    )
    return str(other["memory_id"])


@pytest.mark.parametrize("weekend_key", ["cat_food", ""])
async def test_a_pair_allowed_without_an_exception_stays_out_of_a_merge(
    call: Call,
    stores: Any,
    org: str,
    namespace: str,
    control_plane_url: str,
    mint_test_token: Any,
    weekend_key: str,
) -> None:
    """The pair has no key exception. Even a preview with only one member must leave it alone."""
    from loom import Agent

    from server.core import pg
    from server.memory.app.conflicts import mark_peers_conflicted
    from server.memory.app.pg_delivery import deliver_namespace
    from server.memory.store import conflict_resolver

    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer", "admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as admin:
        await admin.namespaces.register(owner_email="test-suite")
        base, first, second = await _weekend_pair(call, org, namespace, weekend_key)
        assert (
            await mark_peers_conflicted(
                org=org, namespace=namespace, new_memory_id=second, peer_ids=[first]
            )
            == "conflict"
        )
        if pg.enabled():
            await deliver_namespace(org, namespace)
        flags = (await admin.call("conflicts.list", {"fresh": True}))["rows"]
        rows = {r["memory_id"]: r for r in flags}
        assert set(rows) == {first, second}
        resolved = await admin.call(
            "conflicts.resolve",
            {
                "decision": "allow",
                "memory_id": first,
                "peer_id": second,
                "approved_sha256": rows[first]["content_sha256"],
                "peer_approved_sha256": rows[second]["content_sha256"],
                "reason": "The weekend portion is larger.",
            },
        )
        assert resolved["resolved"]
        if pg.enabled():
            await deliver_namespace(org, namespace)
        assert not (await admin.call("conflicts.list", {"fresh": True}))["rows"]
        await _check_preview(call, namespace, first, second)
        assert await conflict_resolver.kept_session_ids(
            org, namespace, {first: rows[first]["content_sha256"]}, ch=stores
        ) == {first}
        [answer] = await _apply(call, namespace, [base])
        assert (answer["status"], answer["reason"]) == ("skipped", "changed")


async def test_an_accepted_pair_stays_out_while_its_flags_await_delivery(
    call: Call, org: str, namespace: str, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both current versions arrived in ClickHouse before their previous dispute."""
    from server.core import pg, pg_lease
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflicts_ops
    from server.memory.app.conflicts import mark_peers_conflicted
    from server.memory.app.pg_delivery import deliver_namespace
    from server.memory.store import pg_memory, pg_publish
    from server.settings import settings

    if not pg.enabled():
        pytest.skip("Postgres publishes memory history separately")
    base, first, second = await _weekend_pair(call, org, namespace, "cat_food")
    flagged: list[tuple[str, str, int]] = []
    commit = pg_publish.commit

    async def delay(rows: Any, **kw: Any) -> Any:
        kw["follow_ups"] = True
        return await commit(rows, **kw)

    async def pending(c: Any, **kw: Any) -> None:
        flagged.extend(c.seqs)
        raise pg_lease.PublicationPending()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(settings, "pg_publish_lease_seconds", 60)
            patch.setattr(pg_publish, "commit", delay)
            patch.setattr(pg_publish, "publish", pending)
            assert (
                await mark_peers_conflicted(
                    org=org, namespace=namespace, new_memory_id=second, peer_ids=[first]
                )
                == "conflict"
            )
        assert len(flagged) == 2
        assert await pg_memory.owing(flagged, pg_memory.MEMORY_ROW)
        active: list[tuple[str, str, int]] = []

        async def newest(c: Any, **kw: Any) -> None:
            active.extend(c.seqs)

        with monkeypatch.context() as patch:
            patch.setattr(pg_publish, "publish", newest)
            decision = ConflictsResolveInput(
                org=org,
                namespace=namespace,
                memory_id=first,
                peer_id=second,
                decision="allow",
                reason="Different weekend serving.",
            )
            assert (await conflicts_ops.handle_conflicts_resolve(decision)).resolved
        assert len(active) == 2

        async def sent() -> bool:
            await deliver_namespace(org, namespace, [t[2] for t in active])
            return not await pg_memory.owing(active, pg_memory.MEMORY_ROW)

        await eventually(sent, max_wait=12, description="active heads published before flags")
        assert await pg_memory.owing(flagged, pg_memory.MEMORY_ROW)
        await _check_preview(call, namespace, first, second)
        # A missing half of a comparison protects its peer as well.
        await pg_memory.hand_over(flagged[:1], returned=True)

        async def one_side_sent() -> bool:
            await deliver_namespace(org, namespace, [flagged[0][2]])
            return not await pg_memory.owing(flagged[:1], pg_memory.MEMORY_ROW)

        await eventually(one_side_sent, max_wait=12, description="one of two flags delivered")
        assert await pg_memory.unpublished_comparisons(org, namespace, [first, second]) == {
            first,
            second,
        }
        await _check_preview(call, namespace, first, second)
        [answer] = await _apply(call, namespace, [base])
        assert (answer["status"], answer["reason"]) == ("skipped", "changed")
        assert await pg_memory.owing(flagged[1:], pg_memory.MEMORY_ROW)
    finally:
        await pg_memory.hand_over(flagged, returned=True)
        await deliver_namespace(org, namespace)


async def test_a_dispute_during_embedding_skips_the_whole_cluster(
    call: Call, stores: Any, org: str, namespace: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disputed memory is not the key where the summary would be written."""
    from server.memory.api.models_admin import MemoryConsolidateApplyInput
    from server.memory.app import consolidate, consolidate_apply
    from server.memory.app.conflicts import mark_peers_conflicted

    await _seed(call, namespace)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    assert cat["canonical_key"] not in _CAT
    food = next(m["memory_id"] for m in cat["members"] if m["memory_key"] == "cat_food")
    other = await _other_ration(call, namespace)
    embed = consolidate.document_vector
    disputed = False

    async def dispute(*args: Any, **kwargs: Any) -> Any:
        nonlocal disputed
        assert (
            await mark_peers_conflicted(
                org=org, namespace=namespace, new_memory_id=other, peer_ids=[food]
            )
            == "conflict"
        )
        disputed = True
        return await embed(*args, **kwargs)

    monkeypatch.setattr(consolidate, "document_vector", dispute)
    apply = MemoryConsolidateApplyInput.model_validate(
        {"org": org, "namespace": namespace, "agent": AGENT, "clusters": [cat]}
    )
    [answer] = (await consolidate_apply.handle_memory_consolidate_apply(apply)).clusters
    assert disputed
    assert (answer.status, answer.reason) == ("skipped", "changed")
    live = await _live(call, namespace)
    assert cat["canonical_key"] not in live
    assert {k: live[k]["value"] for k in _CAT} == _CAT


@pytest.mark.parametrize("wait", [False, True], ids=["timeout", "settled"])
@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
async def test_allow_in_progress_protects_the_peer_from_a_saved_merge(
    call: Call,
    stores: Any,
    org: str,
    namespace: str,
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
    wait: bool,
) -> None:
    """Apply a preview after settlement activates the source but before the exception lands."""
    from server.core import pg
    from server.memory.api.models_admin import MemoryConsolidateApplyInput
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflicts_ops, consolidate, consolidate_apply
    from server.memory.app.conflicts import mark_peers_conflicted
    from server.memory.app.pg_delivery import deliver_namespace
    from server.memory.store import write_fence

    await _seed(call, namespace)
    clusters = await _preview(call, org, namespace, rows=6)
    cat = clusters["cat_food"]
    ids = {m["memory_key"]: m["memory_id"] for m in cat["members"]}
    apply = MemoryConsolidateApplyInput.model_validate(
        {
            "org": org,
            "namespace": namespace,
            "agent": AGENT,
            "clusters": [cat, clusters["deploy_day"]],
        }
    )
    assert all(consolidate_apply._verifies(apply, sent) for sent in apply.clusters)
    if resume:
        # The first apply stored its summary but stopped before the tombstones.
        async def interrupted(*args: Any, **kwargs: Any) -> consolidate._Retired:
            return consolidate._Retired([], list(_CAT))

        with monkeypatch.context() as patch:
            patch.setattr(consolidate, "_retire_merged", interrupted)
            first_only = apply.model_copy(update={"clusters": apply.clusters[:1]})
            [first] = (await consolidate_apply.handle_memory_consolidate_apply(first_only)).clusters
            assert first.reason == "members_left_live"

    # Start Allow both at the other key, outside the cluster.
    other = await _other_ration(call, namespace)
    target, peer = other, ids["cat_food"]
    assert (
        await mark_peers_conflicted(
            org=org, namespace=namespace, new_memory_id=target, peer_ids=[peer]
        )
        == "conflict"
    )
    publish = conflicts_ops._allow_pairs
    answers = []
    waiting = asyncio.Event()
    merge_keys = write_fence.merge_keys

    def signal(*args: Any, **kwargs: Any) -> Any:
        assert "cat_food" in args[2]
        waiting.set()
        return merge_keys(*args, **kwargs)

    async def apply_before_publish(*args: Any, **kwargs: Any) -> None:
        if pg.enabled():
            await deliver_namespace(org, namespace)
        if wait:
            # The merge has read the active rows. Finish the review before
            # the merge takes their keys and checks the exception.
            with monkeypatch.context() as patch:
                patch.setattr(write_fence, "merge_keys", signal)
                tasks.create_task(merge())
                await asyncio.wait_for(waiting.wait(), timeout=10)
            await publish(*args, **kwargs)
            return
        # Use the store without waiting for the decision that this call has paused.
        with monkeypatch.context() as patch:
            patch.setattr(write_fence, "_admission_wait_s", lambda: 0.0)
            await merge()
        await publish(*args, **kwargs)

    async def merge() -> None:
        answers.extend((await consolidate_apply.handle_memory_consolidate_apply(apply)).clusters)

    monkeypatch.setattr(conflicts_ops, "_allow_pairs", apply_before_publish)
    decision = ConflictsResolveInput(
        org=org,
        namespace=namespace,
        decision="allow",
        memory_id=target,
        peer_id=peer,
        reason="The weekday portion is larger.",
    )
    async with asyncio.TaskGroup() as tasks:
        assert (await conflicts_ops.handle_conflicts_resolve(decision)).resolved
    [answer, unrelated] = answers
    assert unrelated.status == "applied" and sorted(unrelated.retired_keys) == sorted(_DEPLOY)
    assert answer.retired_keys == []
    assert answer.reason == ("members_left_live" if resume else "changed")
    if pg.enabled():
        await deliver_namespace(org, namespace)
    live = await _live(call, namespace)
    assert {k: live[k]["value"] for k in _CAT} == _CAT
    assert set(_DEPLOY).isdisjoint(live)
    [again] = await _apply(call, namespace, [cat])
    assert (again["status"], again["reason"]) == ("skipped", "changed")


@pytest.mark.parametrize("allow", [False, True], ids=["pending", "allowed"])
async def test_an_open_or_accepted_pair_stays_out_of_a_merge(
    call: Call,
    stores: Any,
    org: str,
    namespace: str,
    control_plane_url: str,
    mint_test_token: Any,
    allow: bool,
) -> None:
    """Review changes one cluster after preview. A writer may still apply the other."""
    from loom import Agent

    from server.core import pg
    from server.memory.app.pg_delivery import deliver_namespace

    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer", "admin"])
    async with Agent(
        org=org, namespace=namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as admin:
        await admin.namespaces.register(owner_email="test-suite")
        await _seed(call, namespace)
        clusters = await _preview(call, org, namespace, rows=6)
        await admin.namespaces.register(owner_email="test-suite", conflict_threshold=0.60)
        await admin.memory.set(
            "daily_ration",
            "The office cat Mog eats 90 g of kibble at 08:00 on weekdays.",
            memory_type="semantic",
            labels=[],
            wait_for_verdict=True,
        )

        async def pending() -> dict[str, dict[str, Any]]:
            current = await admin.call("conflicts.list", {"fresh": True})
            return {row["memory_key"]: row for row in current["rows"]}

        flagged = await pending()
        pair = {"cat_food", "daily_ration"}
        assert set(flagged) == pair
        if allow:
            first, second = flagged["cat_food"], flagged["daily_ration"]
            answer = await admin.call(
                "conflicts.resolve",
                {
                    "decision": "allow",
                    "reason": "The weekday portion is larger.",
                    "memory_id": first["memory_id"],
                    "peer_id": second["memory_id"],
                    "approved_sha256": first["content_sha256"],
                    "peer_approved_sha256": second["content_sha256"],
                },
            )
            assert answer["resolved"]
        if pg.enabled():
            await deliver_namespace(org, namespace)
        before = await _live(call, namespace)
        newer = await _ok(
            call,
            "memory.consolidate",
            namespace,
            {"dry_run": True, "min_age_seconds": 0, "similarity_threshold": _THRESHOLD},
        )
        proposed = {m["memory_key"] for c in newer["consolidated"] for m in c["members"]}
        skipped, applied = await _apply(
            call, namespace, [clusters["cat_food"], clusters["deploy_day"]]
        )
        assert (skipped["status"], skipped["reason"], skipped["retired_keys"]) == (
            "skipped",
            "changed",
            [],
        )
        assert applied["status"] == "applied" and sorted(applied["retired_keys"]) == sorted(_DEPLOY)
        assert pair.isdisjoint(proposed) and set(_DEPLOY) <= proposed
        after = await _live(call, namespace)
        kept = pair | set(_CAT)
        assert set(after) == kept | {applied["canonical_key"]}
        assert _as_read(after, kept) == _as_read(before, kept)
        if allow:
            assert not await pending()
            [exception] = await admin.conflicts.allowlist_list()
            assert {exception["memory_key_a"], exception["memory_key_b"]} == pair
        else:
            assert set(await pending()) == pair


async def test_a_member_edited_after_the_preview_skips_the_cluster_as_changed(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """Fails when a summary built from a text a member no longer holds is written."""
    await _seed(call, namespace)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    await _set(call, namespace, "cat_food", "The office cat Mog eats 90 g of kibble.", "mog")
    edited = await _live(call, namespace)

    [answer] = await _apply(call, namespace, [cat])
    assert (answer["status"], answer["reason"], answer["retired_keys"]) == (
        "skipped",
        "changed",
        [],
    )
    after = await _live(call, namespace)
    assert _as_read(after, after) == _as_read(edited, edited) and len(after) == 6
    assert (await _ok(call, "consolidations.list", namespace, {"agent": "*"}))["rows"] == []


@pytest.mark.parametrize("held", ["pinned", "locked"])
async def test_a_member_pinned_after_the_preview_skips_the_cluster_and_writes_nothing(
    call: Call, stores: Any, org: str, namespace: str, held: str
) -> None:
    """A pin, and a lock, since the preview. Fails when the cluster is merged around the
    held member or over it."""
    await _seed(call, namespace)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    if held == "pinned":
        pin = {"memory_key": "cat_vet", "value": _CAT["cat_vet"], "memory_type": "semantic"}
        await _ok(call, "memory.pin", namespace, pin)
    else:
        lock = {"memory_key": "cat_vet", "mode": "no_delete", "reason": "kept for the audit"}
        assert (await _ok(call, "memory.lock", namespace, lock))["locked"]
    held_rows = await _live(call, namespace)

    [answer] = await _apply(call, namespace, [cat])
    assert (answer["status"], answer["reason"], answer["canonical_key"]) == (
        "skipped",
        "changed",
        "",
    )
    after = await _live(call, namespace)
    assert _as_read(after, after) == _as_read(held_rows, held_rows) and len(after) == 6
    assert (await _ok(call, "consolidations.list", namespace, {"agent": "*"}))["rows"] == []


async def test_a_hash_from_another_namespace_or_agent_applies_nothing(
    call: Call, stores: Any, org: str, namespace: str, control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a cluster previewed under one namespace or agent is written under
    another: the answer is the one an edited member gets."""
    other = f"{namespace}-b"
    await _seed(call, namespace)
    # The other namespace has an independent writer. Its sources are external too.
    token = mint_test_token(org=org, namespaces=[other], subject="other-writer")
    await _seed(caller(control_plane_url, token, org), other)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    theirs = (await _preview(call, org, other, rows=6))["cat_food"]
    assert theirs["cluster_hash"] != cat["cluster_hash"]
    before = {ns: await _live(call, ns) for ns in (namespace, other)}

    [in_other] = await _apply(call, other, [cat])
    assert (in_other["status"], in_other["reason"]) == ("skipped", "changed")
    r = await call(
        "memory.consolidate_apply", {"namespace": namespace, "agent": "other", "clusters": [cat]}
    )
    assert r.status_code == 200, r.text
    [as_other_agent] = r.json()["clusters"]
    assert (as_other_agent["status"], as_other_agent["reason"]) == ("skipped", "changed")
    for ns in (namespace, other):
        after = await _live(call, ns)
        assert _as_read(after, after) == _as_read(before[ns], before[ns]), ns
        # Every agent's runs: the apply under `other` records none either.
        assert (await _ok(call, "consolidations.list", ns, {"agent": "*"}))["rows"] == []


async def test_a_replay_of_an_applied_request_writes_nothing_and_says_already_applied(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """One cluster sent twice in a request, then the request again. Fails when a resend
    writes a second summary, a tombstone or a run."""
    await _seed(call, namespace)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    first = await _apply(call, namespace, [cat, cat])
    assert [(a["status"], a["reason"]) for a in first] == [("applied", ""), ("already_applied", "")]
    assert first[1]["canonical_key"] == first[0]["canonical_key"] and not first[1]["retired_keys"]
    applied = await _live(call, namespace)
    assert len(await _runs(call, namespace, count=1)) == 1

    again = await _apply(call, namespace, [cat])
    assert [(a["status"], a["retired_keys"]) for a in again] == [("already_applied", [])]
    after = await _live(call, namespace)
    assert _as_read(after, after) == _as_read(applied, applied)
    assert len((await _ok(call, "consolidations.list", namespace, {"agent": "*"}))["rows"]) == 1


async def test_two_applies_of_one_cluster_at_once_write_one_canonical_row(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """Chaos: the same cluster applied by two calls at once. The one that does not hold
    the claim is refused with 503, or answers `already_applied` when it came after.
    Fails when both write a summary."""
    await _seed(call, namespace)
    cat = (await _preview(call, org, namespace, rows=6))["cat_food"]
    body = {"namespace": namespace, "agent": AGENT, "clusters": [cat]}
    answers = await asyncio.gather(*[call("memory.consolidate_apply", body) for _ in range(2)])
    statuses = sorted(
        r.json()["clusters"][0]["status"] if r.status_code == 200 else str(r.status_code)
        for r in answers
    )
    assert statuses in (["503", "applied"], ["already_applied", "applied"]), [
        r.text for r in answers
    ]
    for r in answers:
        if r.status_code == 503:
            assert r.json()["detail"]["retry_after_s"] == 5, r.text
    after = await _live(call, namespace)
    summaries = [k for k, e in after.items() if e["source_trace"] == "memory.consolidate"]
    assert len(summaries) == 1 and sorted(after) == sorted([*_DEPLOY, *summaries])
    assert len(await _runs(call, namespace, count=1)) == 1


async def test_fifty_clusters_of_three_members_apply_inside_the_bound(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """Stress: 150 rows in fifty clusters, sent in one request. A call starts no cluster
    after 30 s and answers the rest `not_reached`; those are sent again. Fails when a
    cluster fails or is skipped for another reason, when a call outlasts its claim, or
    when the fifty are not all applied."""
    gate = asyncio.Semaphore(8)

    async def _one(cluster: int, member: int) -> None:
        # The records share an entity but differ enough to stay below the
        # threshold for a conflict. A disputed row is no candidate.
        shared = uuid.uuid5(uuid.NAMESPACE_OID, f"{namespace}:{cluster}").hex
        detail = ("has a blue cover", "is kept in the lobby", "belongs to the library")
        async with gate:
            await _set(
                call,
                namespace,
                f"c{cluster:02d}_m{member}",
                f"record {shared} {detail[member]}",
                f"cluster-{cluster:02d}",
            )

    await asyncio.gather(*[_one(c, m) for c in range(50) for m in range(3)])
    clusters = await _preview(call, org, namespace, rows=150)
    assert len(clusters) == 50 and all(c["cluster_size"] == 3 for c in clusters.values())

    pending = list(clusters.values())
    applied: list[dict[str, Any]] = []
    for _ in range(10):  # each call applies at least its first cluster
        started = time.monotonic()
        answers = await _apply(call, namespace, pending)
        took = time.monotonic() - started
        done = sum(a["status"] == "applied" for a in answers)
        # Shown by --log-cli-level=INFO: the figures of a run.
        log.info("applied %d of %d clusters sent in %.1f s", done, len(answers), took)
        assert took < _CALL_BOUND_S
        assert {(a["status"], a["reason"]) for a in answers} <= {
            ("applied", ""),
            ("skipped", "not_reached"),
        }, answers
        assert answers[0]["status"] == "applied"
        applied += [a for a in answers if a["status"] == "applied"]
        pending = [c for c, a in zip(pending, answers, strict=True) if a["status"] != "applied"]
        if not pending:
            break
    assert len(applied) == 50 and not pending
    after = await _live(call, namespace)
    assert sorted(after) == sorted(a["canonical_key"] for a in applied)
    assert len(await _runs(call, namespace, count=50)) == 50
