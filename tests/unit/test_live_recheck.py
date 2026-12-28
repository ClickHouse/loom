# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""Checking a stored live source again (`sources.recheck`, `live.source.check`): the golden
item stays as approval left it, a failed run keeps the passing check's time and the stored
objects, tells the owners' inbox on every run and audits only the turn to refused, a run
cut at its bound writes only when it ran, a Postgres login at its role's connection limit
judges the role on an idle connection of this process's pool, keeping the login's passing
result and the passing check's time, and writes nothing with no such connection or no
passing login stored, a registration changed under the check, or removed before it, is
left as it is, and under `enforce` no check runs before the process reads the approved
live hosts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import asyncpg
import pytest

from server.core.errors import BackendUnavailableError, NotFoundError, ValidationError
from server.live.api.models_sources import LiveSourceCheckInput
from server.live.app import checklist, egress_hosts, notices
from server.live.app import sources as handlers
from server.live.app.engines import postgres
from server.live.domain import checks, pgcheck
from server.live.domain.model import SourceRow
from server.memory.app import reminders
from server.settings import settings
from server.tasks.app.inbox_notices import InboxNotice
from tests.fixtures.live.postgres import CatalogConnection, IdlePool, Script, hold_idle
from tests.unit.test_live_sources import (  # noqa: F401 — fixture reuse
    _GOLDEN,
    _T,
    PUBLIC,
    Store,
    store,
)

_STORED_OBJECTS = '[{"object": "db.events", "columns": []}]'
_POSTGRES: dict[str, Any] = {
    "engine": "postgres",
    "host": "pg.example.com",
    "port": 5432,
    "database": "app",
    "objects": ["public.orders"],
}
# A read-only role that reads public.orders alone, as the checklist reads its catalog.
_CATALOG: dict[str, list[dict[str, Any]]] = {
    postgres._VERSION_SQL: [{"v": "18.1", "n": 180_000}],
    pgcheck.ROLE_SQL: [
        {
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
            "rolconnlimit": 8,
        }
    ],
    pgcheck.OBJECTS_SQL: [
        {
            "schema": "public",
            "name": "orders",
            "kind": "r",
            "comment": None,
            "schema_usage": True,
            "table_select": True,
        }
    ],
    pgcheck.COLUMNS_SQL: [
        {
            "schema": "public",
            "name": "orders",
            "column_name": "id",
            "type": "integer",
            "comment": None,
            "primary_key": True,
        }
    ],
}


def _stored(**settings: str) -> list[dict[str, Any]]:
    """`SETTINGS_SQL`'s rows for settings stored on the role."""
    return [
        {"name": n, "value": v, "for_role": True, "in_database": False} for n, v in settings.items()
    ]


def _pooled(stored: list[dict[str, Any]]) -> CatalogConnection:
    """An idle pooled connection of the role, whose session started read-only with a 30 s
    statement timeout, while the role's stored settings are now `stored`."""
    return CatalogConnection(
        Script(),
        answers={**_CATALOG, pgcheck.SETTINGS_SQL: stored},
        session={"default_transaction_read_only": "on", "statement_timeout": "30000"},
    )


@dataclass
class Told:
    """What the owners were told: the `live.source.notice` audit subjects and the metric's
    kinds, of each turn to refused, and every inbox notice scheduled."""

    audited: list[dict[str, Any]] = field(default_factory=list)
    counted: list[str] = field(default_factory=list)
    scheduled: list[InboxNotice] = field(default_factory=list)


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> Told:
    t = Told()

    async def emit(event: str, **kw: Any) -> None:
        assert event == "live.source.notice"
        t.audited.append(kw["subject"])

    async def reminder_inbox(org: str, ns: str) -> str:
        return "live-notices"

    monkeypatch.setattr(notices.audit, "emit", emit)
    monkeypatch.setattr(
        notices.metrics, "record_live_owner_notice", lambda *, kind: t.counted.append(kind)
    )
    monkeypatch.setattr(reminders, "reminder_inbox", reminder_inbox)
    monkeypatch.setattr(notices.inbox_notices, "schedule", t.scheduled.append)
    return t


@pytest.fixture
def failures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    counted: list[str] = []
    monkeypatch.setattr(
        handlers.metrics, "record_live_check_failure", lambda *, reason: counted.append(reason)
    )
    return counted


def _ready(store: Store, **changes: Any) -> dict[str, Any]:
    ready = {
        "active_spec": "d1",
        "check_items": _GOLDEN,
        "check_state": "ready",
        "objects_json": _STORED_OBJECTS,
    }
    return store.seed(**ready | changes)


def _codes(row: dict[str, Any]) -> list[str]:
    return [c["code"] for c in json.loads(row["check_items"])]


async def test_a_passing_recheck_keeps_the_golden_item_and_stays_ready(
    store: Store, told: Told
) -> None:
    _ready(store)
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "ready"
    assert _codes(row)[-1] == "golden" and len(_codes(row)) == 11
    assert row["check_ok_at"] == row["checked_at"] > _T
    assert json.loads(row["objects_json"])[0]["object"] == "db.events"
    assert row["actor"] == "system:live" and told == Told()


