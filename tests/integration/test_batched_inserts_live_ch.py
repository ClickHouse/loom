"""A batched insert (server/core/ch_writes.py, `batched_insert_settings`) is read back
as soon as it returns, concurrent ones share a part, and a batch sent twice with one
deduplication token lands once. An insert's attempts share the token it drew, so an insert
lands once however often it is sent. Two inserts of equal content both land, and so does
each part of a batch the client sends apart, by org or as carried and fresh rows. Runs on
a private table with the deduplication window Loom's tables carry. On the coded
conversation_embeddings table, a vector of another width in a shared flush fails only its
own insert."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, cast

import pytest
from clickhouse_connect.driver.asyncclient import AsyncClient
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import rmt_carry
from server.core.ch import CHClient, set_query_tag
from server.core.ch_errors import VIOLATED_CONSTRAINT_CODE, WIDTH_MISMATCH_CODE, error_code
from server.core.ch_names import qualify
from server.core.ch_writes import batched_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.vectors import codes_state
from server.knowledge.store import conversations
from server.settings import settings
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "chDB runs no asynchronous insert queue: each batched insert lands as its own part"
    ),
]


@pytest.fixture
def one_flush_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow concurrent inserts to share a busy window."""
    monkeypatch.setattr(settings, "ch_batched_inserts", True)
    monkeypatch.setattr(settings, "ch_batched_insert_wait_min_ms", 1000)
    monkeypatch.setattr(settings, "ch_batched_insert_wait_max_ms", 1000)


@pytest.mark.asyncio
@pytest.mark.usefixtures("one_flush_window")
async def test_batched_inserts_are_read_back_share_parts_and_land_once_per_token() -> None:
    table = f"loom.batched_insert_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (k String, v String) ENGINE = MergeTree ORDER BY k "
            "SETTINGS non_replicated_deduplication_window = 1000"
        )
        # No merge may fold the parts the shared-parts check counts.
        await c.execute(f"SYSTEM STOP MERGES {table}")

        # Read back at once: the insert returned after its part was written.
        await c.insert(table, [{"k": "one", "v": "a"}], settings=batched_insert_settings())
        got_one = await c.query_all(f"SELECT k, v FROM {table} WHERE k = 'one'")
        assert got_one == [{"k": "one", "v": "a"}]

        # Concurrent inserts share parts: fewer parts than inserts.
        await asyncio.gather(
            *(
                c.insert(table, [{"k": f"c{i}", "v": "b"}], settings=batched_insert_settings())
                for i in range(40)
            )
        )
        count = await c.query_one(f"SELECT count() AS n FROM {table} WHERE startsWith(k, 'c')")
        assert count is not None and count["n"] == 40
        parts = await c.query_one(
            f"SELECT uniqExact(_part) AS n FROM {table} WHERE startsWith(k, 'c')"
        )
        assert parts is not None and 1 <= parts["n"] < 40

        # A batch sent twice with one token (a retry) lands once, in sequence and at once.
        retry_settings = {
            **batched_insert_settings(),
            "insert_deduplication_token": uuid.uuid4().hex,
        }
        await c.insert(table, [{"k": "retry", "v": "x"}], settings=dict(retry_settings))
        await c.insert(table, [{"k": "retry", "v": "x"}], settings=dict(retry_settings))
        race_settings = {
            **batched_insert_settings(),
            "insert_deduplication_token": uuid.uuid4().hex,
        }
        await asyncio.gather(
            *(
                c.insert(table, [{"k": "race", "v": "y"}], settings=dict(race_settings))
                for _ in range(2)
            )
        )
        got = await c.query_all(
            f"SELECT k, count() AS n FROM {table} WHERE k IN ('retry', 'race') GROUP BY k"
        )
        assert {r["k"]: r["n"] for r in got} == {"retry": 1, "race": 1}
    finally:
        await c.execute(f"DROP TABLE IF EXISTS {table}")
        await c.disconnect()


