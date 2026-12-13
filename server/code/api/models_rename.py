"""Wire models of `code.rename_plan`: a rename as a diff `git apply` takes, with what the
plan could not bind. Field order is reply order."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from server.code.api.models_common import _CodeIdentity
from server.code.domain.rename.patch import APPLY_LINE
from server.operations.base import MCP_HIDDEN

RenameVerdict = Literal[
    "complete",
    "review_unresolved",
    "capped",
    "invalid_identifier",
    "shadowing",
    "ambiguous",
    "unavailable",
]


class CodeRenamePlanInput(_CodeIdentity):
    name: str = Field(default="", description="Definition name, or path:line of its own line.")
    symbol_id: str = ""  # an index symbol id; wins over name
    new_name: str = Field(min_length=1, max_length=200)
    changed_paths: list[str] = Field(
        default_factory=list,
        max_length=5_000,
        description="Paths you changed since as_of; never edited.",
    )
    # Not listed over MCP, where every listed field is paid for on every turn: the reply's
    # `mentions_unlisted` step names it, and MCP accepts it by name.
    include_mentions: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    offset: int = Field(default=0, ge=0, description="next_offset of the previous page.")
    # Every page's diff joined in `diff`, no paging: HTTP and the CLI. Not listed over MCP,
    # which refuses it: a whole plan can pass the reply size.
    format: Literal["json", "patch"] = Field(default="json", json_schema_extra=MCP_HIDDEN)


class RenameTarget(BaseModel):
    symbol_id: str
    qualified_name: str
    kind: str
    site: str = Field(description="path:line of the definition.")
    tier: str
    scope: Literal["module", "member", "nested"]
    old_name: str
    new_name: str


class RenameUnresolved(BaseModel):
    site: str = Field(description="path:line:text of the site, the text cut to 100 characters.")
    cause: str = Field(description="Its step is the reply's next_steps[cause].")


class RenameCandidate(BaseModel):
    symbol_id: str
    site: str
    qualified_name: str = ""
    kind: str = ""


class RenameFile(BaseModel):
    path: str
    old_blob: str
    new_blob: str
    edits: int = 0


class CodeRenamePlanOutput(BaseModel):
    verdict: RenameVerdict
    epistemic: Literal["exact", "lower_bound"] = "lower_bound"
    causes: list[str] = Field(default_factory=list)
    next_steps: dict[str, str] = Field(default_factory=dict)
    as_of: str = ""
    target: RenameTarget | None = None
    files_count: int = 0
    edits_count: int = 0
    unresolved_count: int = 0
    mentions_count: int = 0
    # complete on page 1, empty on later pages
    unresolved: list[RenameUnresolved] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)  # page 1 with include_mentions
    candidates: list[RenameCandidate] = Field(default_factory=list)  # ambiguous only
    files: list[RenameFile] = Field(default_factory=list)  # this page's files
    diff: str = ""
    next_offset: int | None = None
    plan_id: str = ""
    trace_run_id: str = ""
    patch_command: str = ""
    apply: str = APPLY_LINE
    local_check: str = ""
