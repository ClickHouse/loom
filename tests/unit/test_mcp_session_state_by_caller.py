"""Over MCP the agent a session's client name gave it and whether the reading rule of
`loom_search` was sent are kept for the caller and the session id together; the check of a
claimed run is kept for them too (`test_mcp_claimed_run.py`).

The caller of a request is its token's org claim, its subject and the end user the token
is pinned to (`read_user_id`); every request with no verified token is one caller. Under
the same session id a token of another org claim or subject, or one pinned to another end
user, has its own of each, as under an id nobody used: its `initialize` is answered with
the id echoed and names the agent of its own later calls, its `DELETE /mcp` drops its own
kept agent and reading-rule mark, and its searches use up its own reading rule. A session
whose calls come from another caller than its `initialize` reads no kept agent: it writes
as the agent a server-assigned id names, else as the default agent."""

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
from server.identity.domain import read_scope
from server.operations import registry
from server.operations.base import Operation, Role
from server.settings import settings
from server.transport import mcp, mcp_auth, mcp_call, mcp_identity, mcp_runs, mcp_tools
from server.transport.lean_results import SINGLE_CHANNEL_AGENTS, STRUCTURED_POINTER
from server.transport.mcp_config import _DEFAULT_MCP_AGENT
from tests.unit.nesting_transports import probe, tool, wire
from tests.unit.principals import principal
from tests.unit.test_loom_search_mcp_render import ORG, _make_harness

_TRANSPORT = Path(mcp.__file__).parent
# A made-up client and the agent its name gives a session.
_CLIENT, _AGENT = "Canary Client", "canary-client"
# A client whose answers carry a pointer in place of the result's text block.
_SINGLE = sorted(SINGLE_CHANNEL_AGENTS)[0]
# A session id its client chose: it names no agent.
_CHOSEN = "canary-session"
_RESULT = '{"ran": true}'


def _token(subject: str, org: str = "o", token_id: str = "t1", **claims: str) -> AuthInfo:
    return principal(
        Role.WRITER,
        org=org,
        namespaces=("n", "team", "alice"),
        subject=subject,
        token_id=token_id,
        **claims,
    )


# Bearer -> the token it verifies as. "" is a request with no token.
_TOKENS = {
    "alice": _token("alice"),
    "alice-second-token": _token("alice", token_id="t2"),
    "bob": _token("bob"),
    "alice-of-every-org": _token("alice", org="*"),
    "alice-of-p": _token("alice", org="p"),
    "alice-pinned-to-u1": _token("alice", read_user_id="u1"),
    "alice-pinned-to-u2": _token("alice", read_user_id="u2"),
}
# Two tokens of subject `alice` in org `o`, each pinned to one end user.
_U1, _U2 = "alice-pinned-to-u1", "alice-pinned-to-u2"
# The second caller of a session id, by what sets it apart from `alice` of org `o`. The
# token of every org acts in org `o` here (the sign-up org), as `alice` of org `o` does: its
# org claim alone sets the two apart.
_SECOND = {
    "another-subject": "bob",
    "token-of-every-org": "alice-of-every-org",
    "same-subject-of-another-org": "alice-of-p",
    "same-subject-pinned-to-a-user": _U1,
    "no-token": "",
}
# The org each of them acts in, which its `DELETE /mcp` closes a run in: none for a request
# with no token on a deployment with auth.
_ACTS_IN = {
    "another-subject": "o",
    "token-of-every-org": "o",
    "same-subject-of-another-org": "p",
    "same-subject-pinned-to-a-user": "o",
    "no-token": "",
}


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


