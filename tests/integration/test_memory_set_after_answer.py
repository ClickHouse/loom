"""memory.set of a new key under ClickHouse alone answers once its row is stored, with
`conflict_verdict` "pending", and the verdict lands on the row after the answer; with
`wait_for_verdict` it answers the verdict (`server/memory/app/set_after_answer.py`)."""

from __future__ import annotations

import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("set-after-answer")
FIRST = "Always use 2-space indentation"
CLOSE = "Always use 2-space indentation throughout the project"


@pytest.fixture(autouse=True)
def _clickhouse_alone() -> None:
    if pg.enabled():
        pytest.skip("under the Postgres authority every memory.set answers its verdict")


@asynccontextmanager
async def _agent(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    from loom import Agent

    ns = f"after-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as agent:
        # fake-ngram-1024 puts the two texts about 0.27 apart: a threshold of 0.60 judges
        # them close with any embedder the suite runs.
        await agent.namespaces.register(owner_email="itest@loom", conflict_threshold=0.60)
        yield agent


async def _searchable(agent: Any, key: str) -> None:
    async def found() -> bool:
        hits = await agent.memory.search("2-space indentation", memory_type="semantic", top_k=5)
        return any(h.memory_key == key for h in hits)

    await eventually(found, max_wait=30.0, description=f"{key!r} to be searchable")


@pytest.mark.asyncio
async def test_a_new_key_answers_pending_and_reads_back_at_once(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        written = await a.memory.set("style", FIRST, memory_type="semantic", tags=["team"])
        stored = await a.memory.get("style")
        await _searchable(a, "style")
    assert (written["conflict_verdict"], written["peers"], written["next"]) == ("pending", [], "")
    assert written["version"] > 0 and not written["noop"]
    shared = ("memory_id", "version", "content_sha256")
    assert {k: stored[k] for k in shared} == {k: written[k] for k in shared}
    read = [stored[f] for f in ("value", "memory_type", "status", "agent", "user_id", "session_id")]
    assert read == [FIRST, "semantic", "active", "t", "-", "-"]
    assert "team" in stored["tags"]


# What names one write and not the other: its row, its namespace and when it landed.
_OWN = {"memory_id", "namespace", "version", "version_text", "created_at", "updated_at", "valid_at"}


@pytest.mark.asyncio
async def test_a_new_key_stores_the_row_a_write_that_waits_stores(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Every field `memory.get` serves, provenance included, but what names the write."""
    async with (
        _agent(control_plane_url, mint_test_token) as a,
        _agent(control_plane_url, mint_test_token) as b,
    ):
        await a.memory.set("style", FIRST, memory_type="semantic", tags=["team"])
        await b.memory.set(
            "style", FIRST, memory_type="semantic", tags=["team"], wait_for_verdict=True
        )
        await _searchable(a, "style")
        stored, waited = await a.memory.get("style"), await b.memory.get("style")
    assert (stored["actor"], stored["source_class"]) == (waited["actor"], "asserted")
    assert stored["actor"]
    assert {k: v for k, v in stored.items() if k not in _OWN} == {
        k: v for k, v in waited.items() if k not in _OWN
    }


@pytest.mark.asyncio
async def test_a_close_write_answered_pending_is_flagged_after_the_answer(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        first = await a.memory.set("style", FIRST, memory_type="semantic")
        await _searchable(a, "style")
        second = await a.memory.set("style_v2", CLOSE, memory_type="semantic")

        async def flagged() -> list[dict[str, Any]]:
            rows = (await a.conflicts.list())["rows"]
            return rows if len(rows) == 2 else []

        rows = await eventually(flagged, max_wait=30.0, description="both rows conflicted")
        stored = await a.memory.get("style_v2")
    assert (first["conflict_verdict"], second["conflict_verdict"]) == ("pending", "pending")
    peers = {r["memory_key"]: set(r["conflict_with"]) for r in rows}
    assert peers == {"style": {second["memory_id"]}, "style_v2": {first["memory_id"]}}
    assert (stored["memory_id"], stored["status"]) == (second["memory_id"], "conflicted")


@pytest.mark.asyncio
async def test_a_duplicate_found_after_the_answer_points_at_the_row_it_repeats(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        first = await a.memory.set("style", FIRST, memory_type="semantic")
        await _searchable(a, "style")
        again = await a.memory.set("style_again", FIRST, memory_type="semantic")

        async def marked() -> dict[str, Any] | None:
            row = await a.memory.get("style_again")
            return row if row["status"] == "duplicate" else None

        stored = await eventually(marked, max_wait=30.0, description="the repeat marked")
    assert again["conflict_verdict"] == "pending"
    assert (stored["memory_id"], stored["duplicate_of"]) == (again["memory_id"], first["memory_id"])


@pytest.mark.asyncio
async def test_wait_for_verdict_answers_the_verdict(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        first = await a.memory.set("style", FIRST, memory_type="semantic")
        await _searchable(a, "style")
        second = await a.memory.set(
            "style_v2", CLOSE, memory_type="semantic", wait_for_verdict=True
        )
        stored = await a.memory.get("style_v2")
    assert (second["conflict_verdict"], second["status"]) == ("conflict", "conflicted")
    assert [p["memory_id"] for p in second["peers"]] == [first["memory_id"]]
    assert (stored["memory_id"], stored["status"]) == (second["memory_id"], "conflicted")


@pytest.mark.asyncio
async def test_a_new_key_close_to_a_pinned_row_is_flagged_and_the_pin_kept(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The write that waits is refused 409; one answered `pending` is stored, and its check
    flags it conflicted with the pinned row, which stays as it is."""
    async with _agent(control_plane_url, mint_test_token) as a:
        rule = await a.memory.pin("style", FIRST, memory_type="semantic")
        await _searchable(a, "style")
        close = await a.memory.set("style_v2", CLOSE, memory_type="semantic")

        async def flagged() -> list[dict[str, Any]]:
            rows = (await a.conflicts.list())["rows"]
            return [r for r in rows if r["memory_key"] == "style_v2"]

        [listed] = await eventually(flagged, max_wait=30.0, description="the write flagged")
        stored, pinned = await a.memory.get("style_v2"), await a.memory.get("style")
    assert close["conflict_verdict"] == "pending"
    assert listed["conflict_with"] == [rule["memory_id"]]
    assert (stored["memory_id"], stored["status"]) == (close["memory_id"], "conflicted")
    kept = ("memory_id", "version", "status", "pinned", "content_sha256")
    assert {k: pinned[k] for k in kept} == {
        "memory_id": rule["memory_id"],
        "version": rule["version"],
        "status": "active",
        "pinned": True,
        "content_sha256": rule["content_sha256"],
    }


@pytest.mark.asyncio
async def test_history_names_no_pinned_row_its_reader_cannot_read(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Another user's pinned row flags a user's new key; that user's own history of the key
    does not name it, the namespace's does."""
    from loom import Agent

    async with _agent(control_plane_url, mint_test_token) as a:
        rule = await a.memory.pin("style", FIRST, memory_type="semantic", user_id="bob")
        await _searchable(a, "style")
        tok = mint_test_token(
            org=ORG,
            namespaces=[a.namespace],
            read_scope="own_user",
            read_user_id="alice",
            subject=f"sa:alice-{uuid.uuid4().hex[:6]}",
        )
        async with Agent(
            org=ORG, namespace=a.namespace, agent="t", base_url=control_plane_url, api_key=tok
        ) as alice:
            close = await alice.memory.set(
                "style_v2", CLOSE, memory_type="semantic", user_id="alice"
            )

            async def flagged() -> list[dict[str, Any]]:
                # A history read while the marked version lands answers none (`pending`).
                rows = await a.memory.history("style_v2", user_id="alice")
                return rows if rows and rows[0]["status"] == "conflicted" else []

            [marked, _] = await eventually(flagged, max_wait=30.0, description="the write flagged")
            [own, _] = await alice.memory.history("style_v2", user_id="alice")
    assert close["conflict_verdict"] == "pending"
    assert marked["conflict_with"] == [rule["memory_id"]]
    assert (own["version"], own["status"], own["conflict_with"]) == (
        marked["version"],
        "conflicted",
        [],
    )