async def test_a_failing_recheck_refuses_notifies_and_keeps_the_last_pass(
    store: Store, told: Told, failures: list[str]
) -> None:
    _ready(store)
    store.target.grants.append("GRANT INSERT ON db.events TO reader")
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "refused"
    assert row["check_ok_at"] == _T and row["checked_at"] > _T
    assert row["objects_json"] == _STORED_OBJECTS
    assert "golden" in _codes(row)
    assert told.audited == [
        {"source_id": "src-1", "source_name": "events", "state": "refused", "items": ["grants"]}
    ]
    assert told.counted == ["refused"] and failures == ["grants"]
    [notice] = told.scheduled
    assert (notice.event, notice.inbox) == ("live.source.refused", "live-notices")
    assert notice.payload == {"namespace": "team", "source": "events", "items": ["grants"]}
    # Still refused: the inbox is told again, so a notice an earlier run lost still goes
    # out (it keeps one a day); the turn was audited and counted once.
    await handlers.recheck("acme", "team", "events", notify=True)
    assert len(told.scheduled) == 2 and len(told.audited) == 1 and told.counted == ["refused"]


async def test_an_unopened_credential_refuses_without_a_connection(
    store: Store, told: Told
) -> None:
    _ready(store, credential_enc="not-a-sealed-value", server_version="24.3")
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "refused"
    login = next(c for c in json.loads(row["check_items"]) if c["code"] == "login")
    assert login["ok"] is False and login["sentence"] == "The stored credential cannot be opened."
    assert row["objects_json"] == _STORED_OBJECTS and row["server_version"] == "24.3"
    assert store.connects == [] and [a["state"] for a in told.audited] == ["refused"]


async def test_a_registration_changed_under_the_check_is_left_as_it_is(store: Store) -> None:
    _ready(store)
    written = len(store.rows)
    store.race = lambda: store.seed(credential_enc="rotated", generation=4)
    assert await handlers.recheck("acme", "team", "events", notify=True) is None
    assert len(store.rows) == written + 1  # the rotate alone


async def test_check_of_a_source_changed_under_it_asks_to_check_again(store: Store) -> None:
    _ready(store)
    store.race = lambda: store.seed(credential_enc="rotated", generation=4)
    with pytest.raises(ValidationError) as e:
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="events")
        )
    assert e.value.message == (
        "the source changed while it was checked; nothing was stored; check it again"
    )


async def test_check_answers_the_verdict_without_a_notice(store: Store, told: Told) -> None:
    _ready(store)
    store.target.readonly = "0"
    out = await handlers.handle_check(
        LiveSourceCheckInput(org="acme", namespace="team", name="events")
    )
    assert out.check_state == "refused" and out.serving == "refused"
    failing = [c.code for c in out.checks or [] if not c.ok]
    assert failing == ["readonly"] and told == Told()


async def test_under_enforce_no_check_runs_before_the_approved_hosts_are_read(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Item 1 would refuse a host only the unread hosts list, and the refused state would
    # stand until the next re-check.
    _ready(store)
    written = len(store.rows)
    monkeypatch.setattr(egress_hosts, "_read", False)
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    with pytest.raises(BackendUnavailableError) as e:
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="events")
        )
    assert e.value.extra["retry_after_s"] == 30
    assert len(store.rows) == written and store.connects == [] and told == Told()


async def test_check_of_a_missing_source_is_not_found(store: Store) -> None:
    with pytest.raises(NotFoundError):
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="absent")
        )


async def test_a_recheck_of_a_removed_source_writes_nothing(store: Store) -> None:
    _ready(store)
    store.seed(deleted=1, credential_enc="")
    written = len(store.rows)
    assert await handlers.recheck("acme", "team", "events", notify=True) is None
    assert len(store.rows) == written and store.connects == []


async def test_a_check_cut_at_its_bound_writes_only_when_it_ran(
    store: Store, monkeypatch: pytest.MonkeyPatch, failures: list[str]
) -> None:
    before = _ready(store)
    monkeypatch.setattr(handlers, "CHECKLIST_S", 0.05)
    store.target.object_delay_s = 1.0
    with pytest.raises(ValidationError) as e:
        await handlers.handle_check(
            LiveSourceCheckInput(org="acme", namespace="team", name="events")
        )
    assert e.value.extra["reason"] == "check_timeout"
    # check_ok_at (2026-01-02 03:04:05) plus the default maximum age of two hours
    assert e.value.message == (
        "The checklist did not finish within 0 seconds; the last passing check stands "
        "until 2026-01-02 05:04 UTC."
    )
    after = store.rows[-1]
    changed = {k for k in after if after[k] != before[k]}
    assert changed == {"version", "checked_at", "updated_at", "actor"}
    assert failures == ["timeout"]


async def _busy(**_: Any) -> Any:
    raise asyncpg.TooManyConnectionsError("too many connections for role")


