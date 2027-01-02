"""The Flow page's tool activity is per namespace, writes
count every way an agent populates a namespace, and a cross-namespace recall
is a read that actually fanned out."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import label_scope
from server.identity.app.me_routes import (
    _SHARING_RECALL_OPS,
    _SHARING_WRITE_OPS,
    _fold_sharing_agent_rows,
    _sharing_agent_statement,
)
from server.operations.registry import ALL_OPERATIONS
from tests.unit.principals import principal


def test_sharing_ops_are_registry_ops_and_cover_the_real_write_paths() -> None:
    names = {op.name for op in ALL_OPERATIONS}
    assert set(_SHARING_WRITE_OPS) <= names
    assert set(_SHARING_RECALL_OPS) <= names
    # the plugins' capture path, a seeded namespace, typed records, knowledge
    for op in (
        "observe.record",
        "memory.set_from_messages",
        "memory.record.write",
        "knowledge.add",
    ):
        assert op in _SHARING_WRITE_OPS
    assert not set(_SHARING_WRITE_OPS) & set(_SHARING_RECALL_OPS)


def _row(agent: str, namespace: str, writes: int, recalls: int, cross: int = 0, **pack: Any) -> Any:
    """One row of the per-agent statement; with no `pack` no pack row recorded a size, and
    the median over no rows is the NaN ClickHouse answers."""
    return {
        "agent": agent,
        "namespace": namespace,
        "writes": writes,
        "recalls": recalls,
        "cross_ns": cross,
        "pack_rows": 0,
        "pack_tokens_p50": float("nan"),
        "other_namespaces_tokens_max": 0,
        "taken_up_memories_tokens_max": 0,
        **pack,
    }


_SIZED = {
    "pack_rows": 3,
    "pack_tokens_p50": 1210.4,
    "other_namespaces_tokens_max": 400,
    "taken_up_memories_tokens_max": 0,
}


def test_fold_keeps_namespace_rows_and_sums_per_agent() -> None:
    rows = [
        _row("-", "code-clickhouse", 0, 44000),
        _row("claude-code", "team", 12, 30, 4, **_SIZED),
        _row("claude-code", "code-clickhouse", 0, 5),
    ]
    agents, per_ns = _fold_sharing_agent_rows(rows)
    assert per_ns[1] == {
        "agent": "claude-code",
        "namespace": "team",
        "writes": 12,
        "recalls": 30,
        "cross_namespace_recalls": 4,
        "pack_tokens_p50": 1210,
        "other_namespaces_tokens_max": 400,
        "taken_up_memories_tokens_max": 0,
    }
    assert agents == [
        {"agent": "-", "writes": 0, "recalls": 44000, "cross_namespace_recalls": 0},
        {"agent": "claude-code", "writes": 12, "recalls": 35, "cross_namespace_recalls": 4},
    ]


def test_pack_events_do_not_change_the_agent_or_recall_counts() -> None:
    """Fails when `context.pack` counts as a write or a recall, when a count is not
    conditional on its own op list, or when an agent whose only rows are packs gains a
    row (the `HAVING` is gone)."""
    assert "context.pack" not in {*_SHARING_WRITE_OPS, *_SHARING_RECALL_OPS}
    sql = " ".join(_sharing_agent_statement("SELECT 'team'").split())
    assert "countIf(operation IN {wops:Array(String)}) AS writes" in sql
    assert "countIf(operation IN {rops:Array(String)}) AS recalls" in sql
    assert (
        "countIf(operation IN {rops:Array(String)} AND args['namespace_scope']"
        " IN {cross:Array(String)}) AS cross_ns" in sql
    )
    assert "GROUP BY agent, namespace HAVING writes + recalls > 0 ORDER BY" in sql
    # The pack rows are read only where the statement names the operation.
    assert (
        "(operation IN {wops:Array(String)} OR operation IN {rops:Array(String)}"
        " OR operation = 'context.pack')" in sql
    )
    assert "AND success = true" in sql and "namespace IN (SELECT 'team')" in sql


def test_rows_without_the_key_do_not_lower_the_median() -> None:
    """Fails when the median takes a pack row that recorded no size as zero, or the fold
    answers a number where no pack row of the agent and namespace recorded one."""
    sql = " ".join(_sharing_agent_statement("SELECT 'team'").split())
    held = "operation = 'context.pack' AND mapContains(args, 'out_pack_tokens')"
    assert f"countIf({held}) AS pack_rows" in sql
    assert (
        f"quantileIf(0.5)(toUInt32OrZero(args['out_pack_tokens']), {held}) AS pack_tokens_p50"
        in sql
    )
    _, [unsized, sized] = _fold_sharing_agent_rows(
        [
            # Pack rows of a build that records no size: the section maxima are 0 there.
            _row("codex", "team", 1, 2),
            _row("claude-code", "team", 1, 1, **{**_SIZED, "pack_tokens_p50": 0.0}),
        ]
    )
    figures = ("pack_tokens_p50", "other_namespaces_tokens_max", "taken_up_memories_tokens_max")
    assert [unsized[f] for f in figures] == [None, None, None]
    # A recorded size of zero is a number, not "not recorded".
    assert [sized[f] for f in figures] == [0, 400, 0]


def test_the_figures_stay_on_the_namespace_rows() -> None:
    """Fails when a row summed across namespaces carries a pack figure: a median is not
    summed."""
    agents, per_ns = _fold_sharing_agent_rows(
        [_row("claude-code", "team", 1, 1, **_SIZED), _row("claude-code", "home", 2, 2, **_SIZED)]
    )
    assert [set(a) for a in agents] == [{"agent", "writes", "recalls", "cross_namespace_recalls"}]
    assert all(r["pack_tokens_p50"] == 1210 for r in per_ns)


def test_fold_of_nothing_is_two_empty_lists() -> None:
    assert _fold_sharing_agent_rows([]) == ([], [])


class _GrantsCH:
    """`local` granted to the single user, `team` to someone else; no activity."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "SELECT namespace, role, granted_at" in sql:
            assert params is not None and params["subs"] == ["you"]
            return [{"namespace": "local", "role": "admin", "granted_at": "2026-01-01"}]
        if "any(role)" in sql:
            return [
                {"namespace": "local", "role": "admin", "granted_at": "2026-01-01"},
                {"namespace": "team", "role": "admin", "granted_at": "2026-01-01"},
            ]
        if "uniqExact(subject)" in sql:
            return [{"namespace": "local", "members": 1}]
        return []


