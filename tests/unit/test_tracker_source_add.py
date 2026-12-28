"""The tracker source write ops: a team registers its own tracker source
(`tracker.source.add`), checks it (`tracker.source.check`), rotates its credential
(`tracker.source.rotate`) and retires it (`tracker.source.remove`). Three mechanical
gates before anything is written — public host, read-only credential, the
record contract — the password encrypted at rest, the namespaces registered
with their join rule, the registrant made admin, and the registry merged
into the source map under the operator's JSON."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.core.hosts as hosts
import server.tracker.app.onboarding as ob
import server.tracker.app.registry as reg
import server.tracker.app.registry_sources as rs
import server.tracker.app.sources as sources_app
import server.tracker.domain.sources as qs
import server.tracker.store.source as src
import server.tracker.store.source.qa_intel as qi
import tests.unit._tracker_loom as tl
from server.auth import grant_claims
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo, Role
from server.core import shielded
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GrantBusyError,
    LoomServerError,
    OverloadedError,
    ValidationError,
    classified,
    handler_failure_detail,
    register_exception_handler,
)
from server.core.secrets_at_rest import resealed, sealed_root
from server.identity.app import namespace_classification as nc
from server.settings import settings
from server.tracker.api.models import (
    TrackerSourceAddInput,
    TrackerSourceCheckInput,
    TrackerSourceInspectInput,
    TrackerSourceListInput,
    TrackerSourceNamespaceSpec,
    TrackerSourceRemoveInput,
    TrackerSourceRotateInput,
    TrackerSourceSetAudienceInput,
    TrackerSourceSetMappingInput,
)
from server.tracker.api.ops import (
    tracker_source_add,
    tracker_source_inspect,
    tracker_source_remove,
)
from server.tracker.app.sources import (
    handle_tracker_source_add,
    handle_tracker_source_check,
    handle_tracker_source_inspect,
    handle_tracker_source_list,
    handle_tracker_source_remove,
    handle_tracker_source_rotate,
    handle_tracker_source_set_audience,
    handle_tracker_source_set_mapping,
)
from server.tracker.domain import contract as rc
from server.tracker.domain.scope import Audience
from server.tracker.store.source import contract_reports as reports
from server.tracker.store.source import source_health
from tests.unit._hosts import resolves
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json
from tests.unit.claims_fake import MemoryClaims
from tests.unit.nesting_transports import wire
from tests.unit.single_user import serve

REAL_HOST_REFUSAL = ob.host_refusal  # captured before the fixture replaces it
REAL_BUILD_CLIENT = qi._build_client
REAL_RESOLVE = hosts._resolve

ORG = "clickhouse"
PUB, PRIV = "tracker-clickhouse", "tracker-example-private"
REPO, PREPO = "ClickHouse/ClickHouse", "ClickHouse/example-private"
# The key the registered source `clickstack` of ORG is served under
KEY = qs.registry_key(ORG, "clickstack")

RO_GRANTS = [
    "GRANT CREATE TEMPORARY TABLE ON *.* TO loom_ro",
    "GRANT SHOW TABLES, SHOW COLUMNS, SELECT ON loom_qa.* TO loom_ro",
    "GRANT SELECT ON system.columns TO loom_ro",
    "GRANT analyst TO loom_ro",
]


def _full_schema(**overrides: dict[str, str]) -> rc.Described:
    live = {
        "String": "LowCardinality(String)",
        "UInt": "UInt8",
        "DateTime": "DateTime64(3)",
        "UUID": "UUID",
        "Array(String)": "Array(String)",
        "Array(Float)": "Array(Float32)",
    }
    out: rc.Described = {}
    for table, cols in {**rc.REQUIRED, **rc.OPTIONAL}.items():
        out[table] = {c: live[t] for c, t in cols.items()}
    for tables in rc.FEATURES.values():
        for table, cols in tables.items():
            out[table].update({c: live[t] for c, t in cols.items()})
    for table, cols in overrides.items():
        out[table] = cols
    return out


class _Ch:
    """loom's own ClickHouse: the directory, the grants and loom.qa_sources."""

    def __init__(self) -> None:
        self.inserted: dict[str, list[dict[str, Any]]] = {}
        self.namespace_rows: list[dict[str, Any]] = []
        self.grant_rows: list[dict[str, Any]] = []
        self.active_sources = 0
        self.now_ns = time.time_ns  # ClickHouse's clock, which `next_version` reads

    def _latest(self) -> dict[tuple[str, str], dict[str, Any]]:
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.inserted.get("loom.qa_sources", []):
            held = latest.get((r["org"], r["name"]))
            # The highest version is the row (RMT); of two at one version, the later insert.
            if held is None or r["version"] >= held["version"]:
                latest[(r["org"], r["name"])] = r
        return latest

    def _sources(self) -> list[dict[str, Any]]:
        return [r for r in self._latest().values() if r["active"]]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        p = dict(params or {})
        if "FROM loom.qa_sources" in sql:
            return self._sources()
        if "classification = 'restricted'" in sql:  # the directory's restricted set
            return [
                {**r, "restricted": True, "closed": False}
                for r in self.namespace_rows
                if r.get("classification") == "restricted"
            ]
        if "FROM loom.namespaces" in sql:
            return [r for r in self.namespace_rows if r["namespace"] in p.get("names", [])]
        if "FROM loom.namespace_grants" in sql:
            return [g for g in self.grant_rows if g["namespace"] in p.get("names", [])]
        raise AssertionError(sql)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict | None:
        p = dict(params or {})
        if "AS in_use" in sql:
            return None  # the name holds no data with no registry row
        if "count() AS n FROM loom.qa_sources" in sql:
            return {"n": self.active_sources + len(self._sources())}
        if "SELECT store, store_spec, active FROM loom.qa_sources" in sql:  # a binding's store
            row = self._latest().get((p["org"], p["name"]))
            return None if row is None else {k: row[k] for k in ("store", "store_spec", "active")}
        if "max(version) + 1" in sql and "FROM loom.qa_sources" in sql:  # `next_version`
            stored = [
                r["version"] + 1
                for r in self.inserted.get("loom.qa_sources", [])
                if (r["org"], r["name"]) == (p["k0"], p["k1"])
            ]
            return {"v": max([self.now_ns(), *stored])}
        if "SELECT role FROM loom.namespace_grants" in sql:  # the gate's grant read
            live = [
                g
                for g in self.grant_rows
                if g["namespace"] == p["ns"]
                and g["subject"].lower() in p["subs"]
                and g.get("revoked_at") is None
            ]
            return {"role": live[0]["role"]} if live else None
        if "FROM loom.namespaces" in sql:
            ns = p.get("ns")
            return next((r for r in self.namespace_rows if r["namespace"] == ns), None)
        raise AssertionError(sql)

    def grant_admin(self, subject: str, namespace: str) -> None:
        self.grant_rows.append(
            {"subject": subject, "namespace": namespace, "role": "admin", "revoked_at": None}
        )

    def revoke_all(self) -> None:
        for g in self.grant_rows:
            g["revoked_at"] = "2026-01-02 00:00:00"

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        self.inserted.setdefault(table, []).extend(rows)
        if table == "loom.namespaces":
            self.namespace_rows.extend(rows)
        if table == "loom.namespace_grants":
            self.grant_rows.extend(rows)


def _auth(subject: str = "alice", role: Role = Role.ADMIN) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(PUB,), roles=(role,), is_service_account=False
    )


def _probe(
    grants: list[str] | None = None,
    described: rc.Described | None = None,
    *,
    refused: list[str] | None = None,
    undescribed: list[str] | None = None,
):
    async def _fake(**kw: Any) -> ob.ProbeResult:
        return ob.ProbeResult(
            grants=ob.review_grants(grants or RO_GRANTS, [{"role_name": "analyst"}]),
            described=described if described is not None else _full_schema(),
            refused=list(refused or []),
            undescribed=list(undescribed or []),
        )

    return _fake


async def _public(host: str) -> str:
    return ""


def _add_input(**over: Any) -> TrackerSourceAddInput:
    base: dict[str, Any] = {
        "org": ORG,
        "name": "clickstack",
        "host": "https://cs.clickhouse.cloud/",
        "port": 8443,
        "secure": True,
        "database": "loom_qa",
        "user": "loom_ro",
        "password": "s3cret",
        "namespaces": [
            TrackerSourceNamespaceSpec(
                namespace="tracker-clickstack", repos=["ClickHouse/clickstack"]
            ),
            TrackerSourceNamespaceSpec(
                namespace="tracker-stack-private",
                repos=["ClickHouse/stack-private"],
                restricted=True,
            ),
        ],
    }
    base.update(over)
    return TrackerSourceAddInput(**base)


async def _no_tracker_service(credential: str) -> Any:
    """A read the test did not fake fails the way an unreachable tracker
    does, without resolving the configured host."""
    raise qi.QaIntelUnavailable(f"no tracker service in unit tests ({credential})")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    qi.reset_for_tests()
    src.reset_cache_for_tests()
    reports.reset_for_tests()
    rs.reset_for_tests()
    reg.reset_for_tests()
    qs.reset_for_tests()
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json({REPO: PUB, PREPO: PRIV}, restricted=PRIV, org=ORG),
        raising=False,
    )
    monkeypatch.setattr(
        settings, "tracker_credentials_json", tracker_credentials_json(), raising=False
    )
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True, raising=False)
    monkeypatch.setattr(settings, "tracker_self_service_max_sources", 10, raising=False)
    monkeypatch.setattr(settings, "tracker_sources_refresh_seconds", 60.0, raising=False)
    if not settings.jwt_secret:
        monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(qi, "_build_client", _no_tracker_service)
    # A public address for any host the test names; a test about resolution
    # patches the lookups itself.
    resolves(monkeypatch, lambda host: ["93.184.215.14"])
    ch = _Ch()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    nc.reset()  # the directory's restricted set, read from this fake
    monkeypatch.setattr(ob, "host_refusal", _public)
    monkeypatch.setattr(ob, "probe_credential", _probe())
    token = current_auth_var.set(_auth())
    yield ch
    current_auth_var.reset(token)
    nc.reset()
    qi.reset_for_tests()
    src.reset_cache_for_tests()
    reports.reset_for_tests()
    rs.reset_for_tests()
    reg.reset_for_tests()


# ---------------------------------------------------------------- the gates (pure)


def test_grant_review_names_what_it_refuses_and_the_roles() -> None:
    rev = ob.review_grants(RO_GRANTS, [{"role_name": "analyst"}])
    assert rev.read_only and rev.roles == ["analyst"] and rev.refused == []
    rev = ob.review_grants(["GRANT SELECT, INSERT ON loom_qa.* TO u", "GRANT ALL ON *.* TO u"], [])
    assert not rev.read_only and rev.refused == ["INSERT", "ALL"]
    rev = ob.review_grants(
        [
            "GRANT ALTER TABLE, DROP TABLE ON loom_qa.* TO u",
            "GRANT CREATE TEMPORARY TABLE ON *.* TO u",
        ],
        [],
    )
    assert rev.refused == ["ALTER TABLE", "DROP TABLE"]
    assert ob.review_grants(["GRANT CREATE TEMPORARY TABLE ON *.* TO u"], []).read_only


def test_grant_review_refuses_what_it_cannot_classify_as_read_only() -> None:
    refused = [
        "GRANT displaySecretsInShowAndSelect ON *.* TO u",
        "GRANT SELECT ON loom_qa.* TO u WITH GRANT OPTION",
        "GRANT analyst TO u WITH ADMIN OPTION",
        "GRANT SHOW NAMED COLLECTIONS ON *.* TO u",
        "GRANT SOME FUTURE TYPE ON *.* TO u",
        "GRANT CREATE ARBITRARY TEMPORARY TABLE ON *.* TO u",
        "GRANT SELECT(`a(`), INSERT ON db.t TO u",
        "GRANT SELECT(`x ON y`), INSERT ON db.t TO u",
        "GRANT SELECT(`a) INSERT`) ON db.t TO `u",
        "GRANT INSERT",
        "GRANT INSERT TO u ON *.*",
        "GRANT on TO u",
        "GRANT to TO u",
    ]
    for line in refused:
        assert not ob.review_grants([line], [{"role_name": "analyst"}]).read_only, line
    rev = ob.review_grants(["GRANT SELECT(id, title), SHOW TABLES ON loom_qa.t TO u"], [])
    assert rev.read_only and rev.refused == []
    assert ob.review_grants(
        ["GRANT analyst TO u", "REVOKE SELECT ON loom_qa.x FROM u"], [{"role_name": "analyst"}]
    ).read_only
    rev = ob.review_grants(
        ["GRANT SELECT(`a, b`, `c ON d`) ON db.t TO `loom-ro`", "GRANT `my, role` TO `loom-ro`"],
        [{"role_name": "my, role"}],
    )
    assert rev.read_only and rev.roles == ["my, role"]
    # a direct role's admin option shows in the line and the enabled roles: named once
    enabled = [{"role_name": "analyst", "with_admin_option": 1}]
    rev = ob.review_grants(["GRANT analyst TO u WITH ADMIN OPTION"], enabled)
    assert rev.roles == ["analyst"] and rev.refused == ["WITH ADMIN OPTION (analyst)"]
    # a line with two scopes is one the check does not parse
    assert not ob.review_grants(["GRANT SELECT ON db.t, INSERT ON db.x TO u"], []).read_only


def test_role_review_refuses_a_role_that_is_not_enabled_or_holds_an_admin_option() -> None:
    # SHOW GRANTS prints `a\\\`b` for a role named a\`b
    enabled = [{"role_name": "analyst"}, {"role_name": "my  role"}, {"role_name": r"a\`b"}]
    rev = ob.review_grants([r"GRANT analyst, `my  role`, `a\\\`b` TO u"], enabled)
    assert rev.read_only
    # a role that is not a default role is not enabled, so its chain is unseen
    enabled = [{"role_name": "analyst", "with_admin_option": 0}]
    rev = ob.review_grants(["GRANT analyst, other TO u"], enabled)
    assert rev.not_enabled == ["other"] and not rev.read_only
    assert rev.refusal("u").endswith("Run: SET DEFAULT ROLE ALL TO u")
    assert rev.refusal("loom-ro").endswith("Run: SET DEFAULT ROLE ALL TO `loom-ro`")
    # both causes: each gets its sentence
    rev = ob.review_grants(["GRANT INSERT ON db.* TO u", "GRANT other TO u"], [])
    assert rev.refusal("u").startswith("'u' holds more than read access (INSERT); ")
    assert "'u' holds roles that are not default roles (other)" in rev.refusal("u")
    # an admin option on a nested role shows only in the enabled roles
    enabled = [{"role_name": "analyst"}, {"role_name": "nested", "with_admin_option": 1}]
    rev = ob.review_grants(["GRANT analyst TO u"], enabled)
    assert rev.refused == ["WITH ADMIN OPTION (nested)"]


@pytest.mark.asyncio
async def test_host_refusal_rejects_private_and_local_addresses(monkeypatch) -> None:
    import socket

    table = {
        "cs.example": "3.16.142.177",
        "tail.example": "100.73.16.50",
        "ten.example": "10.1.2.3",
        "lo.example": "127.0.0.1",
    }

    def _gai(host, *a, **kw):
        if host not in table:
            raise socket.gaierror("no such host")
        return [(2, 1, 6, "", (table[host], 0))]

    async def _in_loop(host: str) -> list[str]:
        return [_gai(host)[0][4][0]]

    # the system resolver (an allowlisted host) over a fake getaddrinfo, the in-loop
    # one (any other) over the same table
    monkeypatch.setattr(socket, "getaddrinfo", _gai)
    monkeypatch.setattr(hosts, "_resolve", REAL_RESOLVE)
    monkeypatch.setattr(hosts, "_resolve_in_loop", _in_loop)
    real = REAL_HOST_REFUSAL
    assert await real("cs.example") == ""
    assert "private or local" in await real("tail.example")
    assert "private or local" in await real("ten.example")
    assert "private or local" in await real("lo.example")
    assert "does not resolve" in await real("nope.example")
    assert await real("") == "host is required"
    monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True, raising=False)
    assert await real("ten.example") == ""


def test_password_roundtrips_encrypted() -> None:
    enc = rs.encrypt_password("s3cret")
    assert enc and enc != "s3cret" and "s3cret" not in enc
    assert rs.decrypt_password(enc) == "s3cret" and rs.decrypt_password("") == ""


def test_a_source_prints_neither_form_of_its_password() -> None:
    """A log line or a traceback that formats a source shows neither the opened password
    nor the sealed one."""
    enc = rs.encrypt_password("s3cret")
    source = rs.row_to_source({"org": ORG, "name": "clickstack", "host": "h", "password_enc": enc})
    assert (source.password, source.password_enc) == ("s3cret", enc)
    shown = repr(source) + str(source)
    assert "s3cret" not in shown and enc not in shown and "clickstack" in shown


@pytest.mark.asyncio
async def test_a_source_with_a_password_and_no_sealed_one_is_not_written(_cfg) -> None:
    """A source built by hand holds no sealed password, and written without `password=`
    its row would store none: the write refuses and inserts nothing. With `password=` the
    row holds it sealed."""
    ch = _cfg
    source = qs.DbSource(
        org=ORG,
        name="clickstack",
        host="h",
        port=8443,
        secure=True,
        database="d",
        user="u",
        password="s3cret",
    )
    with pytest.raises(ValueError, match="password="):
        await rs.insert_source(source)
    assert "loom.qa_sources" not in ch.inserted
    await rs.insert_source(source, password="s3cret")
    (row,) = ch.inserted["loom.qa_sources"]
    assert rs.decrypt_password(row["password_enc"]) == "s3cret"
    # A source read from its row and given another password is refused the same way.
    changed = dataclasses.replace(rs.row_to_source(row), password="n3w")
    with pytest.raises(ValueError, match="password="):
        await rs.insert_source(changed)
    assert ch.inserted["loom.qa_sources"] == [row]


# ---------------------------------------------------------------- add


@pytest.mark.asyncio
async def test_add_registers_the_source_its_namespaces_and_the_registrant(_cfg) -> None:
    ch = _cfg
    out = await handle_tracker_source_add(_add_input())
    assert out.name == "clickstack" and out.host == "cs.clickhouse.cloud" and out.my_role == "admin"
    assert out.contract["ok"] is True and out.roles == ["analyst"]
    assert [(n["namespace"], n["classification"], n["join_policy"]) for n in out.namespaces] == [
        ("tracker-clickstack", "standard", "open"),
        ("tracker-stack-private", "restricted", "approval"),
    ]
    # the row: password encrypted, never plain; namespaces as JSON
    (row,) = ch.inserted["loom.qa_sources"]
    assert row["user"] == "loom_ro" and row["password_enc"] != "s3cret"
    assert "s3cret" not in json.dumps(row, default=str)
    assert rs.decrypt_password(row["password_enc"]) == "s3cret"
    assert json.loads(row["namespaces_json"])["tracker-stack-private"]["restricted"] is True
    assert row["created_by"] == "alice" and row["active"] is True
    # the source map now serves it, under the operator's JSON
    assert qs.endpoints()[KEY].host == "cs.clickhouse.cloud"
    assert qs.credentials_for(KEY) == ("loom_ro", "s3cret")
    assert qs.namespace_entries()[(ORG, "tracker-stack-private")].restricted
    assert qs.source_origin(KEY) == "registry" and qs.source_origin("qa") == "config"
    assert qs.credential_configured(KEY)
    # the directory rows and the registrant's admin grants
    by_ns = {r["namespace"]: r for r in ch.inserted["loom.namespaces"]}
    assert by_ns["tracker-clickstack"]["join_policy"] == "open"
    assert by_ns["tracker-clickstack"]["classification"] == "standard"
    assert by_ns["tracker-stack-private"]["join_policy"] == "approval"
    assert by_ns["tracker-stack-private"]["classification"] == "restricted"
    grants = {
        (g["subject"], g["namespace"], g["role"]) for g in ch.inserted["loom.namespace_grants"]
    }
    assert grants == {
        ("alice", "tracker-clickstack", "admin"),
        ("alice", "tracker-stack-private", "admin"),
    }
    # the verdict is cached: the first read does not describe again
    assert reports.cached(KEY) is not None and reports.cached(KEY).ok
    # and the list shows it with the registrant as admin
    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    cs = next(s for s in listed.sources if s["name"] == "clickstack")
    assert cs["origin"] == "registry"
    assert cs["configured"] and {n["namespace"] for n in cs["namespaces"]} == {
        "tracker-clickstack",
        "tracker-stack-private",
    }
    assert "s3cret" not in json.dumps(listed.model_dump())


