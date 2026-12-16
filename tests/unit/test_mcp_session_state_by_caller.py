"""Over MCP what a server process keeps for a session id is kept for the caller and the id
together: the agent its client's name gave it, whether the reading rule of `loom_search`
was sent, and a claimed run's check.

The caller of a request is its token's org and subject; every request with no token is one
caller. The same session id under a token of another org or subject is another session,
served as any new one: its `initialize` is answered with the id echoed and names the agent
of its own later calls, its `DELETE /mcp` drops its own kept agent, and its searches use up
its own reading rule. A session whose calls come from another caller than its `initialize`
reads no kept agent: it writes as the agent a server-assigned id names, else as the default
agent."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core.ratelimit import CallerCharge
from server.operations import registry
from server.operations.base import Operation, Role
from server.settings import settings
from server.transport import mcp, mcp_auth, mcp_call, mcp_identity, mcp_runs, mcp_tools
from server.transport.lean_results import SINGLE_CHANNEL_AGENTS, STRUCTURED_POINTER
from server.transport.mcp_config import _DEFAULT_MCP_AGENT
from tests.unit.nesting_transports import probe, tool, wire
from tests.unit.principals import principal
from tests.unit.test_loom_search_mcp_render import _make_harness

_TRANSPORT = Path(mcp.__file__).parent
# A made-up client and the agent its name gives a session.
_CLIENT, _AGENT = "Canary Client", "canary-client"
# A client whose answers carry a pointer in place of the result's text block.
_SINGLE = sorted(SINGLE_CHANNEL_AGENTS)[0]
# A session id its client chose: it names no agent.
_CHOSEN = "canary-session"
_RESULT = '{"ran": true}'


def _token(subject: str, org: str = "o", token_id: str = "t1") -> AuthInfo:
    return principal(
        Role.WRITER, org=org, namespaces=("n", "team", "alice"), subject=subject, token_id=token_id
    )


# Bearer -> the token it verifies as. "" is a request with no token.
_TOKENS = {
    "alice": _token("alice"),
    "alice-second-token": _token("alice", token_id="t2"),
    "bob": _token("bob"),
    "carol": _token("carol", org="*"),
    "alice-of-p": _token("alice", org="p"),
}
# The second caller of a session id, by what sets it apart from `alice` of org `o`.
_SECOND = {
    "another-subject": "bob",
    "token-of-every-org": "carol",
    "same-subject-of-another-org": "alice-of-p",
    "no-token": "",
}
_WITH_TOKEN = [kind for kind, bearer in _SECOND.items() if bearer]


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    ran: bool = True


async def _verify(request: Any) -> AuthInfo | None:
    bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
    return _TOKENS[bearer] if bearer else None


def _headers(bearer: str, session: str | None) -> dict[str, str]:
    sent = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    return {**sent, "Mcp-Session-Id": session} if session else sent


def _initialize(client: TestClient, bearer: str, name: str, session: str | None) -> Any:
    """An `initialize` naming the client `name`: the HTTP response."""
    params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": name}}
    frame = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    return client.post("/mcp", json=frame, headers=_headers(bearer, session))


def _call(client: TestClient, bearer: str, session: str, name: str, arguments: Any) -> str:
    """A `tools/call` that succeeds: the text block of its answer."""
    params = {"name": name, "arguments": arguments}
    frame = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    result = client.post("/mcp", json=frame, headers=_headers(bearer, session)).json()["result"]
    assert result["isError"] is False, result
    return str(result["content"][0]["text"])


def _charged(name: str, _auth: Any, _args: Any) -> CallerCharge:
    return CallerCharge(None, None, name, "", None)


@dataclass
class _Sessions:
    """`/mcp` around a probe write, with the caller and agent each write was filed under
    and the session and subject each session end closed."""

    client: TestClient
    op: Operation
    filed: list[tuple[str, str]]
    closed: list[tuple[Any, str]]

    def initialize(self, bearer: str, name: str, session: str | None = None) -> str:
        """An `initialize` that is answered: the session id the answer carries."""
        answer = _initialize(self.client, bearer, name, session)
        assert answer.status_code == 200 and "result" in answer.json()
        return str(answer.headers["mcp-session-id"])

    def write(self, bearer: str, session: str, **arguments: Any) -> tuple[str, str]:
        """A write naming no agent unless `arguments` do: the agent it was filed under
        and the text block of its answer."""
        org = _TOKENS[bearer].org if bearer else "o"
        named = {"org": "o" if org == "*" else org, "namespace": "n", "text": "t", **arguments}
        text = _call(self.client, bearer, session, tool(self.op), named)
        subject, agent = self.filed.pop()
        assert subject == (_TOKENS[bearer].subject if bearer else "-") and not self.filed
        return agent, text

    def end(self, bearer: str, session: str) -> Any:
        return self.client.delete("/mcp", headers=_headers(bearer, session)).json()


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> _Sessions:
    """A probe write behind `/mcp`, each bearer verified as its made-up token. A call's
    default agent is the one its session's client name gives, as in service."""
    filed: list[tuple[str, str]] = []
    closed: list[tuple[Any, str]] = []

    async def _run(inp: Any) -> _Out:
        filed.append((mcp_runs.subject_of(current_auth()), inp.agent))
        return _Out()

    async def _defaults(_auth: Any, client_name: str | None = None) -> dict[str, str]:
        agent = mcp_identity._client_name_to_agent(client_name)
        return {"org": "o", "namespace": "n", "agent": agent}

    async def _passed(_method: str, answer: Any, *_a: Any, **_k: Any) -> Any:
        return answer

    async def _may_read(_auth: Any, _org: str, _ns: str) -> tuple[bool, bool]:
        return True, False

    async def _closed(session_id: Any, _org: str, subject: str) -> bool:
        closed.append((session_id, subject))
        return False

    async def _no_instructions(*_a: Any, **_k: Any) -> str:
        return ""

    write = probe("test.session_write", _In, _Out, _run)
    client = wire(monkeypatch, [write]).http
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, write.name, write)
    monkeypatch.setattr(mcp, "_verify_bearer", _verify)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp, "_with_startup_recall", _passed)
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_instructions)
    monkeypatch.setattr(mcp_auth, "_may_read", _may_read)
    monkeypatch.setattr(mcp_runs, "close_session", _closed)
    monkeypatch.setattr("server.transport.gates.charge_call", _charged)
    return _Sessions(client, write, filed, closed)


