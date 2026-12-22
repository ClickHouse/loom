# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""A Postgres registration through the add handler: the port defaults to 5432, the
database is required, ClickHouse's own options are refused before any connection, a
refusal names each failing item with what it found and the statement that fixes it, a
login refused at the role's connection limit, or a check passed on a pooled connection
instead, stores nothing and says so, and another database moves the source as another
host does."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any

import asyncpg
import pydantic
import pytest

from server.core.errors import BackendUnavailableError, LoomServerError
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


async def test_a_login_at_the_connection_limit_stores_nothing_and_says_so(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def busy(**_: Any) -> Any:
        raise asyncpg.TooManyConnectionsError("too many connections for role")

    monkeypatch.setattr(asyncpg, "connect", busy)
    e = await _refusal(handlers.handle_add(LiveSourceAddInput(**_FIRST)))
    assert isinstance(e, BackendUnavailableError)
    assert (e.extra["reason"], e.extra["retry_after_s"]) == ("connections_in_use", 10)
    assert e.message == (
        "The login's connection limit is in use, so the check could not log in; nothing was "
        "stored. Try again shortly. A connection limit of 0 refuses every new login: set it "
        "to a value from 1 to 32."
    )
    assert store.rows == []


async def test_a_check_passed_on_a_pooled_connection_stores_nothing(
    store: Store, faked: Checklist
) -> None:
    """The role passed every item on a connection a pool's login opened, and no new login
    proved the password: nothing is stored, as for a login the limit refused outright."""
    faked.results = [
        checks.result("host", True),
        checks.result("tls", True),
        checks.result("login", False, detail=checks.LOGIN_UNJUDGED),
    ]
    e = await _refusal(handlers.handle_add(LiveSourceAddInput(**_FIRST)))
    assert isinstance(e, BackendUnavailableError) and e.extra["reason"] == "connections_in_use"
    assert store.rows == []


async def test_another_database_moves_the_source(store: Store, faked: Checklist) -> None:
    """The database decides which tables a Postgres connection sees: the approval waits for
    the golden check there, and the stored password does not follow without being sent."""
    await handlers.handle_add(LiveSourceAddInput(**_FIRST))
    golden = checks.items_of([*faked.results, checks.result("golden", True, engine="postgres")])
    added = {k: v for k, v in store.rows[-1].items() if k != "version"}
    store.seed(
        **added | {"active_spec": "d1", "check_items": json.dumps(golden), "check_state": "ready"}
    )
    e = await _refusal(
        handlers.handle_add(LiveSourceAddInput(**{**_FIRST, "credential": None, "database": "b"}))
    )
    assert e.extra["reason"] == "credential_required"
    await handlers.handle_add(LiveSourceAddInput(**{**_FIRST, "database": "b"}))
    new = store.rows[-1]
    assert "golden" not in new["check_items"] and new["database"] == "b"
    assert (new["check_state"], new["active_spec"], new["pending_spec"]) == ("pending", "d1", "d1")
