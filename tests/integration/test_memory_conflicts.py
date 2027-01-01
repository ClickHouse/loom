"""Semantic conflict detection on memory.set.

Six scenarios pinned at the SDK level — exercises the full HTTP path
through transport, auth, RBAC, embedding, conflict detection, and the
conflicts.list / conflicts.resolve wire ops:

  1. Semantic conflict: two close-but-different memories → both rows
     flagged status='conflicted', cross-linked via conflict_with, and the
     second write answers the status its row holds.
  2. Canonical merge: a write whose canonical-normalized text matches
     an existing peer's returns that peer's memory_id (no INSERT), and
     its `next` names the key that holds the fact.
  3. Another user's restatement: written as that user's own row, and each
     user's search finds their own.
  4. Pinned short-circuit: a non-pinned write conflicting with a
     pinned peer is rejected with 409 PINNED_CONFLICT.
  5. Resolve via revise: the chosen memory wins, peers superseded behind
     it, conflicts.list returns empty.
  6. Resolve via allow: both rows return to active and the key pair is
     allowlisted once; a resolve that decides nothing allowlists no pair.

The last four tests are the allow of two definitions of one name: `conflicts.resolve`
records that both apply with the content hash of each, `memory.definitions.disputes`
reads the pair as allowed until either text changes, and a pair without hashes allows
nothing.

Each conflict-triggering write first waits until the prior write's embedding
is searchable (`_wait_for_embedding`), because conflict detection reads the
asynchronously inserted memory_embeddings rows, and asks for its verdict
(`wait_for_verdict`), which a write answered `pending` reaches after its answer.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import in_postgres, unique_org  # noqa: E402

ORG = unique_org("conflicts")


async def _wait_for_embedding(agent, query: str, expected_key: str) -> None:
    """Block until `agent.memory.search(query)` surfaces `expected_key`.

    Conflict detection runs the next memory.set against memory_embeddings
    (server/memory/app/conflicts.py); if the prior write's embedding hasn't flushed
    yet (V3 async_insert=1 on the embeddings table) conflict detection
    misses the peer and the test fails for the wrong reason. Probing
    through search uses the same query path conflict detection does.
    """

    async def probe():
        hits = await agent.memory.search(query, memory_type="semantic", top_k=5)
        return hits if any(h.memory_key == expected_key for h in hits) else None

    await eventually(probe, description=f"embedding for {expected_key!r} to be visible")


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client
    from server.embedding import embedder as _embedder_mod

    _embedder_mod.reset()
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


@pytest.mark.asyncio
async def test_semantic_conflict_flags_both_rows(
    control_plane_url,
    mint_test_token,
) -> None:
    from loom import Agent

    ns = f"conf-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        # Loosen the per-namespace conflict_threshold so this test is
        # robust to embedder choice. fake-ngram-1024 (the CI embedder)
        # produces ~0.27 cosine distance for the test strings; the
        # default 0.85 threshold (distance ≤ 0.15) excludes them.
        # 0.60 (distance ≤ 0.40) covers both fake-ngram and OpenAI.
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
        )
        await a.memory.set(
            "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
        )
        await _wait_for_embedding(a, "2-space indentation", "style")
        written = await a.memory.set(
            "style_v2",
            "Always use 2-space indentation throughout the project",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        advice = await a.transport.post(
            "/v1/conflicts.propose_revision",
            {"org": ORG, "namespace": ns, "memory_id": written["memory_id"]},
        )
        stored = await a.memory.get("style_v2")

        # The queue follows publication. The writer can already read the advice.
        async def listed():
            found = await a.conflicts.list()
            return found if len(found["rows"]) == 2 else None

        result = await eventually(listed, description="both conflict rows in the queue")
        counted = await a.transport.post(
            "/v1/conflicts.list",
            {"org": ORG, "namespace": ns, "count_only": True, "fresh": True},
        )
    (suggestion,) = advice["suggestions"]
    assert suggestion["decision"] == "allow"
    assert "only if they can all be true" in suggestion["rationale"]
    assert len(result["rows"]) == 2, result
    # The write's answer names the status its row holds once flagged.
    assert (written["conflict_verdict"], written["status"]) == ("conflict", "conflicted")
    assert (stored["memory_id"], stored["status"]) == (written["memory_id"], written["status"])
    # Two rows that name each other are one conflict for the person who decides it.
    assert (counted["total"], counted["open_conflicts"]) == (2, 1), counted
    # Each row's conflict_with points at the other
    keys_to_peers = {r["memory_key"]: set(r["conflict_with"]) for r in result["rows"]}
    keys_to_ids = {r["memory_key"]: r["memory_id"] for r in result["rows"]}
    assert keys_to_peers["style"] == {keys_to_ids["style_v2"]}
    assert keys_to_peers["style_v2"] == {keys_to_ids["style"]}


@pytest.mark.asyncio
async def test_bulk_review_uses_hashes_from_the_compared_objects(
    control_plane_url, mint_test_token
) -> None:
    """The inspector can show 30.0 as 30. Use the same versions for advice and review."""
    from loom import Agent

    from server.core.hashing import served_content_sha256

    ns = f"limits-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
    scope = {"org": ORG, "namespace": ns}
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=token
    ) as a:
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
            default_conflict_policy="manual_review",
        )
        ids = []
        values = {}
        for month, limit in enumerate((12, 40), 1):
            key = f"sync/rule-{month}"
            value = {
                "rule": f"The maximum retry count for the sync service is {limit} attempts per batch.",
                "period_seconds": 30.0,
                "owner": "billing",
            }
            result = await a.memory.set(
                key,
                value,
                valid_at=datetime(2025, month, 2, tzinfo=UTC),
                memory_type="semantic",
                labels=[],
                wait_for_verdict=True,
            )
            ids.append(result["memory_id"])
            values[result["memory_id"]] = value
            await _wait_for_embedding(a, "maximum retry count", key)
        old, current = ids

        async def linked():
            r = await a.transport.post("/v1/conflicts.list", {**scope, "fresh": True})
            return {v["memory_id"]: v for v in r["rows"]} if len(r["rows"]) == 2 else None

        rows = await eventually(linked, description="the two different limits")
        pair = {"memory_id": current, "peer_id": old}
        advice = await a.transport.post("/v1/conflicts.propose_revision", {**scope, **pair})
        shown = {r["memory_id"]: r for r in advice["memories"]}
        assert set(shown) == set(rows) == set(ids) and len(advice["suggestions"]) == 1
        for mid in ids:
            row = rows[mid]
            detail = await a.transport.post("/v1/memory.get_by_id", {"org": ORG, "memory_id": mid})
            assert detail["found"] and detail["namespace"] == ns
            assert detail["version_text"] == row["version_text"]
            assert detail["memory_key"] == row["memory_key"] == shown[mid]["memory_key"]
            assert detail["value"] == row["value"] == shown[mid]["value"] == values[mid]
            assert served_content_sha256(detail["value"]) == detail["content_sha256"]
            assert (
                served_content_sha256(row["value"])
                == row["content_sha256"]
                == served_content_sha256(shown[mid]["value"])
            )

        item = {
            **pair,
            "memory_sha256": rows[current]["content_sha256"],
            "peer_sha256": rows[old]["content_sha256"],
        }
        result = await a.transport.post("/v1/conflicts.bulk_accept", {**scope, "items": [item]})
        assert result["resolved"] == 1, result
        assert not (await a.transport.post("/v1/conflicts.list", {**scope, "fresh": True}))["rows"]
        kept = await a.transport.post("/v1/memory.get_by_id", {"org": ORG, "memory_id": current})
        assert kept["found"] and kept["value"] == values[current]


@pytest.mark.asyncio
async def test_an_agent_can_ask_for_conflict_advice_without_settling_the_pair(
    control_plane_url, mint_test_token
) -> None:
    import httpx
    from loom import Agent

    from tests.integration._catalog import mcp, mcp_request

    org = unique_org("pair-advice")
    ns = "limits"
    scope = {"org": org, "namespace": ns}
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    async with (
        Agent(**scope, agent="t", base_url=control_plane_url, api_key=admin) as a,
        httpx.AsyncClient(base_url=control_plane_url) as client,
    ):
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
            default_conflict_policy="manual_review",
        )
        ids = []
        for key, attempts in [("limit", 12), ("other", 40)]:
            result = await a.memory.set(
                key,
                f"The maximum retry count for the sync service is {attempts} attempts per batch.",
                memory_type="semantic",
                labels=[],
                wait_for_verdict=True,
            )
            ids.append(result["memory_id"])
            await _wait_for_embedding(a, "maximum retry count", key)

        async def open_pair():
            page = await a.transport.post("/v1/conflicts.list", {**scope, "fresh": True})
            return {r["memory_id"]: r["version_text"] for r in page["rows"]}

        async def linked():
            versions = await open_pair()
            return versions if len(versions) == 2 else None

        before = await eventually(linked, description="both versions in the review queue")
        assert set(before) == set(ids)
        pair = {**scope, "memory_id": ids[0], "peer_id": ids[1]}
        op = "conflicts.propose_revision"
        request = {"op": op, "arguments": pair}
        saved = await a.transport.post("/v1/" + op, pair)
        assert [r["memory_id"] for r in saved["memories"]] == ids
        assert [s["decision"] for s in saved["suggestions"]] == ["allow"]
        for toolset in ("coding", "readonly"):
            reply = await mcp(client, viewer, "loom_op", request, "?toolset=" + toolset)
            assert {field: reply[field] for field in saved} == saved
        other = await mcp(
            client,
            viewer,
            "loom_op",
            {"op": op, "arguments": {**pair, "peer_id": str(uuid.uuid4())}},
            "?toolset=coding",
        )
        assert [m["memory_id"] for m in other["memories"]] == ids[:1]
        assert not other.get("suggestions") and "No open pair" in other["note"]

        limited = mint_test_token(
            org=org, namespaces=[ns], roles=["viewer"], read_scope="own_user", read_user_id="one"
        )
        # The fixture's default subject owns this namespace through a direct grant.
        outside = mint_test_token(
            org=org, namespaces=["elsewhere"], roles=["viewer"], subject="outside"
        )
        for token, call, code in (
            (limited, request, "AUTH_INSUFFICIENT"),
            (outside, request, "NAMESPACE_NOT_ACCESSIBLE"),
            (
                viewer,
                {"op": "conflicts.resolve", "arguments": {**pair, "decision": "allow"}},
                "AUTH_INSUFFICIENT",
            ),
        ):
            response = await mcp_request(
                client,
                token,
                "tools/call",
                {"name": "loom_op", "arguments": call},
                "?toolset=coding",
            )
            refused = response.json()["result"]
            assert refused["isError"] and refused["structuredContent"]["code"] == code, refused
            assert "maximum retry count" not in response.text
        assert await open_pair() == before


@pytest.mark.asyncio
async def test_conflict_advice_reads_the_pair_from_the_later_restore(
    control_plane_url, mint_test_token
) -> None:
    """A later snapshot has both flags. The earlier one still holds the first id."""
    from loom import Agent

    org = unique_org("restored-pair")
    token = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer", "org_admin"])
    ns, target = "rules", "copy"
    async with Agent(
        org=org, namespace=ns, agent="first", base_url=control_plane_url, api_key=token
    ) as a:
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
            default_conflict_policy="manual_review",
        )

        async def restore(agent: str) -> None:
            payload = await a.transport.post(
                "/v1/namespace.snapshot", {"org": org, "namespace": ns, "include_audit_tail_n": 0}
            )
            restored = await a.transport.post(
                "/v1/namespace.restore",
                {"org": org, "target_namespace": target, "rebind_agent": agent, "payload": payload},
            )
            assert restored["restored"]

        first = await a.memory.set(
            "limit",
            "The maximum retry count for the sync service is 12 attempts per batch.",
            memory_type="semantic",
            labels=[],
            wait_for_verdict=True,
        )
        await _wait_for_embedding(a, "maximum retry count", "limit")
        await restore("earlier")
        second = await a.memory.set(
            "other",
            "The maximum retry count for the sync service is 40 attempts per batch.",
            memory_type="semantic",
            labels=[],
            wait_for_verdict=True,
        )
        assert (await a.memory.get("limit"))["status"] == "conflicted"
        await restore("later")
        left, right = first["memory_id"], second["memory_id"]
        for mid, peer in [(left, right), (right, left)]:
            advice = await a.transport.post(
                "/v1/conflicts.propose_revision",
                {"org": org, "namespace": target, "memory_id": mid, "peer_id": peer},
            )
            assert [r["memory_id"] for r in advice["memories"]] == [mid, peer]
            assert [s["decision"] for s in advice["suggestions"]] == ["allow"]


@pytest.mark.asyncio
async def test_conflict_advice_reads_only_the_context_its_writer_requested(
    monkeypatch, mint_test_token
) -> None:
    """A private copy gives its writer context. It never calls for a conflict decision."""
    import httpx
    from loom import Agent

    from server.core.ch import get_client
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._catalog import mcp
    from tests.integration._in_process import listening
    from tests.integration.label_world import boot_label_loader
    from tests.integration.per_item_world import AGENT, ENG, R1, add_people, email, grant_people

    org = unique_org("conflict-context")
    token = mint_test_token(
        org=org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex}",
        first_party=True,
    )
    # A server that requires a token: another reads no mirrored copy.
    boot_label_loader(monkeypatch)
    async with listening(monkeypatch) as url:
        ch = get_client()
        await add_people(ch, org)
        await grant_people(ch, org, ["x"], role="writer", version=2)
        copy = await _mirrored_copy.install(
            org, ENG, "# Pricing\n\nThe price list.\n", AccessList(emails=(email("x"),))
        )
        async with Agent(org=org, namespace=ENG, agent=AGENT, base_url=url, api_key=token) as a:
            scope = {"org": org, "namespace": ENG}
            doc = await a.transport.post(
                "/v1/knowledge.get",
                {
                    **scope,
                    "source_uri": copy.public_uri,
                    "include_per_item": True,
                },
            )
            assert doc["found"] and "The price list." in doc["content"]
            text = "The list price rises four percent next quarter."
            key = {**scope, "agent": AGENT, "memory_key": "kept-note"}
            sent = await a.transport.post("/v1/memory.set", {**key, "value": text})
            assert sent["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}

            async def ready() -> str | None:
                kept = await a.transport.post(
                    "/v1/memory.get", {**key, "user_id": "x", "include_per_item": "own"}
                )
                return str(kept["memory_id"]) if kept["found"] else None

            mid = await eventually(ready, description="the copy the writer can read")
            async with httpx.AsyncClient(base_url=url) as client:
                for mode, expected in (("own", True), (False, False)):
                    args = {**scope, "memory_id": mid, "include_per_item": mode}
                    api = await a.transport.post("/v1/conflicts.propose_revision", args)
                    agent = await mcp(
                        client,
                        token,
                        "loom_op",
                        {"op": "conflicts.propose_revision", "arguments": args},
                        "?toolset=coding",
                    )
                    for advice in (api, agent):
                        assert advice["found"] is expected
                        assert [row["value"] for row in advice["memories"]] == (
                            [text] if expected else []
                        )
                        assert not advice["suggestions"]


@pytest.mark.asyncio
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority can lead its projection")
@pytest.mark.parametrize("restricted", ["", "target", "peer", "one_way", "settled"])
async def test_conflict_advice_reads_a_pair_before_it_reaches_the_queue(
    control_plane_url, mint_test_token, restricted: str
) -> None:
    """The advice must match the verdict the writer can already read."""
    from loom import Agent

    from server.memory.store import pg_memory, pg_publish, rows

    ns = f"before-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        try:
            left, right = [
                (await a.memory.set(k, v, user_id=u, labels=[], wait_for_verdict=True))["memory_id"]
                for k, v, u in [
                    ("depart", "Book a flight on Monday", "one"),
                    ("on-call", "Stay until Friday", "two"),
                ]
            ]
            target = {"org": ORG, "namespace": ns, "memory_id": left}

            async def advice(**extra: str):
                return await a.transport.post("/v1/conflicts.propose_revision", {**target, **extra})

            async def visible():
                return (await advice())["found"]

            await eventually(visible, description="the first revision at the reader")
            heads = await pg_memory.heads_by_ids(ORG, ns, [left, right])
            pair = []
            for mid, peer in [(left, right), (right, left)]:
                head = rows._hydrate(heads[mid])
                pair.append(
                    rows.build_memory_version_row(
                        head,
                        status="active"
                        if restricted == "settled" and mid == right
                        else "conflicted",
                        conflict_with=[] if restricted == "one_way" and mid == right else [peer],
                        version=rows.version_over(head),
                        pinned=int(mid == right),
                        sensitivity="high"
                        if restricted == ("target" if mid == left else "peer")
                        else "low",
                    )
                )
            # Hold the writer's lease until the advice has been read.
            committed = await pg_publish.commit(pair, follow_ups=True)
            try:
                assert (await a.memory.get("depart", user_id="one"))["status"] == "conflicted"
                out = await advice()
                if restricted in ("one_way", "settled"):
                    for comparison in [out, await advice(peer_id=right)]:
                        assert [m["memory_id"] for m in comparison["memories"]] == [left, right]
                        assert not comparison["suggestions"]
                        assert "No open pair" in comparison["note"]
                    return
                if restricted:
                    assert out["found"] is (restricted == "peer")
                    assert [m["memory_id"] for m in out["memories"]] == (
                        [left] if restricted == "peer" else []
                    )
                    assert not out["suggestions"]
                    if restricted == "peer":
                        assert (
                            "still flagged" in out["note"] and "unavailable to you" in out["note"]
                        )
                    return
                assert [m["memory_id"] for m in out["memories"]] == [left, right], out
                assert [(m["memory_key"], m["value"]) for m in out["memories"]] == [
                    ("depart", "Book a flight on Monday"),
                    ("on-call", "Stay until Friday"),
                ]
                (suggestion,) = out["suggestions"]
                assert suggestion["decision"] == "contract"
                assert suggestion["peer_local_ids"] == [2]
                narrowed = await advice(peer_id=right)
                assert narrowed["suggestions"] == out["suggestions"]
                unrelated = await advice(peer_id=str(uuid.uuid4()))
                assert [m["memory_id"] for m in unrelated["memories"]] == [left]
                assert not unrelated["suggestions"]
                await _check_advice_needs_namespace_access(
                    control_plane_url, mint_test_token, target
                )
            finally:
                await pg_publish.hand_over(committed, returned=True)
        finally:
            await pg.close_pool()


async def _check_advice_needs_namespace_access(base, mint, target: dict[str, str]) -> None:
    from loom import Agent
    from loom.errors import AuthInsufficient

    ns = target["namespace"]
    token = mint(
        org=ORG, namespaces=[ns], roles=["writer"], read_scope="own_user", read_user_id="one"
    )
    async with Agent(org=ORG, namespace=ns, agent="t", base_url=base, api_key=token) as reader:
        # The list accepts a token for one user. The advice operation requires
        # namespace access even when this user can read the target.
        with pytest.raises(AuthInsufficient, match="read scope"):
            await reader.transport.post("/v1/conflicts.propose_revision", target)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("unit", "current_at"),
    [
        ("ms", "2026-01-02T00:00:00Z"),
        ("seconds", "2026-01-02T00:00:00Z"),
        ("ms", "2026-01-02T00:00:00.123Z"),
        ("ms", "2026-01-02T05:30:00+05:30"),
        ("ms", "2026-01-01T20:30:00-04:00"),
    ],
)
async def test_a_bulk_import_counts_only_the_readings_it_replaces(
    control_plane_url, mint_test_token, reverse: bool, unit: str, current_at: str
) -> None:
    from loom import Agent

    ns = f"readings-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
    intro = "Confirm these client settings for monthly invoices in the remote archive. "
    entries = [
        ("rules/previous", "The retry delay changed from 12 ms to 40 ms for billing.", 1),
        ("rules/current", f"The retry delay is 41 {unit} for billing.", 2),
    ]
    if reverse:
        entries.reverse()
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=token
    ) as a:
        await a.namespaces.register(
            owner_email="test-suite", default_conflict_policy="manual_review"
        )
        for i, (key, claim, day) in enumerate(entries):
            entry = {
                "memory_key": key,
                "value": intro + claim,
                "memory_type": "semantic",
                "valid_at": "2026-01-01T00:00:00Z" if day == 1 else current_at,
                "labels": [],
            }
            result = await a.transport.post(
                "/v1/memory.bulk_set",
                {
                    "org": ORG,
                    "namespace": ns,
                    "agent": "t",
                    "entries": [entry],
                    "detect_updates": True,
                },
            )
            assert len(result["written"]) == 1
            assert result["value_updates_linked"] == int(i > 0 and unit == "ms")
            if not i:
                await _wait_for_embedding(a, intro + claim, key)
        earlier = await a.memory.get("rules/previous")
        current = await a.memory.get("rules/current")
        assert current and current["status"] != "superseded"
        assert earlier and (earlier["status"] == "superseded") == (unit == "ms")


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", ["rules/first", "rules/second", "both", "reverse"])
async def test_a_bulk_import_keeps_both_values_the_reviewer_allowed(
    control_plane_url, mint_test_token, repeat: str
) -> None:
    """Changing a lifetime can rewrite the same text after a reviewer kept the pair."""
    from loom import Agent

    ns = f"keep-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    intro = "Confirm these client settings for monthly invoices in the remote archive. "
    first, second = "rules/first", "rules/second"
    entries = {
        key: {
            "memory_key": key,
            "value": intro + f"The retry delay is {day}ms for billing.",
            "memory_type": "semantic",
            "valid_at": f"2026-01-0{day}T00:00:00Z",
            "labels": [],
        }
        for day, key in enumerate([first, second], 1)
    }
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=token
    ) as a:
        await a.namespaces.register(
            owner_email="test-suite", default_conflict_policy="manual_review"
        )
        for key in entries:
            await a.memory.set(
                key,
                entries[key]["value"],
                memory_type="semantic",
                valid_at=datetime.fromisoformat(entries[key]["valid_at"]),
                wait_for_verdict=True,
                labels=[],
            )
            await _wait_for_embedding(a, entries[key]["value"], key)

        async def flagged():
            result = await a.conflicts.list()
            return result if len(result["rows"]) == 2 else None

        await eventually(flagged, description="both delays in review")
        allowed = await a.conflicts.resolve(
            (await a.memory.get(first))["memory_id"], "allow", reason="different release channels"
        )
        assert allowed["resolved"]
        before = {key: await a.memory.get(key) for key in entries}
        assert all(row["status"] == "active" for row in before.values())
        keys = [repeat]
        if repeat in ("both", "reverse"):
            # The batch can retire a sibling even before it checks stored peers.
            await a.namespaces.register(
                owner_email="test-suite", default_conflict_policy="newest_wins"
            )
            keys = [first, second] if repeat == "both" else [second, first]
        result = await a.transport.post(
            "/v1/memory.bulk_set",
            {
                "org": ORG,
                "namespace": ns,
                "agent": "t",
                "entries": [{**entries[k], "ttl_seconds": 86400} for k in keys],
                "detect_updates": True,
            },
        )
        assert len(result["written"]) == len(keys)
        after = {key: await a.memory.get(key) for key in entries}
        assert all(after[key]["expires_at"] for key in keys)
        assert result["value_updates_linked"] == 0
        for key, row in after.items():
            assert row["status"] == "active"
            assert row["value"] == before[key]["value"]
        assert len(await a.conflicts.allowlist_list()) == 1


@pytest.mark.asyncio
async def test_each_conflict_page_dates_the_claim_not_the_later_flag(
    control_plane_url: str,
    mint_test_token: Any,
) -> None:
    from loom import Agent

    ns = f"dated-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.namespaces.register(owner_email="test-suite", conflict_threshold=0.60)
        # Write the earlier fact last. Neither the order of insertion nor
        # the version of a conflict flag decides which fact is newer.
        await a.memory.set(
            "sync/limit",
            "The maximum retry count for the sync service is 40 attempts per batch.",
            valid_at=datetime(2025, 2, 7, tzinfo=UTC),
            memory_type="semantic",
            labels=[],
        )
        await _wait_for_embedding(a, "maximum retry count", "sync/limit")
        await a.memory.set(
            "sync/original",
            "The maximum retry count for the sync service is 12 attempts per batch.",
            valid_at=datetime(2025, 1, 4, tzinfo=UTC),
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        ask = {
            "org": ORG,
            "namespace": ns,
            "limit": 1,
            "fresh": True,
            "fields": ["claim_order", "version_text"],
        }
        first = await a.transport.post("/v1/conflicts.list", ask)
        second = await a.transport.post(
            "/v1/conflicts.list", {**ask, "before_version": int(first["next_version_cursor"])}
        )
        assert second["next_version_cursor"] is None
        (left,) = first["rows"]
        (right,) = second["rows"]
        orders = {r["memory_key"]: r["claim_order"] for r in (left, right)}
        current, prior = orders["sync/limit"], orders["sync/original"]
        assert (current["dated_day"], prior["dated_day"]) == ("2025-02-07", "2025-01-04")
        assert int(current["asserted_ns"]) < int(prior["asserted_ns"])
        assert int(current["effective_ns"]) > int(prior["effective_ns"])
        assert "value" not in left and "value" not in right
        for fields in ([], None):
            full = await a.transport.post(
                "/v1/conflicts.list", {**ask, "fields": fields, "limit": 2}
            )
            assert all("value" in r for r in full["rows"])
            assert {r["memory_key"]: r["claim_order"] for r in full["rows"]} == orders


# The conflicted rows of a namespace as stored, read in this process.
_CONFLICTED_SQL = (
    "SELECT memory_id, agent, user_id, session_id, memory_key, version, content_sha256,"
    " entities FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
    " AND status = 'conflicted' AND tombstoned_at IS NULL"
    " SETTINGS select_sequential_consistency = 1"
)


async def _stamped_conflicts(agent: Any, ns: str) -> dict[str, int]:
    """Three conflicting memories written into `ns` through `agent`, each given its
    entities by the entity pass run here (`apply_entities_batch`) unless the server's own
    pass gave them first: each stored conflicted row's version by its memory id."""
    from server.core.ch import get_client
    from server.memory.store import entities as entity_store

    ch, where = get_client(), {"org": ORG, "ns": ns}
    # The threshold test_semantic_conflict_flags_both_rows uses: each later text is 0.24
    # to 0.28 from the first under the CI embedder (fake-ngram-1024), inside it.
    await agent.namespaces.register(owner_email="test-suite", conflict_threshold=0.60)
    await agent.memory.set(
        "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
    )
    await _wait_for_embedding(agent, "2-space indentation", "style")
    for key, tail in (
        ("style_v2", "throughout the project"),
        ("style_v3", "across the repository"),
    ):
        await agent.memory.set(
            key,
            f"Always use 2-space indentation {tail}",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )

    async def flagged():
        rows = await ch.query_all(_CONFLICTED_SQL, params=where)
        return rows if len(rows) == 3 else None

    heads = await eventually(flagged, description="the three conflicted rows")
    columns = ("agent", "user_id", "session_id", "memory_key", "version", "content_sha256")
    unstamped = [
        {"org": ORG, "namespace": ns, **{c: r[c] for c in columns}, "entities": ["style"]}
        for r in heads
        if not r["entities"]
    ]
    if unstamped:
        await entity_store.apply_entities_batch(unstamped)
    stamped = await ch.query_all(_CONFLICTED_SQL, params=where)
    assert len(stamped) == 3 and all(r["entities"] for r in stamped), stamped
    return {str(r["memory_id"]): int(r["version"]) for r in stamped}


