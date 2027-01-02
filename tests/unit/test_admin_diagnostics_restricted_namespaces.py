"""The platform-admin diagnostics and a restricted namespace, on clickhouse-local against
the real tables.

`events.tail`, `budget.violations`, `consumers` (its rows, its outcome feedback and its
tagging) and `fleet.cost` in every grouping leave out the rows of each restricted
namespace the restricted gate refuses the caller at viewer, in their statements: before a
group, a sum or a limit. The rows are matched as `(org, namespace)`, so a standard
namespace of the same name in another org stays. `audit.summary` counts none of such a
namespace's rows, whether it names the namespace or not. A caller the gate admits reads
the rows. A restricted set that cannot be read in one org answers 503. With auth off
nothing is left out.

A diagnostic reads the restricted rows of the orgs it spans in one statement, and binds an
org list longer than one parameter carries in as many parameters as it needs.

A namespace whose default label names a namespace the caller does not read is left out
the same way, by `events.tail`, `budget.violations`, `consumers`, `fleet.cost`,
`vector_search.report` and `audit.summary`, named or not, and an org whose label state
cannot be read answers 503. The repositories of `workers.status` leave out a registered
restricted repository the caller may not read.

A repository the gate would not show the caller at viewer is left out the same way, by
`events.tail`, `budget.violations`, `consumers`, `fleet.cost` and `vector_search.report`,
in the one pair list their statements bind: in another org, one no platform grant admits
the caller to; in its own, one its claim does not cover. An org whose repository registry
cannot be read answers 503. An org admin's `knowledge.vector_search_report` leaves out such
a repository and a labelled namespace, and answers 503 when either state cannot be
read."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.code.domain.index.repos as repos
import server.identity.app.namespace_classification as nc
from server.auth import aliases, authz, namespace_labels, scim, tenancy
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import mint_token, verify_token
from server.code.app.index import repo_registry
from server.core import grant_cache
from server.core.ch_params import fits
from server.core.errors import (
    BackendUnavailableError,
    register_exception_handler,
)
from server.insights.app import admin_routes
from server.insights.store import admin as admin_repo
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# `vault` is restricted in `acme` and standard in `globex`; `crypt` is restricted in
# `globex`. Oldest event first: the two newest are the restricted namespaces'.
_PLACES = (
    ("acme", "triage"),
    ("globex", "web"),
    ("globex", "vault"),
    ("globex", "crypt"),
    ("acme", "vault"),
)
_RESTRICTED = {"acme": frozenset({"vault"}), "globex": frozenset({"crypt"})}
_HIDDEN = {("acme", "vault"), ("globex", "crypt")}
_READABLE = sorted(set(_PLACES) - _HIDDEN)
_TABLES = ("agent_events", "agent_events_private", "audit_log", "events", "code_search_outcome")
_HOUR = {"since_seconds": 3600}
# The classification readers, which the `state` fixture stands in for.
_READERS = {"restricted_set": nc.restricted_set, "restricted_sets": nc.restricted_sets}


def _inserts() -> list[str]:
    """One request event, one audit row, one budget violation and one outcome row in each
    place, each named after its place."""
    violation = json.dumps({"operation": "memory.get"})
    out = []
    for age, (org, ns) in enumerate(reversed(_PLACES), start=1):
        name = f"{org}-{ns}"
        out += [
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind,"
            " consumer, upstream_cost_usd, request_id)"
            f" VALUES (now64(3) - INTERVAL {age} MINUTE, '{org}', '{ns}', '{name}-agent',"
            f" 'memory.get', 'request', '{name}-bot', 1.25, 'req-{name}')",
            "INSERT INTO loom.audit_log (ts, org, namespace, event_type)"
            f" VALUES (now64(3), '{org}', '{ns}', 'memory.deleted')",
            "INSERT INTO loom.events (kind, org, namespace, payload)"
            f" VALUES ('budget_violation', '{org}', '{ns}', '{violation}')",
            "INSERT INTO loom.code_search_outcome (ts, org, namespace, source, action)"
            f" VALUES (now(), '{org}', '{ns}', '{name}-hook', 'opened_file')",
        ]
    return out


class _Recording:
    """A client that keeps the parameters of each statement it is sent, then runs it."""

    def __init__(self, ch: KeptCH) -> None:
        self.ch = ch
        self.sent: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        self.sent.append(dict(params or {}))
        return await self.ch.query_all(sql, params, **kw)


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Auth on, the rows of `_PLACES` behind the admin store, and the restricted gate's
    inputs: `restricted` by org, `unread` the orgs whose restricted set cannot be read,
    `asked` the orgs it was read for, `grants` by (org, namespace, subject),
    `grants_unread` to fail the grant read, `repositories` the configured code entries,
    `registered` the registry's repositories by org, `registry_unread` the orgs whose
    registry cannot be read, `registry_asked` the orgs it was read for, `held` what the cell
    check raises for an org, and `sent` the parameters of each statement the admin store
    sent."""
    client = _Recording(KeptCH(tmp_path, *(ddl(t) for t in _TABLES), *_inserts()))
    state: dict[str, Any] = {
        "restricted": dict(_RESTRICTED),
        "unread": set(),
        "asked": [],
        "grants": {},
        "grants_unread": False,
        "repositories": [],
        "registered": {},
        "registry_unread": set(),
        "registry_asked": [],
        "held": {},
        "sent": client.sent,
    }

    async def restricted_set(org: str) -> frozenset[str]:
        state["asked"].append(org)
        if org in state["unread"]:
            raise ClassificationUnavailable("the directory cannot be read")
        return state["restricted"].get(org, frozenset())

    async def restricted_sets(orgs: list[str]) -> dict[str, frozenset[str]]:
        return {org: await restricted_set(org) for org in orgs}

    async def read_grant(org: str, namespace: str, spellings: list[str]) -> Role | None:
        if state["grants_unread"]:
            raise RuntimeError("the grant read failed")
        return state["grants"].get((org, namespace, spellings[0]))

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    async def admits(auth: Any, *, org: str | None = None) -> bool:
        return False

    async def ensure_held(org: str | None, auth: Any) -> None:
        if org in state["held"]:
            raise state["held"][org]

    def entry(org: str, namespace: str) -> Any:
        found = (c for c in state["repositories"] if (c.org, c.namespace) == (org, namespace))
        return next(found, None)

    async def registered_namespaces(org: str, **_: Any) -> frozenset[str]:
        state["registry_asked"].append(org)
        if org in state["registry_unread"]:
            raise RuntimeError("the registry cannot be read")
        return frozenset(state["registered"].get(org, ()))

    async def registered(org: str, namespace: str, **_: Any) -> bool:
        return namespace in await registered_namespaces(org)

    monkeypatch.setattr(admin_repo, "_default_client", lambda: client)
    monkeypatch.setattr(nc, "restricted_set", restricted_set)
    monkeypatch.setattr(nc, "restricted_sets", restricted_sets)
    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(nc, "_read_began", {})
    monkeypatch.setattr(repos, "config_entries", lambda: list(state["repositories"]))
    monkeypatch.setattr(repos, "config_entry", entry)
    monkeypatch.setattr(repo_registry, "registered_namespaces", registered_namespaces)
    monkeypatch.setattr(repo_registry, "registered", registered)
    monkeypatch.setattr(authz, "read_grant_role", read_grant)
    monkeypatch.setattr(aliases, "subject_aliases", spellings)
    monkeypatch.setattr(scim, "refuses_auth", admits)
    monkeypatch.setattr(tenancy, "ensure_held", ensure_held)
    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    return state