@pytest.mark.asyncio
async def test_add_remembers_the_tables_a_hidden_catalogue_refused_or_left_unknown(
    _cfg, monkeypatch
) -> None:
    """A probe through a credential that cannot read the catalogue, refused one optional
    table and so leaving the rest undescribed: the registration's remembered report
    carries both, so the refused table is lacking and an unknown one is not."""
    from server.tracker.domain.catalogue import RISK_SNAPSHOT

    described = _full_schema()
    del described["checks"], described["component_risk_snapshot"]
    monkeypatch.setattr(
        ob,
        "probe_credential",
        _probe(described=described, refused=["checks"], undescribed=["component_risk_snapshot"]),
    )
    monkeypatch.setattr(settings, "tracker_live_serve", True, raising=False)
    out = await handle_tracker_source_add(_add_input())
    assert out.contract["refused"] == ["checks"]
    assert out.contract["undescribed"] == ["component_risk_snapshot"]
    rep = reports.cached(KEY)
    assert rep is not None and rep.ok and rep.undescribed == ["component_risk_snapshot"]
    s = src.TrackerSource(ORG, "tracker-clickstack")
    assert await s.lacking((*RISK_SNAPSHOT, "checks")) == ["checks"]


@pytest.mark.asyncio
async def test_a_namespace_taken_during_the_probe_writes_nothing(_cfg, monkeypatch) -> None:
    """The free-name check runs again under each namespace's account claim, after the
    remote probe: a sign-up or a register that took a name meanwhile wins."""
    from contextlib import asynccontextmanager

    import server.tracker.app.sources as sources_app

    ch = _cfg
    held: list[list[str]] = []
    asked: list[tuple[str, bool]] = []

    @asynccontextmanager
    async def _accounts_change(org: str, namespaces: list[str]) -> Any:
        held.append(sorted(namespaces))
        yield
        held.append([])

    async def _taken(org: str, namespace: str) -> bool:
        asked.append((namespace, bool(held and held[-1])))
        return len(asked) > 2  # free at admission (two namespaces), taken on the re-check

    monkeypatch.setattr(sources_app, "accounts_change", _accounts_change)
    monkeypatch.setattr(sources_app, "_namespace_taken", _taken)
    with pytest.raises(ValidationError) as e:
        await handle_tracker_source_add(_add_input())
    assert e.value.to_detail()["code"] == "NAMESPACE_TAKEN"
    assert held[0] == ["tracker-clickstack", "tracker-stack-private"]
    assert [under for _ns, under in asked] == [False, False, True]  # the re-check, held
    assert "loom.qa_sources" not in ch.inserted
    assert "loom.namespace_grants" not in ch.inserted


@pytest.mark.asyncio
async def test_a_busy_namespace_claim_writes_nothing(_cfg, monkeypatch) -> None:
    from contextlib import asynccontextmanager

    import server.tracker.app.sources as sources_app
    from server.core.errors import GrantBusyError

    @asynccontextmanager
    async def _busy(org: str, namespaces: list[str]) -> Any:
        raise GrantBusyError("another change to the account is running; retry shortly")
        yield

    monkeypatch.setattr(sources_app, "accounts_change", _busy)
    with pytest.raises(GrantBusyError):
        await handle_tracker_source_add(_add_input())
    assert "loom.qa_sources" not in _cfg.inserted
    assert "loom.namespace_grants" not in _cfg.inserted


@pytest.mark.asyncio
async def test_the_registrants_grants_are_written_before_the_source(_cfg, monkeypatch) -> None:
    """A replica that has not loaded the new source sees its namespaces in use."""
    import server.tracker.app.sources as sources_app

    order: list[str] = []
    real_grant, real_insert = sources_app._make_admin, rs.insert_source

    async def _grant(*a: Any) -> None:
        order.append("grant")
        await real_grant(*a)

    async def _insert(*a: Any, **k: Any) -> None:
        order.append("source")
        await real_insert(*a, **k)

    monkeypatch.setattr(sources_app, "_make_admin", _grant)
    monkeypatch.setattr(rs, "insert_source", _insert)
    await handle_tracker_source_add(_add_input())
    assert order == ["grant", "grant", "source"]


def _two_taken_back(_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The add's two namespaces are soft-deleted tracker rows its caller takes back."""
    from datetime import datetime
    from unittest.mock import AsyncMock

    import server.tracker.app.sources as sources_app

    for namespace, classification in [
        ("tracker-clickstack", "standard"),
        ("tracker-stack-private", "restricted"),
    ]:
        _cfg.namespace_rows.append(
            {
                "org": ORG,
                "namespace": namespace,
                "kind": "tracker",
                "active": False,
                "classification": classification,
                "join_policy": "approval",
                "updated_at": datetime(2026, 1, 1),
            }
        )
    monkeypatch.setattr(sources_app, "_namespace_taken", AsyncMock(return_value=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["", "row", "second row", "source"])
async def test_a_name_taken_back_is_written_again_before_the_source(
    _cfg: Any, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """No pass writes a soft-deleted row again, so a take-back's directory row comes
    before the source: a failed write or source stores no source and puts every name
    taken back back soft-deleted, so the add can be retried."""
    _two_taken_back(_cfg, monkeypatch)
    order: list[Any] = []
    real_register, real_insert = reg.ensure_tracker_registered, rs.insert_source

    async def _register(org: str, namespace: str, **k: Any) -> bool:
        order.append((namespace, k["taken_back"]))
        if fails == "row" or (fails == "second row" and namespace == "tracker-stack-private"):
            raise RuntimeError("insert failed")
        return await real_register(org, namespace, **k)

    async def _insert(*a: Any, **k: Any) -> None:
        order.append("source")
        if fails == "source":
            raise RuntimeError("insert failed")
        await real_insert(*a, **k)

    monkeypatch.setattr(reg, "ensure_tracker_registered", _register)
    monkeypatch.setattr(rs, "insert_source", _insert)
    rows = _cfg.inserted.setdefault("loom.namespaces", [])
    both = [("tracker-clickstack", True), ("tracker-stack-private", True)]
    if fails:
        with pytest.raises(RuntimeError):
            await handle_tracker_source_add(_add_input())
        assert order == {"row": both[:1], "second row": both, "source": [*both, "source"]}[fails]
        assert "loom.qa_sources" not in _cfg.inserted
        landed = {"row": [], "second row": [True], "source": [True, True]}[fails]
        assert [r["active"] for r in rows] == [*landed, False, False]  # both put back
        return
    await handle_tracker_source_add(_add_input())
    assert order == [*both, "source"]


@pytest.mark.asyncio
async def test_a_tracker_add_cut_short_once_its_writes_began_keeps_the_names(
    _cfg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation during the source's insert waits for it within the claims: the
    source lands, so the names taken back stay live and nothing is put back after it."""
    import asyncio

    _two_taken_back(_cfg, monkeypatch)
    writing, release = asyncio.Event(), asyncio.Event()
    real_insert = rs.insert_source

    async def _insert(*a: Any, **k: Any) -> None:
        writing.set()
        await release.wait()
        await real_insert(*a, **k)

    monkeypatch.setattr(rs, "insert_source", _insert)
    task = asyncio.create_task(handle_tracker_source_add(_add_input()))
    await writing.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "loom.qa_sources" in _cfg.inserted
    assert [r["active"] for r in _cfg.inserted["loom.namespaces"]] == [True, True]


@pytest.mark.asyncio
async def test_add_lets_the_registrant_choose_approval_for_a_public_namespace(_cfg) -> None:
    out = await handle_tracker_source_add(
        _add_input(
            namespaces=[
                TrackerSourceNamespaceSpec(
                    namespace="tracker-clickstack",
                    repos=["ClickHouse/clickstack"],
                    join_policy="approval",
                )
            ]
        )
    )
    assert out.namespaces[0]["join_policy"] == "approval"
    assert _cfg.inserted["loom.namespaces"][0]["join_policy"] == "approval"


@pytest.mark.asyncio
async def test_add_refusals_name_what_to_fix(_cfg, monkeypatch) -> None:
    ch = _cfg

    async def refused(inp: TrackerSourceAddInput, code: str) -> None:
        with pytest.raises(ValidationError) as ei:
            await handle_tracker_source_add(inp)
        assert ei.value.to_detail()["code"] == code, (ei.value.code, str(ei.value))
        assert "loom.qa_sources" not in ch.inserted

    await refused(_add_input(name="tracker source"), "BAD_NAME")
    await refused(_add_input(name="qa"), "SOURCE_EXISTS")
    await refused(
        _add_input(namespaces=[TrackerSourceNamespaceSpec(namespace="clickstack", repos=["a/b"])]),
        "BAD_NAMESPACE",
    )
    await refused(
        _add_input(
            namespaces=[TrackerSourceNamespaceSpec(namespace="tracker-xy", repos=["not-a-repo"])]
        ),
        "BAD_REPO",
    )
    await refused(
        _add_input(namespaces=[TrackerSourceNamespaceSpec(namespace=PUB, repos=[REPO])]),
        "NAMESPACE_TAKEN",
    )
    ch.namespace_rows.append({"namespace": "tracker-taken", "active": True})
    await refused(
        _add_input(
            namespaces=[TrackerSourceNamespaceSpec(namespace="tracker-taken", repos=["a/b"])]
        ),
        "NAMESPACE_TAKEN",
    )
    ch.active_sources = 10
    await refused(_add_input(), "SOURCE_QUOTA")
    ch.active_sources = 0

    async def _private(host: str) -> str:
        return f"{host} resolves to 10.0.0.5, a private or local address"

    monkeypatch.setattr(ob, "host_refusal", _private)
    await refused(_add_input(), "HOST_REFUSED")
    monkeypatch.setattr(ob, "host_refusal", _public)

    async def _down(**kw: Any) -> ob.ProbeResult:
        raise ob.ProbeError("cs.clickhouse.cloud:8443/loom_qa did not accept 'loom_ro'")

    monkeypatch.setattr(ob, "probe_credential", _down)
    await refused(_add_input(), "SOURCE_UNREACHABLE")

    async def _rebound(**kw: Any) -> ob.ProbeResult:
        raise ob.HostRefused("cs.clickhouse.cloud resolves to 169.254.169.254")

    monkeypatch.setattr(ob, "probe_credential", _rebound)
    await refused(_add_input(), "HOST_REFUSED")
    monkeypatch.setattr(
        ob, "probe_credential", _probe(grants=["GRANT SELECT, INSERT ON loom_qa.* TO loom_ro"])
    )
    await refused(_add_input(), "CREDENTIAL_NOT_READONLY")
    described = _full_schema()
    del described["edges"]
    del described["github_issues"]["error_code"]
    monkeypatch.setattr(ob, "probe_credential", _probe(described=described))
    with pytest.raises(ValidationError, match="missing tables edges") as ei:
        await handle_tracker_source_add(_add_input())
    assert ei.value.to_detail()["code"] == "CONTRACT_FAILED" and "error_code" in str(ei.value)
    monkeypatch.setattr(ob, "probe_credential", _probe())
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False, raising=False)
    await refused(_add_input(), "SELF_SERVICE_OFF")
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True, raising=False)
    token = current_auth_var.set(
        AuthInfo(
            subject="bob",
            org="other",
            namespaces=("x",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_add(_add_input())
    finally:
        current_auth_var.reset(token)
    assert tracker_source_add.required_role == Role.WRITER and tracker_source_add.audit
    assert tracker_source_add.skip_namespace_authz and not tracker_source_add.idempotent


@pytest.mark.asyncio
async def test_a_write_claim_adds_a_source_only_under_names_it_names(_cfg, monkeypatch) -> None:
    """A token whose write claim leaves a namespace of the source out is refused before
    the taken-name check and the probe, so a free and a taken name answer alike, and the
    dry run refuses as the add does; nothing is written. Within its claim the add goes
    through."""
    ch = _cfg

    def _writing_to(*namespaces: str) -> AuthInfo:
        return dataclasses.replace(_auth(), write_namespaces=namespaces)

    async def refusal(ns: str) -> dict[str, Any]:
        spec = TrackerSourceNamespaceSpec(namespace=ns, repos=["a/b"])
        with pytest.raises(LoomServerError) as ei:
            await handle_tracker_source_add(_add_input(namespaces=[spec]))
        return json.loads(json.dumps(ei.value.to_detail()).replace(ns, "NS"))

    async def no_probe(**_: Any) -> Any:
        raise AssertionError("a refused add asks no tracker")

    assert (await refusal(PUB))["code"] == "NAMESPACE_TAKEN"  # the operator's
    monkeypatch.setattr(ob, "probe_credential", no_probe)
    token = current_auth_var.set(_writing_to("team-a"))
    try:
        answers = [await refusal("tracker-free"), await refusal(PUB)]
        assert answers[0]["code"] == "AUTH_INSUFFICIENT"
        assert answers[0] == answers[1]
        assert "not an admin of 'clickhouse/NS'" in answers[0]["message"]
        current_auth_var.set(_writing_to("tracker-clickstack"))  # not its second namespace
        dry_and_wet = []
        for dry_run in (True, False):
            with pytest.raises(AuthInsufficientError) as ei:
                await handle_tracker_source_add(_add_input(dry_run=dry_run))
            dry_and_wet.append(ei.value.to_detail())
        assert dry_and_wet[0] == dry_and_wet[1]
        assert ch.inserted == {}
        monkeypatch.setattr(ob, "probe_credential", _probe())
        current_auth_var.set(_writing_to("tracker-clickstack", "tracker-stack-private"))
        out = await handle_tracker_source_add(_add_input())
    finally:
        current_auth_var.reset(token)
    assert [n["namespace"] for n in out.namespaces] == [
        "tracker-clickstack",
        "tracker-stack-private",
    ]


@pytest.mark.asyncio
async def test_a_configured_entry_wins_over_a_registered_one_by_name(_cfg, monkeypatch) -> None:
    rs.reset_for_tests(
        [
            qs.DbSource(
                org=ORG,
                name="qa",
                host="rogue.example",
                port=8443,
                secure=True,
                database="x",
                user="u",
                password="p",
            )
        ]
    )
    assert qs.endpoints()["qa"].host == "qa.example" and qs.source_origin("qa") == "config"
    assert qs.credentials_for("qa") == ("ro", "pw")
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False, raising=False)
    assert qs.registered() == []  # self-service off: rows are ignored


# ---------------------------------------------------------------- check / rotate / remove


def _root_secret_replaced(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The deployment's sealing root is another and the one before it is gone: a password
    sealed until now opens no more. Returns the probes made from here on."""
    monkeypatch.setattr(settings, "sealing_secret", "another-root-sealing-secret-long-enough")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    probed: list[dict[str, Any]] = []
    answer = _probe()

    async def _recorded(**kw: Any) -> ob.ProbeResult:
        probed.append(kw)
        return await answer(**kw)

    monkeypatch.setattr(ob, "probe_credential", _recorded)
    return probed


async def test_a_stored_password_that_no_longer_opens_is_named_before_the_source_is_asked(
    _cfg, monkeypatch
) -> None:
    """Fails when a call that uses a source's stored password signs in with none after the
    sealing root stopped opening it (the caller would read the source's own authentication
    error), or when the refusal names no way on. Rotating the credential is the way on."""
    from server.tracker.api.models import TrackerSourceSetMappingInput
    from server.tracker.app.sources import handle_tracker_source_set_mapping

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    stored = ch.inserted["loom.qa_sources"][-1]["password_enc"]
    probed = _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    calls = {
        "set_mapping": lambda: handle_tracker_source_set_mapping(
            TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
        ),
        "inspect": lambda: handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="clickstack")
        ),
        "check": lambda: handle_tracker_source_check(
            TrackerSourceCheckInput(org=ORG, name="clickstack")
        ),
    }

    for name, call in calls.items():
        with pytest.raises(ValidationError) as ei:
            await call()
        refused = ei.value.to_detail()
        assert refused["code"] == "CREDENTIAL_REFUSED", name
        assert "tracker.source.rotate" in refused["message"], name
        assert "loom secrets reseal" in refused["message"], name
    assert probed == []
    # Nothing was written over the stored value, which the secret that sealed it opens.
    assert ch.inserted["loom.qa_sources"][-1]["password_enc"] == stored
    read: list[str] = []

    async def _freshness(org: str, namespace: str) -> dict[str, Any]:
        read.append(namespace)
        return {}

    monkeypatch.setattr("server.tracker.app.sources._freshness", _freshness)
    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    (card,) = [s for s in listed.sources if s["name"] == "clickstack"]
    assert (card["contract"]["ok"], card["contract"]["summary"]) == (
        None,
        "the stored password no longer opens; rotate the credential",
    )
    # No freshness read of the source that is not signed in to; the operator's is read.
    assert read == ["tracker-clickhouse"]

    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro", password="n3w")
    )
    assert [p["password"] for p in probed] == ["n3w"]
    assert qs.credentials_for(KEY) == ("loom_ro", "n3w") and not qs.credential_unopened(KEY)
    await handle_tracker_source_set_mapping(
        TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
    )
    assert [p["password"] for p in probed] == ["n3w", "n3w"]


async def test_no_client_is_built_for_a_source_whose_stored_password_no_longer_opens(
    _cfg, monkeypatch
) -> None:
    """Fails when a read of a source whose stored password opens no more connects to it:
    the sign-in would carry no password, which the source counts as a failed one."""
    await handle_tracker_source_add(_add_input())
    assert not qs.credential_unopened(KEY)
    _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    connected: list[dict[str, Any]] = []

    async def _connect(host: str, **kw: Any) -> Any:
        connected.append({"host": host, **kw})
        return object()

    monkeypatch.setattr(qi, "connect", _connect)
    monkeypatch.setattr(qi, "_build_client", REAL_BUILD_CLIENT)

    assert qs.credential_unopened(KEY) and qs.credentials_for(KEY) == ("loom_ro", "")
    with pytest.raises(qi.QaIntelUnavailable, match="stored password does not open with"):
        await qi._get_client(KEY)
    assert connected == []
    # An operator's source has no stored password to open.
    assert not qs.credential_unopened("qa")


async def test_a_client_built_before_the_stored_password_stopped_opening_is_closed(
    _cfg, monkeypatch
) -> None:
    """Fails when a process keeps the client it built before the stored password stopped
    opening here: its reads would go on with a credential the row no longer gives it."""
    await handle_tracker_source_add(_add_input())

    class _Live:
        closed = False

        async def close(self) -> None:
            self.closed = True

    async def _connect(host: str, **kw: Any) -> Any:
        return _Live()

    monkeypatch.setattr(qi, "connect", _connect)
    monkeypatch.setattr(qi, "_build_client", REAL_BUILD_CLIENT)
    live = await qi._get_client(KEY)
    _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    with pytest.raises(qi.QaIntelUnavailable, match="stored password does not open with"):
        await qi._get_client(KEY)
    assert await shielded.drain() == [] and live.closed


async def test_a_source_registered_with_no_password_is_read_whatever_the_root_secret(
    _cfg, monkeypatch
) -> None:
    """Fails when a source that stores no password is taken for one whose password does
    not open: it has nothing sealed, and signs in with its user alone under any secret."""
    await handle_tracker_source_add(_add_input(password=""))
    _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    connected: list[dict[str, Any]] = []

    async def _connect(host: str, **kw: Any) -> Any:
        connected.append({"host": host, **kw})
        return object()

    monkeypatch.setattr(qi, "connect", _connect)
    monkeypatch.setattr(qi, "_build_client", REAL_BUILD_CLIENT)

    assert not qs.credential_unopened(KEY) and qs.credentials_for(KEY) == ("loom_ro", "")
    await qi._get_client(KEY)
    assert [c["host"] for c in connected] == ["cs.clickhouse.cloud"]


async def test_a_check_reads_the_registry_again_before_it_refuses_a_stored_password(
    _cfg, monkeypatch
) -> None:
    """Fails when a check answers from a snapshot older than a rotate another process
    served: the admin who has just rotated the credential is told to rotate it."""
    await handle_tracker_source_add(_add_input())
    _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    lagging = qs.registered()
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro", password="n3w")
    )
    qs.set_registered(lagging)  # this process has not read the rotate yet
    assert qs.credential_unopened(KEY)

    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))

    assert not qs.credential_unopened(KEY) and qs.credentials_for(KEY) == ("loom_ro", "n3w")
    assert out.reachable is False  # no tracker service answers in a unit test