@pytest.mark.asyncio
@pytest.mark.skipif(pg.enabled(), reason="the entity pass runs here on the ClickHouse rows")
async def test_conflicted_rows_the_entity_pass_stamps_with_one_version_are_each_listed_once(
    control_plane_url: str,
    mint_test_token: Any,
) -> None:
    """The entity pass re-emits the rows it extracted entities from at one version. Three
    conflicted rows take their entities from the pass run here, so they share its version,
    which a page of one row cuts. The server's own pass can give some of them entities
    first, and a later flag can then write them at versions of their own, so the rows are
    written again in a fresh namespace, up to three times, until two of them share a
    version. Read one row a page, each next page asked with the `next_version_cursor` and
    `next_row_cursor` the page before answered over HTTP, every conflicted row is listed
    exactly once. The pass never re-emits a row that holds entities, so no row moves while
    the pages are read. Fails when the next page is asked with the version alone, which
    starts below the shared version and never lists the rest of it."""
    from loom import Agent

    for _attempt in range(3):
        ns = f"pages-{uuid.uuid4().hex[:6]}"
        tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
        async with Agent(
            org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
        ) as a:
            versions = await _stamped_conflicts(a, ns)
            if len(set(versions.values())) == len(versions):
                continue  # no two rows share a version: no page boundary to cross
            scope = {"org": ORG, "namespace": ns, "fresh": True}
            listed: list[str] = []
            cursor: dict[str, Any] = {}
            for _page in range(len(versions) + 1):
                page = await a.transport.post("/v1/conflicts.list", {**scope, "limit": 1, **cursor})
                listed += [r["memory_id"] for r in page["rows"]]
                if page["next_version_cursor"] is None:
                    break
                assert isinstance(page["next_row_cursor"], str), page
                cursor = {
                    "before_version": page["next_version_cursor"],
                    "row_cursor": page["next_row_cursor"],
                }
            assert page["next_row_cursor"] is None
        assert sorted(listed) == sorted(versions), (listed, versions)
        return
    pytest.fail("three namespaces each left their conflicted rows at versions of their own")


