"""A code call that names no namespace is told which code namespaces its caller reads.

On a deployment that sets no default code namespace, a scoped token's call is refused by
the gate (400 IDENTITY_INCOMPLETE) and any other caller's by the handler (422
VALIDATION_FAILED). Both transports answer the same message and the same `namespaces`:
the entries of the org the call acts in that `code.repos` lists to the caller as
readable, sorted, at most `NAMESPACES_NAMED`. A caller that reads none is pointed to
`code.repos`, and the refusal of any other operation is unchanged. The ops, the tokens
and the gate are the real ones; ClickHouse is a fake that holds no grant.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.jwt import mint_token, verify_token
from server.code.api.models_repos import CodeReposInput
from server.code.app import repos as listing
from server.code.app.common import (
    NAMESPACES_NAMED,
    NoCodeNamespaceError,
    name_a_namespace,
    resolve_code_identity,
)
from server.code.domain.index import repos
from server.core.errors import (
    IdentityIncompleteError,
    ValidationError,
    error_help_link,
    register_exception_handler,
)
from server.operations.base import Operation
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates, mcp_call, mcp_outcome
from server.transport import http as http_mod
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

ORG = "acme"
CODE_OP = "code.search"
SEARCH = {"query": "parse a record"}
# An op outside the code plane whose namespace is optional.
OTHER_OP = "agents.connected"
# The two refusals as they read with no name added.
SCOPED = (
    "scoped token requires org and namespace in the request body (the token's authority "
    "is per-namespace and cannot be applied without knowing which namespace the request "
    "targets)"
)
NO_DEFAULT = "no code namespace given and this deployment sets no default (LOOM_CODE_NAMESPACE)"
SEE_CODE_REPOS = "name the code namespace to read (code.repos lists them)"
# The listing's directory read, which only a refused call makes.
DIRECTORY_READ = "toString(join_policy) AS join_policy"


def _entry(namespace: str, org: str = ORG, **fields: Any) -> repos.RepoConfig:
    return repo_config(
        org=org, namespace=namespace, repo=f"Acme/{namespace}", git_branch="main", **fields
    )


# Out of order, with a restricted entry and one of another org.
ENTRIES = [
    _entry("code-b"),
    _entry("code-a"),
    _entry("code-c"),
    _entry("code-sealed", classification="restricted"),
    _entry("code-z", org="elsewhere"),
]


class Served:
    """`code.search` and one op outside the code plane on both transports, over `entries`
    (a test may add to them), on a deployment with no default code namespace."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch = monkeypatch
        self.entries = list(ENTRIES)
        monkeypatch.setattr(repos, "configured_repos", lambda: list(self.entries))
        monkeypatch.setattr(settings, "code_self_service_enabled", False)
        monkeypatch.setattr(settings, "code_org", ORG)
        monkeypatch.setattr(settings, "code_namespace", "")
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        self.ch = RecordingCH(strict=False)
        self.ch.install(monkeypatch)

        async def no_defaults(auth: Any, client_name: str | None = None) -> None:
            return None

        monkeypatch.setattr(mcp_call, "_caller_defaults", no_defaults)
        monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
        monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
        monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
        self.serve(OPERATIONS_BY_NAME[CODE_OP], OPERATIONS_BY_NAME[OTHER_OP])

    def serve(self, *ops: Operation) -> None:
        """Both transports over `ops`."""
        self._patch.setattr(http_mod, "ALL_OPERATIONS", list(ops))
        for op in ops:
            self._patch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
        app = FastAPI()
        register_exception_handler(app)
        app.include_router(http_mod.build_router())
        self.http = TestClient(app, raise_server_exceptions=False)

    def post(self, op: str, body: dict[str, Any], credential: str | None) -> Any:
        headers = {"Authorization": f"Bearer {credential}"} if credential else {}
        return self.http.post(f"/v1/{op}", json=body, headers=headers)

    def tool(self, op: str, body: dict[str, Any], credential: str | None) -> dict[str, Any]:
        params = {"name": OPERATIONS_BY_NAME[op].mcp_tool_name, "arguments": dict(body)}
        auth = verify_token(credential) if credential else None
        return asyncio.run(mcp_call._call_tool(1, params, auth=auth))

    def refused(
        self, kind: str, op: str, body: dict[str, Any], credential: str | None
    ) -> tuple[int | None, dict[str, Any]]:
        """One refused call on `kind`, read alike on both: HTTP's status and `detail`
        without the envelope's `category` and `retryable`, or the `status` MCP's
        `structuredContent` carries (None when it has none) and the rest of it."""
        if kind == "http":
            r = self.post(op, body, credential)
            detail = dict(r.json()["detail"])
            assert r.headers["link"] == error_help_link(detail["code"])
            assert "category" in detail and detail.pop("retryable") is False
            del detail["category"]
            return r.status_code, detail
        result = self.tool(op, body, credential)["result"]
        assert result["isError"] is True, result
        answer = dict(result["structuredContent"])
        if "message" in answer:  # the text block says it too
            assert result["content"][0]["text"] == f"{answer['code']}: {answer['message']}"
        return answer.pop("status", None), answer


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Served:
    return Served(monkeypatch)


