"""An org's own sign-in connection: org.sso.set / get / delete and the rows behind them
(`server.auth.org_connections`), over an in-memory Postgres table."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import org_connections, org_scim_tokens, single_user
from server.core import pg, webhooks
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.secrets_at_rest import unseal
from server.identity.api.models_org_sso import (
    OrgSsoDeleteInput,
    OrgSsoGetInput,
    OrgSsoSetInput,
)
from server.identity.app import org_sso
from server.observability import audit, capture_consent, consumer, instance
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import _common as common
from server.transport import http as http_mod
from server.transport import mcp_call, mcp_op, mcp_outcome
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

ISSUER = "https://idp.acme.example"


@pytest.fixture(autouse=True)
def _org_admin():
    """These ops change how the org's people sign in: an org admin of the org, signed in
    itself, calls them here (`org_admin.own_authority`)."""
    with acting_as(principal("ORG_ADMIN", service_account=False)):
        yield


def _admin_of(org: str) -> Any:
    """An org admin of `org`, signed in itself, for a call in another org than the one the
    fixture acts in."""
    return acting_as(principal("ORG_ADMIN", org=org, service_account=False))


class _Table:
    """loom.org_oidc_connections: its two unique keys and its admin group check, and the
    statements the module runs."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.statements: list[str] = []
        # The orgs holding a live SCIM token of their own (loom.org_scim_tokens).
        self.scim_orgs: set[str] = set()

    def _check(self, row: dict[str, Any]) -> None:
        if row["enabled"] and not row["admin_group"]:
            raise _refused("23514", "org_oidc_connections_admin_group")
        for other in self.rows.values():
            if other["org"] != row["org"] or other["connection_id"] == row["connection_id"]:
                continue
            if other["issuer"] == row["issuer"]:
                raise _refused("23505", "org_oidc_connections_org_issuer_key")
            if other["enabled"] and row["enabled"]:
                raise _refused("23505", "org_oidc_connections_one_enabled")

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        if sql == org_scim_tokens._LIVE_ORGS:
            return [{"org": org} for org in sorted(self.scim_orgs)]
        if sql == org_connections._ENABLED_ORGS:
            return [
                {"org": org}
                for org in sorted({r["org"] for r in self.rows.values()})
                if any(r["enabled"] and r["org"] == org for r in self.rows.values())
            ]
        assert sql == org_connections._ROWS
        found = [r for r in self.rows.values() if r["org"] == args[0]]
        return [dict(r) for r in sorted(found, key=lambda r: r["connection_id"])]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Table]:
        yield self

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.statements.append(sql)
        if sql == org_connections._DELETE:
            org, cid = args
            # `$2::uuid` reads every spelling of an id as one.
            stored = str(uuid.UUID(cid))
            gone = self.rows.pop((org, stored), None)
            return gone and {
                "connection_id": stored,
                "issuer": gone["issuer"],
                "client_id": gone["client_id"],
            }
        org, cid, issuer, client_id, sealed, domains, jit, group, enabled = args
        row = {
            "org": org,
            "connection_id": cid,
            "issuer": issuer,
            "client_id": client_id,
            "client_secret_sealed": sealed,
            "email_domains": domains,
            "jit_role": jit,
            "admin_group": group,
            "enabled": enabled,
            "version": 1,
        }
        if sql == org_connections._UPDATE:
            held = self.rows.get((org, cid))
            if held is None:
                return None
            # NULL keeps the stored value.
            row = {k: held[k] if v is None else v for k, v in row.items()}
            row["client_secret_sealed"] = sealed or held["client_secret_sealed"]
            row["version"] = held["version"] + 1
        else:
            assert sql == org_connections._INSERT
        self._check(row)
        self.rows[(org, cid)] = row
        return dict(row)


