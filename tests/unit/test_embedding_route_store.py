"""loom.org_embedding_endpoints as `server.core.embedding_routes` writes and reads it: a
row written is the row read back, the newest version winning, under ClickHouse; under the
Postgres authority one upsert per change and the first boot's copy of the ClickHouse rows."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, embedding_routes, pg, pg_embedding_routes
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import org_deletions
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.org_copy_fake import Walk, run_pages


def _row(**kw: Any) -> dict[str, Any]:
    row = embedding_routes.empty("acme", "served")
    row.update(
        base_url="https://embed.acme.example/v1",
        key_enc="sealed",
        fallback=1,
        concurrency=4,
        spaces=json.dumps([{"space": "s", "model": "m", "dims": 8, "verified_at": "x"}]),
        generation=3,
        last_error="answered HTTP 500",
        admitted_host="embed.acme.example",
        admitted_private=1,
        admitted_ranges=["10.1.0.0/16"],
        held=0,
        platform_by="platform:ops",
        updated_by="alice",
        updated_at=datetime(2030, 1, 2, 3, 4, 5, 678000),
    )
    row.update(kw)
    return row


class _LocalTable:
    """The table in clickhouse-local: inserts kept, each read run over them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def _setup(self) -> list[str]:
        out = [ddl("org_embedding_endpoints")]
        for r in self.rows:
            values = {**r, "updated_at": r["updated_at"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]}
            text = json.dumps(values).replace("\\", "\\\\").replace("'", "\\'")
            columns = ", ".join(values)
            out.append(
                f"INSERT INTO loom.org_embedding_endpoints ({columns}) "
                f"SELECT {columns} FROM format(JSONEachRow, '{text}')"
            )
        return out

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.org_embedding_endpoints"
        assert settings == {"async_insert": 0, "wait_for_async_insert": 1}
        self.rows += rows

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(self._setup(), sql, params)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _LocalTable:
    if CLICKHOUSE is None:
        pytest.skip("needs the clickhouse binary")
    local = _LocalTable()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: local)
    return local


def _read(found: dict[str, Any] | None) -> dict[str, Any]:
    assert found is not None
    out = dict(found)
    out["updated_at"] = datetime.fromisoformat(str(out["updated_at"])).replace(tzinfo=None)
    for flag in ("fallback", "admitted_private", "held"):
        out[flag] = int(out[flag])
    for number in ("concurrency", "generation"):
        out[number] = int(out[number])
    return out


def test_a_row_written_is_read_back_whole_and_the_newest_wins(table: _LocalTable) -> None:
    written = _row()
    asyncio.run(embedding_routes.write(written))
    assert _read(asyncio.run(embedding_routes.get("acme", "served"))) == written
    cleared = _row(base_url="", key_enc="", generation=4, last_error="")
    asyncio.run(embedding_routes.write(cleared))
    assert _read(asyncio.run(embedding_routes.get("acme", "served"))) == cleared
    assert asyncio.run(embedding_routes.get("acme", "content")) is None


def test_every_process_copies_the_rows_that_name_a_route_or_an_admission(table) -> None:
    asyncio.run(embedding_routes.write(_row()))
    asyncio.run(embedding_routes.write(_row(org="beta", base_url="", admitted_host="")))
    asyncio.run(embedding_routes.write(_row(org="gamma", base_url="", admitted_host="h")))
    found = asyncio.run(embedding_routes.all_rows())
    assert sorted(r["org"] for r in found) == ["acme", "gamma"]