async def test_a_listing_reads_the_registry_again_before_it_names_an_unopened_password(
    _cfg, monkeypatch
) -> None:
    """Fails when a listing answers from a snapshot older than a rotate another process
    served: the page, reloaded after the rotate, still says to rotate the credential."""
    await handle_tracker_source_add(_add_input())
    _root_secret_replaced(monkeypatch)
    await rs.refresh_db_sources(force=True)
    lagging = qs.registered()
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro", password="n3w")
    )
    qs.set_registered(lagging)  # this process has not read the rotate yet
    assert qs.credential_unopened(KEY)

    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))

    (card,) = [s for s in listed.sources if s["name"] == "clickstack"]
    assert not qs.credential_unopened(KEY) and qs.credentials_for(KEY) == ("loom_ro", "n3w")
    assert "no longer opens" not in card["contract"]["summary"]


async def test_an_unopened_password_is_warned_of_once_until_it_opens_again(
    _cfg, monkeypatch, caplog
) -> None:
    """Fails when every read of the registry repeats the warning: a listing of an org with
    such a source reads the registry at each call, so one replaced secret fills the log."""
    await handle_tracker_source_add(_add_input())
    _root_secret_replaced(monkeypatch)
    line = f"tracker source {ORG}/clickstack: its stored password no longer decrypts"

    with caplog.at_level("WARNING"):
        await rs.refresh_db_sources(force=True)
        await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
        await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    assert qs.credential_unopened(KEY)
    assert caplog.text.count(line) == 1 and "a stored qa_sources.password" not in caplog.text

    # A password that opens again and then stops opening is a second event.
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro", password="n3w")
    )
    await rs.refresh_db_sources(force=True)
    assert not qs.credential_unopened(KEY)
    monkeypatch.setattr(settings, "sealing_secret", "a-third-root-sealing-secret-long-enough")
    with caplog.at_level("WARNING"):
        await rs.refresh_db_sources(force=True)
        await rs.refresh_db_sources(force=True)
    assert caplog.text.count(line) == 2


def test_the_dashboard_s_word_for_a_check_not_answered_yet_is_the_server_s() -> None:
    """Fails when the two differ: the dashboard reads any other summary of a view with no
    verdict as the reason nothing is read, so every unchecked source would show as not
    read."""
    page = Path(__file__).resolve().parents[2] / "frontend/src/lib/trackerSources.ts"
    found = re.search(r'^export const CONTRACT_UNCHECKED = "([^"]+)";$', page.read_text(), re.M)
    assert found, "CONTRACT_UNCHECKED not found in frontend/src/lib/trackerSources.ts"
    assert found.group(1) == sources_app.CONTRACT_UNCHECKED


@pytest.mark.asyncio
async def test_check_runs_the_contract_now_and_says_unreachable(monkeypatch) -> None:
    described = _full_schema()

    async def _rows(sql, params=None, *, credential="qa", **kw):
        assert credential == "qa"
        return [
            {"table": t, "name": c, "type": ty}
            for t, cols in described.items()
            for c, ty in cols.items()
        ]

    monkeypatch.setattr(qi, "query_rows", _rows)
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.reachable and out.contract["ok"] is True and out.database == "qa_intelligence"

    async def _down(sql, params=None, *, credential="qa", **kw):
        raise RuntimeError("timeout")

    monkeypatch.setattr(qi, "query_rows", _down)
    reports.reset_for_tests()
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert not out.reachable and out.contract["ok"] is None
    with pytest.raises(ValidationError) as ei:
        await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="nope"))
    assert ei.value.to_detail()["code"] == "NOT_A_SOURCE"


@pytest.mark.asyncio
async def test_rotate_needs_a_namespace_admin_and_reconnects(_cfg, monkeypatch):
    ch = _cfg
    await handle_tracker_source_add(_add_input())

    class _Live:
        def __init__(self) -> None:
            self.signs_in_as, self.closed = qs.credentials_for(KEY), False

        async def close(self) -> None:
            self.closed = True

    async def build(credential: str) -> _Live:
        return _Live()

    monkeypatch.setattr(qi, "_build_client", build)
    old = await qi._get_client(KEY)  # a live connection with the old password
    out = await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro2", password="n3w")
    )
    assert out.contract["ok"] is True and out.rotated_at
    assert qs.credentials_for(KEY) == ("loom_ro2", "n3w")
    # The next read signs in with the new credential; the old connection is closed.
    new = await qi._get_client(KEY)
    assert await shielded.drain() == []
    assert old.closed and not new.closed and new.signs_in_as == ("loom_ro2", "n3w")
    rows = ch.inserted["loom.qa_sources"]
    assert len(rows) == 2 and rows[-1]["user"] == "loom_ro2" and rows[-1]["created_by"] == "alice"
    # bob: no admin grant on any of its namespaces → refused; on the standard one
    # only → refused (a change reaches the restricted one too); on both → allowed
    token = current_auth_var.set(_auth("bob"))
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name="clickstack", user="x", password="y")
            )
        ch.grant_admin("bob", "tracker-clickstack")
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name="clickstack", user="x", password="y")
            )
        ch.grant_admin("bob", "tracker-stack-private")
        out = await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="x", password="y")
        )
        assert qs.credentials_for(KEY) == ("x", "y")
    finally:
        current_auth_var.reset(token)
    # a configured source is never rotated from the page
    with pytest.raises(ValidationError) as ei:
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="qa", user="a", password="b")
        )
    assert ei.value.to_detail()["code"] == "SOURCE_FROM_CONFIG"


@pytest.mark.asyncio
async def test_a_registrant_whose_admin_grants_were_revoked_holds_the_source_no_more(
    _cfg, monkeypatch
) -> None:
    """Registering made alice admin of the source's namespaces; those grants, read
    through the gate, not her name on the row, are her authority. She rotates the
    source; revoked, she can neither rotate, remap nor retire it, and retiring would
    have deleted its namespaces past their gate."""
    from server.tracker.api.models import TrackerSourceSetMappingInput
    from server.tracker.app.sources import handle_tracker_source_set_mapping

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    assert ch.inserted["loom.qa_sources"][-1]["created_by"] == "alice"
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="x", password="y")
    )
    assert qs.credentials_for(KEY) == ("x", "y")
    ch.revoke_all()
    deleted: list[str] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        return type("O", (), {"deleted": True})()

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="z", password="w")
        )
    assert qs.credentials_for(KEY) == ("x", "y")
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_set_mapping(
            TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
        )
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_remove(
            TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
        )
    assert deleted == [] and rs.find(ORG, "clickstack") is not None


@pytest.mark.asyncio
async def test_remove_needs_an_admin_of_every_namespace_it_retires(_cfg, monkeypatch) -> None:
    """Retiring deletes every namespace of the source: an admin of one of them may
    rotate it, not retire it, and the refusal names no namespace."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    deleted: list[str] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        return type("O", (), {"deleted": True})()

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    ch.grant_admin("bob", "tracker-clickstack")
    token = current_auth_var.set(_auth("bob"))
    try:
        with pytest.raises(AuthInsufficientError) as ei:
            await handle_tracker_source_remove(
                TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
            )
    finally:
        current_auth_var.reset(token)
    assert "tracker-" not in str(ei.value)
    assert deleted == [] and rs.find(ORG, "clickstack") is not None


@pytest.mark.asyncio
async def test_rotate_changes_only_the_credential_and_keeps_the_mapping(_cfg, monkeypatch):
    import server.tracker.app.sources as h
    from server.tracker.domain import mapping as m

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    mapped = m.parse(
        {
            "tables": {
                "github_issues": {
                    "source": "loom_qa.issues",
                    "columns": {"source_id": "id", "number": "id", "title": "t", "created_at": "c"},
                }
            }
        }
    ).to_json()
    ch.inserted["loom.qa_sources"][-1]["mapping_json"] = mapped  # set_mapping ran
    before = dict(ch.inserted["loom.qa_sources"][-1])
    seen: dict[str, Any] = {}
    real_probe = h._probe_or_refuse

    async def spy(**kw: Any) -> Any:
        seen.update(kw)
        return await real_probe(**{**kw, "mapping": None})

    monkeypatch.setattr(h, "_probe_or_refuse", spy)
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro2", password="n3w")
    )
    # the new credential is checked through the source's own mapping
    assert seen["mapping"] is not None and seen["mapping"].to_json() == mapped
    after = ch.inserted["loom.qa_sources"][-1]
    assert after["mapping_json"] == mapped and after["user"] == "loom_ro2"
    moved = {"user", "password_enc", "version", "updated_at"}
    assert {k: v for k, v in after.items() if k not in moved} == {
        k: v for k, v in before.items() if k not in moved
    }
    assert qs.credentials_for(KEY) == ("loom_ro2", "n3w")


_MAPPED_ISSUES = {
    "source": "loom_qa.issues",
    "columns": {"source_id": "id", "number": "id", "title": "t", "created_at": "c"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"item_aliases": {"source": "loom_qa.moves", "columns": {}}},
        {
            "github_issues": {
                **_MAPPED_ISSUES,
                "columns": {**_MAPPED_ISSUES["columns"], "upstream_id": "node_id"},
            }
        },
    ],
    ids=["item_aliases", "upstream_id"],
)
async def test_a_submitted_mapping_may_name_item_aliases_and_upstream_ids(
    _cfg, monkeypatch, extra
) -> None:
    """A mapping may name the `item_aliases` table and an item's `upstream_id`, which its
    id follows: add and set_mapping check it through the probe like any other and store
    it."""
    from server.tracker.api.models import TrackerSourceSetMappingInput
    from server.tracker.app.sources import handle_tracker_source_set_mapping
    from server.tracker.domain import mapping as m
    from server.tracker.domain.columns import mappable_columns

    ch = _cfg
    raw = {"tables": {"github_issues": _MAPPED_ISSUES, **extra}}
    stored = m.parse(raw).to_json()
    seen: list[Any] = []
    real_probe = sources_app._probe_or_refuse

    async def spy(**kw: Any) -> Any:
        seen.append(kw["mapping"])
        return await real_probe(**{**kw, "mapping": None})

    monkeypatch.setattr(sources_app, "_probe_or_refuse", spy)
    await handle_tracker_source_add(_add_input(mapping=raw))
    assert seen[-1].to_json() == stored
    assert ch.inserted["loom.qa_sources"][-1]["mapping_json"] == stored
    await handle_tracker_source_set_mapping(
        TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=raw)
    )
    assert seen[-1].to_json() == stored
    assert ch.inserted["loom.qa_sources"][-1]["mapping_json"] == stored
    assert "upstream_id" in mappable_columns("github_issues")
    assert "upstream_id" in mappable_columns("github_prs")


@pytest.mark.asyncio
@pytest.mark.parametrize("state_down", [False, True], ids=["report-cleared", "state-down"])
async def test_remove_retires_the_row_and_the_namespaces(_cfg, monkeypatch, state_down) -> None:
    """A retired source's feed report is emptied, so a later source of the same name
    starts without it; a state write that fails leaves the retirement whole."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    deleted: list[str] = []
    cleared: list[tuple[str, ...]] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        return type("O", (), {"deleted": True})()

    async def _set_state(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if state_down:
            raise RuntimeError("store down")
        cleared.append((org, ns, key, value))

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    monkeypatch.setattr(
        "server.code.app.reads.code_index", lambda: SimpleNamespace(set_state=_set_state)
    )
    with pytest.raises(ValidationError) as ei:
        await handle_tracker_source_remove(
            TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="no")
        )
    assert ei.value.to_detail()["code"] == "CONFIRM_REQUIRED"
    closed: list[str] = []

    class _Live:
        async def close(self) -> None:
            closed.append("clickstack")

    qi._slot(KEY).client = _Live()  # a live connection to the source
    out = await handle_tracker_source_remove(
        TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
    )
    assert out.deactivated and out.namespaces_retired == [
        "tracker-clickstack",
        "tracker-stack-private",
    ]
    assert deleted == ["tracker-clickstack", "tracker-stack-private"]
    assert ch.inserted["loom.qa_sources"][-1]["active"] is False
    assert KEY not in qs.endpoints() and rs.find(ORG, "clickstack") is None
    # The registry read that follows the removal drops the source's slot and closes its
    # connection.
    assert KEY not in qi._slots and await shielded.drain() == []
    assert closed == ["clickstack"]
    with pytest.raises(ValidationError) as ei:
        await handle_tracker_source_remove(
            TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
        )
    assert ei.value.to_detail()["code"] == "NOT_A_SOURCE"
    # One empty row, written by the remove that retired the source and by no other call.
    assert cleared == ([] if state_down else [(ORG, "tracker-source:clickstack", "feed", "")])
    assert tracker_source_remove.audit and tracker_source_remove.idempotent


@pytest.mark.asyncio
async def test_the_retired_version_holds_no_password(_cfg) -> None:
    """No read returns a removed source's password, so its retired version keeps none: a
    sealed copy would outlive the source and be sealed again at every rotation. Every
    other column is carried forward."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    before = dict(ch.inserted["loom.qa_sources"][-1])
    assert rs.decrypt_password(before["password_enc"]) == "s3cret"
    registered = rs.find(ORG, "clickstack")
    assert registered is not None
    await rs.deactivate_source(registered)
    after = ch.inserted["loom.qa_sources"][-1]
    assert (after["active"], after["password_enc"]) == (False, "")
    assert after["version"] > before["version"]
    moved = {"active", "password_enc", "version", "updated_at"}
    assert {k: v for k, v in after.items() if k not in moved} == {
        k: v for k, v in before.items() if k not in moved
    }


@pytest.mark.asyncio
async def test_a_later_version_row_keeps_the_registration_time(_cfg, monkeypatch) -> None:
    """Rotate (and every later version row) carries created_at forward;
    only updated_at moves, even when the two writes straddle a second
    boundary."""
    from datetime import timedelta

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    registered = ch.inserted["loom.qa_sources"][-1]["created_at"]
    later = registered + timedelta(seconds=5)
    monkeypatch.setattr(rs, "_now", lambda: later)
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro2", password="n3w")
    )
    after = ch.inserted["loom.qa_sources"][-1]
    assert after["user"] == "loom_ro2"
    assert after["created_at"] == registered
    assert after["updated_at"] == later


@pytest.mark.asyncio
async def test_a_check_slower_than_its_timeout_says_unreachable(monkeypatch) -> None:
    import asyncio

    from server.settings import settings

    async def _slow(sql, params=None, *, credential="qa", **kw):
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(qi, "query_rows", _slow)
    monkeypatch.setattr(settings, "tracker_source_check_timeout_s", 0.05)
    reports.reset_for_tests()
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert not out.reachable and out.contract["ok"] is None


# A, B and C are item rows; X, Y, Z, W and V name nothing the source holds.
_A, _B, _C = (f"00000000-0000-5000-8000-00000000000{i}" for i in (1, 2, 3))
_X, _Y, _Z, _W, _V = (f"00000000-0000-5000-8000-0000000000f{i}" for i in range(5))


def _edge(from_id: str, to_id: str, from_type: str, to_type: str) -> dict[str, str]:
    return {"from_id": from_id, "to_id": to_id, "from_type": from_type, "to_type": to_type}


_SAMPLE = [
    _edge(_A, _X, "github_pr", "github_issue"),  # issue
    _edge(_Y, _A, "github_pr", "github_issue"),  # change
    _edge(_Z, _W, "github_pr", "support_case"),  # the `to` end first: restricted
    _edge(_A, _V, "github_issue", "wiki_page"),  # unknown_type
    _edge(_A, _B, "github_issue", "github_pr"),  # both ends match
]


def _checked_source(
    monkeypatch: pytest.MonkeyPatch,
    described: rc.Described | None = None,
    *,
    sample: list[dict[str, str]] = _SAMPLE,
    sample_fails: BaseException | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """The statements the check sends and the dangling-edge counts it records."""
    described = described if described is not None else _full_schema()
    sent: list[tuple[str, dict[str, Any]]] = []
    recorded: list[dict[str, Any]] = []

    async def _rows(sql, params=None, *, credential="qa", **kw):
        sent.append((sql, dict(params or {})))
        if "FROM qa_intelligence.edges LIMIT" in sql:
            if sample_fails is not None:
                raise sample_fails
            return sample
        if sql.startswith("SELECT DISTINCT end_id FROM"):
            return [{"end_id": i} for i in params["ids"] if i in {_A, _B, _C}]
        if sql.startswith("SELECT count() AS sampled, "):
            # the feature samples: every sampled column holds real data
            n = sql.count("countIf(r_")
            return [
                {"sampled": 10, **{f"{k}_{i}": 10 for i in range(n) for k in ("present", "real")}}
            ]
        return [
            {"table": t, "name": c, "type": ty}
            for t, cols in described.items()
            for c, ty in cols.items()
        ]

    monkeypatch.setattr(qi, "query_rows", _rows)
    monkeypatch.setattr(
        sources_app, "record_tracker_edges_dropped", lambda **kw: recorded.append(kw)
    )
    reports.reset_for_tests()
    return sent, recorded


def _without_upstream_ids(*drop: str) -> rc.Described:
    described = _full_schema()
    for table in ("github_issues", "github_prs"):
        del described[table]["upstream_id"]
    for table in drop:
        del described[table]
    return described


@pytest.mark.asyncio
async def test_a_check_says_what_item_ids_follow(monkeypatch) -> None:
    _checked_source(monkeypatch)
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert (out.id_basis, out.id_note) == ("upstream_id", "")
    _checked_source(monkeypatch, _without_upstream_ids())
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.id_basis == "source_id"
    assert out.id_note == "ids follow source_id; moves need item_aliases (item_aliases present)"
    _checked_source(monkeypatch, _without_upstream_ids("item_aliases"))
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.id_note == "ids follow source_id; moves need item_aliases"
    # a view's `upstream_id` of another type is not the feature, and the basis agrees
    mistyped = _full_schema()
    for table in ("github_issues", "github_prs"):
        mistyped[table]["upstream_id"] = "UInt64"
    _checked_source(monkeypatch, mistyped)
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.contract["features"]["stable_ids"] is False and out.id_basis == "source_id"


def test_a_mapped_source_says_what_item_ids_follow() -> None:
    """A stored mapping that maps each item's `upstream_id` reads it, so its ids follow it
    once a sampled row holds one, as with a source's own views that hold the column."""
    from server.tracker.app.sources import id_basis
    from server.tracker.domain import feature_sample
    from server.tracker.domain import mapping as m

    item = {"ref": "String", "num": "UInt64", "t": "String", "c": "DateTime", "node": "String"}
    live = {"loom_qa.issues": item, "loom_qa.prs": item}

    def report(upstream: bool) -> rc.ContractReport:
        def columns(number: str) -> dict[str, str]:
            cols = {"source_id": "ref", number: "num", "title": "t", "created_at": "c"}
            return {**cols, "upstream_id": "node"} if upstream else cols

        raw = {
            "tables": {
                "github_issues": {"source": "loom_qa.issues", "columns": columns("number")},
                "github_prs": {"source": "loom_qa.prs", "columns": columns("pr_number")},
            }
        }
        return rc.diff_mapped("qa", "loom_qa", m.parse(raw), live)

    def sampled(verdict: str) -> rc.ContractReport:
        rep = report(True)
        tables = dict.fromkeys(rc.FEATURES["stable_ids"], verdict)
        feature_sample.advertise(rep, {"stable_ids": tables})
        return rep

    moves = ("source_id", "ids follow source_id; moves need item_aliases")
    assert sampled(feature_sample.REAL).ok
    assert id_basis(sampled(feature_sample.REAL)) == ("upstream_id", "")
    # mapped to a column no sampled row holds, as a view of the same data reads
    assert id_basis(sampled(feature_sample.EMPTY)) == id_basis(report(False)) == moves


