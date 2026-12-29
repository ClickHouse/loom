"""memory.set of a new key, or under ClickHouse alone of a key's next value, answers once
its row is stored, under Postgres once it is committed, with `conflict_verdict` "pending",
and the verdict lands on the row after the answer; with `wait_for_verdict` it answers the
verdict (`server/memory/app/set_after_answer.py`)."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import Context
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from tests.integration import _catalog  # noqa: E402
from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("set-after-answer")
FIRST = "Always use 2-space indentation"
CLOSE = "Always use 2-space indentation throughout the project"
NEXT = "Always use 4-space indentation"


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
        await agent.namespaces.register(owner_email="test-suite", conflict_threshold=0.60)
        yield agent


async def _searchable(agent: Any, key: str) -> None:
    async def found() -> bool:
        hits = await agent.memory.search(
            "2-space indentation", memory_type="semantic", top_k=5, auto_touch=False
        )
        return any(h.memory_key == key for h in hits)

    await eventually(found, max_wait=30.0, description=f"{key!r} to be searchable")


@pytest.mark.asyncio
async def test_a_new_key_answers_pending_and_reads_back_at_once(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        written = await a.memory.set(
            "style", FIRST, memory_type="semantic", labels=[], tags=["team"]
        )
        stored = await a.memory.get("style")
        await _searchable(a, "style")
    assert (written["conflict_verdict"], written["peers"], written["next"]) == ("pending", [], "")
    assert written["version"] > 0 and not written["noop"]
    shared = ("memory_id", "version", "content_sha256")
    assert {k: stored[k] for k in shared} == {k: written[k] for k in shared}
    read = [stored[f] for f in ("value", "memory_type", "status", "agent", "user_id", "session_id")]
    assert read == [FIRST, "semantic", "active", "t", "-", "-"]
    assert "team" in stored["tags"]


@pytest.mark.skipif(pg.enabled(), reason="under Postgres a key's next value waits for its verdict")
@pytest.mark.asyncio
async def test_no_search_serves_the_value_a_keys_next_value_replaced(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """From the answer on no search serves the value the write replaced, and once the step
    stores the new value's document a search serves it."""
    async with _agent(control_plane_url, mint_test_token) as a:

        async def served() -> list[str]:
            hits = await a.memory.search("space indentation", memory_type="semantic", top_k=5)
            return [h.content_excerpt for h in hits if h.memory_key == "style"]

        await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        written = await a.memory.set("style", NEXT, memory_type="semantic", labels=[])
        at_once = await served()

        async def new_value_found() -> bool:
            return any("4-space" in excerpt for excerpt in await served())

        await eventually(new_value_found, max_wait=30.0, description="the new value searchable")
        after = await served()
        stored = await a.memory.get("style")
    assert written["conflict_verdict"] == "pending"
    assert not any("2-space" in excerpt for excerpt in at_once + after)
    assert (stored["value"], stored["version"]) == (NEXT, written["version"])


