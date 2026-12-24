"""`canonical_rows_by_ids` on clickhouse-local: it merges only the keys that hold one of
the ids, and serves what a `FINAL` read of the whole namespace serves, the newest version
of each key, where a read of each id's newest version alone would not."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import label_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import dedup
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

_ID = "00000000-0000-0000-0000-00000000000a"
_OTHER = "00000000-0000-0000-0000-00000000000b"


class _LocalCH:
    def __init__(self, inserts: list[str]) -> None:
        self.inserts = inserts

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return clickhouse_local.run([clickhouse_local.ddl("memory"), *self.inserts], sql, params)


def _version(
    agent: str, memory_id: str, version: int, value: str, *, status: str = "active"
) -> str:
    """One version of key `k` under `agent`, in a part of its own."""
    tombstoned = "now()" if status == "deleted" else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, tombstoned_at, value, memory_type) VALUES "
        f"('o', 'n', '{agent}', '-', '-', 'k', '{memory_id}', {version}, "
        f"'{'active' if status == 'deleted' else status}', {tombstoned}, '{value}', 'semantic')"
    )


def _served(monkeypatch: pytest.MonkeyPatch, *versions: str) -> list[tuple[str, str, int]]:
    monkeypatch.setattr(label_scope, "_loader", None)
    rows = asyncio.run(
        dedup.canonical_rows_by_ids(
            "o", ["n"], [_ID], scope=WHOLE_NAMESPACE, ch=_LocalCH(list(versions))
        )
    )
    return [(r.agent, r.value, r.version) for r in rows]


def test_the_newest_version_of_the_canonical_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    versions = (_version("a", _ID, 1, "old"), _version("a", _ID, 2, "new"))
    assert _served(monkeypatch, *versions) == [("a", "new", 2)]


def test_a_canonical_whose_newest_version_is_not_active_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status in ("superseded", "deleted"):
        versions = (_version("a", _ID, 1, "old"), _version("a", _ID, 2, "gone", status=status))
        assert _served(monkeypatch, *versions) == [], status


def test_an_id_held_under_two_keys_is_served_from_the_key_whose_head_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore that rebinds the agent writes the id under a second key. The id's newest
    version is the first key's deletion, and the second key's head still serves it."""
    versions = (
        _version("a", _ID, 1, "first"),
        _version("b", _ID, 2, "restored"),
        _version("a", _ID, 3, "first", status="deleted"),
    )
    assert _served(monkeypatch, *versions) == [("b", "restored", 2)]


def test_an_id_whose_key_another_id_now_heads_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two first writes of one key race and each mints an id: the newer one heads the key,
    and the older one reads as gone, as under `FINAL` before the parts merge."""
    versions = (_version("a", _ID, 1, "lost"), _version("a", _OTHER, 2, "won"))
    assert _served(monkeypatch, *versions) == []
