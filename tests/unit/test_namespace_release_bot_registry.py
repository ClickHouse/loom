"""A namespace's release removes the namespace from every bot of its org registered on
it, a disabled one included, and leaves each bot's state and `updated_by` as they were.
Under the bot's lock the release reads the saved row again and rewrites it only while
the bot is in the released namespace's org and names the namespace."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import machines, oauth, revocation
from server.auth.jwt import mint_token, verify_token
from server.identity.app import account_admin, admin_account_routes, claim_release
from server.identity.store import namespaces
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_KEY = machines.generate_key()[1].decode()


class _Tables:
    """`loom.machine_identities` as version rows, answered newest per name, and
    `loom.namespaces` as one row a name. A read is routed by its SQL text and keeps only
    active rows when the text asks for them."""

    def __init__(self) -> None:
        self.bot_rows: list[dict[str, Any]] = []
        self.directory: dict[tuple[str, str], dict[str, Any]] = {}

    def namespace(self, org: str, name: str, *, owner: str = "owner", active: bool = True) -> None:
        self.directory[(org, name)] = {
            "org": org,
            "namespace": name,
            "owner_email": owner,
            "contact_email": "",
            "password_hash": "",
            "tags": [],
            "description": "",
            "active": active,
            "updated_at": datetime(2026, 1, 1),
        }

    def _bots(self) -> list[dict[str, Any]]:
        newest: dict[str, dict[str, Any]] = {}
        for row in sorted(self.bot_rows, key=lambda r: r["version"]):
            newest[row["name"]] = row
        return [newest[name] for name in sorted(newest)]

    def bot(self, name: str) -> dict[str, Any]:
        """The saved row of bot `name`, active or disabled."""
        (row,) = [r for r in self._bots() if r["name"] == name]
        return row

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        params = params or {}
        if "max(version)" in sql:  # `next_version`
            return [{"v": len(self.bot_rows) + 1}]
        if machines.TABLE in sql:
            rows = self._bots()
            if "active = 1" in sql:
                rows = [r for r in rows if r["active"]]
            if "name = {name:String}" in sql:
                rows = [r for r in rows if r["name"] == params["name"]]
            if "org = {org:String}" in sql:
                rows = [r for r in rows if r["org"] == params["org"]]
            if "arrayExists" in sql:
                rows = [r for r in rows if params["ns"] in [ns for ns, _ in r["ns_roles"]]]
            return [{**r, "has_key": int(bool(r["public_keys"]))} for r in rows]
        if "loom.namespaces" in sql:
            rows = [r for (org, _), r in self.directory.items() if org == params["org"]]
            if "namespace = {ns:String}" in sql:
                rows = [r for r in rows if r["namespace"] == params["ns"]]
            if "{names:Array(String)}" in sql:
                rows = [r for r in rows if r["namespace"] in params["names"]]
            if "AND active" in sql:
                rows = [r for r in rows if r["active"]]
            return [dict(r) for r in rows]
        if "loom.namespace_grants" in sql or "loom.sso_links" in sql:
            return []  # the namespace holds no grant and no SSO link
        raise AssertionError(f"no stand-in for: {sql}")

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        for row in rows:
            if table == machines.TABLE:
                self.bot_rows.append(dict(row))
            elif table == "loom.namespaces":
                self.directory[(row["org"], row["namespace"])] = dict(row)
            # any other table (the grant cache's watermark) is not read back here


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Org `acme` with the active namespaces `payroll` and `triage`, and org `globex`
    with `payroll`. `state["ended"]` holds each (subject, by, reason) whose tokens were
    ended and `state["tables"]` the two tables."""
    from server.insights.app import admin_routes
    from server.observability import audit

    tables = _Tables()
    for org, name in (("acme", "payroll"), ("acme", "triage"), ("globex", "payroll")):
        tables.namespace(org, name)
    state: dict[str, Any] = {"tables": tables, "ended": []}

    async def end_tokens(subject: str, *, by: str, reason: str) -> datetime:
        state["ended"].append((subject, by, reason))
        return datetime.now(UTC)

    async def nothing(*a: Any, **kw: Any) -> None:
        return None

    async def none_revoked(*a: Any, **kw: Any) -> bool:
        return False

    async def emit(event_type: str, **row: Any) -> str:
        return ""

    monkeypatch.setattr(machines, "get_client", lambda: tables)
    monkeypatch.setattr(claim_release, "get_client", lambda: tables)
    monkeypatch.setattr(namespaces, "_default_client", lambda: tables)
    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    monkeypatch.setattr(revocation, "wait_out", nothing)
    monkeypatch.setattr(revocation, "revoked_outright", none_revoked)
    monkeypatch.setattr(revocation, "subjects_revoked", none_revoked)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(claim_release.grant_cache, "changed", nothing)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    return state


