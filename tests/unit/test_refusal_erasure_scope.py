"""An unfinished erasure holds back only the intake it may reach.

A namespace erasure waits out writes to its own namespaces: its policy read, its Postgres
locks and its ClickHouse stripes name that scope. A user erasure's policy read and
ClickHouse stripes hold the whole organization, since its refusals also bind writers its
capture finds only as it runs (`erased_identity`); a page of its Postgres step holds back
only the writes of its user and of the namespaces of its cut. A user erasure's status step
writes past that erasure and the erasures of other users than the rows' (`within_erasure`).

An erasure left waiting for `loom reconcile` refuses the intake it may reach until its row
is written as completed (`ledger.end_waits`), which a later erasure of the same stored scope
does for the waiting rows `ledger.waiting` returns: the same org and scope, requested no
later than it. A reconcile leaves such a row from the entry of a user or namespace erasure
it holds back where `ledger.live_rows` finds the ledger holds none (`replay.leave_waiting`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from server.core import naming, pg
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, ValidationError
from server.erasure.app import owner_notices, replay
from server.erasure.domain import owner_notices as notice_records
from server.erasure.domain import scopes
from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON
from server.erasure.domain.owner_notices import NoticeRecord
from server.erasure.store import ledger
from server.memory.store import refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_ROW = refusals.content_policy_row(
    {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"},
    "User drinks green tea.",
)


class _Ledger:
    """A Postgres connection whose policy read lists the given unfinished erasures and
    no refusal scope that holds a row, so a check sends no other statement. The read
    must bind both names the keys of the write's namespace are held under for the refusal
    scopes ($2), whichever one its row is stored in, and their target for the ledger leg
    ($7)."""

    def __init__(self, *erasures: tuple[str, str]) -> None:
        self.erasures = erasures

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.erasure_ledger" in sql and "LIMIT $6" in sql
        assert "CASE scope_type WHEN 'namespace' THEN scope_value = $7" in sql
        assert args[:3] == ("o", ["n", _SHADOW], ["u"]) and args[5] == refusals._ERASURE_ROWS
        assert args[6] == "n"
        return [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]


@pytest.mark.parametrize(
    ("erasures", "waits"),
    [
        ([], False),
        ([("namespace", "other")], False),
        ([("namespace_list", '["other"]')], False),
        ([("namespace", "n")], True),
        ([("namespace_list", '{"namespaces": ["other", "n"]}')], True),
        ([("user_id", "someone-else")], True),
        ([("namespace_list", "[")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
async def test_the_postgres_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    erasures: list[tuple[str, str]], waits: bool
) -> None:
    conn = _Ledger(*erasures)
    if waits:
        # Its own class: a sender holds back only that scope and counts no attempt.
        with pytest.raises(
            refusals.ErasureUnfinished, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_postgres(conn, [_ROW])
    else:
        await refusals.check_postgres(conn, [_ROW])


@pytest.mark.parametrize(
    ("erasures", "whole"),
    [
        ([("session", '{"namespace": "n", "session_id": "s1"}')], False),
        ([("session", '{"namespace": "n", "session_id": "s1"}'), ("namespace", "n")], True),
        ([("user_id", "someone-else")], True),
        ([("session", "{")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
def test_only_session_erasures_refuse_part_of_a_namespace(
    erasures: list[tuple[str, str]], whole: bool
) -> None:
    """A readable session scope reaches only its own session's rows, so a sender may send
    the namespace's other sessions; any other refusal, a full page included, holds back
    every row of the namespace."""
    rows = [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in erasures]
    with pytest.raises(refusals.ErasureUnfinished) as refused:
        refusals._wait_for_erasures(rows, "n", "x", frozenset({"s1", "s2"}))
    assert refused.value.whole_namespace is whole


def test_a_step_of_an_erasure_waits_for_erasures_that_may_reach_its_rows() -> None:
    """Inside `within_erasure`, a user erasure's step writes status-only versions of user
    x's rows past its own erasure and the erasures of users other than x: two such steps
    never wait on each other. An erasure of x, of the namespace, or a full page still
    holds it back."""

    def erasure(scope_type: str, value: str) -> dict[str, Any]:
        return {"units": -1, "erasure_type": scope_type, "erasure_value": value}

    def waits(rows: list[dict[str, Any]], user_id: str = "x") -> bool:
        try:
            refusals._wait_for_erasures(rows, "n", user_id, frozenset())
        except refusals.ErasureUnfinished:
            return True
        return False

    own, other = erasure("user_id", "u"), erasure("user_id", "v")
    assert waits([own]) and waits([other])
    with refusals.within_erasure("user_id", "u"):
        assert not waits([own, other])
        assert not waits([own], user_id="u")
        assert waits([own, other], user_id="v")
        assert waits([own, erasure("namespace", "n")])
        page = [own] + [
            erasure("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS - 1)
        ]
        assert waits(page)
    # Outside it again, every erasure that may reach the rows holds the write back.
    assert waits([own]) and waits([other])


# ---- a write stored in a derived shadow waits for an erasure of its target ----

_SHADOW = naming.shadow_of("n")
_ERASURES_OF_N = [
    ("namespace", "n", True),
    ("namespace_list", '["other", "n"]', True),
    ("session", '{"namespace": "n", "session_id": "s1"}', True),
    ("session", '{"namespace": "n", "session_id": "s2"}', False),
    ("namespace", "other", False),
    ("namespace_list", '["other"]', False),
]


def _shadow_row() -> dict[str, Any]:
    """A labelled write of user `u`'s session `s1` into `n`, stored in its derived shadow."""
    identity = {
        "org": "o",
        "namespace": _SHADOW,
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "memory_key": "k",
    }
    return refusals.content_policy_row(identity, "User drinks green tea.")