@pytest.mark.asyncio
async def test_a_refused_same_key_retirement_answers_the_conflicted_status(
    control_plane_url,
    mint_test_token,
) -> None:
    """Under `newest_wins`, a session writes `deploy.window` as an `external` source over
    another session's asserted row of it. The inline check skips its own key (`clear`),
    and the older row's higher standing refuses its retirement: both rows are flagged.
    `conflicts.list` then names the class of the copied row and none for the row written
    in Loom, whole and under `fields`, where each row keeps its `memory_id`.
    Fails when the write answers `active` for the row it stored as `conflicted`, or when
    the listing names a class for the row written in Loom, none for the copied row, or
    leaves `memory_id` out under `fields`, or when the advice serves the copied text to
    an agent without a fence."""
    import json

    import httpx
    from loom import Agent

    from tests.integration._catalog import mcp_request
    from tests.integration._mcp_revisions import SESSION, stateless

    ns = f"conf-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    scope = {"org": ORG, "namespace": ns, "agent": "t", "memory_key": "deploy.window"}
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.namespaces.register(owner_email="test-suite", default_conflict_policy="newest_wins")
        held = await a.transport.post(
            "/v1/memory.set",
            {**scope, "labels": [], "session_id": "s1", "value": "Deploys go out on Tuesday"},
        )
        written = await a.transport.post(
            "/v1/memory.set",
            {
                **scope,
                "labels": [],
                "session_id": "s2",
                "value": "Deploys go out on Thursday",
                "source_class": "external",
                "wait_for_verdict": True,
            },
        )
        advice = await a.transport.post(
            "/v1/conflicts.propose_revision",
            {"org": ORG, "namespace": ns, "memory_id": written["memory_id"]},
        )
        stored = await a.transport.post("/v1/memory.get", {**scope, "session_id": "s2"})
        kept = await a.transport.post("/v1/memory.get", {**scope, "session_id": "s1"})
        listing = {"org": ORG, "namespace": ns, "fresh": True}

        # The queue follows publication.
        async def both_listed():
            found = await a.transport.post("/v1/conflicts.list", listing)
            return found if len(found["rows"]) == 2 else None

        whole = await eventually(both_listed, description="both conflict rows in the queue")
        lean = await a.transport.post("/v1/conflicts.list", {**listing, "fields": ["value"]})
    (suggestion,) = advice["suggestions"]
    assert suggestion["decision"] == "revise"
    assert "At least one other memory shares this key" in suggestion["rationale"]
    assert "Compare their sources and dates" in suggestion["rationale"]
    assert written["conflict_verdict"] == "clear", written
    assert (written["status"], stored["status"]) == ("conflicted", "conflicted"), written
    assert (kept["memory_id"], kept["status"]) == (held["memory_id"], "conflicted")
    for page in (whole, lean):
        named = {r["memory_id"]: r.get("source_class") for r in page["rows"]}
        assert named == {written["memory_id"]: "external", held["memory_id"]: None}
    assert all("value" in r and "version" not in r for r in lean["rows"])
    # A copied value needs a fence whether the caller targets it or its peer.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        plugin = {"name": "claude-code", "version": "1"}
        query = "?toolset=coding"
        opened = await mcp_request(
            client,
            tok,
            "initialize",
            {"protocolVersion": SESSION, "capabilities": {}, "clientInfo": plugin},
            query,
        )
        for target, peer in ((held, written), (written, held)):
            pair = {
                "org": ORG,
                "namespace": ns,
                "memory_id": target["memory_id"],
                "peer_id": peer["memory_id"],
            }
            call = {"op": "conflicts.propose_revision", "arguments": pair}
            params = {"name": "loom_op", "arguments": call}
            replies = (
                await mcp_request(
                    client,
                    tok,
                    "tools/call",
                    params,
                    query,
                    session=opened.headers["mcp-session-id"],
                ),
                await stateless(client, tok, "tools/call", params, client=plugin, query=query),
            )
            for reply in replies:
                result = reply.json()["result"]
                assert not result["isError"], result
                text = json.loads(result["content"][0]["text"].splitlines()[-1])
                for body in (text, result["structuredContent"]):
                    rows = {r["memory_id"]: r for r in body["memories"]}
                    copied = rows[written["memory_id"]]
                    assert copied["value"].startswith("<<data value ")
                    assert "\nDeploys go out on Thursday\n<</data " in copied["value"]
                    assert copied["source_class"] == "external"
                    assert rows[held["memory_id"]]["value"] == "Deploys go out on Tuesday"
    assert {r["memory_id"]: r.get("source_class") for r in advice["memories"]} == named