def scoped(*namespaces: str, org: str = ORG) -> str:
    """A token whose authority is per namespace: viewer on each of `namespaces`."""
    roles = dict.fromkeys(namespaces, "viewer")
    return mint_token(
        "sa:reader", org, namespaces=list(namespaces), roles=[], ns_roles=roles, ttl_seconds=300
    )


def flat(*namespaces: str, org: str = ORG) -> str:
    """A token with one role for every namespace its claim names."""
    return mint_token("reader", org, namespaces=list(namespaces), roles=["viewer"], ttl_seconds=300)


Token = Callable[..., str]
TRANSPORTS = pytest.mark.parametrize("kind", ["http", "mcp"])
TOKENS = pytest.mark.parametrize("token", [scoped, flat], ids=["scoped", "flat"])
# What each kind of token is answered: the gate's refusal, or the handler's.
ANSWERS: dict[Token, tuple[int, str, str]] = {
    scoped: (400, "IDENTITY_INCOMPLETE", SCOPED),
    flat: (422, "VALIDATION_FAILED", NO_DEFAULT),
}


@TRANSPORTS
@TOKENS
def test_the_refusal_names_the_code_namespaces_the_caller_reads(
    served: Served, kind: str, token: Token
) -> None:
    """Two of the org's entries are in the token's claim and one is not: the two are
    named, sorted, in the message and in the body, and the third is nowhere in it."""
    status, code, lead = ANSWERS[token]
    got, body = served.refused(kind, CODE_OP, SEARCH, token("code-b", "code-a", "notes"))
    assert got == status
    assert body == {
        "code": code,
        "message": f"{lead}; name one of the code namespaces you can read: code-a, code-b",
        "namespaces": ["code-a", "code-b"],
    }
    assert "code-c" not in json.dumps(body)


@TOKENS
def test_over_http_the_refusal_keeps_its_status_and_its_envelope(
    served: Served, token: Token
) -> None:
    status, code, lead = ANSWERS[token]
    r = served.post(CODE_OP, SEARCH, token("code-a"))
    assert r.status_code == status
    assert r.json() == {
        "detail": {
            "code": code,
            "message": f"{lead}; name one of the code namespaces you can read: code-a",
            "namespaces": ["code-a"],
            "category": "input",
            "retryable": False,
        }
    }


@TRANSPORTS
@pytest.mark.parametrize(
    ("token", "claim", "readable"),
    [
        (scoped, ("code-a",), ["code-a"]),
        (flat, ("code-a",), ["code-a"]),
        # A claim over every namespace reads the org's standard entries. The restricted
        # one needs a token that names it, and a grant.
        (flat, ("*",), ["code-a", "code-b", "code-c"]),
        (flat, ("*", "code-sealed"), ["code-a", "code-b", "code-c"]),
    ],
    ids=["scoped", "flat", "every namespace", "a restricted one named with no grant"],
)
def test_an_entry_the_caller_cannot_read_is_never_named(
    served: Served, kind: str, token: Token, claim: tuple[str, ...], readable: list[str]
) -> None:
    """Not the entry outside the claim, not a restricted one, not another org's."""
    _, body = served.refused(kind, CODE_OP, SEARCH, token(*claim))
    assert body["namespaces"] == readable
    said = json.dumps(body)
    for entry in served.entries:
        assert (entry.namespace in said) == (entry.namespace in readable), entry.namespace