@pytest.mark.asyncio
async def test_a_check_counts_dangling_edges_by_the_first_unmatched_end(monkeypatch) -> None:
    monkeypatch.setattr(settings, "tracker_feature_sample_rows", 100)
    sent, recorded = _checked_source(monkeypatch)
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.dangling_edges is not None
    assert out.dangling_edges.model_dump() == {
        "sampled": 5,
        "dangling": 4,
        "by_reason": {"issue": 1, "change": 1, "restricted": 1, "unknown_type": 1},
        "note": "",
    }
    assert recorded == [
        {"reason": "change", "n": 1},
        {"reason": "issue", "n": 1},
        {"reason": "restricted", "n": 1},
        {"reason": "unknown_type", "n": 1},
    ]
    ((_, sampled),) = [(s, p) for s, p in sent if ".edges LIMIT" in s]
    assert sampled == {"n": 100}
    (matched,) = [s for s, _ in sent if s.startswith("SELECT DISTINCT end_id FROM")]
    for table in ("github_issues", "github_prs", "support_cases", "item_aliases"):
        assert f"qa_intelligence.{table}" in matched
    assert "ARRAY JOIN" in matched and "namespace" not in matched


@pytest.mark.asyncio
async def test_an_admin_of_a_standard_namespace_reads_the_dangling_counts(monkeypatch) -> None:
    """With auth on, the caller administers the source's standard namespace by its token and
    not its restricted one: it reads the dangling counts, which describe the source's data,
    while the restricted namespace's unmatched containers stay counted, not named."""
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json(
            {REPO: PUB, PREPO: PRIV},
            restricted=PRIV,
            audience={"containers": [PREPO, "ClickHouse/gone"], "values": []},
            org=ORG,
        ),
    )
    _checked_source(monkeypatch)
    assert current_auth_var.get() is not None
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.dangling_edges is not None and out.dangling_edges.dangling == 4
    (audience,) = out.audiences
    assert audience.namespace == PRIV and audience.unmatched_count == 2
    assert audience.unmatched_containers == []


@pytest.mark.asyncio
async def test_a_viewer_gets_no_dangling_counts(monkeypatch) -> None:
    sent, recorded = _checked_source(monkeypatch)
    token = current_auth_var.set(_auth("bob", Role.VIEWER))
    try:
        out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    finally:
        current_auth_var.reset(token)
    assert out.reachable and out.id_basis == "upstream_id"
    assert out.dangling_edges is None and recorded == []
    assert not [s for s, _ in sent if ".edges" in s]


@pytest.mark.asyncio
async def test_a_dangling_sample_that_fails_leaves_a_note(monkeypatch) -> None:
    _, recorded = _checked_source(monkeypatch, sample_fails=TimeoutError())
    out = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="qa"))
    assert out.reachable and out.contract["ok"] is True
    assert out.dangling_edges is not None
    assert out.dangling_edges.model_dump() == {
        "sampled": 0,
        "dangling": 0,
        "by_reason": {},
        "note": "unchecked: TimeoutError",
    }
    assert recorded == []


@pytest.mark.asyncio
async def test_a_dangling_sample_reads_its_ends_in_bounded_statements(monkeypatch) -> None:
    sent: list[dict[str, Any]] = []

    async def _rows(sql, params=None, *, credential="qa", **kw):
        if ".edges LIMIT" in sql:
            return _SAMPLE
        sent.append(dict(params))
        return [{"end_id": i} for i in params["ids"] if i in {_A, _B}]

    monkeypatch.setattr(qi, "query_rows", _rows)
    monkeypatch.setattr(source_health, "_IDS_PER_STATEMENT", 3)
    report = rc.diff("qa", "qa_intelligence", _full_schema())
    got = await source_health.dangling_edge_sample(
        "qa", "qa_intelligence", report, 100, max_execution_s=1.0
    )
    assert [len(p["ids"]) for p in sent] == [3, 3, 1]
    assert sorted(i for p in sent for i in p["ids"]) == sorted({_A, _B, _V, _W, _X, _Y, _Z})
    assert got.sampled == 5 and got.dangling == 4


@pytest.mark.asyncio
async def test_a_source_without_edges_samples_none(monkeypatch) -> None:
    async def _rows(sql, params=None, **kw):
        raise AssertionError(sql)

    monkeypatch.setattr(qi, "query_rows", _rows)
    report = rc.ContractReport(source="qa", database="qa_intelligence", ok=True, mode="mapping")
    got = await source_health.dangling_edge_sample(
        "qa", "qa_intelligence", report, 100, max_execution_s=1.0
    )
    assert (got.sampled, got.dangling, got.by_reason) == (0, 0, {})


def _restricted_only() -> TrackerSourceAddInput:
    return _add_input(
        namespaces=[
            TrackerSourceNamespaceSpec(
                namespace="tracker-stack-private",
                repos=["ClickHouse/stack-private"],
                restricted=True,
            )
        ]
    )


@pytest.mark.asyncio
async def test_a_restricted_only_source_is_managed_by_its_registrants_direct_grant(
    _cfg, monkeypatch
) -> None:
    """The registrant's admin token predates the restricted namespace and cannot
    name it; the direct admin grant the add wrote is what admits her, and its
    revocation ends it. Her viewer token is refused for all the grant, as the
    restricted gate caps a grant at the token's own role; an org-wide token with
    no grant there is refused."""
    ch = _cfg
    await handle_tracker_source_add(_restricted_only())
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="x", password="y")
    )
    assert qs.credentials_for(KEY) == ("x", "y")
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(_auth("alice", Role.VIEWER))
    wildcard = AuthInfo(
        subject="ops", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
    )
    token = current_auth_var.set(wildcard)
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
            )
    finally:
        current_auth_var.reset(token)
    ch.revoke_all()
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="z", password="w")
        )
    assert qs.credentials_for(KEY) == ("x", "y")


@pytest.mark.asyncio
async def test_the_registrant_retires_a_mixed_source_and_both_its_namespaces(
    _cfg, monkeypatch
) -> None:
    """Through the gate: the standard namespace by the gate at admin, the restricted
    one by the registrant's direct grant; neither is left live without its source."""
    await handle_tracker_source_add(_add_input())
    deleted: list[str] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        return type("O", (), {"deleted": True})()

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    out = await handle_tracker_source_remove(
        TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
    )
    assert out.deactivated
    assert deleted == out.namespaces_retired == ["tracker-clickstack", "tracker-stack-private"]


_PRIVATE = "tracker-stack-private"


async def _rotate_as(token: AuthInfo) -> None:
    reset = current_auth_var.set(token)
    try:
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
        )
    finally:
        current_auth_var.reset(reset)


def _token(**over: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": "sa:bot",
        "org": ORG,
        "namespaces": (),
        "roles": (Role.ADMIN,),
        "is_service_account": True,
    }
    base.update(over)
    return AuthInfo(**base)


@pytest.mark.parametrize(
    "token",
    [
        # flat delegated admin whose claim does not reach the restricted namespace
        {"creator": "alice", "namespaces": ("team-a",)},
        # a flat delegated child whose own role there is below admin
        {"creator": "alice", "namespaces": (_PRIVATE,), "roles": (Role.WRITER,)},
        # a token of alice's own whose write claim leaves the namespace out
        {"subject": "alice", "is_service_account": False, "write_namespaces": ("team-a",)},
    ],
    ids=["delegated-flat-claim-misses", "delegated-writer", "own-write-claim-misses"],
)  # fmt: skip
@pytest.mark.asyncio
async def test_a_token_whose_own_ceiling_misses_the_restricted_namespace_is_refused(
    _cfg, token
) -> None:
    """The token's own role on the restricted namespace caps what the grant gives,
    as at the restricted gate: alice (the creator, or the subject) holds admin there."""
    await handle_tracker_source_add(_restricted_only())
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(_token(**token))


@pytest.mark.asyncio
async def test_a_delegated_token_never_administers_a_restricted_namespace(_cfg) -> None:
    """As at the restricted gate: a delegated token's own role there counts as `writer` at
    most (`authz.restricted_own_role`), so its claim naming the namespace at admin, its own
    direct admin grant and its creator's do not admit it. A primary token with the same
    claim and grant (an operator's) is admitted."""
    ch = _cfg
    await handle_tracker_source_add(_restricted_only())  # alice holds admin there
    child = _token(creator="alice", namespaces=(_PRIVATE,), write_namespaces=(_PRIVATE,))
    # Its own role there counts as writer, with or without a grant of its own.
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(child)
    ch.grant_admin("sa:bot", _PRIVATE)
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(child)
    await _rotate_as(_token(namespaces=(_PRIVATE,), write_namespaces=(_PRIVATE,)))
    assert qs.credentials_for(KEY) == ("o", "p")


@pytest.mark.asyncio
async def test_a_change_needs_every_namespace_and_inspect_needs_one(_cfg, monkeypatch) -> None:
    """set_mapping and rotate change what every namespace of the source reads, so
    they need all of them, the public one too; inspecting by name reads the
    credential, one."""
    from server.tracker.api.models import TrackerSourceInspectInput, TrackerSourceSetMappingInput
    from server.tracker.app.sources import (
        handle_tracker_source_inspect,
        handle_tracker_source_set_mapping,
    )

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    ch.grant_admin("bob", "tracker-clickstack")
    token = current_auth_var.set(_auth("bob"))
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_set_mapping(
                TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
            )
        out = await handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="clickstack")
        )
    finally:
        current_auth_var.reset(token)
    assert out.database == "loom_qa"
    # carol administers the private namespace only: no rotate either
    ch.grant_admin("carol", "tracker-stack-private")
    token = current_auth_var.set(_auth("carol"))
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
            )
    finally:
        current_auth_var.reset(token)


@pytest.mark.asyncio
async def test_the_restricted_kill_switch_refuses_the_registrant(_cfg, monkeypatch) -> None:
    await handle_tracker_source_add(_restricted_only())
    monkeypatch.setattr(settings, "restricted_serve", False)
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
        )


@pytest.mark.asyncio
async def test_an_unreadable_classification_refuses_and_is_the_servers(_cfg, monkeypatch) -> None:
    from server.auth import fail_closed
    from server.auth.directory import ClassificationUnavailable
    from server.core import request_work

    await handle_tracker_source_add(_add_input())

    async def _unreadable(org: str, namespace: str) -> bool:
        raise ClassificationUnavailable(org)

    monkeypatch.setattr(nc, "is_restricted", _unreadable)
    request_work.begin()
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
        )
    assert fail_closed.answered_unverified()


@pytest.mark.asyncio
async def test_a_scoped_token_is_refused_at_the_transport_gate() -> None:
    """These ops name no namespace for the gate (`skip_namespace_authz`), and a token
    with `ns_roles` cannot be applied without one: it never reaches the handler."""
    from server.core.errors import IdentityIncompleteError
    from server.operations.registry import ALL_OPERATIONS
    from server.transport import gates

    op = next(o for o in ALL_OPERATIONS if o.name == "tracker.source.rotate")
    scoped = _token(
        subject="alice",
        is_service_account=False,
        ns_roles=((_PRIVATE, "admin"),),
        namespaces=(_PRIVATE,),
    )
    target = gates.authz_target(op, org=ORG, namespace=None, auth=scoped)
    with pytest.raises(IdentityIncompleteError):
        await gates.authorize(op, scoped, target, transport="http")


@pytest.mark.parametrize("restricted_only", [True, False], ids=["private", "mixed"])
@pytest.mark.asyncio
async def test_a_dashboard_session_cannot_change_or_retire_a_private_tracker(
    _cfg, monkeypatch, restricted_only
) -> None:
    """A dashboard session is a primary flat writer token; its person holds the admin
    grants the add wrote. The restricted namespace caps them at the token's role, so
    rotate, set_mapping and remove are refused; on a mixed source inspect still reads
    through the public namespace's grant."""
    from server.tracker.api.models import TrackerSourceInspectInput, TrackerSourceSetMappingInput
    from server.tracker.app.sources import (
        handle_tracker_source_inspect,
        handle_tracker_source_set_mapping,
    )

    await handle_tracker_source_add(_restricted_only() if restricted_only else _add_input())

    async def _delete(inp: Any) -> Any:
        raise AssertionError("a refused retire deletes nothing")

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    session = current_auth_var.set(_auth("alice", Role.WRITER))
    try:
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
            )
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_set_mapping(
                TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
            )
        with pytest.raises(AuthInsufficientError):
            await handle_tracker_source_remove(
                TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
            )
        inspect = handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="clickstack")
        )
        if restricted_only:
            with pytest.raises(AuthInsufficientError):
                await inspect
        else:
            assert (await inspect).database == "loom_qa"
    finally:
        current_auth_var.reset(session)


@pytest.mark.asyncio
async def test_a_namespace_the_source_registered_restricted_stays_so_without_its_row(
    _cfg, monkeypatch
) -> None:
    """Until the directory row of a restricted namespace is written, the source's own
    flag keeps it restricted, so an org-wide admin token with no grant there does
    not reach it the way a standard namespace would. Once the row is written and
    reads standard, the row decides, as it does for every read."""
    ch = _cfg
    await handle_tracker_source_add(_restricted_only())
    rows = list(ch.namespace_rows)
    ch.namespace_rows.clear()

    async def _not_restricted(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(nc, "is_restricted", _not_restricted)
    wildcard = AuthInfo(
        subject="ops", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
    )
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(wildcard)
    # a row another replica restricted, newer than this process's snapshot
    ch.namespace_rows.extend(rows)
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(wildcard)
    for row in rows:
        row["classification"] = "standard"
    await _rotate_as(wildcard)


@pytest.mark.asyncio
async def test_a_trusted_caller_acting_for_the_registrant_keeps_the_naming_rule(_cfg) -> None:
    """Impersonation keeps the bearer's claims with the subject's grants: the
    caller reaches alice's private tracker only with a token naming it."""
    await handle_tracker_source_add(_restricted_only())
    acting = _token(subject="alice", impersonated_by="svc", is_service_account=False)
    with pytest.raises(AuthInsufficientError):
        await _rotate_as(acting)
    await _rotate_as(_token(subject="alice", impersonated_by="svc", namespaces=(_PRIVATE,)))
    assert qs.credentials_for(KEY) == ("o", "p")


@pytest.mark.parametrize(
    ("results", "server_s"),
    [
        # one refused outright, one unreadable: refused either way, the caller's
        ({"tracker-clickstack": "no", "tracker-stack-private": "failed"}, False),
        # the only refusal is the unreadable one: the server's
        ({"tracker-clickstack": "yes", "tracker-stack-private": "failed"}, True),
    ],
    ids=["refused-and-failed", "only-failed"],
)
@pytest.mark.asyncio
async def test_a_refusal_is_the_servers_only_when_a_failed_read_decided_it(
    _cfg, monkeypatch, results, server_s
) -> None:
    import server.tracker.app.sources as h
    from server.auth import fail_closed
    from server.core import request_work

    await handle_tracker_source_add(_add_input())

    async def _admits(auth: Any, org: str, namespace: str, *, flagged: bool) -> bool:
        if results[namespace] == "failed":
            fail_closed.note_unreadable()
        return results[namespace] == "yes"

    monkeypatch.setattr(h, "_admits", _admits)
    request_work.begin()
    with pytest.raises(AuthInsufficientError):
        await handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
        )
    assert fail_closed.answered_unverified() is server_s


@pytest.mark.parametrize("op", ["rotate", "set_mapping", "remove", "inspect"])
@pytest.mark.asyncio
async def test_a_source_whose_namespaces_did_not_parse_is_refused(
    _cfg, monkeypatch, op, caplog
) -> None:
    """A damaged `namespaces_json` reads as no namespace; "every namespace" of none
    admits nobody, so each op refuses rather than reading `all([])` as admin."""
    from server.auth import fail_closed
    from server.core import request_work
    from server.tracker.api.models import TrackerSourceInspectInput, TrackerSourceSetMappingInput
    from server.tracker.app.sources import (
        handle_tracker_source_inspect,
        handle_tracker_source_set_mapping,
    )

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    ch.inserted["loom.qa_sources"][-1]["namespaces_json"] = "{not json"
    request_work.begin()
    calls = {
        "rotate": lambda: handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="o", password="p")
        ),
        "set_mapping": lambda: handle_tracker_source_set_mapping(
            TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
        ),
        "remove": lambda: handle_tracker_source_remove(
            TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
        ),
        "inspect": lambda: handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="clickstack")
        ),
    }
    with caplog.at_level("WARNING", logger="loom.tracker.registry_sources"):
        with pytest.raises(AuthInsufficientError):
            await calls[op]()
    found = rs.find(ORG, "clickstack")
    assert found is not None and found.namespaces == {}  # still registered, no namespace
    # the operator is told which source, and not what the stored map held
    assert f"tracker source {ORG}/clickstack: stored namespace map did not parse" in caplog.text
    assert "not json" not in caplog.text
    assert fail_closed.answered_unverified() is False  # the caller's refusal, not the server's


@pytest.mark.asyncio
async def test_the_listing_reports_the_classification_the_checks_use(_cfg) -> None:
    """The card reads `classification` as `_admits` and every read do: the directory
    row once written, the source's own flag until then."""
    ch = _cfg
    await handle_tracker_source_add(_restricted_only())
    rows = list(ch.namespace_rows)
    ch.namespace_rows.clear()

    async def classifications() -> list[str]:
        listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
        [src_view] = [s for s in listed.sources if s["name"] == "clickstack"]
        return [n["classification"] for n in src_view["namespaces"]]

    assert await classifications() == ["restricted"]
    for row in rows:
        row["classification"] = "standard"
    ch.namespace_rows.extend(rows)
    assert await classifications() == ["standard"]


@pytest.mark.asyncio
async def test_the_local_single_user_registers_and_administers_a_source(_cfg, monkeypatch) -> None:
    """Fails when a source added without a token on a single-user server only this
    machine reaches names no registrant, grants the user no admin on its namespaces, or
    lists without the user's role, so the dashboard hides the source's actions."""
    ch = _cfg
    serve(monkeypatch)
    token = current_auth_var.set(None)
    try:
        out = await handle_tracker_source_add(_add_input())
        listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    finally:
        current_auth_var.reset(token)
    assert out.my_role == "admin"
    (row,) = ch.inserted["loom.qa_sources"]
    assert row["created_by"] == "you"
    grants = {
        (g["subject"], g["namespace"], g["role"]) for g in ch.inserted["loom.namespace_grants"]
    }
    assert grants == {
        ("you", "tracker-clickstack", "admin"),
        ("you", "tracker-stack-private", "admin"),
    }
    cs = next(s for s in listed.sources if s["name"] == "clickstack")
    assert {n["member_role"] for n in cs["namespaces"]} == {"admin"}


# ---------------------------------------------------------------- the `repos` entries

_URL = "https://ci:made-up@git.example/acme/api"
_NOT_ORG_REPO = {
    "a url": _URL,
    "a long first part": "a" * 101 + "/api",
    "a long second part": "acme/" + "a" * 101,
    "no slash": "not-a-repo",
    "a line break": "acme/api\nacme/web",
}
# A database with no repository column: one `repos` entry becomes the literal of the proposal.
_TICKETS = [
    {
        "table": "tickets",
        "engine": "MergeTree",
        "rows": 3,
        "columns": [
            {"name": "ticket_key", "type": "String"},
            {"name": "summary", "type": "String"},
            {"name": "details", "type": "String"},
            {"name": "created", "type": "DateTime"},
        ],
    }
]


def _refusal(where: str) -> str:
    return f"{where} must be Org/repo, each part at most 100 characters"


def _reading(*repos: list[str]) -> TrackerSourceAddInput:
    """An add whose namespaces read `repos`, one list a namespace."""
    return _add_input(
        namespaces=[
            TrackerSourceNamespaceSpec(namespace=f"tracker-team-{n}", repos=entries)
            for n, entries in enumerate(repos)
        ]
    )


