"""Wire models of the `skill` operations."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# The bounds below keep a request parseable; the package limits are refusals with a
# code (`server.identity.domain.skill_format`), so a package over one is answered, not
# rejected. No content rule reads text past a size limit, so a check costs what one
# package costs.


class SkillFile(BaseModel):
    # The file's place in the folder, `/`-separated, relative to the folder.
    path: str = Field(max_length=512)
    # The file's text.
    text: str = Field(max_length=400_000)


class SkillCheckInput(BaseModel):
    """Report whether a skill folder passes the package rules (not whether its text is
    safe to follow) and which operations it names.

    The answer is always a report: a package that breaks a rule answers `ok=false` with
    every refusal, never an error. No content rule reads text past a size limit.
    Nothing is stored, no file is run and no model is called."""

    org: str
    namespace: str
    # Every file of the folder: `SKILL.md` at the root and the text files beside it.
    files: list[SkillFile] = Field(max_length=256)


class SkillNote(BaseModel):
    # The rule, such as `file_type`.
    code: str
    # The file the rule names, as sent; empty for a rule about the whole package.
    path: str = ""
    # The 1-based line in the file; 0 when the rule is about the file or the package.
    line: int = 0
    # The file, the line and the rule in words. It quotes no value of the package.
    message: str


class SkillOperation(BaseModel):
    # The name as the text writes it in a code span: a dotted op name or a `loom_` tool name.
    name: str
    kind: Literal["op", "tool"]
    # Whether the serving build holds the op or lists the tool.
    known: bool
    # The minimum role's name; empty for an unknown name and for a tool no op owns.
    required_role: str = ""
    # How MCP serves it on this build: `tool` (a toolset in `toolsets` lists it, or it is
    # `loom_op` or `loom_activate`, the two tools no op owns), `loom_op` (on no listing,
    # called by name through the `loom_op` tool) or `none` (not served over MCP); empty
    # when unknown.
    mcp: Literal["", "tool", "loom_op", "none"] = ""
    # The MCP toolsets whose listing carries it, as `ops.capabilities` answers them; empty
    # for an unknown name and for a tool no op owns.
    toolsets: list[str] = Field(default_factory=list)
    # The first mention: the file and its 1-based line.
    path: str
    line: int


class SkillCheckOutput(BaseModel):
    # Whether the package rules pass (`refusals` is empty), never whether the text is
    # safe to follow.
    ok: bool
    # Every rule the package breaks. A package with one is not accepted.
    refusals: list[SkillNote] = Field(default_factory=list)
    # What a reviewer may want to read; a finding refuses nothing.
    findings: list[SkillNote] = Field(default_factory=list)
    # The frontmatter's `name`; empty when the frontmatter did not load or the name rule
    # refuses the value.
    name: str = ""
    # The frontmatter's `description`; empty when the frontmatter did not load.
    description: str = ""
    # SHA-256 of the manifest `<sha256 of the file's UTF-8 bytes>  <path>\n` over every
    # file, sorted by the path's UTF-8 bytes; empty when a path rule refused or the
    # package is over its byte or file limit.
    content_sha256: str = ""
    # The package's size in UTF-8 bytes.
    bytes: int = 0
    # How many files the package holds.
    file_count: int = 0
    # The operations and MCP tools the text names in code spans, each at its first
    # mention; empty for a package over its byte or file limit, whose text is not read.
    # A report: it refuses nothing and does not change `ok`.
    operations: list[SkillOperation] = Field(default_factory=list)
