"""Every /v1 answer says what it spent.

Diagnosis of a slow page started from trace queries every time; the
standard `Server-Timing` header puts the request's time, the handler's part of it,
ClickHouse time and bytes read, and pooled Postgres statements, into the network panel
the person reporting it already has open.

The two store parts, `ch` and `pg`, go to a request that reads the whole namespace. A
request that reads below it (a token pinned to a user, an `own_user` or `own_session`
scope, a scope that does not resolve) is answered with `app`, `handler` and `provider`
alone, and its ledger row keeps every figure. A request marked as one that touched a
mirror is answered with `app`, `handler` and `provider` alone, and its ledger row keeps
every figure. A request that holds its store parts back (it asked for rows its caller may
not be admitted to, or answered an id as missing) is answered with them alone, and its
ledger row keeps none of the figures the two parts would carry."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo, TokenError
from server.core import request_work
from server.core.errors import LoomServerError
from server.core.event_source import ARGS_WITHHELD, STORE_PARTS_WITHHELD
from server.identity.domain import read_scope
from server.operations.base import Role
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.nesting_transports import IDENT, probe, wire
from tests.unit.principals import principal


def test_app_time_alone_when_no_work_bag_is_bound() -> None:
    request_work._current.set(None)
    assert server_timing_header(123, narrowed=False) == "app;dur=123"


def test_the_handlers_part_follows_the_request_time() -> None:
    request_work._current.set(None)
    assert server_timing_header(123, 40, narrowed=False) == "app;dur=123, handler;dur=40"


def test_clickhouse_time_and_bytes_ride_when_statements_ran() -> None:
    bag = request_work.begin()
    bag.ch_statements, bag.ch_elapsed_ms, bag.ch_read_bytes = 3, 45.67, 12_300_000
    h = server_timing_header(200, narrowed=False)
    assert h.startswith('app;dur=200, ch;dur=45.7;desc="3 statements, 12.3 MB"')
    bag.ch_statements, bag.ch_read_bytes = 1, 512_000
    assert 'desc="1 statement, 512 kB"' in server_timing_header(7, narrowed=False)
    request_work._current.set(None)


def test_postgres_statements_ride_with_their_time() -> None:
    request_work.begin()
    request_work.note_pg_wait(4.0)  # the wait is on the ledger row, not in `pg`
    request_work.note_pg_statement(2.04)
    request_work.note_pg_statement(1.0)
    assert server_timing_header(5, narrowed=False) == 'app;dur=5, pg;dur=3.0;desc="2 statements"'
    request_work.begin()
    request_work.note_pg_statement(0.5)
    assert 'pg;dur=0.5;desc="1 statement"' in server_timing_header(5, narrowed=False)
    request_work._current.set(None)


def test_a_bag_with_no_statements_adds_nothing() -> None:
    request_work.begin()
    assert server_timing_header(9, narrowed=False) == "app;dur=9"
    request_work._current.set(None)


def test_the_endpoint_sets_server_timing() -> None:
    """The stamp of a successful answer sets `Server-Timing`, the one timing header."""
    from starlette.responses import Response

    from server.transport import http as http_mod

    request_work._current.set(None)
    r = Response()
    http_mod._stamp_timing(r, 42, narrowed=False)
    assert r.headers["Server-Timing"] == "app;dur=42" and "X-Server-Timing-Ms" not in r.headers


def test_a_stamp_that_names_no_scope_is_refused() -> None:
    """`narrowed` has no default on the header or its stamp: a call that leaves it out
    raises. A default put back on either fails here."""
    from starlette.responses import Response

    from server.transport import http as http_mod

    with pytest.raises(TypeError):
        server_timing_header(1)
    with pytest.raises(TypeError):
        http_mod._stamp_timing(Response(), 1)


def test_the_header_of_a_narrowed_request_keeps_the_provider_wait() -> None:
    """`narrowed` leaves out the two store parts and nothing else: the provider wait
    stays. A header that drops `provider` with them fails here."""
    bag = request_work.begin()
    bag.provider_wait_ms = 310.0
    bag.ch_statements, bag.ch_elapsed_ms, bag.ch_read_bytes = 1, 37.5, 48_200_000
    request_work.note_pg_statement(2.5)
    assert server_timing_header(400, 350, narrowed=True) == (
        "app;dur=400, handler;dur=350, provider;dur=310.0"
    )
    assert server_timing_header(400, 350, narrowed=False) == (
        "app;dur=400, handler;dur=350, provider;dur=310.0, "
        'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
    )
    request_work._current.set(None)


def test_the_header_of_a_request_that_touched_a_mirror_has_no_store_part() -> None:
    """A request marked as one that touched a mirror is answered with `app`, `handler`
    and `provider` alone, whatever its read scope. A header that does not read the mark
    of the bound bag fails here."""
    bag = request_work.begin()
    bag.provider_wait_ms = 310.0
    bag.ch_statements, bag.ch_elapsed_ms, bag.ch_read_bytes = 3, 37.5, 48_200_000
    request_work.note_pg_statement(2.5)
    assert request_work.mark_mirrored()
    for narrowed in (False, True):
        assert server_timing_header(400, 350, narrowed=narrowed) == (
            "app;dur=400, handler;dur=350, provider;dur=310.0"
        )
    request_work._current.set(None)


def test_a_request_whose_http_owner_is_marked_has_no_store_part() -> None:
    """A leg that bound a bag of its own marks that bag and the HTTP request's owner, not
    the bag the stamp reads: the header of a bag that carries no mark, under a marked
    owner, has no store part. A header that reads the bound bag's mark alone fails here."""
    with request_work.http_owner({}):
        request_work.begin()
        assert request_work.mark_mirrored()
        request_work.begin()
        request_work.note_ch_summary(dict(_SUMMARY))
        request_work.note_pg_statement(_PG_MS)
        assert not request_work.mirror_marked() and request_work.http_mirror_marked()
        assert server_timing_header(5, narrowed=False) == "app;dur=5"


