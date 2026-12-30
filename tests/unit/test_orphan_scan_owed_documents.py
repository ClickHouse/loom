"""The embedding worker's orphan scan under the Postgres authority: a memory whose
search document a delivery still owes is not an orphan.

A delivery stores a revision's memory row, embeds its text, then stores its search
document, however old the revision's version is by then. A scan between the two reads
the memory as one with no embedding row, past the grace. Its stub would be filled above
the delivery's document, without the conflict mark that document carries.
"""

from __future__ import annotations

import re
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.memory import store as memory_repo
from server.memory.domain.repair_walk import KeySlice
from server.memory.store import pg_memory
from tests.unit.memory_rows import sealed

NUL = "a\x00b"


def _key(memory_key: str) -> dict[str, str]:
    key = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    return {**key, "memory_key": memory_key}


class _CH:
    """Phase 1 answers the keys, phase 2 their rows."""

    def __init__(self, keys: list[str]) -> None:
        self.keys = keys
        self.calls = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls += 1
        return [{**_key(k), "version": 7} for k in self.keys]


async def _scan(ch: _CH) -> list[str]:
    rows = await memory_repo.find_memories_without_embedding_rows(
        batch_size=10, embedding_model="served", since_seconds=900, ch=ch
    )
    return [r["memory_key"] for r in rows]


@pytest.mark.asyncio
async def test_the_scan_leaves_out_a_memory_whose_document_postgres_owes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the scan returns a key the authority owes a document: the worker stubs
    it between the delivery's two inserts. The batch is asked about in one read."""
    asked: list[list[tuple[str, ...]]] = []

    async def owed(keys: list[tuple[str, ...]]) -> set[tuple[str, ...]]:
        asked.append(list(keys))
        return {("o", "n", "a", "u", "s", "owed")}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "keys_owed_document", owed)
    assert await _scan(_CH(["owed", "lost"])) == ["lost"]
    assert asked == [[("o", "n", "a", "u", "s", "owed"), ("o", "n", "a", "u", "s", "lost")]]


@pytest.mark.asyncio
async def test_a_slice_of_the_walk_leaves_out_a_memory_whose_document_postgres_owes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def owed(keys: list[tuple[str, ...]]) -> set[tuple[str, ...]]:
        return {("o", "n", "a", "u", "s", "owed")}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "keys_owed_document", owed)
    scan = await memory_repo.find_orphans_in_slice(
        batch_size=10,
        key_slice=KeySlice("o", None, None),
        ch=_CH(["owed", "lost"]),  # type: ignore[arg-type]
    )
    assert [r["memory_key"] for r in scan.heads] == ["lost"]


@pytest.mark.asyncio
async def test_the_scan_reads_no_postgres_on_the_clickhouse_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a deployment with no Postgres is asked for its deliveries."""

    async def never(keys: Any) -> set[Any]:
        raise AssertionError("no Postgres holds a delivery on this authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_memory, "keys_owed_document", never)
    assert await _scan(_CH(["lost"])) == ["lost"]


@pytest.mark.asyncio
async def test_a_scan_that_found_nothing_reads_no_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(keys: Any) -> set[Any]:
        raise AssertionError("nothing to ask about")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "keys_owed_document", never)
    assert await _scan(_CH([])) == []


@pytest.mark.asyncio
async def test_the_owed_read_joins_the_batch_to_the_deliveries_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One statement for the batch, its keys bound as six arrays; a parked delivery owes
    nothing a publisher will send, and text Postgres cannot store is never sent."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def cursor(sql: str, *args: Any, prefetch: int):
        calls.append((sql, args))
        assert 0 < prefetch < 50
        yield {**_key("owed"), "own": True}
        # An older delivery without its content key cannot prove the cues match.
        row = sealed({"applies_when": ["offline"]})
        yield {**_key("lost"), "own": False, "head": row, "revision": row, "content_key": None}

    monkeypatch.setattr(pg, "transaction", lambda: nullcontext(SimpleNamespace(cursor=cursor)))
    keys = [("o", "n", "a", "u", "s", k) for k in ("owed", "lost", NUL)]
    assert await pg_memory.keys_owed_document(keys) == {("o", "n", "a", "u", "s", "owed")}
    ((sql, args),) = calls
    assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))
    assert args == (["o", "o"], ["n", "n"], ["a", "a"], ["u", "u"], ["s", "s"], ["owed", "lost"])
    assert f"d.targets & {pg_memory.SEARCH_DOC} <> 0" in sql
    assert "d.lease_until <> 'infinity'" in sql


@pytest.mark.asyncio
async def test_the_owed_read_of_no_storable_key_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def transaction() -> None:
        raise AssertionError("no key to read")

    monkeypatch.setattr(pg, "transaction", transaction)
    assert await pg_memory.keys_owed_document([]) == set()
    assert await pg_memory.keys_owed_document([("o", "n", "a", "u", "s", NUL)]) == set()


@pytest.mark.asyncio
async def test_repeated_keys_stop_at_the_first_matching_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = ("o", "n", "a", "u", "s", "owed")
    opened = []

    def open_row(row, content_key):
        opened.append(row)
        return row

    async def cursor(sql: str, *args: Any, prefetch: int):
        assert args[-1] == ["owed", "other"]
        head = {"applies_when": ["offline"]}
        for i in range(50):
            yield {
                **_key("owed"),
                "own": False,
                "head": head,
                "revision": head if i else {},
                "content_key": b"k",
            }
        yield {**_key("other"), "own": True}
        raise AssertionError("both keys have a match")

    monkeypatch.setattr(pg, "transaction", lambda: nullcontext(SimpleNamespace(cursor=cursor)))
    monkeypatch.setattr(pg_memory, "open_row", open_row)
    other = (*key[:-1], "other")
    assert await pg_memory.keys_owed_document([key] * 50 + [other]) == {key, other}
    assert len(opened) == 4
