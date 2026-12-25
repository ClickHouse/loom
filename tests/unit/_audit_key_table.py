"""A fake `loom.audit_keys` and the process state around it, for the tests that sign and
check notes with the audit key (`server.core.audit_keys`)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import audit_keys, leases, secrets_at_rest
from server.core import ch as ch_module
from server.settings import settings

SIGNING = "j" * 40
SEALING_FIRST = "f" * 40
SEALING = "s" * 40
REFRESH_S = 30


class Table:
    """`loom.audit_keys` as ReplacingMergeTree(version) answers under FINAL, on a clock
    the test moves."""

    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.ahead = timedelta(0)
        self.fail = False

    def now(self) -> datetime:
        return datetime.now(UTC).replace(tzinfo=None) + self.ahead

    def newest(self) -> list[dict[str, Any]]:
        by_kid: dict[str, dict[str, Any]] = {}
        for row in self.versions:
            if row["kid"] not in by_kid or row["version"] >= by_kid[row["kid"]]["version"]:
                by_kid[row["kid"]] = row
        return sorted(by_kid.values(), key=lambda r: (r["activate_at"], r["kid"]))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        if self.fail:
            raise ConnectionError("store down")
        if sql == audit_keys._CLOCK_SQL:
            return [{"server_now": self.now()}]
        assert sql == audit_keys._READ_SQL, sql
        return [r | {"server_now": self.now()} for r in self.newest()]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        await asyncio.sleep(0)
        assert table == audit_keys.TABLE
        # The real client takes the column list from the first row and refuses a row
        # whose keys differ from it.
        assert all(set(row) == set(rows[0]) for row in rows), rows
        for row in rows:
            assert set(row) <= {*audit_keys._COLUMNS, "version"}, row
            self.versions.append({"version": time.time_ns()} | row)

    async def execute(self, sql: str, params: dict[str, Any], **_: Any) -> None:
        self.executed.append((sql, params))
        self.versions = [
            r
            for r in self.versions
            if not (r["kid"] == params["kid"] and r["version"] < params["version"])
        ]


def audit_key_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Table]:
    """The fake table as every process's client, an in-memory cluster lease, the signing
    root and one sealing root, and no cached read: the body of each test module's `table`
    fixture."""
    store = Table()
    held: set[str] = set()

    @contextlib.asynccontextmanager
    async def lease(name: str, *, wait_s: float = 0, **_: Any) -> AsyncIterator[None]:
        while name in held:
            if not wait_s:
                raise leases.LeaseBusy(name)
            await asyncio.sleep(0)
        held.add(name)
        try:
            yield
        finally:
            held.discard(name)

    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "jwt_keyring_refresh_seconds", REFRESH_S)
    monkeypatch.setattr(settings, "jwt_secret", SIGNING)
    monkeypatch.setattr(settings, "sealing_secret", SEALING_FIRST)
    for name in ("sealing_secret_previous", "sealing_kms_key"):
        monkeypatch.setattr(settings, name, "")
    secrets_at_rest._reset_for_tests()
    audit_keys._reset_for_tests()
    yield store
    secrets_at_rest._reset_for_tests()
    audit_keys._reset_for_tests()
