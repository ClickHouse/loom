"""The Postgres writes a failover must not lose.

A statement sent outside a transaction commits on its own, and `server.core.pg` reports its
failure as not committed, a commit whose answer was lost included. `pg.transaction` and
`pg.execute_in_transaction` report that commit `outcome_unknown`. The settings an org's
admin writes commit in a transaction: a lost commit answer is reported unknown, and the
setting is in force.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from server.auth import org_connections, org_issuers, org_scim_tokens
from server.core import pg, pg_model_calls, pg_org_retention
from tests.unit.pg_pool_fake import LostAnswers, pooled

# -- the helper ----------------------------------------------------------------------------


class _Statement(Exception):
    sqlstate = "57014"  # a statement timeout


async def test_one_statement_in_a_transaction_reports_a_lost_commit_answer_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = LostAnswers()
    pooled(monkeypatch, conn)
    with pytest.raises(pg.PostgresUnavailableError) as alone:
        await pg.execute("UPDATE t SET a = 1")
    assert alone.value.extra["outcome_unknown"] is False
    with pytest.raises(pg.PostgresUnavailableError) as held:
        await pg.execute_in_transaction("UPDATE t SET a = $1", 2)
    assert held.value.extra["outcome_unknown"] is True and pg.may_have_committed(held.value)
    assert conn.landed == ["UPDATE t SET a = 1", "UPDATE t SET a = $1"]


async def test_one_statement_in_a_transaction_answers_its_status_and_rolls_back_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Conn(LostAnswers):
        async def commit(self) -> None:
            self.landed += self._open or []

        async def execute(self, sql: str, *args: Any) -> str:
            if sql == "fails":
                raise _Statement
            return await super().execute(sql, *args)

    conn = _Conn()
    pooled(monkeypatch, conn)
    assert await pg.execute_in_transaction("DELETE FROM t WHERE a = $1", 1) == "UPDATE 1"
    with pytest.raises(pg.PostgresUnavailableError) as failed:
        await pg.execute_in_transaction("fails")
    assert failed.value.extra["outcome_unknown"] is False
    assert conn.landed == ["DELETE FROM t WHERE a = $1"]


# -- the writes behind org.sso.*, org.issuers.*, org.scim.*, org.set_retention and
# org.set_model_calls ---------------------------------------------------------------------

_ID = "7d1d0a51-0000-4000-8000-000000000001"
_AT = datetime(2020, 1, 1, tzinfo=UTC)
_CONNECTION = {
    "org": "acme",
    "connection_id": _ID,
    "issuer": "https://idp.acme.example",
    "client_id": "client",
    "client_secret_sealed": "",
    "email_domains": [],
    "jit_role": "writer",
    "admin_group": "admins",
    "enabled": True,
    "version": 1,
}
_ISSUER = {
    "org": "acme",
    "issuer": "https://chat.acme.example",
    "jwks_url": "https://chat.acme.example/keys",
    "audiences": [],
    "enabled": True,
    "version": 1,
    "required_claims": {},
}
_RETENTION = {
    "org": "acme",
    "retention_days": 30,
    "retention_changed_at": _AT,
    "retention_lowered_at": _AT,
    "retention_lengthened_at": _AT,
    "updated_by": "admin",
    "updated_at": _AT,
}
_MODEL_CALLS = {
    "org": "acme",
    "enabled": False,
    "reason": "",
    "updated_by": "admin",
    "updated_at": _AT,
    "locked": False,
    "locked_by": "",
}


def _connection_fields(**fields: Any) -> dict[str, Any]:
    left = {"issuer": None, "client_id": None, "email_domains": None, "jit_role": None}
    return {**left, "client_secret": "", "admin_group": None, "enabled": None, **fields}


_NEW_CONNECTION = _connection_fields(
    issuer="https://idp.acme.example",
    client_id="client",
    client_secret="made-up",
    email_domains=[],
    jit_role="writer",
    admin_group="admins",
    enabled=True,
)
# Each write, the row its statement returns and the statement that must have landed.
_WRITES_OF_SETTINGS: dict[str, tuple[Callable[[], Awaitable[Any]], Any, str]] = {
    "org.sso.set, a new connection": (
        lambda: org_connections.write("acme", "", **_NEW_CONNECTION),
        _CONNECTION,
        org_connections._INSERT,
    ),
    "org.sso.set, a change": (
        lambda: org_connections.write("acme", _ID, **_connection_fields(enabled=False)),
        _CONNECTION,
        org_connections._UPDATE,
    ),
    "org.sso.delete": (
        lambda: org_connections.delete("acme", _ID),
        None,
        org_connections._DELETE,
    ),
    "org.issuers.set, a change with no key URL": (
        lambda: org_issuers.write(
            "acme",
            _ISSUER["issuer"],
            jwks_url=None,
            audiences=None,
            enabled=False,
            required_claims=None,
        ),
        _ISSUER,
        org_issuers._UPDATE,
    ),
    "org.issuers.delete": (
        lambda: org_issuers.delete("acme", _ISSUER["issuer"]),
        None,
        org_issuers._DELETE,
    ),
    "org.scim.issue": (
        lambda: org_scim_tokens.issue("acme"),
        None,
        "INSERT INTO loom.org_scim_tokens (org, token_hash) VALUES ($1, $2)",
    ),
    "org.scim.revoke, one token": (
        lambda: org_scim_tokens.revoke("acme", "0" * 64),
        None,
        org_scim_tokens._REVOKE_ONE,
    ),
    "org.scim.revoke, every token": (
        lambda: org_scim_tokens.revoke("acme", ""),
        None,
        org_scim_tokens._REVOKE_ALL,
    ),
    "org.set_retention": (
        lambda: pg_org_retention.write(_RETENTION),
        None,
        pg_org_retention._UPSERT,
    ),
    "org.set_model_calls": (
        lambda: pg_model_calls.write(_MODEL_CALLS),
        None,
        pg_model_calls._UPSERT,
    ),
}


@pytest.fixture
def _kept_copies() -> Iterator[None]:
    """The writers note their change in this process's copies of the rows."""
    yield
    for store in (org_connections._STORE, org_issuers._STORE):
        store.cache.clear()
        store.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)


