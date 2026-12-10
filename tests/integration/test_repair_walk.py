"""The repair walks over loom.memory on a real ClickHouse: the embedding worker's orphan
scan and the entity extractor's backlog read reach every org's old memories one slice at
a time, and each slice statement reads fewer granules than the table holds."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.hashing import sha256_value  # noqa: E402
from server.memory import store as M  # noqa: E402
from server.memory.domain.repair_walk import KeySlice  # noqa: E402
from server.memory.workers import embedding, entity_extractor, repair_walk  # noqa: E402
from server.settings import settings  # noqa: E402
from server.workers import pass_context  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORGS = [unique_org("walk"), unique_org("walk"), unique_org("walk")]
FILLER = unique_org("walkfill")


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


async def _seed() -> None:
    """In each org one old semantic memory with no embedding row and no entities (an
    orphan and an unentitied key), among episodic rows that are neither; and one org of
    filler rows in another namespace, so the table holds more granules than a slice."""
    from server.core.ch import get_client

    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    version = M.next_version() - 3 * 3600 * 1_000_000_000  # older than the grace
    rows = []
    for org in ORGS:
        for i in range(6):
            memory_type = "semantic" if i == 3 else "episodic"
            value = f"{org} fact {i}"
            rows.append(
                M.build_first_version_row(
                    {
                        "org": org,
                        "namespace": "n",
                        "agent": "a",
                        "user_id": "-",
                        "session_id": "-",
                        "memory_key": f"k{i}",
                        "memory_type": memory_type,
                        "value": json.dumps(value),
                        "value_json": "{}",
                        "content_sha256": sha256_value(value),
                        "confidence": 1.0,
                        "actor": "process:itest",
                        "source_class": "asserted",
                        "version": version + i,
                    },
                    now=old,
                )
            )
    ch = get_client()
    await M.insert_memory_versions(rows, ch=ch)
    await ch.execute(
        """
        INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,
                                 memory_type, value, version, created_at)
        SELECT {org:String}, 'fill', 'a', '-', '-', leftPad(toString(number), 6, '0'),
               'episodic', 'x', 1, now() - INTERVAL 1 DAY
        FROM numbers(40000)
        """,
        {"org": FILLER},
    )


def _record_slices(monkeypatch: pytest.MonkeyPatch, module: Any, worker: str) -> list[KeySlice]:
    """A fresh walk for `module`'s worker, recording the slice of each step."""
    walk = repair_walk.Walk(worker)
    monkeypatch.setattr(module, "_walk", walk)
    slices: list[KeySlice] = []
    next_slice = walk.next_slice

    async def recorded(**kw: Any) -> Any:
        step = await next_slice(**kw)
        if step is not None:
            slices.append(step.key_slice)
        return step

    monkeypatch.setattr(walk, "next_slice", recorded)
    return slices


async def _passes(body: Any, limit: int = 200) -> None:
    """Supervised passes of `body` until it says the walk ended, each resuming from
    the cursor the last one left."""
    cursor = ""
    for _ in range(limit):
        ctx = pass_context.begin("itest", resume_cursor=cursor)
        try:
            ended = await body()
        finally:
            cursor = ctx.cursor or cursor
            pass_context.clear()
        if ended:
            return
    raise AssertionError("the walk did not end")


@pytest.mark.asyncio
async def test_one_walk_reaches_every_org_old_orphan_and_unentitied_key(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed()
    monkeypatch.setattr(settings, "repair_slice_rows", 4)
    monkeypatch.setattr(settings, "embedding_worker_orphan_recent_seconds", 0)
    model = embedding.get_embedder().model_name
    # The filler sits in another namespace: the walks read namespace `n` alone.
    cfg = embedding.EmbeddingWorkerConfig(namespace_filter="n")
    slices = _record_slices(monkeypatch, embedding, "embedding_worker")

    async def orphan_step() -> bool:
        before = len(slices)
        await embedding._queue_orphans(cfg, model, [])
        return len(slices) == before  # no slice: the walk ended

    await _passes(orphan_step)
    stubs = ch_client.query(
        "SELECT org, memory_key FROM loom.memory_embeddings FINAL "
        "WHERE org IN {orgs:Array(String)} AND embedding_dim = 0 AND tombstoned_at IS NULL",
        parameters={"orgs": ORGS},
    ).result_rows
    assert sorted(stubs) == sorted((org, "k3") for org in ORGS)
    # six rows an org: a slice of four rows, then one of the other two
    assert [s.org for s in slices] == [org for org in sorted(ORGS) for _ in range(2)]

    queued: list[tuple[str, str]] = []
    entity_slices = _record_slices(monkeypatch, entity_extractor, "entity_extractor")

    async def entity_step() -> bool:
        before = len(entity_slices)
        cfg = entity_extractor.EntityExtractorConfig(namespace_filter="n")
        await entity_extractor._fill_backlog(cfg, frozenset())
        queued.extend((k["org"], k["memory_key"]) for k in entity_extractor._backlog_keys)
        entity_extractor._backlog_keys.clear()  # the passes drain it
        return len(entity_slices) == before

    await _passes(entity_step)
    assert sorted(k for k in queued if k[0] in ORGS) == sorted((org, "k3") for org in ORGS)

    # Each slice statement reads fewer granules than the table holds.
    recorder = _Recorder()
    key_slice = KeySlice(ORGS[0], ("n", "a", "-", "-", "k1"), ("n", "a", "-", "-", "k4"))
    await M.slice_end(ORGS[0], key_slice.after, rows=4, ch=recorder)
    await M.find_orphans_in_slice(batch_size=10, key_slice=key_slice, ch=recorder)
    await M.find_unentitied_keys(
        batch_size=10, key_slice=key_slice, ch=recorder, exclude_orgs=frozenset()
    )
    assert len(recorder.calls) == 3
    for sql, params in recorder.calls:
        plan = ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params).result_rows
        granules = _primary_key_granules([str(r[0]) for r in plan])
        assert granules, plan
        assert all(selected < total for selected, total in granules), (granules, sql)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, dict(params or {})))
        return None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


def _primary_key_granules(lines: list[str]) -> list[tuple[int, int]]:
    """The `Granules: a/b` line under each `PrimaryKey` of a plan."""
    found = []
    for i, line in enumerate(lines):
        if line.strip(" │├└─") != "PrimaryKey":
            continue
        for later in lines[i + 1 : i + 20]:
            m = re.search(r"Granules: (\d+)/(\d+)", later)
            if m:
                found.append((int(m.group(1)), int(m.group(2))))
                break
    return found
