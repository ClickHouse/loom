"""R37: a fenced write follows a redirect only where the method and body are sent again
(reviews 4988411463, 4988419112); one key check before either store is reached (4988411465);
a document over the form field limit goes as an external table (4988427136, 4988545859); and
the refusal path of `create` is tried (4988546242)."""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from yarl import URL

from server.core import ch, pg
from server.core import control_state as cs
from server.core.errors import BackendUnavailableError, LoomServerError


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status


class _Session:
    def __init__(self) -> None:
        self.trace_configs: list[aiohttp.TraceConfig] = []


class _Driver:
    def __init__(self) -> None:
        self._backend = type("B", (), {"session": _Session(), "_new_session": _Session})()


async def _redirect(session: _Session, status: int) -> None:
    """What aiohttp does on a redirect's answer: every trace config's on_request_redirect."""
    params = aiohttp.TraceRequestRedirectParams("POST", URL("http://h/"), {}, _Resp(status))  # type: ignore[arg-type]
    for trace in session.trace_configs:
        for cb in trace.on_request_redirect:
            await cb(session, object(), params)


def _hooked() -> _Driver:
    d = _Driver()
    ch._install_send_fence(d)
    return d


@pytest.mark.parametrize("status", [301, 302, 303])
async def test_a_fenced_write_refuses_a_redirect_that_turns_it_into_a_get(status: int) -> None:
    d = _hooked()
    ran: list[int] = []
    with ch.checked_attempts(lambda: ran.append(1)), ch._wire_fence(d):
        with pytest.raises(ch.WriteRedirectRefused, match=f"HTTP {status}"):
            await _redirect(d._backend.session, status)
    assert not ran, "refused on the status before any other check"
    assert issubclass(ch.WriteRedirectRefused, BackendUnavailableError)


@pytest.mark.parametrize("status", [307, 308])
async def test_a_fenced_write_follows_a_redirect_that_sends_it_again_and_checks_the_lease(
    status: int,
) -> None:
    d = _hooked()
    ran: list[int] = []

    def check() -> None:
        ran.append(1)
        if len(ran) > 1:
            raise LoomServerError("lease moved")

    with ch.checked_attempts(check), ch._wire_fence(d):
        await _redirect(d._backend.session, status)
        with pytest.raises(LoomServerError, match="lease moved"):
            await _redirect(d._backend.session, status)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_statement_that_is_not_a_fenced_write_follows_every_redirect(status: int) -> None:
    d = _hooked()
    await _redirect(d._backend.session, status)  # a read, or a write outside a checked block
    with ch.checked_attempts(lambda: None):
        await _redirect(d._backend.session, status)  # in a block, but no write armed the hook