def test_the_single_user_sees_its_quiet_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the Sharing page of a server without sign-in drops a namespace the single
    user holds a grant on because it had little recent activity, or lists another
    subject's namespace from the whole org's grants."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.identity.app import me_callers
    from server.identity.app.me_routes import me_router
    from server.settings import settings

    ch = _GrantsCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(me_router)
    answer = TestClient(app).get("/v1/me/sharing-summary")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["subject"] == "you"
    assert [n["namespace"] for n in body["namespaces"]] == ["local"]
    assert body["totals"]["namespaces"] == 1
    assert not any("test-suite" in sql for sql in ch.sql)


def test_a_taken_up_search_counts_as_a_search_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the summary's cross-namespace count compares the recorded scope with one
    literal, so a `taken_up` search is counted as a plain recall."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.identity.app import me_callers
    from server.identity.app.me_routes import me_router
    from server.settings import settings

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Recording(_GrantsCH):
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append((sql, dict(params or {})))
            return await super().query_all(sql, params)

    ch = _Recording()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(me_router)
    assert TestClient(app).get("/v1/me/sharing-summary").status_code == 200
    [(sql, params)] = [(s, p) for s, p in sent if "AS cross_ns" in s]
    assert "args['namespace_scope'] IN {cross:Array(String)}" in sql
    assert "'all_mine'" not in sql
    assert params["cross"] == ["all_mine", "taken_up"]


# A token that reads below the whole namespace: pinned to a user, or narrowed to its
# user's or its session's rows by its read scope.
_PINNED = principal(org="acme", subject="sa:app", read_user_id="u1")
_OWN_USER = principal(org="acme", subject="sa:app", read_scope="own_user")
_OWN_SESSION = principal(org="acme", subject="sa:app", read_scope="own_session")
_WHOLE = principal(org="acme", subject="sa:app")


def _call(user_id: str, session_id: str, operation: str) -> dict[str, str]:
    return {"user_id": user_id, "session_id": session_id, "operation": operation}


# The pinned user's own calls in `team`, and the same beside another user's calls and the
# pinned user's calls in another session.
_OWN_CALLS = [_call("u1", "s1", "memory.set"), _call("u1", "s1", "memory.search")]
_BESIDE = [
    *_OWN_CALLS,
    _call("u2", "s2", "memory.set"),
    _call("u2", "s2", "memory.search"),
    _call("u1", "s3", "memory.search"),
]