def test_under_postgres_a_change_is_one_upsert_and_a_read_one_select(monkeypatch) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *args: Any) -> None:
        sent.append((sql, args))

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [_row()]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "execute_in_transaction", execute)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    asyncio.run(embedding_routes.write(_row()))
    sql, args = sent[0]
    assert sql.startswith("INSERT INTO loom.org_embedding_endpoints (org, role, base_url")
    assert "ON CONFLICT (org, role) DO UPDATE SET base_url = EXCLUDED.base_url" in sql
    assert args[:4] == ("acme", "served", "https://embed.acme.example/v1", "sealed")
    assert args[4] is True and args[11] == ["10.1.0.0/16"]
    assert args[-1] == datetime(2030, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
    assert asyncio.run(embedding_routes.get("acme", "served")) == _row()
    assert sent[1][1] == ("acme", "served")
    asyncio.run(embedding_routes.all_rows())
    assert "WHERE base_url <> '' OR admitted_host <> ''" in sent[2][0]


def test_the_first_boot_copies_each_route_once_but_a_retired_org_s(monkeypatch) -> None:
    """The upgrade's copy (`boot.COPY_ROUTES`) walks the ClickHouse table by its key and
    inserts each page's rows once, a row Postgres holds already staying, with each row's
    address ranges; an org deleting or deleted is left out."""

    class _Postgres:
        def __init__(self) -> None:
            self.sent: list[tuple[str, tuple[Any, ...]]] = []

        @contextlib.asynccontextmanager
        async def transaction(self) -> AsyncIterator[_Postgres]:
            yield self

        async def execute(self, sql: str, *args: Any) -> str:
            self.sent.append((sql, args))
            return f"INSERT 0 {len(args[0])}"

    async def retired(orgs: list[str]) -> list[str]:
        return [o for o in orgs if o == "gone"]

    ch = object()
    walk = Walk([_row(), _row(org="beta", admitted_ranges=[]), _row(org="gone")], ("org", "role"))
    monkeypatch.setattr(boot_copies, "walk", walk)
    monkeypatch.setattr(org_deletions, "retired_orgs", retired)
    db = _Postgres()
    assert asyncio.run(run_pages(boot.MODE_STEPS[boot.COPY_ROUTES](ch, Unfinished()), db)) == 2
    assert walk.calls == {
        (ch, embedding_routes.TABLE, ("org", "role"), embedding_routes.COLUMNS, ())
    }
    [(sql, args)] = db.sent
    assert sql == pg_embedding_routes._COPY and "ON CONFLICT (org, role) DO NOTHING" in sql
    assert args[0] == ["acme", "beta"]
    assert args[11] == ['["10.1.0.0/16"]', "[]"]
    assert args[-1][0] == datetime(2030, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)


class _Namespaces:
    """loom.namespaces in clickhouse-local, holding `rows`."""

    def __init__(self, rows: list[str]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        insert = (
            "INSERT INTO loom.namespaces (org, namespace, active, embedding_route_host, "
            "updated_at) VALUES "
        )
        return run([ddl("namespaces"), insert + ", ".join(self.rows)], sql, params)


def test_the_opted_in_namespaces_are_each_orgs_active_ones_at_their_newest_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a withdrawn consent, a deactivated namespace or another org's consent
    reads as the org's opt-in."""
    if CLICKHOUSE is None:
        pytest.skip("needs the clickhouse binary")
    rows = [
        "('acme', 'secret', true, 'old.acme.example', '2030-01-01 00:00:00')",
        "('acme', 'secret', true, 'embed.acme.example', '2030-01-02 00:00:00')",
        "('acme', 'withdrawn', true, 'embed.acme.example', '2030-01-01 00:00:00')",
        "('acme', 'withdrawn', true, '', '2030-01-02 00:00:00')",
        "('acme', 'gone', false, 'embed.acme.example', '2030-01-01 00:00:00')",
        "('acme', 'plain', true, '', '2030-01-01 00:00:00')",
        "('beta', 'secret', true, 'embed.beta.example', '2030-01-01 00:00:00')",
    ]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Namespaces(rows))
    found = asyncio.run(embedding_routes.opted_in_of(["acme", "gamma"]))
    assert found == {"acme": {"secret": "embed.acme.example"}, "gamma": {}}


def test_under_postgres_the_opted_in_namespaces_of_every_org_are_one_registry_select(
    monkeypatch,
) -> None:
    from server.core import pg_registry

    asked: list[tuple[Any, ...]] = []

    async def select(columns: Any, where: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((columns, where, args))
        return [
            {"org": "acme", "namespace": "secret", "embedding_route_host": "embed.acme.example"}
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "select", select)
    found = asyncio.run(embedding_routes.opted_in_of(["acme", "beta"]))
    assert found == {"acme": {"secret": "embed.acme.example"}, "beta": {}}
    assert asked == [
        (
            ("org", "namespace", "embedding_route_host"),
            "org = ANY($1::text[]) AND active AND embedding_route_host <> ''",
            (["acme", "beta"],),
        )
    ]
