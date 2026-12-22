"""A namespace's derived shadow, `<namespace>~derived`, is reserved as mirror and code store
names are: the gate admits no token to one, with auth on or off, and the SQL terms that leave
reserved names out of org-wide reads leave shadows out too (docs/architecture/labels.md)."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import naming
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

SHADOW = "team~derived"
NOT_SHADOWS = ["team", "~derived", "team~derived2", "team-derived", "team~Derived"]
# Older names that a new one may not take: a `~` or a line break in the target.
OLDER_TARGETS = ["a~b", "x~derived", "two\nlines"]


def _platform_admin() -> AuthInfo:
    return AuthInfo(
        subject="root",
        org="*",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )


@pytest.fixture(autouse=True)
def _no_auth() -> object:
    set_current_auth(None)
    yield
    set_current_auth(None)


def test_a_shadow_names_its_target() -> None:
    assert naming.shadow_of("team") == SHADOW
    assert naming.is_shadow(SHADOW)
    assert naming.target_of(SHADOW) == "team"
    assert naming.target_of("team") == "team"
    assert not any(naming.is_shadow(n) for n in NOT_SHADOWS)


@pytest.mark.parametrize("target", OLDER_TARGETS)
def test_the_shadow_of_an_older_name_is_reserved_too(target: str) -> None:
    # An erasure of the target names this shadow: it is never an ordinary namespace.
    shadow = naming.shadow_of(target)
    assert naming.is_shadow(shadow) and naming.is_reserved_name(shadow)
    assert naming.target_of(shadow) == target
    form = naming.NOT_RESERVED_PG.split("'^", 1)[1].rsplit("$'", 1)[0]
    assert re.fullmatch(form, shadow, re.DOTALL)


def test_the_shadow_of_a_longest_name_is_still_one() -> None:
    target = "a" * naming.NAMESPACE_MAX_LEN
    assert naming.fits_namespace(target)
    shadow = naming.shadow_of(target)
    assert naming.is_shadow(shadow) and naming.is_reserved_name(shadow)
    assert naming.target_of(shadow) == target


def test_no_namespace_name_of_the_rule_is_a_shadow() -> None:
    assert not naming.fits_rule(SHADOW)
    with pytest.raises(ValueError):
        naming.validate_namespace_name(SHADOW)


def test_a_shadow_is_reserved_and_its_refusal_names_the_form() -> None:
    assert naming.is_reserved_name(SHADOW)
    assert not any(naming.is_reserved_name(n) for n in NOT_SHADOWS)
    assert "<namespace>~derived" in naming.RESERVED_REFUSED


def test_the_postgres_term_holds_the_shadow_form() -> None:
    form = naming.NOT_RESERVED_PG.split("'^", 1)[1].rsplit("$'", 1)[0]
    assert re.fullmatch(form, SHADOW)
    assert not any(re.fullmatch(form, n) for n in NOT_SHADOWS)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_sql_terms_leave_out_a_shadow() -> None:
    names = [SHADOW, *(naming.shadow_of(t) for t in OLDER_TARGETS), *NOT_SHADOWS]
    sql = "SELECT namespace FROM (SELECT arrayJoin({names:Array(String)}) AS namespace) WHERE "
    kept = await LocalCH().query_all(sql + naming.not_reserved_sql(), {"names": names})
    assert sorted(r["namespace"] for r in kept) == sorted(NOT_SHADOWS)


@pytest.mark.parametrize("auth", [None, _platform_admin()])
async def test_the_gate_admits_no_token_to_a_shadow(auth: AuthInfo | None) -> None:
    with pytest.raises(PermissionError, match="reserved for mirrors, code stores and derived rows"):
        await authz.check_authorized(auth, Role.VIEWER, org="o", namespace=SHADOW)


async def test_the_listings_gate_and_the_id_checks_open_no_shadow() -> None:
    gate = authz.CachedGate(_platform_admin(), "o")
    assert not await gate.admits(SHADOW, Role.VIEWER)
    assert await authz.row_reach("o", SHADOW) is False
    assert await authz.row_in_scope("o", SHADOW) is False


def test_no_default_namespace_is_a_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import Settings

    monkeypatch.setenv("LOOM_AUTH_REQUIRED", "false")
    with pytest.raises(PydanticValidationError, match="ending in '~derived'"):
        Settings(default_namespace=SHADOW, _env_file=None)  # type: ignore[call-arg]
