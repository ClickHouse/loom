"""Wire models of the `skill` operations."""

from __future__ import annotations

from typing import Any, Literal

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


class SkillListInput(BaseModel):
    """List the skills this server holds: the ones built into its image.

    A built-in skill is product text, the same for every tenant, and read-only.
    `kind="team"` answers no row: a namespace holds no skill of its own."""

    org: str
    namespace: str
    # Which skills: `builtin` (the ones the server image holds), `team` (the ones a
    # namespace holds) or `all`; default `all`.
    kind: Literal["team", "builtin", "all"] = "all"
    # Keep the skills whose name or description holds this text, in any case; empty
    # (the default) keeps every skill.
    query: str = Field(default="", max_length=128)
    # Skills per page; default 50.
    limit: int = Field(default=50, ge=1, le=200)
    # The `next_cursor` of the previous page; empty (the default) for the first page.
    cursor: str = Field(default="", max_length=1024)
    # Answer `total` and no rows; default false.
    count_only: bool = False


class SkillRow(BaseModel):
    # The namespace that holds the skill; empty for a built-in.
    namespace: str = ""
    # The frontmatter's `name`.
    name: str
    # `builtin` for a skill the server image holds, `team` for one a namespace holds.
    kind: Literal["team", "builtin"]
    # The frontmatter's `description`.
    description: str = ""


class SkillListOutput(BaseModel):
    # The page's skills, by name, each as `{namespace, name, kind, description}`; empty
    # with `count_only`.
    skills: list[SkillRow] = Field(default_factory=list)
    # How many skills match `kind` and `query`, over every page.
    total: int = 0
    # Pass as `cursor` for the next page; empty on the last page and with `count_only`.
    next_cursor: str = ""


class SkillGetInput(BaseModel):
    """Read one skill: its `SKILL.md`, its frontmatter and the files beside it.

    A skill that does not exist answers `found=false` with every other field empty: an
    unknown built-in name, and every `kind="team"` read, because a namespace holds no
    skill of its own. `notice` says how this server serves the skill, never what a
    client loaded."""

    org: str
    namespace: str
    # The skill's name, as `skill.list` answers it.
    name: str = Field(max_length=512)
    # `builtin` reads a skill the server image holds, `team` one a namespace holds;
    # default `team`.
    kind: Literal["team", "builtin"] = "team"
    # Fill `text` on every entry of `files`; default false answers each file's size and
    # digest without its text.
    include_files: bool = False
    # Answer in `files` only this file, with its text; a path the skill does not hold
    # answers no file, and empty (the default) lists every file.
    path: str = Field(default="", max_length=512)


class SkillFileEntry(BaseModel):
    # The file's place in the folder, `/`-separated, relative to the folder.
    path: str
    # The file's size in UTF-8 bytes.
    bytes: int
    # SHA-256 of the file's UTF-8 bytes, in hex.
    sha256: str
    # The file's text; empty unless `include_files` is set or `path` names the file.
    text: str = ""


class SkillSource(BaseModel):
    # The repository's address; empty for a built-in, whose commit names the release.
    repo: str = ""
    # The folder's path in the repository.
    path: str = ""
    # The commit the files are from; for a built-in, the serving build's commit.
    commit: str = ""


class SkillOrigin(BaseModel):
    # Where the skill's files come from.
    source: SkillSource = Field(default_factory=SkillSource)


class SkillGetOutput(BaseModel):
    # Whether the skill exists and the caller may read it; when false, every other
    # field is empty.
    found: bool = False
    # The namespace that holds the skill; empty for a built-in.
    namespace: str = ""
    # The frontmatter's `name`.
    name: str = ""
    # `builtin` for a skill the server image holds, `team` for one a namespace holds.
    kind: Literal["", "team", "builtin"] = ""
    # The frontmatter's `description`.
    description: str = ""
    # The mapping the frontmatter of `SKILL.md` loads to.
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    # What to know before reading the text: for a built-in, the server's version and how
    # this server serves the skill (`mentor.guide`, the MCP skills extension, or not at
    # all while `mcp_skills_enabled` is off), never what a client loaded.
    notice: str = ""
    # `SKILL.md`, as stored.
    content: str = ""
    # Every other file of the skill, by path, each as `{path, bytes, sha256, text}`;
    # with `path`, that file alone.
    files: list[SkillFileEntry] = Field(default_factory=list)
    # Where the files come from, as `source: {repo, path, commit}`; for a built-in, its
    # tracked path at the serving build's commit, with `repo` empty.
    origin: SkillOrigin = Field(default_factory=SkillOrigin)
    # The commit of the serving build; empty when the build does not know it.
    build_commit: str = ""