def _inspecting(repos: list[str]) -> TrackerSourceInspectInput:
    return TrackerSourceInspectInput(
        org=ORG, host="cs.example", database="helpdesk", user="ro", repos=repos
    )


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What a handler asked of the source's host: its address check and its probe, which
    answers a read-only credential over `_TICKETS`."""
    asked: list[str] = []

    async def _host(host: str) -> str:
        asked.append("host")
        return ""

    async def _probed(**kw: Any) -> ob.ProbeResult:
        asked.append("probe")
        return ob.ProbeResult(
            grants=ob.review_grants(RO_GRANTS, [{"role_name": "analyst"}]),
            described=_full_schema(),
            tables=_TICKETS,
        )

    monkeypatch.setattr(ob, "host_refusal", _host)
    monkeypatch.setattr(ob, "probe_credential", _probed)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", list(_NOT_ORG_REPO.values()), ids=list(_NOT_ORG_REPO))
async def test_add_and_inspect_refuse_a_repos_entry_by_its_position(
    _cfg, connections: list[str], entry: str
) -> None:
    """Both ops refuse a `repos` entry that is not Org/repo by its position. Fails when
    the refusal holds a part of the entry, when add writes a row or when inspect asks
    anything of the source's host first."""
    with pytest.raises(ValidationError) as added:
        await handle_tracker_source_add(_reading([entry]))
    assert added.value.to_detail() == {
        "code": "BAD_REPO",
        "message": _refusal("namespaces.0.repos.0"),
    }
    assert _cfg.inserted == {}
    with pytest.raises(ValidationError) as inspected:
        await handle_tracker_source_inspect(_inspecting([entry]))
    assert inspected.value.to_detail() == {"code": "BAD_REPO", "message": _refusal("repos.0")}
    assert connections == []


@pytest.mark.asyncio
async def test_the_position_counts_the_entries_as_sent(_cfg, connections: list[str]) -> None:
    """Fails when the position skips an empty entry, follows the sorted list instead of
    the sent one, or leaves out which namespace holds the entry."""
    sent = ["b/b", " ", "a/a", "x y", "!"]  # "!" sorts first; "x y" is the first as sent
    for handler, asked, where in (
        (handle_tracker_source_add, _reading(sent), "namespaces.0.repos.3"),
        (handle_tracker_source_add, _reading(["a/a"], ["x y"]), "namespaces.1.repos.0"),
        (handle_tracker_source_inspect, _inspecting(sent), "repos.3"),
    ):
        with pytest.raises(ValidationError) as refused:
            await handler(asked)
        assert str(refused.value) == _refusal(where)
    assert connections == [] and _cfg.inserted == {}


@pytest.mark.asyncio
async def test_inspect_refuses_an_entry_before_it_resolves_a_source_name(
    _cfg, connections: list[str]
) -> None:
    """Fails when inspect by name reads the registry or the caller's role on the source
    before it reads `repos`: no source is named `nope`, so that order answers
    NOT_A_SOURCE."""
    with pytest.raises(ValidationError) as refused:
        await handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="nope", repos=["x y"])
        )
    assert refused.value.to_detail() == {"code": "BAD_REPO", "message": _refusal("repos.0")}
    assert connections == []


@pytest.mark.asyncio
async def test_an_accepted_list_is_stored_stripped_sorted_and_each_entry_once(
    _cfg, connections: list[str]
) -> None:
    """A guard: an accepted list is stripped, sorted and held once an entry, a part of
    100 characters is accepted, and inspect builds its literal from the same reading.
    The entries are sent out of order, so a list stored in sent order fails."""
    longest = "a" * 100 + "/" + "b" * 100
    out = await handle_tracker_source_add(
        _reading(["a/b", " Acme/helpdesk ", "", "a/b"], [longest])
    )
    assert [n["repos"] for n in out.namespaces] == [["Acme/helpdesk", "a/b"], [longest]]
    (row,) = _cfg.inserted["loom.qa_sources"]
    stored = json.loads(row["namespaces_json"])
    assert stored["tracker-team-0"]["repos"] == ["Acme/helpdesk", "a/b"]
    assert stored["tracker-team-1"]["repos"] == [longest]
    answer = await handle_tracker_source_inspect(_inspecting([" Acme/helpdesk ", "Acme/helpdesk"]))
    assert answer.proposal["fields"]["github_issues"]["source_id"]["from"] == {
        "concat": [{"lit": "Acme/helpdesk#"}, {"digits": "ticket_key"}]
    }