def _no_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that runs without auth: every request is the one no-token caller."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)


def _started(sessions: _Sessions, bearer: str, assigned: bool) -> str:
    """A session `bearer` initialized as the made-up client, under an id the server
    assigned (which names the agent) or one the client chose."""
    session = sessions.initialize(bearer, _CLIENT, None if assigned else _CHOSEN)
    assert (session == _CHOSEN) is not assigned
    return session


@pytest.mark.parametrize("assigned", [False, True], ids=["chosen-id", "assigned-id"])
@pytest.mark.parametrize("second", list(_SECOND))
def test_a_session_writes_as_the_agent_its_own_caller_named(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch, second: str, assigned: bool
) -> None:
    """Another caller's `initialize` under the same id is answered as under an id nobody
    uses, with the id echoed, and names the agent of that caller's calls alone."""
    other = _SECOND[second]
    if not other:
        monkeypatch.setattr(settings, "mcp_auth_mode", "discovery_only")
    session = _started(sessions, "alice", assigned)
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    unused = _initialize(sessions.client, other, _SINGLE, "unused-session")

    answer = _initialize(sessions.client, other, _SINGLE, session)

    assert answer.headers["mcp-session-id"] == session
    assert (answer.status_code, answer.json()) == (200, unused.json())
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    if other:
        assert sessions.write(other, session) == (_SINGLE, STRUCTURED_POINTER)


