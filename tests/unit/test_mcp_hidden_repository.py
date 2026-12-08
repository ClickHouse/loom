"""A restricted repository the caller may not read answers the MCP screen as a name that
does not exist, as the listings and the join do (`join_policy.listed_when_restricted`).

The screen resolves a code or tracker tool's `namespace` against every configured
repository. One the caller is not told of must change none of its answers: named
exactly, by its repository, its short name or any other near spelling, the call gets the
answer it would get if the repository were not configured, suggestions included. A
restricted repository whose rule resolves to approval is listed to everyone, and one the
caller holds a grant on is listed to the caller, so those keep the refusal that names it.
The real gate (`check_authorized`) decides what the caller reads, and its refusal, which
HTTP answers with, words a restricted namespace the claim does not name as a missing one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.operations.base import Role
from server.transport import namespace_resolve as nr
from server.transport.mcp_auth import _screen_tool_call
from tests.unit.code_fixtures import repo_config

ORG = "acme"
HIDDEN = "code-secret"
HIDDEN_AT_COMMIT = "code-secret-c559a8421ac4"
SHOWN = "code-app"
READ_TOOL, WRITE_TOOL = "loom_code_search", "loom_code_refresh"


def _entry(namespace: str, repo: str, classification: str = "standard") -> Any:
    return repo_config(
        org=ORG,
        namespace=namespace,
        repo=repo,
        git_branch="main",
        classification=classification,
        org_readable=False,
    )


def _row(join_policy: str, visibility: str = "private", kind: str = "code") -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": HIDDEN,
        "active": True,
        "kind": kind,
        "join_policy": join_policy,
        "visibility": visibility,
        "requires_approval": False,
        "classification": "restricted",
    }


class _World:
    """The configured entries, the directory rows and the grants the screen reads."""

    def __init__(self) -> None:
        self.entries = {
            SHOWN: _entry(SHOWN, "acme/app"),
            HIDDEN: _entry(HIDDEN, "acme/secret", "restricted"),
            HIDDEN_AT_COMMIT: _entry(HIDDEN_AT_COMMIT, "acme/secret", "restricted"),
        }
        self.rows: dict[str, dict[str, Any]] = {}
        self.grants: dict[tuple[str, str], Role] = {}
        self.row_reads: list[str] = []

    def without_the_repository(self) -> None:
        for ns in (HIDDEN, HIDDEN_AT_COMMIT):
            self.entries.pop(ns)
        self.rows.clear()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import server.tracker.domain.namespaces as tracker_ns
    from server.auth import authz
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.identity.app import namespace_classification, registration

    w = _World()

    async def namespace_row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        w.row_reads.append(namespace)
        return w.rows.get(namespace) if org == ORG else None

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
        return w.grants.get((namespace, subject)) if org == ORG else None

    monkeypatch.setattr(repos, "configured_repos", lambda: list(w.entries.values()))
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: w.entries.get(ns))
    monkeypatch.setattr(tracker_ns, "configured_namespaces", dict)
    monkeypatch.setattr(
        namespace_classification, "restricted_set", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setattr(repo_registry, "registered", AsyncMock(return_value=False))
    monkeypatch.setattr(registration, "namespace_row", namespace_row)
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    return w


def _member(*namespaces: str) -> AuthInfo:
    """An org member whose token names `namespaces` (its own by default)."""
    return AuthInfo(
        subject="bob",
        org=ORG,
        namespaces=namespaces or ("personal-bob",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _org_wide() -> AuthInfo:
    return replace(_member(), namespaces=("*",))


def _screen(name: str, auth: AuthInfo, tool: str = READ_TOOL) -> dict[str, Any] | None:
    args = {"org": ORG, "namespace": name, "query": "q"}
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }
    return asyncio.run(_screen_tool_call(req, auth))


def _body(answer: dict[str, Any] | None) -> dict[str, Any]:
    assert answer is not None, "the call was dispatched"
    body: dict[str, Any] = answer["result"]["structuredContent"]
    return body


def _absent(world: _World, name: str, auth: AuthInfo, tool: str) -> dict[str, Any] | None:
    """The answer `name` gets once the repository is not configured at all."""
    world.without_the_repository()
    return _screen(name, auth, tool)


HIDING_RULES: dict[str, Callable[[_World], None]] = {
    "open": lambda w: w.rows.update({HIDDEN: _row("open")}),
    "closed": lambda w: w.rows.update({HIDDEN: _row("closed")}),
    "inherit, public": lambda w: w.rows.update({HIDDEN: _row("inherit", visibility="public")}),
    "approval on a memory row": lambda w: w.rows.update({HIDDEN: _row("approval", kind="memory")}),
    "no directory row": lambda w: None,
}


@pytest.mark.parametrize("rule", HIDING_RULES)
@pytest.mark.parametrize("tool", [READ_TOOL, WRITE_TOOL])
def test_a_hidden_restricted_repository_answers_as_a_missing_name(
    world: _World, rule: str, tool: str
) -> None:
    HIDING_RULES[rule](world)
    hidden = _screen(HIDDEN, _member(), tool)
    assert hidden == _absent(world, HIDDEN, _member(), tool)
    body = _body(hidden)
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert HIDDEN not in body["did_you_mean"], "a suggestion names the hidden repository"


@pytest.mark.parametrize("tool", [READ_TOOL, WRITE_TOOL])
def test_an_org_wide_token_is_told_of_no_hidden_repository(world: _World, tool: str) -> None:
    """A `*` claim admits a name that does not exist, so only the gate's refusal sets a
    restricted name apart for it. The screen adds nothing: the answer is the unknown
    name's, and it suggests no restricted namespace, since a `*` claim names none."""
    world.rows[HIDDEN] = _row("open")
    body = _body(_screen(HIDDEN, _org_wide(), tool))
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert body["did_you_mean"] == [SHOWN]