def _token(*namespaces: str) -> str:
    """A platform admin of `acme` named `ops`, on a `*` claim unless it names namespaces,
    with the member role a sign-in carries beside the platform role."""
    return mint_token(
        subject="ops",
        org="acme",
        namespaces=list(namespaces or ("*",)),
        roles=["writer", "platform_admin"],
    )


def _post(route: str, body: dict[str, Any], token: str | None = "") -> Any:
    """The route's answer for the `*` platform admin, for `token`, or (None) with no
    bearer."""
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    headers = {} if token is None else {"Authorization": f"Bearer {token or _token()}"}
    return TestClient(app).post(f"/v1/admin/{route}", json=body, headers=headers)


def _rows(route: str, body: dict[str, Any], token: str | None = "") -> list[dict[str, Any]]:
    answer = _post(route, body, token)
    assert answer.status_code == 200, answer.text
    return list(answer.json()["rows"])


def _tail(body: dict[str, Any], token: str | None = "") -> list[tuple[str, str]]:
    """(org, namespace) of each row `events.tail` lists, newest first."""
    rows = _rows("events.tail", {**_HOUR, **body}, token)
    for r in rows:  # a listed row names its own place and nothing of another
        assert r["request_id"] == f"req-{r['org']}-{r['namespace']}"
    return [(r["org"], r["namespace"]) for r in rows]


# ---- the refused caller ----------------------------------------------------------


def test_events_tail_leaves_out_the_restricted_namespaces_the_gate_refuses(state) -> None:
    assert sorted(_tail({})) == _READABLE


def test_events_tail_naming_a_refused_namespace_answers_as_for_one_with_no_events(state) -> None:
    assert _tail({"org": "acme", "namespace": "vault"}) == _tail({"namespace": "nosuch"}) == []
    # The pair is matched: the standard namespace of that name in another org is listed.
    assert _tail({"namespace": "vault"}) == [("globex", "vault")]


def test_events_tail_fills_its_limit_with_rows_the_caller_may_read(state) -> None:
    """The two newest events are the restricted namespaces': a page of two holds the two
    newest of the others."""
    assert _tail({"limit": 2}) == [("globex", "vault"), ("globex", "web")]


def test_budget_violations_count_only_the_namespaces_the_caller_may_read(state) -> None:
    answer = _post("budget.violations", _HOUR)
    assert answer.status_code == 200, answer.text
    out = answer.json()
    assert {r["namespace"]: r["violations"] for r in out["rows"]} == {
        "triage": 1,
        "web": 1,
        "vault": 1,  # globex's alone
    }
    assert out["total_violations"] == 3


@pytest.mark.parametrize("group_by", ["namespace", "agent"])
def test_fleet_cost_by_namespace_or_agent_leaves_out_the_refused_namespaces(
    state, group_by: str
) -> None:
    rows = _rows("fleet.cost", {**_HOUR, "group_by": group_by})
    keyed = {r["key"]: (r["total_cost_usd"], r["total_calls"]) for r in rows}
    names = (
        {ns for _, ns in _READABLE}
        if group_by == "namespace"
        else {f"{org}-{ns}-agent" for org, ns in _READABLE}
    )
    # `vault` sums globex's event alone.
    assert keyed == {name: (1.25, 1) for name in names}


def test_fleet_cost_by_org_leaves_out_the_refused_namespaces(state) -> None:
    """Fails when an org's row counts the calls of a restricted namespace the caller may not
    read: its cost would be the difference between that row and the org's namespace rows."""
    rows = _rows("fleet.cost", {**_HOUR, "group_by": "org"})
    assert {r["key"]: (r["total_cost_usd"], r["total_calls"]) for r in rows} == {
        "acme": (1.25, 1),
        "globex": (2.5, 2),
    }
    assert set(state["asked"]) == {"acme", "globex"}