@pytest.mark.asyncio
async def test_canonical_match_returns_existing_id(
    control_plane_url,
    mint_test_token,
) -> None:
    """A write whose canonical-normalized text matches an active peer
    returns the peer's memory_id without inserting a new row."""
    from loom import Agent

    ns = f"canon-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        first = await a.memory.set(
            "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
        )
        await _wait_for_embedding(a, "2-space indentation", "style")
        # Punctuation + case difference only — canonical form matches
        second = await a.memory.set(
            "style_v2",
            "always use 2-SPACE indentation.",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        assert second["memory_id"] == first["memory_id"], (
            f"canonical-match should return first's id "
            f"{first['memory_id']!r}, got {second['memory_id']!r}"
        )
        missed = await a.memory.get("style_v2")
    # Nothing was stored under style_v2: the answer says so and names the key to read.
    assert (second["noop"], second["merged_into_key"], second["status"]) == (True, "style", "")
    assert "memory.get(memory_key='style')" in second["next"], second
    assert missed is None


@pytest.mark.asyncio
async def test_a_restatement_by_another_user_keeps_its_own_row(
    control_plane_url,
    mint_test_token,
) -> None:
    """A namespace-wide token writing for two users: the second user's
    restatement is written as that user's row, and each user's search finds
    their own. Merged into the first user's row, it would be invisible to the
    second user's reads."""
    from loom import Agent

    ns = f"canon-users-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        alice = await a.memory.set(
            "seat_a", "Prefers aisle seats", memory_type="semantic", user_id="alice", labels=[]
        )
        await _wait_for_embedding(a, "aisle seats", "seat_a")
        bob = await a.memory.set(
            "seat_b",
            "prefers AISLE seats.",
            memory_type="semantic",
            user_id="bob",
            wait_for_verdict=True,
            labels=[],
        )
        assert bob["conflict_verdict"] == "clear" and not bob.get("noop"), bob
        assert bob["memory_id"] != alice["memory_id"]
        row = await a.memory.get("seat_b", user_id="bob")
        assert row is not None
        fields = ("value", "agent", "user_id", "session_id", "memory_type", "status", "pinned")
        assert [row[f] for f in fields] == [
            "prefers AISLE seats.",
            "t",
            "bob",
            "-",
            "semantic",
            "active",
            False,
        ]
        assert row["memory_id"] == bob["memory_id"]
        assert (row["duplicate_of"], row.get("conflict_with") or []) == ("", [])
        # The same user's restatement still merges.
        again = await a.memory.set(
            "seat_a2",
            "Prefers aisle seats",
            memory_type="semantic",
            user_id="alice",
            wait_for_verdict=True,
            labels=[],
        )
        assert again["memory_id"] == alice["memory_id"], again

        async def own(user: str) -> list[str] | None:
            hits = await a.memory.search("aisle seats", user_id=user, top_k=5)
            keys = [h.memory_key for h in hits]
            return keys or None

        assert await eventually(lambda: own("bob"), description="bob's row") == ["seat_b"]
        assert await own("alice") == ["seat_a"]