@TOKENS
def test_the_names_are_the_entries_code_repos_lists_as_readable(
    served: Served, token: Token
) -> None:
    """With a directory row for each entry, `code.repos` lists the one outside the
    caller's claim request-only. The refusal names its readable rows and not that one."""
    rows = [
        {
            "org": e.org,
            "namespace": e.namespace,
            "visibility": "private",
            "requires_approval": False,
            "kind": "code",
            "join_policy": "open",
            "classification": e.classification,
        }
        for e in served.entries
    ]
    served.ch.on(DIRECTORY_READ, rows)
    credential = token("code-a", "code-b")
    with acting_as(verify_token(credential)):
        listed = asyncio.run(listing.handle_code_repos(CodeReposInput(org=ORG))).repos
    by_name = {r.namespace: r.readable for r in listed}
    assert by_name == {"code-a": True, "code-b": True, "code-c": False}
    _, body = served.refused("http", CODE_OP, SEARCH, credential)
    assert body["namespaces"] == ["code-a", "code-b"]


@TRANSPORTS
@TOKENS
def test_a_caller_that_reads_none_is_pointed_to_code_repos(
    served: Served, kind: str, token: Token
) -> None:
    """No name, and no other new word: the handler's refusal reads as it always did."""
    status, code, lead = ANSWERS[token]
    got, body = served.refused(kind, CODE_OP, SEARCH, token("notes"))
    assert got == status
    assert body == {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}", "namespaces": []}


@TRANSPORTS
def test_an_operation_outside_the_code_plane_is_refused_as_before(
    served: Served, kind: str
) -> None:
    """The gate's refusal of a scoped token that names no namespace on any other op: the
    whole answer, byte for byte."""
    credential = scoped("code-a", "code-b")
    if kind == "http":
        r = served.post(OTHER_OP, {"org": ORG}, credential)
        detail = {"code": "IDENTITY_INCOMPLETE", "message": SCOPED}
        detail |= {"category": "input", "retryable": False}
        assert r.status_code == 400
        assert r.content == json.dumps({"detail": detail}, separators=(",", ":")).encode()
        assert r.headers["link"] == error_help_link("IDENTITY_INCOMPLETE")
    else:
        assert served.tool(OTHER_OP, {"org": ORG}, credential) == {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": f"IDENTITY_INCOMPLETE: {SCOPED}"}],
                "isError": True,
                "structuredContent": {
                    "code": "IDENTITY_INCOMPLETE",
                    "message": SCOPED,
                    "status": 400,
                },
            },
        }
    assert not served.ch.statements(DIRECTORY_READ)


@TRANSPORTS
def test_the_code_planes_refusal_from_another_ops_handler_names_none(
    served: Served, kind: str
) -> None:
    """Only a code op is told the names: the same refusal leaving the handler of any other
    op is answered as raised, and nothing is read for it."""
    other = OPERATIONS_BY_NAME[OTHER_OP]

    async def refusing(inp: Any) -> Any:
        raise NoCodeNamespaceError(ORG)

    served.serve(dataclasses.replace(other, handler=refusing))
    status, body = served.refused(kind, OTHER_OP, {"org": ORG}, flat("code-a", "code-b"))
    assert status == 422
    assert body == {
        "code": "VALIDATION_FAILED",
        "message": f"{NO_DEFAULT}; {SEE_CODE_REPOS}",
        "namespaces": [],
    }
    assert not served.ch.statements(DIRECTORY_READ)


@TRANSPORTS
@TOKENS
def test_a_token_of_another_org_learns_no_name(served: Served, kind: str, token: Token) -> None:
    """It may not act in the org at all, which the gate answers before any namespace."""
    body = {**SEARCH, "org": ORG}
    _, answer = served.refused(kind, CODE_OP, body, token("code-a", org="elsewhere"))
    assert answer["code"] == "AUTH_INSUFFICIENT"
    assert "code-" not in json.dumps(answer)


