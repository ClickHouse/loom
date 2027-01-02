"""The token list's last use (`GET /v1/me/service_accounts`, `last_used_at`): a token's
newest call in the last 30 days that its reader may read. A call filed in a namespace the
reader does not read, or one filed through a row the reader is not served, moves no
reader's last use, so an admin of one of a token's namespaces never learns when it called
in another. A reader that reads below the whole namespace is answered no last use."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.requests import Request

import server.identity.app.me_service_accounts as me
from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.core import pg, request_work
from server.core.event_source import ROW_LABELS
from server.identity.app import me_callers
from server.observability.store import event_reads
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
TOKEN = "sa:ci-1"
# What a call filed in `team-a` through a row held in its derived shadow carries.
LABELS = json.dumps({"row_labels": [{"namespace": "team-a~derived"}]}, sort_keys=True)


def _ago(now: datetime, **delta: float) -> str:
    return (now - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _call(ts: str, namespace: str, subject: str = TOKEN, labels: str = "") -> str:
    return (
        f"INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind, subject, "
        f"{ROW_LABELS}) VALUES (toDateTime64('{ts}', 3), '{ORG}', '{namespace}', 'a', "
        f"'memory.get', 'request', '{subject}', '{labels}')"
    )


def _world(tmp_path: Path, now: datetime, *calls: str) -> KeptCH:
    """Bob's token naming `team-a` and `team-b`, which alice administers the first of, and
    the token's `calls`, folded into `loom.subject_last_seen` as its view folds them."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    return KeptCH(
        tmp_path,
        ddl("service_accounts"),
        ddl("namespace_grants"),
        ddl("subject_last_seen"),
        ddl("agent_events"),
        ddl("agent_events_private"),
        "INSERT INTO loom.service_accounts (org, name, sa_subject, namespaces, roles, "
        f"created_by, created_at) VALUES ('{ORG}', 'ci', '{TOKEN}', ['team-a', 'team-b'], "
        f"['writer'], 'bob', toDateTime('{_ago(now, days=60)}'))",
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status) "
        f"VALUES ('{ORG}', 'team-a', 'alice', 'admin', 'active')",
        *calls,
        "INSERT INTO loom.subject_last_seen SELECT org, subject, maxState(ts), max(ts) "
        "FROM loom.agent_events WHERE subject != '' GROUP BY org, subject",
    )


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Alice signed in with auth on, reading the namespaces `scope` names, served the
    labels `served` holds; `auth` is her token."""
    state: dict[str, Any] = {
        "scope": ["team-a"],
        "served": [],
        "auth": AuthInfo(
            subject="alice",
            org=ORG,
            namespaces=("*",),
            roles=(Role.WRITER,),
            is_service_account=False,
        ),
    }
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "trust-network")
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def authed(request: Request) -> AuthInfo:
        auth: AuthInfo = state["auth"]
        return auth

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    async def scope(org: str, **_: Any) -> OrgScopeFilter:
        names = state["scope"]
        return OrgScopeFilter(
            accessible=True,
            where=" AND namespace IN {ns_list:Array(String)}",
            params={"ns_list": names},
            names=tuple(names),
        )

    async def judge(org: str, labels: list[str], *, capped: bool) -> list[str]:
        return [label for label in labels if label in state["served"]]

    monkeypatch.setattr(me_callers, "_authed", authed)
    monkeypatch.setattr(me_callers, "lowered_aliases", aliases)
    monkeypatch.setattr(me_callers, "lowered_grant_aliases", aliases)
    monkeypatch.setattr(me, "resolve_org_scope", scope)
    monkeypatch.setattr(event_reads, "_judge", judge)
    return state


async def _last_used(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> str | None:
    """The token's `last_used_at` in the list alice reads, inside a request."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    request = Request(
        {"type": "http", "method": "GET", "path": "/v1/me/service_accounts", "headers": []}
    )
    with request_work.bind(request_work.RequestWork()):
        listed = await me.me_service_accounts_list(request)
    rows = cast(list[dict[str, Any]], listed["rows"])
    (row,) = [r for r in rows if r["sa_subject"] == TOKEN]
    return cast(str | None, row["last_used_at"])


def _iso(ts: str) -> str:
    return datetime.fromisoformat(ts).isoformat()


async def test_a_call_in_a_namespace_the_reader_does_not_read_moves_no_last_use(
    monkeypatch: pytest.MonkeyPatch, reader: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when an admin of `team-a` sees the token's last use move with a call it made
    in `team-b` alone, which that admin does not read: its time would tell them when the
    token worked in a namespace hidden from them. A reader of both is answered it."""
    now = datetime.now(UTC)
    in_a, in_b = _ago(now, hours=2), _ago(now, minutes=1)
    ch = _world(tmp_path, now, _call(in_a, "team-a"), _call(in_b, "team-b"))
    assert await _last_used(monkeypatch, ch) == _iso(in_a)
    reader["scope"] = ["team-a", "team-b"]
    assert await _last_used(monkeypatch, ch) == _iso(in_b)


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_labelled_call_counts_only_for_a_reader_its_row_is_served_to(
    monkeypatch: pytest.MonkeyPatch, reader: dict[str, Any], tmp_path: Path, served: bool
) -> None:
    """Fails when a call the token made through a row the reader is not served, filed in
    a namespace the reader reads, sets the reader's last use: the ledger serves such a
    row's time only to a reader served its row. A reader served it is answered it."""
    now = datetime.now(UTC)
    plain, labelled = _ago(now, hours=2), _ago(now, minutes=10)
    reader["served"] = [LABELS] if served else []
    ch = _world(
        tmp_path,
        now,
        _call(plain, "team-a"),
        _call(labelled, "team-a", labels=LABELS),
        # Another token's call, and one in the shadow, which no listing reads.
        _call(_ago(now, minutes=1), "team-a", subject="sa:other"),
        _call(_ago(now, minutes=1), "team-a~derived"),
    )
    assert await _last_used(monkeypatch, ch) == _iso(labelled if served else plain)


async def test_a_call_older_than_the_window_or_a_narrowed_reader_reads_no_last_use(
    monkeypatch: pytest.MonkeyPatch, reader: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the list answers a last use older than the 30 days the Tokens page says
    it shows, or answers one to a token that reads below the whole namespace, which reads
    none of the calls filed under another user or session."""
    now = datetime.now(UTC)
    old = _world(tmp_path / "old", now, _call(_ago(now, days=31), "team-a"))
    assert await _last_used(monkeypatch, old) is None
    recent = _world(tmp_path / "recent", now, _call(_ago(now, hours=1), "team-a"))
    reader["auth"] = AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
        read_user_id="u-1",
    )
    assert await _last_used(monkeypatch, recent) is None