@pytest.mark.parametrize("in_a_leg", [False, True])
def test_a_request_that_holds_its_store_parts_back_has_none(in_a_leg: bool) -> None:
    """Fails when an answer names what its statements read after the request looked for
    per-item decisions, in the call itself or in a leg with a bag of its own, or after it
    answered an id as missing: the bytes read tell a refused row from no row."""
    for hold in (request_work.withhold_store_parts, request_work.drop_row_namespace):
        with request_work.http_owner({}):
            request_work.begin()
            request_work.note_ch_summary(dict(_SUMMARY))
            request_work.note_pg_statement(_PG_MS)
            assert "ch;dur" in server_timing_header(5, narrowed=False)
            hold()
            if in_a_leg:
                request_work.begin()
                request_work.note_ch_summary(dict(_SUMMARY))
            assert server_timing_header(5, narrowed=False) == "app;dur=5"
            assert not request_work.mirror_marked()
        request_work._current.set(None)


def test_the_stamp_of_a_request_that_touched_a_mirror_sets_no_store_part() -> None:
    """The stamp both routes call (`POST /v1/{op}` and `/v1/me/*`) sets no store part on
    the answer of a marked request. A stamp that builds its header past the mark fails
    here."""
    from starlette.responses import Response

    from server.transport import http as http_mod

    request_work.begin()
    request_work.note_ch_summary(dict(_SUMMARY))
    request_work.note_pg_statement(_PG_MS)
    assert request_work.mark_mirrored()
    r = Response()
    http_mod._stamp_timing(r, 42, 30, narrowed=False)
    assert r.headers["Server-Timing"] == "app;dur=42, handler;dur=30"
    request_work._current.set(None)


