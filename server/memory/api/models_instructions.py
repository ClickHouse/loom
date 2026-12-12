"""memory.instructions_sync — which memories a repository's instruction files carry.

A line Loom adds to `AGENTS.md` or `CLAUDE.md` ends with a marker,
`<!-- loom:<12 hex>.<8 hex> -->`: the first 12 hex digits of the memory's id and the first
8 of its content hash. A client reads the markers on the repository's default branch and
sends them; the server records each memory's ref in `loom.memory_instruction_refs`, per
namespace: `present` while a line carries it, `declined` when the line went away or a
review refused it, `kept` when a reviewer kept a line Loom proposed to remove. Each
namespace keeps a watermark, the newest default-branch commit applied there, so a stale
checkout never undoes a newer sync. `memory.get` and `memory.get_by_id` show a memory's
refs as `instruction_refs`.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from server.memory.domain.instruction_lines import parse_marker

MARKER_PATTERN = r"^loom:[0-9a-f]{12}\.[0-9a-f]{8}$"


class InstructionMarker(BaseModel):
    # The marker as a file carries it: "loom:<12 hex>.<8 hex>".
    marker: str = Field(pattern=MARKER_PATTERN)
    # The file holding the marker, relative to the repository's root. Required in `markers`,
    # where a marker counts only in a file Claude Code or Codex loads (AGENTS.md, CLAUDE.md,
    # AGENTS.override.md, .claude/rules/**/*.md) and the others answer as unmatched; '' in
    # `declined` and `kept` keeps the stored path.
    path: str = Field(default="", max_length=256)
    # In `markers`: the clients that load a file holding the marker at `commit`. Empty:
    # present, but it hides the memory from no client. Ignored in `declined` and `kept`.
    loaded_by: list[Literal["claude-code", "codex"]] = Field(default_factory=list, max_length=2)

    @property
    def id12(self) -> str:
        """The 12 hex digits of the memory id the marker names."""
        return parse_marker(self.marker)[0]

    @property
    def sha8(self) -> str:
        """The 8 hex digits of the content hash the marker carries."""
        return parse_marker(self.marker)[1]


class InstructionsSyncInput(BaseModel):
    """Record which memories a repository's instruction files carry at one default-branch
    commit, and the lines a reviewer declined or kept."""

    org: str
    # The repository: its "repo:<10 hex>" tag, or a remote URL the tag is computed from.
    repo: str = Field(min_length=1, max_length=512)
    # The repository's "owner/name", shown beside a memory's refs; '' keeps the stored one.
    repo_name: str = Field(default="", max_length=200)
    # The default-branch commit the markers were read at; '' when `markers` is empty.
    commit: str = Field(default="", pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})?$")
    # The commit's time, in epoch seconds; with `commit`. More than a day ahead of the
    # server's clock is refused.
    committed_at: int = Field(default=0, ge=0, le=4_294_967_295)
    # Every marker in a loaded file on the default branch at `commit`. A namespace whose
    # watermark is at or past `committed_at` ignores them.
    markers: list[InstructionMarker] = Field(default_factory=list, max_length=2000)
    # Markers a review refused (a removed line, a closed rules PR, "decline N").
    declined: list[InstructionMarker] = Field(default_factory=list, max_length=200)
    # Markers of lines a reviewer kept where a Loom PR proposed removing them.
    kept: list[InstructionMarker] = Field(default_factory=list, max_length=200)
    # Declines to undo, each the 12 hex digits of a memory id; one with no stored ref is
    # unmatched.
    undeclined: list[Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]] = Field(
        default_factory=list, max_length=200
    )
    # The namespaces to record in, each needing writer access. Empty: the namespaces the
    # token writes, at most 16.
    namespaces: list[str] = Field(default_factory=list, max_length=16)
    # Namespaces recorded in when the token may write them and skipped otherwise.
    optional_namespaces: list[str] = Field(default_factory=list, max_length=3)
    # Also record in the memory namespaces the caller took up, when the token may write them.
    include_taken_up: bool = False

    @model_validator(mode="after")
    def _commit_pairs(self) -> Self:
        if bool(self.commit) != bool(self.committed_at):
            raise ValueError("commit and committed_at go together")
        if self.markers and not self.commit:
            raise ValueError("markers need the commit they were read at")
        # A marker with no path would count as outside the loaded files, and its memory's
        # present ref would be declined.
        if any(not m.path for m in self.markers):
            raise ValueError("markers need the path of the file that holds them")
        return self


class InstructionsSyncOutput(BaseModel):
    # True when at least one namespace's watermark was older than `committed_at`.
    applied: bool = False
    # Refs this call wrote as present.
    present: int = 0
    # Refs this call wrote as declined, or whose rewrite it declined.
    declined: int = 0
    # Refs this call wrote as kept.
    kept: int = 0
    # Declines this call undid.
    undeclined: int = 0
    # Entries that resolved to no memory, to several, or sat outside a loaded file.
    unmatched: int = 0
    # Why nothing was recorded: no_namespace (no namespace to write), not_writable (every
    # named namespace refuses writes; `refused_namespace` names one the token reads), or
    # too_many_namespaces (send `namespaces`). '' when the call ran.
    reason: Literal["", "no_namespace", "not_writable", "too_many_namespaces"] = ""
    # With not_writable: the first named namespace the token reads but cannot write.
    refused_namespace: str = ""
    # Namespaces the call tried that the token reads but cannot write and that hold a memory
    # of an entry left unmatched; for a `markers` entry only while that namespace's
    # watermark is older than `committed_at`. At most 4.
    unwritable_namespaces: list[str] = Field(default_factory=list, max_length=4)


class InstructionRef(BaseModel):
    # The repository, as "repo:<10 hex>".
    repo: str
    # The repository's "owner/name"; '' when no sync named it.
    repo_name: str = ""
    # The file holding the memory's line; '' when unknown.
    path: str = ""
    # The default-branch commit the ref was recorded at; '' for a review's decline or keep.
    commit: str = ""
    # present: a loaded file carries the memory's marker; kept: present, and a reviewer kept
    # the line when a Loom PR proposed removing it; declined: the line went away or a
    # review refused it.
    state: Literal["present", "kept", "declined"]
    # True when the ref's hash is the memory's current hash.
    current: bool
    # True when the line holds an older version and a review declined the rewrite to the
    # memory's current version.
    rewrite_declined: bool = False