@pytest.mark.asyncio
async def test_pinned_short_circuits_conflicting_write(
    control_plane_url,
    mint_test_token,
) -> None:
    """A non-pinned write that would conflict with a pinned peer is
    rejected with 409 PINNED_CONFLICT. Caller must explicitly
    update_by_id the pinned row to change its value."""
    from loom import Agent, LoomError

    ns = f"pinned-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        # Loosen per-namespace threshold so fake-ngram embeddings on
        # near-paraphrase test strings still trigger the conflict
        # path under test. See test_semantic_conflict_flags_both_rows
        # for the rationale.
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
        )
        pinned = await a.memory.pin(
            "style",
            "Always use 2-space indentation",
            memory_type="semantic",
            labels=[],  # The test supplies the rule without reading any namespace.
        )
        await _wait_for_embedding(a, "2-space indentation", "style")
        with pytest.raises(LoomError) as excinfo:
            await a.memory.set(
                "style_v2",
                "Always use 2-space indentation throughout the project",
                memory_type="semantic",
                wait_for_verdict=True,
                labels=[],
            )
        msg = str(excinfo.value)
        assert "PINNED_CONFLICT" in msg, msg
        # Pinned row is still readable + unmodified
        got = await a.memory.get("style")
        assert got is not None
        assert got["value"] == "Always use 2-space indentation"
        assert got["memory_type"] == "semantic"
        # And the pinned row's memory_id is what the caller saw
        assert got["pinned"] is True
        del pinned  # variable referenced for debugging if the assertion fails


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["allow", "revise", "contract", "bulk"])
async def test_a_decision_on_one_pair_keeps_the_remaining_comparisons(
    control_plane_url, mint_test_token, decision: str
) -> None:
    """Three mutually disputed claims. Settle just the first two, then
    decide each remaining pair using the IDs the queue still offers."""
    from loom import Agent, LoomError

    ns = f"peers-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin", "writer"])
    scope = {"org": ORG, "namespace": ns}
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=token
    ) as a:
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
            default_conflict_policy="manual_review",
        )
        ids = []
        for month, limit in enumerate([12, 40, 65], 1):
            key = f"sync/rule-{month}"
            result = await a.memory.set(
                key,
                f"The maximum retry count for the sync service is {limit} attempts per batch.",
                valid_at=datetime(2025, month, 2, tzinfo=UTC),
                memory_type="semantic",
                labels=[],
                wait_for_verdict=True,
            )
            ids.append(result["memory_id"])
            await _wait_for_embedding(a, "maximum retry count", key)
        old, current, other = ids

        async def pairs(want: set[frozenset[str]]) -> dict[str, Any] | None:
            page = await a.transport.post("/v1/conflicts.list", {**scope, "fresh": True})
            rows = {v["memory_id"]: v for v in page["rows"]}
            actual = {
                frozenset([mid, p])
                for mid, row in rows.items()
                for p in row["conflict_with"]
                if p in rows and mid in rows[p]["conflict_with"]
            }
            if actual != want or set(rows) != {mid for pair in want for mid in pair}:
                return None
            return page

        original = {frozenset([old, current]), frozenset([old, other]), frozenset([current, other])}
        visible = await eventually(lambda: pairs(original), description="three open pairs")
        before = {r["memory_id"]: r for r in visible["rows"]}
        pair = {"memory_id": current, "peer_id": old}
        if decision == "bulk":
            item = {
                **pair,
                "memory_sha256": before[current]["content_sha256"],
                "peer_sha256": before[old]["content_sha256"],
            }
            out = await a.transport.post("/v1/conflicts.bulk_accept", {**scope, "items": [item]})
        else:
            out = await a.transport.post(
                "/v1/conflicts.resolve", {**scope, **pair, "decision": decision}
            )
        assert out["resolved"], out
        remaining = (
            [old, current] if decision == "allow" else [old if decision == "contract" else current]
        )
        if decision == "allow":
            # Neither of the two remaining comparisons can be changed by
            # submitting the same decision on an unmarked pair.
            with pytest.raises(LoomError) as refusal:
                await a.transport.post(
                    "/v1/conflicts.resolve", {**scope, **pair, "decision": "allow"}
                )
            assert refusal.value.status == 422
        while remaining:
            want = {frozenset([kept, other]) for kept in remaining}
            await eventually(
                lambda want=want: pairs(want), description="other comparisons still open"
            )
            chosen = await a.transport.post(
                "/v1/conflicts.resolve",
                {**scope, "memory_id": remaining.pop(), "peer_id": other, "decision": "allow"},
            )
            assert chosen["resolved"]
        await eventually(lambda: pairs(set()), description="all comparisons settled")