def test_a_header_whose_mark_cannot_be_read_has_no_store_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mark is read before either store part is appended, so a header build that
    raises there answers the parts built so far, which hold no store part. A header that
    reads the mark after a store part, or not at all, fails here."""

    def _unreadable() -> bool:
        raise RuntimeError("the mark cannot be read")

    bag = request_work.begin()
    bag.provider_wait_ms = 310.0
    request_work.note_ch_summary(dict(_SUMMARY))
    request_work.note_pg_statement(_PG_MS)
    monkeypatch.setattr(request_work, "mirror_marked", _unreadable)
    assert server_timing_header(400, 350, narrowed=False) == (
        "app;dur=400, handler;dur=350, provider;dur=310.0"
    )
    request_work._current.set(None)


# The header's name as a string literal, in either quote and any case.
_HEADER_NAME = re.compile(r"""["']server-timing["']""", re.IGNORECASE)


def test_one_function_writes_the_timing_header() -> None:
    """`Server-Timing` is written in one place, the stamp that builds it with
    `server_timing_header`, which reads the request's mark and its read scope. The name
    stands as a string there and in the CORS list of exposed headers, which writes
    nothing. A second writer would read neither the mark nor the scope and fails here."""
    root = Path(__file__).resolve().parents[2]
    named = [
        (path.relative_to(root).as_posix(), line.strip())
        for path in sorted((root / "server").rglob("*.py"))
        for line in path.read_text(encoding="utf-8").splitlines()
        if _HEADER_NAME.search(line)
    ]
    assert named == [
        ("server/main.py", '"Server-Timing",'),
        ("server/transport/http.py", 'response.headers["Server-Timing"] = server_timing_header('),
    ]


# --- through the router --------------------------------------------------------------


def _token(**claims: str) -> AuthInfo:
    return principal(Role.VIEWER, org="o", namespaces=("n",), subject="alice", **claims)


# Bearer -> the token it verifies as.
_TOKENS = {
    "whole-namespace": _token(),
    "pinned": _token(read_user_id="u1"),
    "own-user": _token(read_scope="own_user"),
    "own-session": _token(read_scope="own_session"),
}
# What one ClickHouse statement of the probe's handler reports, and its Postgres statement.
_SUMMARY = {"read_rows": "1000000", "read_bytes": "48200000", "elapsed_ns": "37500000"}
_PG_MS = 2.5
_STORE_FIGURES = {
    "out_ch_statements": "1",
    "out_ch_read_rows": "1000000",
    "out_ch_read_bytes": "48200000",
    "out_ch_elapsed_ms": "37.5",
    "out_pg_statements": "1",
    "out_pg_elapsed_ms": "2.5",
    "out_pg_wait_ms": "0.0",
}


class _Plain(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


class _Scoped(_Plain):
    user_id: str | None = None
    session_id: str | None = None
    read_scope: str | None = None


class _Out(BaseModel):
    ok: bool = True


async def _two_stores(_inp: Any) -> _Out:
    """A handler that ran one ClickHouse statement and one Postgres statement."""
    request_work.note_ch_summary(dict(_SUMMARY))
    request_work.note_pg_statement(_PG_MS)
    return _Out()


def _metrics(header: str) -> list[str]:
    """The metric names of a `Server-Timing` header, in its order."""
    return re.findall(r"(?:^|, )([a-z]+);dur=", header)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[..., Any], list[Any]]:
    """Two probe reads behind the real router and the real read scope gate, one whose
    input names a user, a session and a read scope and one whose input names none, with
    each bearer verified as its made-up token: `send(bearer, **arguments)` answers the
    HTTP response, with no `Authorization` header when `bearer` is None, and the list
    holds the ledger rows as the transport builds them."""
    rows: list[Any] = []
    ops = {
        True: probe("test.timing_scoped", _Scoped, _Out, _two_stores, writes=False),
        False: probe("test.timing_plain", _Plain, _Out, _two_stores, writes=False),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)

    def _verify(bearer: str) -> AuthInfo:
        if bearer not in _TOKENS:
            raise TokenError("bad token")
        return _TOKENS[bearer]

    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    for op in ops.values():
        monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, op.name, "a probe: it reads no memory")

    def send(bearer: str | None, *, scoped: bool = True, **arguments: str) -> Any:
        return wired.http.post(
            f"/v1/{ops[scoped].name}",
            json={**IDENT, **arguments},
            headers={"Authorization": f"Bearer {bearer}"} if bearer is not None else {},
        )

    return send, rows