def test_consumers_leave_out_the_refused_namespaces_rows_outcomes_and_tagging(state) -> None:
    answer = _post("consumers", {"windows_seconds": [3600]})
    assert answer.status_code == 200, answer.text
    (window,) = answer.json()["windows"]
    readable = [f"{org}-{ns}" for org, ns in _READABLE]
    calls = {r["consumer"]: (r["calls"], r.get("outcome_rows") or 0) for r in window["rows"]}
    assert calls == {
        **{f"{name}-bot": (1, 0) for name in readable},
        **{f"{name}-hook": (0, 1) for name in readable},
    }
    assert sorted((t["org"], t["agent"]) for t in window["tagging"]) == sorted(
        (org, f"{org}-{ns}-agent") for org, ns in _READABLE
    )


def test_audit_summary_counts_none_of_a_refused_namespace_named_or_not(state) -> None:
    """Fails when a call that names no namespace counts the rows of a restricted namespace
    the gate refuses the caller."""

    def counts(body: dict[str, Any]) -> dict[str, int]:
        return {r["event_type"]: r["count"] for r in _rows("audit.summary", {**_HOUR, **body})}

    assert counts({"org": "acme", "namespace": "vault"}) == counts({"namespace": "nosuch"}) == {}
    # Naming no org, the name counts the org in which the gate does not refuse it.
    assert counts({"namespace": "vault"}) == {"memory.deleted": 1}
    assert counts({"namespace": "triage"}) == {"memory.deleted": 1}
    # Naming no namespace, the rows of the refused ones count for nothing, in either org.
    state["asked"].clear()
    assert counts({}) == {"memory.deleted": len(_READABLE)}
    assert counts({"org": "globex"}) == {"memory.deleted": 2}
    assert sorted(set(state["asked"])) == ["acme", "globex"]
    # A caller the gate admits to `vault` counts its rows.
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    admitted = _rows("audit.summary", _HOUR, _token("ops", "vault"))
    assert {r["event_type"]: r["count"] for r in admitted} == {"memory.deleted": len(_READABLE) + 1}


# ---- the caller the gate admits ----------------------------------------------------


def test_a_caller_the_gate_admits_reads_the_namespaces_rows(state) -> None:
    """A token that names the namespace, whose role reaches viewer and whose own subject
    holds a live direct grant, is admitted; the same grant under a `*` claim is not."""
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    assert sorted(_tail({}, _token("ops", "vault"))) == sorted([*_READABLE, ("acme", "vault")])
    assert _tail({"org": "acme", "namespace": "vault"}, _token("ops", "vault")) == [
        ("acme", "vault")
    ]
    assert sorted(_tail({})) == _READABLE


def test_a_token_that_names_the_namespace_reads_none_of_it_without_a_grant(state) -> None:
    """Naming the namespace is one of the gate's two factors: with no direct grant stored
    for the token's subject, the caller reads what the `*` claim reads."""
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


def test_with_restricted_reads_switched_off_the_admitted_caller_lists_none_of_it(
    state, monkeypatch: pytest.MonkeyPatch
) -> None:
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    monkeypatch.setattr(settings, "restricted_serve", False)
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


def test_a_grant_that_cannot_be_read_hides_its_namespace(state) -> None:
    state["grants"][("acme", "vault", "ops")] = Role.VIEWER
    state["grants_unread"] = True
    assert sorted(_tail({}, _token("ops", "vault"))) == _READABLE


# ---- what cannot be told -----------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("events.tail", _HOUR),
        ("budget.violations", _HOUR),
        ("consumers", {"windows_seconds": [3600]}),
        ("fleet.cost", {**_HOUR, "group_by": "namespace"}),
        ("fleet.cost", {**_HOUR, "group_by": "org"}),
        ("audit.summary", {**_HOUR, "namespace": "vault"}),
        ("audit.summary", _HOUR),
    ],
)
def test_a_restricted_set_unread_in_one_org_answers_503(
    state, route: str, body: dict[str, Any]
) -> None:
    state["unread"].add("globex")
    answer = _post(route, body)
    assert answer.status_code == 503, answer.text
    assert not {"rows", "windows"} & set(answer.json())


async def test_a_platform_admin_reads_no_restricted_repository_without_a_grant(state) -> None:
    """Fails when a platform admin reads a registered restricted repository it holds no
    grant on, or when the diagnostic asks the cell about the repository's org."""
    state["restricted"] = {"acme": frozenset({"vault"})}
    state["repositories"] = [
        SimpleNamespace(org="globex", namespace="crypt", classification="restricted")
    ]
    state["held"]["globex"] = BackendUnavailableError("the cell cannot tell")
    caller = verify_token(_token())
    assert await admin_routes.hidden_namespaces(caller, ["acme", "globex"]) == sorted(_HIDDEN)


