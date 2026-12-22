"""MCP serves none of an org's administration: no op that changes how the org's people
sign in, which token issuers or mail domains it trusts or who a person is, none of those
settings' reads, and no org-wide control that removes data. Each is hidden, refused by
`loom_op` and by its tool name, on no listing, and still served over HTTP. Every op whose
role is the org admin's or above is hidden from MCP, or reviewed below with why an agent
calls it."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import pytest
from pydantic import BaseModel

from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import (
    _MCP_HIDDEN_OPS,
    MCP_ASSISTANT_OPS,
    MCP_TOOLSETS,
    hidden_from_mcp,
    op_toolsets,
)
from server.settings import settings
from server.transport import mcp_call, mcp_op
from server.transport.http import build_router
from server.transport.mcp_tools import listed_tool_names
from tests.unit.nesting_transports import probe

# The org's admins, its sign-in connection and SCIM token, its token issuers, its mail
# domains, a person's email aliases, and the org's default retention.
ORG_ADMINISTRATION: tuple[str, ...] = (
    "org.admin.add",
    "org.admin.remove",
    "org.domain.add",
    "org.domain.list",
    "org.domain.remove",
    "org.domain.verify",
    "org.issuers.delete",
    "org.issuers.get",
    "org.issuers.set",
    "org.scim.issue",
    "org.scim.revoke",
    "org.set_retention",
    "org.sso.delete",
    "org.sso.get",
    "org.sso.set",
    "person.alias_add",
    "person.alias_confirm",
    "person.alias_remove",
)

# The ops of an org admin's role or above that MCP serves, each with why an agent calls
# it: none changes a sign-in, an issuer, a domain or a person, and none deletes a stored
# row.
AGENT_CALLABLE: dict[str, str] = {
    "admin.users": (
        "reads the org's accounts and their namespace grants: an agent on an org admin's "
        "token answers who reaches a namespace with it"
    ),
    "extraction_policy.clear": (
        "removes the rules later extractions follow, never a stored memory, and "
        "extraction_policy.set brings them back"
    ),
    "extraction_policy.set": (
        "sets the rules later extractions follow: it reaches no row stored before it"
    ),
    "ops.projection_failures.list": (
        "reads the derived rows a write could not produce, which an agent repairing a "
        "namespace starts from"
    ),
    "ops.projection_failures.resolve": (
        "marks a recorded failure resolved: it deletes neither a memory nor a derived row"
    ),
    "ops.projection_failures.retry": "builds the derived rows again from the stored memory",
    "org.model_calls": "reads whether the org's data may go to a model",
    "org.retention": (
        "reads the org's default retention, which an agent tells the user before the user "
        "changes it outside the chat"
    ),
    "org.set_model_calls": (
        "switches the org's model calls off or on: work queued while they are off waits, "
        "and the handler keeps a platform admin's lock"
    ),
}


def undecided(ops: Iterable[Operation]) -> list[str]:
    """The ops of an org admin's role or above that some MCP connection serves and
    `AGENT_CALLABLE` does not review. The assistant toolset serves its own reads whether
    hidden or not."""
    return sorted(
        op.name
        for op in ops
        if op.required_role >= Role.ORG_ADMIN
        and (not hidden_from_mcp(op.name, code_upload_tools=True) or op.name in MCP_ASSISTANT_OPS)
        and op.name not in AGENT_CALLABLE
    )


def _loom_op(name: str) -> dict[str, Any] | None:
    """What `loom_op` answers a call of the op named `name` when the call ends there; None
    when it routes the call to the op."""
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": name, "arguments": {"org": "acme"}}},
    }
    _, resp = mcp_op.route(req, toolset="all", auth=None)
    return None if resp is None else resp["result"]["structuredContent"]


async def _tool(op: Operation) -> dict[str, Any] | None:
    """What a `tools/call` of the op's own tool name answers when the call ends at the
    name; None when the name resolves to the op."""
    found = await mcp_call._resolve_tool(9, op.mcp_tool_name, None, None, "all")
    return None if isinstance(found, Operation) else found["result"]["structuredContent"]


@pytest.fixture(scope="module")
def http_paths() -> set[str]:
    return {route.path for route in build_router().routes}


@pytest.mark.parametrize("name", ORG_ADMINISTRATION)
async def test_mcp_refuses_an_op_of_an_orgs_administration(name: str, http_paths: set[str]) -> None:
    """Fails when `loom_op` or the tool name runs the op, when a listing's catalogue
    carries it, or when HTTP no longer serves it."""
    op = OPERATIONS_BY_NAME[name]
    assert name in _MCP_HIDDEN_OPS
    by_name = _loom_op(name)
    assert by_name is not None and by_name["code"] == "OP_NOT_ON_MCP"
    assert by_name["error"] == f"{name} exists but is not callable on this MCP connection"
    assert by_name["instead"].endswith(mcp_op._NO_WORKAROUND)
    by_tool = await _tool(op)
    assert by_tool is not None and by_tool["code"] == "OP_NOT_ON_MCP"
    assert op_toolsets(name) == []
    assert name not in {row["op"] for row in mcp_op.catalog("", toolset="all", limit=10_000)["ops"]}
    assert op.http_path in http_paths


@pytest.mark.parametrize("toolset", MCP_TOOLSETS)
def test_no_listing_names_an_op_of_an_orgs_administration(
    toolset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mcp_code_tools", True)
    listed = listed_tool_names(toolset)
    assert listed, toolset
    assert not sorted(
        name for name in ORG_ADMINISTRATION if OPERATIONS_BY_NAME[name].mcp_tool_name in listed
    )


def test_every_op_of_an_org_admins_role_or_above_is_hidden_or_reviewed() -> None:
    """Fails when MCP serves an op whose role is `org_admin` or `platform_admin` and no
    row of `AGENT_CALLABLE` says why an agent calls it."""
    assert undecided(ALL_OPERATIONS) == [], (
        "hide the op (_MCP_HIDDEN_OPS in server/operations/toolsets.py): an administrator "
        "calls it from the API, an SDK, the CLI or the dashboard; or add it to "
        "AGENT_CALLABLE with why an agent calls it"
    )


@pytest.mark.parametrize("name", sorted(AGENT_CALLABLE))
def test_each_reviewed_op_is_served_over_mcp_at_an_org_admins_role(name: str) -> None:
    """Fails on a row for an op that is gone, hidden or below an org admin's role, on a
    row without its reason, and on a row for an op of the org's administration."""
    op = OPERATIONS_BY_NAME[name]
    assert op.required_role >= Role.ORG_ADMIN
    assert not hidden_from_mcp(name, code_upload_tools=True)
    assert AGENT_CALLABLE[name].strip()
    assert name not in ORG_ADMINISTRATION


class _ProbeInput(BaseModel):
    org: str


class _ProbeOutput(BaseModel):
    ok: bool = True


async def _never_run(_inp: Any) -> Any:
    raise AssertionError("the census runs no handler")


@pytest.mark.parametrize("role", [Role.ORG_ADMIN, Role.PLATFORM_ADMIN])
def test_an_unreviewed_op_of_an_org_admins_role_or_above_fails(role: Role) -> None:
    op = replace(
        probe("probe.org_control", _ProbeInput, _ProbeOutput, _never_run), required_role=role
    )
    assert undecided([op]) == ["probe.org_control"]
    assert undecided([replace(op, required_role=Role.ADMIN)]) == []