@TRANSPORTS
def test_with_auth_off_every_entry_of_the_org_is_named_as_code_repos_lists_them(
    served: Served, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    status, body = served.refused(kind, CODE_OP, SEARCH, None)
    assert (status, body["code"]) == (422, "VALIDATION_FAILED")
    assert body["namespaces"] == ["code-a", "code-b", "code-c", "code-sealed"]


@TRANSPORTS
@TOKENS
def test_a_long_list_names_the_first_twenty_and_counts_the_rest(
    served: Served, kind: str, token: Token
) -> None:
    names = [f"code-r{i:02d}" for i in range(NAMESPACES_NAMED + 3)]
    served.entries.extend(_entry(n) for n in reversed(names))
    _, body = served.refused(kind, CODE_OP, SEARCH, token(*names))
    assert body["namespaces"] == names[:NAMESPACES_NAMED]
    assert body["message"].endswith(
        f"you can read: {', '.join(names[:NAMESPACES_NAMED])} and 3 more; code.repos lists them"
    )
    assert not any(n in body["message"] for n in names[NAMESPACES_NAMED:])


def test_twenty_names_are_all_named_and_the_next_is_counted() -> None:
    names = [f"code-{i:02d}" for i in range(NAMESPACES_NAMED + 1)]
    assert NAMESPACES_NAMED == 20
    assert name_a_namespace(names[:-1]) == (
        f"name one of the code namespaces you can read: {', '.join(names[:-1])}"
    )
    assert name_a_namespace(names) == (
        f"{name_a_namespace(names[:-1])} and 1 more; code.repos lists them"
    )
    assert name_a_namespace([]) == name_a_namespace() == SEE_CODE_REPOS


@TRANSPORTS
@TOKENS
def test_the_names_are_read_only_once_a_call_is_refused(
    served: Served, kind: str, token: Token, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that names its namespace is served without the listing's reads; the same
    caller's call that names none makes them once."""
    op = OPERATIONS_BY_NAME[CODE_OP]
    asked: list[str] = []
    read = listing.readable_namespaces

    async def counted(auth: Any, org: str) -> list[str]:
        asked.append(org)
        return await read(auth, org)

    async def answered(inp: Any) -> Any:  # the handler, up to where it reads its index
        resolve_code_identity(inp.org, inp.namespace)
        return op.output_model(results=[], route="hybrid")

    monkeypatch.setattr(listing, "readable_namespaces", counted)
    served.serve(dataclasses.replace(op, handler=answered))
    credential = token("code-a")
    named = {**SEARCH, "namespace": "code-a"}
    if kind == "http":
        assert served.post(CODE_OP, named, credential).status_code == 200
    else:
        assert served.tool(CODE_OP, named, credential)["result"]["isError"] is False
    assert asked == [] and not served.ch.statements(DIRECTORY_READ)
    served.refused(kind, CODE_OP, SEARCH, credential)
    assert asked == [ORG] and len(served.ch.statements(DIRECTORY_READ)) == 1


@TRANSPORTS
@TOKENS
def test_names_that_cannot_be_read_leave_the_refusal_pointing_to_code_repos(
    served: Served, kind: str, token: Token, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry not read yet answers the listing 503. The caller named no namespace
    either way, so it is still told to name one, with none named."""
    status, code, lead = ANSWERS[token]

    def unread() -> list[Any]:
        raise repos.RegistryUnread("the self-service repository registry is not read yet")

    monkeypatch.setattr(repos, "configured_repos", unread)
    got, body = served.refused(kind, CODE_OP, SEARCH, token("code-a"))
    assert got == status
    assert body == {"code": code, "message": f"{lead}; {SEE_CODE_REPOS}", "namespaces": []}


@pytest.mark.parametrize(
    ("op", "org", "code_org"),
    [
        # It takes no namespace, so naming one is no remedy.
        ("code.repo.remote_branches", ORG, ORG),
        # The call acts in no org, where no entry is the caller's to read.
        (CODE_OP, "*", ""),
    ],
    ids=["an op that takes no namespace", "a call in no org"],
)
def test_a_code_refusal_that_naming_a_namespace_would_not_lift_is_left_as_it_was(
    served: Served, monkeypatch: pytest.MonkeyPatch, op: str, org: str, code_org: str
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", nothing)
    monkeypatch.setattr(settings, "code_org", code_org)
    auth = principal(org=org, namespaces=("code-a",), ns_roles=(("code-a", "viewer"),))
    operation = OPERATIONS_BY_NAME[op]
    target = gates.authz_target(operation, org="", namespace="", auth=auth)
    with pytest.raises(IdentityIncompleteError) as e:
        asyncio.run(gates.authorize(operation, auth, target, transport="http"))
    assert e.value.to_detail() == {"code": "IDENTITY_INCOMPLETE", "message": SCOPED}
    assert not served.ch.statements(DIRECTORY_READ)


def test_the_handlers_refusal_names_none_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside a transport nobody reads the caller's namespaces: the refusal is a
    VALIDATION_FAILED in the words it had, with an empty list. A call with no org is
    refused as it was, and takes no list."""
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "")
    with pytest.raises(NoCodeNamespaceError) as e:
        resolve_code_identity("", "")
    assert isinstance(e.value, ValidationError) and e.value.org == ORG
    assert (e.value.code, e.value.status_code) == ("VALIDATION_FAILED", 422)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": f"{NO_DEFAULT}; {SEE_CODE_REPOS}",
        "namespaces": [],
    }
    assert resolve_code_identity("", "code-a") == (ORG, "code-a")
    monkeypatch.setattr(settings, "code_org", "")
    for namespace, missing in (("", "org and namespace"), ("code-a", "org")):
        with pytest.raises(ValidationError) as plain:
            resolve_code_identity("", namespace)
        assert not isinstance(plain.value, NoCodeNamespaceError)
        assert plain.value.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": (
                f"no code {missing} given and this deployment sets no default "
                f"(LOOM_CODE_ORG); {SEE_CODE_REPOS}"
            ),
        }