async def _create(
    name: str, roles: list[str], *, by: str, org: str = "acme", replace: bool = False
) -> None:
    bot = account_admin.bot_from(name=name, org=org, namespace_roles=roles, public_key_pem=_KEY)
    await account_admin.create_bot(bot, by=by, replace=replace)


async def _two_bots() -> None:
    """`ci-live`, active, and `ci-old`, disabled by another operator; both name `payroll`."""
    await _create("ci-live", ["payroll=writer", "triage=writer"], by="admin:ops")
    await _create("ci-old", ["payroll=writer", "triage=viewer"], by="admin:ops")
    assert await account_admin.disable_bot("ci-old", by="admin:ops2")


async def _release(namespace: str = "payroll", *, by: str = "nsadmin") -> Any:
    return await claim_release.release_claim(
        org="acme", namespace=namespace, reason="", actor_subject=by
    )


def _listed() -> dict[str, dict[str, Any]]:
    """The bots as `POST /v1/admin/bots.list` answers a platform admin, by name."""
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    token = mint_token(subject="ops", org="acme", namespaces=["*"], roles=["platform_admin"])
    answer = TestClient(app).post(
        "/v1/admin/bots.list", headers={"Authorization": f"Bearer {token}"}
    )
    assert answer.status_code == 200, answer.text
    return {b["name"]: b for b in answer.json()["bots"]}


