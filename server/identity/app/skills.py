"""The `skill` operations: the package check and the catalog of built-in skills.

`skill.check` answers the package rules and the operations a skill folder names. The
rules are `server.identity.domain.skill_format`; this module adds what only the serving
build knows: which of the names are its operations and MCP tools, the role each needs
and how MCP serves it.

`skill.list` and `skill.get` catalog the skills the server image holds: the agent guide
(`AGENT_GUIDE_DIR`) and the skills the MCP transport serves
(`server.core.served_skills`). They are product text, the same for every tenant, and
read-only. A namespace holds no skill of its own, so a `kind="team"` read answers
nothing.

No operation here reads a stored row or writes one.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from server import __version__
from server.core.paths import AGENT_GUIDE_DIR, REPO_ROOT, SERVED_SKILLS_DIR
from server.core.served_skills import shipped
from server.identity.api.models_skills import (
    SkillCheckInput,
    SkillCheckOutput,
    SkillFileEntry,
    SkillGetInput,
    SkillGetOutput,
    SkillListInput,
    SkillListOutput,
    SkillNote,
    SkillOperation,
    SkillOrigin,
    SkillRow,
    SkillSource,
)
from server.identity.domain import skill_catalog

# `_load_frontmatter` is the rules' one frontmatter loader. A read answers the mapping
# it builds, so a check and a read never load one text two ways.
from server.identity.domain.skill_format import (
    SKILL_FILE,
    Mention,
    PackageReport,
    _load_frontmatter,
    _Notes,
    check_package,
    package_mentions,
)
from server.memory.domain.okf_bundle import split_frontmatter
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


# ---- the catalog of built-in skills ----

BUILTIN: Literal["builtin"] = "builtin"
# The files of the agent guide, which no manifest lists.
_GUIDE_FILES = (SKILL_FILE, "reference.md")


class _File(NamedTuple):
    path: str
    size: int  # in UTF-8 bytes
    sha256: str
    text: str


@dataclass(frozen=True)
class _Builtin:
    """A skill the image holds. `files` is every file but `SKILL.md`, by path."""

    name: str
    description: str
    frontmatter: dict[str, Any]
    content: str
    files: tuple[_File, ...]
    # The folder's tracked path in the repository the image was built from.
    path: str
    # What serves it: `mentor.guide`, or the MCP skills extension.
    route: Literal["guide", "mcp"]


def _frontmatter(content: str) -> dict[str, Any]:
    """The mapping the rules' loader builds from the frontmatter of a built-in's
    `SKILL.md`. A built-in passes the package rules
    (tests/unit/test_skill_format_repository_folders.py), so it loads with a `name` and
    a `description`; one that does not fails the read instead of leaving the catalog."""
    front, _body, _found = split_frontmatter(content)
    loaded = _load_frontmatter(front, _Notes())
    if loaded is None:
        raise RuntimeError("the frontmatter of a built-in skill does not load")
    return loaded[1]


def _builtin(path: str, route: Literal["guide", "mcp"], files: list[_File]) -> _Builtin:
    content = next(f.text for f in files if f.path == SKILL_FILE)
    frontmatter = _frontmatter(content)
    return _Builtin(
        name=frontmatter["name"],
        description=frontmatter["description"],
        frontmatter=frontmatter,
        content=content,
        files=tuple(sorted(f for f in files if f.path != SKILL_FILE)),
        path=path,
        route=route,
    )


@functools.cache
def _builtins() -> dict[str, _Builtin]:
    """The built-in skills by name, in name order, read once per process. A file or a
    manifest that cannot be read raises: the catalog is never answered short."""
    guide = []
    for name in _GUIDE_FILES:
        raw = (AGENT_GUIDE_DIR / name).read_bytes()
        guide.append(_File(name, len(raw), hashlib.sha256(raw).hexdigest(), raw.decode("utf-8")))
    found = [_builtin(AGENT_GUIDE_DIR.relative_to(REPO_ROOT).as_posix(), "guide", guide)]
    entries, texts = shipped()
    for entry in entries:
        name = entry["frontmatter"]["name"]
        files = [
            _File(
                r["uri"].removeprefix(f"skill://{name}/"),
                r["size"],
                r["digest"].removeprefix("sha256:"),
                texts[r["uri"]],
            )
            for r in entry["resources"]
        ]
        tracked = (SERVED_SKILLS_DIR / name).relative_to(REPO_ROOT).as_posix()
        found.append(_builtin(tracked, "mcp", files))
    return {b.name: b for b in sorted(found, key=lambda b: b.name)}


def _notice(route: str) -> str:
    """How this server serves a built-in. The setting is read on every call. The notice
    says what the server serves, never what a client loaded."""
    if route == "guide":
        served = "It is served through `mentor.guide`."
    elif settings.mcp_skills_enabled:
        served = "It is served through the MCP skills extension."
    else:
        served = "It is not served: `mcp_skills_enabled` is off."
    return (
        f"Built into this Loom server, version {__version__}. {served} This is what the "
        "server serves, not what a client has loaded."
    )


async def handle_skill_list(input: SkillListInput) -> SkillListOutput:
    # A namespace holds no skill, so `team` lists no row.
    builtins = [] if input.kind == "team" else _builtins().values()
    rows = [SkillRow(name=b.name, kind=BUILTIN, description=b.description) for b in builtins]
    matched = [r for r in rows if skill_catalog.matches(input.query, r.name, r.description)]
    if input.count_only:
        return SkillListOutput(total=len(matched))
    answered, next_cursor = skill_catalog.page(
        matched, lambda r: (r.kind, r.namespace, r.name), cursor=input.cursor, limit=input.limit
    )
    return SkillListOutput(skills=answered, total=len(matched), next_cursor=next_cursor)


async def handle_skill_get(input: SkillGetInput) -> SkillGetOutput:
    builtin = _builtins().get(input.name) if input.kind == BUILTIN else None
    if builtin is None:
        # The one answer of every read that finds nothing: it echoes no argument.
        return SkillGetOutput()
    # `path` answers its file alone, with its text; an unknown path answers no file.
    listed = [f for f in builtin.files if not input.path or f.path == input.path]
    with_text = input.include_files or bool(input.path)
    commit = settings.build_commit
    return SkillGetOutput(
        found=True,
        name=builtin.name,
        kind=BUILTIN,
        description=builtin.description,
        # A copy: the answer never shares a value with the cached read.
        frontmatter=copy.deepcopy(builtin.frontmatter),
        notice=_notice(builtin.route),
        content=builtin.content,
        files=[
            SkillFileEntry(
                path=f.path, bytes=f.size, sha256=f.sha256, text=f.text if with_text else ""
            )
            for f in listed
        ],
        origin=SkillOrigin(source=SkillSource(path=builtin.path, commit=commit)),
        build_commit=commit,
    )