@pytest.mark.skipif(
    not pg.enabled(), reason="under ClickHouse alone a key's next value answers first"
)
@pytest.mark.asyncio
async def test_under_postgres_a_keys_next_value_answers_its_verdict(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A revision under the Postgres authority waits for its verdict, and a search serves
    the new value, and not the one it replaced, when it answers."""
    async with _agent(control_plane_url, mint_test_token) as a:
        await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        written = await a.memory.set("style", NEXT, memory_type="semantic", labels=[])
        hits = await a.memory.search("space indentation", memory_type="semantic", top_k=5)
        stored = await a.memory.get("style")
    served = [h.content_excerpt for h in hits if h.memory_key == "style"]
    assert written["conflict_verdict"] == "clear"
    assert len(served) == 1 and NEXT in served[0]
    assert (stored["value"], stored["version"]) == (NEXT, written["version"])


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
        await a.memory.set("style", FIRST, memory_type="semantic", labels=[], tags=["team"])
        await b.memory.set(
            "style", FIRST, memory_type="semantic", labels=[], tags=["team"], wait_for_verdict=True
        )
        await _searchable(a, "style")

        # Compare every field after both reads have checked for upstream changes.
        async def complete_reads() -> tuple[dict[str, Any], dict[str, Any]] | None:
            stored, waited = await a.memory.get("style"), await b.memory.get("style")
            assert stored and waited
            if stored.get("degraded") or waited.get("degraded"):
                return None
            return stored, waited

        reads = await eventually(
            complete_reads, description="both reads to finish without warnings"
        )
        assert reads is not None
        stored, waited = reads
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
        first = await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        second = await a.memory.set("style_v2", CLOSE, memory_type="semantic", labels=[])

        async def flagged() -> list[dict[str, Any]]:
            rows = (await a.conflicts.list())["rows"]
            return rows if len(rows) == 2 else []

        rows = await eventually(flagged, max_wait=30.0, description="both rows conflicted")
        stored = await a.memory.get("style_v2")
    assert (first["conflict_verdict"], second["conflict_verdict"]) == ("pending", "pending")
    peers = {r["memory_key"]: set(r["conflict_with"]) for r in rows}
    assert peers == {"style": {second["memory_id"]}, "style_v2": {first["memory_id"]}}
    assert (stored["memory_id"], stored["status"]) == (second["memory_id"], "conflicted")


def _audit_rows(ch_client: Any, namespace: str, event_type: str) -> list[tuple[Any, ...]]:
    return ch_client.query(
        "SELECT org, namespace, actor, subject FROM loom.audit_log"
        " WHERE org = {org:String} AND namespace = {ns:String} AND event_type = {e:String}",
        parameters={"org": ORG, "ns": namespace, "e": event_type},
    ).result_rows


@pytest.mark.asyncio
async def test_a_duplicate_found_after_the_answer_points_at_the_row_it_repeats(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The verdict lands on the row after the answer, and its hash-only audit row records it
    under the receipt's actor."""
    async with _agent(control_plane_url, mint_test_token) as a:
        first = await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        again = await a.memory.set("style_again", FIRST, memory_type="semantic", labels=[])

        async def marked() -> dict[str, Any] | None:
            row = await a.memory.get("style_again")
            return row if row["status"] == "duplicate" else None

        async def audited() -> list[tuple[Any, ...]]:
            return _audit_rows(ch_client, a.namespace, "memory.set.verdict")

        stored = await eventually(marked, max_wait=30.0, description="the repeat marked")
        [(org, namespace, actor, subject)] = await eventually(
            audited, max_wait=30.0, description="the verdict's audit row"
        )
        receipts = _audit_rows(ch_client, a.namespace, "memory.set")
    assert again["conflict_verdict"] == "pending"
    assert (stored["memory_id"], stored["duplicate_of"]) == (again["memory_id"], first["memory_id"])
    assert (org, namespace) == (ORG, a.namespace)
    assert {r[2] for r in receipts} == {actor}
    assert json.loads(subject) == {
        "memory_id": again["memory_id"],
        "memory_key": "style_again",
        "content_sha256": again["content_sha256"],
        "verdict": "merge",  # a restatement under no run (`merge_or_run_duplicate`)
        "status": "duplicate",
        "peers": [first["memory_id"]],
    }


@pytest.mark.asyncio
async def test_wait_for_verdict_answers_the_verdict(
    control_plane_url: str, mint_test_token: Any
) -> None:
    async with _agent(control_plane_url, mint_test_token) as a:
        first = await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        second = await a.memory.set(
            "style_v2", CLOSE, memory_type="semantic", labels=[], wait_for_verdict=True
        )
        stored = await a.memory.get("style_v2")
    assert (second["conflict_verdict"], second["status"]) == ("conflict", "conflicted")
    assert [p["memory_id"] for p in second["peers"]] == [first["memory_id"]]
    assert (stored["memory_id"], stored["status"]) == (second["memory_id"], "conflicted")


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["own_tool", "loom_op"])
async def test_a_save_over_mcp_answers_the_verdict(
    control_plane_url: str, mint_test_token: Any, routed: bool
) -> None:
    async with (
        _agent(control_plane_url, mint_test_token) as a,
        httpx.AsyncClient(base_url=control_plane_url) as client,
    ):
        first = await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        token = mint_test_token(org=ORG, namespaces=[a.namespace], roles=["writer"])

        async def save(key: str, **more: Any) -> dict[str, Any]:
            body = {"namespace": a.namespace, "agent": "t", "memory_key": key, "value": CLOSE}
            tool, arguments = (
                "loom_memory_set",
                {**body, "memory_type": "semantic", "labels": [], **more},
            )
            if routed:
                tool, arguments = "loom_op", {"op": "memory.set", "arguments": arguments}
            return dict(await _catalog.mcp(client, token, tool, arguments, "?toolset=core"))

        waited = await save("style_v2")
        declined = await save("style_v3", wait_for_verdict=False)
    assert (waited["conflict_verdict"], waited["status"]) == ("conflict", "conflicted")
    assert [p["memory_id"] for p in waited["peers"]] == [first["memory_id"]]
    assert declined["conflict_verdict"] == "pending"