@pytest.mark.parametrize(
    "name",
    [
        "secret",  # the repository's name
        "acme/secret",  # the repository
        "/Acme/Secret/",
        "CODE-SECRET",  # the namespace in another case
        "secret@main",  # a branch of it
        f"{HIDDEN}@main",
        "code-secret-c559a84",  # its index at a commit, by a shorter hash
        "code-secret-c559a8421ac4865ebfe66024be6cd43a6103a62b",
    ],
)
def test_a_near_name_of_a_hidden_repository_answers_as_a_missing_name(
    world: _World, name: str
) -> None:
    world.rows[HIDDEN] = _row("open")
    hidden = _screen(name, _member())
    assert hidden == _absent(world, name, _member(), READ_TOOL)
    body = _body(hidden)
    assert body["code"] == nr.UNKNOWN_NAMESPACE
    assert body["did_you_mean"] == [SHOWN]
    assert f"{HIDDEN!r}" not in body["error"]


def test_a_near_name_resolves_past_a_hidden_repository_to_one_the_caller_reads(
    world: _World,
) -> None:
    """The hidden repository's entry takes no part in which repository a name means."""
    world.rows[HIDDEN] = _row("open")
    world.entries["code-app-secret"] = _entry("code-app-secret", "acme/secret-app")
    world.entries[HIDDEN] = replace(world.entries[HIDDEN], repo="acme/secret-app")
    answer = _screen("secret-app", _member("code-app-secret"))
    assert answer is None, "the call runs on the one repository of that name the caller reads"