async def test_workers_status_lists_no_restricted_repository_the_helper_names(
    state, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the repositories of `workers.status` list a registered restricted
    repository the platform admin holds no grant on: the configured entry's namespace is
    the trunk's code namespace."""
    from server.knowledge.app import anchor_pass

    state["restricted"] = {}
    state["repositories"] = [
        SimpleNamespace(org="globex", namespace="code-globex-vault", classification="restricted")
    ]
    trunks = [
        ("acme", "code-acme-app"),
        ("globex", "code-globex-vault"),
        ("globex", "code-globex-web"),
    ]

    async def rows(readable: Any) -> list[dict[str, str]]:
        kept = set(await readable(trunks))
        return [{"org": org, "code_namespace": cns} for org, cns in trunks if (org, cns) in kept]

    monkeypatch.setattr(anchor_pass, "repository_rows", rows)
    merged: dict[str, dict[str, Any]] = {"code_doc_anchors": {}}
    await admin_routes._add_anchor_repositories(merged, verify_token(_token()))
    assert merged["code_doc_anchors"]["repositories"] == [
        {"org": "acme", "code_namespace": "code-acme-app"},
        {"org": "globex", "code_namespace": "code-globex-web"},
    ]


async def test_the_helper_asks_nothing_with_no_caller_or_no_org(state) -> None:
    assert await admin_routes.hidden_namespaces(None, ["acme", "globex"]) == []
    assert await admin_routes.hidden_namespaces(verify_token(_token()), []) == []
    assert await admin_routes.hidden_namespaces(verify_token(_token()), None) == []
    assert state["asked"] == []


# ---- the statements ----------------------------------------------------------------


def test_every_statement_that_binds_orgs_binds_the_hidden_pairs(state) -> None:
    """The pair list rides beside the orgs on each statement, the empty list included."""
    for route, body in (
        ("events.tail", _HOUR),
        ("budget.violations", _HOUR),
        ("consumers", {"windows_seconds": [3600]}),
        ("fleet.cost", {**_HOUR, "group_by": "agent"}),
        ("fleet.cost", {**_HOUR, "group_by": "org"}),
    ):
        state["sent"].clear()
        assert _post(route, body).status_code == 200
        scoped = [p for p in state["sent"] if "orgs" in p]
        assert scoped, route
        for params in scoped:
            assert params["orgs"] == ["acme", "globex"]
            assert sorted(map(tuple, params["ns_hidden"])) == sorted(_HIDDEN)


async def test_more_hidden_pairs_than_one_parameter_carries_are_bound_in_parameters_that_fit(
    tmp_path: Path,
) -> None:
    """1,102 hidden pairs, a list longer than one parameter may be, on a client that
    refuses a longer parameter: `events_tail`, which builds its own terms, and
    `budget_violations`, which takes the shared filter, read both orgs and leave out the
    first hidden pair and the last. Fails when the pair list is bound whole, and when a
    statement reads part of it."""
    orgs = ["acme", "globex"]
    hidden = [
        ("acme", "vault"),
        *(("acme", f"m{i:063d}") for i in range(1100)),
        ("globex", "crypt"),
    ]
    assert not fits(hidden)
    ch = FieldBoundCH(tmp_path, *(ddl(t) for t in _TABLES), *_inserts())

    tail = await admin_repo.events_tail(3600, 10, orgs=orgs, hidden=hidden, ch=ch)
    assert sorted((r["org"], r["namespace"]) for r in tail) == _READABLE
    violations = await admin_repo.budget_violations(3600, 10, orgs=orgs, hidden=hidden, ch=ch)
    assert sorted(r["namespace"] for r in violations) == ["triage", "vault", "web"]
    assert {r["namespace"]: r["violations"] for r in violations}["vault"] == 1  # globex's
    assert ch.statements == 2


# ---- the restricted rows of several orgs ---------------------------------------------


class _Directory:
    """A directory client that keeps the parameters of each statement it is sent and
    answers the restricted or closed rows of the orgs they name; `down` fails the read."""

    def __init__(self) -> None:
        self.rows: dict[str, list[tuple[str, bool, bool]]] = {}
        self.sent: list[dict[str, Any]] = []
        self.down = False

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sent.append(dict(params))
        if self.down:
            raise RuntimeError("the directory is down")
        return [
            {"org": org, "namespace": ns, "restricted": restricted, "closed": closed}
            for org in _orgs_of(params)
            for ns, restricted, closed in self.rows.get(org, ())
        ]


def _orgs_of(params: dict[str, Any]) -> list[str]:
    """The orgs a directory statement binds, in one parameter or in several."""
    return [org for part in params.values() for org in ([part] if isinstance(part, str) else part)]


@pytest.fixture
def directory(state, monkeypatch: pytest.MonkeyPatch) -> _Directory:
    """The classification readers themselves behind `state`, with no snapshot, on a
    directory client that records."""
    client = _Directory()
    for name, reader in _READERS.items():
        monkeypatch.setattr(nc, name, reader)
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    return client


async def test_a_diagnostic_reads_the_restricted_rows_of_its_orgs_in_one_statement(
    directory: _Directory,
) -> None:
    """One statement names every org that has no snapshot, however many they are. A second
    diagnostic inside the snapshot's lifetime sends none, and neither does the gate's read
    of an org, one the statement answered no row for included. A diagnostic over those
    orgs and one more names that one alone, and answers the pairs of them all."""
    caller = verify_token(_token())
    for count in (1, 10, 100):
        nc.reset()
        orgs = [f"org{i:03d}" for i in range(count)]
        # Every other org holds a restricted namespace and a closed one; the rest none.
        directory.rows = {org: [("vault", True, False), ("club", False, True)] for org in orgs[::2]}
        directory.sent.clear()
        hidden = await admin_routes.hidden_namespaces(caller, orgs)
        assert len(directory.sent) == 1
        assert _orgs_of(directory.sent[0]) == orgs
        assert hidden == [(org, "vault") for org in orgs[::2]]
        assert await admin_routes.hidden_namespaces(caller, orgs) == hidden
        for org in orgs:
            held = {"vault"} if org in directory.rows else set()
            assert await nc.restricted_set(org) == held
            assert nc.may_be_closed(org, "club") is (org in directory.rows)
        assert len(directory.sent) == 1
        # An org with no snapshot beside the fresh ones; it sorts before them.
        directory.rows["added"] = [("vault", True, False)]
        assert await admin_routes.hidden_namespaces(caller, [*orgs, "added"]) == [
            ("added", "vault"),
            *hidden,
        ]
        assert len(directory.sent) == 2 and _orgs_of(directory.sent[-1]) == ["added"]


async def test_a_failed_read_serves_the_last_snapshots_or_answers_503_after_one_statement(
    directory: _Directory,
) -> None:
    """With the directory down, a diagnostic reads its orgs in one statement and answers
    from their lapsed snapshots, read within the stale bound; an org that has none answers
    503 after that one statement, with no check started. The failed read keeps no snapshot
    for that org: once the directory reads again, one statement names it with the lapsed
    ones."""
    caller = verify_token(_token())
    orgs = [f"org{i:02d}" for i in range(10)]
    directory.rows = {org: [("vault", True, False)] for org in orgs}
    await nc.restricted_sets(orgs)
    for org in orgs:
        nc._cache[org] = (0.0, nc._cache[org][1])  # lapsed
    directory.sent.clear()
    directory.down = True
    assert await admin_routes.hidden_namespaces(caller, orgs) == [(org, "vault") for org in orgs]
    # The diagnostic's statement names every org; each later one is the gate's own read of
    # the org it is asked about, which a lapsed snapshot sends.
    assert _orgs_of(directory.sent[0]) == orgs
    assert all(set(params) == {"org"} for params in directory.sent[1:])

    directory.sent.clear()
    with pytest.raises(BackendUnavailableError):
        await admin_routes.hidden_namespaces(caller, [*orgs, "unseen"])
    assert len(directory.sent) == 1
    assert "unseen" not in nc._cache and "unseen" not in nc._closed

    directory.sent.clear()
    directory.down = False
    directory.rows = {"unseen": [("vault", True, False)]}
    every = [*orgs, "unseen"]
    assert await admin_routes.hidden_namespaces(caller, every) == [("unseen", "vault")]
    assert [_orgs_of(params) for params in directory.sent] == [every]


_NAMESPACE_ROWS = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, join_policy,"
    " updated_at) VALUES"
    " ('acme', 'vault', '', 'restricted', 'inherit', '2026-01-01 00:00:00'),"
    " ('acme', 'club', '', 'standard', 'closed', '2026-01-01 00:00:00'),"
    " ('acme', 'reopened', '', 'restricted', 'closed', '2026-01-01 00:00:00'),"
    " ('globex', 'crypt', '', 'restricted', 'closed', '2026-01-01 00:00:00'),"
    " ('globex', 'vault', '', 'standard', 'inherit', '2026-01-01 00:00:00'),"
    " ('initech', 'web', '', 'standard', 'inherit', '2026-01-01 00:00:00')",
    # A newer version of the row: neither restricted nor closed any more.
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, join_policy,"
    " updated_at) VALUES ('acme', 'reopened', '', 'standard', 'inherit', '2026-01-02 00:00:00')",
)