@pytest.mark.parametrize("op", sorted(_WRITES_OF_SETTINGS))
async def test_a_setting_whose_commit_answer_was_lost_is_reported_unknown_and_is_in_force(
    monkeypatch: pytest.MonkeyPatch, _kept_copies: None, op: str
) -> None:
    write, row, statement = _WRITES_OF_SETTINGS[op]
    conn = LostAnswers(row)
    pooled(monkeypatch, conn)
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        await write()
    assert conn.landed == [statement]
    assert raised.value.status_code == 503
    assert raised.value.extra["outcome_unknown"] is True


async def test_an_issue_whose_commit_answer_was_lost_names_the_token_that_may_be_live(
    monkeypatch: pytest.MonkeyPatch, _kept_copies: None
) -> None:
    stored: list[str] = []

    class _Stores(LostAnswers):
        async def execute(self, sql: str, *args: Any) -> str:
            stored.append(args[1])
            return await super().execute(sql, *args)

    class _Fails(LostAnswers):
        async def execute(self, sql: str, *args: Any) -> str:
            raise _Statement

    pooled(monkeypatch, _Stores())
    with pytest.raises(pg.PostgresUnavailableError) as lost:
        await org_scim_tokens.issue("acme")
    assert lost.value.extra["outcome_unknown"] is True
    assert [lost.value.extra["token_id"]] == stored and len(stored[0]) == 64
    # A statement that failed was rolled back: no token is stored, and the error names none.
    pooled(monkeypatch, _Fails())
    with pytest.raises(pg.PostgresUnavailableError) as failed:
        await org_scim_tokens.issue("acme")
    assert failed.value.extra["outcome_unknown"] is False and "token_id" not in failed.value.extra


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "refusal"),
    [
        ("23505", "org_oidc_connections_org_issuer_key", "Taken: issuer"),
        ("23505", "org_oidc_connections_one_enabled", "Taken: enabled"),
        ("23514", "org_oidc_connections_admin_group", "NoAdminGroup: "),
    ],
)
async def test_a_connection_the_table_refuses_is_rolled_back_and_named_by_its_constraint(
    monkeypatch: pytest.MonkeyPatch,
    _kept_copies: None,
    sqlstate: str,
    constraint: str,
    refusal: str,
) -> None:
    """The driver's unique and check violations, through the transaction the write opens."""
    rolled_back: list[bool] = []

    class _Refuses(LostAnswers):
        async def fetchrow(self, sql: str, *args: Any) -> Any:
            raise asyncpg.PostgresError.new({"C": sqlstate, "M": "refused", "n": constraint})

        async def rollback(self) -> None:
            rolled_back.append(True)

    conn = _Refuses()
    pooled(monkeypatch, conn)
    with pytest.raises((org_connections.Taken, org_connections.NoAdminGroup)) as refused:
        await org_connections.write("acme", "", **_NEW_CONNECTION)
    assert f"{type(refused.value).__name__}: {refused.value}" == refusal
    assert rolled_back == [True] and conn.landed == []


# -- the census ----------------------------------------------------------------------------

# A row lock is no write. Loom's SQL keywords are capitals.
