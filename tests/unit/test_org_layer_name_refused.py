"""The org layer's namespace, `_org`, is reserved as mirror, code store and derived shadow
names are: the gate admits no token to it, with auth off, a platform admin's or a `*`
admin's, no namespace register, restore or default takes it, and the terms that leave
reserved names out of an org-wide read leave it out (docs/features/team-vocabulary.md#org-vocabulary).
Only the org ops reach it, through the namespace cores (`tests/unit/test_org_ontology.py`)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import naming
from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRestoreInput, NamespaceSnapshotOutput
from server.identity.app import namespace_snapshot
from server.identity.app.namespace import refuse_unwritable_name
from server.identity.domain.ontology_layers import ORG_LAYER
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

ORG_LAYER_NAME = naming.ORG_LAYER_NAME
# Names one character away from the org layer's: each is an ordinary namespace.
NOT_ORG_LAYER = ["org", "_org2", "x_org", "_Org", "__org", "_or", "org_"]
REFUSED = "reserved for mirrors, code stores, derived rows and the org's vocabulary"


def _token(org: str, role: Role) -> AuthInfo:
    return AuthInfo(
        subject="root",
        org=org,
        namespaces=("*",),
        roles=(role,),
        is_service_account=False,
    )


@pytest.fixture(autouse=True)
def _no_auth() -> object:
    set_current_auth(None)
    yield
    set_current_auth(None)


def test_the_org_layer_is_stored_under_the_reserved_name() -> None:
    assert ORG_LAYER == ORG_LAYER_NAME
    assert naming.is_reserved_name(ORG_LAYER_NAME)
    assert not any(naming.is_reserved_name(n) for n in NOT_ORG_LAYER)
    assert "_org" in naming.RESERVED_REFUSED


def test_the_postgres_term_holds_the_org_layer() -> None:
    form = naming.NOT_RESERVED_PG.split("'^", 1)[1].rsplit("$'", 1)[0]
    assert re.fullmatch(form, ORG_LAYER_NAME, re.DOTALL)
    assert not any(re.fullmatch(form, n, re.DOTALL) for n in NOT_ORG_LAYER)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_sql_terms_leave_out_the_org_layer() -> None:
    names = [ORG_LAYER_NAME, *NOT_ORG_LAYER]
    sql = "SELECT namespace FROM (SELECT arrayJoin({names:Array(String)}) AS namespace) WHERE "
    kept = await LocalCH().query_all(sql + naming.not_reserved_sql(), {"names": names})
    assert sorted(r["namespace"] for r in kept) == sorted(NOT_ORG_LAYER)


@pytest.mark.parametrize(
    "auth",
    [None, _token("*", Role.PLATFORM_ADMIN), _token("o", Role.ADMIN)],
    ids=["auth_off", "platform_admin", "star_admin"],
)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_the_gate_admits_no_token_to_the_org_layer(auth: AuthInfo | None, role: Role) -> None:
    with pytest.raises(PermissionError, match=REFUSED):
        await authz.check_authorized(auth, role, org="o", namespace=ORG_LAYER_NAME)


async def test_the_listings_gate_and_the_id_checks_open_no_org_layer() -> None:
    gate = authz.CachedGate(_token("o", Role.ADMIN), "o")
    assert not await gate.admits(ORG_LAYER_NAME, Role.VIEWER)
    assert await authz.row_reach("o", ORG_LAYER_NAME) is False
    assert await authz.row_in_scope("o", ORG_LAYER_NAME) is False


def test_no_namespace_register_takes_the_org_layer() -> None:
    with pytest.raises(ValidationError, match=REFUSED):
        refuse_unwritable_name(ORG_LAYER_NAME)
    for name in NOT_ORG_LAYER:
        refuse_unwritable_name(name)


async def test_restore_refuses_the_org_layer_as_its_target() -> None:
    payload = NamespaceSnapshotOutput(
        snapshot_id="88888888-8888-8888-8888-888888888888",
        org="o",
        source_namespace="team",
        created_at=datetime.now(UTC),
        memory_count=0,
        type_count=0,
        grant_count=0,
        audit_tail_count=0,
        include_embeddings=False,
        memories=[],
        types=[],
        grants=[],
        audit_tail=[],
    )
    restore = NamespaceRestoreInput(org="o", target_namespace=ORG_LAYER_NAME, payload=payload)
    with pytest.raises(ValidationError, match=REFUSED):
        await namespace_snapshot.handle_namespace_restore(restore)


def test_no_default_namespace_is_the_org_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import Settings

    monkeypatch.setenv("LOOM_AUTH_REQUIRED", "false")
    with pytest.raises(PydanticValidationError, match="or _org"):
        Settings(default_namespace=ORG_LAYER_NAME, _env_file=None)  # type: ignore[call-arg]
