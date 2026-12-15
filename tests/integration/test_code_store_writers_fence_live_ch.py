"""The writers outside the ingest pass take a store member's entry lease (real ClickHouse).

A pin, an unpin, a withdrawal and a move hold the member's entry lease while they copy and
drop its rows, and an ingest pass holds it for its run. Three more writers put chunk rows,
vectors or compiler-tier rows into a member without it: `scip_apply` (a staged upload),
`code_embed_recovery` (the vectors of stub rows) and `loom code backfill`. Each takes
the lease and leaves its write to the next run while a pass or a toggle holds it. The
fixture is the pin fence's: a store with a pinned source and an unpinned `moves`; the toggle
is a real `store_pin.pin` held between its copy and its switch, or the lease itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration import test_code_store_pin_fence_live_ch as pin_fence
from tests.integration.test_code_store_pin_fence_live_ch import Fence

pytestmark = pytest.mark.asyncio

fence = pin_fence.fence  # the pin fence's store, its two members and its real git history


@contextlib.asynccontextmanager
async def _a_pin_in_flight(f: Fence, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """`moves` is being pinned: its copy is done, its switch not, its entry lease held."""
    from server.code.app.index.store_control.keeper import pin as store_pin

    reached, go = asyncio.Event(), asyncio.Event()
    real_switch = store_pin._switch

    async def held_switch(*a: Any, **kw: Any) -> int:
        reached.set()
        await go.wait()
        return await real_switch(*a, **kw)

    monkeypatch.setattr(store_pin, "_switch", held_switch)
    pinning = asyncio.create_task(store_pin.pin(f.org, f.moves.namespace, repo=f.repo))
    await asyncio.wait_for(reached.wait(), 60)
    try:
        yield
    finally:
        go.set()
        assert await asyncio.wait_for(pinning, 120) == "pinned"


async def _stage_upload(f: Fence, ns: str) -> str:
    """A complete SCIP upload for `ns`, pending."""
    import uuid

    from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol

    delta = ScipDelta(
        commit="c" * 40,
        files=[
            ScipFile(
                path="src/changed.py",
                symbols=[ScipSymbol(qualified_name="changed.changed", name="changed")],
            )
        ],
    )
    payload = delta.model_dump_json()
    batch = str(uuid.uuid4())
    await f.repo.insert_scip_part(
        f.org, ns, batch, 0, payload, hashlib.sha256(payload.encode()).hexdigest()
    )
    await f.repo.upsert_scip_batch(
        f.org,
        ns,
        batch,
        commit_sha="c" * 40,
        total_parts=1,
        status="pending",
        producer="scip-python",
    )
    return batch


async def _status(f: Fence, ns: str, batch: str) -> str:
    row = await f.repo.get_scip_batch(f.org, ns, batch)
    return str(row["status"]) if row else ""


async def test_a_staged_upload_waits_for_a_pin_in_flight_and_applies_after(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.workers import scip_apply

    f = fence
    ns = f.moves.namespace
    batch = await _stage_upload(f, ns)
    async with _a_pin_in_flight(f, monkeypatch):
        result = await scip_apply.run_pass()
        assert await _status(f, ns, batch) == "pending", "applied under a pin in flight"
        assert result.batches_held >= 1
    for _ in range(3):
        await scip_apply.run_pass()
        if await _status(f, ns, batch) == "applied":
            break
    assert await _status(f, ns, batch) == "applied"


async def _stub_rows(f: Fence, ns: str) -> int:
    row = await f.ch.query_one(
        "SELECT count() AS n FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL AND embedding_dim = 0",
        {"o": f.org, "n": ns},
    )
    return int(row["n"]) if row else 0


async def test_the_vectors_of_a_member_wait_for_a_toggle_holding_its_entry(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import entry_lock
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.store_control.keeper import pin as store_pin
    from server.code.workers import embed_recovery
    from server.embedding.embedder import get_embedder
    from server.embedding.fake import FakeNGramEmbedder

    f = fence
    ns = f.moves.namespace
    assert await store_pin.pin(f.org, ns, repo=f.repo) == "pinned"

    class Down(FakeNGramEmbedder):
        async def embed(self, text: str) -> list[float]:
            raise RuntimeError("provider down")

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("provider down")

    healthy = get_embedder()
    await ingest_file(
        f.repo,
        f.org,
        ns,
        path="src/stub.py",
        source=b"def stubbed():\n    return 'stubnugget'\n",
        commit_sha="d" * 40,
        embedding_model=healthy.model_name,
        embedder=Down(dim=healthy.dim if hasattr(healthy, "dim") else 1024),
    )
    assert await _stub_rows(f, ns) > 0, "the file left no stub row"
    monkeypatch.setattr(embed_recovery, "_full_scan_at", 0.0)
    lease = await entry_lock.take_lease(f.org, ns, wait_s=0.0)  # what a toggle holds
    async with lease.renewed():
        result = await embed_recovery.run_pass()
        assert await _stub_rows(f, ns) > 0, "embedded under a toggle's lease"
        assert result.held >= 1
    for _ in range(3):
        await embed_recovery.run_pass()
        if not await _stub_rows(f, ns):
            break
    assert await _stub_rows(f, ns) == 0


async def test_a_backfill_is_refused_while_a_pin_is_in_flight_and_runs_after(
    fence: Fence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli import code_backfill

    f = fence
    ns = f.moves.namespace
    async with _a_pin_in_flight(f, monkeypatch):
        async with contextlib.AsyncExitStack() as stack:
            assert await code_backfill._hold_member(stack, f.org, ns) is False
    async with contextlib.AsyncExitStack() as stack:
        assert await code_backfill._hold_member(stack, f.org, ns) is True

        # the lease is ours for the run: a run of another process (a fresh context) is refused
        async def another() -> bool:
            async with contextlib.AsyncExitStack() as other:
                return await code_backfill._hold_member(other, f.org, ns)

        task = asyncio.create_task(another(), context=contextvars.Context())
        assert await task is False
