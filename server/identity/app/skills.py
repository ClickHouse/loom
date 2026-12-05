"""skill.check: the package rules and the operations a skill folder names.

The rules are `server.identity.domain.skill_format`; this module adds what only the
serving build knows: which of the names are its operations and MCP tools, the role each
needs and how MCP serves it. It reads no stored row and writes none.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillCheckOutput,
    SkillNote,
    SkillOperation,
)
from server.identity.domain.skill_format import (
    Mention,
    PackageReport,
    check_package,
    package_mentions,
)
from server.settings import settings

if TYPE_CHECKING:
    from server.operations.base import Operation

# The two MCP tools no operation owns. Literals, because an `app` module may not import
# `server.transport`; tests/unit/test_unowned_tool_names.py holds them to its constants.
UNOWNED_TOOLS = ("loom_op", "loom_activate")


def _op_facts(op: Operation, *, code_upload_tools: bool) -> dict[str, object]:
    from server.operations.toolsets import hidden_from_mcp, op_toolsets

    # A toolset can list an op the other listings hide: `tool` wherever one lists it.
    toolsets = op_toolsets(op.name)
    if toolsets:
        mcp = "tool"
    elif hidden_from_mcp(op.name, code_upload_tools=code_upload_tools):
        mcp = "none"
    else:
        mcp = "loom_op"
    return {"required_role": op.required_role.name, "mcp": mcp, "toolsets": toolsets}


def operations_report(
    mentions: Sequence[Mention], registry: Mapping[str, Operation], *, code_upload_tools: bool
) -> list[SkillOperation]:
    """One entry per name the package mentions: whether `registry` holds the op, or lists
    the tool, and for a known one its role and how MCP serves it."""
    facts = {
        op.name: _op_facts(op, code_upload_tools=code_upload_tools) for op in registry.values()
    }
    # A tool name is one the build serves: the op's, unless MCP does not serve the op.
    by_tool = {op.mcp_tool_name: op for op in registry.values() if facts[op.name]["mcp"] != "none"}
    out: list[SkillOperation] = []
    for m in mentions:
        entry = SkillOperation(name=m.name, kind=m.kind, known=False, path=m.path, line=m.line)
        op = registry.get(m.name) if m.kind == "op" else by_tool.get(m.name)
        if op is not None:
            entry = entry.model_copy(update={"known": True, **facts[op.name]})
        elif m.kind == "tool" and m.name in UNOWNED_TOOLS:
            entry = entry.model_copy(update={"known": True, "mcp": "tool"})
        out.append(entry)
    return out


def _check(
    files: list[tuple[str, str]], groups: frozenset[str]
) -> tuple[PackageReport, list[Mention]]:
    return check_package(files), package_mentions(files, groups)


async def handle_skill_check(input: SkillCheckInput) -> SkillCheckOutput:
    # Imported here: the registry imports the op modules, which import this one.
    from server.operations.registry import OPERATIONS_BY_NAME

    files = [(f.path, f.text) for f in input.files]
    groups = frozenset(name.split(".")[0] for name in OPERATIONS_BY_NAME)
    # Off the event loop: a package at the size limits takes hundreds of milliseconds,
    # and one over them is not read, so that is the most a request costs.
    report, mentions = await asyncio.to_thread(_check, files, groups)
    return SkillCheckOutput(
        ok=report.ok,
        refusals=[SkillNote(**vars(n)) for n in report.refusals],
        findings=[SkillNote(**vars(n)) for n in report.findings],
        name=report.name,
        description=report.description,
        content_sha256=report.content_sha256,
        bytes=report.bytes,
        file_count=report.file_count,
        operations=operations_report(
            mentions, OPERATIONS_BY_NAME, code_upload_tools=settings.mcp_code_upload_tools
        ),
    )
