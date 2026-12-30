"""`erasure.request` over MCP serves one session's erasure. A call for a user id, a
namespace, a namespace list or a speaker answers OP_NOT_ON_MCP before its handler runs,
naming `scope_type` and where a person asks; HTTP serves every scope."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.transport.mcp_call as mcp_call
from scripts.codegen import sdk_ts_gen
from server.auth.jwt import AuthInfo
from server.core.errors import NotFoundError
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_feedback, mcp_descriptions, mcp_op
from server.transport import http as http_mod
from server.transport.mcp_schemas import compact_description
from tests.unit import speaker_world
from tests.unit.mcp_probe import serve_probe
from tests.unit.test_mcp_listing_budget import _listing

ORG = "acme"
OP = OPERATIONS_BY_NAME["erasure.request"]
# One valid request body per scope type, less its org and requester.
SCOPES: dict[str, dict[str, str]] = {
    "user_id": {"scope_value": "u-42"},
    "namespace": {"scope_value": "team"},
    "namespace_list": {"scope_value": json.dumps(["team", "other"])},
    "speaker": {
        "scope_value": json.dumps(speaker_world.request(namespaces=["team"])),
        "preview_sha256": "0" * 64,
    },
    "session": {"scope_value": json.dumps({"namespace": "team", "session_id": "s1"})},
}
WIDE = sorted(set(SCOPES) - {"session"})


def _body(scope_type: str) -> dict[str, str]:
    return {"org": ORG, "scope_type": scope_type, "requester": "ops", **SCOPES[scope_type]}


@dataclasses.dataclass
class _World:
    reached: list[ErasureRequestInput]  # the inputs the handler was called with
    registered: list[ErasureRequestInput]  # the sagas the handler went on to register
    tokens: dict[str, AuthInfo]

    def mcp(
        self, scope_type: str, *, loom_op: bool, caller: str = "root", toolset: str | None = None
    ) -> dict[str, Any]:
        """One MCP call of `erasure.request`, by its tool name or through `loom_op`, on a
        connection of `toolset`."""
        params: dict[str, Any] = {"name": OP.mcp_tool_name, "arguments": _body(scope_type)}
        if loom_op:
            wrapped = {
                "name": "loom_op",
                "arguments": {"op": OP.name, "arguments": params["arguments"]},
            }
            req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": wrapped}
            rewritten, early = mcp_op.route(req, toolset=toolset, auth=self.tokens[caller])
            assert early is None, early
            params = rewritten["params"]
        out = asyncio.run(mcp_call._call_tool(1, params, auth=self.tokens[caller], toolset=toolset))
        result: dict[str, Any] = out["result"]
        return result


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """`erasure.request` on MCP with its own handler, called by an org admin of the org on
    its own token, whose reach admits every scope (`authz.org_reach`). The saga's
    registration, where the handler writes the ledger row, records the request and stops the
    call there."""
    tokens = serve_probe(monkeypatch)["tokens"]
    tokens["root"] = AuthInfo(
        subject="root",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    seen = _World(reached=[], registered=[], tokens=tokens)

    async def handler(inp: ErasureRequestInput) -> Any:
        seen.reached.append(inp)
        return await handlers.handle_erasure_request(inp)

    async def register(inp: ErasureRequestInput, **_k: Any) -> Any:
        seen.registered.append(inp)
        raise NotFoundError("the saga is registered here")

    async def rolled_out() -> None:
        return None

    monkeypatch.setattr(handlers, "begin_erasure", register)
    monkeypatch.setattr(handlers, "run_erasure_detached", register)
    monkeypatch.setattr(handlers, "require_session_rollout", rolled_out)
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, OP.mcp_tool_name, dataclasses.replace(OP, handler=handler)
    )
    return seen


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
@pytest.mark.parametrize("scope_type", WIDE)
def test_an_erasure_wider_than_a_session_is_refused_over_mcp_and_registers_nothing(
    world: _World, scope_type: str, loom_op: bool
) -> None:
    """Fails when MCP runs `erasure.request` for a user id, a namespace, a namespace list
    or a speaker, by its tool name or through `loom_op`: its handler is reached or a saga
    is registered. Also when the refusal does not name `scope_type`, or when the session
    erasure sent first on the same connection registers no saga."""
    served = world.mcp("session", loom_op=loom_op)

    assert served["structuredContent"]["code"] == "RESOURCE_NOT_FOUND"
    assert [r.scope_type for r in world.registered] == ["session"]

    refused = world.mcp(scope_type, loom_op=loom_op)

    shown = refused["structuredContent"]
    assert refused["isError"] is True
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope_type"])
    assert [r.scope_type for r in world.reached] == ["session"]
    assert [r.scope_type for r in world.registered] == ["session"]


@pytest.mark.parametrize("toolset", ["core+context", "coding+context"])
def test_a_toolset_that_joins_context_to_a_roster_that_writes_refuses_the_same_scopes(
    world: _World, toolset: str
) -> None:
    """Fails when `loom_op` on `core+context` or `coding+context`, which route writes by
    role, runs an erasure wider than a session, or stops serving a session's."""
    served = world.mcp("session", loom_op=True, toolset=toolset)

    assert served["structuredContent"]["code"] == "RESOURCE_NOT_FOUND"
    for scope_type in WIDE:
        shown = world.mcp(scope_type, loom_op=True, toolset=toolset)["structuredContent"]
        assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["scope_type"]), scope_type
    assert [r.scope_type for r in world.reached] == ["session"]
    assert [r.scope_type for r in world.registered] == ["session"]


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
def test_a_session_erasure_reaches_its_handler_over_mcp(world: _World, loom_op: bool) -> None:
    """Fails when MCP stops serving the erasure of one session's raw turns."""
    world.mcp("session", loom_op=loom_op)

    [reached] = world.reached
    assert (reached.scope_type, reached.scope_value) == (
        "session",
        SCOPES["session"]["scope_value"],
    )
    assert world.registered == [reached]