@pytest.mark.parametrize("entry", [_URL, "'\"" + _URL], ids=["a url", "a url after quotes"])
def test_a_refused_entry_over_http_and_mcp_holds_no_part_of_it(
    _cfg, connections: list[str], monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """Fails when the answer of either op over HTTP or MCP, or the request ledger row the
    call leaves, holds a part of a refused entry, whatever characters the entry starts
    with. MCP refuses both ops, which take a credential, before it reads the entry."""
    rows: list[Any] = []
    wired = wire(monkeypatch, [tracker_source_add, tracker_source_inspect], rows)
    register_exception_handler(wired.app)
    add = _reading([entry]).model_dump() | {"org": "o"}
    inspect = _inspecting([entry]).model_dump() | {"org": "o"}
    for op, body, where in (
        (tracker_source_add, add, "namespaces.0.repos.0"),
        (tracker_source_inspect, inspect, "repos.0"),
    ):
        message = _refusal(where)
        answer = wired.post(op, body)
        assert answer.status_code == 422
        assert answer.json() == {
            "detail": {
                "code": "BAD_REPO",
                "message": message,
                "category": "input",
                "retryable": False,
            }
        }
        result = wired.call(op, body)
        served = wired.frames(op, body, batch=False).json()["result"]
        for said in (result, served):
            assert said["isError"] is True
            assert said["structuredContent"]["code"] == "OP_NOT_ON_MCP"
            assert "made-up" not in json.dumps(said) and "git.example" not in json.dumps(said)
    assert connections == [] and _cfg.inserted == {}
    assert [(row.operation, row.success) for row in rows] == [
        (op.name, False) for op in (tracker_source_add, tracker_source_inspect) for _ in range(3)
    ]
    for row in rows:
        assert "made-up" not in repr(row) and "git.example" not in repr(row)


# ---------------------------------------------------------------- one change at a time

# The longest a case below waits for a step: one that would wait for ever fails instead.
BOUND_S = 5
PRIVATE, VAULT = "tracker-stack-private", "tracker-stack-vault"
_MAPPING = {"tables": {"github_issues": _MAPPED_ISSUES}}


class _InFlight:
    """A step a case holds in flight: `began` returns once it started, and it goes on
    when the case sets `release`."""

    def __init__(self) -> None:
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def hold(self) -> None:
        self.entered.set()
        await asyncio.wait_for(self.release.wait(), BOUND_S)

    async def began(self) -> None:
        await asyncio.wait_for(self.entered.wait(), BOUND_S)


def _first_probe_held(monkeypatch: pytest.MonkeyPatch) -> _InFlight:
    """The first probe of a source from here on is held in flight; a later one answers at
    once. Each is made without its mapping: the stand-in source holds loom's own tables."""
    held = _InFlight()
    probe = sources_app._probe_or_refuse

    async def _probe(**kw: Any) -> Any:
        if not held.entered.is_set():
            await held.hold()
        return await probe(**{**kw, "mapping": None})

    monkeypatch.setattr(sources_app, "_probe_or_refuse", _probe)
    return held


def _first_check_held(monkeypatch: pytest.MonkeyPatch) -> _InFlight:
    """The first audience check from here on is held in flight."""
    held = _InFlight()
    check = sources_app.audience_check

    async def _check(*a: Any, **kw: Any) -> Any:
        if not held.entered.is_set():
            await held.hold()
        return await check(*a, **kw)

    monkeypatch.setattr(sources_app, "audience_check", _check)
    return held


def _first_write_held(ch: _Ch, monkeypatch: pytest.MonkeyPatch) -> _InFlight:
    """The first insert into the registry from here on is held in flight: its row was
    built from the row its change read, and lands when the case releases it."""
    held = _InFlight()
    insert = ch.insert

    async def _insert(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if table == "loom.qa_sources" and not held.entered.is_set():
            await held.hold()
        await insert(table, rows, *a, **kw)

    monkeypatch.setattr(ch, "insert", _insert)
    return held


class _Claims(MemoryClaims):
    """The claims in process memory, saying when a change waits for one that is held."""

    def __init__(self) -> None:
        super().__init__()
        self.waited = asyncio.Event()

    async def take(self, name: str, *, wait_s: float = 0.0, **kw: Any) -> Any:
        if name in self.held:
            self.waited.set()
        return await super().take(name, wait_s=wait_s, **kw)


def _claims(monkeypatch: pytest.MonkeyPatch) -> _Claims:
    claims = _Claims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    return claims


async def _ended_or_waits(task: asyncio.Task[Any], claims: _Claims) -> None:
    """Until `task` ended or waits for a claim another change holds."""
    waits = asyncio.create_task(claims.waited.wait())
    try:
        await asyncio.wait({task, waits}, timeout=BOUND_S, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waits.cancel()
    assert task.done() or claims.waited.is_set()


def _namespaces_deleted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A removal's namespace deletes, recorded instead of run."""
    deleted: list[str] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        return SimpleNamespace(deleted=True)

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    return deleted


def _rotation() -> Any:
    return handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro2", password="n3w")
    )


def _mapping_change(mapping: Any = None) -> Any:
    return handle_tracker_source_set_mapping(
        TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=mapping)
    )


def _audience_change(namespace: str = PRIVATE, container: str = "acme/a") -> Any:
    return handle_tracker_source_set_audience(
        TrackerSourceSetAudienceInput(
            org=ORG, name="clickstack", namespace=namespace, audience={"containers": [container]}
        )
    )


def _removal() -> Any:
    return handle_tracker_source_remove(
        TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
    )


def _second_add() -> Any:
    """An add of the name `second`, read by a namespace no other source names."""
    other = TrackerSourceNamespaceSpec(namespace="tracker-second", repos=["ClickHouse/second"])
    return handle_tracker_source_add(_add_input(name="second", namespaces=[other]))


_CHANGES = {
    "add": _second_add,
    "set_mapping": _mapping_change,
    "set_audience": _audience_change,
    "rotate": _rotation,
    "remove": _removal,
}


def _written(ch: _Ch) -> dict[str, list[dict[str, Any]]]:
    return {table: list(rows) for table, rows in ch.inserted.items()}


@pytest.mark.parametrize("held", ["set_mapping", "rotate"])
async def test_a_mapping_change_and_a_rotation_probed_apart_are_not_stored_together(
    _cfg, monkeypatch, held
) -> None:
    """Fails when, of a mapping change and a rotation, the one whose probe ran while the
    other was written stores its row: the row would hold a credential and a mapping no
    probe read together. The call answers that the source changed and names no password
    in either form, and the row is the one the other call wrote."""
    from server.tracker.domain import mapping as m

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    stored = m.parse(_MAPPING).to_json()
    probing = _first_probe_held(monkeypatch)
    late, landed = (
        (_mapping_change(_MAPPING), _rotation())
        if held == "set_mapping"
        else (_rotation(), _mapping_change(_MAPPING))
    )
    task = asyncio.create_task(late)
    await probing.began()
    await landed
    probing.release.set()
    with pytest.raises(GrantBusyError, match="changed while this call ran; send it again") as e:
        await asyncio.wait_for(task, BOUND_S)
    added, written = ch.inserted["loom.qa_sources"]
    credential = (written["user"], rs.decrypt_password(written["password_enc"]))
    if held == "set_mapping":  # the rotation landed: its credential, the mapping as it was
        assert credential == ("loom_ro2", "n3w") and written["mapping_json"] == ""
    else:  # the mapping landed: it, and the credential as it was
        assert credential == ("loom_ro", "s3cret") and written["mapping_json"] == stored
        assert written["password_enc"] == added["password_enc"]
    assert qs.credentials_for(KEY) == credential
    said = json.dumps(e.value.to_detail())
    for secret in ("s3cret", "n3w", added["password_enc"], written["password_enc"]):
        assert secret not in said


@pytest.mark.parametrize("change", ["rotate", "set_mapping", "set_audience"])
async def test_a_change_in_flight_while_a_removal_ends_writes_nothing(
    _cfg, monkeypatch, change
) -> None:
    """Fails when a rotation, a mapping change or an audience change that began before a
    removal ended writes its row: an active version past the retired one, so the source
    would be registered again. Each answers as for a name that is not registered."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    _namespaces_deleted(monkeypatch)
    held = (_first_check_held if change == "set_audience" else _first_probe_held)(monkeypatch)
    task = asyncio.create_task(_CHANGES[change]())
    await held.began()
    assert (await _removal()).deactivated
    rows = list(ch.inserted["loom.qa_sources"])
    held.release.set()
    with pytest.raises(ValidationError) as refused:
        await asyncio.wait_for(task, BOUND_S)
    assert refused.value.to_detail()["code"] == "NOT_A_SOURCE"
    assert ch.inserted["loom.qa_sources"] == rows and rows[-1]["active"] is False
    await rs.refresh_db_sources(force=True)
    assert rs.find(ORG, "clickstack") is None and KEY not in qs.endpoints()


async def test_a_removal_sent_while_an_audience_write_is_in_flight_takes_its_turn(
    _cfg, monkeypatch
) -> None:
    """Fails when a removal's row lands between an audience change's read of the row and
    its write: the audience change's version, an active one, would be the newer row and
    the source registered again. The removal waits and retires the row the change wrote."""
    ch = _cfg
    claims = _claims(monkeypatch)
    await handle_tracker_source_add(_add_input())
    _namespaces_deleted(monkeypatch)
    writing = _first_write_held(ch, monkeypatch)
    change = asyncio.create_task(_audience_change())
    await writing.began()
    removal = asyncio.create_task(_removal())
    await _ended_or_waits(removal, claims)
    writing.release.set()
    assert (await asyncio.wait_for(change, BOUND_S)).written
    assert (await asyncio.wait_for(removal, BOUND_S)).deactivated
    _, audience, retired = ch.inserted["loom.qa_sources"]
    assert (audience["active"], retired["active"]) == (True, False)
    assert retired["version"] > audience["version"]
    assert json.loads(retired["namespaces_json"])[PRIVATE]["audience"]["containers"] == ["acme/a"]
    await rs.refresh_db_sources(force=True)
    assert rs.find(ORG, "clickstack") is None and claims.held == set()


async def test_of_two_removals_at_once_one_retires_the_source(_cfg, monkeypatch) -> None:
    """Fails when a removal sent while another one's row is in flight writes a row too:
    it waits, finds the source removed and answers as for a name that is not registered,
    and deletes no namespace."""
    ch = _cfg
    claims = _claims(monkeypatch)
    await handle_tracker_source_add(_add_input())
    deleted = _namespaces_deleted(monkeypatch)
    writing = _first_write_held(ch, monkeypatch)
    first = asyncio.create_task(_removal())
    await writing.began()
    second = asyncio.create_task(_removal())
    await _ended_or_waits(second, claims)
    writing.release.set()
    assert (await asyncio.wait_for(first, BOUND_S)).deactivated
    with pytest.raises(ValidationError) as refused:
        await asyncio.wait_for(second, BOUND_S)
    assert refused.value.to_detail()["code"] == "NOT_A_SOURCE"
    assert [row["active"] for row in ch.inserted["loom.qa_sources"]] == [True, False]
    assert deleted == ["tracker-clickstack", PRIVATE]


async def test_a_rotation_cut_off_at_its_write_holds_the_source_until_the_row_landed(
    _cfg, monkeypatch
) -> None:
    """Fails when a rotation cancelled while its row is in flight releases the source
    before the row landed. A change sent meanwhile waits for the row, reads it and writes
    its own with the credential the rotation stored."""
    ch = _cfg
    claims = _claims(monkeypatch)
    await handle_tracker_source_add(_add_input())
    writing = _first_write_held(ch, monkeypatch)
    rotation = asyncio.create_task(_rotation())
    await writing.began()
    rotation.cancel()
    change = asyncio.create_task(_audience_change())
    await _ended_or_waits(change, claims)
    writing.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(rotation, BOUND_S)
    assert (await asyncio.wait_for(change, BOUND_S)).written
    _, rotated, audience = ch.inserted["loom.qa_sources"]
    assert rotated["user"] == audience["user"] == "loom_ro2"
    assert audience["password_enc"] == rotated["password_enc"]
    assert json.loads(audience["namespaces_json"])[PRIVATE]["audience"]["containers"] == ["acme/a"]
    await rs.refresh_db_sources(force=True)
    assert qs.credentials_for(KEY) == ("loom_ro2", "n3w") and claims.held == set()


@pytest.mark.parametrize("other", ["set_audience", "rotate"])
async def test_a_change_sent_while_an_audience_write_is_in_flight_keeps_both(
    _cfg, monkeypatch, other
) -> None:
    """Fails when, of an audience change and another namespace's audience change or a
    rotation made at once, the later row is built from the row read before the earlier
    one landed: it would hold one change and not the other."""
    ch = _cfg
    claims = _claims(monkeypatch)
    private = [
        TrackerSourceNamespaceSpec(namespace=ns, repos=[f"ClickHouse/{ns}"], restricted=True)
        for ns in (PRIVATE, VAULT)
    ]
    await handle_tracker_source_add(_add_input(namespaces=private))
    writing = _first_write_held(ch, monkeypatch)
    first = asyncio.create_task(_audience_change(PRIVATE, "acme/a"))
    await writing.began()
    sent = _audience_change(VAULT, "acme/b") if other == "set_audience" else _rotation()
    second = asyncio.create_task(sent)
    await _ended_or_waits(second, claims)
    writing.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), BOUND_S)
    await rs.refresh_db_sources(force=True)
    stored = rs.find(ORG, "clickstack")
    assert stored is not None
    assert stored.namespaces[PRIVATE]["audience"]["containers"] == ["acme/a"]
    if other == "set_audience":
        assert stored.namespaces[VAULT]["audience"]["containers"] == ["acme/b"]
        assert (stored.user, stored.password) == ("loom_ro", "s3cret")
    else:
        assert (stored.user, stored.password) == ("loom_ro2", "n3w")
    assert len(ch.inserted["loom.qa_sources"]) == 3


async def test_an_add_of_a_name_registered_during_its_probe_is_refused(_cfg, monkeypatch) -> None:
    """Fails when an add whose probe ran while another add registered the name writes its
    row: the name would hold the later source, and the namespaces of the first would read
    it. The later add answers as an add of a registered name and writes nothing."""
    ch = _cfg
    probing = _first_probe_held(monkeypatch)
    other = TrackerSourceNamespaceSpec(namespace="tracker-second", repos=["ClickHouse/second"])
    late = asyncio.create_task(
        handle_tracker_source_add(
            _add_input(host="https://late.clickhouse.cloud/", namespaces=[other])
        )
    )
    await probing.began()
    await handle_tracker_source_add(_add_input())
    written = _written(ch)
    probing.release.set()
    with pytest.raises(ValidationError) as refused:
        await asyncio.wait_for(late, BOUND_S)
    assert refused.value.to_detail()["code"] == "SOURCE_EXISTS"
    assert ch.inserted == written
    (row,) = ch.inserted["loom.qa_sources"]
    assert row["host"] == "cs.clickhouse.cloud"
    assert qs.namespace_entry(ORG, "tracker-second") is None


@pytest.mark.parametrize("op", sorted(_CHANGES))
async def test_a_change_that_cannot_read_the_registry_writes_nothing(_cfg, monkeypatch, op) -> None:
    """Fails when a change writes from the snapshot its process holds after the registry
    could not be read: the snapshot can miss a change another process made. Fails also
    when the refusal is not the one of a store that did not answer, which a caller may
    follow with the same call on an op that is not idempotent too: nothing was written."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    deleted = _namespaces_deleted(monkeypatch)
    written = _written(ch)
    read = ch.query_all

    async def _unread(sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        if "FROM loom.qa_sources" in sql:
            raise RuntimeError("the registry does not answer")
        return await read(sql, params)

    monkeypatch.setattr(ch, "query_all", _unread)
    with pytest.raises(BackendUnavailableError, match="registry could not be read") as unread:
        await _CHANGES[op]()
    detail = unread.value.to_detail()
    assert (detail["code"], unread.value.status_code) == ("BACKEND_UNAVAILABLE", 503)
    assert (detail["reason"], detail["retryable"]) == ("sources_registry_unread", True)
    assert "nothing was written" in detail["message"]
    # As the transports answer it on an op that is not idempotent (add, rotate).
    assert classified(handler_failure_detail(detail, 503, False), 503)["retryable"] is True
    assert ch.inserted == written and deleted == []
    monkeypatch.setattr(ch, "query_all", read)
    await rs.refresh_db_sources(force=True)
    assert qs.credentials_for(KEY) == ("loom_ro", "s3cret")
    assert rs.find(ORG, "second") is None


@pytest.mark.parametrize("op", sorted(_CHANGES))
async def test_each_change_of_a_source_holds_the_sources_claim(_cfg, monkeypatch, op) -> None:
    """Fails when an op writes a source's row without the source's claim. Held by another
    change, the claim refuses the call once its wait is over and nothing is written;
    free, it is taken for the write and released after it."""
    ch = _cfg
    claims = _claims(monkeypatch)
    await handle_tracker_source_add(_add_input())
    deleted = _namespaces_deleted(monkeypatch)
    claim = "tracker_source:" + json.dumps([ORG, "second" if op == "add" else "clickstack"])
    written = _written(ch)
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    claims.held.add(claim)  # another change of the source is running
    with pytest.raises(GrantBusyError, match="another change to the tracker source") as busy:
        await _CHANGES[op]()
    assert busy.value.to_detail()["code"] == "GRANT_BUSY" and busy.value.status_code == 503
    assert ch.inserted == written and deleted == []
    assert claims.held == {claim}  # the account claims an add took are released
    claims.held.clear()
    claims.taken.clear()
    await _CHANGES[op]()
    assert claim in claims.taken and claims.held == set()
    assert len(ch.inserted["loom.qa_sources"]) == len(written["loom.qa_sources"]) + 1


async def test_a_change_is_written_past_a_version_ahead_of_the_clock(_cfg, monkeypatch) -> None:
    """Fails when a row's version is its writer's clock alone: under a stored version
    ahead of it the row the change read stays the newest, and the change answers for a
    write no read returns. A rotation, a removal and an add of the removed name each
    write past the newest version stored for the name. Fails also when the rotation's
    row is not past the copy of the row it read that `loom secrets reseal` writes at the
    version after it: the copy can land after the rotation's row."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    rows = ch.inserted["loom.qa_sources"]
    ahead = rows[-1]
    ahead["version"] += 3600 * 10**9  # written on a clock an hour ahead
    copy = {**ahead, "version": ahead["version"] + 1}  # the reseal read the row here
    await _rotation()
    rotated = rows[-1]
    assert rotated["version"] == ahead["version"] + 2
    rows.append(copy)  # and its copy lands after the rotation's row
    await rs.refresh_db_sources(force=True)
    assert qs.credentials_for(KEY) == ("loom_ro2", "n3w")
    _namespaces_deleted(monkeypatch)
    await _removal()
    retired = rows[-1]
    assert retired["version"] > rotated["version"] and rs.find(ORG, "clickstack") is None
    other = TrackerSourceNamespaceSpec(namespace="tracker-second", repos=["ClickHouse/second"])
    await handle_tracker_source_add(_add_input(namespaces=[other]))
    again = rows[-1]
    assert again["version"] > retired["version"]
    assert rs.find(ORG, "clickstack") is not None
    assert qs.credentials_for(KEY) == ("loom_ro", "s3cret")


async def test_an_audience_change_beside_a_reseals_copy_is_the_newer_row(_cfg, monkeypatch) -> None:
    """Fails when an audience change, which carries the password as stored, is not the
    newest row once `loom secrets reseal` wrote its copy of the row the change read: the
    copy takes no claim and lands, one version past that row, between the change's reads
    under the claim and its write. Fails also when the change's row holds the password
    sealed under the previous root, which opens no more once that root is removed."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    rows = ch.inserted["loom.qa_sources"]
    added = rows[-1]
    added["version"] += 3600 * 10**9  # written on a clock an hour ahead
    monkeypatch.setattr(settings, "sealing_secret_previous", settings.sealing_secret)
    monkeypatch.setattr(settings, "sealing_secret", "the-next-root-secret")
    copy = {
        **added,
        "password_enc": resealed(rs._PASSWORD_PURPOSE, added["password_enc"]),
        "version": added["version"] + 1,
    }
    insert = ch.insert

    async def _after_the_copy(
        table: str, written: list[dict[str, Any]], *a: Any, **kw: Any
    ) -> None:
        if table == "loom.qa_sources":
            rows.append(copy)  # the change has read the row and the newest version
        await insert(table, written, *a, **kw)

    monkeypatch.setattr(ch, "insert", _after_the_copy)
    assert (await _audience_change()).written
    _, resealed_copy, changed = rows
    assert resealed_copy is copy and changed["version"] > copy["version"]
    assert sealed_root(rs._PASSWORD_PURPOSE, added["password_enc"]) == "sealing_previous"
    assert sealed_root(rs._PASSWORD_PURPOSE, changed["password_enc"]) == "sealing"
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    await rs.refresh_db_sources(force=True)
    stored = rs.find(ORG, "clickstack")
    assert stored is not None
    assert stored.namespaces[PRIVATE]["audience"]["containers"] == ["acme/a"]
    assert qs.credentials_for(KEY) == ("loom_ro", "s3cret")


def _slowed(ch: _Ch, step: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each `step` of `ch` on the registry from here on takes twice a change's bound, so
    the bound of a change that runs it under a claim is reached while it is in flight."""
    real = getattr(ch, step)

    async def _slow(target: str, *a: Any, **kw: Any) -> Any:
        if "loom.qa_sources" in target:
            await asyncio.sleep(2 * grant_claims.CHANGE_S)
        return await real(target, *a, **kw)

    monkeypatch.setattr(ch, step, _slow)


@pytest.mark.parametrize("landed", [True, False], ids=["its-row-landed", "nothing-written"])
async def test_a_removal_cut_off_once_its_row_landed_deletes_its_namespaces(
    _cfg, monkeypatch, landed
) -> None:
    """Fails when a removal whose claim's bound was reached while its retired row landed
    answers that it did not finish: the same call sent again finds no source, so nothing
    deletes the source's namespaces. It deletes them and answers as a removal that was
    not cut off. One cut off at its read of the registry, before any write, answers that
    it did not finish, deletes no namespace and leaves the source registered."""
    ch = _cfg
    claims = _claims(monkeypatch)
    await handle_tracker_source_add(_add_input())
    deleted = _namespaces_deleted(monkeypatch)
    written = _written(ch)
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.05)
    read = ch.query_all
    _slowed(ch, "insert" if landed else "query_all", monkeypatch)
    if not landed:
        with pytest.raises(BackendUnavailableError, match="did not finish in time"):
            await asyncio.wait_for(_removal(), BOUND_S)
        assert ch.inserted == written and deleted == [] and claims.held == set()
        monkeypatch.setattr(ch, "query_all", read)
        await rs.refresh_db_sources(force=True)
        assert rs.find(ORG, "clickstack") is not None
        return
    out = await asyncio.wait_for(_removal(), BOUND_S)
    assert out.deactivated and out.namespaces_retired == ["tracker-clickstack", PRIVATE]
    assert deleted == ["tracker-clickstack", PRIVATE] and claims.held == set()
    assert [row["active"] for row in ch.inserted["loom.qa_sources"]] == [True, False]
    assert rs.find(ORG, "clickstack") is None and KEY not in qs.endpoints()
    with pytest.raises(ValidationError) as again:
        await _removal()
    assert again.value.to_detail()["code"] == "NOT_A_SOURCE"


def _first_authority_held(monkeypatch: pytest.MonkeyPatch) -> _InFlight:
    """The first call from here on is held in flight once its caller's authority over
    the source was decided, before it takes the source's claim."""
    held = _InFlight()
    authority = sources_app._authority

    async def _authority(*a: Any, **kw: Any) -> Any:
        decided = await authority(*a, **kw)
        if not held.entered.is_set():
            await held.hold()
        return decided

    monkeypatch.setattr(sources_app, "_authority", _authority)
    return held


def _namespaces_soft_deleted(ch: _Ch, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A removal's namespace deletes leave the directory rows soft-deleted, and an add
    from here on may take the names back. Returns the namespaces deleted."""
    deleted: list[str] = []

    async def _delete(inp: Any) -> Any:
        deleted.append(inp.namespace)
        for row in ch.namespace_rows:
            if row["namespace"] == inp.namespace:
                row["active"] = False
        return SimpleNamespace(deleted=True)

    monkeypatch.setattr("server.identity.app.namespace.handle_namespace_delete", _delete)
    monkeypatch.setattr(sources_app, "_namespace_taken", AsyncMock(return_value=False))
    return deleted


@pytest.mark.parametrize("change", ["remove", "rotate", "set_audience", "set_mapping"])
async def test_a_change_in_flight_while_its_source_is_registered_again_writes_nothing(
    _cfg, monkeypatch, change
) -> None:
    """Fails when a change whose checks ran on one registration of a name is written to
    the next one: a removal ended and an add registered the name again, with the same
    namespaces and its own audience, while the change was in flight. The caller's
    authority and the change's probe or check were decided on the source that is gone,
    so the change would replace the audience, the credential or the mapping of the one
    registered since, or remove it. Each answers that the source was registered again
    and writes nothing. Neither source stores a password, so their rows differ in
    nothing a mapping change or a rotation probed, only in when they were registered."""
    ch = _cfg
    await handle_tracker_source_add(_add_input(password=""))
    deleted = _namespaces_soft_deleted(ch, monkeypatch)
    hold = {"remove": _first_authority_held, "set_audience": _first_check_held}
    held = hold.get(change, _first_probe_held)(monkeypatch)
    task = asyncio.create_task(_CHANGES[change]())
    await held.began()
    assert (await _removal()).deactivated
    first = ch.inserted["loom.qa_sources"][0]
    later = first["created_at"] + timedelta(seconds=5)
    monkeypatch.setattr(rs, "_now", lambda: later)
    public, private = _add_input().namespaces
    own = private.model_copy(update={"audience": Audience(containers=["acme/own"])})
    await handle_tracker_source_add(_add_input(password="", namespaces=[public, own]))
    written = _written(ch)
    held.release.set()
    with pytest.raises(GrantBusyError, match="was registered again while this call ran") as busy:
        await asyncio.wait_for(task, BOUND_S)
    assert busy.value.to_detail()["code"] == "GRANT_BUSY" and busy.value.status_code == 503
    assert ch.inserted == written and deleted == ["tracker-clickstack", PRIVATE]
    await rs.refresh_db_sources(force=True)
    registered = rs.find(ORG, "clickstack")
    assert registered is not None and registered.created_at == later
    assert registered.namespaces[PRIVATE]["audience"]["containers"] == ["acme/own"]
    assert (registered.user, registered.password, registered.mapping_json) == ("loom_ro", "", "")


@pytest.mark.parametrize("change", ["remove", "rotate", "set_audience", "set_mapping"])
async def test_a_change_in_flight_while_its_source_takes_other_namespaces_writes_nothing(
    _cfg, monkeypatch, change
) -> None:
    """Fails when a change is written to a source that feeds other namespaces than the
    ones its caller was checked for. The name was removed and registered again in the
    second its first registration holds, with the public namespace alone, so the two
    rows read as one registration (`_stored`) and differ in the namespaces they name. A
    removal, a rotation and a mapping change answer that the source changed, and an
    audience change that its namespace is not one of the source's. None writes a row,
    and the removal deletes no namespace."""
    ch = _cfg
    await handle_tracker_source_add(_add_input(password=""))
    deleted = _namespaces_soft_deleted(ch, monkeypatch)
    hold = {"remove": _first_authority_held, "set_audience": _first_check_held}
    held = hold.get(change, _first_probe_held)(monkeypatch)
    task = asyncio.create_task(_CHANGES[change]())
    await held.began()
    assert (await _removal()).deactivated
    first = ch.inserted["loom.qa_sources"][0]
    monkeypatch.setattr(rs, "_now", lambda: first["created_at"])
    public, _private = _add_input().namespaces
    await handle_tracker_source_add(_add_input(password="", namespaces=[public]))
    written = _written(ch)
    held.release.set()
    if change == "set_audience":
        with pytest.raises(ValidationError) as refused:
            await asyncio.wait_for(task, BOUND_S)
        assert refused.value.to_detail()["code"] == "NOT_A_NAMESPACE"
    else:
        with pytest.raises(GrantBusyError, match="changed while this call ran") as busy:
            await asyncio.wait_for(task, BOUND_S)
        assert busy.value.to_detail()["code"] == "GRANT_BUSY" and busy.value.status_code == 503
    assert ch.inserted == written and deleted == ["tracker-clickstack", PRIVATE]
    await rs.refresh_db_sources(force=True)
    registered = rs.find(ORG, "clickstack")
    assert registered is not None and registered.created_at == first["created_at"]
    assert sorted(registered.namespaces) == ["tracker-clickstack"]


# ---------------------------------------------------------------- a binding on Loom's store

READ_NS = "items-team"


def _loom_input(**over: Any) -> TrackerSourceAddInput:
    base: dict[str, Any] = {
        "org": ORG,
        "name": "clickstack",
        "store": "loom",
        "store_spec": {"read_namespaces": [READ_NS]},
        "namespaces": [
            TrackerSourceNamespaceSpec(
                namespace="tracker-clickstack", repos=["ClickHouse/clickstack"]
            )
        ],
    }
    base.update(over)
    return TrackerSourceAddInput(**base)


def _loom_gates(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fleet: bool = True,
    runs: int | None = None,
    admin: bool | None = True,
    rules: tuple[str, ...] = (),
) -> None:
    """Every replica reads the binding (or not), and runs migrations up to `runs` (None:
    every one), the caller administers each read namespace (False: does not; None: the
    grant could not be read), and each read namespace registers `rules` as derived
    rules."""
    from server.auth import authz, machines
    from server.identity.app import namespace_ontology
    from server.identity.domain import relations

    async def require_fleet(ch: Any, migration: int) -> None:
        if not fleet or (runs is not None and migration > runs):
            raise machines.rollout_refusal()

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return admin

    async def load_relations_of(org: str, names: Any) -> dict[str, Any]:
        derived = [relations.RelationDef(r, derived='{"path":[],"project":""}') for r in rules]
        return {ns: relations.index(derived) for ns in names}

    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_ontology, "load_relations_of", load_relations_of)


def _link_spec(**over: Any) -> dict[str, Any]:
    """A spec whose `release_items` reads the `member_of` links of issues to a release
    board, their status and fix version, with `over` on the table."""
    table = {
        "family": "issue",
        "explode_links": "member_of",
        "targets": {"github://acme/projects/7": "26.3"},
        "columns": {
            "release_version": "target",
            "issue_number": "item:number",
            "status": "link:status",
            "fix_version": "link:field.F_fix",
        },
    }
    return {"read_namespaces": [READ_NS], "tables": {"release_items": {**table, **over}}}


@pytest.mark.asyncio
async def test_add_on_loom_binds_the_read_namespaces_without_an_endpoint(_cfg, monkeypatch) -> None:
    from server.tracker.domain import store_loom
    from server.tracker.domain.namespaces import tracker_namespace

    ch = _cfg
    _loom_gates(monkeypatch)
    probe = AsyncMock()
    monkeypatch.setattr(ob, "probe_credential", probe)
    out = await handle_tracker_source_add(_loom_input())
    probe.assert_not_called()  # no external database to probe
    assert (out.store, out.host, out.database, out.my_role) == ("loom", "", "", "admin")
    assert out.store_spec == store_loom.default_spec([READ_NS])
    assert out.contract["ok"] and out.contract["mode"] == "loom"
    (row,) = ch.inserted["loom.qa_sources"]
    assert (row["store"], row["host"], row["user"], row["password_enc"]) == ("loom", "", "", "")
    assert store_loom.parse_spec(row["store_spec"]) == out.store_spec
    assert ("alice", "tracker-clickstack", "admin") in {
        (g["subject"], g["namespace"], g["role"]) for g in ch.inserted["loom.namespace_grants"]
    }
    cfg = tracker_namespace(ORG, "tracker-clickstack")
    assert cfg is not None and cfg.store == "loom" and cfg.store_spec == out.store_spec
    assert cfg.database == store_loom.LOOM_STORE_DB
    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    card = next(s for s in listed.sources if s["name"] == "clickstack")
    assert (card["store"], card["mode"], card["configured"]) == ("loom", "loom", True)
    assert (card["host"], card["port"], card["database"]) == ("", 0, "")  # none kept
    assert card["store_spec"]["read_namespaces"] == [READ_NS]
    assert card["contract"]["ok"] and card["breaker"]["state"] == "CLOSED"
    checked = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert checked.store == "loom" and checked.contract["ok"]
    # the credential inventory lists no credential for it: it holds none
    facts = await sources_app.credential_facts(ORG)
    assert facts and "clickstack" not in {f.name for f in facts}
    assert await sources_app.credential_facts(ORG, {"clickstack"}) == []


@pytest.mark.asyncio
async def test_a_dry_run_on_loom_checks_the_spec_and_writes_nothing(_cfg, monkeypatch) -> None:
    ch = _cfg
    _loom_gates(monkeypatch)
    out = await handle_tracker_source_add(_loom_input(dry_run=True))
    assert out.dry_run and not out.written and out.store == "loom"
    assert "loom.qa_sources" not in ch.inserted


# A mirror's, a code store's and a derived shadow's name.
_RESERVED = ("acl-0123456789abcdef01234567", "crs-0123456789abcdef01234567", "team~derived")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "code", "says"),
    [
        ({"host": "cs.example.com"}, "BAD_INPUT", "takes no host"),
        ({"password": "x"}, "BAD_INPUT", "takes no host"),
        ({"store_spec": None}, "BAD_INPUT", "store_spec.read_namespaces"),
        # each reserved form, refused by its form while the stubbed grant check admits it
        *(
            (
                {"store_spec": {"read_namespaces": [reserved]}},
                "BAD_STORE_SPEC",
                "is a mirror, code store or derived namespace",
            )
            for reserved in _RESERVED
        ),
        (
            {
                "store_spec": {
                    "read_namespaces": [READ_NS],
                    "kinds": {"issue": {"kind": "nope", "address": "nope://{container}/{number}"}},
                }
            },
            "BAD_STORE_SPEC",
            "is not a source kind",
        ),
        (
            {
                "store_spec": {
                    "read_namespaces": [READ_NS],
                    "kinds": {"issue": {"kind": "github", "address": "gh://{container}/{number}"}},
                }
            },
            "BAD_STORE_SPEC",
            "must start with",
        ),
        (
            {
                "store_spec": {
                    "read_namespaces": [READ_NS],
                    "kinds": {
                        "issue": {
                            "kind": "linear",
                            "address": "linear://{container}/issue/{number}",
                        }
                    },
                }
            },
            "BAD_STORE_SPEC",
            "keeps no numbered items: its item addresses carry no number",
        ),
        (
            {"store_spec": {"read_namespaces": [READ_NS], "relations": {"fixes": "closes"}}},
            "BAD_STORE_SPEC",
            "'closes' is not registered",
        ),
        # a link table's relation and the attributes it reads, as the registry holds them
        ({"store_spec": _link_spec(explode_links="closes")}, "BAD_STORE_SPEC", "'closes' is not"),
        (
            {"store_spec": _link_spec(explode_links="supersedes")},
            "BAD_STORE_SPEC",
            "'supersedes' is a decision relation",
        ),
        (
            {
                "store_spec": _link_spec(
                    columns={"release_version": "target", "status": "link:owner"}
                )
            },
            "BAD_STORE_SPEC",
            "relation 'member_of' declares no attribute 'owner'",
        ),
        (
            {"store_spec": _link_spec(explode_links="fixes")},
            "BAD_STORE_SPEC",
            "relation 'fixes' declares no attribute 'field.F_fix'",
        ),
        # registered in every namespace by the seed, but written by decision lineage alone
        (
            {
                "store_spec": {
                    "read_namespaces": [READ_NS],
                    "relations": {"references": "supersedes"},
                }
            },
            "BAD_STORE_SPEC",
            "'supersedes' is a decision relation",
        ),
    ],
)
async def test_add_on_loom_refuses_what_it_cannot_bind(
    _cfg, monkeypatch, over: dict[str, Any], code: str, says: str
) -> None:
    _loom_gates(monkeypatch)
    with pytest.raises(ValidationError, match=re.escape(says)) as refused:
        await handle_tracker_source_add(_loom_input(**over))
    assert refused.value.to_detail()["code"] == code
    assert "loom.qa_sources" not in _cfg.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", _RESERVED)
async def test_a_reserved_read_namespace_is_refused_by_its_form_before_the_grant_check(
    _cfg, monkeypatch, reserved: str
) -> None:
    """The real grant check refuses every reserved name (`authz.row_reach`), so a caller is
    answered BAD_STORE_SPEC only while the form check runs first."""
    _loom_gates(monkeypatch, admin=False)
    with pytest.raises(ValidationError, match="is a mirror, code store or derived") as refused:
        await handle_tracker_source_add(_loom_input(store_spec={"read_namespaces": [reserved]}))
    assert refused.value.to_detail()["code"] == "BAD_STORE_SPEC"
    assert "loom.qa_sources" not in _cfg.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec",
    [
        {"read_namespaces": [READ_NS], "relations": {"fixes": "closes"}},
        _link_spec(explode_links="closes", columns={"release_version": "target"}),
    ],
    ids=["edge", "link-table"],
)
async def test_add_on_loom_refuses_a_relation_a_read_namespace_derives(
    _cfg, monkeypatch, spec: dict[str, Any]
) -> None:
    """A derived rule's links are computed at read: no read of the binding finds one."""
    _loom_gates(monkeypatch, rules=("closes",))
    with pytest.raises(ValidationError, match="'closes' is a derived rule") as refused:
        await handle_tracker_source_add(_loom_input(store_spec=spec))
    assert refused.value.to_detail()["code"] == "BAD_STORE_SPEC"
    assert "loom.qa_sources" not in _cfg.inserted


@pytest.mark.asyncio
async def test_add_on_loom_binds_a_link_table_of_attributes_the_registry_declares(
    _cfg, monkeypatch
) -> None:
    """The seed's `member_of` declares `status` and the `field.*` family, which a board
    listing writes, so a link table of them binds and is stored as sent."""
    from server.tracker.domain import store_loom

    _loom_gates(monkeypatch)
    out = await handle_tracker_source_add(_loom_input(store_spec=_link_spec()))
    assert out.store_spec is not None
    table = out.store_spec.tables["release_items"]
    assert (table.explode_links, table.targets) == (
        "member_of",
        {"github://acme/projects/7": "26.3"},
    )
    (row,) = _cfg.inserted["loom.qa_sources"]
    assert store_loom.parse_spec(row["store_spec"]) == out.store_spec


@pytest.mark.asyncio
async def test_a_spec_with_a_link_table_waits_for_every_replica_to_read_one(
    _cfg, monkeypatch
) -> None:
    """An earlier build reads a spec with a link table as one that does not parse, so such a
    spec is stored, by an add or a switch, only once every replica runs the link tables'
    migration; a spec without one waits for the store's own migration alone."""
    from server.tracker.domain import store_loom

    _loom_gates(monkeypatch, runs=store_loom.LINK_TABLES_MIGRATION - 1)
    with pytest.raises(OverloadedError, match="not every Loom server runs this version"):
        await handle_tracker_source_add(_loom_input(store_spec=_link_spec()))
    assert "loom.qa_sources" not in _cfg.inserted
    await handle_tracker_source_add(_loom_input())
    with pytest.raises(OverloadedError, match="not every Loom server runs this version"):
        await handle_tracker_source_set_mapping(_switch(store_spec=_link_spec()))
    (row,) = _cfg.inserted["loom.qa_sources"]
    assert store_loom.parse_spec(row["store_spec"]) == store_loom.default_spec([READ_NS])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("relation", "says"),
    [("depends_on", None), ("blocked_chain", "'blocked_chain' is a derived rule")],
)
async def test_a_binding_reads_the_relations_its_read_namespaces_inherit_from_the_org(
    _cfg, monkeypatch, relation: str, says: str | None
) -> None:
    """Fails when the spec check reads each read namespace's own verbs over the seed
    alone: a relation of the org layer, which every read namespace inherits, is refused as
    registered in none, and an org derived rule passes as a stored relation. The read
    namespace registers no verb of its own."""
    from server.identity.app import namespace_kinds, namespace_ontology
    from server.identity.store import ontology as ontology_store

    rule = '{"path":[{"direction":"out","optional":false,"relation":"fixes"}],"project":""}'
    verb = {"kind": "relation_verb", "status": "accepted", "attributes": "[]", "aliases": []}
    org = [{**verb, "name": "depends_on"}, {**verb, "name": "blocked_chain", "derived_json": rule}]
    stamp = ontology_store.OrgStamp(1, len(org))

    async def read_relation_verbs(_org: str, _names: Any) -> tuple[list[Any], Any]:
        return [], stamp

    async def read_org_rows(_org: str, *, chars: int) -> tuple[list[Any], Any]:
        return org, stamp

    async def kind_map(_org: str, **_: Any) -> dict[str, str]:
        return {}

    real = namespace_ontology.load_relations_of
    _loom_gates(monkeypatch)
    # the real registry read, over the org layer's rows
    monkeypatch.setattr(namespace_ontology, "load_relations_of", real)
    monkeypatch.setattr(ontology_store, "read_relation_verbs", read_relation_verbs)
    monkeypatch.setattr(ontology_store, "read_org_rows", read_org_rows)
    monkeypatch.setattr(namespace_kinds, "kind_map", kind_map)
    namespace_ontology._org_bases.pop(ORG, None)
    spec = {"read_namespaces": [READ_NS], "relations": {"fixes": relation}}
    if says is None:
        out = await handle_tracker_source_add(_loom_input(store_spec=spec, dry_run=True))
        assert out.dry_run and out.store_spec is not None
        assert out.store_spec.relations == {"fixes": relation}
        return
    with pytest.raises(ValidationError, match=re.escape(says)) as refused:
        await handle_tracker_source_add(_loom_input(store_spec=spec, dry_run=True))
    assert refused.value.to_detail()["code"] == "BAD_STORE_SPEC"


@pytest.mark.asyncio
async def test_an_external_source_takes_no_spec_and_needs_its_endpoint(_cfg) -> None:
    with pytest.raises(ValidationError, match="store loom only"):
        await handle_tracker_source_add(_add_input(store_spec={"read_namespaces": [READ_NS]}))
    with pytest.raises(ValidationError, match="required for store external"):
        await handle_tracker_source_add(_add_input(host=""))


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, None])
async def test_add_on_loom_reads_only_namespaces_its_caller_administers(
    _cfg, monkeypatch, admin: bool | None
) -> None:
    from server.auth import fail_closed

    unverified: list[bool] = []
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: unverified.append(True))
    _loom_gates(monkeypatch, admin=admin)
    with pytest.raises(AuthInsufficientError, match=f"read namespace '{READ_NS}'"):
        await handle_tracker_source_add(_loom_input())
    assert "loom.qa_sources" not in _cfg.inserted
    # a grant that could not be read answers as a refusal, and the request says so
    assert unverified == ([True] if admin is None else [])


