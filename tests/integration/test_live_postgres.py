# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Postgres live sources against real roles on LOOM_PG_DSN's server, through the real HTTP
router in this process: a role that can write, holds a listed predefined role, can switch
to another role or has no connection limit is refused naming the privilege and the
statement that fixes it, through the API and the `loom` command, and nothing is stored;
a table read through a column grant is described by the columns the role reads; a named
operation runs with typed parameters, and a declared column type the database does not
report is refused at approval; ad hoc text that writes is refused by the guard, and with
the guard bypassed by the database, and the table is unchanged; what one call leaves in
its session does not reach the next, even when the call is cut at its deadline; a caller
of another namespace opens no connection; and the role's password reaches no log record,
span or Loom table."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.live.domain.pgcheck import pg_ident as ident
from tests.fixtures.live.canary import assert_canary_absent
from tests.integration._eventually import eventually
from tests.integration._live_pg import (  # noqa: F401 — fixture reuse
    WORK_MEM,
    LivePg,
    live_pg,
    pg_served,
)
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    head,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs("needs a Postgres server; Lite runs none")

NS = "analytics"
NAME = "orders"
SOURCE = f"{NS}/{NAME}"
WHERE = {"namespace": NS, "name": NAME}


async def _add(client: Any, mint: Any, body: dict[str, Any], label: str) -> tuple[str, str, Any]:
    """`body` added as a new source of a new org: (org, admin token, answer)."""
    org = unique_org(label)
    admin = token(mint, org, NS, "admin")
    answer = await post(client, admin, "live.source.add", {"org": org, **WHERE, **body})
    return org, admin, answer


def _item(answer: Any, code: str) -> dict[str, Any]:
    items: list[dict[str, Any]] = answer.json()["detail"]["checks"]
    [item] = [c for c in items if c["code"] == code]
    return item


def _failing(answer: Any) -> list[tuple[int, str]]:
    return [(c["item"], c["code"]) for c in answer.json()["detail"]["checks"] if not c["ok"]]


def _spec(target: LivePg, note_type: str = "text") -> dict[str, Any]:
    return {
        "description": "Orders of the example shop, one row per order.",
        "operations": [
            {
                "id": "by_id",
                "kind": "get",
                "title": "One order",
                "description": "The order with an id, and its note.",
                "sql": f"SELECT id, note FROM {target.table} WHERE id = $1",
                "params": [
                    {
                        "name": "id",
                        "type": "int",
                        "required": True,
                        "min": 0,
                        "description": "The order's id.",
                    }
                ],
                "columns": [{"name": "id", "type": "int4"}, {"name": "note", "type": note_type}],
                "golden_params": {"id": 1},
            }
        ],
    }


async def _approve(client: Any, admin: str, org: str, raw: dict[str, Any]) -> Any:
    where = {"org": org, **WHERE}
    set_ = await post(client, admin, "live.source.set_spec", {**where, "spec": raw})
    assert set_.status_code == 200, set_.text[:800]
    digest = set_.json()["digest"]
    return await post(client, admin, "live.source.approve", {**where, "digest": digest})


async def _ready(
    client: Any, mint: Any, target: LivePg, label: str, **body: Any
) -> tuple[str, str, dict[str, Any]]:
    """A ready source over the run's table, read by a role passing every item: (org,
    admin token, the body it was added with)."""
    role = await target.role("live_ro")
    org, admin, added = await _add(client, mint, {**role, **body}, label)
    assert added.status_code == 200, added.text[:800]
    assert added.json()["check_state"] == "pending"
    approved = await _approve(client, admin, org, _spec(target))
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    return org, admin, role


async def _ask(client: Any, bearer: str, org: str, *calls: dict[str, Any], **kw: Any) -> list[Any]:
    answered = await post(client, bearer, "live.query", {"org": org, "calls": list(calls), **kw})
    assert answered.status_code == 200, answered.text[:800]
    out: list[Any] = answered.json()["calls"]
    return out


async def _ad_hoc_on(client: Any, admin: str, org: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "live_sql_enabled", True)
    monkeypatch.setattr(settings, "live_sql_approval_role", "admin")
    readd = await post(client, admin, "live.source.add", {"org": org, **WHERE, "ad_hoc_sql": True})
    assert readd.status_code == 200, readd.text[:800]
    assert readd.json()["check_state"] == "ready"