def _acting_in_o(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auth on, and `o` the org a token of every org acts in."""
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "self_signup_org", "o")


def _second_caller(monkeypatch: pytest.MonkeyPatch, kind: str, mode: str = "open") -> str:
    """The bearer of the second caller `kind`; for the one with no token, `mcp_auth_mode`
    is `mode`: `open` serves its calls and its session end, `discovery_only` its
    `initialize` alone."""
    if not _SECOND[kind]:
        monkeypatch.setattr(settings, "mcp_auth_mode", mode)
    return _SECOND[kind]


@dataclass
class _Sessions:
    """`/mcp` around a probe write, with the caller and agent each write was filed under
    and the session, org, subject and pinned end user each session end closed."""

    client: TestClient
    op: Operation
    filed: list[tuple[str, str]]
    closed: list[tuple[Any, str, str, str]]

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
    default agent is the one its session's client name gives, as in service. A token
    pinned to an end user may call the probe."""
    filed: list[tuple[str, str]] = []
    closed: list[tuple[Any, str, str, str]] = []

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

    async def _closed(session_id: Any, org: str, subject: str, pinned_user: str) -> bool:
        closed.append((session_id, org, subject, pinned_user))
        return False

    async def _no_instructions(*_a: Any, **_k: Any) -> str:
        return ""

    write = probe("test.session_write", _In, _Out, _run)
    client = wire(monkeypatch, [write]).http
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, write.name, write)
    monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, write.name, "a probe: it reads no memory")
    monkeypatch.setattr(mcp, "_verify_bearer", _verify)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp, "_with_startup_recall", _passed)
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_instructions)
    monkeypatch.setattr(mcp_auth, "_may_read", _may_read)
    monkeypatch.setattr(mcp_runs, "close_session", _closed)
    monkeypatch.setattr("server.transport.gates.charge_call", _charged)
    _acting_in_o(monkeypatch)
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
    other = _second_caller(monkeypatch, second, "discovery_only")
    session = _started(sessions, "alice", assigned)
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    unused = _initialize(sessions.client, other, _SINGLE, "unused-session")

    answer = _initialize(sessions.client, other, _SINGLE, session)

    assert answer.headers["mcp-session-id"] == session
    assert (answer.status_code, answer.json()) == (200, unused.json())
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    if other:
        assert sessions.write(other, session) == (_SINGLE, STRUCTURED_POINTER)