@pytest.mark.parametrize(
    ("bearer", "scoped", "arguments"),
    [
        pytest.param("pinned", True, {}, id="token-pinned-to-a-user"),
        pytest.param("own-user", True, {"user_id": "u1"}, id="own-user-token"),
        pytest.param(
            "own-session", True, {"user_id": "u1", "session_id": "s1"}, id="own-session-token"
        ),
        pytest.param(
            "whole-namespace",
            True,
            {"read_scope": "own_user", "user_id": "u1"},
            id="body-asks-own-user",
        ),
        pytest.param(
            "whole-namespace",
            True,
            {"read_scope": "own_session", "user_id": "u1", "session_id": "s1"},
            id="body-asks-own-session",
        ),
        pytest.param("own-user", False, {}, id="scope-that-does-not-resolve"),
    ],
)
def test_a_narrowed_requests_header_has_no_store_figures(
    served: tuple[Callable[..., Any], list[Any]],
    bearer: str,
    scoped: bool,
    arguments: dict[str, str],
) -> None:
    """A request that reads below the whole namespace is answered with `app` and
    `handler` alone, whether its token or its body narrows it, and when its scope does
    not resolve. A stamp that does not read the request's scope fails this."""
    send, _rows = served
    answer = send(bearer, scoped=scoped, **arguments)
    assert answer.status_code == 200, answer.text
    assert _metrics(answer.headers["Server-Timing"]) == ["app", "handler"]
    assert "desc=" not in answer.headers["Server-Timing"]


def test_a_whole_namespace_requests_header_keeps_its_store_figures(
    served: tuple[Callable[..., Any], list[Any]],
) -> None:
    """A request that reads the whole namespace is told what its statements read, whether
    its body names no scope or names `namespace`."""
    send, _rows = served
    for arguments in ({}, {"read_scope": "namespace"}, {"user_id": "u1"}):
        answer = send("whole-namespace", **arguments)
        assert answer.status_code == 200, answer.text
        timing = answer.headers["Server-Timing"]
        assert _metrics(timing) == ["app", "handler", "ch", "pg"]
        assert timing.endswith(
            'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
        )