def test_the_listing_decides_the_names_and_keeps_to_one_org(served: Served) -> None:
    """A token over every org reads each org's standard entries; the names a refusal
    gives are those of the org the call acts in."""
    auth = principal("viewer", org="*", namespaces=("*",))
    assert asyncio.run(listing.readable_namespaces(auth, ORG)) == ["code-a", "code-b", "code-c"]
    assert asyncio.run(listing.readable_namespaces(auth, "elsewhere")) == ["code-z"]
    assert asyncio.run(listing.readable_namespaces(auth, "nowhere")) == []


# The directory keys of each org's entries, in the order they are configured.
KEYS = {
    ORG: [(ORG, "code-b"), (ORG, "code-a"), (ORG, "code-c"), (ORG, "code-sealed")],
    "elsewhere": [("elsewhere", "code-z")],
    "nowhere": [],
}


@pytest.mark.parametrize("org", KEYS)
def test_the_directory_is_read_for_the_entries_of_one_org_only(served: Served, org: str) -> None:
    """Two orgs have entries and the token reaches both. Reading one org's names sends
    that org's entries as the `keys` of the directory read and of every other statement
    that takes keys, and no parameter of any statement holds another org or its entry.
    An org with no entry is read with no statement."""
    auth = principal("viewer", org="*", namespaces=("*",))
    names = asyncio.run(listing.readable_namespaces(auth, org))
    assert names == sorted(ns for _, ns in KEYS[org] if ns != "code-sealed")
    if not KEYS[org]:
        assert served.ch.calls == []
        return
    (read,) = served.ch.statements(DIRECTORY_READ)
    assert read.params["keys"] == KEYS[org]
    keyed = [s.params["keys"] for s in served.ch.calls if "keys" in s.params]
    assert len(keyed) > 1 and all(keys == KEYS[org] for keys in keyed)
    sent = repr([s.params for s in served.ch.calls])
    for other in KEYS.keys() - {org}:
        assert other not in sent and not any(ns in sent for _, ns in KEYS[other])


@TRANSPORTS
@TOKENS
def test_a_refusal_reads_the_directory_for_the_calls_org_only(
    served: Served, kind: str, token: Token
) -> None:
    """The refused call acts in one org: it is told that org's names, and the one
    directory read it makes names that org's entries alone."""
    _, body = served.refused(kind, CODE_OP, SEARCH, token("code-a", "code-b"))
    assert body["namespaces"] == ["code-a", "code-b"]
    (read,) = served.ch.statements(DIRECTORY_READ)
    assert read.params["keys"] == KEYS[ORG]
    sent = repr([s.params for s in served.ch.calls])
    assert "elsewhere" not in sent and "code-z" not in sent