@pytest.mark.asyncio
@pytest.mark.usefixtures("one_flush_window")
async def test_a_batched_insert_sent_under_a_lease_lands_once_per_token() -> None:
    """A batch given the batched settings inside a lease is sent synchronously through
    `input()`. Sent twice with one token it lands once where `insert_deduplicate` and
    `async_insert_deduplicate` decide (`deduplicate_insert` at
    `backward_compatible_choice`, the value of a profile that sets it or of a
    `compatibility` level that predates the default of `enable`): the token then needs
    the synchronous switch, and with only the asynchronous one the table holds two rows."""
    table = f"loom.leased_insert_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (k String, v String) ENGINE = MergeTree ORDER BY k "
            "SETTINGS non_replicated_deduplication_window = 1000"
        )
        retry_settings = {
            **batched_insert_settings(),
            "insert_deduplication_token": uuid.uuid4().hex,
            "deduplicate_insert": "backward_compatible_choice",
        }
        assert retry_settings["async_insert"] == 1
        with rmt_carry.under_lease(time.monotonic() + 60):
            await c.insert(table, [{"k": "retry", "v": "x"}], settings=dict(retry_settings))
            await c.insert(table, [{"k": "retry", "v": "x"}], settings=dict(retry_settings))
        got = await c.query_one(f"SELECT count() AS n FROM {table}")
        assert got is not None and got["n"] == 1

        # Every send was the guarded synchronous statement, not a queued insert.
        await c.execute("SYSTEM FLUSH LOGS query_log")
        sent = await c.query_all(
            "SELECT has(tables, '_table_function.input') AS guarded, "
            "Settings['async_insert'] AS queued FROM system.query_log "
            "WHERE type = 'QueryFinish' AND query_kind = 'Insert' "
            "AND has(tables, {table:String})",
            {"table": qualify(table)},
        )
        assert len(sent) >= 2
        assert all(s["guarded"] and s["queued"] == "0" for s in sent)
    finally:
        await c.execute(f"DROP TABLE IF EXISTS {table}")
        await c.disconnect()