def _names_as_read(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    """The release's read of the bots' names answers `names`: the read ran before the
    write the test then makes, which lands before the bot's lock is taken."""

    async def naming(org: str, namespace: str, **kw: Any) -> list[str]:
        return list(names)

    monkeypatch.setattr(machines, "naming", naming)


async def test_a_release_drops_the_namespace_from_a_disabled_bot_and_leaves_it_disabled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_bots()
    # A bot of another org, registered on that org's namespace of the same name.
    await _create("gx", ["payroll=writer"], by="admin:gops", org="globex")
    world["ended"].clear()
    out = await _release()
    assert out is not None and out.released
    listed = _listed()
    assert listed["ci-old"]["namespace_roles"] == ["triage=viewer"]
    assert listed["ci-old"]["active"] is False
    assert await machines.get("ci-old") is None  # its proofs stay refused
    assert listed["ci-live"]["namespace_roles"] == ["triage=writer"]
    assert listed["ci-live"]["active"] is True
    # The other org's bot keeps its namespace, its state and the operator who registered it.
    assert (listed["gx"]["org"], listed["gx"]["namespace_roles"]) == ("globex", ["payroll=writer"])
    assert (listed["gx"]["active"], listed["gx"]["updated_by"]) == (True, "admin:gops")
    # The release ends the tokens of the released org's bots that were active when it
    # read them, and of no other bot.
    assert world["ended"] == [("sa:ci-live", "nsadmin", "namespace released")]

    # A disable that lands after the names are read and before the bot's lock.
    await _create("ci-late", ["triage=writer"], by="admin:ops")
    await _create("ci-gone", ["triage=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["ci-gone", "ci-late"])
    assert await account_admin.disable_bot("ci-gone", by="admin:ops2")
    assert await machines.forget_namespace("acme", "triage") == ["ci-gone", "ci-late"]
    listed = _listed()
    assert listed["ci-gone"]["namespace_roles"] == [] and listed["ci-gone"]["active"] is False
    assert listed["ci-late"]["namespace_roles"] == [] and listed["ci-late"]["active"] is True


async def test_a_bot_made_again_from_the_listing_names_no_released_namespace(
    world: dict[str, Any],
) -> None:
    await _two_bots()
    await _release()
    shown = {name: bot["namespace_roles"] for name, bot in _listed().items()}
    # The name is active again under another owner.
    world["tables"].namespace("acme", "payroll", owner="owner2")
    now = int(time.time())
    for name, roles in shown.items():
        await _create(name, roles, by="admin:ops", replace=True)
        bot = await machines.get(name)
        assert bot is not None, name
        issued = await oauth._machine_tokens(bot, now, now + 3600, {"by": "key"})
        token = verify_token(issued["access_token"])
        assert "payroll" not in token.namespaces, name
        assert "payroll" not in dict(token.ns_roles or ()), name
        assert "triage" in token.namespaces, name


async def test_a_release_leaves_who_last_changed_each_bot(world: dict[str, Any]) -> None:
    await _two_bots()
    before = {name: bot["updated_by"] for name, bot in _listed().items()}
    assert before == {"ci-live": "admin:ops", "ci-old": "admin:ops2"}
    written = len(world["tables"].bot_rows)
    await _release()
    assert {name: bot["updated_by"] for name, bot in _listed().items()} == before
    assert len(world["tables"].bot_rows) == written + 2  # and the release rewrote both


async def test_a_bot_moved_to_another_org_keeps_that_orgs_namespace(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create("mover", ["payroll=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["mover"])
    # A replace moves the bot to `globex`, onto that org's namespace of the same name.
    await _create("mover", ["payroll=admin"], by="admin:gops", org="globex", replace=True)
    written = len(world["tables"].bot_rows)
    assert await machines.forget_namespace("acme", "payroll") == []
    assert len(world["tables"].bot_rows) == written
    moved = _listed()["mover"]
    assert (moved["org"], moved["namespace_roles"]) == ("globex", ["payroll=admin"])
    assert moved["updated_by"] == "admin:gops"


async def test_a_bot_a_replace_took_off_the_namespace_is_not_rewritten(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create("ci-live", ["payroll=writer", "triage=writer"], by="admin:ops")
    _names_as_read(monkeypatch, ["ci-live"])
    await _create("ci-live", ["triage=writer"], by="admin:ops2", replace=True)
    written = len(world["tables"].bot_rows)
    assert await machines.forget_namespace("acme", "payroll") == []
    assert len(world["tables"].bot_rows) == written
    kept = _listed()["ci-live"]
    assert (kept["namespace_roles"], kept["updated_by"]) == (["triage=writer"], "admin:ops2")


async def test_a_second_release_changes_no_bot(world: dict[str, Any]) -> None:
    await _two_bots()
    await _release()
    written = len(world["tables"].bot_rows)
    world["ended"].clear()
    out = await _release(by="nsadmin2")  # the retry of a release
    assert out is not None and out.released
    assert len(world["tables"].bot_rows) == written
    assert world["ended"] == []


async def test_a_release_of_a_released_namespace_removes_it_from_a_bot_that_still_names_it(
    world: dict[str, Any],
) -> None:
    tables = world["tables"]
    await _create("ci-old", ["payroll=writer", "triage=viewer"], by="admin:ops")
    assert await account_admin.disable_bot("ci-old", by="admin:ops2")
    # The directory row as a release leaves it: inactive, with no owner.
    tables.namespace("acme", "payroll", owner="", active=False)
    written = len(tables.bot_rows)
    world["ended"].clear()
    out = await _release()
    assert out is not None and out.released
    assert len(tables.bot_rows) == written + 1
    kept = _listed()["ci-old"]
    assert (kept["namespace_roles"], kept["active"]) == (["triage=viewer"], False)
    assert kept["updated_by"] == "admin:ops2"
    assert world["ended"] == []  # no token is ended: no active bot named it


def _insert(
    name: str, org: str, ns_roles: list[tuple[str, str]], *, active: int, version: int
) -> str:
    pairs = ", ".join(f"('{ns}', '{role}')" for ns, role in ns_roles)
    return (
        "INSERT INTO loom.machine_identities "
        "(name, org, ns_roles, active, updated_by, updated_at, version) VALUES "
        f"('{name}', '{org}', [{pairs}], {active}, 'admin:ops', now64(3), {version})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_names_read_for_a_release_include_a_disabled_bot() -> None:
    ch = LocalCH(
        ddl("machine_identities"),
        _insert(
            "ci-live", "acme", [("payroll", "writer"), ("triage", "writer")], active=1, version=1
        ),
        _insert("ci-old", "acme", [("payroll", "writer")], active=1, version=1),
        _insert("ci-old", "acme", [("payroll", "writer")], active=0, version=2),  # disabled
        _insert("other-org", "globex", [("payroll", "writer")], active=1, version=1),
        _insert("other-ns", "acme", [("triage", "writer")], active=1, version=1),
        # Its newest row no longer names the namespace.
        _insert("was-on-it", "acme", [("payroll", "writer")], active=1, version=1),
        _insert("was-on-it", "acme", [("triage", "writer")], active=1, version=2),
    )
    every = await machines.naming("acme", "payroll", active_only=False, ch=ch)
    assert sorted(every) == ["ci-live", "ci-old"]
    assert await machines.naming("acme", "payroll", ch=ch) == ["ci-live"]