@pytest.mark.parametrize(("scope_type", "scope_value", "covers"), _ERASURES_OF_N)
def test_an_erasure_of_a_namespace_reaches_the_intake_its_derived_shadow_stores(
    scope_type: str, scope_value: str, covers: bool
) -> None:
    """A namespace erasure erases its shadow with it (`saga_steps.erased_scope`), and a
    session erasure the session's turns under both names, so each reaches a write stored
    in the shadow as one stored in its target."""
    assert scopes.may_cover_intake(scope_type, scope_value, _SHADOW, {"s1"}) is covers


@pytest.mark.parametrize(("scope_type", "scope_value", "waits"), _ERASURES_OF_N)
async def test_the_postgres_policy_read_holds_back_a_shadow_write_while_its_target_is_erased(
    scope_type: str, scope_value: str, waits: bool
) -> None:
    """The ledger leg binds the shadow's target beside the names the refusal scopes read,
    and the wait judges the listed erasures by the target."""
    conn = _Ledger((scope_type, scope_value))
    if waits:
        with pytest.raises(refusals.ErasureUnfinished):
            await refusals.check_postgres(conn, [_shadow_row()])
    else:
        await refusals.check_postgres(conn, [_shadow_row()])


class _Locks:
    """Records each statement: a lock as its function and scope, a try of several names
    as its function and their scopes, a SET as itself. The scope `refuse` is held: a try
    that names it answers False, and a lock of it raises the driver's 55P03, as a
    lock_timeout does."""

    def __init__(self, refuse: str | None = None) -> None:
        self.taken: list[tuple[str, Any] | str] = []
        self.refuse = refuse

    async def execute(self, sql: str, name: str | None = None) -> None:
        if name is None:
            self.taken.append(sql)
            return
        if name == self.refuse:
            raise asyncpg.exceptions.LockNotAvailableError(
                "canceling statement due to lock timeout"
            )
        self.taken.append((_function(sql), name))

    async def fetchval(self, sql: str, names: list[str]) -> bool:
        assert sql == refusals._TRY_SHARED
        self.taken.append((_TRY, names))
        return self.refuse not in names


def _function(sql: str) -> str:
    return sql.removeprefix("SELECT ").split("(", 1)[0]


_SHARED, _EXCLUSIVE = "pg_advisory_xact_lock_shared", "pg_advisory_xact_lock"
_TRY = "pg_try_advisory_xact_lock_shared"


async def test_a_namespace_erasure_shares_the_organization_lock_and_holds_its_namespaces() -> None:
    """An erasure sets no lock_timeout: it waits on its own connection for as long as the
    writers ahead of it take."""
    conn = _Locks()
    await refusals.lock_erasure(conn, "o")
    await refusals.lock_namespaces(conn, "o", ["n2", "n1", "n2"])
    assert conn.taken == [
        (_SHARED, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope("namespace", "o", "n1")),
        (_EXCLUSIVE, refusals._scope("namespace", "o", "n2")),
    ]


async def test_a_user_erasure_holds_the_organization_and_its_users_erasure_lock() -> None:
    conn = _Locks()
    await refusals.lock_erasure(conn, "o", "u")
    assert conn.taken == [
        (_EXCLUSIVE, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope("user_erasure", "o", "u")),
    ]


@pytest.mark.parametrize(("forgetting", "user_lock"), [(False, _SHARED), (True, _EXCLUSIVE)])
async def test_a_writer_tries_its_namespace_and_user_erasure_locks_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, forgetting: bool, user_lock: str
) -> None:
    """Only an erasure takes the namespace or `user_erasure` lock exclusively, so a writer
    only tries them, never the organization's, and waits for its user lock under the
    commit's bound."""
    monkeypatch.setattr(pg.settings, "pg_commit_lock_timeout_ms", 1234)
    conn = _Locks()
    other = {**_ROW, "namespace": "m", "user_id": "v"}
    await refusals.lock_postgres(conn, [_ROW, other, _ROW], forgetting=forgetting)
    # The namespace lock of both names each row's key is held under.
    scopes = [
        ("namespace", "m"),
        ("namespace", "m~derived"),
        ("namespace", "n"),
        ("namespace", "n~derived"),
        ("user_erasure", "u"),
        ("user_erasure", "v"),
    ]
    tried = sorted(refusals._scope(kind, "o", value) for kind, value in scopes)
    assert conn.taken == [
        (_TRY, tried),
        "SET LOCAL lock_timeout = 1234",
        (user_lock, refusals._scope("user_id", "o", "u")),
        (user_lock, refusals._scope("user_id", "o", "v")),
    ]