class _EventsCH:
    """The summary's statements answered over `calls` as ClickHouse answers them: the
    activity and served reads take every call in `team` and report the rows they read;
    each call served one memory."""

    def __init__(self, calls: list[dict[str, str]]) -> None:
        self.calls = calls
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        from server.core import request_work

        if "SELECT DISTINCT row_labels" in sql:
            return []  # the ledger's labels, read as private work: none here
        self.sql.append(sql)
        params = params or {}
        if "SELECT namespace, role, granted_at" in sql:
            return [{"namespace": "team", "role": "writer", "granted_at": "2026-01-01"}]
        if "uniqExact(subject)" in sql:
            return [{"namespace": "team", "members": 2}]
        if "toString(visibility)" in sql:
            return [{"namespace": "team", "visibility": "private"}]
        n = len(self.calls)
        request_work.note_ch_summary(
            {"read_rows": str(n), "read_bytes": str(64 * n), "elapsed_ns": "1000000"}
        )
        writes = sum(c["operation"] in params.get("wops", ()) for c in self.calls)
        recalls = sum(c["operation"] in params.get("rops", ()) for c in self.calls)
        if "AS cross_ns" in sql:
            return [_row("claude-code", "team", writes, recalls)]
        if "loom.memory_served_daily" in sql:
            return [{"namespace": "team", "served": n}]
        if "sum(if(operation IN" in sql:
            return [{"namespace": "team", "writes": writes, "recalls": recalls}]
        raise AssertionError(f"unanswered statement: {sql}")


def _summary(
    monkeypatch: pytest.MonkeyPatch,
    token: AuthInfo,
    calls: list[dict[str, str]],
    ch: Any = None,
) -> tuple[int, Any, list[str], dict[str, str], list[str]]:
    """One `/v1/me/sharing-summary` request by `token` through the caller API's layer
    over `calls` (`ch` answers its statements when given), its errors answered as the
    server's app answers them: its status, its body, the parts its `Server-Timing` names,
    the store figures of its ledger row, and the statements it sent."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth import bearer
    from server.core.errors import register_exception_handler
    from server.identity.app import me_callers, me_routes
    from server.observability import ledger
    from server.settings import settings
    from server.transport import http as http_transport

    rows: list[Any] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=rows.append))
    # The process holds no label scope loader and no labelled-row check (each test that
    # installs them puts them back), so the served sums read the plain filter and keep
    # their store figures, as in an org with no label set.
    assert label_scope._loader is None and label_scope._labels_possible is None
    ch = ch or _EventsCH(calls)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def verified(authorization: str | None, **_: Any) -> AuthInfo:
        return token

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(bearer, "verify_bearer_header", verified)
    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    app = FastAPI()
    register_exception_handler(app)
    me_routes.attach(app)
    http_transport.attach(app)
    r = TestClient(app).get("/v1/me/sharing-summary", headers={"Authorization": "Bearer t"})
    (row,) = [e for e in rows if e.operation == "me.sharing-summary"]
    figures = {k: v for k, v in row.args.items() if k.startswith(("out_ch_", "out_pg_"))}
    parts = [p.split(";")[0] for p in r.headers["Server-Timing"].split(", ")]
    return r.status_code, r.json(), parts, figures, ch.sql


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_PINNED, id="token-pinned-to-a-user"),
        pytest.param(_OWN_USER, id="own-user-token"),
        pytest.param(_OWN_SESSION, id="own-session-token"),
    ],
)
def test_a_narrowed_token_is_answered_the_same_beside_other_users_calls(
    monkeypatch: pytest.MonkeyPatch, token: AuthInfo
) -> None:
    """Fails when the summary answers a token that reads below the whole namespace from
    every user's and session's calls: its counts, served figure and ledger row's store
    figures then change with another user's calls and the pinned user's other sessions,
    none of which the token may read. Such a token is refused before any statement."""
    own = _summary(monkeypatch, token, _OWN_CALLS)
    beside = _summary(monkeypatch, token, _BESIDE)
    assert own[:4] == beside[:4]
    status, body, parts, figures, sent = beside
    assert status == 403
    assert body["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert body["detail"]["reason"] == "narrowed"
    assert sent == [] and figures == {} and parts == ["app"]


def test_a_whole_namespace_token_counts_every_users_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The world `test_a_narrowed_token_is_answered_the_same_beside_other_users_calls`
    compares tells apart: a token that reads the whole namespace is answered every user's
    and session's calls."""
    status, body, _, figures, _ = _summary(monkeypatch, _WHOLE, _BESIDE)
    assert status == 200, body
    [team] = body["namespaces"]
    assert (team["writes_7d"], team["recalls_7d"], team["served_7d"]) == (2, 3, 5)
    assert body["totals"]["writes"] == 2 and body["totals"]["recalls"] == 3
    assert figures["out_ch_read_rows"] == str(3 * len(_BESIDE))


# `payroll` carries a default label naming `hr`, which the caller does not read: the gate
# answers `payroll` to it as missing, and `namespace.list_mine` does not list it.
_HIDDEN, _OPEN = "payroll", "team"