@pytest.mark.parametrize("second", list(_SECOND))
def test_a_session_end_drops_only_its_callers_state(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """A `DELETE /mcp` closes the run of the org its caller acts in, of its subject and of
    the end user its token is pinned to, and drops that caller's kept agent alone, a caller
    with no token included where the mode serves one."""
    other = _second_caller(monkeypatch, second)
    session = _started(sessions, "alice", assigned=False)
    assert sessions.initialize(other, _SINGLE, session) == session
    assert sessions.write(other, session) == (_SINGLE, STRUCTURED_POINTER)

    assert sessions.end(other, session) == {"session_id": session, "run_closed": False}

    subject, pin = (_TOKENS[other].subject, _TOKENS[other].read_user_id) if other else ("-", "")
    assert sessions.closed == [(session, _ACTS_IN[second], subject, pin)]
    assert sessions.write("alice", session) == (_AGENT, _RESULT)
    assert sessions.write(other, session) == (_DEFAULT_MCP_AGENT, _RESULT)
    assert sessions.end("alice", session) == {"session_id": session, "run_closed": False}
    assert sessions.closed[1:] == [(session, "o", "alice", "")]
    assert sessions.write("alice", session) == (_DEFAULT_MCP_AGENT, _RESULT)


@pytest.mark.parametrize("assigned", [False, True], ids=["chosen-id", "assigned-id"])
@pytest.mark.parametrize("first", ["no-token", "another-subject", "same-subject-pinned-to-a-user"])
def test_a_session_another_caller_initialized_reads_no_kept_agent(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch, first: str, assigned: bool
) -> None:
    """The calls of a session whose only `initialize` came from another caller take the
    agent a server-assigned id names, else the default agent, unless a call names one."""
    session = _started(sessions, _second_caller(monkeypatch, first, "discovery_only"), assigned)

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


def test_two_end_users_of_one_subject_hold_two_sessions(sessions: _Sessions) -> None:
    """Two tokens of one subject pinned to two end users are two callers. Under one session
    id each writes as the agent its own `initialize` named, with its own answer shape, and
    one's `DELETE /mcp` closes its own run and leaves the other's kept agent. A key that
    holds no pin fails this at the first write after the second `initialize`."""
    session = _started(sessions, _U1, assigned=False)
    assert sessions.write(_U1, session) == (_AGENT, _RESULT)

    assert sessions.initialize(_U2, _SINGLE, session) == session

    assert sessions.write(_U1, session) == (_AGENT, _RESULT)
    assert sessions.write(_U2, session) == (_SINGLE, STRUCTURED_POINTER)
    assert sessions.end(_U2, session) == {"session_id": session, "run_closed": False}
    assert sessions.closed == [(session, "o", "alice", "u2")]
    assert sessions.write(_U1, session) == (_AGENT, _RESULT)
    assert sessions.write(_U2, session) == (_DEFAULT_MCP_AGENT, _RESULT)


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


@dataclass
class _Searches:
    """`loom_search` behind `/mcp`, each answer holding memory hits."""

    client: TestClient

    def __call__(self, bearer: str, session: str) -> str:
        """What a search of `bearer` under `session` carries: the rule or its pointer. A
        request with no token has no default org, so it names one."""
        arguments = {"query": "where do I go", **({} if bearer else {"org": ORG})}
        text = _call(self.client, bearer, session, "loom_search", arguments)
        rule = "How to read the memories below:" in text
        assert rule is not (mcp_tools.READER_RULE_POINTER.strip() in text)
        return "rule" if rule else "pointer"

    def end(self, bearer: str, session: str) -> Any:
        return self.client.delete("/mcp", headers=_headers(bearer, session)).json()


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> _Searches:
    """`loom_search` behind `/mcp` with every I/O edge stubbed, each bearer verified as its
    made-up token, on a deployment with auth."""

    async def _closed(*_a: Any) -> bool:
        return False

    _make_harness(monkeypatch)
    monkeypatch.setattr(mcp, "_verify_bearer", _verify)
    monkeypatch.setattr(mcp_runs, "close_session", _closed)
    monkeypatch.setattr("server.transport.gates.charge_call", _charged)
    _acting_in_o(monkeypatch)
    app = FastAPI()
    mcp.attach(app)
    return _Searches(TestClient(app))


@pytest.mark.parametrize("second", list(_SECOND))
def test_the_reading_rule_is_sent_once_to_each_caller_of_a_session_id(
    searches: _Searches, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    other = _second_caller(monkeypatch, second)

    assert searches(other, _CHOSEN) == "rule"
    assert searches("alice", _CHOSEN) == "rule"
    assert searches(other, _CHOSEN) == "pointer"
    assert searches("alice", _CHOSEN) == "pointer"
    assert searches("alice-second-token", _CHOSEN) == "pointer"
    assert searches("alice", "another-session") == "rule"


@pytest.mark.parametrize("second", list(_SECOND))
def test_a_session_end_drops_its_callers_reading_rule_mark(
    searches: _Searches, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """After a `DELETE /mcp` the caller's next search under the id carries the rule again,
    and another caller's mark under the same id is left."""
    other = _second_caller(monkeypatch, second)
    assert [searches("alice", _CHOSEN), searches(other, _CHOSEN)] == ["rule", "rule"]

    assert searches.end("alice", _CHOSEN) == {"session_id": _CHOSEN, "run_closed": False}

    assert searches(other, _CHOSEN) == "pointer"
    assert [searches("alice", _CHOSEN), searches("alice", _CHOSEN)] == ["rule", "pointer"]
    assert searches.end(other, _CHOSEN) == {"session_id": _CHOSEN, "run_closed": False}
    assert searches("alice", _CHOSEN) == "pointer"
    assert searches(other, _CHOSEN) == "rule"


def test_the_reading_rule_is_sent_once_to_each_end_user_of_a_subject(searches: _Searches) -> None:
    """Under one session id each of two end users of one subject is sent the reading rule
    once, and one's `DELETE /mcp` leaves the other's mark. A key that holds no pin fails
    this at the second end user's first search."""
    assert [searches(_U1, _CHOSEN), searches(_U2, _CHOSEN)] == ["rule", "rule"]
    assert [searches(_U1, _CHOSEN), searches(_U2, _CHOSEN)] == ["pointer", "pointer"]

    assert searches.end(_U2, _CHOSEN) == {"session_id": _CHOSEN, "run_closed": False}

    assert [searches(_U1, _CHOSEN), searches(_U2, _CHOSEN)] == ["pointer", "rule"]


def test_with_no_token_the_reading_rule_is_sent_once_to_a_session_id(
    searches: _Searches, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_auth(monkeypatch)
    assert [searches("", _CHOSEN), searches("", _CHOSEN)] == ["rule", "pointer"]
    assert searches("", "another-session") == "rule"


# ---------------------------------------------------------------- how the caches are keyed

# The caches that hold a session's state, each with its annotation: the key of each names
# the caller's session.
_BY_CALLER_SESSION = {
    "_MCP_AGENT_BY_SESSION": "TtlCache[CallerSession, str]",
    "_INSTRUCTED": "TtlCache[CallerSession, bool]",
    "_CLAIMED": "TtlCache[tuple[_mcp_runs.CallerSession, str, str, str], bool]",
}
# The transport's other caches, each with its annotation and why its key needs no caller's
# session.
_NOT_BY_SESSION = {
    "_RUNS": (
        "TtlCache[str, SessionRun]",
        "keyed by the run id, a hash of the org, the subject, the pinned end user and "
        "the session id",
    ),
    "_BEGIN_FAILED_AT": ("TtlCache[str, float]", "keyed by the run id, as _RUNS is"),
    "_RECALLED": (
        "TtlCache[tuple[str, str, str, str, str], bool]",
        "keyed by the token and the workspace: it holds no session id",
    ),
    "_BUDGET_WINDOWS": (
        "TtlCache[str, _Window]",
        "keyed by the op and its tenant: it holds no session id",
    ),
}


def _last_name(node: ast.expr) -> str:
    """The last name of what a call or a subscript names: `TtlCache` for `TtlCache`,
    `ttl_cache.TtlCache` and `TtlCache[str, str]`."""
    named = node.value if isinstance(node, ast.Subscript) else node
    return ast.unparse(named).split(".")[-1]


def _caches_of(tree: ast.AST) -> list[tuple[str, str]]:
    """Each `TtlCache` a module assigns to a name, however the call that builds it is
    spelled: the name and its annotation, empty for a cache declared without one."""
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign | ast.AnnAssign):
            continue
        built = node.value
        if not isinstance(built, ast.Call) or _last_name(built.func) != "TtlCache":
            continue
        target = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
        annotation = node.annotation if isinstance(node, ast.AnnAssign) else None
        found.append((ast.unparse(target), ast.unparse(annotation) if annotation else ""))
    return found


def _transport_caches() -> dict[str, str]:
    """Each `TtlCache` of the transport package, its subpackages included: its name and
    its annotation."""
    found: list[tuple[str, str]] = []
    for path in sorted(_TRANSPORT.rglob("*.py")):
        found.extend(_caches_of(ast.parse(path.read_text(encoding="utf-8"))))
    names = [name for name, _ in found]
    assert len(names) == len(set(names)), f"two caches of the transport share a name: {names}"
    return dict(found)


def _key_type(annotation: str) -> str:
    """The key type of a cache's annotation: `K` of `TtlCache[K, V]`, empty for a cache
    declared without one."""
    for node in ast.walk(ast.parse(annotation or "None", mode="eval")):
        if isinstance(node, ast.Subscript) and _last_name(node) == "TtlCache":
            assert isinstance(node.slice, ast.Tuple)
            return ast.unparse(node.slice.elts[0])
    return ""


def test_the_census_finds_a_cache_however_it_is_declared() -> None:
    """A cache is found by the call that builds it, so one declared `Final[...]`, one with
    no annotation, one built through its module's name and one a class holds are in the
    census too."""
    source = (
        "_PLAIN: TtlCache[CallerSession, str] = TtlCache(name='a', ttl_s=1)\n"
        "_FINAL: Final[TtlCache[str, str]] = TtlCache(name='b', ttl_s=1)\n"
        "_BARE = TtlCache(name='c', ttl_s=1)\n"
        "_BY_MODULE = ttl_cache.TtlCache(name='d', ttl_s=1)\n"
        "_TYPED = TtlCache[str, str](name='e', ttl_s=1)\n"
        "class Holder:\n"
        "    kept: TtlCache[str, bool] = core.ttl_cache.TtlCache(name='f', ttl_s=1)\n"
        "_NO_CACHE: dict[str, str] = {}\n"
        "_DECLARED: TtlCache[str, str]\n"
    )
    assert dict(_caches_of(ast.parse(source))) == {
        "_PLAIN": "TtlCache[CallerSession, str]",
        "_FINAL": "Final[TtlCache[str, str]]",
        "_BARE": "",
        "_BY_MODULE": "",
        "_TYPED": "",
        "kept": "TtlCache[str, bool]",
    }
    assert _key_type("Final[TtlCache[tuple[_mcp_runs.CallerSession, str], bool]]") == (
        "tuple[_mcp_runs.CallerSession, str]"
    )
    assert _key_type("TtlCache[str, CallerSession]") == "str" and _key_type("") == ""


def test_every_transport_cache_of_a_session_is_keyed_by_its_caller() -> None:
    """Each cache of the transport is listed here with its annotation, by how it is keyed:
    by the caller's session, or with the reason it needs none. A session id is the
    client's choice, so what the transport keeps for one it keeps for the id's caller. A
    cache that is not listed, or whose annotation is another than the listed one, fails."""
    listed = {name: annotation for name, (annotation, _why) in _NOT_BY_SESSION.items()}
    assert _transport_caches() == {**_BY_CALLER_SESSION, **listed}
    unkeyed = {
        name
        for name, annotation in _BY_CALLER_SESSION.items()
        if "CallerSession" not in _key_type(annotation)
    }
    assert not unkeyed, f"keyed by something other than the caller's session: {unkeyed}"


class _Keys(ast.NodeVisitor):
    """The functions of a module that build a `CallerSession` (a call of the class, of its
    `_make`, or of a `_replace`), and those that call `caller_session` with a constant, or
    with nothing, as the request's token."""

    def __init__(self) -> None:
        self.scope, self.built, self.constant = ["<module>"], list[str](), list[str]()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        called = ast.unparse(node.func).split(".")
        if called[-1] in ("CallerSession", "_replace") or called[-2:] == ["CallerSession", "_make"]:
            self.built.append(self.scope[-1])
        if called[-1] == "caller_session":
            named = [keyword.value for keyword in node.keywords if keyword.arg == "auth"]
            token = (node.args[:1] or named or [None])[0]
            if token is None or isinstance(token, ast.Constant):
                self.constant.append(self.scope[-1])
        self.generic_visit(node)


def _keys_of(source: str) -> _Keys:
    keys = _Keys()
    keys.visit(ast.parse(source))
    return keys


def _server_keys() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Under `server/`, in the modules that name the key or its builder: the functions
    that build a key, and those that hand the builder a constant token."""
    built: list[tuple[str, str]] = []
    constant: list[tuple[str, str]] = []
    server = _TRANSPORT.parent
    for path in sorted(server.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "CallerSession" not in source and "caller_session" not in source:
            continue
        keys, module = _keys_of(source), path.relative_to(server).as_posix()
        built.extend((module, name) for name in keys.built)
        constant.extend((module, name) for name in keys.constant)
    return built, constant


def test_a_key_is_found_however_it_is_built_or_handed_a_constant() -> None:
    """A key built through `_make` or `_replace`, and a call of the builder that names a
    constant token by position or by name, are found too."""
    keys = _keys_of(
        "def one(auth, sid):\n    return CallerSession(auth.org, auth.subject, sid)\n"
        "def two(parts):\n    return mcp_runs.CallerSession._make(parts)\n"
        "def three(session):\n    return session._replace(subject='')\n"
        "def four(sid):\n    return caller_session(None, sid)\n"
        "def five(sid):\n    return _mcp_runs.caller_session(session_id=sid, auth='')\n"
        "def six(sid):\n    return caller_session(session_id=sid)\n"
        "def seven(auth, sid):\n    return caller_session(auth, sid)\n"
        "def eight(call):\n    return caller_session(session_id='', auth=call.auth)\n"
    )
    assert keys.built == ["one", "two", "three"]
    assert keys.constant == ["four", "five", "six"]


def test_one_function_builds_a_callers_session() -> None:
    """`mcp_runs.caller_session` is the one place a `CallerSession` is built: the token's
    own org claim and subject, the id, empty when none is named, and the end user the token
    is pinned to, empty for a token with no pin. The pin is the claim as the read scope gate
    resolves it: stripped, and a blank one is no pin."""
    built, _constant = _server_keys()
    assert built == [("transport/mcp_runs.py", "caller_session")]
    alice = mcp_runs.caller_session(_TOKENS["alice"], "s")
    assert alice == ("o", "alice", "s", "")
    assert mcp_runs.caller_session(_TOKENS["alice-of-every-org"], "s") == ("*", "alice", "s", "")
    assert mcp_runs.caller_session(_TOKENS["alice-of-p"], "s") == ("p", "alice", "s", "")
    u1, u2 = (mcp_runs.caller_session(_TOKENS[bearer], "s") for bearer in (_U1, _U2))
    assert (u1, u2) == (("o", "alice", "s", "u1"), ("o", "alice", "s", "u2"))
    assert mcp_runs.caller_session(_token("alice", read_user_id="  "), "s") == alice
    assert mcp_runs.caller_session(_token("alice", read_user_id=" u1 "), "s") == u1


def test_every_key_is_built_from_the_token_of_its_request() -> None:
    """No call of `caller_session` under `server/` names a constant as the token: a key
    built from one would be the key of every request with no verified token."""
    _built, constant = _server_keys()
    assert not constant, f"caller_session is handed a constant token in: {constant}"


def test_no_token_builds_the_key_of_a_request_with_no_verified_token() -> None:
    """A request with no verified token has an empty org and subject in its key. A token's
    claims are taken as they are and the verifier refuses an empty subject
    (`test_jwt_verify_adversarial.py`), so no token builds that key, and a token with no
    org claim is another caller than one whose org is `-`."""
    no_token = mcp_runs.caller_session(None, "s")
    assert no_token == ("", "", "s", "")
    assert mcp_runs.caller_session(None, None) == ("", "", "", "")
    assert mcp_runs.caller_session(_token("-", org=""), "s") != no_token
    assert mcp_runs.caller_session(_token("-", org="-"), "s") != no_token
    no_org, dash_org = _token("alice", org=""), _token("alice", org="-")
    assert mcp_runs.caller_session(no_org, "s") != mcp_runs.caller_session(dash_org, "s")


_RUN_ID_CALLS = ("session_run_id", "session_label", "close_session")


class _RunIds(ast.NodeVisitor):
    """The functions of a module that call `session_run_id`, `session_label` or
    `close_session`, each with whether the call passes a pin that is not a constant, by
    position or by name. A call is found by the name it is made under, so an import of one
    of the three under another name is listed in `renamed`."""

    def __init__(self) -> None:
        self.scope, self.hashed, self.named = ["<module>"], list[Any](), list[Any]()
        self.renamed: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.renamed.extend(
            f"{alias.name} as {alias.asname}"
            for alias in node.names
            if alias.name in _RUN_ID_CALLS and alias.asname not in (None, alias.name)
        )

    def visit_Call(self, node: ast.Call) -> None:
        called = ast.unparse(node.func).split(".")[-1]
        if called in _RUN_ID_CALLS:
            by_name = [keyword.value for keyword in node.keywords if keyword.arg == "pinned_user"]
            pin = (node.args[3:4] or by_name or [None])[0]
            found = (self.scope[-1], pin is not None and not isinstance(pin, ast.Constant))
            (self.hashed if called == "session_run_id" else self.named).append(found)
        self.generic_visit(node)


def _run_ids_of(source: str) -> _RunIds:
    run_ids = _RunIds()
    run_ids.visit(ast.parse(source))
    return run_ids


def test_a_run_id_call_is_found_with_whether_it_passes_a_pin() -> None:
    """A pin passed by position or by name is found, and a call that passes a constant or
    nothing as the pin is told apart from one that passes the request's. A call through a
    module, whatever the module is named, is found by its last name; an import of one of
    the three functions under another name is listed, since no call would be found by it."""
    run_ids = _run_ids_of(
        "import server.tasks.domain.session_runs as session_runs\n"
        "from server.tasks.domain.session_runs import session_run_id as rid\n"
        "from server.transport.mcp_runs import close_session, session_label as session_label\n"
        "def one(o, s, i, pin):\n    return session_run_id(o, s, i, pin)\n"
        "def two(o, s, i):\n    return session_runs.session_run_id(o, s, i)\n"
        "def three(i, d, s, auth):\n    return session_label(i, d, s, pinned_user(auth))\n"
        "def four(i, d, s):\n    return _mcp_runs.session_label(i, d, s, '')\n"
        "async def five(i, o, s, c):\n    return await close_session(i, o, s, pinned_user=c.pin)\n"
        "async def six(i, o, s):\n    return await mcp_runs.close_session(i, o, s)\n"
    )
    assert run_ids.hashed == [("one", True), ("two", False)]
    assert run_ids.named == [("three", True), ("four", False), ("five", True), ("six", False)]
    assert run_ids.renamed == ["session_run_id as rid"]


def test_one_function_hashes_a_sessions_run_id() -> None:
    """Under `server/` a session's run id is hashed in `transport/mcp_runs.py` alone, by
    `session_label` and `close_session`, and each passes the pin on. Every call of those two
    passes the pin of its request, never a constant: the stamp of a write, the label of a
    read and the close of a session name one id for one caller. No module imports one of
    the three under another name, so every call is among those found."""
    hashed: list[tuple[str, str, bool]] = []
    named: list[tuple[str, str, bool]] = []
    renamed: list[tuple[str, str]] = []
    server = _TRANSPORT.parent
    for path in sorted(server.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not any(n in source for n in _RUN_ID_CALLS):
            continue
        run_ids, module = _run_ids_of(source), path.relative_to(server).as_posix()
        hashed.extend((module, *found) for found in run_ids.hashed)
        named.extend((module, *found) for found in run_ids.named)
        renamed.extend((module, name) for name in run_ids.renamed)
    assert not renamed, f"imported under another name, so its calls are not found: {renamed}"
    assert sorted(hashed) == [
        ("transport/mcp_runs.py", "close_session", True),
        ("transport/mcp_runs.py", "session_label", True),
    ]
    assert sorted(named) == [
        ("transport/mcp.py", "mcp_session_end", True),
        ("transport/mcp_call.py", "_bind_session_run", True),
        ("transport/mcp_runs.py", "run_id_for", True),
    ]