async def test_a_role_that_can_write_or_holds_a_listed_role_is_refused_naming_it(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    table = f"{ident(live_pg.schema)}.{ident('t')}"
    writer = await live_pg.role("live_rw", grants=["GRANT INSERT ON {table} TO {role}"])
    org, admin, refused = await _add(pg_served, mint_test_token, writer, "live-pg-rw")
    assert refused.status_code == 422, refused.text[:800]
    assert refused.json()["detail"]["reason"] == "checklist"
    assert _failing(refused) == [(7, "pg_write_privileges")]
    item = _item(refused, "pg_write_privileges")
    assert item["subject"] == f"INSERT on {live_pg.table}"
    assert item["statement"] == f"REVOKE INSERT ON {table} FROM {ident(writer['login'])};"
    assert writer["credential"] not in refused.text

    files = await live_pg.role("live_files", grants=["GRANT pg_read_server_files TO {role}"])
    body = {"org": org, **WHERE, **files}
    listed = await post(pg_served, admin, "live.source.add", body)
    assert listed.status_code == 422, listed.text[:800]
    assert _failing(listed) == [(6, "pg_listed_roles")]
    assert _item(listed, "pg_listed_roles")["subject"] == "pg_read_server_files"

    sources = await post(pg_served, admin, "live.source.list", {"org": org, "namespace": NS})
    assert sources.status_code == 200, sources.text[:800]
    assert sources.json()["sources"] == []
    assert await head(org, NS, NAME) is None


async def test_a_role_that_can_switch_to_another_role_is_refused(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    """A membership granted `WITH INHERIT FALSE` lends the login none of its privileges, so
    items 7 and 8 never see them, yet the login could `SET ROLE` to it inside a call's
    read-only transaction and read what it reads: item 6 refuses the switch."""
    schema = ident(live_pg.schema)
    other = f"live_other_{live_pg.suffix}"
    live_pg.roles.append(other)
    await live_pg.execute(
        f"CREATE TABLE {schema}.private (note text)",
        f"CREATE ROLE {ident(other)} NOLOGIN",
        f"GRANT USAGE ON SCHEMA {schema} TO {ident(other)}",
        f"GRANT SELECT ON {schema}.private TO {ident(other)}",
    )
    switcher = await live_pg.role(
        "live_switch", grants=[f"GRANT {ident(other)} TO {{role}} WITH INHERIT FALSE"]
    )
    org, _, refused = await _add(pg_served, mint_test_token, switcher, "live-pg-switch")
    assert refused.status_code == 422, refused.text[:800]
    assert _failing(refused) == [(6, "pg_listed_roles")]
    item = _item(refused, "pg_listed_roles")
    assert item["subject"] == other
    assert item["statement"] == f"REVOKE {ident(other)} FROM {ident(switcher['login'])};"
    assert await head(org, NS, NAME) is None


async def test_the_cli_names_the_write_privilege(
    pg_served: Any,
    live_pg: LivePg,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """`loom live source add --engine postgres` with a role that can write exits 1 and
    prints the failing item, the privilege and the statement that fixes it, as the Live
    tab shows them. The command runs in a thread, its requests answered by this process's
    router on this loop."""
    import httpx
    from loom import cli

    table = f"{ident(live_pg.schema)}.{ident('t')}"
    writer = await live_pg.role("live_rw", grants=["GRANT INSERT ON {table} TO {role}"])
    org = unique_org("live-pg-cli")
    loop = asyncio.get_running_loop()
    dropped = {"host", "content-length", "transfer-encoding"}

    def answer(request: httpx.Request) -> httpx.Response:
        sent = pg_served.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers={k: v for k, v in request.headers.items() if k.lower() not in dropped},
            timeout=60.0,
        )
        got = asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=120)
        kept = {"content-type": got.headers.get("content-type", "application/json")}
        return httpx.Response(got.status_code, content=got.content, headers=kept)

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(answer)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", token(mint_test_token, org, NS, "admin"))
    monkeypatch.setenv("LIVE_PG_PW", writer["credential"])
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    argv = [
        *("live", "source", "add", "--org", org, "--namespace", NS, "--name", NAME),
        *("--engine", "postgres", f"host={writer['host']}", f"port:={writer['port']}"),
        *("secure:=false", f"database={writer['database']}", f"login={writer['login']}"),
        f"objects:={json.dumps(writer['objects'])}",
        *("--credential-env", "LIVE_PG_PW"),
    ]
    capsys.readouterr()
    code = await asyncio.to_thread(cli.main, argv, "loom")
    printed = capsys.readouterr()
    assert code == 1, printed.err[:800]
    assert "failed: 7: The role can write." in printed.out
    assert f"INSERT on {live_pg.table}" in printed.out
    assert f"run: REVOKE INSERT ON {table} FROM {ident(writer['login'])};" in printed.out
    assert writer["credential"] not in printed.out + printed.err
    assert await head(org, NS, NAME) is None


async def test_a_column_grant_reads_the_table_and_describes_its_columns(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    """A grant on some columns of a registered table is a read, the least a role needs:
    the stored description names those columns alone."""
    reader = await live_pg.role(
        "live_cols", table_select=False, grants=["GRANT SELECT (id) ON {table} TO {role}"]
    )
    org, _, added = await _add(pg_served, mint_test_token, reader, "live-pg-cols")
    assert added.status_code == 200, added.text[:800]
    stored = await head(org, NS, NAME)
    assert stored is not None
    [described] = json.loads(stored["objects_json"])
    assert [c["name"] for c in described["columns"]] == ["id"]


async def test_role_without_connection_limit_refused(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    unlimited = await live_pg.role("live_nolimit", connection_limit=-1)
    org, _, refused = await _add(pg_served, mint_test_token, unlimited, "live-pg-nolimit")
    assert refused.status_code == 422, refused.text[:800]
    assert _failing(refused) == [(12, "pg_connection_limit")]
    item = _item(refused, "pg_connection_limit")
    assert (item["subject"], item["statement"]) == (
        "-1",
        f"ALTER ROLE {ident(unlimited['login'])} CONNECTION LIMIT 16;",
    )
    assert await head(org, NS, NAME) is None


async def test_a_named_operation_runs_with_typed_parameters(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    org, admin, _ = await _ready(pg_served, mint_test_token, live_pg, "live-pg-named")
    viewer = token(mint_test_token, org, NS, "viewer")
    [call] = await _ask(pg_served, viewer, org, {"op": f"{SOURCE}/by_id", "params": {"id": 2}})
    assert call["status"] == "ok", call
    assert call["columns"] == [["id", "int4"], ["note", "text"]]
    assert call["rows"] == [{"id": 2, "note": "second"}]

    # A type the database does not report is refused with its column; the approved spec
    # stays.
    stored = await head(org, NS, NAME)
    assert stored is not None
    refused = await _approve(pg_served, admin, org, _spec(live_pg, note_type="varchar"))
    assert refused.status_code == 422, refused.text[:800]
    assert refused.json()["detail"]["reason"] == "check_failed"
    [item] = refused.json()["detail"]["checks"]
    assert (item["code"], item["operation"]) == ("golden", "by_id")
    assert item["subject"] == "column note: the target reports text, the spec declares varchar"
    after = await head(org, NS, NAME)
    assert after is not None and after["active_spec"] == stored["active_spec"]


async def test_a_statement_followed_by_a_write_is_refused_and_the_table_is_unchanged(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.live.app import query
    from server.live.domain import sqltext

    org, admin, _ = await _ready(pg_served, mint_test_token, live_pg, "live-pg-write")
    await _ad_hoc_on(pg_served, admin, org, monkeypatch)
    viewer = token(mint_test_token, org, NS, "viewer")
    rows = f"SELECT count(*) FROM {ident(live_pg.schema)}.t"

    two = f"SELECT 1; DELETE FROM {live_pg.table}"
    [call] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": two})
    assert (call["status"], call["reason"]) == ("refused", "sql_refused")
    assert call["rewrite"]["rule"] == "multiple_statements"
    assert await live_pg.fetchval(rows) == 3

    # The guard bypassed: the database runs no second statement of a prepared one.
    def admitted(sql: str, row: Any, dialect: Any) -> sqltext.Lexed:
        return sqltext.Lexed(tokens=(), leading="select", target=None, statement=sql, body=sql)

    with monkeypatch.context() as bypass:
        bypass.setattr(query, "_checked", admitted)
        [call] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": two})
    assert (call["status"], call["reason"]) == ("unavailable", "upstream_error")
    assert await live_pg.fetchval(rows) == 3

    # A write inside a WITH passes the guard's text rules; the read-only transaction
    # refuses it.
    cte = f"WITH d AS (DELETE FROM {live_pg.table} RETURNING 1) SELECT count(*) AS n FROM d"
    [call] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": cte})
    assert (call["status"], call["reason"]) == ("unavailable", "upstream_error")
    assert call["rewrite"]["class"] == "access_denied"
    assert await live_pg.fetchval(rows) == 3


async def test_a_session_setting_or_lock_does_not_reach_the_next_call(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session parameter a call sets is back at the role's default for the next call. A
    session advisory lock outlives the call's rolled-back transaction: only the reset on
    release drops it. One connection serves every call."""
    org, admin, _ = await _ready(
        pg_served, mint_test_token, live_pg, "live-pg-session", limits={"max_in_flight": 1}
    )
    await _ad_hoc_on(pg_served, admin, org, monkeypatch)
    viewer = token(mint_test_token, org, NS, "viewer")
    setting = "SELECT set_config('work_mem', '77MB', false) AS v, pg_backend_pid() AS backend"
    reading = "SELECT current_setting('work_mem') AS v, pg_backend_pid() AS backend"

    [changed] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": setting})
    assert changed["status"] == "ok" and changed["rows"][0]["v"] == "77MB", changed
    [after] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": reading})
    assert after["status"] == "ok", after
    assert after["rows"] == [{"v": WORK_MEM, "backend": changed["rows"][0]["backend"]}]

    lock = "SELECT pg_try_advisory_lock(42) AS locked, pg_backend_pid() AS backend"
    held = (
        "SELECT count(*) AS held, pg_backend_pid() AS backend FROM pg_locks AS l "
        "WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid()"
    )

    [locked] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": lock})
    assert locked["status"] == "ok" and locked["rows"][0]["locked"] is True, locked
    [after] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": held})
    assert after["status"] == "ok", after
    assert after["rows"] == [{"held": 0, "backend": locked["rows"][0]["backend"]}]

    # Cut at its deadline while it sleeps holding the lock.
    sleeping = "SELECT pg_try_advisory_lock(42) AS locked, pg_sleep(30) AS slept"
    [cut] = await _ask(
        pg_served, viewer, org, {"source": SOURCE, "sql": sleeping}, deadline_ms=1000
    )
    assert (cut["status"], cut["reason"]) == ("cut_off", "deadline"), cut
    [after] = await _ask(pg_served, viewer, org, {"source": SOURCE, "sql": held})
    assert after["status"] == "ok", after
    assert after["rows"][0]["held"] == 0


async def _sessions(target: LivePg, login: str) -> int:
    return int(
        await target.fetchval(
            "SELECT count(*) FROM pg_stat_activity "
            f"WHERE usename = '{login}' AND application_name = 'loom-live'"
        )
    )


async def test_another_namespace_cannot_reach_the_registration(
    pg_served: Any, live_pg: LivePg, mint_test_token: Any
) -> None:
    org, _, role = await _ready(pg_served, mint_test_token, live_pg, "live-pg-reach")
    # The checklist's and the approval's own sessions are closed.
    await eventually(
        lambda: _closed(live_pg, role["login"]), description="the check sessions to end"
    )
    other = token(mint_test_token, org, "billing", "admin")
    [call] = await _ask(pg_served, other, org, {"op": f"{SOURCE}/by_id", "params": {"id": 1}})
    assert (call["status"], call["reason"]) == ("not_found", "unknown_operation")
    assert await _sessions(live_pg, role["login"]) == 0


async def _closed(target: LivePg, login: str) -> bool:
    return await _sessions(target, login) == 0


async def test_a_password_reaches_no_log_line(
    pg_served: Any,
    store: Any,
    live_pg: LivePg,
    ch_client: Any,
    mint_test_token: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from server.core.ch import own_write_reads

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("loom.handlers")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_kw: tracer)
    caplog.set_level(logging.DEBUG)

    role = await live_pg.role("live_canary")
    login = ident(role["login"])
    first, second = role["credential"], f"pw-{uuid.uuid4().hex}"
    org, admin, added = await _add(pg_served, mint_test_token, role, "live-pg-canary")
    assert added.status_code == 200, added.text[:800]
    await live_pg.execute(f"ALTER ROLE {login} PASSWORD '{second}'")
    rotated = await post(
        pg_served, admin, "live.source.rotate", {"org": org, **WHERE, "credential": second}
    )
    assert rotated.status_code == 200, rotated.text[:800]

    stored = await head(org, NS, NAME)
    assert stored is not None and stored["credential_enc"]
    for canary in (first, second):
        assert canary not in added.text + rotated.text
        assert canary not in str(stored["credential_enc"])
        with own_write_reads():
            assert_canary_absent(
                ch_client,
                canary,
                logs=caplog.records,
                spans=exporter.get_finished_spans(),
                allow=(),
            )
