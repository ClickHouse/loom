"""The schema guard's ledger refresh runs as the service's own user. A read of a
table a pending migration creates, issued inside `as_analyst`, refreshes the
pending set without the analyst identity: the analyst's grants never cover
`loom._migrations`, so that read would be refused and the guard would fail open
for the rest of the TTL.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, ch_schema_guard
from server.core.schema import status as schema_status

_REPO_READ = "SELECT count() AS n FROM loom.memory"


class _Driver:
    """The driver under CHClient: records each statement with its keyword arguments."""

    def __init__(self, ledger: list[str]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._ledger = ledger

    async def query(self, sql: str, **kwargs: Any) -> Any:
        self.calls.append((sql, kwargs))
        if "_migrations" in sql:
            rows = [(name,) for name in self._ledger]
            return SimpleNamespace(result_rows=rows, column_names=["filename"], summary={})
        return SimpleNamespace(result_rows=[(0,)], column_names=["n"], summary={})


def _auth_user(call: dict[str, Any]) -> str | None:
    auth = call.get("transport_settings", {}).get("Authorization")
    if auth is None:
        return None
    return base64.b64decode(auth.removeprefix("Basic ")).decode().split(":", 1)[0]


@pytest.mark.asyncio
async def test_the_schema_guard_reads_the_ledger_outside_the_analyst_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch_schema_guard.schema_guard_reset()
    monkeypatch.setattr(schema_status, "_cache", {"at": 0.0, "value": None})
    driver = _Driver(schema_status.repo_migrations())
    client = ch.CHClient.__new__(ch.CHClient)
    client._client = driver  # type: ignore[assignment]
    monkeypatch.setattr(ch, "get_client", lambda: client)
    with ch.as_analyst("loom_analyst", "pw", {}):
        await client.query_all(_REPO_READ)
    by_sql = {sql: kwargs for sql, kwargs in driver.calls}
    assert _auth_user(by_sql[_REPO_READ]) == "loom_analyst"
    ledger = next(kwargs for sql, kwargs in driver.calls if "_migrations" in sql)
    assert _auth_user(ledger) is None