@pytest.mark.parametrize("second", _WITH_TOKEN)
def test_a_session_end_drops_only_its_callers_state(sessions: _Sessions, second: str) -> None:
    other = _SECOND[second]
    session = _started(sessions, "alice", assigned=False)
    assert sessions.initialize(other, _SINGLE, session) == session

    assert sessions.end(other, session) == {"session_id": session, "run_closed": False}

    assert sessions.closed == [(session, _TOKENS[other].subject)]
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    assert sessions.write(other, session) == (_DEFAULT_MCP_AGENT, _RESULT)
    assert sessions.end("alice", session) == {"session_id": session, "run_closed": False}
    assert sessions.write("alice", session) == (_DEFAULT_MCP_AGENT, _RESULT)


@pytest.mark.parametrize("assigned", [False, True], ids=["chosen-id", "assigned-id"])
@pytest.mark.parametrize("first", ["no-token", "another-subject"])
def test_a_session_another_caller_initialized_reads_no_kept_agent(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch, first: str, assigned: bool
) -> None:
    """The calls of a session whose only `initialize` came from another caller take the
    agent a server-assigned id names, else the default agent, unless a call names one."""
    if not _SECOND[first]:
        monkeypatch.setattr(settings, "mcp_auth_mode", "discovery_only")
    session = _started(sessions, _SECOND[first], assigned)

    unnamed = _AGENT if assigned else _DEFAULT_MCP_AGENT
    assert sessions.write("alice", session) == (unnamed, _RESULT)
    assert sessions.write("alice", session, agent="named-agent") == ("named-agent", _RESULT)


def test_one_subject_on_two_tokens_shares_its_session(sessions: _Sessions) -> None:
    """Two tokens of one org and subject are one caller: one id is one session."""
    session = _started(sessions, "alice", assigned=False)
    assert sessions.write("alice-second-token", session) == (_AGENT, _RESULT)

    assert sessions.initialize("alice-second-token", _SINGLE, session) == session

    for bearer in ("alice", "alice-second-token"):
        assert sessions.write(bearer, session) == (_SINGLE, STRUCTURED_POINTER)