async def test_the_rows_of_several_orgs_fold_as_each_org_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On the directory table: the statement that reads several orgs answers each org the
    restricted and the closed names its own statement answers, from the newest version of
    each row, and an org with no such row an empty set."""
    ch = KeptCH(tmp_path, ddl("namespaces"), *_NAMESPACE_ROWS)
    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    orgs = ["acme", "globex", "initech"]
    names = ("vault", "club", "reopened", "crypt", "web")

    def closed() -> set[tuple[str, str]]:
        return {(org, ns) for org in orgs for ns in names if nc.may_be_closed(org, ns)}

    together = await nc.restricted_sets(orgs)
    closed_together = closed()
    nc.reset()
    alone = {org: await nc.restricted_set(org) for org in orgs}
    assert together == alone
    assert together == {"acme": {"vault"}, "globex": {"crypt"}, "initech": set()}
    assert closed_together == closed() == {("acme", "club"), ("globex", "crypt")}


async def test_an_org_list_longer_than_one_parameter_is_bound_in_parameters_that_fit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An org list longer than one parameter may be, on a client that refuses a longer
    parameter: `events_tail`, which builds its own terms, and `budget_violations`, which
    takes the shared filter, read the rows of the first org and of the last, and so does
    the read of the restricted rows. Fails when the list is bound whole, and when a
    statement reads part of it."""
    orgs = ["acme", *(f"o{i:015d}" for i in range(3300)), "globex"]
    assert not fits(orgs)
    ch = FieldBoundCH(
        tmp_path, *(ddl(t) for t in _TABLES), ddl("namespaces"), *_inserts(), *_NAMESPACE_ROWS
    )

    tail = await admin_repo.events_tail(3600, 10, orgs=orgs, ch=ch)
    assert sorted((r["org"], r["namespace"]) for r in tail) == sorted(_PLACES)
    violations = await admin_repo.budget_violations(3600, 10, orgs=orgs, ch=ch)
    assert {r["namespace"]: r["violations"] for r in violations} == {
        "triage": 1,
        "web": 1,
        "vault": 2,  # acme's and globex's
        "crypt": 1,
    }

    monkeypatch.setattr(nc, "_cache", {})
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    wide = ["acme", *(f"{i:04d}".ljust(64, "o") for i in range(2000)), "globex"]
    assert not fits(wide)
    sets = await nc.restricted_sets(wide)
    assert {org: names for org, names in sets.items() if names} == {
        "acme": {"vault"},
        "globex": {"crypt"},
    }
    assert sorted(sets) == sorted(wide)
    assert ch.statements == 3