def _refused(sqlstate: str, constraint: str) -> pg.PostgresRefusedError:
    """What `pg` raises for asyncpg's unique (23505) or check (23514) violation."""
    e = asyncpg.IntegrityConstraintViolationError("refused")
    e.constraint_name = constraint
    e.sqlstate = sqlstate
    return pg.PostgresRefusedError(e)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    t = _Table()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", t.fetch)
    monkeypatch.setattr(pg, "transaction", t.transaction)
    monkeypatch.setattr(settings, "org_host_suffix", "loom.example")
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.deployment.example")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")

    async def public(url: str, **_: Any) -> tuple[str, str, str, str]:
        return "", url, "", ""

    monkeypatch.setattr(webhooks, "pinned_target", public)
    org_connections._STORE.cache.clear()
    org_connections._STORE.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
    _reread_scim_orgs()
    yield t
    org_connections._STORE.cache.clear()
    org_connections._STORE.index._reset_for_tests(None, read_age_s=None, due_in_s=0)
    _reread_scim_orgs()


def _reread_scim_orgs() -> None:
    """The next read of the orgs holding a SCIM token reads the table again, as one past
    `org_identity_cache_s` does."""
    org_scim_tokens._INDEX._reset_for_tests(None, read_age_s=None, due_in_s=0)


def _respelled(connection_id: str) -> str:
    """Another spelling of an id, which the store reads as the same id."""
    spelled = connection_id.replace("-", "").upper()
    assert spelled != connection_id
    return spelled


# What the audit row of a set that created `_set()`'s connection holds beside its id.
_CREATED_ROW = {
    "issuer": ISSUER,
    "client_id": "c",
    "email_domains": [],
    "jit_role": "writer",
    "admin_group": "acme-admins",
    "enabled": True,
    "version": 1,
    "serving": True,
    "not_serving_reason": "",
    "secret_changed": True,
    "created": True,
}


def _set(**kw: Any) -> OrgSsoSetInput:
    return OrgSsoSetInput(
        **{
            "org": "acme",
            "issuer": ISSUER,
            "client_id": "c",
            "client_secret": "s3cret",
            "admin_group": "acme-admins",
        }
        | kw
    )


async def test_a_connection_is_created_read_and_serves(table: _Table) -> None:
    out = await org_sso.handle_set(_set(email_domains=["@Acme.example", " "], admin_group="g"))
    (c,) = out.connections
    assert out.connection_id == c.connection_id
    assert (c.issuer, c.client_id, c.email_domains, c.jit_role) == (
        ISSUER,
        "c",
        ["acme.example"],
        "writer",
    )
    assert c.admin_group == "g" and c.enabled and c.serving and c.not_serving_reason == ""
    assert c.version == 1 and uuid.UUID(c.connection_id)
    assert out.takes_effect_within_s == settings.org_identity_cache_s
    # The secret is sealed at rest and never answered.
    (row,) = table.rows.values()
    assert row["client_secret_sealed"] != "s3cret"
    assert unseal(org_connections.SECRET_PURPOSE, row["client_secret_sealed"]) == "s3cret"
    assert "s3cret" not in out.model_dump_json()
    assert (await org_sso.handle_get(OrgSsoGetInput(org="acme"))).connections == [c]
    serving = await org_connections.serving("acme")
    assert serving is not None and serving.provider().client_secret == "s3cret"
    assert await org_connections.sso_only("acme")
    assert await org_connections.closed_orgs() == {"acme"}
    assert await org_connections.serving("other") is None and not await org_connections.sso_only(
        "other"
    )


async def test_a_change_keeps_a_blank_secret_and_raises_the_version(table: _Table) -> None:
    (c,) = (await org_sso.handle_set(_set())).connections
    out = await org_sso.handle_set(
        _set(connection_id=c.connection_id, client_secret="", jit_role="viewer", enabled=False)
    )
    (changed,) = out.connections
    assert (changed.version, changed.jit_role, changed.enabled, changed.serving) == (
        2,
        "viewer",
        False,
        False,
    )
    (row,) = table.rows.values()
    assert unseal(org_connections.SECRET_PURPOSE, row["client_secret_sealed"]) == "s3cret"
    # Disabled, the org is open again here at once: the write dropped this process's copies.
    assert await org_connections.serving("acme") is None
    assert not await org_connections.sso_only("acme")