@pytest.mark.asyncio
async def test_an_inserts_token_lands_each_attempt_once_and_each_insert_and_part_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An insert's token is drawn for it and reads none of its values. The attempt sent
    again after a lost answer carries it, so it lands nothing, and two inserts of equal
    content both land. The two parts of one batch the client sends apart, of equal row
    counts, both land, with a caller's token and without, and the batch sent again under
    its token adds nothing."""
    table = f"loom.insert_tokens_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()

    async def count() -> int:
        found = await c.query_one(f"SELECT count() AS n FROM {table}")
        assert found is not None
        return int(found["n"])

    try:
        await c.execute(
            f"CREATE TABLE {table} (org String, k String) ENGINE = MergeTree ORDER BY k "
            "SETTINGS non_replicated_deduplication_window = 1000"
        )
        rows = [{"org": "a", "k": "x"}, {"org": "b", "k": "x"}]
        send = AsyncClient.insert
        lost: list[str] = []

        async def loses_the_first_answer(self: AsyncClient, *args: Any, **kwargs: Any) -> Any:
            answer = await send(self, *args, **kwargs)
            token = kwargs["settings"]["insert_deduplication_token"]
            if token not in lost:
                lost.append(token)
                raise ConnectionResetError("the answer is lost")
            return answer

        with monkeypatch.context() as m:
            m.setattr(AsyncClient, "insert", loses_the_first_answer)
            await c.insert(table, [dict(r) for r in rows])
            await c.insert(table, [dict(r) for r in rows])
        assert len(lost) == 2 and await count() == 4

        # A move's constraint refuses the whole batch, so each org's row goes as an insert
        # of its own.
        whole = CHClient._insert_batch

        async def refused_whole(self: CHClient, t: str, batch: Any, *args: Any) -> None:
            if len(batch) > 1:
                raise DatabaseError(f"Code: {VIOLATED_CONSTRAINT_CODE}. Constraint `loom_in_a`")
            await whole(self, t, batch, *args)

        token = {"insert_deduplication_token": uuid.uuid4().hex}
        with monkeypatch.context() as m:
            m.setattr(CHClient, "_insert_batch", refused_whole)
            await c.insert(table, [dict(r) for r in rows])
            await c.insert(table, [dict(r) for r in rows], settings=dict(token))
            await c.insert(table, [dict(r) for r in rows], settings=dict(token))
        assert await count() == 8
    finally:
        await c.execute(f"DROP TABLE IF EXISTS {table}")
        await c.disconnect()


@pytest.mark.asyncio
async def test_both_parts_of_a_carried_batch_land_under_their_callers_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A carried table holds a column this build does not write, so a batch splits into the
    rows that carry it from a stored version and the fresh keys' rows. Under one caller's
    token both parts land."""
    from server.core import ch as ch_mod

    monkeypatch.setattr(rmt_carry, "_POLL_S", 3600.0)
    monkeypatch.setattr(rmt_carry, "_ADMIT_S", 3600.0)
    table = f"loom.carried_parts_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (org String, k String, v String, retired String, "
            "version UInt64) ENGINE = ReplacingMergeTree(version) ORDER BY (org, k) "
            "SETTINGS non_replicated_deduplication_window = 1000"
        )
        rmt_carry.register(table, key=("org", "k"), columns=("org", "k", "v", "version"))
        await c.execute(f"INSERT INTO {table} VALUES ('o', 'a', 'first', 'kept', 1)")
        rows = [
            {"org": "o", "k": "a", "v": "second", "version": 2},
            {"org": "o", "k": "b", "v": "second", "version": 2},
        ]
        token = {"insert_deduplication_token": uuid.uuid4().hex}
        await c.insert(table, [dict(r) for r in rows], settings=dict(token))
        got = await c.query_all(f"SELECT k, v, retired, version FROM {table} ORDER BY k, version")
        assert got == [
            {"k": "a", "v": "first", "retired": "kept", "version": 1},
            {"k": "a", "v": "second", "retired": "kept", "version": 2},
            {"k": "b", "v": "second", "retired": "", "version": 2},
        ]
    finally:
        rmt_carry._TABLES.pop(table, None)
        ch_mod.describe_cache_clear()
        await c.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await c.disconnect()


def _embedding_row(org: str, msg_id: str, vector: list[float]) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": "default",
        "agent": "batched-insert",
        "thread_id": "t1",
        "msg_id": msg_id,
        "role": "user",
        "content_excerpt": msg_id,
        "embedding_model": "batched-insert-test",
        "embedding_dim": len(vector),
        "embedding": vector,
        "user_id": "-",
        "run_id": "-",
        "embed_attempts": 1,
        "embed_last_error": "",
        "embed_failed_at": None,
        "is_saved": False,
        "saved_at": None,
        "ts": naive_utc_now_seconds(),
    }


