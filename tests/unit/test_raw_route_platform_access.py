"""Each namespace a platform grant admits an operator on leaves one
`namespace.platform_access` audit row in the org (docs/architecture/security.md, operators
and tenant content): the gate keeps the pair in the request (`request_work`), and
`restricted_access.note_platform_access` writes the rows once the call is answered. The op
transports write them through `gates.handled` and the idempotent replay; a route outside
the op registry that asks the gate writes its own.

The census fails on a module under server/ that serves a route and calls the gate without
writing the rows, unless it is listed below with why a platform grant never admits there."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import request_work
from server.identity.app import restricted_access
from server.observability import audit
from server.operations.base import Role
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
OPERATOR = AuthInfo(
    subject="sa:operator",
    org="ops",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=True,
    token_id="tok-1",
)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        rows.append({"event_type": event_type, **row})
        return "hash"

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    return rows


async def test_each_admitted_namespace_leaves_one_row_naming_the_operator(
    emitted: list[dict[str, Any]],
) -> None:
    """Fails when a pair the gate kept twice leaves two rows, a pair leaves none, or a row
    names the operator by its bare subject, or not the op, transport and token."""
    request_work.begin()
    for org, ns in (("acme", "shop"), ("acme", "shop"), ("acme", "docs"), ("beta", "shop")):
        request_work.note_platform_access(org, ns)
    written = await restricted_access.note_platform_access(
        OPERATOR, op="knowledge.download", transport="http"
    )
    assert written == 3
    assert [(r["org"], r["namespace"]) for r in emitted] == [
        ("acme", "docs"),
        ("acme", "shop"),
        ("beta", "shop"),
    ]
    for row in emitted:
        assert row["event_type"] == "namespace.platform_access"
        assert row["actor"] == "platform:sa:operator"
        assert row["subject"] == {
            "op": "knowledge.download",
            "transport": "http",
            "token_id": "tok-1",
        }
    # Taken once: the next call of the request writes only what it admitted since.
    assert await restricted_access.note_platform_access(OPERATOR, op="x", transport="http") == 0


async def test_no_pair_and_no_request_write_nothing(emitted: list[dict[str, Any]]) -> None:
    request_work.note_platform_access("acme", "shop")  # outside a request: not kept
    request_work.begin()
    assert await restricted_access.note_platform_access(OPERATOR, op="x", transport="http") == 0
    assert emitted == []


async def test_a_failed_audit_write_never_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    async def emit(*_a: Any, **_k: Any) -> str:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    request_work.begin()
    request_work.note_platform_access("acme", "shop")
    assert await restricted_access.note_platform_access(OPERATOR, op="x", transport="http") == 0


# ---- the census -------------------------------------------------------------------------------

# What asks the gate on a namespace, a row or a grant.
GATE_CALLS = frozenset(
    {
        "CachedGate",
        "_in_scope",
        "admits",
        "authorize",
        "authorize_op",
        "check_authorized",
        "delegate",
        "grant_restricted_to_token",
        "may_administer",
        "may_be_restricted",
        "reads_named_namespace",
        "resolve_my_namespaces",
        "restricted_allows",
        "row_in_scope",
        "row_reach",
    }
)
ROUTE_DECORATORS = frozenset({"get", "post", "put", "patch", "delete", "api_route", "websocket"})
ROUTE_ADDERS = frozenset({"add_api_route", "add_api_websocket_route"})
# A module that serves a route and calls the gate but writes no platform-access row, and
# why no platform grant admits a caller there.
NO_PLATFORM_ADMISSION: dict[str, str] = {
    "server/transport/http.py": "the op route: `gates.handled` writes the rows of every op",
    "server/assistant/app/routes.py": (
        "the answer acts in the token's own org (`auth.org`), where the caller is its subject "
        "and no platform grant admits it"
    ),
    "server/auth/org_claims.py": "`admits` is an owner claim's match, not the gate",
    "server/identity/app/claim_release.py": (
        "`may_administer` asks admin, which no platform grant gives"
    ),
    "server/identity/app/me_service_accounts.py": (
        "asks admin in the caller's own org, where it is no operator, and delegates its "
        "own grants there"
    ),
    "server/insights/app/admin_routes.py": (
        "`may_administer` asks admin, and `delegate` mints in the caller's own org"
    ),
}


def _route_modules_asking_the_gate() -> dict[str, bool]:
    """Each module under server/ that serves a route and names a gate call, with whether it
    writes the rows (`note_platform_access`)."""
    found: dict[str, bool] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not any(name in text for name in GATE_CALLS):
            continue
        tree = ast.parse(text)
        serves = False
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    called = decorator.func if isinstance(decorator, ast.Call) else decorator
                    if isinstance(called, ast.Attribute) and called.attr in ROUTE_DECORATORS:
                        serves = True
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                serves = serves or node.func.attr in ROUTE_ADDERS
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.alias):
                names.add(node.name.rpartition(".")[2])
        if serves and names & GATE_CALLS:
            found[path.relative_to(ROOT).as_posix()] = "note_platform_access" in names
    return found


def test_every_route_that_asks_the_gate_writes_the_platform_access_rows() -> None:
    """Fails on a route module that asks the gate without calling
    `restricted_access.note_platform_access` after it answers (binding a request bag with
    `request_work.ensure()` first where none is bound), unless listed above with why no
    platform grant admits there; and on a listed module that now writes them or is gone."""
    found = _route_modules_asking_the_gate()
    silent = sorted(m for m, writes in found.items() if not writes)
    unlisted = [m for m in silent if m not in NO_PLATFORM_ADMISSION]
    assert not unlisted, f"routes that ask the gate and write no platform_access row: {unlisted}"
    stale = sorted(set(NO_PLATFORM_ADMISSION) - set(silent))
    assert not stale, f"listed modules that write the rows or ask no gate now: {stale}"
    assert {m for m, writes in found.items() if writes} >= {
        "server/health.py",
        "server/knowledge/app/download_routes.py",
        "server/knowledge/app/upload_routes.py",
        "server/tasks/app/watch_routes.py",
    }
