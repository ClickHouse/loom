"""The Postgres writes a failover must not lose.

A statement sent outside a transaction commits on its own, and `server.core.pg` reports its
failure as not committed, a commit whose answer was lost included. `pg.transaction` and
`pg.execute_in_transaction` report that commit `outcome_unknown`. The settings an org's
admin writes, and each credential, grant, record and registration written as one statement,
commit in a transaction: a lost commit answer is reported unknown, and the write is in
force.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from server.auth import (
    org_connections,
    org_issuers,
    org_scim_tokens,
    pg_keyring,
    pg_oauth_store,
    pg_revocation,
    pg_scim,
    pg_service_accounts,
    tenancy,
)
from server.auth.jwt import AuthInfo
from server.core import (
    cell,
    cell_router,
    mode_steps,
    org_admins,
    pg,
    pg_control_state,
    pg_model_calls,
    pg_org_retention,
)
from server.core.errors import BackendUnavailableError
from server.core.store import governance_outbox
from server.core.vectors.index import pg_state
from server.identity.domain.invites import Invite
from server.identity.store import pg_invites
from server.knowledge.store import (
    pg_knowledge_mirrors,
    pg_source_exclusions,
    pg_source_push,
    pg_sources,
)
from server.memory.store import pg_record_schemas
from server.operations.base import Role
from server.settings import settings
from tests.unit.pg_pool_fake import LostAnswers, pooled

# The outbox insert itself: conftest stands in for it in every test.
_INSERT_OUTBOX = governance_outbox.insert_pg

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


@pytest.mark.parametrize(
    ("helper", "answer"),
    [("fetchrow_in_transaction", {"a": 1}), ("fetchval_in_transaction", 1)],
)
async def test_one_statement_that_returns_its_row_commits_in_a_transaction(
    monkeypatch: pytest.MonkeyPatch, helper: str, answer: Any
) -> None:
    class _Answers(LostAnswers):
        async def commit(self) -> None:
            self.landed += self._open or []

    send = getattr(pg, helper)
    statement = "UPDATE t SET a = $1 RETURNING a"
    answered = _Answers(answer)
    pooled(monkeypatch, answered)
    assert await send(statement, 1) == answer and answered.landed == [statement]
    lost = LostAnswers(answer)
    pooled(monkeypatch, lost)
    with pytest.raises(pg.PostgresUnavailableError) as held:
        await send(statement, 1)
    assert held.value.extra["outcome_unknown"] is True and pg.may_have_committed(held.value)
    assert lost.landed == [statement]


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


# -- the credentials, grants, records and registrations written as one statement -----------

_NAIVE = datetime(2020, 1, 1)
_SIGNING_KEY = {
    "kid": "k1",
    "algorithm": "HS256",
    "sealed_key": "sealed",
    "public_pem": "",
    "created_at": _NAIVE,
    "activate_at": _NAIVE,
    "retired_at": None,
}
_REFRESH_GRANT = {"org": "acme", **dict.fromkeys(pg_oauth_store._GRANT_COLUMNS, "")}
_SCIM_USER = {
    "org": "",
    "id": "u1",
    "user_name": "Ada",
    "email": "ada@acme.example",
    "emails": "[]",
    "addresses": [],
    "work_addresses": [],
    "subjects": [],
    "active": True,
    "deleted": False,
}
_TOKEN = {
    "org": "acme",
    "name": "ci",
    "sa_subject": "sa:ci",
    "created_by": "Ada",
    "created_at": _NAIVE,
}
_INVITE = Invite(
    org="acme",
    namespace="team",
    invite_id="i1",
    email="bo@acme.example",
    role="viewer",
    created_by="ada",
    created_at=_AT,
    expires_at=1_600_000_000,
)
_SOURCE = {**dict.fromkeys(pg_sources.COLUMNS, ""), "created_at": _AT, "updated_at": _AT}
_SCHEMA = {
    "org": "acme",
    "namespace": "team",
    "name": "task",
    "schema_id": _ID,
    "description": "",
    "status": "active",
    "version": 1,
    "created_by": "ada",
}
# Each write and its statement: the whole of one a module names, else the part that tells a
# statement built where it is sent from the module's others.
_WRITES_OF_ONE_STATEMENT: dict[str, tuple[Callable[[], Awaitable[Any]], str]] = {
    "a signing key, rotated in": (
        lambda: pg_keyring.insert(_SIGNING_KEY),
        f"INSERT INTO loom.signing_keys ({pg_keyring._COLUMNS})",
    ),
    "a signing key, the root's record": (
        lambda: pg_keyring.record_root("default", "record", force=False),
        "DO UPDATE SET sealed_key = EXCLUDED.sealed_key",
    ),
    "a signing key, retired": (
        lambda: pg_keyring.retire("k1", _NAIVE, root_record=""),
        "DO UPDATE SET retired_at = EXCLUDED.retired_at",
    ),
    "an OAuth client": (
        lambda: pg_oauth_store.save_client("client", ["https://app.example/cb"], "app", 60),
        "VALUES ('', 'client', $1,",
    ),
    "a refresh grant": (
        lambda: pg_oauth_store.save_refresh_grant("0" * 64, _REFRESH_GRANT),
        "VALUES ($1, 'session_refresh', $2,",
    ),
    "a session's owed revocation": (
        lambda: pg_oauth_store.owe_revocation("family", "logout", 1_600_000_000),
        "VALUES ('', 'revocation_owed', $1,",
    ),
    "a revocation": (
        lambda: pg_revocation.write(
            "jti-1", expires_at=_NAIVE, reason="leaked", revoked_by="cli", issued_before=None
        ),
        f"{pg_revocation.NEXT_SEQ}INSERT INTO loom.revoked_tokens AS r",
    ),
    "a provisioned user": (
        lambda: pg_scim.upsert(_SCIM_USER),
        "INSERT INTO loom.scim_users (org, id,",
    ),
    "a service account": (
        lambda: pg_service_accounts.upsert(_TOKEN),
        "INSERT INTO loom.service_accounts (",
    ),
    "a service account's revocation": (
        lambda: pg_service_accounts.revoke("acme", "ci", revoked_at=_NAIVE, revoked_by="ada"),
        "UPDATE loom.service_accounts SET revoked_at = $3,",
    ),
    "a service account's lineage": (
        lambda: pg_service_accounts.set_lineage("acme", "ci", ["user:ada"]),
        "UPDATE loom.service_accounts SET lineage = $3",
    ),
    "an org admin's grant": (
        lambda: org_admins.grant("acme", "user:ada"),
        org_admins._GRANT,
    ),
    "an org admin's revocation": (
        lambda: org_admins.revoke("acme", "user:ada"),
        org_admins._REVOKE,
    ),
    "a control row, created": (
        lambda: pg_control_state.PgControlState().create("f:k", {"n": 1}),
        pg_control_state.INSERT,
    ),
    "a control row, changed": (
        lambda: pg_control_state.PgControlState().cas("f:k", 1, "g1", {"n": 2}),
        pg_control_state.UPDATE,
    ),
    "a control row, deleted": (
        lambda: pg_control_state.PgControlState().delete_if("f:k", 1, "g1"),
        pg_control_state.DELETE,
    ),
    "a governance record": (
        lambda: _INSERT_OUTBOX([dict.fromkeys(governance_outbox.COLUMNS, "")], conn=None),
        governance_outbox.INSERT_PG,
    ),
    "a namespace's vector search method": (
        lambda: pg_state.write_method("acme", "team", "hnsw", actor="ada"),
        pg_state.WRITE_METHOD,
    ),
    "a namespace invite": (
        lambda: pg_invites.put(_INVITE),
        pg_invites._UPSERT,
    ),
    "a namespace's mirrors": (
        lambda: pg_knowledge_mirrors.write("acme", {"mirror-1": "team"}, deleted=False),
        f"INSERT INTO {pg_knowledge_mirrors.TABLE} (org, namespace, mirror, deleted)",
    ),
    "a source's exclusions": (
        lambda: pg_source_exclusions.write("acme", "team", "wiki", source_id=_ID, detail="[]"),
        f"INSERT INTO {pg_source_exclusions.TABLE} (",
    ),
    "a source's push registration": (
        lambda: pg_source_push.put(dict.fromkeys(pg_source_push.COLUMNS, "")),
        f"INSERT INTO {pg_source_push.TABLE} (",
    ),
    "a source's registration": (
        lambda: pg_sources.upsert(_SOURCE),
        pg_sources._UPSERT,
    ),
    "a crawl approval, sealed again": (
        lambda: pg_sources.reseal_crawl_approval("acme", "team", _ID, "before", "after"),
        f"UPDATE {pg_sources.TABLE} SET approval_enc = $5",
    ),
    "an org's crawl approvals, withdrawn": (
        lambda: pg_sources.invalidate_crawl_approvals("acme"),
        f"UPDATE {pg_sources.TABLE} SET active = false, approval_enc = ''",
    ),
    "a record schema, registered": (
        lambda: pg_record_schemas.register(_SCHEMA, []),
        pg_record_schemas._REGISTER,
    ),
    "a record schema, proposed": (
        lambda: pg_record_schemas.propose(_SCHEMA, []),
        pg_record_schemas._PROPOSE,
    ),
    "a record schema, approved": (
        lambda: pg_record_schemas.approve(
            "acme", "team", "task", status="active", version=2, created_by="ada"
        ),
        pg_record_schemas._APPROVE,
    ),
}
# The statements a module names: the landed one is the whole of it.
_NAMED = frozenset(
    {
        org_admins._GRANT,
        org_admins._REVOKE,
        pg_control_state.INSERT,
        pg_control_state.UPDATE,
        pg_control_state.DELETE,
        governance_outbox.INSERT_PG,
        pg_state.WRITE_METHOD,
        pg_invites._UPSERT,
        pg_sources._UPSERT,
        pg_record_schemas._REGISTER,
        pg_record_schemas._PROPOSE,
        pg_record_schemas._APPROVE,
    }
)


@pytest.fixture
def _a_cell_past_its_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cell whose upgrade steps passed: its tables are written, and its org admins are
    Postgres rows."""
    monkeypatch.setattr(mode_steps, "_passed", {pg_service_accounts.STEP, pg_invites.STEP})
    monkeypatch.setattr(org_admins, "local", lambda: False)