async def test_a_change_keeps_every_field_it_leaves_out(table: _Table) -> None:
    made = await org_sso.handle_set(_set(email_domains=["acme.example"], jit_role="viewer"))
    (c,) = made.connections
    # Disabled and enabled again naming nothing else: the domains, role and group stay.
    for enabled in (False, True):
        (c,) = (
            await org_sso.handle_set(
                OrgSsoSetInput(org="acme", connection_id=c.connection_id, enabled=enabled)
            )
        ).connections
    assert c == made.connections[0].model_copy(update={"version": 3})
    (row,) = table.rows.values()
    assert unseal(org_connections.SECRET_PURPOSE, row["client_secret_sealed"]) == "s3cret"


async def test_an_enabled_connection_needs_an_admin_group(table: _Table) -> None:
    with pytest.raises(ValidationError, match="admin_group"):
        await org_sso.handle_set(_set(admin_group=None))
    assert not table.rows
    (c,) = (await org_sso.handle_set(_set(admin_group=None, enabled=False))).connections
    assert (c.admin_group, c.enabled) == ("", False)
    on = OrgSsoSetInput(org="acme", connection_id=c.connection_id, enabled=True)
    with pytest.raises(ValidationError, match="admin_group"):
        await org_sso.handle_set(on)
    (c,) = (
        await org_sso.handle_set(on.model_copy(update={"admin_group": "acme-admins"}))
    ).connections
    assert (c.admin_group, c.enabled) == ("acme-admins", True)
    cleared = OrgSsoSetInput(org="acme", connection_id=c.connection_id, admin_group="")
    with pytest.raises(ValidationError, match="admin_group"):
        await org_sso.handle_set(cleared)


async def test_create_needs_a_secret_and_a_change_needs_the_row(table: _Table) -> None:
    for missing in ({"client_secret": ""}, {"issuer": None}, {"client_id": None}):
        with pytest.raises(ValidationError, match="client_secret"):
            await org_sso.handle_set(_set(**missing))
    with pytest.raises(NotFoundError):
        await org_sso.handle_set(_set(connection_id=str(uuid.uuid4())))
    # An id that is not a uuid names no row, and reaches no statement.
    with pytest.raises(NotFoundError):
        await org_sso.handle_set(_set(connection_id="not-an-id"))
    assert not (
        await org_sso.handle_delete(OrgSsoDeleteInput(org="acme", connection_id="x"))
    ).deleted
    assert org_connections._DELETE not in table.statements


async def test_the_unique_keys_answer_409_naming_which(table: _Table) -> None:
    await org_sso.handle_set(_set())
    with pytest.raises(PreconditionFailedError, match="for this issuer"):
        await org_sso.handle_set(_set(client_id="other"))
    with pytest.raises(PreconditionFailedError, match="another connection of the org is enabled"):
        await org_sso.handle_set(_set(issuer="https://idp2.acme.example"))
    # A second, disabled connection is fine; another org's same issuer too.
    await org_sso.handle_set(_set(issuer="https://idp2.acme.example", enabled=False))
    with _admin_of("beta"):
        await org_sso.handle_set(_set(org="beta"))
    assert len((await org_sso.handle_get(OrgSsoGetInput(org="acme"))).connections) == 2


@pytest.mark.parametrize(
    "unread",
    [
        pg.PostgresUnavailableError("Postgres did not answer"),
        pg.PgPoolBusyError("every pooled Postgres connection of this process is in use"),
        BackendUnavailableError("the orgs' SCIM tokens could not be read; retry shortly"),
    ],
)
async def test_a_set_whose_answer_cannot_be_read_is_reported_as_in_force(
    table: _Table, monkeypatch: pytest.MonkeyPatch, unread: Exception
) -> None:
    async def no_answer(sql: str, *args: Any) -> Any:
        raise unread

    monkeypatch.setattr(pg, "fetch", no_answer)
    with pytest.raises(type(unread)) as raised:
        await org_sso.handle_set(_set())
    # The read's own error, with its code and retry hint, marked as a write that landed.
    assert raised.value is unread and unread.extra["outcome_unknown"] is True
    assert [row["issuer"] for row in table.rows.values()] == [ISSUER]


