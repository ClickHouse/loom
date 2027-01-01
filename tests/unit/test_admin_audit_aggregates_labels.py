"""The admin aggregates over the audit log count only the rows their caller would be served,
on clickhouse-local against the real table.

`/v1/admin/audit.summary` counts an event type's rows, and `admin.users` and an evidence
pack's grants file (`admin_users.last_active_by_subject`) answer each account's last
activity, only from the audit rows whose labels the caller's label scope admits, as
`audit.list` serves them (`audit_label.served_labels`). A row that names a labelled row the
caller may not read, or the read of a per-item decision, is not counted, does not move a
first or last time and gives no evidence of a person; the reads of per-item decisions make
one label list. A label state that cannot be read, and rows that carry more label lists
than one read judges, withhold the aggregate: the summary answers 503 or 422,
`admin.users` answers no last activity or active count and says so in `degraded`, and the
pack marks each grant's last activity withheld."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import context
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import audit_label, label_scope
from server.core.errors import ScopeTooLargeError, register_exception_handler
from server.core.label_scope import LabelScope
from server.insights.app import admin_routes
from server.insights.app.admin_models import AuditSummaryInput
from server.insights.store import admin as admin_repo
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET, OTHER_SET = 7, 8


def _label(set_id: int) -> dict[str, Any]:
    return {
        "namespace": SHADOW,
        "input_namespaces": ["r1#0"],
        "label_set_id": set_id,
        "reach_removed": [],
    }


READ = {"k": "plan", audit_label.FIELD: [_label(READ_SET)]}
HIDDEN = {"k": "secret", audit_label.FIELD: [_label(OTHER_SET)]}
# The reads of per-item decisions, each entry naming its own item: `served_labels` serves
# them to no reader, and a statement that reads the distinct labels makes them one list.
PER_ITEM = {
    "memory_key": "decision:plan~0123456789abcdef",
    audit_label.FIELD: [audit_label.item_entry(TARGET, "acl-mirror", "a" * 64)],
}
PER_ITEM_OTHER = {
    "memory_key": "decision:plan~fedcba9876543210",
    audit_label.FIELD: [audit_label.item_entry(TARGET, "acl-mirror", "b" * 64)],
}
# Scopes of the target: one that reads the set `READ` carries, one that reads both sets.
READS_ONE = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET,)})
READS_BOTH = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET, OTHER_SET)})


def _row(
    ts: str, event: str, actor: str = "a", subject: dict[str, Any] | None = None, org: str = ORG
) -> str:
    body = json.dumps(subject or {"k": "plain"})
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
        f" VALUES ({ts}, '{event}', '{org}', '{TARGET}', '{actor}', '{body}', 'r')"
    )


def _ago(minutes: int) -> str:
    return f"now64(3) - INTERVAL {minutes} MINUTE"


def _scope(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None) -> None:
    """Install a loader that answers `scope` for every target, or (None) fails as a label
    state that cannot be read."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope is None:
            raise LabelStateUnavailable()
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


# ---- audit.summary ----------------------------------------------------------------


# The newest `memory.set` row is hidden from a reader of `READ_SET` alone, and so is the one
# `memory.get` row; the per-item reads are hidden from every reader. Four label lists, the
# per-item reads' one, two of them served to a reader of `READ_SET` alone.
_SUMMARY_ROWS = (
    _row(_ago(30), "memory.set"),
    _row(_ago(20), "memory.set", subject=READ),
    _row(_ago(1), "memory.set", subject=HIDDEN),
    _row(_ago(3), "memory.get", subject=HIDDEN),
    _row(_ago(2), "memory.sensitive_read", subject=PER_ITEM),
    _row(_ago(4), "memory.sensitive_read", subject=PER_ITEM_OTHER),
)


@pytest.fixture
def summary_ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("audit_log"), *_SUMMARY_ROWS)


@pytest.fixture
def summary(monkeypatch: pytest.MonkeyPatch, summary_ch: KeptCH) -> TestClient:
    """The admin router with auth off over the audit rows of `_SUMMARY_ROWS`."""
    from server import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "auth_required", False)
    monkeypatch.setattr(admin_repo, "_default_client", lambda: summary_ch)
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    return TestClient(app)


def _summary(client: TestClient, **body: Any) -> dict[str, Any]:
    answer = client.post("/v1/admin/audit.summary", json={"since_seconds": 3600, **body})
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