async def test_a_postgres_login_at_its_connection_limit_writes_nothing(
    store: Store, told: Told, failures: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other processes' pools hold every connection the role is allowed and this process
    holds none: the check could not run, which is no verdict, so nothing is written, the
    next pass tries again, and nobody is told."""
    monkeypatch.setattr(asyncpg, "connect", _busy)
    before = _ready(store, **_POSTGRES)
    with pytest.raises(checklist.ConnectionsInUse) as e:
        await handlers.recheck("acme", "team", "events", notify=True)
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("connections_in_use", 10)
    assert e.value.message == (
        "The login's connection limit is in use, so the checklist did not run; the last "
        "passing check stands until 2026-01-02 05:04 UTC. A connection limit of 0 refuses "
        "every new login: set it to a value from 1 to 32."
    )
    assert store.rows == [before] and told == Told()
    assert failures == ["connections_in_use"]


async def _borrowed(
    monkeypatch: pytest.MonkeyPatch, store: Store, con: CatalogConnection, **changes: Any
) -> IdlePool:
    """A stored Postgres registration, with `changes`, whose login its role's connection
    limit refuses, and this process's pool for it holding `con` idle at the vetted
    address."""
    monkeypatch.setattr(asyncpg, "connect", _busy)
    pool = IdlePool(con)
    row = SourceRow.of(_ready(store, **_POSTGRES, **changes))
    await hold_idle(monkeypatch, row, pool, address=PUBLIC)
    return pool


async def test_a_postgres_role_is_judged_on_an_idle_pooled_connection_without_its_login(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The role is judged on the borrowed connection, but no new login is: the login keeps
    its stored result and the passing check its time, while the run's time is written."""
    con = _pooled(_stored(default_transaction_read_only="on", statement_timeout="30s"))
    pool = await _borrowed(monkeypatch, store, con)
    row = await handlers.recheck("acme", "team", "events", notify=True)
    assert row is not None and row["check_state"] == "ready"
    assert row["check_ok_at"] == _T and row["checked_at"] > _T
    items = {i["code"]: (i["item"], i["ok"]) for i in json.loads(row["check_items"])}
    assert items["login"] == (3, True) and items["pg_statement_timeout"] == (11, True)
    assert pool.lent == ["acquire", "release"] and told == Told()


async def test_a_pooled_connection_s_session_settings_do_not_judge_the_role(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner removed the role's statement timeout after the pooled connection logged
    in, which still runs under it: a new login would have none, so the role is refused, on
    what is stored for it, not on the session."""
    con = _pooled(_stored(default_transaction_read_only="on"))
    await _borrowed(monkeypatch, store, con)
    out = await handlers.handle_check(
        LiveSourceCheckInput(org="acme", namespace="team", name="events")
    )
    assert out.check_state == "refused"
    failing = [(c.code, c.subject) for c in out.checks or [] if not c.ok]
    assert failing == [("pg_statement_timeout", "not set")]
    assert store.rows[-1]["check_ok_at"] == _T


async def test_a_pooled_connection_with_no_passing_login_stored_writes_nothing(
    store: Store, told: Told, failures: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last run stopped at the host item, so no login result is stored: the role
    passes every item on the borrowed connection, but with no login ever judged the run
    is no verdict, and the registration stays refused."""
    stopped = [checks.result("host", False), checks.result("golden", True, engine="postgres")]
    con = _pooled(_stored(default_transaction_read_only="on", statement_timeout="30s"))
    items = json.dumps(checks.items_of(stopped))
    pool = await _borrowed(monkeypatch, store, con, check_items=items, check_state="refused")
    before = list(store.rows)
    with pytest.raises(checklist.ConnectionsInUse) as e:
        await handlers.recheck("acme", "team", "events", notify=True)
    assert e.value.extra["reason"] == "connections_in_use"
    assert e.value.message == (
        "The login's connection limit is in use, so the checklist ran on a pooled connection, "
        "which proves no login, and no passing login result is stored; nothing was stored; "
        "the last passing check stands until 2026-01-02 05:04 UTC. A connection limit of 0 "
        "refuses every new login: set it to a value from 1 to 32."
    )
    assert store.rows == before and told == Told()
    assert failures == ["connections_in_use"] and pool.lent == ["acquire", "release"]


async def test_the_objects_are_read_at_most_max_in_flight_at_once(store: Store) -> None:
    objects = [f"db.t{n}" for n in range(20)]
    _ready(store, objects=objects, limits_json='{"max_in_flight": 4}')
    store.target.object_delay_s = 0.01
    store.target.object_codes = {"db.t7": 60}
    row = await handlers.recheck("acme", "team", "events", notify=False)
    assert store.target.most_in_flight == 4
    [item] = [c for c in json.loads(row["check_items"]) if c["code"] == "objects"] if row else []
    assert item["ok"] is False and item["subject"] == "db.t7"
    assert item["sentence"] == "An allowed object cannot be read: db.t7 (not found)."


async def test_a_cut_check_of_a_source_that_never_passed_says_so(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(store, check_ok_at=datetime(1970, 1, 1))
    monkeypatch.setattr(handlers, "CHECKLIST_S", 0.05)
    store.target.object_delay_s = 1.0
    with pytest.raises(ValidationError) as e:
        await handlers.recheck("acme", "team", "events", notify=True)
    assert e.value.message.endswith("; this live source has no passing check.")