async def test_delete_removes_the_row_and_reopens_the_org(table: _Table) -> None:
    (c,) = (await org_sso.handle_set(_set())).connections
    assert await org_connections.sso_only("acme")
    done = await org_sso.handle_delete(OrgSsoDeleteInput(org="acme", connection_id=c.connection_id))
    assert done.deleted and not table.rows
    assert not await org_connections.sso_only("acme")
    again = await org_sso.handle_delete(
        OrgSsoDeleteInput(org="acme", connection_id=c.connection_id)
    )
    assert not again.deleted


async def test_the_deployments_own_issuer_and_an_unvetted_one_are_refused(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(PreconditionFailedError, match="deployment's own"):
        await org_sso.handle_set(_set(issuer="https://idp.deployment.example/"))
    vetted: list[tuple[str, Any]] = []

    async def private(url: str, **kw: Any) -> tuple[str, str, str, str]:
        vetted.append((url, kw.get("schemes")))
        return "the host resolves to a private address", "", "", ""

    monkeypatch.setattr(webhooks, "pinned_target", private)
    with pytest.raises(PreconditionFailedError, match="private address"):
        await org_sso.handle_set(_set(issuer="https://10.0.0.1/"))
    assert vetted == [("https://10.0.0.1/.well-known/openid-configuration", ("https",))]
    assert not table.rows


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda mp: mp.setattr(settings, "org_host_suffix", ""), "LOOM_ORG_HOST_SUFFIX"),
        (
            lambda mp: mp.setattr(
                org_connections.scim_people, "requires_provisioning", lambda: True
            ),
            "the org's own SCIM token",
        ),
    ],
)
async def test_where_no_connection_could_serve_set_refuses_and_rows_do_not_serve(
    table: _Table, monkeypatch: pytest.MonkeyPatch, setup: Any, reason: str
) -> None:
    (c,) = (await org_sso.handle_set(_set())).connections
    setup(monkeypatch)
    with pytest.raises(PreconditionFailedError, match=reason):
        await org_sso.handle_set(_set(connection_id=c.connection_id))
    (held,) = (await org_sso.handle_get(OrgSsoGetInput(org="acme"))).connections
    assert held.enabled and not held.serving and reason in held.not_serving_reason
    assert await org_connections.serving("acme") is None
    assert not await org_connections.sso_only("acme")
    assert await org_connections.closed_orgs() == frozenset()