async def test_a_writer_of_no_row_tries_no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bool_and` over no row is NULL, which would read as a refusal."""
    monkeypatch.setattr(pg.settings, "pg_commit_lock_timeout_ms", 1234)
    conn = _Locks()
    await refusals.lock_postgres(conn, [])
    assert conn.taken == ["SET LOCAL lock_timeout = 1234"]


@pytest.mark.parametrize(("kind", "value"), [("namespace", "n"), ("user_erasure", "u")])
async def test_a_writer_an_erasure_holds_back_is_refused_at_once(kind: str, value: str) -> None:
    conn = _Locks(refuse=refusals._scope(kind, "o", value))
    with pytest.raises(refusals.RefusalLocked) as raised:
        await refusals.lock_postgres(conn, [_ROW])
    error = raised.value
    assert isinstance(error, pg.PostgresUnavailableError)
    assert (error.code, error.status_code, error.extra["retry_after_s"]) == (
        "POSTGRES_UNAVAILABLE",
        503,
        1,
    )


async def test_a_user_lock_wait_that_times_out_is_not_an_erasure_refusal() -> None:
    """The user lock is waited for under the commit's bound: running past it is the
    plain error, as a statement timeout is."""
    conn = _Locks(refuse=refusals._scope("user_id", "o", "u"))
    with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
        await refusals.lock_postgres(conn, [_ROW])


class _Waits(Exception):
    """A lock the session would queue for."""


class _Advisory:
    """Transaction advisory locks shared by sessions, with Postgres's conflicts: a shared
    lock conflicts with another session's exclusive one, an exclusive lock with any."""

    def __init__(self) -> None:
        self.held: dict[str, dict[object, bool]] = {}

    def take(self, session: object, name: str, *, exclusive: bool) -> bool:
        holders = self.held.setdefault(name, {})
        if any(s is not session and (x or exclusive) for s, x in holders.items()):
            return False
        holders[session] = holders.get(session, False) or exclusive
        return True

    def end(self, *sessions: object) -> None:
        for holders in self.held.values():
            for session in sessions:
                holders.pop(session, None)


class _Session:
    """One transaction on `_Advisory`: a try answers whether it took every name; a lock
    that would queue raises `_Waits`."""

    def __init__(self, locks: _Advisory) -> None:
        self.locks = locks

    async def execute(self, sql: str, name: str | None = None) -> None:
        if name is not None and not self.locks.take(
            self, name, exclusive=_function(sql) == _EXCLUSIVE
        ):
            raise _Waits(name)

    async def fetchval(self, sql: str, names: list[str]) -> bool:
        assert sql == refusals._TRY_SHARED
        # Every name is tried, as bool_and over the rows does.
        return all([self.locks.take(self, name, exclusive=False) for name in names])


def _write(namespace: str, user: str) -> dict[str, Any]:
    return {**_ROW, "namespace": namespace, "user_id": user}


async def test_a_user_erasure_page_refuses_only_its_users_and_its_cuts_writes() -> None:
    """A page holding the user's locks and its cut's namespace: another user's write to
    another namespace of the organization goes on; a write of the erased user anywhere,
    and any write to a namespace of the cut, is refused at once."""
    locks = _Advisory()
    page = _Session(locks)
    await refusals.lock_erasure(page, "o", "u")
    await refusals.lock_namespaces(page, "o", ["cut"])
    await refusals.lock_postgres(_Session(locks), [_write("elsewhere", "v")])
    for refused in (_write("elsewhere", "u"), _write("cut", "v"), _write("cut", "-")):
        with pytest.raises(refusals.RefusalLocked):
            await refusals.lock_postgres(_Session(locks), [refused])
    # Another organization's erasure is not ordered behind it.
    await refusals.lock_erasure(_Session(locks), "other", "u")


async def test_the_erasure_pages_of_an_organization_order_on_its_lock() -> None:
    """Namespace pages share the organization's lock and a user page holds it exclusively,
    so no other erasure removes rows of a user page's cut between the cut's read and its
    namespace locks."""
    locks = _Advisory()
    namespace_pages = [_Session(locks), _Session(locks)]
    for namespace_page in namespace_pages:
        await refusals.lock_erasure(namespace_page, "o")
    with pytest.raises(_Waits):
        await refusals.lock_erasure(_Session(locks), "o", "u")
    locks.end(*namespace_pages)
    await refusals.lock_erasure(_Session(locks), "o", "u")
    for user in (None, "v"):
        with pytest.raises(_Waits):
            await refusals.lock_erasure(_Session(locks), "o", user)


def _stripes(kind: str, value: str) -> set[str]:
    return {refusals._name(refusals._scope(kind, "o", value), n) for n in range(refusals._STRIPES)}


def _gate(kind: str, value: str) -> str:
    return refusals._gate(refusals._scope(kind, "o", value))


def test_an_erasure_takes_every_stripe_of_its_scope_and_a_user_erasure_the_organizations() -> None:
    namespace = refusals.erasure_fence("o", "namespace", "n")
    assert set(namespace.names) == _stripes("namespace", "n")
    assert namespace.gates == (_gate("namespace", "n"),) and namespace.slots == ()
    user = refusals.erasure_fence("o", "user_id", "u")
    assert set(user.names) == _stripes("user_id", "u") | _stripes("org", "")
    assert set(user.gates) == {_gate("user_id", "u"), _gate("org", "")}
    # A writer takes one stripe, any one, of its namespace and its derived shadow, its user
    # and the organization: each erasure that may reach it holds every stripe of one of
    # them.
    writer = [set(group.slots) for group in refusals.fence_slots([_ROW])]
    shadow = refusals.erasure_fence("o", "namespace", _SHADOW)
    assert writer == [
        _stripes("namespace", "n"),
        _stripes("namespace", _SHADOW),
        _stripes("org", ""),
        _stripes("user_id", "u"),
    ]
    assert writer[0] <= set(namespace.names) and writer[1] <= set(shadow.names)
    assert writer[2] | writer[3] <= set(user.names)
    other = set(refusals.erasure_fence("o", "namespace", "other").names)
    assert not any(group & other for group in writer)


@pytest.mark.parametrize(("user", "whole"), [("u", "user_id"), ("-", "namespace")])
def test_a_forget_takes_every_stripe_of_one_scope_its_writers_share(user: str, whole: str) -> None:
    """A forget's refusal binds the writes of its namespace, under both names its keys are
    held under, and user id. It takes the gate and every stripe of its user scope, or of
    its namespace for user id '-', and one free stripe of each other scope, so every writer
    it binds waits for it, and so does an erasure of its user or namespace."""
    row = {**_ROW, "user_id": user}
    forget = refusals.forget_fence([row])
    scopes = {
        "org": ("org", ""),
        "namespace": ("namespace", "n"),
        "shadow": ("namespace", _SHADOW),
        "user_id": ("user_id", user),
    }
    assert set(forget.names) == _stripes(*scopes[whole])
    assert forget.gates == (_gate(*scopes[whole]),)
    others = sorted(
        (scope for name, scope in scopes.items() if name != whole),
        key=lambda kv: refusals._scope(kv[0], "o", kv[1]),
    )
    assert {group.gate for group in forget.slots} == {_gate(k, v) for k, v in others}
    assert all(
        set(group.slots) == _stripes(k, v)
        for group, (k, v) in zip(forget.slots, others, strict=True)
    )
    for other_key in ("k1", "k2", "k3"):
        # Whichever stripe a writer of the scope takes, under either name of the key, the
        # forget holds it.
        for namespace in ("n", _SHADOW):
            written = {**row, "namespace": namespace, "memory_key": other_key}
            writer = refusals.fence_slots([written])
            assert any(set(group.slots) <= set(forget.names) for group in writer)
    # Every stripe of the user's or namespace's erasure meets the forget's whole scope, or
    # a group of which the forget takes one stripe.
    for name in ("user_id", "namespace", "shadow"):
        erasure = set(refusals.erasure_fence("o", *scopes[name]).names)
        assert erasure & set(forget.names) or any(
            erasure >= set(group.slots) for group in forget.slots
        )
    assert not set(forget.names) & _stripes("namespace", "m")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "status", "waits"),
    [
        ("namespace", "other", "in_progress", False),
        ("namespace_list", '["other"]', "queued", False),
        ("namespace", "n", "in_progress", True),
        ("namespace_list", '["other", "n"]', "failed", True),
        ("user_id", "someone-else", "queued", True),
        ("namespace", "n", "completed", False),
    ],
)
async def test_the_clickhouse_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    tmp_path: Path, scope_type: str, scope_value: str, status: str, waits: bool
) -> None:
    """The statement the server issues, on the production table definitions."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', {t:String}, {v:String}, 'r', {s:String})",
        {"t": scope_type, "v": scope_value, "s": status},
    )
    if waits:
        with pytest.raises(
            refusals.ErasureUnfinished, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "status", "waits"),
    [(t, v, "in_progress", waits) for t, v, waits in _ERASURES_OF_N]
    + [("namespace", "n", "completed", False)],
)
async def test_the_clickhouse_policy_read_holds_back_a_shadow_write_while_its_target_is_erased(
    tmp_path: Path, scope_type: str, scope_value: str, status: str, waits: bool
) -> None:
    """The statement the server issues, on the production table definitions: a write
    stored in `n`'s derived shadow waits for an unfinished erasure of `n`, which erases
    the shadow too, as a write stored in `n` does."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', {t:String}, {v:String}, 'r', {s:String})",
        {"t": scope_type, "v": scope_value, "s": status},
    )
    if waits:
        with pytest.raises(
            refusals.ErasureUnfinished, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_clickhouse(ch, [_shadow_row()])
    else:
        await refusals.check_clickhouse(ch, [_shadow_row()])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("scope_value", "erased"), [("n", True), ("other", False)])
async def test_a_capture_landing_in_a_derived_shadow_is_erased_by_a_later_erasure_of_its_target(
    tmp_path: Path, scope_value: str, erased: bool
) -> None:
    """A capture whose row is stored in `n`'s shadow is refused for good once an erasure of
    `n` was requested after it was accepted, done or not, as one stored in `n` is. No
    capture lands in a shadow (`capture_landing` writes the namespace it was sent to): the
    case keeps the read's rule one with the policy read's, which judges a shadow row by
    its target."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', 'namespace', {v:String}, 'r', 'completed')",
        {"v": scope_value},
    )
    with refusals.landing_captures(naive_utc_now() - timedelta(hours=1)):
        if erased:
            with pytest.raises(ValidationError, match="erasure requested after it was accepted"):
                await refusals.check_clickhouse(ch, [_shadow_row()])
        else:
            await refusals.check_clickhouse(ch, [_shadow_row()])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "waits"),
    [("user_id", "someone-else", True), ("namespace", "n", True), ("namespace", "other", False)],
)
async def test_the_clickhouse_policy_read_waits_for_an_erasure_left_to_a_reconcile(
    tmp_path: Path, scope_type: str, scope_value: str, waits: bool
) -> None:
    """A row `leave_to_reconcile` wrote, `failed` with the reason of a replay left
    pending, is an unfinished erasure to the policy read: it refuses the intake the
    erasure may reach as it refused it over the row in progress."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    saga = "00000000-0000-4000-8000-00000000000a"
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES ({id:UUID}, 'o', {t:String}, {v:String}, 'r', 'in_progress')",
        {"id": saga, "t": scope_type, "v": scope_value},
    )

    async def refused() -> bool:
        try:
            await refusals.check_clickhouse(ch, [_ROW])
        except refusals.ErasureUnfinished:
            return True
        return False

    assert await refused() is waits
    await ledger.leave_to_reconcile([("o", saga)], ch=ch)
    row = await ch.query_one(
        "SELECT toString(status) AS status, failure_reason FROM loom.erasure_requests FINAL "
        "WHERE id = {id:UUID}",
        {"id": saga},
    )
    assert (row["status"], row["failure_reason"]) == ("failed", REPLAY_PENDING_REASON)
    assert await refused() is waits


# ---- a later erasure of the same scope ends the wait ----

_SAGA = "00000000-0000-4000-8000-00000000000{}"
_ENDED_AT = datetime(2030, 1, 2, 3, 4, 5)
# What `ledger.end_waits` writes; every other column is the stored one.
_ENDED: dict[str, Any] = {
    "status": "completed",
    "failure_reason": "",
    "current_step": 99,
    "completed_at": _ENDED_AT,
    "residue_count": 0,
    "residue": "",
    "verified_at": None,
    "census": "",
    "storage_clear_at": None,
}


def _intake(namespace: str, org: str = "org-a") -> dict[str, Any]:
    """A memory write of `org` by user `u2` into `namespace`."""
    return refusals.content_policy_row(
        {"org": org, "namespace": namespace, "agent": "a", "user_id": "u2", "memory_key": "k"},
        "User drinks green tea.",
    )


async def _refused(ch: KeptCH, namespace: str, org: str = "org-a") -> bool:
    try:
        await refusals.check_clickhouse(ch, [_intake(namespace, org)])
    except refusals.ErasureUnfinished:
        return True
    return False


def _saga(saga: str, scope_type: str = "user_id", scope_value: str = "u1", **over: Any) -> dict:
    """A ledger row of `org-a` that waits for `loom reconcile`, requested two days ago,
    with a value in every column `ledger.end_waits` writes or keeps."""
    return {
        "id": _SAGA.format(saga),
        "org": "org-a",
        "scope_type": scope_type,
        "scope_value": scope_value,
        "status": "failed",
        "reason": REPLAY_PENDING_REASON,
        "age_h": 48,
        "detail": "",
        **over,
    }


async def _store(ch: KeptCH, *rows: Mapping[str, Any]) -> None:
    """Insert `rows` (`_saga`) in one statement."""
    values, params = [], {}
    for n, row in enumerate(rows):
        values.append(
            f"({{id{n}:UUID}}, {{org{n}:String}}, {{scope_type{n}:String}}, "
            f"{{scope_value{n}:String}}, 'ci', 'low', {{status{n}:String}}, 3, "
            f"{{reason{n}:String}}, now() - INTERVAL {{age_h{n}:UInt32}} HOUR, "
            "now() - INTERVAL 1 HOUR, 7, ['memory.delete'], 2, now() - INTERVAL 1 HOUR, 4, "
            "'{\"loom.memory\": 4}', now() - INTERVAL 1 HOUR, true, 'human:ci', "
            "'{\"loom.memory\": 4}', false, now() - INTERVAL 1 HOUR, 'ticket-1', "
            f"{{detail{n}:String}})"
        )
        params.update({f"{name}{n}": value for name, value in row.items()})
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, "
        "urgency, status, current_step, failure_reason, requested_at, completed_at, version, "
        "steps_completed, attempts, last_checkpoint_at, residue_count, residue, verified_at, "
        "purge, actor, census, mirror_marked, storage_clear_at, reference, detail) VALUES "
        + ", ".join(values),
        params,
    )


async def _stored(ch: KeptCH, *sagas: str) -> dict[str, dict[str, Any]]:
    """The newest version of each of `sagas`, by id, with every column."""
    rows = await ch.query_all(
        "SELECT * FROM loom.erasure_requests FINAL WHERE id IN {ids:Array(UUID)}",
        {"ids": [_SAGA.format(saga) for saga in sagas]},
    )
    return {str(row["id"]): {**row, "version": int(row["version"])} for row in rows}


def _ended(row: Mapping[str, Any], was: Mapping[str, Any]) -> bool:
    """Whether `row` is `was` as `ledger.end_waits` writes it: completed at the time
    given, one version above, checkpointed since, and every other column as stored."""
    written = {**was, **_ENDED, "version": was["version"] + 1}
    kept = {k: v for k, v in row.items() if k != "last_checkpoint_at"}
    expected = {k: v for k, v in written.items() if k != "last_checkpoint_at"}
    return kept == expected and row["last_checkpoint_at"] > was["last_checkpoint_at"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_intake_of_an_org_is_admitted_once_a_later_erasure_of_the_user_ends_the_waiting_one(
    tmp_path: Path,
) -> None:
    """A user erasure left waiting refuses every memory write of its org, also once a
    later erasure of the same user completed, until its row is written as completed:
    `waiting` returns it for that later erasure, and `end_waits` writes it completed at
    the time given, one version above, with every other column as stored, and answers
    its id."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    first, later = _SAGA.format("a"), _SAGA.format("b")
    pinned = '{"person_hashes":["h1"]}'
    await _store(
        ch,
        _saga("a", detail=pinned),
        _saga("b", status="completed", reason="", age_h=1),
    )
    assert await _refused(ch, "a")
    was = (await _stored(ch, "a"))[first]
    assert (was["status"], was["failure_reason"]) == ("failed", REPLAY_PENDING_REASON)

    found = await ledger.waiting("org-a", "user_id", "u1", until=datetime.now(UTC), ch=ch)
    assert found == [{"id": first, "requester": "ci", "detail": pinned}]
    assert await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch) == [first]

    assert not await _refused(ch, "a")
    rows = await _stored(ch, "a", "b")
    assert _ended(rows[first], was)
    assert rows[later]["version"] == 7  # the later erasure's own row is not written
    assert await ledger.waiting("org-a", "user_id", "u1", until=datetime.now(UTC), ch=ch) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_intake_of_a_namespace_is_admitted_once_a_later_erasure_of_it_ends_the_waiting_one(
    tmp_path: Path,
) -> None:
    """A namespace erasure left waiting refuses the writes of its namespace alone, until
    its row is written as completed; another namespace is admitted throughout."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    first = _SAGA.format("a")
    await _store(ch, _saga("a", "namespace", "a"))
    assert await _refused(ch, "a") and not await _refused(ch, "b")
    was = (await _stored(ch, "a"))[first]

    found = await ledger.waiting("org-a", "namespace", "a", until=datetime.now(UTC), ch=ch)
    assert [row["id"] for row in found] == [first]
    assert await ledger.waiting("org-a", "namespace", "b", until=datetime.now(UTC), ch=ch) == []
    await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch)

    assert not await _refused(ch, "a") and not await _refused(ch, "b")
    assert _ended((await _stored(ch, "a"))[first], was)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_wait_is_ended_only_for_the_same_org_scope_and_an_earlier_request(
    tmp_path: Path,
) -> None:
    """`waiting` returns the waiting rows of the org and stored scope asked for that were
    requested by `until`, inside the days a ledger read acts on, oldest request first;
    `end_waits` writes a row only under the org handed with it, only while it waits, and
    only inside those days, and answers the id of the row it wrote alone. Each row left
    out is still stored at its version after a call that wrote the one row it may. A row
    that reads completed at the time given is answered only under its org, and one
    completed at another time is not."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    await _store(
        ch,
        _saga("9"),
        _saga("a", org="org-b"),
        _saga("b", scope_value="u2"),
        _saga("c", age_h=0),  # requested after `until`
        _saga("d", reason="a step failed"),
        _saga("e", status="in_progress", reason=""),
        # Past the days a ledger read acts on, and still stored: the table drops a row
        # 90 days after its request.
        _saga("f", age_h=89 * 24 + 12),
        _saga("8", age_h=72),
        _saga("7", status="completed", reason=""),  # completed at another time
    )
    all_sagas = ("7", "8", "9", "a", "b", "c", "d", "e", "f")
    was = await _stored(ch, *all_sagas)
    assert len(was) == len(all_sagas)

    until = datetime.now(UTC) - timedelta(hours=1)
    found = await ledger.waiting("org-a", "user_id", "u1", until=until, ch=ch)
    assert [row["id"] for row in found] == [_SAGA.format("8"), _SAGA.format("9")]

    kept = ("7", "a", "d", "e", "f")
    wrote = await ledger.end_waits(
        [("org-a", _SAGA.format(saga)) for saga in ("9", *kept)], _ENDED_AT, ch=ch
    )
    assert wrote == [_SAGA.format("9")]
    rows = await _stored(ch, *all_sagas)
    assert _ended(rows[_SAGA.format("9")], was[_SAGA.format("9")])
    # Not handed to the call, or handed and left as stored: none has a new version.
    for saga in ("8", "b", "c", *kept):
        assert rows[_SAGA.format(saga)] == was[_SAGA.format(saga)], saga

    other = _SAGA.format("a")
    assert await ledger.end_waits([("org-b", other)], _ENDED_AT, ch=ch) == [other]
    assert await ledger.end_waits([("org-a", other)], _ENDED_AT, ch=ch) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_waiting_row_past_the_bound_of_one_read_keeps_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`waiting` answers `WAITING_ROWS` rows at most, the oldest request first: a row of
    the scope past that bound is not answered, and keeps waiting."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    # The older request has the larger id, so the table's own order, by id, is not this one.
    older, newer = _SAGA.format("9"), _SAGA.format("8")
    await _store(ch, _saga("8"), _saga("9", age_h=72))
    until = datetime.now(UTC)

    found = await ledger.waiting("org-a", "user_id", "u1", until=until, ch=ch)
    assert [row["id"] for row in found] == [older, newer]
    monkeypatch.setattr(ledger, "WAITING_ROWS", 1)
    found = await ledger.waiting("org-a", "user_id", "u1", until=until, ch=ch)
    assert [row["id"] for row in found] == [older]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_ending_a_wait_twice_writes_one_row(tmp_path: Path) -> None:
    """A row that no longer waits is not written: the second call, at a later time, adds
    no version and answers no id."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    first = _SAGA.format("a")
    await _store(ch, _saga("a"))

    async def versions() -> tuple[int, int]:
        row = await ch.query_one(
            "SELECT count() AS n, max(version) AS newest FROM loom.erasure_requests "
            "WHERE id = {id:UUID}",
            {"id": first},
        )
        return int(row["n"]), int(row["newest"])

    assert await versions() == (1, 7)
    assert await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch) == [first]
    assert await versions() == (2, 8)
    later = _ENDED_AT + timedelta(hours=1)
    assert await ledger.end_waits([("org-a", first)], later, ch=ch) == []
    assert await versions() == (2, 8)
    assert (await _stored(ch, "a"))[first]["completed_at"] == _ENDED_AT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_row_written_again_after_it_was_ended_is_not_answered(tmp_path: Path) -> None:
    """`end_waits` answers an id by the newest version of its row: a row written again
    after it was ended, which reads `in_progress`, is not answered by a second call at
    the same time, and is left as it reads."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    first = _SAGA.format("a")
    await _store(ch, _saga("a"))
    assert await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch) == [first]

    await ch.execute(
        "INSERT INTO loom.erasure_requests SELECT * REPLACE ('in_progress' AS status, "
        "version + 10 AS version) FROM loom.erasure_requests FINAL WHERE id = {id:UUID}",
        {"id": first},
    )
    assert await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch) == []
    row = (await _stored(ch, "a"))[first]
    assert (row["status"], row["version"]) == ("in_progress", 18)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_ended_namespace_erasure_is_read_with_the_owner_notices_its_row_holds(
    tmp_path: Path,
) -> None:
    """`end_waits` keeps the row's `detail`, so the read of the completed erasures that
    hold an owner notice not sent yet returns the ended row with the notice it holds, and
    the rewrite of that `detail` lands on it."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    first = _SAGA.format("a")
    pending = owner_notices._dumps(
        notice_records.with_notices({}, [NoticeRecord("s", "a", "plans", 1, "mail")])
    )
    await _store(ch, _saga("a", "namespace", "a", detail=pending))

    async def open_notices() -> list[tuple[str, str]]:
        rows = await ledger.completed_detail_with(owner_notices._OPEN, after=None, limit=10, ch=ch)
        return [(str(row["id"]), row["detail"]) for row in rows]

    assert await open_notices() == []
    await ledger.end_waits([("org-a", first)], _ENDED_AT, ch=ch)
    assert await open_notices() == [(first, pending)]
    sent = owner_notices._dumps(
        notice_records.with_notices(
            {}, [NoticeRecord("s", "a", "plans", 1, "mail", state="delivered")]
        )
    )
    assert await ledger.rewrite_detail(first, was=pending, detail=sent, ch=ch)


# ---- a row left for an erasure held back that the ledger held none of ----


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_clickhouse_policy_read_waits_for_an_erasure_left_a_waiting_row_the_ledger_held_none_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over an empty ledger `live_rows` returns no saga and memory intake is admitted.
    `leave_waiting` writes, through the store's own insert, a waiting row for a user
    erasure of `org-a`, for a namespace erasure of `org-b` and for a namespace-list
    erasure of `org-c`: the policy read then refuses every namespace of `org-a`, the
    namespace of `org-b` and the two namespaces the list of `org-c` names, and admits
    another namespace of `org-b` and of `org-c` and another org. `waiting` returns each
    row for a later erasure of its scope, and once `end_waits` has ended the three the
    intake is admitted again."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    monkeypatch.setattr(ledger, "_default_client", lambda: ch)
    user, namespace, listed = (_SAGA.format(saga) for saga in "abc")
    pairs = [("org-a", user), ("org-b", namespace), ("org-c", listed)]
    names = '{"namespaces": ["a", "b"], "external": true}'
    asked = {"requester": "ci", "requested_at": datetime.now(UTC) - timedelta(hours=1)}
    held = [
        {"id": user, "org": "org-a", "scope_type": "user_id", "scope_value": "u1", **asked},
        {"id": namespace, "org": "org-b", "scope_type": "namespace", "scope_value": "a", **asked},
        {
            "id": listed,
            "org": "org-c",
            "scope_type": "namespace_list",
            "scope_value": names,
            **asked,
        },
    ]

    async def refused() -> list[bool]:
        intake = [("a", "org-a"), ("b", "org-a"), ("a", "org-b"), ("b", "org-b")]
        intake += [("a", "org-c"), ("b", "org-c"), ("c", "org-c"), ("a", "org-d")]
        return [await _refused(ch, ns, org) for ns, org in intake]

    assert await ledger.live_rows(pairs, ch=ch) == set()
    assert await refused() == [False] * 8

    await replay.leave_waiting(held, started_at=datetime.now(UTC))

    assert await ledger.live_rows(pairs, ch=ch) == set(pairs)
    assert await refused() == [True, True, True, False, True, True, False, False]
    rows = await _stored(ch, "a", "b", "c")
    assert {
        saga: (row["org"], row["status"], row["failure_reason"], row["actor"])
        for saga, row in rows.items()
    } == {
        user: ("org-a", "failed", REPLAY_PENDING_REASON, replay.REPLAY_ACTOR),
        namespace: ("org-b", "failed", REPLAY_PENDING_REASON, replay.REPLAY_ACTOR),
        listed: ("org-c", "failed", REPLAY_PENDING_REASON, replay.REPLAY_ACTOR),
    }
    until = datetime.now(UTC)
    found = await ledger.waiting("org-a", "user_id", "u1", until=until, ch=ch)
    assert [row["id"] for row in found] == [user]
    found = await ledger.waiting("org-b", "namespace", "a", until=until, ch=ch)
    assert [row["id"] for row in found] == [namespace]
    found = await ledger.waiting("org-c", "namespace_list", names, until=until, ch=ch)
    assert [row["id"] for row in found] == [listed]
    assert sorted(await ledger.end_waits(pairs, _ENDED_AT, ch=ch)) == [user, namespace, listed]
    assert await refused() == [False] * 8


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_live_rows_reads_an_id_only_under_its_org_and_inside_the_ledger_days(
    tmp_path: Path,
) -> None:
    """`live_rows` returns a saga handed with the org its row is stored under, whatever
    the row's state, and neither the same id handed with another org, an id the ledger
    holds no row of, a row requested 89 days and 12 hours ago nor a session row requested
    six days and an hour ago: both past the days a ledger read acts on, and still
    stored. An empty list sends no statement."""
    ch = KeptCH(tmp_path, ddl("erasure_requests"))
    session = '{"namespace": "a", "session_id": "s1"}'
    await _store(
        ch,
        _saga("a"),
        _saga("b", status="completed", reason=""),
        _saga("c", org="org-b"),
        _saga("d", age_h=89 * 24 + 12),
        _saga("e", "session", session, age_h=6 * 24 + 1),
    )
    assert len(await _stored(ch, "a", "b", "c", "d", "e")) == 5
    a, b, c, d, e, absent = (_SAGA.format(saga) for saga in "abcdef")
    handed = [(org, saga) for saga in (a, b, c, d, e, absent) for org in ("org-a", "org-b")]
    assert await ledger.live_rows(handed, ch=ch) == {("org-a", a), ("org-a", b), ("org-b", c)}

    class _Unsent:
        async def query_all(self, *a: Any, **k: Any) -> list[Any]:
            raise AssertionError("an empty list sent a statement")

    assert await ledger.live_rows([], ch=_Unsent()) == set()  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "prefix", "suffix", "waits"),
    [("namespace", "other-", "", False), ("namespace_list", '["other-', '"]', True)],
)
async def test_a_full_page_of_erasures_waits_unless_each_erases_another_single_namespace(
    tmp_path: Path, scope_type: str, prefix: str, suffix: str, waits: bool
) -> None:
    """The read leaves out erasures of other single namespaces, so any number of them lets
    the write through; a full page of the rest still holds it back."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "SELECT generateUUIDv4(number), 'o', {t:String}, "
        "concat({p:String}, toString(number), {s:String}), 'r', 'queued' FROM numbers({n:UInt32})",
        {"t": scope_type, "p": prefix, "s": suffix, "n": refusals._ERASURE_ROWS + 1},
    )
    if waits:
        with pytest.raises(BackendUnavailableError, match="waits for an unfinished erasure"):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_deleted_passage_is_refused_while_another_namespace_is_erased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The literal arm of the policy read filters on the table's own scope columns, on the
    production table definitions, while it also lists an erasure it does not wait for."""
    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    deleted = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "User drinks green tea."
    )
    await refusals.record_clickhouse(ch, [deleted])
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', 'namespace', 'other', 'r', 'in_progress')"
    )
    later = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "Note: USER drinks green  tea. Again"
    )
    with pytest.raises(ValidationError, match="refused"):
        await refusals.check_clickhouse(ch, [later])