class _WorldCH:
    """The summary's statements answered over a world of `grants` held by the caller and
    calls (with the memories each served) in `team` and `payroll`: each read answers the
    namespaces it binds, the activity read over the grant subquery every granted one, and
    reports the rows it read. Records each statement with its bound values."""

    calls = {_OPEN: 3, _HIDDEN: 5}
    served = {_OPEN: 2, _HIDDEN: 7}

    def __init__(self, grants: list[str]) -> None:
        self.grants = grants
        self.sent: list[tuple[str, dict[str, Any]]] = []

    @property
    def sql(self) -> list[str]:
        return [sql for sql, _ in self.sent]

    def _bound(self, params: dict[str, Any]) -> list[str]:
        """The namespaces the statement names: those it binds, else every granted one."""
        named = {v for value in params.values() if isinstance(value, list) for v in value}
        bound = [ns for ns in (_OPEN, _HIDDEN) if ns in named]
        return bound if "mine" in params or "ns" in params or bound else list(self.grants)

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        from server.core import request_work

        if "SELECT DISTINCT row_labels" in sql:
            return []  # the ledger's labels, read as private work: none here
        params = dict(params or {})
        self.sent.append((" ".join(sql.split()), params))
        if "SELECT namespace, role, granted_at" in sql:
            return [
                {"namespace": ns, "role": "writer", "granted_at": "2026-01-01"}
                for ns in self.grants
            ]
        bound = self._bound(params)
        if "uniqExact(subject)" in sql:
            return [{"namespace": ns, "members": 2} for ns in bound]
        if "toString(visibility)" in sql:
            return [{"namespace": ns, "visibility": "private"} for ns in bound]
        n = sum(self.calls[ns] for ns in bound)
        request_work.note_ch_summary(
            {"read_rows": str(n), "read_bytes": str(64 * n), "elapsed_ns": "1000000"}
        )
        if "AS cross_ns" in sql:
            return [_row("claude-code", ns, self.calls[ns], self.calls[ns]) for ns in bound]
        if "loom.memory_served_daily" in sql:
            return [{"namespace": ns, "served": self.served[ns]} for ns in bound]
        if "sum(if(operation IN" in sql:
            return [
                {"namespace": ns, "writes": self.calls[ns], "recalls": self.calls[ns]}
                for ns in bound
            ]
        raise AssertionError(f"unanswered statement: {sql}")


@pytest.fixture
def labelled_payroll(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The org's label state: `payroll`'s default label names `hr`, which no caller reads."""
    from server.auth import authz, namespace_labels
    from server.core import grant_cache

    rows = [{"namespace": _HIDDEN, "default_label": ["hr"]}]

    async def load(org: str) -> Any:
        return namespace_labels._state_of(rows)

    async def claims_reach(auth: Any, org: str, namespace: str, *_: Any) -> bool:
        return namespace != "hr"

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    yield
    grant_cache.clear()


@pytest.mark.usefixtures("labelled_payroll")
def test_a_namespace_whose_label_the_caller_does_not_hold_is_listed_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the summary lists a namespace the caller holds a grant on whose default
    label it does not hold, which `namespace.list_mine` leaves out and the gate answers as
    missing, or counts its activity, agents or served memories: the answer, its ledger
    row's store figures and the statements it sends, with their bound values, are those of
    a caller without that grant."""
    hidden, plain = _WorldCH([_OPEN, _HIDDEN]), _WorldCH([_OPEN])
    with_grant = _summary(monkeypatch, _WHOLE, [], hidden)
    without = _summary(monkeypatch, _WHOLE, [], plain)
    status, body, _, figures, _ = without
    assert status == 200, body
    assert [n["namespace"] for n in body["namespaces"]] == [_OPEN]
    assert body["totals"]["namespaces"] == 1 and figures["out_ch_read_rows"] == "9"
    assert with_grant[:4] == without[:4]
    # Nothing is read of the hidden namespace.
    assert hidden.sent == plain.sent


def test_label_state_that_cannot_be_read_refuses_the_summary_after_the_grants_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the summary answers, or reads a namespace's calls, members or served
    memories, while the org's label state cannot be read (`namespace_labels._load`
    raises): it cannot tell which granted namespace the caller may not see, so it refuses
    with 503 `label_state_unavailable`, and the grants read is its only statement."""
    from server.auth import namespace_labels
    from server.core import grant_cache

    async def unread(org: str) -> Any:
        raise namespace_labels.LabelStateUnavailable()

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", unread)
    world = _WorldCH([_OPEN, _HIDDEN])
    try:
        status, body, _, figures, sent = _summary(monkeypatch, _WHOLE, [], world)
    finally:
        grant_cache.clear()
    assert status == 503, body
    assert body["detail"]["reason"] == "label_state_unavailable"
    assert body["detail"]["retry_after_s"] == 5
    assert len(sent) == 1 and "SELECT namespace, role, granted_at" in sent[0]
    assert "namespaces" not in body and figures.get("out_ch_read_rows", "0") == "0"