async def test_on_a_cell_that_requires_scim_an_orgs_own_token_lets_its_connection_serve(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    (c,) = (await org_sso.handle_set(_set())).connections
    monkeypatch.setattr(org_connections.scim_people, "requires_provisioning", lambda: True)
    with pytest.raises(PreconditionFailedError, match=r"org\.scim\.issue"):
        await org_sso.handle_set(_set(connection_id=c.connection_id))

    table.scim_orgs.add("acme")
    _reread_scim_orgs()
    (held,) = (await org_sso.handle_set(_set(connection_id=c.connection_id))).connections
    assert held.serving and not held.not_serving_reason
    assert (await org_connections.serving("acme")) is not None
    assert await org_connections.sso_only("acme")
    assert await org_connections.closed_orgs() == frozenset({"acme"})

    # Another org's token lets nothing of this org's serve; a revoked one stops it.
    table.scim_orgs = {"beta"}
    _reread_scim_orgs()
    assert await org_connections.serve_refusal("acme") == org_connections.SCIM_REFUSAL
    assert await org_connections.serving("acme") is None
    assert not await org_connections.sso_only("acme")
    assert await org_connections.closed_orgs() == frozenset()


async def test_the_orgs_holding_a_token_unread_past_the_bound_refuse_rather_than_serve(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    await org_sso.handle_set(_set())
    monkeypatch.setattr(org_connections.scim_people, "requires_provisioning", lambda: True)

    async def away(sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == org_scim_tokens._LIVE_ORGS:
            raise OSError("Postgres away")
        return await table.fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", away)
    with pytest.raises(BackendUnavailableError):
        await org_connections.serving("acme")


async def test_clickhouse_alone_has_no_connection_and_reads_no_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_store(*_: Any) -> Any:
        raise AssertionError("ClickHouse alone reads no connection row")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", no_store)
    monkeypatch.setattr(settings, "org_host_suffix", "loom.example")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    for call in (
        org_sso.handle_set(_set()),
        org_sso.handle_get(OrgSsoGetInput(org="acme")),
        org_sso.handle_delete(OrgSsoDeleteInput(org="acme", connection_id=str(uuid.uuid4()))),
    ):
        with pytest.raises(PreconditionFailedError, match="Postgres"):
            await call
    assert await org_connections.serving("acme") is None
    assert not await org_connections.sso_only("acme")
    assert await org_connections.closed_orgs() == frozenset()
    # The deployment's own IdP closes password sign-in everywhere, as before.
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    assert await org_connections.sso_only("acme")


async def test_an_index_older_than_its_bound_refuses_rather_than_reopening(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import BackendUnavailableError

    await org_sso.handle_set(_set())
    assert await org_connections.sso_only("acme")

    async def down(*_: Any) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr(pg, "fetch", down)
    ttl = settings.org_identity_cache_s
    org_connections._STORE.index._reset_for_tests(
        frozenset({"acme"}), read_age_s=ttl + 1, due_in_s=0
    )
    with pytest.raises(BackendUnavailableError):
        await org_connections.sso_only("acme")


async def test_an_org_names_one_org(table: _Table) -> None:
    for org in ("", "-", "*", " acme"):
        with pytest.raises(ValidationError):
            await org_sso.handle_get(OrgSsoGetInput(org=org))


async def test_the_audit_row_records_the_connection_as_written_never_its_secret(
    table: _Table,
) -> None:
    op = OPERATIONS_BY_NAME["org.sso.set"]
    assert op.retains_no_payload and not op.replays and op.audit
    await org_sso.handle_set(_set(issuer="https://idp.other.example", enabled=False))
    made = _set(issuer=ISSUER + "/")
    out = (await org_sso.handle_set(made)).model_dump(mode="json")
    (c,) = [c for c in out["connections"] if c["connection_id"] == out["connection_id"]]
    assert c["issuer"] == ISSUER
    subject = org_sso.set_audit_subject(made, out)
    # A create records the id it made and the defaults it took.
    assert subject == {**c, "secret_changed": True, "created": True}
    assert (subject["jit_role"], subject["enabled"], subject["email_domains"]) == (
        "writer",
        True,
        [],
    )
    # A change records the fields it kept.
    change = OrgSsoSetInput(org="acme", connection_id=c["connection_id"], enabled=False)
    subject = org_sso.set_audit_subject(
        change, (await org_sso.handle_set(change)).model_dump(mode="json")
    )
    kept = {**c, "enabled": False, "serving": False, "version": 2}
    assert subject == {**kept, "secret_changed": False, "created": False}
    assert "s3cret" not in repr(subject)
    assert "s3cret" not in repr(_set())
    # A delete records the id, the issuer and the client id of the connection it removed,
    # the last two of which its answer does not hold, and the id as the set's row holds
    # it, whatever spelling the call typed. A repeat records that it removed none, and
    # null for the id: text that named no connection of the org.
    delete = OPERATIONS_BY_NAME["org.sso.delete"].audit_subject
    assert delete is org_sso.delete_audit_subject
    named = {"org": "acme", "connection_id": c["connection_id"]}
    for row in (
        named | {"issuer": ISSUER, "client_id": "c", "deleted": True},
        named | {"connection_id": None, "deleted": False},
    ):
        asked = OrgSsoDeleteInput(org="acme", connection_id=_respelled(c["connection_id"]))
        answer = (await org_sso.handle_delete(asked)).model_dump(mode="json")
        assert delete(asked, answer) == row
        # What the delete keeps for its subject is on no wire: not in the input's dump,
        # nor in what a log line prints of the input.
        sent = OrgSsoDeleteInput(org="acme", connection_id=asked.connection_id)
        assert asked.model_dump() == sent.model_dump() and repr(asked) == repr(sent)
    for name in ("org.sso.set", "org.sso.get", "org.sso.delete"):
        assert "org" in OPERATIONS_BY_NAME[name].input_model.model_fields


async def test_a_sets_audit_row_holds_what_that_set_wrote_whatever_its_answer_lists(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sets of one connection, the second committed before the first's answer is read:
    the first's row is the create at version 1, though its answer lists the second's change."""
    subject = OPERATIONS_BY_NAME["org.sso.set"].audit_subject
    assert subject is org_sso.set_audit_subject
    first = _set()
    seconds: list[OrgSsoSetInput] = []
    answers: list[dict[str, Any]] = []

    async def after_the_second_set(sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == org_connections._ROWS and not seconds:
            ((_, made),) = table.rows
            seconds.append(OrgSsoSetInput(org="acme", connection_id=made, enabled=False))
            # The second set's own read goes to the table.
            answers.append((await org_sso.handle_set(seconds[0])).model_dump(mode="json"))
        return await table.fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", after_the_second_set)
    answer = (await org_sso.handle_set(first)).model_dump(mode="json")
    (listed,) = answer["connections"]
    assert [answer] == answers and (listed["version"], listed["enabled"]) == (2, False)
    row = _CREATED_ROW | {"connection_id": answer["connection_id"]}
    assert subject(first, answer) == row
    off = {"enabled": False, "serving": False, "version": 2}
    assert subject(seconds[0], answer) == row | off | {"secret_changed": False, "created": False}
    # The connection a set keeps for its subject is on no wire: not in the input's dump,
    # nor in what a log line prints of the input. It holds no secret, in clear or sealed.
    assert first.model_dump() == _set().model_dump() and repr(first) == repr(_set())
    (stored,) = table.rows.values()
    kept = first._written.model_dump_json()
    assert "s3cret" not in kept and stored["client_secret_sealed"] not in kept


async def test_a_sets_audit_row_holds_the_connection_a_delete_removed_before_its_answer(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete of the connection committed before the set's answer is read: the answer
    lists no connection, and the set's row is the connection its statement wrote."""
    made = _set()
    deleted: list[bool] = []

    async def after_the_delete(sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == org_connections._ROWS and not deleted:
            ((_, connection_id),) = table.rows
            gone = OrgSsoDeleteInput(org="acme", connection_id=connection_id)
            deleted.append((await org_sso.handle_delete(gone)).deleted)
        return await table.fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", after_the_delete)
    answer = (await org_sso.handle_set(made)).model_dump(mode="json")
    assert deleted == [True] and answer["connections"] == [] and uuid.UUID(answer["connection_id"])
    row = _CREATED_ROW | {"connection_id": answer["connection_id"]}
    assert org_sso.set_audit_subject(made, answer) == row


async def test_a_delete_over_http_stores_the_row_of_the_connection_it_removed(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the transport builds the subject from another object than the input the
    handler ran on: the removed connection's issuer and client id are on that input alone.
    A repeat, which removes nothing, stores null for the id the call typed."""
    (c,) = (await org_sso.handle_set(_set())).connections
    ch = RecordingCH(strict=False).install(monkeypatch, "server.observability.audit")
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [OPERATIONS_BY_NAME["org.sso.delete"]])
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    # A call with no token, on a server other machines reach: the row's actor is nobody.
    monkeypatch.setattr(single_user, "reachable_only_locally", lambda: False)

    async def off(org: str, namespace: str) -> str:
        return "off"

    # The call's capture consent is another table's read, which this table does not hold.
    monkeypatch.setattr(capture_consent, "resolve_or_off", off)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app)
    # The id in another spelling: the row holds it as the set's row does.
    asked = {"org": "acme", "connection_id": _respelled(c.connection_id)}
    removed = {"connection_id": c.connection_id, "issuer": ISSUER, "client_id": "c"}
    for subject in (
        {"org": "acme", "deleted": True} | removed,
        {"org": "acme", "deleted": False, "connection_id": None},
    ):
        r = client.post("/v1/org.sso.delete", json=asked)
        assert r.status_code == 200, r.text
        within = settings.org_identity_cache_s
        assert r.json() == {"deleted": subject["deleted"], "takes_effect_within_s": within}
        row = ch.inserted("loom.audit_log")[-1]
        # The hash covers the row's time, which no seam sets.
        assert audit.row_matches_hash(row) and isinstance(row.pop("ts"), datetime)
        assert len(row.pop("row_hash")) == 64
        assert json.loads(row.pop("subject")) == subject
        assert row == {
            "event_type": "org.sso.delete",
            "org": "acme",
            "namespace": "-",
            "actor": common.ANONYMOUS_ACTOR,
            "request_id": r.headers["X-Request-Id"],
            "consumer": consumer.CLASS_ANONYMOUS,
            "token_id": "",
            **instance.stamps(),
        }
    assert len(ch.inserted("loom.audit_log")) == 2


async def test_mcp_serves_no_op_whose_row_reads_what_its_handler_kept(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subject that reads a private attribute of the input needs the input its handler
    ran on, which the HTTP transport hands it (the case above). MCP serves none of these
    ops: a call is refused before a handler runs and writes no audit row."""
    held = ("org.issuers.set", "org.sso.set", "org.sso.delete", "org.scim.revoke")
    for name in (*held, "person.alias_remove"):
        assert mcp_op.is_hidden(name), name
    (c,) = (await org_sso.handle_set(_set())).connections
    ch = RecordingCH(strict=False).install(monkeypatch, "server.observability.audit")
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **k: None)
    params = {
        "name": "loom_org_sso_delete",
        "arguments": {"org": "acme", "connection_id": c.connection_id},
    }
    out = await mcp_call._call_tool(1, params, auth=None)
    assert out["result"]["isError"] is True
    assert out["result"]["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    assert ch.inserted("loom.audit_log") == []
    assert (await org_sso.handle_get(OrgSsoGetInput(org="acme"))).connections == [c]


async def test_the_audit_row_names_a_domain_and_keys_any_other_entry(table: _Table) -> None:
    listed = ["@Acme.example", "Acme.example.", "Robin@Other.example", "d" * 5000]
    made = _set(email_domains=listed)
    subject = org_sso.set_audit_subject(
        made, (await org_sso.handle_set(made)).model_dump(mode="json")
    )
    # A domain is named as stored, the text a sign-in's address is matched against: the
    # entry with a trailing dot admits nobody at acme.example, and the row shows the dot.
    assert subject["email_domains"] == [
        "acme.example",
        "acme.example.",
        {"hmac": org_sso.entry_hmac("acme", "d" * 5000)},
        {"hmac": org_sso.entry_hmac("acme", "robin@other.example")},
    ]
    assert "robin" not in repr(subject)
    # No hash a reader computes without the root secret.
    assert audit.digest("robin@other.example")["sha256"] not in repr(subject)


async def test_with_clickhouse_alone_the_deployments_idp_reads_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import sso_links

    async def unread() -> frozenset[str]:
        raise AssertionError("ClickHouse alone reads no connection")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(org_connections, "closed_orgs", unread)
    assert sso_links.scope("") == sso_links.Scope("", "", {})


async def test_closed_ways_in_name_the_org(table: _Table, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import login, org_host

    await org_sso.handle_set(_set())
    assert await login.sso_only_refusal("acme") == login.ORG_SSO_ONLY
    assert await login.sso_only_refusal("beta") == ""
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    assert "this deployment uses SSO" in await login.sso_only_refusal("beta")
    # A password sign-in reads one org's accounts: the host's, else the named, else the
    # self-signup org.
    monkeypatch.setattr(settings, "self_signup_org", "public")
    monkeypatch.setattr(org_host, "current", lambda: "")
    assert login.password_org(" beta ") == "beta" and login.password_org() == "public"
    monkeypatch.setattr(org_host, "current", lambda: "acme")
    assert login.password_org("beta") == "acme"