@pytest.mark.parametrize("stored", sorted(_WRITES_OF_ONE_STATEMENT))
async def test_a_write_of_one_statement_whose_commit_answer_was_lost_is_reported_unknown(
    monkeypatch: pytest.MonkeyPatch, _a_cell_past_its_copies: None, stored: str
) -> None:
    write, statement = _WRITES_OF_ONE_STATEMENT[stored]
    conn = LostAnswers()
    pooled(monkeypatch, conn)
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        await write()
    assert raised.value.extra["outcome_unknown"] is True and pg.may_have_committed(raised.value)
    (landed,) = conn.landed
    assert landed == statement if statement in _NAMED else statement in landed


class _HoldsNone(LostAnswers):
    """A cell's Postgres that holds no org: a read sent alone answers no row."""

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if sql == tenancy._HOLDS:
            return []
        return await super().fetch(sql, *args)


@pytest.mark.parametrize(
    ("mode", "statement", "told"),
    [
        ("enforced", cell.TENANCY_ADD, "its row is not confirmed written yet"),
        ("recording", tenancy._RECORD, "cannot tell whether it holds org"),
    ],
    ids=["enforced", "recording"],
)
async def test_a_cells_record_of_an_org_whose_commit_answer_was_lost_refuses_the_call(
    monkeypatch: pytest.MonkeyPatch, mode: str, statement: str, told: str
) -> None:
    """The call the check gates did not run, so its 503 says no outcome is unknown; the cell
    does not serve the org until a read finds the row."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(tenancy, "_held", set())
    tenancy._elsewhere.clear()
    tenancy._not_held.clear()
    monkeypatch.setattr(cell, "mode", lambda: mode)
    monkeypatch.setattr(cell, "_deployment_id", "dep-eu-1")
    monkeypatch.setattr(cell_router, "directory_answer", AsyncMock(return_value="attaching"))
    monkeypatch.setattr(tenancy, "_place_once", AsyncMock(return_value=("eu-1", "dep-eu-1")))
    conn = _HoldsNone()
    pooled(monkeypatch, conn)
    auth = AuthInfo(
        subject="ada",
        org="acme",
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    with pytest.raises(BackendUnavailableError) as refused:
        await tenancy.ensure_held("acme", auth)
    assert told in str(refused.value) and refused.value.extra["outcome_unknown"] is False
    assert refused.value.__cause__ is not None and pg.may_have_committed(refused.value.__cause__)
    assert conn.landed == [statement] and "acme" not in tenancy._held