@pytest.mark.asyncio
async def test_resolve_revise_supersedes_peers(
    control_plane_url,
    mint_test_token,
) -> None:
    """resolve(memory_id, decision='revise') supersedes every peer
    in the chosen memory's conflict_with set behind it, as the conflict
    resolver retires a row; chosen stays active; subsequent conflicts.list
    returns empty for the namespace."""
    from loom import Agent

    ns = f"resolve-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        # Loosen per-namespace threshold; see top test for rationale.
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
        )
        await a.memory.set(
            "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
        )
        await _wait_for_embedding(a, "2-space indentation", "style")
        winner = await a.memory.set(
            "style_v2",
            "Always use 2-space indentation throughout the project",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        # Both flagged before resolve
        pre = await a.conflicts.list()
        assert len(pre["rows"]) == 2
        assert all(row["version_text"] == str(row["version"]) for row in pre["rows"])
        # Resolve in favor of style_v2
        resolved = await a.conflicts.resolve(
            winner["memory_id"],
            "revise",
            reason="v2 is the complete statement",
        )
        assert resolved["resolved"] is True
        assert resolved["affected_versions"] == {
            row["memory_id"]: row["version_text"] for row in pre["rows"]
        }
        assert (resolved["total"], resolved["open_conflicts"]) == (0, 0), resolved
        # No remaining conflicts
        post = await a.conflicts.list()
        assert len(post["rows"]) == 0
        lost = await a.memory.get("style")
        kept = await a.memory.get("style_v2")
    assert (lost["status"], lost["superseded_by"]) == ("superseded", winner["memory_id"])
    assert lost["value"] == "Always use 2-space indentation"
    assert kept["status"] == "active"


@pytest.mark.asyncio
async def test_resolve_allow_allowlists_the_pair_of_an_accepted_settlement_only(
    control_plane_url,
    mint_test_token,
) -> None:
    """resolve(memory_id, decision='allow') returns both rows to active and records
    the key pair once, under the token's actor and with why. An allow that decides
    nothing, on a row that is not flagged or on the pair once it is settled, records no
    pair."""
    from loom import Agent

    ns = f"allow-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        # Loosen per-namespace threshold; see top test for rationale.
        await a.namespaces.register(
            owner_email="test-suite",
            conflict_threshold=0.60,
        )
        plain = await a.memory.set("on_call", "The on-call shift starts on Monday", labels=[])
        await a.memory.set(
            "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
        )
        await _wait_for_embedding(a, "2-space indentation", "style")
        flagged = await a.memory.set(
            "style_v2",
            "Always use 2-space indentation throughout the project",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        before = (await a.conflicts.list())["rows"]
        assert len(before) == 2

        nothing = await a.conflicts.resolve(plain["memory_id"], "allow", reason="not flagged")
        assert (nothing["resolved"], nothing["affected_memory_ids"]) == (False, [])
        assert nothing["affected_versions"] == {}
        assert await a.conflicts.allowlist_list() == []

        # The API and this resolver use separate processes. A busy review
        # must leave the pair open for the reviewer to retry.
        from loom.errors import PreconditionFailed

        from server.memory.app import conflict_resolver as resolver

        current, earlier = [await resolver._head(ORG, ns, row["memory_id"]) for row in before]
        async with resolver._pair_locks(ORG, ns, current, earlier):
            with pytest.raises(PreconditionFailed) as busy:
                await a.conflicts.resolve(flagged["memory_id"], "allow", reason="both rules stand")
            assert busy.value.status == 409
            assert await a.conflicts.allowlist_list() == []
            assert len((await a.conflicts.list())["rows"]) == 2

        settled = await a.conflicts.resolve(
            flagged["memory_id"], "allow", reason="both rules stand", resolved_by="itest"
        )
        assert settled["resolved"] is True and len(settled["affected_memory_ids"]) == 2
        assert settled["affected_versions"] == {
            row["memory_id"]: row["version_text"] for row in before
        }
        assert settled["ignored_args"] == ["resolved_by"]
        assert (await a.conflicts.list())["rows"] == []
        for key in ("style", "style_v2"):
            assert (await a.memory.get(key))["status"] == "active"
        advice = await a.transport.post(
            "/v1/conflicts.propose_revision",
            {"org": ORG, "namespace": ns, "memory_id": flagged["memory_id"]},
        )
        assert advice["found"] and not advice["suggestions"]
        assert "no longer" in advice["note"]
        pairs = await a.conflicts.allowlist_list()
        assert [
            (p["memory_key_a"], p["memory_key_b"], p["allowed_by"], p["reason"]) for p in pairs
        ] == [("style", "style_v2", "process:test-suite", "both rules stand")]

        again = await a.conflicts.resolve(flagged["memory_id"], "allow", reason="twice")
        assert (again["resolved"], again["affected_memory_ids"]) == (False, [])
        assert await a.conflicts.allowlist_list() == pairs


@pytest.mark.asyncio
async def test_list_conflicted_only_lists_each_conflicted_row_as_its_own(
    control_plane_url,
    mint_test_token,
) -> None:
    """`memory.list` with `conflicted_only` returns the conflicted rows themselves: a newer,
    unrelated row another agent wrote under a conflicted key is not listed in its place."""
    from loom import Agent

    ns = f"confl-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with (
        Agent(org=ORG, namespace=ns, agent="a1", base_url=control_plane_url, api_key=tok) as a1,
        Agent(org=ORG, namespace=ns, agent="a2", base_url=control_plane_url, api_key=tok) as a2,
    ):
        # The threshold test_semantic_conflict_flags_both_rows uses, for the same strings.
        await a1.namespaces.register(owner_email="test-suite", conflict_threshold=0.60)
        await a1.memory.set(
            "style", "Always use 2-space indentation", memory_type="semantic", labels=[]
        )
        await _wait_for_embedding(a1, "2-space indentation", "style")
        await a1.memory.set(
            "shared",
            "Always use 2-space indentation throughout the project",
            memory_type="semantic",
            wait_for_verdict=True,
            labels=[],
        )
        await a2.memory.set(
            "shared", "The office plants are watered on Fridays.", memory_type="semantic", labels=[]
        )

        body = {"org": ORG, "namespace": ns, "agent": "*", "limit": 50}
        listed = await a1.transport.post("/v1/memory.list", {**body, "conflicted_only": True})

    rows = {(e["memory_key"], e["agent"]): e for e in listed["entries"]}
    assert set(rows) == {("style", "a1"), ("shared", "a1")}, listed["entries"]
    assert all(e["status"] == "conflicted" for e in rows.values())
    assert listed["total"] == 2


THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "body": "Signed in during the last 90 days."}
WEEK = {"term": "Active user", "body": "Signed in this week."}
# The two keys in the order an allowed pair stores them.
FINANCE_KEY, PLAIN_KEY = "definition/active-user-finance", "definition/zz-active-user"