@pytest.mark.parametrize(
    "row",
    [
        _row("approval"),
        _row("inherit"),
        _row("inherit", visibility="public") | {"requires_approval": True},
    ],
    ids=["approval", "inherit, private", "inherit, public, requires approval"],
)
@pytest.mark.parametrize("name", [HIDDEN, "secret", "acme/secret"])
def test_a_restricted_repository_listed_for_approval_keeps_the_refusal_that_names_it(
    world: _World, row: dict[str, Any], name: str
) -> None:
    world.rows[HIDDEN] = row
    body = _body(_screen(name, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == HIDDEN
    assert body["reason"] == "NO_REPO_ACCESS"


def test_a_grant_holder_whose_token_does_not_name_it_keeps_the_refusal_that_names_it(
    world: _World,
) -> None:
    """The listing shows a repository to its members; their token must name it to read."""
    world.rows[HIDDEN] = _row("closed")
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    body = _body(_screen(HIDDEN, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == HIDDEN


def test_a_caller_who_reads_it_is_dispatched(world: _World) -> None:
    world.rows[HIDDEN] = _row("closed")
    world.grants[(HIDDEN, "bob")] = Role.VIEWER
    assert _screen(HIDDEN, _member(HIDDEN)) is None
    assert world.row_reads == []


def test_before_the_registry_is_read_the_name_is_refused_as_given(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which code names exist is not known yet: every name gets the refusal of the name
    given, so a configured name and a missing one are answered alike."""
    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "registry_unread", lambda: True)
    world.rows[HIDDEN] = _row("open")
    hidden = _body(_screen(HIDDEN, _member()))
    absent = _body(_screen("code-nothere", _member()))
    assert hidden["code"] == absent["code"] == "AUTH_INSUFFICIENT"
    assert hidden["error"] == absent["error"].replace("code-nothere", HIDDEN)


def test_a_name_resolved_to_a_readable_repository_reads_no_directory_row(world: _World) -> None:
    world.rows[HIDDEN] = _row("open")
    assert _screen("app", _member(SHOWN)) is None
    assert world.row_reads == []


def test_a_standard_repository_the_caller_cannot_read_reads_no_directory_row(
    world: _World,
) -> None:
    body = _body(_screen(SHOWN, _member()))
    assert body["code"] == "AUTH_INSUFFICIENT" and body["namespace"] == SHOWN
    assert world.row_reads == []


def test_a_directory_row_that_cannot_be_read_hides_the_repository(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import registration
    from server.transport import mcp_auth

    ledgered: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k))
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(side_effect=OSError("down")))
    hidden = _screen(HIDDEN, _member())
    assert [k["server_fault"] for k in ledgered] == [True], "the refusal is the server's"
    assert hidden == _absent(world, HIDDEN, _member(), READ_TOOL)


def _no_creator_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz

    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    monkeypatch.setattr(authz, "_creator_grant", AsyncMock(return_value=None))


TOKENS = {
    "member": _member(),
    "service account": replace(_member(), subject="sa:bot", is_service_account=True),
    "end user": replace(_member(), subject="user:42"),
    "scoped token": replace(_member(), ns_roles=(("personal-bob", "admin"),)),
    "delegated token": replace(_member(), creator="ann@example.com", parents=("parent",)),
}


@pytest.mark.parametrize("token", TOKENS)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER], ids=["read", "write"])
def test_the_gate_refuses_a_restricted_namespace_the_claim_does_not_name_as_a_missing_one(
    world: _World, monkeypatch: pytest.MonkeyPatch, token: str, role: Role
) -> None:
    """HTTP answers a refused call with the gate's message (403 `detail.message`): a token
    whose claim does not name the restricted namespace gets the words a name that does not
    exist gets."""
    from server.auth.authz import check_authorized

    _no_creator_checks(monkeypatch)
    world.rows[HIDDEN] = _row("open")

    async def check(name: str) -> None:
        await check_authorized(TOKENS[token], role, ORG, name)

    def refusal(name: str) -> tuple[str, str]:
        with pytest.raises(PermissionError) as refused:
            asyncio.run(check(name))
        return type(refused.value).__name__, str(refused.value).replace(name, "<namespace>")

    assert refusal(HIDDEN) == refusal("code-nothere")