def test_with_no_token_one_session_id_is_one_session(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off every connection is the one no-token caller."""
    _no_auth(monkeypatch)
    session = _started(sessions, "", assigned=False)
    assert sessions.write("", session) == (_AGENT, _RESULT)

    assert sessions.initialize("", _SINGLE, session) == session

    assert sessions.write("", session) == (_SINGLE, STRUCTURED_POINTER)


# ---------------------------------------------------------------- the reading rule


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`loom_search` behind `/mcp` with every I/O edge stubbed and memory hits in each
    answer: what a search of `bearer` under `session` carries, the rule or its pointer."""
    _make_harness(monkeypatch)
    monkeypatch.setattr(mcp, "_verify_bearer", _verify)
    monkeypatch.setattr("server.transport.gates.charge_call", _charged)
    app = FastAPI()
    mcp.attach(app)
    client = TestClient(app)

    def _search(bearer: str, session: str) -> str:
        text = _call(client, bearer, session, "loom_search", {"query": "where do I go"})
        rule = "How to read the memories below:" in text
        assert rule is not (mcp_tools.READER_RULE_POINTER.strip() in text)
        return "rule" if rule else "pointer"

    return _search


@pytest.mark.parametrize("second", ["another-subject", "token-of-every-org"])
def test_the_reading_rule_is_sent_once_to_each_caller_of_a_session_id(
    searches: Any, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    other = _SECOND[second]

    assert searches(other, _CHOSEN) == "rule"
    assert searches("alice", _CHOSEN) == "rule"
    assert searches(other, _CHOSEN) == "pointer"
    assert searches("alice", _CHOSEN) == "pointer"
    assert searches("alice-second-token", _CHOSEN) == "pointer"
    assert searches("alice", "another-session") == "rule"


def test_with_no_token_the_reading_rule_is_sent_once_to_a_session_id(
    searches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_auth(monkeypatch)
    assert [searches("", _CHOSEN), searches("", _CHOSEN)] == ["rule", "pointer"]
    assert searches("", "another-session") == "rule"


# ---------------------------------------------------------------- how the caches are keyed

# The caches that hold a session's state: the key of each names the caller's session.
_BY_CALLER_SESSION = {"_MCP_AGENT_BY_SESSION", "_INSTRUCTED", "_CLAIMED"}
# The transport's other caches, and why the key of each needs no caller's session.
_NOT_BY_SESSION = {
    "_RUNS": "keyed by the run id, a hash of the org, the subject and the session id",
    "_BEGIN_FAILED_AT": "keyed by the run id, as _RUNS is",
    "_RECALLED": "keyed by the token and the workspace: it holds no session id",
    "_BUDGET_WINDOWS": "keyed by the op and its tenant: it holds no session id",
}


def _caches_of(tree: ast.Module) -> dict[str, str]:
    """Each module-level `TtlCache` of a module: its name and its annotation, empty for
    a cache declared without one."""
    found: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign | ast.AnnAssign):
            continue
        built = node.value
        if not isinstance(built, ast.Call) or getattr(built.func, "id", "") != "TtlCache":
            continue
        target = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
        annotation = node.annotation if isinstance(node, ast.AnnAssign) else None
        found[ast.unparse(target)] = ast.unparse(annotation) if annotation else ""
    return found


def _module_caches() -> dict[str, str]:
    """Each module-level `TtlCache` of the transport package: its name and its annotation."""
    found: dict[str, str] = {}
    for path in sorted(_TRANSPORT.glob("*.py")):
        found.update(_caches_of(ast.parse(path.read_text(encoding="utf-8"))))
    return found


def test_the_census_finds_a_cache_however_it_is_declared() -> None:
    """A cache is found by the call that builds it, so one declared `Final[...]` or
    with no annotation is in the census too."""
    source = (
        "_PLAIN: TtlCache[CallerSession, str] = TtlCache(name='a', ttl_s=1)\n"
        "_FINAL: Final[TtlCache[str, str]] = TtlCache(name='b', ttl_s=1)\n"
        "_BARE = TtlCache(name='c', ttl_s=1)\n"
        "_NO_CACHE: dict[str, str] = {}\n"
        "_DECLARED: TtlCache[str, str]\n"
    )
    assert _caches_of(ast.parse(source)) == {
        "_PLAIN": "TtlCache[CallerSession, str]",
        "_FINAL": "Final[TtlCache[str, str]]",
        "_BARE": "",
    }


def test_every_transport_cache_of_a_session_is_keyed_by_its_caller() -> None:
    """Each module-level cache of the transport is listed here by how it is keyed: by the
    caller's session, or with the reason it needs none. A session id is the client's
    choice, so what the transport keeps for one it keeps for the id's caller."""
    caches = _module_caches()
    assert set(caches) == _BY_CALLER_SESSION | set(_NOT_BY_SESSION)
    unkeyed = {name for name in _BY_CALLER_SESSION if "CallerSession" not in caches[name]}
    assert not unkeyed, f"keyed by something other than the caller's session: {unkeyed}"


class _Builds(ast.NodeVisitor):
    """The functions that call `CallerSession(...)`."""

    def __init__(self) -> None:
        self.scope, self.found = ["<module>"], list[str]()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        if ast.unparse(node.func).split(".")[-1] == "CallerSession":
            self.found.append(self.scope[-1])
        self.generic_visit(node)


def test_one_function_builds_a_callers_session() -> None:
    """`mcp_runs.caller_session` is the one place a `CallerSession` is built: the token's
    own org and subject, `-` each with no token, and the id, empty when none is named."""
    built: list[tuple[str, str]] = []
    server = _TRANSPORT.parent
    for path in sorted(server.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "CallerSession(" not in source:
            continue
        visitor = _Builds()
        visitor.visit(ast.parse(source))
        built.extend((path.relative_to(server).as_posix(), name) for name in visitor.found)
    assert built == [("transport/mcp_runs.py", "caller_session")]
    assert mcp_runs.caller_session(None, None) == ("-", "-", "")
    assert mcp_runs.caller_session(_TOKENS["alice"], "s") == ("o", "alice", "s")
    assert mcp_runs.caller_session(_TOKENS["carol"], "s") == ("*", "carol", "s")
    assert mcp_runs.caller_session(_TOKENS["alice-of-p"], "s") == ("p", "alice", "s")