@pytest.mark.parametrize(
    ("key", "why"),
    [
        ("cs:before\x00after", "NUL"),
        ("cs:a" + chr(0xD800) + "b", "lone surrogate"),
        ("k" * (cs.MAX_KEY_BYTES + 1), "longer than"),
        ("é" * (cs.MAX_KEY_BYTES // 2 + 1), "longer than"),
    ],
)
def test_a_key_one_store_refuses_is_refused_before_either_is_reached(key: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        cs.check_key(key)


@pytest.mark.parametrize(
    "key", ["", "cs:a\x01b\n", "a/b/../c", "k" * cs.MAX_KEY_BYTES, "é" * (cs.MAX_KEY_BYTES // 2)]
)
def test_what_both_stores_take_alike_is_taken(key: str) -> None:
    cs.check_key(key)


class _Mute:
    """A client that fails the test if a statement reaches it."""

    async def execute(self, *a: Any, **k: Any) -> None:
        raise AssertionError(f"sent {a[0]!r}")

    async def query_one(self, *a: Any, **k: Any) -> Any:
        raise AssertionError(f"read {a[0]!r}")

    async def query_all(self, *a: Any, **k: Any) -> Any:
        raise AssertionError(f"read {a[0]!r}")


async def _every_call(store: Any, key: str) -> list[str]:
    done = []
    calls = {
        "read": lambda: store.read(key),
        "read_prefix": lambda: store.read_prefix(key),
        "read_prefix after": lambda: store.read_prefix("p", after_key=key),
        "create": lambda: store.create(key, {"n": 1}),
        "cas": lambda: store.cas(key, 1, "g", {"n": 1}),
        "delete_if": lambda: store.delete_if(key, 1, "g"),
    }
    for name, call in calls.items():
        with pytest.raises(ValueError, match="NUL"):
            await call()
        done.append(name)
    return done


async def test_a_key_with_a_nul_reaches_neither_the_keeper_map_client_nor_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.pg_control_state import PgControlState

    key = "cs:before\x00after"
    keeper = await _every_call(cs.KeeperControlState(_Mute()), key)

    async def no_pg(*a: Any, **k: Any) -> Any:
        raise AssertionError(f"postgres reached: {a[0]!r}")

    monkeypatch.setattr(pg, "fetchrow", no_pg)
    monkeypatch.setattr(pg, "fetch", no_pg)
    postgres = await _every_call(PgControlState(), key)
    assert keeper == postgres and len(keeper) == 6


class _Sent:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.rows = rows or []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        self.sent.append((sql, dict(params or {}), kw))

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.rows.pop(0) if self.rows else None


def _row(key: str, rev: int, gen: str, by: str, body: str) -> dict[str, Any]:
    return {"key": key, "rev": rev, "gen": gen, "by": by, "body": body}


@pytest.mark.parametrize("size", [cs.DOC_INLINE_BYTES - 40, cs.DOC_INLINE_BYTES - 20])
async def test_a_document_up_to_the_inline_bound_is_bound_as_a_value(size: int) -> None:
    body = {"x": "a" * (size - 8)}
    text = cs._body_text(body)
    assert len(text) <= cs.DOC_INLINE_BYTES
    ch_ = _Sent()
    assert await cs.KeeperControlState(ch_).create("f:k", body) == 1
    sql, params, extra = ch_.sent[0]
    assert sql == cs.INSERT and params["body"] == text and extra == {}


@pytest.mark.parametrize(
    "body",
    [
        {"x": "a" * 134_000},
        {"x": "\U0001f600" * 15_000},
        {"x": "a" * (cs.DOC_INLINE_BYTES + 1)},
    ],
    ids=["134000-ascii", "15000-emoji", "one-past-the-bound"],
)
async def test_a_larger_document_goes_as_an_external_table_in_the_same_write(
    body: dict[str, Any],
) -> None:
    text = cs._body_text(body)
    assert len(text) > cs.DOC_INLINE_BYTES
    # create
    c = _Sent()
    assert await cs.KeeperControlState(c).create("f:k", body) == 1
    sql, params, extra = c.sent[0]
    assert sql == cs.INSERT_DOC and "body" not in params
    (file,) = extra["external_data"].files
    assert (file.name, file.fmt, file.data) == ("control_doc", "RawBLOB", text.encode())
    # compare-and-set: the same WHERE on rev and gen, the document from the table
    c = _Sent([_row("f:k", 2, "g1", "n", "{}")])
    await cs.KeeperControlState(c).cas("f:k", 1, "g1", body)
    sql, params, extra = c.sent[0]
    assert sql == cs.UPDATE_DOC and (params["rev"], params["gen"]) == (1, "g1")
    assert "body" not in params and "WHERE key = {key:String} AND rev = {rev:UInt64}" in sql
    assert extra["external_data"].files[0].data == text.encode()
    # revive of a tombstone
    c = _Sent([_row("f:k", 4, "g0", "n", cs.TOMBSTONE_JSON), _row("f:k", 5, "x", "y", text)])
    await cs.KeeperControlState(c).create("f:k", body)
    sql, params, extra = c.sent[0]
    assert sql == cs.REVIVE_DOC and params["old_gen"] == "g0" and params["rev"] == 4
    assert extra["external_data"].files[0].data == text.encode()


def test_the_document_statements_keep_the_conditional_write_of_the_bound_ones() -> None:
    """The `_DOC` statements are the bound ones with the body read from `control_doc`."""
    assert cs.UPDATE_DOC.replace("(SELECT body FROM control_doc)", "{body:String}") == cs.UPDATE
    assert cs.REVIVE_DOC.replace("(SELECT body FROM control_doc)", "{body:String}") == cs.REVIVE
    assert "FROM control_doc" in cs.INSERT_DOC and "keeper_map_strict_mode = 1" in cs.INSERT_DOC
    assert "insert_keeper_max_retries = 0" in cs.INSERT_DOC and "async_insert = 0" in cs.INSERT_DOC