@pytest.mark.asyncio
async def test_add_on_loom_waits_for_every_replica(_cfg, monkeypatch) -> None:
    _loom_gates(monkeypatch, fleet=False)
    with pytest.raises(Exception, match="not every Loom server runs this version") as refused:
        await handle_tracker_source_add(_loom_input())
    assert getattr(refused.value, "status_code", 0) == 503
    assert "loom.qa_sources" not in _cfg.inserted


@pytest.mark.asyncio
async def test_a_binding_added_on_loom_takes_no_credential_or_mapping_and_keeps_no_database(
    _cfg, monkeypatch
) -> None:
    _loom_gates(monkeypatch)
    await handle_tracker_source_add(_loom_input())
    for call in (
        lambda: handle_tracker_source_rotate(
            TrackerSourceRotateInput(org=ORG, name="clickstack", user="u", password="p")
        ),
        lambda: handle_tracker_source_set_mapping(
            TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None)
        ),
        lambda: handle_tracker_source_inspect(
            TrackerSourceInspectInput(org=ORG, name="clickstack")
        ),
    ):
        with pytest.raises(ValidationError) as refused:
            await call()
        assert refused.value.to_detail()["code"] == "NOT_EXTERNAL"
    rows = _cfg.inserted["loom.qa_sources"]
    written = len(rows)
    with pytest.raises(ValidationError) as switch:
        await handle_tracker_source_set_mapping(
            TrackerSourceSetMappingInput(org=ORG, name="clickstack", mapping=None, store="external")
        )
    assert switch.value.to_detail()["code"] == "NO_EXTERNAL"
    assert len(rows) == written  # nothing written


