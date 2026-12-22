# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""A Postgres registration through the add handler: the port defaults to 5432, the
database is required, ClickHouse's own options are refused before any connection, and a
refusal names each failing item with what it found and the statement that fixes it."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import pydantic
import pytest

from server.core.errors import LoomServerError
from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import checklist, engines
from server.live.app import sources as handlers
from server.live.domain import checks, pgcheck
from server.live.domain.checks import CheckResult
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse

_FIRST: dict[str, Any] = {
    "org": "acme",
    "namespace": "team",
    "name": "orders",
    "engine": "postgres",
    "host": "pg.example.com",
    "database": "app",
    "login": "loom_reader",
    "objects": ["public.orders"],
    "credential": "s3cret",
}


@dataclass
class Checklist:
    """The candidates the Postgres checklist ran on, and the results it answers."""

    ran: list[checklist.Candidate] = field(default_factory=list)
    results: list[CheckResult] = field(
        default_factory=lambda: [
            checks.result("host", True),
            checks.result("tls", True),
            checks.result("login", True),
        ]
    )


@pytest.fixture
def faked(monkeypatch: pytest.MonkeyPatch) -> Checklist:
    held = Checklist()

    async def check(
        c: checklist.Candidate, secret: str, *, principal: str
    ) -> tuple[list[CheckResult], str, str]:
        held.ran.append(c)
        return list(held.results), "18.1", '[{"object": "public.orders"}]'

    monkeypatch.setitem(
        engines.ENGINES, "postgres", replace(engines.ENGINES["postgres"], checklist=check)
    )
    return held


async def _refusal(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        await call
    return e.value


async def test_postgres_add_takes_5432_and_needs_a_database(store: Store, faked: Checklist) -> None:
    row = await handlers.handle_add(LiveSourceAddInput(**_FIRST))
    assert (row.engine, row.port) == ("postgres", 5432)
    [candidate] = faked.ran
    assert (candidate.engine, candidate.port, candidate.database) == ("postgres", 5432, "app")
    assert store.rows[-1]["engine"] == "postgres" and store.rows[-1]["port"] == 5432

    e = await _refusal(
        handlers.handle_add(LiveSourceAddInput(**{**_FIRST, "name": "other", "database": None}))
    )
    assert e.message == "`database` is required for a postgres source"
    assert len(faked.ran) == 1

    with pytest.raises(pydantic.ValidationError):
        LiveSourceAddInput(**{**_FIRST, "objects": [f"public.t{i}" for i in range(257)]})


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("required_filters", {"public.orders": "id"}),
        ("value_columns", ["public.orders.note"]),
        ("attested_objects", ["public.orders"]),
        ("cluster_reads", True),
        ("replica_hosts", ["pg2.example.com"]),
    ],
)
async def test_a_clickhouse_option_is_refused_before_any_connection(
    store: Store, faked: Checklist, option: str, value: Any
) -> None:
    e = await _refusal(handlers.handle_add(LiveSourceAddInput(**{**_FIRST, option: value})))
    assert e.message == f"`{option}` is not an option of a postgres source"
    assert faked.ran == [] and store.rows == []


async def test_a_refusal_names_the_privilege_and_its_fix(store: Store, faked: Checklist) -> None:
    writes = [{"schema": "public", "name": "orders", "priv": "INSERT", "sequence": False}]
    faked.results.append(pgcheck.write_privileges(writes, "loom_reader"))
    e = await _refusal(handlers.handle_add(LiveSourceAddInput(**_FIRST)))
    assert e.extra["reason"] == "checklist"
    failing = [c for c in e.extra["checks"] if not c["ok"]]
    assert failing == [
        {
            "item": 7,
            "code": "pg_write_privileges",
            "ok": False,
            "sentence": "The role can write.",
            "statement": 'REVOKE INSERT ON "public"."orders" FROM "loom_reader";',
            "operation": "",
            "subject": "INSERT on public.orders",
        }
    ]
    assert e.message == "The role can write."
    assert store.rows == []