@pytest.mark.asyncio
async def test_a_vector_of_another_width_fails_only_its_own_insert_in_a_shared_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A slot per insert prevents pool waits from splitting the shared buffer.
    # Keep it open until the barrier observes all 21 requests.
    monkeypatch.setattr(settings, "ch_batched_inserts", True)
    monkeypatch.setattr(settings, "ch_pool_maxsize", 64)
    monkeypatch.setattr(settings, "ch_batched_insert_wait_min_ms", 30000)
    monkeypatch.setattr(settings, "ch_batched_insert_wait_max_ms", 30000)
    set_query_tag("integration.batched-width")
    tasks: list[asyncio.Task[None]] = []
    table = "loom.conversation_embeddings"
    c = CHClient()
    await c.connect()
    try:
        width = codes_state.stored_width(table, "embedding")
        if width is None or width != int(settings.embedding_dim):
            pytest.skip("conversation_embeddings is not coded at the served width here")
        org = unique_org("batched-width")
        query_ids = {msg: f"{org}:{msg}" for msg in ["stale", *(f"m{i}" for i in range(20))]}
        # An adaptive queue can flush its first insert immediately after an idle period.
        # Use a fixed window until the barrier confirms every request is buffered.
        buffer_settings = {"async_insert_use_adaptive_busy_timeout": 0}
        calls: list[tuple[str, Any]] = []
        insert = c.insert

        async def recording_insert(
            table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
        ) -> None:
            mode = (settings or {}).get("async_insert")
            calls.append((rows[0]["msg_id"], mode))
            # Only the batched send is tagged: the committed resend runs under its own id.
            tag = {"query_id": query_ids[rows[0]["msg_id"]], **buffer_settings} if mode == 1 else {}
            await insert(table, rows, settings={**(settings or {}), **tag})

        c.insert = recording_insert  # type: ignore[method-assign]

        async def stale_width_insert() -> None:
            # A replica with a stale reading: its row skips the width guard and
            # reaches ClickHouse in the same flush as the others.
            row = _embedding_row(org, "stale", [0.5] * (width // 2))
            await c._insert_rows(
                table,
                [row],
                {**batched_insert_settings(), **buffer_settings, "query_id": query_ids["stale"]},
            )

        rows = [_embedding_row(org, f"m{i}", [0.5] * width) for i in range(20)]
        good = [conversations.insert_embedding(cast(Any, row), ch=c) for row in rows]
        tasks = [asyncio.create_task(call) for call in [stale_width_insert(), *good]]

        seen: list[Any] = []

        async def shared_buffer() -> bool:
            buffers = await c.query_all(
                "SELECT entries.query_id AS ids FROM system.asynchronous_inserts"
                " WHERE database = {db:String} AND table = 'conversation_embeddings'",
                {"db": settings.ch_database},
            )
            seen[:] = [sorted(buffer["ids"]) for buffer in buffers]
            return any(set(query_ids.values()) <= set(buffer["ids"]) for buffer in buffers)

        try:
            await eventually(shared_buffer, max_wait=10, description="all 21 inserts in one buffer")
        except AssertionError as e:
            raise AssertionError(f"{e}; buffers seen: {seen}") from e
        await c.execute("SYSTEM FLUSH ASYNC INSERT QUEUE loom.conversation_embeddings")
        results = await asyncio.gather(*tasks, return_exceptions=True)

        stale_error = results[0]
        assert stale_error is not None and error_code(stale_error) == WIDTH_MISMATCH_CODE
        assert [r for r in results[1:] if r is not None] == []
        # No DISTINCT: a row that lands twice (a shared flush and its committed resend)
        # reads as n == 2. The vector is compared by length and first element.
        got = await c.query_all(
            "SELECT org, namespace, agent, thread_id, msg_id, role, content_excerpt,"
            " embedding_model, embedding_dim, length(embedding) AS embedding_len,"
            " toFloat64(embedding[1]) AS embedding_first, user_id, run_id, embed_attempts,"
            " embed_last_error, embed_failed_at, is_saved, saved_at, toString(ts) AS ts,"
            " count() AS n"
            f" FROM {table} WHERE org = {{org:String}}"
            " GROUP BY ALL ORDER BY msg_id",
            {"org": org},
        )
        expected = [
            {
                **{k: v for k, v in row.items() if k != "embedding"},
                "embedding_len": len(row["embedding"]),
                "embedding_first": row["embedding"][0],
                "ts": row["ts"].strftime("%Y-%m-%d %H:%M:%S.000"),
                "n": 1,
            }
            for row in sorted(rows, key=lambda row: row["msg_id"])
        ]
        assert [dict(r) for r in got] == expected
        # Each good row went batched first; the stale row failed the flush it shared, and
        # the rows in it were resent committed.
        first: dict[str, Any] = {}
        for msg_id, mode in calls:
            first.setdefault(msg_id, mode)
        assert all(first[f"m{i}"] == 1 for i in range(20))
        assert any(mode == 0 for _, mode in calls)  # at least one row was resent committed
    finally:
        try:
            if any(not t.done() for t in tasks):
                try:
                    await c.execute("SYSTEM FLUSH ASYNC INSERT QUEUE loom.conversation_embeddings")
                finally:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), timeout=40
                    )
        finally:
            await c.disconnect()