async def _define(agent: Any, key: str, value: Any) -> None:
    """A definition saved for the whole namespace: agent, user and session `-`."""
    body = {"memory_key": key, "value": value, "memory_type": "definition", "labels": []}
    await agent.call("memory.set", body, agent_id="-")


async def _dispute(agent: Any) -> dict[str, Any]:
    """The namespace's one dispute, with its claims by key."""
    (dispute,) = (await agent.client.memory.definitions_disputes())["disputes"]
    return {**dispute, "by_key": {c["memory_key"]: c for c in dispute["claims"]}}


async def _allow_both(
    agent: Any, first: dict[str, Any], second: dict[str, Any], **more: Any
) -> Any:
    """`conflicts.resolve` deciding that the two claims both apply, on the hashes read."""
    body = {
        "memory_id": first["memory_id"],
        "peer_id": second["memory_id"],
        "decision": "allow",
        "reason": "finance counts a longer window",
        "approved_sha256": first["content_sha256"],
        "peer_approved_sha256": second["content_sha256"],
    }
    return await agent.call("conflicts.resolve", {**body, **more})


@pytest.mark.asyncio
async def test_an_edit_reopens_an_allowed_pair(control_plane_url, mint_test_token) -> None:
    """Fails when an allow of two definitions changes a memory, is recorded under the
    body's name, leaves the dispute suspected, or still allows it after either text
    changed; and when a decision on the text as it was is accepted after the edit."""
    from loom import Agent
    from loom.errors import PreconditionFailed

    ns = f"allow-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="lead")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await _define(a, PLAIN_KEY, THIRTY)
        await _define(a, FINANCE_KEY, NINETY)
        before = await _dispute(a)
        assert (before["state"], before["exceptions"]) == ("suspected", [])
        plain, finance = before["by_key"][PLAIN_KEY], before["by_key"][FINANCE_KEY]

        out = await _allow_both(a, plain, finance, resolved_by="somebody else")
        assert (out["resolved"], out["affected_memory_ids"], out["total"]) == (True, [], None)
        assert out["ignored_args"] == ["resolved_by"]

        allowed = await _dispute(a)
        assert allowed["state"] == "allowed"
        (exception,) = allowed["exceptions"]
        assert (exception["memory_key_a"], exception["memory_key_b"]) == (FINANCE_KEY, PLAIN_KEY)
        # The actor of the token that decided, whatever name the body carried.
        assert (exception["allowed_by"], exception["reason"], exception["current"]) == (
            "process:lead",
            "finance counts a longer window",
            True,
        )
        # No memory changed: both definitions are the rows the decision was read from.
        assert allowed["claims"] == before["claims"]
        for key in (PLAIN_KEY, FINANCE_KEY):
            row = await a.memory.get(key, agent_id="-")
            assert (row["status"], row["version"]) == ("active", before["by_key"][key]["version"])
        (listed,) = await a.conflicts.allowlist_list()
        assert (listed["memory_key_a"], listed["memory_key_b"]) == (FINANCE_KEY, PLAIN_KEY)

        # An edit to either definition reopens the dispute; the decision stays, as changed.
        await _define(a, FINANCE_KEY, {**NINETY, "body": "Signed in during the last 60 days."})
        reopened = await _dispute(a)
        assert reopened["state"] == "suspected"
        assert [e["current"] for e in reopened["exceptions"]] == [False]
        edited = reopened["by_key"][FINANCE_KEY]
        assert edited["content_sha256"] != finance["content_sha256"]

        # A decision made on the text as it was is refused, with both current hashes.
        with pytest.raises(PreconditionFailed) as refused:
            await _allow_both(a, plain, finance)
        assert refused.value.status == 409
        assert refused.value.current_sha256 == plain["content_sha256"]
        assert refused.value.detail["peer_current_sha256"] == edited["content_sha256"]
        assert (await _dispute(a))["state"] == "suspected"

        # Decided again on the edited text, in the other order: allowed again, one row.
        assert (await _allow_both(a, edited, plain))["resolved"] is True
        again = await _dispute(a)
        assert (again["state"], [e["current"] for e in again["exceptions"]]) == ("allowed", [True])

        # Removing the pair on the allowlist reopens it with no decision left.
        removed = await a.conflicts.allowlist_remove(FINANCE_KEY, PLAIN_KEY, reason="rethink")
        assert removed["removed"] is True
        gone = await _dispute(a)
        assert (gone["state"], gone["exceptions"]) == ("suspected", [])


