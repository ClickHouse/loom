"""MCP serves none of an org's administration: no op that changes how the org's people sign
in, which token issuers, mail domains or directory it trusts or who a person is, none of
those settings' reads, no setting of the whole org, and neither its accounts nor its
repair queue. Each is hidden, refused by `loom_op` and by its tool name, on no listing,
and still served over HTTP. Every op that declares the org admin's role or above, and
every op of the `org`, `person` and `instance` groups whatever role it declares, is
hidden from MCP, or reviewed below with why an agent calls it."""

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
    MCP_TOOLSETS,
    hidden_from_mcp,
    op_toolsets,
)
from server.settings import settings
from server.transport import mcp_call, mcp_op
from server.transport.http import build_router
from server.transport.mcp_tools import listed_tool_names
from tests.unit.nesting_transports import probe
from tests.unit.test_mcp_credential_ops_hidden import _never_run, _on_mcp

# The org's admins, its sign-in connection and SCIM token, its token issuers, its mail
# domains, its identity source, a person's email aliases, its platform grants and owner
# address, the org's default retention, extraction rules, model-call switch and
# public-grant switch, its accounts, and its repair queue of failed projections.
ORG_ADMINISTRATION: tuple[str, ...] = (
    "admin.users",
    "extraction_policy.clear",
    "extraction_policy.set",
    "ops.projection_failures.list",
    "ops.projection_failures.resolve",
    "ops.projection_failures.retry",
    "org.admin.add",
    "org.admin.remove",
    "org.domain.add",
    "org.domain.list",
    "org.domain.remove",
    "org.domain.verify",
    "org.identity_source",
    "org.issuers.delete",
    "org.issuers.get",
    "org.issuers.set",
    "org.owner.get",
    "org.owner.set",
    "org.platform_grants",
    "org.scim.issue",
    "org.scim.revoke",
    "org.set_identity_source",
    "org.set_model_calls",
    "org.set_public_grants",
    "org.set_retention",
    "org.sso.delete",
    "org.sso.get",
    "org.sso.set",
    "person.alias_add",
    "person.alias_confirm",
    "person.alias_remove",
)

# The ops the census counts that MCP serves, each with why an agent calls it: three read
# one value of the org, one lists its group consents in the caller's view, and none
# changes it.
AGENT_CALLABLE: dict[str, str] = {
    "delegation.admin_consent.list": (
        "reads the org's live group consents, cut to the caller's view of the org, which an "
        "agent tells an org admin who asks which groups a bot reads for; granting one and "
        "ending one stay hidden"
    ),
    # The org's vocabulary: an org admin's agent reads and curates the terms every
    # namespace inherits as it does one namespace's, through loom_op; a write answers
    # which namespaces it reaches before it is applied.
    **dict.fromkeys(
        (
            "org.apply_ontology",
            "org.export_ontology",
            "org.list_ontology",
            "org.plan_ontology",
            "org.register_ontology",
            "org.set_inherited_ontology",
        ),
        "curates the terms every namespace of the org inherits, as an agent curates one "
        "namespace's vocabulary; each write says first which namespaces it reaches",
    ),
    "org.model_calls": (
        "reads whether the org's data may go to a model, which an agent tells the user when "
        "a model feature answers that it is switched off"
    ),
    "org.retention": (
        "reads the org's default retention, which an agent tells the user before the user "
        "changes it outside the chat"
    ),
    "org.public_grants": (
        "reads whether the org's grants to public are on, which an agent tells the user when "
        "a grant to public answers that they are off"
    ),
}

# The groups whose ops are an org's or a deployment's administration whatever role they
# declare: an op may declare a lower role and ask an administrator's authority in its
# handler, as person.alias_confirm does.
ADMINISTRATION_GROUPS = frozenset({"instance", "org", "person"})


def counted(op: Operation) -> bool:
    """Whether the census decides `op`: it declares an org admin's role or above, or it is
    of an administration group."""
    group = op.name.split(".", 1)[0]
    return op.required_role >= Role.ORG_ADMIN or group in ADMINISTRATION_GROUPS


def undecided(ops: Iterable[Operation]) -> list[str]:
    """The counted ops that some MCP connection serves and `AGENT_CALLABLE` does not
    review. The assistant toolset serves its own reads whether hidden or not."""
    return sorted(
        op.name for op in ops if counted(op) and _on_mcp(op) and op.name not in AGENT_CALLABLE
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
    """Fails when MCP serves an op that declares `org_admin` or `platform_admin`, or an op
    of the `org`, `person` or `instance` group, and no row of `AGENT_CALLABLE` says why an
    agent calls it."""
    assert undecided(ALL_OPERATIONS) == [], (
        "hide the op (_MCP_HIDDEN_OPS in server/operations/toolsets.py): an administrator "
        "calls it from the API, an SDK, the CLI or the dashboard; or add it to "
        "AGENT_CALLABLE with why an agent calls it"
    )


@pytest.mark.parametrize("name", sorted(AGENT_CALLABLE))
def test_each_reviewed_op_is_served_over_mcp_and_counted(name: str) -> None:
    """Fails on a row for an op that is gone, hidden or outside the census, on a row
    without its reason, and on a row for an op of the org's administration."""
    op = OPERATIONS_BY_NAME[name]
    assert counted(op)
    assert not hidden_from_mcp(name, code_upload_tools=True)
    assert AGENT_CALLABLE[name].strip()
    assert name not in ORG_ADMINISTRATION


class _ProbeInput(BaseModel):
    org: str


class _ProbeOutput(BaseModel):
    ok: bool = True


@pytest.mark.parametrize("role", [Role.ORG_ADMIN, Role.PLATFORM_ADMIN])
def test_an_unreviewed_op_of_an_org_admins_role_or_above_fails(role: Role) -> None:
    op = replace(
        probe("probe.org_control", _ProbeInput, _ProbeOutput, _never_run), required_role=role
    )
    assert undecided([op]) == ["probe.org_control"]
    assert undecided([replace(op, required_role=Role.ADMIN)]) == []


@pytest.mark.parametrize("name", ["org.probe_rotate", "person.probe_merge", "instance.probe_move"])
def test_an_unreviewed_op_of_an_administration_group_fails_at_any_role(name: str) -> None:
    """Fails when an op of the `org`, `person` or `instance` group that declares a role
    below the org admin's, and so asks its authority in its handler, is served unreviewed."""
    op = probe(name, _ProbeInput, _ProbeOutput, _never_run)
    assert op.required_role == Role.VIEWER
    assert undecided([op]) == [name]