def test_the_summary_counts_only_the_rows_the_caller_is_served(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row whose label the caller's scope does not admit, or the read of a
    per-item decision, is counted or moves an event type's last time."""
    _scope(monkeypatch, READS_ONE)
    out = _summary(summary)
    assert [(r["event_type"], r["count"]) for r in out["rows"]] == [("memory.set", 2)]
    assert out["total"] == 2
    # The hidden row, a minute old, is the newest; the served one is twenty minutes old.
    newest = datetime.fromisoformat(out["rows"][0]["last_ts"])
    first = datetime.fromisoformat(out["rows"][0]["first_ts"])
    assert (newest - first).total_seconds() == pytest.approx(600, abs=5)
    # Named by its namespace too.
    assert _summary(summary, namespace=TARGET, org=ORG)["total"] == 2


def test_a_caller_served_the_labelled_rows_counts_them(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows a wider scope admits are counted; the read of a per-item decision, which no
    count can judge by its decision, is counted for no caller."""
    _scope(monkeypatch, READS_BOTH)
    out = _summary(summary)
    assert {r["event_type"]: r["count"] for r in out["rows"]} == {"memory.set": 3, "memory.get": 1}
    assert out["total"] == 4


def test_the_summary_answers_503_when_the_label_state_cannot_be_read(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, None)
    answer = summary.post("/v1/admin/audit.summary", json={"since_seconds": 3600})
    assert answer.status_code == 503, answer.text
    assert "rows" not in answer.json()


def test_rows_past_the_bound_of_their_label_lists_refuse_the_summary(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the bound is passed is the number of pairs of an org and a label list the
    rows carry, served or not, whatever labels the caller is served: four here, two of them
    served. Past it nothing is counted, and the message names only what the call can still
    narrow."""
    _scope(monkeypatch, READS_ONE)
    monkeypatch.setattr(admin_repo, "SUMMARY_LABEL_LISTS_MAX", 3)
    answer = summary.post("/v1/admin/audit.summary", json={"since_seconds": 3600})
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["field"], detail["ceiling"]) == (
        ScopeTooLargeError.code,
        "since_seconds",
        3,
    )
    assert detail["message"].endswith("Send a shorter since_seconds, or an org, or a namespace.")
    named = summary.post(
        "/v1/admin/audit.summary", json={"since_seconds": 3600, "org": ORG, "namespace": TARGET}
    )
    assert named.json()["detail"]["message"].endswith("Send a shorter since_seconds.")
    # Both reads of per-item decisions are one list: four in all.
    monkeypatch.setattr(admin_repo, "SUMMARY_LABEL_LISTS_MAX", 4)
    assert _summary(summary)["total"] == 2


async def test_the_reads_of_per_item_decisions_fold_into_one_list(summary_ch: KeptCH) -> None:
    """Fails when the reads of two items' decisions carry a list each: their labels differ
    by the item alone, which no reader is served."""
    lists = await admin_repo.audit_label_lists(3600, ch=summary_ch)
    assert len(lists) == 4
    assert [r["labels"] for r in lists].count("null") == 1


async def test_the_summary_judges_the_rows_as_the_calling_principal(
    summary_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the route judges the rows with no principal bound: the label scope loader
    reads the caller from the request's context, and here admits the labelled rows to the
    calling admin alone."""
    ops = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        caller = context.current_auth()
        if caller is None or caller.subject != "ops":
            raise LabelStateUnavailable()
        return READS_BOTH

    async def admitted(info: Any, orgs: Any) -> list[str]:
        return sorted(set(orgs))

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(admin_routes, "admitted_orgs", admitted)
    monkeypatch.setattr(admin_repo, "_default_client", lambda: summary_ch)
    set_current_auth(None)
    try:
        out = await admin_routes.admin_audit_summary(AuditSummaryInput(since_seconds=3600), ops)
    finally:
        set_current_auth(None)
    assert {r.event_type: r.count for r in out.rows} == {"memory.set": 3, "memory.get": 1}


async def test_a_platform_admin_summarises_another_org_under_that_orgs_label_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lists of an org the call names are judged in the caller's own org, or
    when another org's rows are counted: only the named org's label state is loaded, and
    its rows are counted by what the caller is served there."""
    other = "globex"
    rows = (
        _row(_ago(5), "memory.set", org=other),
        _row(_ago(6), "memory.set", subject=READ, org=other),
        _row(_ago(7), "memory.get", subject=HIDDEN, org=other),
    )
    ch = KeptCH(tmp_path, ddl("audit_log"), *_SUMMARY_ROWS, *rows)
    ops = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    loaded: set[tuple[str, str]] = set()

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        caller = context.current_auth()
        loaded.add((org, caller.subject if caller else ""))
        if org != other or caller is None or caller.subject != "ops":
            raise LabelStateUnavailable()
        return READS_ONE

    from unittest.mock import AsyncMock

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(admin_routes, "admit_org", AsyncMock())
    monkeypatch.setattr(admin_repo, "_default_client", lambda: ch)
    try:
        out = await admin_routes.admin_audit_summary(
            AuditSummaryInput(since_seconds=3600, org=other), ops
        )
    finally:
        set_current_auth(None)
    assert [(r.event_type, r.count) for r in out.rows] == [("memory.set", 2)]
    assert loaded == {(other, "ops")}


# ---- admin.users and the evidence pack ---------------------------------------------

# ann's newest rows are hidden from a reader of `READ_SET` alone; bob's one row, a person's,
# is hidden from it. Four label lists in all, the per-item reads' one: two are served to a
# reader of `READ_SET` alone.
_ACTIVITY_ROWS = (
    _row("'2026-09-01 00:00:00'", "memory.get", "ann"),
    _row("'2026-09-03 00:00:00'", "memory.set", "human:ann", READ),
    _row("'2026-09-05 00:00:00'", "memory.set", "ann", HIDDEN),
    _row("'2026-09-06 00:00:00'", "memory.sensitive_read", "ann", PER_ITEM),
    _row("'2026-09-07 00:00:00'", "memory.sensitive_read", "ann", PER_ITEM_OTHER),
    _row("'2026-09-04 00:00:00'", "memory.set", "human:bob", HIDDEN),
)


class _CH:
    """The audit statements run on clickhouse-local over `_ACTIVITY_ROWS`; ann and bob own
    a namespace each."""

    def __init__(self, path: Path) -> None:
        self.audit = KeptCH(path, ddl("audit_log"), *_ACTIVITY_ROWS)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "loom.audit_log" in sql:
            self.sent.append(sql)
            return list(await self.audit.query_all(sql, params, **kw))
        if "uniqExact" in sql:
            return [{"n": 2}]
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": "ann"}, {"subject": "bob"}]
        if "UNION ALL" in sql:
            return [
                {
                    "subject": s,
                    "namespace": s,
                    "role": "admin",
                    "granted_at": None,
                    "pending_role": "",
                    "is_owner": 1,
                }
                for s in ("ann", "bob")
            ]
        return []


@pytest.fixture
def client(tmp_path: Path) -> _CH:
    return _CH(tmp_path)


@pytest.fixture
def users(monkeypatch: pytest.MonkeyPatch, client: _CH) -> Any:
    from unittest.mock import AsyncMock

    from server.core import org_admins
    from server.identity.app import admin_users as h

    monkeypatch.setattr(h, "get_client", lambda: client)
    monkeypatch.setattr(org_admins, "admins", AsyncMock(return_value=set()))
    set_current_auth(
        AuthInfo(
            subject="admin",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    yield h
    set_current_auth(None)


async def _listed(h: Any) -> tuple[dict[str, tuple[Any, Any]], int | None, list[str]]:
    """Each user's (last_active, is_service_account), the answer's count of users active in
    the last 7 days, and its `degraded` notes."""
    from server.identity.api.models_admin_users import AdminUsersInput

    with degradations.scoped():
        out = await h.handle_admin_users(AdminUsersInput(org=ORG))
        notes = degradations.current()
    listed = {u.subject: (u.last_active, u.is_service_account) for u in out.users}
    return listed, out.total_active_last_7d, notes


async def test_last_active_moves_only_on_rows_the_caller_is_served(
    users: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hidden row, or the read of a per-item decision, moves an account's last
    activity, or when a hidden row of a person's actor marks the account a person's."""
    _scope(monkeypatch, READS_ONE)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 3), False), "bob": (None, None)}
    assert (active, notes) == (0, [])
    _scope(monkeypatch, READS_BOTH)
    listed, _, _ = await _listed(users)
    assert listed == {
        "ann": (datetime(2026, 9, 5), False),
        "bob": (datetime(2026, 9, 4), False),
    }


async def test_an_unread_label_state_withholds_every_last_activity(
    users: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No last activity, no evidence of a person and no count of active users, not a 0."""
    _scope(monkeypatch, None)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (None, None), "bob": (None, None)}
    assert active is None
    assert [n.split(" (")[0] for n in notes] == ["identity: last_active_unread"]


async def test_label_lists_past_the_bound_withhold_every_last_activity(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the bound is passed is the number of label lists the actors' rows carry,
    served or not, whatever labels the caller is served: four here, two of them served.
    Past it no label is judged and no last event read. Both reads of per-item decisions are
    one list, so four lists pass."""
    _scope(monkeypatch, READS_ONE)
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 3)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (None, None), "bob": (None, None)}
    assert active is None
    assert notes == ["identity: last_active_unread (past_bound)"]
    assert len(client.sent) == 1
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 4)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 3), False), "bob": (None, None)}
    assert (active, notes) == (0, [])


async def test_the_packs_last_activity_is_the_listings_for_every_actor(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`last_active_by_subject` judges the rows as the listing does, in two statements
    whatever the number of actors, and answers None where the listing withholds, which the
    pack marks on each grant."""
    _scope(monkeypatch, READS_ONE)
    assert await users.last_active_by_subject(ORG) == {"ann": datetime(2026, 9, 3)}
    assert len(client.sent) == 2
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 3)
    assert await users.last_active_by_subject(ORG) is None
    _scope(monkeypatch, None)
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 50_000)
    assert await users.last_active_by_subject(ORG) is None