@pytest.mark.asyncio
async def test_another_claim_under_the_name_reads_suspected(
    control_plane_url, mint_test_token
) -> None:
    """Fails when a decision about two of three differing definitions settles the name,
    or when deciding every pair does not."""
    from loom import Agent, LoomError

    ns = f"allow3-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="lead")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await _define(a, PLAIN_KEY, THIRTY)
        await _define(a, FINANCE_KEY, NINETY)
        both = (await _dispute(a))["by_key"]
        assert (await _allow_both(a, both[PLAIN_KEY], both[FINANCE_KEY]))["resolved"] is True
        assert (await _dispute(a))["state"] == "allowed"

        await _define(a, "definition/active-user-weekly", WEEK)
        three = await _dispute(a)
        assert len(three["claims"]) == 3 and three["state"] == "suspected"
        assert [e["current"] for e in three["exceptions"]] == [True]

        weekly = three["by_key"]["definition/active-user-weekly"]
        for other in (PLAIN_KEY, FINANCE_KEY):
            assert (await _allow_both(a, weekly, three["by_key"][other]))["resolved"] is True
        settled = await _dispute(a)
        assert settled["state"] == "allowed" and len(settled["exceptions"]) == 3

        # A definition of another name shares none with these: there is nothing to allow.
        await _define(a, "definition/churn", {"term": "Churn", "body": "Cancelled."})
        churn = await a.memory.get("definition/churn", agent_id="-")
        with pytest.raises(LoomError) as refused:
            await _allow_both(a, weekly, churn)
        assert refused.value.status == 422 and "share no name" in str(refused.value)
        # An id no live row has reads as an unknown memory.
        unknown = {**churn, "memory_id": str(uuid.uuid4())}
        assert (await _allow_both(a, weekly, unknown))["resolved"] is False


@pytest.mark.asyncio
async def test_a_pair_without_hashes_allows_nothing(control_plane_url, mint_test_token) -> None:
    """Fails when an allowed pair that holds no hash, as an allow of conflicted rows and
    a build without the columns write it, allows a definition dispute or is served as a
    decision about it. A decision recorded after it replaces it."""
    from loom import Agent

    from server.core.datetimes import naive_utc_now
    from server.memory.store import conflicts as conflicts_repo

    ns = f"allow0-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="lead")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await _define(a, PLAIN_KEY, THIRTY)
        await _define(a, FINANCE_KEY, NINETY)
        await conflicts_repo.allowlist_insert(
            [
                {
                    "org": ORG,
                    "namespace": ns,
                    "memory_key_a": FINANCE_KEY,
                    "memory_key_b": PLAIN_KEY,
                    "allowed_at": naive_utc_now(),
                    "allowed_by": "human:lead",
                    "reason": "resolve:allow::human:lead",
                    "tombstoned_at": None,
                }
            ]
        )
        # The pair is on the allowlist, and the dispute read counts it for nothing.
        (listed,) = await a.conflicts.allowlist_list()
        assert (listed["memory_key_a"], listed["memory_key_b"]) == (FINANCE_KEY, PLAIN_KEY)
        dispute = await _dispute(a)
        assert (dispute["state"], dispute["exceptions"]) == ("suspected", [])

        by_key = dispute["by_key"]
        assert (await _allow_both(a, by_key[PLAIN_KEY], by_key[FINANCE_KEY]))["resolved"] is True
        decided = await _dispute(a)
        assert (decided["state"], [e["current"] for e in decided["exceptions"]]) == (
            "allowed",
            [True],
        )
        assert len(await a.conflicts.allowlist_list()) == 1


async def _eight_allows(a: Any) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Eight concurrent allows of one pair, half naming the definitions in the other
    order, each answered resolved: the pair's two sides and the reasons sent."""
    await _define(a, PLAIN_KEY, THIRTY)
    await _define(a, FINANCE_KEY, NINETY)
    by_key = (await _dispute(a))["by_key"]
    plain, finance = by_key[PLAIN_KEY], by_key[FINANCE_KEY]
    reasons = [f"decision {i}" for i in range(8)]
    outs = await asyncio.gather(
        *(
            _allow_both(a, *((plain, finance) if i % 2 else (finance, plain)), reason=reason)
            for i, reason in enumerate(reasons)
        )
    )
    assert [o["resolved"] for o in outs] == [True] * 8
    return plain, finance, reasons


async def _one_exception(a: Any) -> None:
    """The pair holds one exception, and the dispute reads as allowed."""
    assert len(await a.conflicts.allowlist_list()) == 1
    dispute = await _dispute(a)
    assert (dispute["state"], [e["current"] for e in dispute["exceptions"]]) == (
        "allowed",
        [True],
    )


def _own_keys(row: Any, plain: dict[str, Any], finance: dict[str, Any]) -> None:
    assert (row["memory_key_a"], row["content_sha256_a"]) == (
        FINANCE_KEY,
        finance["content_sha256"],
    )
    assert (row["memory_key_b"], row["content_sha256_b"]) == (PLAIN_KEY, plain["content_sha256"])


@pytest.mark.asyncio
@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's rows; Postgres's below")
async def test_two_allows_of_one_pair_at_once_leave_one_exception(
    control_plane_url, mint_test_token
) -> None:
    """Fails when two rows are live for the pair after `_eight_allows`, or when a stored row
    holds a hash under the key of the other definition."""
    from loom import Agent

    from server.core.ch import get_client

    ns = f"allow8-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="lead")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        plain, finance, reasons = await _eight_allows(a)
        params = {"org": ORG, "ns": ns}
        where = "WHERE org = {org:String} AND namespace = {ns:String}"
        fields = "memory_key_a, memory_key_b, content_sha256_a, content_sha256_b, reason"
        ch = get_client()
        stored = await ch.query_all(
            f"SELECT {fields} FROM loom.conflict_allowlist {where}", params=params
        )
        # Every row a call wrote, merged or not, holds each hash under its own key.
        assert stored and {r["reason"] for r in stored} <= set(reasons)
        for row in stored:
            _own_keys(row, plain, finance)
        live = await ch.query_all(
            f"SELECT {fields} FROM loom.conflict_allowlist FINAL {where} AND tombstoned_at IS NULL",
            params=params,
        )
        assert len(live) == 1
        await _one_exception(a)


@pytest.mark.asyncio
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's allowlist rows")
async def test_under_postgres_two_allows_of_one_pair_at_once_leave_one_row(
    control_plane_url, mint_test_token
) -> None:
    """Fails when Postgres holds other than one row for the pair after `_eight_allows`
    (`server.memory.store.pg_conflict_allowlist` keeps one per pair), when that row holds
    a hash under the key of the other definition, or when its reason is none sent."""
    from loom import Agent

    ns = f"allow8-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="lead")
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        plain, finance, reasons = await _eight_allows(a)
        stored = in_postgres(
            lambda conn: conn.fetch(
                "SELECT memory_key_a, memory_key_b, content_sha256_a, content_sha256_b, reason "
                "FROM loom.conflict_allowlist WHERE org = $1 AND namespace = $2",
                ORG,
                ns,
            )
        )
        assert len(stored) == 1 and stored[0]["reason"] in reasons, stored
        _own_keys(stored[0], plain, finance)
        await _one_exception(a)