@pytest.mark.parametrize("scope_type", WIDE)
def test_a_caller_the_role_gate_refuses_is_told_that_before_the_scope(
    world: _World, scope_type: str
) -> None:
    """Fails when an unauthorized caller's wide erasure answers OP_NOT_ON_MCP: the role
    gate answers first, as it does for a session scope."""
    refused = world.mcp(scope_type, loom_op=False, caller="intruder")

    assert refused["isError"] is True
    assert refused["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert world.reached == []


@pytest.mark.parametrize("scope_type", sorted(SCOPES))
def test_every_scope_reaches_the_handler_over_http(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when HTTP, the route of the SDKs, the CLI and the dashboard, refuses a scope
    as MCP does."""
    serve_probe(monkeypatch)
    reached: list[ErasureRequestInput] = []

    async def handler(inp: ErasureRequestInput) -> Any:
        reached.append(inp)
        raise NotFoundError("the handler ran")

    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [dataclasses.replace(OP, handler=handler)])
    app = FastAPI()
    app.include_router(http_mod.build_router())

    answer = TestClient(app).post(
        OP.http_path, json=_body(scope_type), headers={"Authorization": "Bearer alice"}
    )

    assert answer.status_code == 404, answer.text
    assert [r.scope_type for r in reached] == [scope_type]


@pytest.mark.parametrize("scope_type", WIDE)
def test_the_refusal_says_who_asks_for_each_wide_scope_and_where(scope_type: str) -> None:
    """Fails when the refusal's text, which names the field and not its value, leaves out
    the dashboard place, the command of one of the four scopes, the scope MCP serves or
    the closing line every refusal ends with."""
    given = ErasureRequestInput.model_validate(_body(scope_type))

    refused = asyncio.run(mcp_call._person_field_refusal(1, OP, given, {}, "req-1"))

    assert refused is not None
    instead = refused["result"]["structuredContent"]["instead"]
    assert "Holds and erasures → Erasures → Erase data" in instead
    for command in (
        "`loom erasure request --user-id <id>`",
        "`loom erasure request --namespace <ns>`",
        "`loom erasure speaker preview --namespace <ns> --email <email> --save <file>`",
        "`loom erasure speaker erase --preview-file <file>`",
    ):
        assert command in instead, command
    assert "scope_type session is served" in instead
    assert instead.endswith(mcp_op._NO_WORKAROUND)
    session = ErasureRequestInput.model_validate(_body("session"))
    assert asyncio.run(mcp_call._person_field_refusal(1, OP, session, {}, "req-1")) is None


def test_the_compact_description_keeps_the_guard_on_an_explicit_request() -> None:
    """Fails when the compact profile cuts the description before the sentence that says
    when to call it, so a compact listing shows the erasure without its guard."""
    shown = compact_description(mcp_descriptions.TOOL_DESCRIPTIONS[OP.name])

    assert "only call on an explicit, unambiguous request" in shown, shown


def test_every_cut_of_the_description_of_reference_keeps_its_guard() -> None:
    """Fails when the compact listing or the TypeScript SDK comment cuts the description of
    `reference` before the words that keep a name or an email out of the value."""
    guard = "never a name or an email"
    listed = {t["name"]: t for t in _listing("all", False, "compact")}
    typed = sdk_ts_gen.Emitter().render(ErasureRequestInput.model_json_schema()).splitlines()

    compact = listed[OP.mcp_tool_name]["inputSchema"]["properties"]["reference"]["description"]
    comment = typed[typed.index("  reference?: string;") - 1]

    assert guard in compact, compact
    assert guard in comment, comment


def test_a_description_that_names_erasure_request_names_the_session_it_serves() -> None:
    """Fails when another tool's description sends a model to `erasure.request` for more
    than one session, a call MCP refuses."""
    rosters = {
        "core": mcp_descriptions.TOOL_DESCRIPTIONS,
        "atomic": mcp_descriptions.ATOMIC_TOOL_DESCRIPTIONS,
        "coding": mcp_descriptions.CODING_TOOL_DESCRIPTIONS,
        "assistant": mcp_descriptions.ASSISTANT_TOOL_DESCRIPTIONS,
    }
    # A list, so a description naming the op in two clauses has both read.
    clauses = [
        (roster, name, clause.strip())
        for roster, texts in rosters.items()
        for name, text in texts.items()
        if name != OP.name
        for clause in re.split(r"[;\n]|\. ", text)
        if OP.name in clause
    ]

    assert ("core", "memory.delete") in {(roster, name) for roster, name, _ in clauses}
    assert [said for said in clauses if "session" not in said[2]] == []


def test_the_listed_schema_offers_only_what_a_session_erasure_takes() -> None:
    """Fails when the listed `loom_erasure_request`, its `loom_op` help row or its argument
    feedback names `external`, `preview_sha256` or `report_id`, which a session scope
    cannot use, or stops naming an argument a session erasure takes."""
    listed = {t["name"]: t for t in _listing("all", False)}

    shown = set(listed[OP.mcp_tool_name]["inputSchema"]["properties"])

    row = next(r for r in mcp_op.catalog(OP.name, limit=1000)["ops"] if r["op"] == OP.name)
    unlisted = {"external", "preview_sha256", "report_id", "purge"}
    assert shown == {"scope_type", "scope_value", "requester", "urgency", "reference"}
    assert unlisted & set(arg_feedback.optional_args(OP)) == set()
    assert unlisted & set(row["optional"]) == set()
    # Unlisted, not removed: the op takes each by name, as HTTP does.
    assert unlisted <= set(ErasureRequestInput.model_fields)


def test_the_guide_row_of_erasure_request_names_the_scope_mcp_serves() -> None:
    """Fails when the guide `mentor.guide` serves names `erasure.request` on a line that
    does not say MCP serves the `session` scope alone, or not where a person asks for the
    other scopes."""
    from server.core.paths import AGENT_GUIDE_DIR

    lines = [
        line
        for name in ("SKILL.md", "reference.md")
        for line in (AGENT_GUIDE_DIR / name).read_text(encoding="utf-8").splitlines()
        if OP.name in line
    ]

    assert lines, "the guide names no erasure.request"
    for line in lines:
        assert "Over MCP it serves the `session` scope alone" in line, line
        assert "over HTTP" in line and "`loom erasure`" in line and "dashboard" in line, line


def test_a_server_text_that_names_a_namespace_erasure_says_where_a_person_asks() -> None:
    """Fails when the answer for a retired index that was not erased, the mentor's erasure
    line, the scope refusal of `memory.clear` or a remedy of `namespace.audit` names
    `erasure.request` without where a person sends it, or names an op the registry does
    not hold."""
    from fastapi import HTTPException

    from server.code.app import repo_admin
    from server.identity.app import namespace_audit
    from server.insights.app import mentor_rules
    from server.memory.api.models_crud import MemoryClearInput
    from server.memory.app.handlers import handle_memory_clear

    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            handle_memory_clear(MemoryClearInput(org=ORG, namespace="team", confirm_subject="-"))
        )
    [mentor] = [when for prefix, _, when, _ in mentor_rules.PLANES if prefix == "erasure"]
    audit = {
        f"namespace.audit {code}": remedy
        for code, (_, remedy) in namespace_audit._TEXT.items()
        if "erasure" in remedy
    }
    texts = {
        "code.repo.remove": repo_admin._RETIRED_NOT_ERASED,
        "memory.clear": refused.value.detail["message"],
        "mentor": mentor,
        **audit,
    }

    assert refused.value.detail["code"] == "MISSING_SCOPE"
    assert "namespace.audit namespace_over_scan_ceiling" in audit
    for where, text in texts.items():
        assert "erasure.request" in text and "over HTTP" in text, where
        assert "`loom erasure" in text and "dashboard" in text, where
        named = set(re.findall(r"\b[a-z_]+(?:\.[a-z_]+)+\b", text))
        assert named <= set(OPERATIONS_BY_NAME), (where, named)