@pytest.mark.asyncio
async def test_a_value_replaced_after_the_answer_can_be_restored(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The answer cannot name the restore, since nothing is retired yet; the record the
    restore reads is written when the verdict lands."""
    async with _agent(control_plane_url, mint_test_token) as a:
        await a.namespaces.register(owner_email="test-suite", default_conflict_policy="newest_wins")
        old = await a.memory.set(
            "deploy_day", "The deploy day is Tuesday", memory_type="semantic", labels=[]
        )

        async def found() -> bool:
            hits = await a.memory.search("deploy day", memory_type="semantic", top_k=5)
            return any(h.memory_key == "deploy_day" for h in hits)

        await eventually(found, max_wait=30.0, description="the first value to be searchable")
        new = await a.memory.set(
            "release_day", "The deploy day is Thursday", memory_type="semantic", labels=[]
        )

        async def retired() -> bool:
            return bool((await a.memory.get("deploy_day"))["status"] == "superseded")

        await eventually(retired, max_wait=30.0, description="the first value replaced")
        back = await a.memory.restore("deploy_day", if_superseded_by=new["memory_id"])
        stored = await a.memory.get("deploy_day")
    assert (new["conflict_verdict"], new["next"]) == ("pending", "")
    assert back["restored"] is True
    assert (stored["memory_id"], stored["status"]) == (old["memory_id"], "active")


@pytest.mark.asyncio
async def test_a_memory_past_its_end_is_no_peer_of_the_late_check(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The second save repeats a fact that ended, and the third repeats the second."""
    async with _agent(control_plane_url, mint_test_token) as a:
        over = datetime(2020, 1, 1, tzinfo=UTC)
        await a.memory.set(
            "style_2020",
            FIRST,
            memory_type="semantic",
            labels=[],
            valid_to=over,
            wait_for_verdict=True,
        )
        second = await a.memory.set("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        third = await a.memory.set("style_again", FIRST, memory_type="semantic", labels=[])

        async def marked() -> dict[str, Any] | None:
            row = await a.memory.get("style_again")
            return row if row["status"] == "duplicate" else None

        stored = await eventually(marked, max_wait=30.0, description="the repeat marked")
        kept = await a.memory.get("style")
    assert (second["conflict_verdict"], third["conflict_verdict"]) == ("pending", "pending")
    assert stored["duplicate_of"] == second["memory_id"]
    assert (kept["memory_id"], kept["status"]) == (second["memory_id"], "active")


@pytest.mark.asyncio
async def test_a_new_key_close_to_a_pinned_row_is_flagged_and_the_pin_kept(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The write that waits is refused 409; one answered `pending` is stored, and its check
    flags it conflicted with the pinned row, which stays as it is."""
    async with _agent(control_plane_url, mint_test_token) as a:
        rule = await a.memory.pin("style", FIRST, memory_type="semantic", labels=[])
        await _searchable(a, "style")
        close = await a.memory.set("style_v2", CLOSE, memory_type="semantic", labels=[])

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
        rule = await a.memory.pin("style", FIRST, memory_type="semantic", labels=[], user_id="bob")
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
                "style_v2", CLOSE, memory_type="semantic", labels=[], user_id="alice"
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("verify", FIRST),
        # The JSON column drops the null member, so an attestation stores another hash.
        ("verify", {"limit": 5, "owner": None}),
        pytest.param(
            "withdraw",
            FIRST,
            # A withdrawal waits for the send, which holds the key's head over its insert.
            marks=pytest.mark.skipif(
                pg.enabled(), reason="under Postgres a withdrawal waits for the send's head lock"
            ),
        ),
    ],
    ids=["verify", "verify_served_in_another_form", "withdraw"],
)
async def test_an_op_that_found_no_document_reaches_the_one_stored_after_it(
    monkeypatch: pytest.MonkeyPatch, op: str, value: Any
) -> None:
    """The op has no document to mirror its change onto: an attestation between the step's
    read of the row and its insert, or a withdrawal between the insert's own read of the row
    and its rows. The document stored is flagged reviewed, or none is live. memory.delete
    waits for an insert in flight, so it never lands there."""
    from server.memory.api.models_crud import (
        MemoryDeleteVersionInput,
        MemorySetInput,
        MemoryVerifyInput,
    )
    from server.memory.app import after_write, conflicts
    from server.memory.app.handlers import handle_memory_delete_version
    from server.memory.app.verify import handle_memory_verify
    from server.memory.app.write import handle_memory_set
    from server.memory.store.embeddings import live_embedding_rows_for_key
    from tests.integration import _in_process

    async with _in_process.stores() as ch:
        ns = f"after-{uuid.uuid4().hex[:6]}"
        key = {"org": ORG, "namespace": ns, "agent": "t", "memory_key": "style"}
        same_key_mark, insert = conflicts.same_key_mark, ch.insert
        ran: list[Any] = []

        async def verified_first(*args: Any, **kwargs: Any) -> Any:
            ran.append(await handle_memory_verify(MemoryVerifyInput(**key, actor="process:ci")))
            return await same_key_mark(*args, **kwargs)

        async def withdrawn_first(table: str, *args: Any, **kwargs: Any) -> Any:
            if table == "loom.memory_embeddings" and not ran:
                ran.append(None)  # the withdrawal's own inserts pass
                withdrawal = handle_memory_delete_version(
                    MemoryDeleteVersionInput(**key, version=out.version, withdraw_version=True)
                )
                # Another request's: it takes fences of its own beside the insert's.
                ran[0] = await asyncio.create_task(withdrawal, context=Context())
            return await insert(table, *args, **kwargs)

        if op == "verify":
            monkeypatch.setattr(conflicts, "same_key_mark", verified_first)
        else:
            monkeypatch.setattr(ch, "insert", withdrawn_first)
        out = await handle_memory_set(MemorySetInput(**key, value=value))
        assert out.conflict_verdict == "pending"
        await after_write.drain(timeout_s=30)
        [answer] = ran
        assert answer.changed if op == "verify" else answer.tombstoned
        documents = await live_embedding_rows_for_key(ch, **key, user_id="-", session_id="-")
        assert [d["verified"] for d in documents] == ([1] if op == "verify" else [])
