"""A namespace's derived shadow, `<namespace>~derived`, is reserved as mirror and code store
names are: the gate admits no token to one, with auth on or off, the SQL terms that leave
reserved names out of org-wide reads leave shadows out too, and the migration that reserves
the form refuses to run while a namespace of it is in use (docs/architecture/labels.md,
rolling upgrades rule 671)."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import naming
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import migrate, prechecks
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, migration_client
from tests.unit.clickhouse_local import ddl as local_ddl

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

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
    assert naming.shadow_targets([SHADOW, *NOT_SHADOWS]) == {SHADOW: "team"}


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
    with pytest.raises(
        PermissionError,
        match="reserved for mirrors, code stores, derived rows and the org's vocabulary",
    ):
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


# --- the migration's pre-check (server/core/schema/prechecks.py) -------------------------

CHECK = "label_state.sql"


def test_the_check_belongs_to_the_migration_that_reserves_the_form() -> None:
    assert prechecks.PRECHECKS[CHECK] is prechecks.no_shadow_names
    assert CHECK in {migrate._unnumbered(p.name) for p in MIGRATIONS_DIR.glob("*.sql")}


def test_the_refusal_names_the_form_and_each_namespace_of_it() -> None:
    class Held:
        """Every table the check asks for exists, and `memory` holds `x~derived`."""

        def query(self, sql: str, parameters: Any = None) -> Any:
            if "system.tables" in sql:
                return SimpleNamespace(result_rows=[(name,) for name in parameters["names"]])
            assert naming.shadow_name_sql() in sql
            held = "FROM loom.memory " in sql
            return SimpleNamespace(result_rows=[("o", "x~derived")] if held else [])

    with pytest.raises(RuntimeError) as refused:
        prechecks.PRECHECKS[CHECK](cast("Client", Held()))
    said = str(refused.value)
    assert said.startswith(naming.SHADOW_REFUSED)
    assert "'o/x~derived' (memory)" in said
    # The name is an ordinary namespace's: what it holds is moved before it is erased.
    moved = "With the build before this one, move what each holds to a namespace of another name"
    assert f"{moved}, then erase what each holds (erasure.request)" in said


def _server(*rows: str) -> Client:
    made = [local_ddl(t) for t in prechecks._LIVE_ROWS]
    return migration_client(LocalCH("SET enable_quantized_codec = 1", *made, *rows))


def _memory(ns: str, *, tombstoned: bool = False) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, value,"
        f" tombstoned_at) VALUES ('o', '{ns}', 'a', '-', '-', 'k', 'v',"
        f" {'now()' if tombstoned else 'NULL'})"
    )


def _registered(ns: str, *, active: bool = True) -> str:
    return (
        f"INSERT INTO loom.namespaces (org, namespace, active) VALUES ('o', '{ns}', {int(active)})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "held", [_memory("x~derived"), _registered("x~derived")], ids=["memory", "registry"]
)
def test_the_migration_refuses_while_a_shadow_name_is_registered_or_holds_rows(held: str) -> None:
    with pytest.raises(RuntimeError) as refused:
        prechecks.PRECHECKS[CHECK](_server(held, _memory("team")))
    assert str(refused.value).startswith(naming.SHADOW_REFUSED)
    assert re.search(r"'o/x~derived' \((memory|namespaces)\)", str(refused.value))
    assert "'o/team'" not in str(refused.value)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_other_names_and_an_erased_and_deleted_shadow_name_pass_the_check() -> None:
    others = [_memory(n) for n in NOT_SHADOWS]
    gone = [_memory("x~derived", tombstoned=True), _registered("x~derived", active=False)]
    prechecks.PRECHECKS[CHECK](_server(*others, *gone))