def test_a_request_with_no_token_is_stamped_by_the_scope_its_body_asks(
    served: tuple[Callable[..., Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a server that verifies no token, a request sent with none reads the scope its
    body asks: one that narrows to a user is answered with `app` and `handler` alone, and
    the same request without the narrowing keeps `ch` and `pg`. A stamp that does not find
    the scope bound for a request with no token fails the first."""
    send, _rows = served
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: False)
    narrowed = send(None, read_scope="own_user", user_id="u1")
    assert narrowed.status_code == 200, narrowed.text
    assert _metrics(narrowed.headers["Server-Timing"]) == ["app", "handler"]
    assert "desc=" not in narrowed.headers["Server-Timing"]
    whole = send(None, user_id="u1")
    assert whole.status_code == 200, whole.text
    assert _metrics(whole.headers["Server-Timing"]) == ["app", "handler", "ch", "pg"]
    assert whole.headers["Server-Timing"].endswith(
        'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
    )


def _figures(row: Any) -> dict[str, str]:
    """The store figures of a ledger row's `args`, and its note that the request held its
    store parts back."""
    return {
        k: v
        for k, v in row.args.items()
        if k.startswith(("out_ch_", "out_pg_")) or k == STORE_PARTS_WITHHELD
    }


# What the row of a request that holds its store parts back keeps of its statements.
_HELD = {STORE_PARTS_WITHHELD: "true"}


@pytest.mark.parametrize("bearer", ["pinned", "whole-namespace"])
def test_the_ledger_row_of_a_narrowed_request_keeps_its_store_figures(
    served: tuple[Callable[..., Any], list[Any]], bearer: str
) -> None:
    """The row of a request holds every store figure of its statements, narrowed or not:
    what the header leaves out is still on the row an operator reads."""
    send, rows = served
    assert send(bearer).status_code == 200
    (row,) = [r for r in rows if r.operation == "test.timing_scoped"]
    assert _figures(row) == _STORE_FIGURES


def _held(hold: Callable[[], None]) -> Callable[[Any], Any]:
    """A handler that runs `_two_stores`' statements, waits for a pooled connection and
    has a statement refused OVERLOADED, then holds the store parts back."""

    async def handler(inp: Any) -> _Out:
        out = await _two_stores(inp)
        request_work.note_pg_wait(_PG_MS)
        request_work.note_ch_refused()
        hold()
        return out

    return handler


@pytest.mark.parametrize(
    "hold",
    [request_work.withhold_store_parts, request_work.drop_row_namespace],
    ids=["withheld", "id-answered-missing"],
)
def test_the_ledger_row_of_a_request_that_holds_its_store_parts_back_has_none(
    monkeypatch: pytest.MonkeyPatch, hold: Callable[[], None]
) -> None:
    """A request that asked for rows its caller may not be admitted to, or answered an id
    as missing, writes its row with none of the figures its header leaves out, nor its
    wait for a pooled connection or its refused statements, which grow with the
    statements, over either transport: a namespace's admin reads the row
    (`erasure.export`) and may not be admitted to the rows those bytes count. The row says
    it held them back, so `cost.summary` counts its compute for an org admin alone. A
    request that holds nothing back keeps every figure and carries no such note, beside a
    held one in the same MCP batch too. A row built from the bag whatever it held back
    fails the first."""
    rows: list[Any] = []
    held = probe("test.timing_held", _Plain, _Out, _held(hold), writes=False)
    plain = probe("test.timing_plain", _Plain, _Out, _two_stores, writes=False)
    wired = wire(monkeypatch, [held, plain], rows)

    def figures(name: str) -> dict[str, str]:
        (row,) = [r for r in rows if r.operation == name]
        rows.remove(row)
        return _figures(row)

    answer = wired.post(held, IDENT)
    assert answer.status_code == 200, answer.text
    assert _metrics(answer.headers["Server-Timing"]) == ["app", "handler"]
    assert figures(held.name) == _HELD
    answer = wired.post(plain, IDENT)
    assert answer.status_code == 200, answer.text
    assert _metrics(answer.headers["Server-Timing"]) == ["app", "handler", "ch", "pg"]
    assert figures(plain.name) == _STORE_FIGURES
    assert wired.call(held, IDENT)["isError"] is False
    assert figures(held.name) == _HELD
    batch = wired.frames(held, IDENT, batch=True, beside=(plain, IDENT))
    assert batch.status_code == 200, batch.text
    assert figures(held.name) == _HELD
    assert figures(plain.name) == _STORE_FIGURES


def test_the_payload_free_row_of_a_held_request_has_no_store_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held request that also acted on a labelled row writes the payload-free row, which
    keeps the numeric work of a request (`private_work_columns`): its arguments are
    withheld, and it keeps none of the store figures either, only its note that it held
    them back. A payload-free row that keeps the bag's figures whatever it held back, or
    drops the note, fails this."""
    rows: list[Any] = []
    hold = _held(request_work.withhold_store_parts)

    async def labelled(inp: Any) -> _Out:
        request_work.note_labelled_row()
        return await hold(inp)

    held = probe("test.timing_held_labelled", _Plain, _Out, labelled, writes=False)
    wired = wire(monkeypatch, [held], rows)
    answer = wired.post(held, IDENT)
    assert answer.status_code == 200, answer.text
    assert _metrics(answer.headers["Server-Timing"]) == ["app", "handler"]
    (row,) = [r for r in rows if r.operation == held.name]
    assert row.args[ARGS_WITHHELD] == "true"
    assert _figures(row) == _HELD


@pytest.mark.parametrize(
    "error",
    [LoomServerError("held and refused"), RuntimeError("held and broken")],
    ids=["loom-error", "unexpected-error"],
)
def test_a_held_request_that_fails_files_its_row_with_the_note(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A handler that holds its store parts back and then raises files a failed row that
    keeps none of the store figures and says it held them back, over HTTP and over MCP,
    so `cost.summary` leaves its compute out for a caller who is no org admin. An error
    branch that builds its row without the bag's columns fails this."""
    rows: list[Any] = []
    hold = _held(request_work.withhold_store_parts)

    async def failing(inp: Any) -> _Out:
        await hold(inp)
        raise error

    held = probe("test.timing_held_failing", _Plain, _Out, failing, writes=False)
    wired = wire(monkeypatch, [held], rows)

    def failed_row() -> Any:
        (row,) = [r for r in rows if r.operation == held.name]
        rows.remove(row)
        return row

    answer = wired.post(held, IDENT)
    assert answer.status_code >= 400, answer.text
    row = failed_row()
    assert (row.success, _figures(row)) == (False, _HELD)
    frame = wired.frame(held, IDENT)
    assert "error" in frame or frame["result"]["isError"] is True, frame
    row = failed_row()
    assert (row.success, _figures(row)) == (False, _HELD)


def _cut_off(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    *,
    held: bool,
    marked: bool = False,
    earlier_entry_held: bool = False,
) -> list[Any]:
    """The rows `required_call_exit` files for a call that raises `error`, having held its
    store parts back or not, marked or not, and as an MCP batch's entry after one that held
    its store parts back (`earlier_entry_held`) or alone; `error` escapes unchanged."""
    from server.observability import ledger

    rows: list[Any] = []
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    if marked:
        # The marked capture's row: counted, not delivered through the required tail.
        monkeypatch.setattr(ledger, "emit_agent_event", lambda **kw: rows.append(kw))

    async def call() -> None:
        with request_work.http_owner({}):
            if earlier_entry_held:
                # The batch's earlier entry: its hold reaches the request's owner bag too.
                request_work.begin()
                request_work.withhold_store_parts()
            bag = request_work.begin()  # this entry's own, as `begin_call` binds it
            bag.mirror_marked = marked
            if held:
                request_work.withhold_store_parts()
            with ledger.required_call_exit(
                op_name="memory.instructions",
                identity={
                    "org": "o",
                    "namespace": "n",
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                },
                request_id="req-cut",
                run_id="",
                transport="mcp",
            ):
                raise error

    with pytest.raises(type(error)):
        asyncio.run(call())
    return rows


def test_a_held_call_cut_off_files_its_interrupted_row_with_the_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held call cancelled mid-way (a server shutdown past its grace, as no client can
    cancel a handler) files a failed `REQUEST_INTERRUPTED` row that carries the note, so
    its statements stay out of a viewer's compute. A call that raises an error files none
    here, as its transport files its row; one that held nothing back files none either. A
    cut-off path that leaves the held row unwritten fails the first case."""
    (row,) = _cut_off(monkeypatch, asyncio.CancelledError(), held=True)
    assert (row.operation, row.request_id) == ("memory.instructions", "req-cut")
    assert (row.success, row.error_code, _figures(row)) == (False, "REQUEST_INTERRUPTED", _HELD)
    assert _cut_off(monkeypatch, RuntimeError("raised"), held=True) == []
    assert _cut_off(monkeypatch, asyncio.CancelledError(), held=False) == []


def test_a_plain_batch_entry_cut_off_after_a_held_one_files_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An MCP batch shares one owner bag across its entries, so an earlier entry's hold
    marks the request's. A later entry that held nothing back and is cut off files no
    `REQUEST_INTERRUPTED` row; one that held its own files it, with the note. A check that
    reads the request's flag files a row for the plain entry."""
    cut = asyncio.CancelledError()
    assert _cut_off(monkeypatch, cut, held=False, earlier_entry_held=True) == []
    (row,) = _cut_off(monkeypatch, cut, held=True, earlier_entry_held=True)
    assert (row.error_code, _figures(row)) == ("REQUEST_INTERRUPTED", _HELD)


def test_a_marked_held_call_cut_off_files_one_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A marked call's interrupted row is the marked capture's, held or not: the held call's
    own capture adds none."""
    (row,) = _cut_off(monkeypatch, asyncio.CancelledError(), held=True, marked=True)
    assert (row["error_code"], row["request_id"]) == ("REQUEST_INTERRUPTED", "req-cut")