def test_with_auth_off_nothing_is_left_out(state, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    # A call that names no org binds neither list.
    assert sorted(_tail({}, None)) == sorted(_PLACES)
    assert not any({"orgs", "ns_hidden"} & set(p) for p in state["sent"])
    # A call that names an org binds it, and an empty pair list beside it.
    state["sent"].clear()
    assert sorted(_tail({"org": "acme"}, None)) == [("acme", "triage"), ("acme", "vault")]
    assert [(p["orgs"], p["ns_hidden"]) for p in state["sent"]] == [(["acme"], [])]
    assert state["asked"] == []


# ---- a namespace a default label hides ----------------------------------------------

# acme's `triage` carries a default label naming acme's `vault`, which the `*` platform
# admin may not read; globex's `web` one naming globex's `vault`, which a platform admin of
# another org reads only through a platform grant there.
_LABELS = {"acme": {"triage": ["vault"]}, "globex": {"web": ["vault"]}}
_LABEL_HIDDEN = {("acme", "triage"), ("globex", "web")}
_LABEL_READABLE = sorted(set(_READABLE) - _LABEL_HIDDEN)
# A scope the vector search report lists, but its org and namespace.
_REPORTED: dict[str, Any] = {
    "vector_class": "memory",
    "scope": "shared",
    "scope_kind": "memory",
    "configured": "codes_first",
    "serving": "codes_first",
    "threshold_state": "report",
    "not_helping": False,
    "share": 0.92,
    "binding": "vector_rows",
    "scan_cpu_share": 0.31,
    "scope_vectors": 1000,
    "projected_p95_ms": 230.0,
    "cpu_ms_per_search": 460.0,
    "rate_source": "ledger",
    "evaluated_at": "2026-01-01T00:00:00Z",
}


@pytest.fixture
def labelled(state, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`state` with the default labels of `_LABELS`, and a vector search report with a
    scope in each place; `labels_unread` the orgs whose label state cannot be read."""
    from server.knowledge.api.models_vector_search import VectorSearchReportEntry
    from server.knowledge.app import vector_search_report as report

    state["labels_unread"] = set()

    async def load(org: str) -> namespace_labels._OrgState:
        if org in state["labels_unread"]:
            raise namespace_labels.LabelStateUnavailable()
        rows = [{"namespace": ns, "default_label": label} for ns, label in _LABELS[org].items()]
        return namespace_labels._state_of(rows)

    async def rows(org: str | None, cls: str | None, **_: Any) -> list[VectorSearchReportEntry]:
        return [
            VectorSearchReportEntry.model_validate({**_REPORTED, "org": o, "namespace": ns})
            for o, ns in _PLACES
        ]

    async def summary() -> dict[str, Any]:
        return {"last_pass_at": None, "report_share": 0.8}

    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(report, "rows", rows)
    monkeypatch.setattr(report, "watch_summary", summary)
    grant_cache.clear()
    return state


def _reported(token: str | None = "") -> list[tuple[str, str]]:
    answer = _post("vector_search.report", {}, token)
    assert answer.status_code == 200, answer.text
    return sorted((e["org"], e["namespace"]) for e in answer.json()["entries"])


async def test_the_helper_names_the_labelled_namespaces_beside_the_restricted_ones(
    labelled,
) -> None:
    caller = verify_token(_token())
    hidden = await admin_routes.hidden_namespaces(caller, ["acme", "globex"])
    assert hidden == sorted(_HIDDEN | _LABEL_HIDDEN)


def test_every_diagnostic_leaves_out_the_namespaces_whose_label_the_caller_does_not_hold(
    labelled,
) -> None:
    """Fails when a diagnostic lists, counts or sums the rows of a namespace whose default
    label names one the caller may not read."""
    assert _tail({}) == _LABEL_READABLE == [("globex", "vault")]
    assert _tail({"org": "acme", "namespace": "triage"}) == []
    answer = _post("budget.violations", _HOUR)
    assert answer.status_code == 200, answer.text
    assert [(r["namespace"], r["violations"]) for r in answer.json()["rows"]] == [("vault", 1)]
    assert answer.json()["total_violations"] == 1
    for group_by, key in (
        ("org", "globex"),
        ("namespace", "vault"),
        ("agent", "globex-vault-agent"),
    ):
        rows = _rows("fleet.cost", {**_HOUR, "group_by": group_by})
        assert [(r["key"], r["total_cost_usd"], r["total_calls"]) for r in rows] == [
            (key, 1.25, 1)
        ], group_by
    answer = _post("consumers", {"windows_seconds": [3600]})
    assert answer.status_code == 200, answer.text
    (window,) = answer.json()["windows"]
    assert sorted(r["consumer"] for r in window["rows"]) == [
        "globex-vault-bot",
        "globex-vault-hook",
    ]
    assert [(t["org"], t["agent"]) for t in window["tagging"]] == [("globex", "globex-vault-agent")]
    assert _reported() == _LABEL_READABLE


def test_audit_summary_counts_none_of_a_labelled_namespace_named_or_not(labelled) -> None:
    """Fails when `audit.summary` counts an org's rows of a namespace whose default label
    there names a namespace the caller may not read, whether it names the namespace or
    not."""

    def counts(body: dict[str, Any]) -> dict[str, int]:
        return {r["event_type"]: r["count"] for r in _rows("audit.summary", {**_HOUR, **body})}

    assert counts({"org": "acme", "namespace": "triage"}) == {}
    assert counts({"namespace": "triage"}) == counts({"namespace": "web"}) == {}
    assert counts({"namespace": "vault"}) == {"memory.deleted": 1}
    assert counts({}) == {"memory.deleted": len(_LABEL_READABLE)}


def test_a_caller_who_reads_every_namespace_of_the_label_reads_the_labelled_namespace(
    labelled,
) -> None:
    """The token that the restricted gate admits to acme's `vault` holds `triage`'s label;
    globex's `web` stays out, since no platform grant there admits the caller to `vault`."""
    labelled["grants"][("acme", "vault", "ops")] = Role.VIEWER
    token = _token("ops", "vault")
    admitted = [("acme", "triage"), ("acme", "vault"), ("globex", "vault")]
    assert sorted(_tail({}, token)) == admitted
    assert _reported(token) == admitted


def test_a_platform_grant_on_the_label_namespace_admits_the_labelled_namespace_of_another_org(
    labelled, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        held = org == "globex" and subject == "platform:ops"
        return grant_cache.GrantMap(ranks={"vault": 1} if held else {})

    monkeypatch.setattr(grant_cache, "_read", read)
    grant_cache.clear()
    assert sorted(_tail({})) == [("globex", "vault"), ("globex", "web")]
    assert _reported() == [("globex", "vault"), ("globex", "web")]


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("events.tail", _HOUR),
        ("budget.violations", _HOUR),
        ("consumers", {"windows_seconds": [3600]}),
        ("fleet.cost", {**_HOUR, "group_by": "namespace"}),
        ("fleet.cost", {**_HOUR, "group_by": "agent"}),
        ("fleet.cost", {**_HOUR, "group_by": "org"}),
        ("vector_search.report", {}),
        ("audit.summary", {**_HOUR, "namespace": "vault"}),
        ("audit.summary", _HOUR),
    ],
)
def test_a_label_state_unread_in_one_org_answers_503(
    labelled, route: str, body: dict[str, Any]
) -> None:
    """Fails when a diagnostic answers as if no namespace of an org carried a default label
    while that org's label state cannot be read."""
    labelled["labels_unread"].add("globex")
    answer = _post(route, body)
    assert answer.status_code == 503, answer.text
    assert not {"rows", "windows", "entries"} & set(answer.json())


# ---- a repository the caller's reach does not cover ---------------------------------

# globex's `web` is a registered repository: the `*` platform admin of acme reads a
# repository of another org only through a platform grant there, and holds none.
_REPOSITORY = ("globex", "web")
_IN_REACH = sorted(set(_READABLE) - {_REPOSITORY})
# Each feed, in every grouping.
_FEEDS = [
    ("events.tail", _HOUR),
    ("budget.violations", _HOUR),
    ("consumers", {"windows_seconds": [3600]}),
    ("fleet.cost", {**_HOUR, "group_by": "namespace"}),
    ("fleet.cost", {**_HOUR, "group_by": "agent"}),
    ("fleet.cost", {**_HOUR, "group_by": "org"}),
]


@pytest.fixture
def repository(state, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`state` with globex's `web` registered as a repository, and the platform grants of
    `platform_grants` by (org, namespace), none to start with."""
    state["registered"] = {"globex": {"web"}}
    state["platform_grants"] = set()

    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        held = {ns for o, ns in state["platform_grants"] if o == org}
        return grant_cache.GrantMap(
            ranks=dict.fromkeys(held, 1) if subject == "platform:ops" else {}
        )

    monkeypatch.setattr(grant_cache, "_read", read)
    grant_cache.clear()
    return state


def test_every_feed_leaves_out_a_repository_the_callers_reach_does_not_cover(repository) -> None:
    """Fails when a feed lists, counts or sums the rows of a repository of another org that
    no platform grant there admits the caller to: its requests, violations, spend, outcome
    feedback and tagging."""
    assert sorted(_tail({})) == _IN_REACH
    assert _tail({"org": "globex", "namespace": "web"}) == []
    answer = _post("budget.violations", _HOUR)
    assert answer.status_code == 200, answer.text
    assert {r["namespace"]: r["violations"] for r in answer.json()["rows"]} == {
        "triage": 1,
        "vault": 1,
    }
    assert answer.json()["total_violations"] == 2
    for group_by, keys in (
        ("org", {"acme", "globex"}),
        ("namespace", {"triage", "vault"}),
        ("agent", {"acme-triage-agent", "globex-vault-agent"}),
    ):
        rows = _rows("fleet.cost", {**_HOUR, "group_by": group_by})
        assert {r["key"]: (r["total_cost_usd"], r["total_calls"]) for r in rows} == {
            key: (1.25, 1) for key in keys
        }, group_by
    answer = _post("consumers", {"windows_seconds": [3600]})
    assert answer.status_code == 200, answer.text
    (window,) = answer.json()["windows"]
    names = [f"{org}-{ns}" for org, ns in _IN_REACH]
    assert sorted(r["consumer"] for r in window["rows"]) == sorted(
        [*(f"{name}-bot" for name in names), *(f"{name}-hook" for name in names)]
    )
    assert sorted((t["org"], t["agent"]) for t in window["tagging"]) == sorted(
        (org, f"{org}-{ns}-agent") for org, ns in _IN_REACH
    )
    # Only the other org's registry is read: a `*` claim covers every repository of the
    # token's own org it does not name.
    assert set(repository["registry_asked"]) == {"globex"}


def test_the_platform_report_leaves_out_the_repository(
    repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `/v1/admin/vector_search.report` lists the scopes of a repository of
    another org that no platform grant there admits the caller to."""
    from server.knowledge.api.models_vector_search import VectorSearchReportEntry
    from server.knowledge.app import vector_search_report as report

    async def rows(org: str | None, cls: str | None, **_: Any) -> list[VectorSearchReportEntry]:
        return [
            VectorSearchReportEntry.model_validate({**_REPORTED, "org": o, "namespace": ns})
            for o, ns in _PLACES
        ]

    async def summary() -> dict[str, Any]:
        return {"last_pass_at": None, "report_share": 0.8}

    monkeypatch.setattr(report, "rows", rows)
    monkeypatch.setattr(report, "watch_summary", summary)
    assert _reported() == _IN_REACH
    repository["registry_unread"].add("globex")
    assert _post("vector_search.report", {}).status_code == 503


def test_a_platform_grant_on_the_repository_admits_its_rows(repository) -> None:
    repository["platform_grants"].add(_REPOSITORY)
    assert sorted(_tail({})) == _READABLE
    rows = _rows("fleet.cost", {**_HOUR, "group_by": "org"})
    assert {r["key"]: r["total_calls"] for r in rows} == {"acme": 1, "globex": 2}


def test_a_repository_of_its_own_org_its_claim_does_not_cover_is_left_out(repository) -> None:
    """In its token's own org, a `*` claim reads every repository; a claim that names other
    namespaces reads none it does not name and holds no grant on."""
    repository["registered"] = {"acme": {"triage"}}
    assert sorted(_tail({})) == _READABLE
    assert sorted(_tail({}, _token("ops"))) == sorted(set(_READABLE) - {("acme", "triage")})


def test_every_statement_binds_the_repository_in_the_one_hidden_pair_list(repository) -> None:
    for route, body in _FEEDS:
        repository["sent"].clear()
        assert _post(route, body).status_code == 200
        scoped = [p for p in repository["sent"] if "orgs" in p]
        assert scoped, route
        for params in scoped:
            assert sorted(map(tuple, params["ns_hidden"])) == sorted({*_HIDDEN, _REPOSITORY})


@pytest.mark.parametrize(("route", "body"), _FEEDS)
def test_a_repository_registry_unread_in_one_org_answers_503(
    repository, route: str, body: dict[str, Any]
) -> None:
    """Fails when a feed answers as if an org held no repository while its registry cannot
    be read."""
    repository["registry_unread"].add("globex")
    answer = _post(route, body)
    assert answer.status_code == 503, answer.text
    assert not {"rows", "windows"} & set(answer.json())


def test_with_auth_off_no_registry_is_read(repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    assert sorted(_tail({}, None)) == sorted(_PLACES)
    assert repository["registry_asked"] == []


# ---- an org admin's report ------------------------------------------------------------

# acme's scopes in the report: `triage`, whose default label names `vault`; `vault`, which is
# restricted; `code-acme-app`, a registered repository; and `docs`.
_ORG_SCOPES = ("triage", "vault", "code-acme-app", "docs")


@pytest.fixture
def org_report(labelled, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`labelled` with acme's `_ORG_SCOPES` in the vector search report, `code-acme-app`
    registered as a repository, and no grant stored for anyone."""
    from server.knowledge.api.models_vector_search import VectorSearchReportEntry
    from server.knowledge.app import vector_search_report as report

    async def rows(org: str | None, cls: str | None, **_: Any) -> list[VectorSearchReportEntry]:
        assert org == "acme"
        return [
            VectorSearchReportEntry.model_validate({**_REPORTED, "org": org, "namespace": ns})
            for ns in _ORG_SCOPES
        ]

    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={})

    monkeypatch.setattr(report, "rows", rows)
    monkeypatch.setattr(grant_cache, "_read", read)
    grant_cache.clear()
    labelled["registered"] = {"acme": {"code-acme-app"}}
    return labelled


def _org_admin(*namespaces: str) -> Any:
    """An org admin of acme named `ada`, on a claim that names `namespaces`, as a sign-in's
    does."""
    token = mint_token(subject="ada", org="acme", namespaces=list(namespaces), roles=["org_admin"])
    return verify_token(token)


async def _org_reported(caller: Any) -> list[str]:
    """The namespaces of acme's report, by the op, for `caller`."""
    from server.auth.context import set_current_auth
    from server.knowledge.api.models_vector_search import VectorSearchReportInput
    from server.knowledge.app import vector_search_report as report

    set_current_auth(caller)
    answer = await report.handle_vector_search_report(VectorSearchReportInput(org="acme"))
    return sorted(e.namespace for e in answer.entries)


async def test_the_org_admins_report_leaves_out_a_labelled_namespace_and_an_unread_repository(
    org_report,
) -> None:
    """Fails when the op lists the scopes of a namespace whose default label names one the
    org admin may not read, which the gate answers as missing, or of a repository its claim
    and grants do not admit, which an org admin's reach does not cover."""
    assert await _org_reported(_org_admin("docs")) == ["docs"]


async def test_an_org_admin_whose_claim_covers_the_repository_reads_its_scopes(
    org_report,
) -> None:
    """A `*` claim covers every repository of its org it does not name."""
    assert await _org_reported(_org_admin("*")) == ["code-acme-app", "docs"]


async def test_the_org_admins_report_answers_503_where_a_label_state_or_registry_is_unread(
    org_report,
) -> None:
    org_report["labels_unread"].add("acme")
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await _org_reported(_org_admin("docs"))
    org_report["labels_unread"].clear()
    org_report["registry_unread"].add("acme")
    with pytest.raises(BackendUnavailableError):
        await _org_reported(_org_admin("docs"))