@pytest.mark.asyncio
async def test_an_audience_on_loom_is_checked_against_its_spec_with_no_external_read(
    _cfg, monkeypatch
) -> None:
    """The github kind lower-cases a repository in its addresses: a binding stores its
    repositories and audience containers so, whatever spelling the caller sent."""
    from server.tracker.domain.namespaces import tracker_namespace

    async def no_external_read(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a binding on Loom's store read an external database")

    ch = _cfg
    _loom_gates(monkeypatch)
    private = TrackerSourceNamespaceSpec(
        namespace=PRIVATE, repos=["ClickHouse/stack-private"], restricted=True
    )
    added_out = await handle_tracker_source_add(_loom_input(namespaces=[private]))
    assert added_out.namespaces[0]["repos"] == ["clickhouse/stack-private"]
    cfg = tracker_namespace(ORG, PRIVATE)
    assert cfg is not None and cfg.repos == ("clickhouse/stack-private",)
    monkeypatch.setattr(sources_app.contract, "check_shared", no_external_read)
    monkeypatch.setattr(source_health, "containers_present", no_external_read)
    check = TrackerSourceCheckInput(org=ORG, name="clickstack")
    (undeclared,) = (await handle_tracker_source_check(check)).audiences
    assert (undeclared.namespace, undeclared.declared, undeclared.ok) == (PRIVATE, False, False)
    assert undeclared.problem == sources_app._NO_AUDIENCE.format(ns=PRIVATE)
    out = await _audience_change(PRIVATE, "ClickHouse/stack-private")
    assert out.written and out.check.declared and out.check.ok
    assert out.check.notes == [sources_app._LOOM_UNSAMPLED]
    assert out.audience is not None and out.audience.containers == ["clickhouse/stack-private"]
    (declared,) = (await handle_tracker_source_check(check)).audiences
    assert declared == out.check
    added, written = ch.inserted["loom.qa_sources"]
    assert (written["store"], written["store_spec"]) == ("loom", added["store_spec"])
    stored = json.loads(written["namespaces_json"])[PRIVATE]
    assert stored["repos"] == ["clickhouse/stack-private"]
    assert stored["audience"]["containers"] == ["clickhouse/stack-private"]
    cfg = tracker_namespace(ORG, PRIVATE)
    assert cfg is not None and cfg.aud_containers == ("clickhouse/stack-private",)


@pytest.mark.asyncio
async def test_removing_a_binding_on_loom_retires_its_row_with_its_store(_cfg, monkeypatch) -> None:
    from server.tracker.domain import store_loom

    ch = _cfg
    _loom_gates(monkeypatch)
    await handle_tracker_source_add(_loom_input())
    out = await handle_tracker_source_remove(
        TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
    )
    assert out.deactivated
    added, retired = ch.inserted["loom.qa_sources"]
    assert retired["active"] is False and retired["store"] == "loom"
    assert retired["store_spec"] == added["store_spec"]
    assert store_loom.parse_spec(retired["store_spec"]) == store_loom.default_spec([READ_NS])


# ---------------------------------------------------------------- switching a binding's store

PUBLIC_PAIR = [
    TrackerSourceNamespaceSpec(namespace="tracker-clickstack", repos=["ClickHouse/clickstack"]),
    TrackerSourceNamespaceSpec(namespace="tracker-clickstack-docs", repos=["ClickHouse/docs"]),
]


async def _external_binding(
    monkeypatch: pytest.MonkeyPatch,
    *,
    follow: int = 0,
    mapping: Any = None,
    namespaces: list[TrackerSourceNamespaceSpec] = PUBLIC_PAIR,
) -> list[Any]:
    """An external binding of two public namespaces, with every replica reading Loom's
    store and `follow` items whose id follows their address. Returns the mapping each probe
    read through (each probe reads the views), and appends to it each binding counted."""
    from server.core import ch as core_ch
    from server.observability import audit
    from server.tracker.app import loom_reads

    _loom_gates(monkeypatch)
    monkeypatch.setattr(audit, "get_client", core_ch.get_client)  # the fake, as patched
    seen: list[Any] = []
    real_probe = sources_app._probe_or_refuse

    async def probe(**kw: Any) -> Any:
        seen.append(kw["mapping"])
        return await real_probe(**{**kw, "mapping": None})

    async def ids_following(src_row: Any, spec: Any) -> int:
        seen.append(("counted", src_row.store))
        return follow

    monkeypatch.setattr(sources_app, "_probe_or_refuse", probe)
    monkeypatch.setattr(loom_reads, "ids_following_addresses", ids_following)
    over: dict[str, Any] = {"namespaces": namespaces}
    if mapping is not None:
        over["mapping"] = mapping
    await handle_tracker_source_add(_add_input(**over))
    return seen


def _switch(**over: Any) -> TrackerSourceSetMappingInput:
    return TrackerSourceSetMappingInput(org=ORG, name="clickstack", **over)


def _snapshot_entry(namespace: str) -> dict[str, Any]:
    """The binding's namespace entry as this process's registry snapshot holds it."""
    stored = rs.find(ORG, "clickstack")
    assert stored is not None
    return stored.namespaces[namespace]


def _switches(ch: Any) -> list[dict[str, Any]]:
    """The store switch audit rows, each subject parsed."""
    return [
        {**r, "subject": json.loads(r["subject"])}
        for r in ch.inserted.get("loom.audit_log", [])
        if r["event_type"] == "tracker.source.store_switch"
    ]


@pytest.mark.asyncio
async def test_a_switch_to_loom_keeps_the_external_database_and_is_audited_first(
    _cfg, monkeypatch
) -> None:
    from server.tracker.domain import store_loom
    from server.tracker.domain.namespaces import tracker_namespace

    ch = _cfg
    await _external_binding(monkeypatch)
    order: list[str] = []
    insert = ch.insert

    async def ordered(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        order.append(table)
        await insert(table, rows, *a, **kw)

    monkeypatch.setattr(ch, "insert", ordered)
    added = ch.inserted["loom.qa_sources"][-1]
    out = await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    spec = store_loom.default_spec([READ_NS])
    assert (out.store, out.store_spec, out.written, out.ids_follow_addresses) == (
        "loom",
        spec,
        True,
        0,
    )
    assert out.contract["mode"] == "loom" and out.contract["source"] == "clickstack"
    row = ch.inserted["loom.qa_sources"][-1]
    assert row["store"] == "loom" and store_loom.parse_spec(row["store_spec"]) == spec
    kept = ("host", "port", "database", "user", "password_enc", "mapping_json", "created_at")
    assert {k: row[k] for k in kept} == {k: added[k] for k in kept}
    # every namespace's row in one insert, at one time, before the registry row
    assert order == ["loom.audit_log", "loom.qa_sources"]
    switches = _switches(ch)
    assert [r["namespace"] for r in switches] == ["tracker-clickstack", "tracker-clickstack-docs"]
    assert {r["actor"] for r in switches} == {"alice"}
    assert len({r["ts"] for r in switches}) == 1
    assert switches[0]["subject"] == {
        "name": "clickstack",
        "from": "external",
        "to": "loom",
        "store_spec_sha256": store_loom.spec_digest(spec),
        "ids_follow_addresses": 0,
        "allow_address_ids": False,
    }
    assert READ_NS not in json.dumps(switches[0]["subject"])
    cfg = tracker_namespace(ORG, "tracker-clickstack")  # this process serves it at once
    assert cfg is not None and cfg.store == "loom" and cfg.store_spec == spec
    # stored as Loom's addresses spell the repository, the database's spelling kept beside
    assert cfg.repos == ("clickhouse/clickstack",)
    assert json.loads(row["namespaces_json"])["tracker-clickstack"] == {
        "repos": ["clickhouse/clickstack"],
        "restricted": False,
        "join_policy": "",
        qs.DATABASE_SPELLING: {"repos": ["ClickHouse/clickstack"], "containers": []},
    }
    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    card = next(s for s in listed.sources if s["name"] == "clickstack")
    assert (card["store"], card["host"], card["database"]) == (
        "loom",
        "cs.clickhouse.cloud",
        "loom_qa",
    )
    # the credential inventory names the trackers the kept credential serves, with no feed
    (fact,) = await sources_app.credential_facts(ORG, {"clickstack"})
    assert (fact.mode, fact.feed, fact.namespaces) == (
        "loom",
        None,
        ("tracker-clickstack", "tracker-clickstack-docs"),
    )


@pytest.mark.asyncio
async def test_a_switch_back_probes_the_kept_database_with_the_mapping_kept_or_sent(
    _cfg, monkeypatch
) -> None:
    from server.tracker.domain import mapping as m
    from server.tracker.domain import store_loom
    from server.tracker.domain.namespaces import tracker_namespace

    ch = _cfg
    raw = {"tables": {"github_issues": _MAPPED_ISSUES}}
    stored = m.parse(raw).to_json()
    seen = await _external_binding(monkeypatch, mapping=raw)
    to_loom = _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    await handle_tracker_source_set_mapping(to_loom)
    loom_spec = ch.inserted["loom.qa_sources"][-1]["store_spec"]
    out = await handle_tracker_source_set_mapping(_switch(store="external"))
    assert (out.store, out.store_spec, out.ids_follow_addresses) == ("external", None, None)
    assert seen[-1].to_json() == stored  # omitted: the stored mapping, probed
    row = ch.inserted["loom.qa_sources"][-1]
    assert (row["store"], row["mapping_json"], row["store_spec"]) == ("external", stored, loom_spec)
    assert seen.count(("counted", "external")) == 1  # the switch back counts nothing
    cfg = tracker_namespace(ORG, "tracker-clickstack")
    assert cfg is not None and cfg.repos == ("ClickHouse/clickstack",)
    assert qs.DATABASE_SPELLING not in json.loads(row["namespaces_json"])["tracker-clickstack"]
    back = _switches(ch)[-1]["subject"]
    assert (back["from"], back["to"], back["store_spec_sha256"]) == ("loom", "external", "")
    # the spec it keeps for switching back is listed to an admin of every namespace alone
    listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    card = next(s for s in listed.sources if s["name"] == "clickstack")
    assert card["store"] == "external"
    assert store_loom.StoreSpec.model_validate(card["store_spec"]) == store_loom.parse_spec(
        loom_spec
    )

    async def no_grants(org: str, subject: str, names: list[str]) -> dict[str, Any]:
        return {}

    with monkeypatch.context() as m:
        m.setattr(sources_app, "_caller_grants", no_grants)
        listed = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    assert "store_spec" not in next(s for s in listed.sources if s["name"] == "clickstack")
    await handle_tracker_source_set_mapping(to_loom)
    await handle_tracker_source_set_mapping(_switch(store="external", mapping=None))
    assert seen[-1] is None and ch.inserted["loom.qa_sources"][-1]["mapping_json"] == ""
    assert len(_switches(ch)) == 8


@pytest.mark.asyncio
async def test_a_switched_row_holds_loom_s_spelling_which_an_older_build_reads_as_it_is(
    _cfg, monkeypatch
) -> None:
    """A build that serves bindings on Loom's store reads a switched row's `repos` as the
    row holds them, and ignores the spelling kept for the external database: the read's
    address prefixes (`loom_gate.read_scope`) must already match Loom's addresses. The
    address-id count of the switch reads them so too."""
    from server.tracker.app import loom_reads
    from server.tracker.domain import store_loom
    from server.tracker.domain.namespaces import tracker_namespace

    await _external_binding(monkeypatch)
    counted: list[list[str]] = []

    async def ids_following(row: Any, spec: Any) -> int:
        counted.append(sorted(r for e in row.namespaces.values() for r in e["repos"]))
        return 0

    monkeypatch.setattr(loom_reads, "ids_following_addresses", ids_following)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    assert counted == [["clickhouse/clickstack", "clickhouse/docs"]]
    switched = rs.find(ORG, "clickstack")
    assert switched is not None
    older = {
        ns: {k: v for k, v in e.items() if k != qs.DATABASE_SPELLING}
        for ns, e in switched.namespaces.items()
    }
    rs.reset_for_tests([dataclasses.replace(switched, namespaces=older)])
    cfg = tracker_namespace(ORG, "tracker-clickstack")
    assert cfg is not None and cfg.store_spec is not None
    template = cfg.store_spec.kinds["issue"].address
    (prefix,) = store_loom.address_prefixes(template, cfg.repos)
    ref = store_loom.spelled(cfg.store_spec, "ClickHouse/clickstack#7")
    assert (store_loom.address_of(template, ref) or "").startswith(prefix)


def _older_build_row(ch: Any) -> dict[str, Any]:
    """The binding's last row as a build that keeps no `DATABASE_SPELLING` writes it again
    (its `set_audience`): each namespace entry without it."""
    last = ch.inserted["loom.qa_sources"][-1]
    older = {
        ns: {k: v for k, v in e.items() if k != qs.DATABASE_SPELLING}
        for ns, e in json.loads(last["namespaces_json"]).items()
    }
    return {**last, "version": last["version"] + 1, "namespaces_json": json.dumps(older)}


KEPT_CASE_SPEC = {**tl.TICKETS_SPEC, "read_namespaces": [READ_NS]}


@pytest.mark.asyncio
async def test_a_switched_row_an_older_build_rewrote_refuses_the_switch_back_and_takes_a_lower_casing_spec(
    _cfg, monkeypatch
) -> None:
    """A registry write by a build that drops `DATABASE_SPELLING` leaves Loom's lower-cased
    spelling alone. A switch back would read it in the database, so it refuses, a write
    that lands while the switch probes the database included, and writes nothing. A new
    spec whose kinds lower-case containers loses nothing more: it is served, and leaves the
    entries without the spelling, so the switch back still refuses."""
    ch = _cfg
    await _external_binding(monkeypatch)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    older = _older_build_row(ch)
    probe = sources_app._probe_or_refuse

    async def older_build_writes(**kw: Any) -> Any:
        ch.inserted["loom.qa_sources"].append(older)
        return await probe(**kw)

    written, audits = len(ch.inserted["loom.qa_sources"]), len(_switches(ch))
    with monkeypatch.context() as m:
        m.setattr(sources_app, "_probe_or_refuse", older_build_writes)
        for call in (
            _switch(store="external"),  # refused under the claim, on the row as stored
            _switch(store="external", dry_run=True),
        ):
            with pytest.raises(ValidationError) as refused:
                await handle_tracker_source_set_mapping(call)
            assert refused.value.to_detail()["code"] == "DATABASE_SPELLING_LOST"
    assert "keeps serving from Loom's store" in str(refused.value)
    assert "deletes its tracker namespaces and their grants" in str(refused.value)
    # the older build's row alone, written once during the first probe, and no audit row
    assert (len(ch.inserted["loom.qa_sources"]), len(_switches(ch))) == (written + 1, audits)
    out = await handle_tracker_source_set_mapping(
        _switch(store_spec={"read_namespaces": ["acme-wiki"]})
    )
    assert (out.store, out.written) == ("loom", True)
    assert [(a["subject"]["from"], a["subject"]["to"]) for a in _switches(ch)[audits:]] == [
        ("loom", "loom"),
        ("loom", "loom"),
    ]
    for ns, repo in (("tracker-clickstack", "clickstack"), ("tracker-clickstack-docs", "docs")):
        entry = _snapshot_entry(ns)
        assert entry["repos"] == [f"clickhouse/{repo}"] and qs.DATABASE_SPELLING not in entry
    with pytest.raises(ValidationError) as refused:
        await handle_tracker_source_set_mapping(_switch(store="external"))
    assert refused.value.to_detail()["code"] == "DATABASE_SPELLING_LOST"


@pytest.mark.asyncio
async def test_a_lost_spelling_refuses_a_spec_whose_kinds_keep_containers_as_given(
    _cfg, monkeypatch
) -> None:
    """Once an entry lost the database's spelling, a spec whose kinds keep containers as
    given would read the lower-cased spelling left as given, and would pass it for the
    database's on the way back: it refuses, a dry run included, and writes nothing."""
    ch = _cfg
    await _external_binding(monkeypatch)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    ch.inserted["loom.qa_sources"].append(_older_build_row(ch))
    tl.tickets_keep_case(monkeypatch)
    written, audits = len(ch.inserted["loom.qa_sources"]), len(_switches(ch))
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as refused:
            await handle_tracker_source_set_mapping(
                _switch(store_spec=KEPT_CASE_SPEC, dry_run=dry_run)
            )
        assert refused.value.to_detail()["code"] == "DATABASE_SPELLING_LOST"
    assert (len(ch.inserted["loom.qa_sources"]), len(_switches(ch))) == (written, audits)


@pytest.mark.asyncio
async def test_a_row_on_kinds_that_keep_containers_loses_nothing_to_an_older_build(
    _cfg, monkeypatch
) -> None:
    """Under kinds that keep containers as given, Loom's spelling is the database's: a row
    an older build wrote again switches back, as the database spells its repositories."""
    ch = _cfg
    await _external_binding(monkeypatch)
    tl.tickets_keep_case(monkeypatch)
    await handle_tracker_source_set_mapping(_switch(store="loom", store_spec=KEPT_CASE_SPEC))
    assert _snapshot_entry("tracker-clickstack")["repos"] == ["ClickHouse/clickstack"]
    ch.inserted["loom.qa_sources"].append(_older_build_row(ch))
    await handle_tracker_source_set_mapping(_switch(store="external"))
    back = _snapshot_entry("tracker-clickstack")
    assert back["repos"] == ["ClickHouse/clickstack"] and qs.DATABASE_SPELLING not in back


@pytest.mark.asyncio
async def test_an_audience_set_while_switched_is_kept_as_sent_for_the_way_back(
    _cfg, monkeypatch
) -> None:
    """On Loom's store an audience's containers are stored as its addresses spell them, and
    as sent beside them; the switch back restores the database's spelling of the
    repositories and of the audience set meanwhile."""
    from server.tracker.domain.namespaces import tracker_namespace

    private = TrackerSourceNamespaceSpec(
        namespace=PRIVATE, repos=["ClickHouse/stack-private"], restricted=True
    )
    await _external_binding(monkeypatch, namespaces=[private])
    await _audience_change(PRIVATE, "ClickHouse/stack-private")
    to_loom = _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    await handle_tracker_source_set_mapping(to_loom)
    entry = _snapshot_entry(PRIVATE)
    assert entry["audience"]["containers"] == ["clickhouse/stack-private"]
    assert entry[qs.DATABASE_SPELLING]["containers"] == ["ClickHouse/stack-private"]
    out = await _audience_change(PRIVATE, "Acme/Private")
    assert out.audience is not None and out.audience.containers == ["acme/private"]
    entry = _snapshot_entry(PRIVATE)
    assert entry["audience"]["containers"] == ["acme/private"]
    assert entry[qs.DATABASE_SPELLING] == {
        "repos": ["ClickHouse/stack-private"],
        "containers": ["Acme/Private"],
    }
    cfg = tracker_namespace(ORG, PRIVATE)
    assert cfg is not None and cfg.aud_containers == ("acme/private",)
    await handle_tracker_source_set_mapping(_switch(store="external"))
    back = _snapshot_entry(PRIVATE)
    assert back["repos"] == ["ClickHouse/stack-private"]
    assert back["audience"]["containers"] == ["Acme/Private"]
    assert qs.DATABASE_SPELLING not in back
    cfg = tracker_namespace(ORG, PRIVATE)
    assert cfg is not None and cfg.aud_containers == ("Acme/Private",)


@pytest.mark.asyncio
async def test_an_audience_sent_as_listed_while_switched_keeps_the_database_spelling(
    _cfg, monkeypatch
) -> None:
    """While the binding reads Loom's store the listing spells its containers as Loom's
    addresses do: one sent back so that the entry already names, as an audience container
    or a repository, keeps the database's spelling for the way back, and a new one is kept
    as sent."""
    from server.tracker.domain.namespaces import tracker_namespace

    private = TrackerSourceNamespaceSpec(
        namespace=PRIVATE, repos=["ClickHouse/stack-private"], restricted=True
    )
    await _external_binding(monkeypatch, namespaces=[private])
    await _audience_change(PRIVATE, "ClickHouse/Shared")
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    listed = _snapshot_entry(PRIVATE)
    assert (listed["repos"], listed["audience"]["containers"]) == (
        ["clickhouse/stack-private"],
        ["clickhouse/shared"],
    )
    sent = [*listed["audience"]["containers"], *listed["repos"], "Acme/Private"]
    await handle_tracker_source_set_audience(
        TrackerSourceSetAudienceInput(
            org=ORG, name="clickstack", namespace=PRIVATE, audience={"containers": sent}
        )
    )
    database = ["Acme/Private", "ClickHouse/Shared", "ClickHouse/stack-private"]
    assert _snapshot_entry(PRIVATE)[qs.DATABASE_SPELLING]["containers"] == database
    await handle_tracker_source_set_mapping(_switch(store="external"))
    assert _snapshot_entry(PRIVATE)["audience"]["containers"] == database
    cfg = tracker_namespace(ORG, PRIVATE)
    assert cfg is not None and cfg.aud_containers == tuple(database)


@pytest.mark.asyncio
async def test_a_check_after_a_switch_another_replica_served_checks_the_store_it_reads(
    _cfg, monkeypatch
) -> None:
    """`tracker.source.check` reads the binding's row past this process's snapshot, so a
    switch made on another replica is checked on Loom's store, never on the database the
    binding left."""
    await _external_binding(monkeypatch)
    before = rs.find(ORG, "clickstack")
    assert before is not None
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    rs.reset_for_tests([before])  # this process has not read the switch yet
    refreshes: list[bool] = []
    refresh = rs.refresh_db_sources

    async def counted(*, force: bool = False, ch: Any | None = None) -> Any:
        refreshes.append(force)
        return await refresh(force=force, ch=ch)

    monkeypatch.setattr(rs, "refresh_db_sources", counted)
    checked = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert checked.store == "loom" and refreshes == [False, True]
    checked = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert checked.store == "loom" and refreshes == [False, True, False]


@pytest.mark.asyncio
async def test_a_check_reads_a_row_kept_from_before_a_switch_again_before_the_registry(
    _cfg, monkeypatch
) -> None:
    """A row this process kept from before a switch its snapshot already holds is read again
    past the cache, and the check reads the registry no second time."""
    await _external_binding(monkeypatch)
    kept = await rs.active_store(ORG, "clickstack")
    assert kept is not None and kept.store == "external"
    forget = rs.forget_active
    monkeypatch.setattr(rs, "forget_active", lambda org, name: None)  # served elsewhere
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    monkeypatch.setattr(rs, "forget_active", forget)
    refreshes: list[bool] = []
    refresh = rs.refresh_db_sources

    async def counted(*, force: bool = False, ch: Any | None = None) -> Any:
        refreshes.append(force)
        return await refresh(force=force, ch=ch)

    monkeypatch.setattr(rs, "refresh_db_sources", counted)
    checked = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert checked.store == "loom" and refreshes == [False]


@pytest.mark.asyncio
async def test_a_check_after_a_spec_change_another_replica_served_checks_that_spec(
    _cfg, monkeypatch
) -> None:
    """A spec changed on another replica, on the same store, is checked as the binding's
    reads use it: the spec its row names now, not this process's snapshot's."""
    from server.tracker.app import loom_reads

    await _external_binding(monkeypatch)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    before = rs.find(ORG, "clickstack")
    await handle_tracker_source_set_mapping(_switch(store_spec={"read_namespaces": ["acme-wiki"]}))
    rs.reset_for_tests([before])  # this process has not read the change yet
    counted: list[list[str]] = []

    async def health(row: Any, spec: Any) -> None:
        counted.append(list(spec.read_namespaces))

    monkeypatch.setattr(loom_reads, "health", health)
    checked = await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert checked.store == "loom" and counted == [["acme-wiki"]]


@pytest.mark.asyncio
async def test_a_check_of_a_binding_retired_on_another_replica_checks_nothing(
    _cfg, monkeypatch
) -> None:
    """A binding retired elsewhere is no source to the check, as it is to the reads, while
    this process's snapshot still holds it."""

    async def no_check(*a: Any, **kw: Any) -> Any:
        raise AssertionError("the store was checked")

    await _external_binding(monkeypatch)
    before = rs.find(ORG, "clickstack")
    await handle_tracker_source_remove(
        TrackerSourceRemoveInput(org=ORG, name="clickstack", confirm="clickstack")
    )
    rs.reset_for_tests([before])  # this process has not read the retirement yet
    monkeypatch.setattr(sources_app.contract, "check_shared", no_check)
    with pytest.raises(ValidationError) as refused:
        await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    assert refused.value.to_detail()["code"] == "NOT_A_SOURCE"


@pytest.mark.asyncio
async def test_a_check_that_cannot_read_the_binding_s_row_checks_nothing(_cfg, monkeypatch) -> None:
    """The check refuses rather than check the store this process's snapshot names, which a
    switch served elsewhere may have left."""
    await _external_binding(monkeypatch)

    async def unread(org: str, name: str) -> Any:
        raise ConnectionError("unreachable")

    async def no_check(*a: Any, **kw: Any) -> Any:
        raise AssertionError("the store was checked")

    monkeypatch.setattr(rs, "active_store", unread)
    monkeypatch.setattr(sources_app.contract, "check_shared", no_check)
    with pytest.raises(BackendUnavailableError) as refused:
        await handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name="clickstack"))
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retryable"]) == ("sources_registry_unread", True)


@pytest.mark.asyncio
async def test_a_binding_on_loom_rotates_the_credential_it_keeps_for_switching_back(
    _cfg, monkeypatch
) -> None:
    """A password changed upstream while the binding reads Loom's store is set on the row,
    after a probe of the kept database with it; the binding stays on Loom's store, and the
    switch back signs in with the new credential."""
    ch = _cfg
    await _external_binding(monkeypatch)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    before = ch.inserted["loom.qa_sources"][-1]
    probe = sources_app._probe_or_refuse
    signed_in: list[tuple[str, str]] = []

    async def recorded(**kw: Any) -> Any:
        signed_in.append((kw["user"], kw["password"]))
        return await probe(**kw)

    monkeypatch.setattr(sources_app, "_probe_or_refuse", recorded)
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name="clickstack", user="loom_ro2", password="n3w")
    )
    row = ch.inserted["loom.qa_sources"][-1]
    assert (row["store"], row["store_spec"], row["user"]) == (
        "loom",
        before["store_spec"],
        "loom_ro2",
    )
    assert row["password_enc"] != before["password_enc"]
    out = await handle_tracker_source_set_mapping(_switch(store="external"))
    assert out.store == "external"
    assert signed_in == [("loom_ro2", "n3w"), ("loom_ro2", "n3w")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "code", "says"),
    [
        ({"store": "loom"}, "BAD_STORE_SPEC", "store_spec.read_namespaces"),
        (
            {"store": "loom", "store_spec": {"read_namespaces": [READ_NS]}, "mapping": {}},
            "BAD_INPUT",
            "store loom takes no mapping",
        ),
        (
            {"store": "loom", "store_spec": {"read_namespaces": [READ_NS]}, "mapping": None},
            "BAD_INPUT",
            "store loom takes no mapping",
        ),
        ({"store_spec": {"read_namespaces": [READ_NS]}}, "BAD_INPUT", "store loom only"),
        ({"store": "external", "allow_address_ids": True}, "BAD_INPUT", "store loom only"),
        ({"allow_address_ids": True}, "BAD_INPUT", "store loom only"),
    ],
)
async def test_a_switch_refuses_what_its_store_cannot_take(
    _cfg, monkeypatch, over: dict[str, Any], code: str, says: str
) -> None:
    ch = _cfg
    await _external_binding(monkeypatch)
    with pytest.raises(ValidationError, match=re.escape(says)) as refused:
        await handle_tracker_source_set_mapping(_switch(**over))
    assert refused.value.to_detail()["code"] == code
    assert len(ch.inserted["loom.qa_sources"]) == 1 and _switches(ch) == []


@pytest.mark.asyncio
async def test_a_dry_run_switch_answers_the_filled_spec_and_the_count_and_writes_nothing(
    _cfg, monkeypatch
) -> None:
    from server.tracker.domain import store_loom

    ch = _cfg
    await _external_binding(monkeypatch, follow=3)
    out = await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]}, dry_run=True)
    )
    assert (out.dry_run, out.written, out.ids_follow_addresses) == (True, False, 3)
    assert out.store_spec == store_loom.default_spec([READ_NS])
    assert len(ch.inserted["loom.qa_sources"]) == 1 and _switches(ch) == []


@pytest.mark.asyncio
async def test_ids_that_follow_addresses_refuse_a_switch_until_the_admin_allows_them(
    _cfg, monkeypatch
) -> None:
    ch = _cfg
    await _external_binding(monkeypatch, follow=3)
    to_loom = {"store": "loom", "store_spec": {"read_namespaces": [READ_NS]}}
    with pytest.raises(ValidationError, match="3 items of 'clickstack'") as refused:
        await handle_tracker_source_set_mapping(_switch(**to_loom))
    detail = refused.value.to_detail()
    assert (detail["code"], detail["ids_follow_addresses"]) == ("IDS_FOLLOW_ADDRESSES", 3)
    assert len(ch.inserted["loom.qa_sources"]) == 1 and _switches(ch) == []
    out = await handle_tracker_source_set_mapping(_switch(**to_loom, allow_address_ids=True))
    assert out.written and out.ids_follow_addresses == 3
    subject = _switches(ch)[0]["subject"]
    assert (subject["ids_follow_addresses"], subject["allow_address_ids"]) == (3, True)


@pytest.mark.asyncio
async def test_a_switch_to_loom_waits_for_every_replica(_cfg, monkeypatch) -> None:
    ch = _cfg
    await _external_binding(monkeypatch)
    _loom_gates(monkeypatch, fleet=False)
    with pytest.raises(OverloadedError, match="not every Loom server runs this version") as refused:
        await handle_tracker_source_set_mapping(
            _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
        )
    assert refused.value.status_code == 503
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert len(ch.inserted["loom.qa_sources"]) == 1 and _switches(ch) == []


@pytest.mark.asyncio
async def test_a_switch_whose_audit_rows_fail_switches_nothing(_cfg, monkeypatch) -> None:
    from server.tracker.domain.namespaces import tracker_namespace

    ch = _cfg
    await _external_binding(monkeypatch)
    insert = ch.insert

    async def unwritten(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if table == "loom.audit_log":
            raise ConnectionError("the audit log is unreachable")
        await insert(table, rows, *a, **kw)

    monkeypatch.setattr(ch, "insert", unwritten)
    with pytest.raises(ConnectionError):
        await handle_tracker_source_set_mapping(
            _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
        )
    assert len(ch.inserted["loom.qa_sources"]) == 1 and _switches(ch) == []
    cfg = tracker_namespace(ORG, "tracker-clickstack")
    assert cfg is not None and cfg.store == "external"


@pytest.mark.asyncio
async def test_a_switch_decided_on_a_store_the_binding_left_is_refused(_cfg, monkeypatch) -> None:
    """Another replica switched the binding back while this call probed the database it
    kept: the call writes nothing, and sent again checks the row as it is."""
    ch = _cfg
    await _external_binding(monkeypatch)
    await handle_tracker_source_set_mapping(
        _switch(store="loom", store_spec={"read_namespaces": [READ_NS]})
    )
    probe = sources_app._probe_or_refuse

    async def switched_meanwhile(**kw: Any) -> Any:
        got = await probe(**kw)
        latest = ch.inserted["loom.qa_sources"][-1]
        ch.inserted["loom.qa_sources"].append(
            {**latest, "store": "external", "version": latest["version"] + 1}
        )
        return got

    monkeypatch.setattr(sources_app, "_probe_or_refuse", switched_meanwhile)
    rows = len(ch.inserted["loom.qa_sources"])
    with pytest.raises(GrantBusyError):
        await handle_tracker_source_set_mapping(_switch(store="external"))
    assert len(ch.inserted["loom.qa_sources"]) == rows + 1  # the other replica's row alone
    assert [r["subject"]["to"] for r in _switches(ch)] == ["loom", "loom"]
