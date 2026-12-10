"""An unfinished erasure holds back only the intake it may reach.

A namespace erasure waits out writes to its own namespaces: its policy read, its Postgres
locks and its ClickHouse stripes name that scope. A user erasure also binds writers its
capture finds only as it runs (`erased_identity`), so it holds the whole organization.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.core.errors import BackendUnavailableError, ValidationError
from server.memory.store import refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_ROW = refusals.content_policy_row(
    {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"},
    "User drinks green tea.",
)


class _Ledger:
    """A Postgres connection whose policy read lists the given unfinished erasures and
    whose refusal table matches nothing."""

    def __init__(self, *erasures: tuple[str, str]) -> None:
        self.erasures = erasures

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.erasure_ledger" in sql and "LIMIT $6" in sql
        assert "(scope_type <> 'namespace' OR scope_value = $2)" in sql
        assert args[:3] == ("o", "n", "u") and args[5] == refusals._ERASURE_ROWS
        return [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]

    async def fetchval(self, sql: str, *args: Any) -> None:
        return None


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
        with pytest.raises(
            BackendUnavailableError, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_postgres(conn, [_ROW])
    else:
        await refusals.check_postgres(conn, [_ROW])


class _Locks:
    """Records each statement: a lock or a try-lock as its function and scope, a SET as
    itself. The scope `refuse` is held: its try-lock answers False, and a lock of it
    raises the driver's 55P03, as a lock_timeout does."""

    def __init__(self, refuse: str | None = None) -> None:
        self.taken: list[tuple[str, str] | str] = []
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

    async def fetchval(self, sql: str, name: str) -> bool:
        self.taken.append((_function(sql), name))
        return name != self.refuse


def _function(sql: str) -> str:
    return sql.removeprefix("SELECT ").split("(", 1)[0]


_SHARED, _EXCLUSIVE = "pg_advisory_xact_lock_shared", "pg_advisory_xact_lock"
_TRY = "pg_try_advisory_xact_lock_shared"


@pytest.mark.parametrize(
    ("kind", "value", "org_lock"),
    [("namespace", "n", _SHARED), ("user_id", "u", _EXCLUSIVE)],
)
async def test_an_erasure_locks_its_scope_and_only_a_user_erasure_locks_the_organization_exclusively(
    kind: str, value: str, org_lock: str
) -> None:
    """An erasure sets no lock_timeout: it waits on its own connection for as long as the
    writers ahead of it take."""
    conn = _Locks()
    await refusals.lock_postgres(conn, [], erasure=(kind, "o", value))
    assert conn.taken == [
        (org_lock, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope(kind, "o", value)),
    ]


@pytest.mark.parametrize(("forgetting", "user_lock"), [(False, _SHARED), (True, _EXCLUSIVE)])
async def test_a_writer_does_not_queue_for_the_organization_and_namespace_locks(
    monkeypatch: pytest.MonkeyPatch, forgetting: bool, user_lock: str
) -> None:
    """Only an erasure takes the organization or namespace lock exclusively, so a writer
    only tries them and waits for its user lock under the commit's bound."""
    monkeypatch.setattr(pg.settings, "pg_commit_lock_timeout_ms", 1234)
    conn = _Locks()
    await refusals.lock_postgres(conn, [_ROW], forgetting=forgetting)
    assert conn.taken == [
        (_TRY, refusals._scope("org", "o", "")),
        (_TRY, refusals._scope("namespace", "o", "n")),
        "SET LOCAL lock_timeout = 1234",
        (user_lock, refusals._scope("user_id", "o", "u")),
    ]


@pytest.mark.parametrize("kind", ["org", "namespace"])
async def test_a_writer_an_erasure_holds_back_is_refused_at_once(kind: str) -> None:
    value = {"org": "", "namespace": "n"}[kind]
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


def test_an_erasure_takes_every_stripe_of_its_scope_and_a_user_erasure_the_organizations() -> None:
    def stripes(kind: str, value: str) -> set[str]:
        return {
            refusals._name(refusals._scope(kind, "o", value), n) for n in range(refusals._STRIPES)
        }

    assert set(refusals.erasure_fence_names("o", "namespace", "n")) == stripes("namespace", "n")
    assert set(refusals.erasure_fence_names("o", "user_id", "u")) == stripes(
        "user_id", "u"
    ) | stripes("org", "")
    # A writer takes one stripe of its namespace, its user and the organization: each
    # erasure that may reach it holds that stripe.
    writer = set(refusals.fence_names([_ROW]))
    assert writer & stripes("namespace", "n") and writer & stripes("org", "")
    assert not writer & set(refusals.erasure_fence_names("o", "namespace", "other"))


@pytest.mark.parametrize(("user", "whole"), [("u", "user_id"), ("-", "namespace")])
def test_a_forget_takes_every_stripe_of_the_narrower_scope_its_writers_share(
    user: str, whole: str
) -> None:
    """A forget's refusal binds the writes of its namespace and user id. It takes every
    stripe of its user scope, or of its namespace for user id '-', and one stripe of the
    others, so every writer it binds waits for it, and so does an erasure of its user or
    namespace."""

    def stripes(kind: str, value: str) -> set[str]:
        return {
            refusals._name(refusals._scope(kind, "o", value), n) for n in range(refusals._STRIPES)
        }

    row = {**_ROW, "user_id": user}
    forget = set(refusals.fence_names([row], forgetting=True))
    scopes = {"org": "", "namespace": "n", "user_id": user}
    assert stripes(whole, scopes[whole]) <= forget
    for kind, value in scopes.items():
        if kind != whole:
            assert len(forget & stripes(kind, value)) == 1
    assert len(forget) == refusals._STRIPES + 2
    for other_key in ("k1", "k2", "k3"):
        writer = set(refusals.fence_names([{**row, "memory_key": other_key}]))
        assert writer & forget & stripes(whole, scopes[whole])
    assert forget & set(refusals.erasure_fence_names("o", "user_id", user))
    assert forget & set(refusals.erasure_fence_names("o", "namespace", "n"))
    assert not forget & stripes("namespace", "m")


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
            BackendUnavailableError, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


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
