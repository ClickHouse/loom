"""memory.for_file — what Loom knows about one file, shaped for the moment
before an edit.

A constraint an agent must respect while editing `src/x.cpp` ("never call
allocate() here", "this file is generated — edit the template") is only
useful if it arrives BEFORE the edit, without the agent remembering to
search. The plugin's PreToolUse hook on Edit/Write calls this op with the
target path and injects the rendered block as additional context. Memories
reach a file through the `files[]` facet the extractor fills, when an entry is
the file's path, a tail of it (a bare file name, `search/handler.py`) or an
absolute path that ends in it, never by the file's name alone under another
directory; or through a link to code in it (`server.memory.app.code_links`).

Read-only, VIEWER. Rows tagged `constraint` sort first, then pinned, then
confidence; a row the conflict check linked to an older one of its namespace is
placed above it (two typed decisions keep their order). In `rendered` a decision
or constraint prints whole, outside `token_budget`, up to the
`memory_for_file_whole_tokens` ceiling between them (one that would pass it is
named on a closing line); the other rows are cut at `token_budget` (its header
and removal footer always print, and its "… more" line whenever a row is left
out). `extra_namespaces` (a repository's primary code namespace, where its team
file rules and design decisions live) runs the same query per readable
namespace, merged in the same order, team rows marked with their author. Where
the deployment's default scope is `all_mine`
(`memory_search_default_namespace_scope`) and the request names its repository
(a `repo:` tag), the rows the caller wrote in their other own namespaces are
read as well, by those tags; they follow the others in the places `top_k` and
`token_budget` leave, each on one capped line that names its namespace. With
`include_taken_up` the first three memory namespaces the caller took up are read
too, in one statement, for the rows whose `files` name the path: at most two of
each, after every other row and on top of `top_k`, each on one capped line that
names its namespace and author, outside `token_budget`; a row tagged for a
repository (`repo:<id>`) is served only to a request that carries that tag, and
the taken-up namespaces past the third are named in `namespaces_skipped`. Each
hit carries its `source_resource_id` and its `verification` state; a
decision's rendered line carries the source after its value. `printed` names
the rows `rendered` prints, each with its line there, so a reader that was
already given a line can leave it out; a team row, a decision and a constraint
are marked `binding`, to be left in.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from server.memory.api.models_common import without_unscoped_fields
from server.memory.api.models_crud import CodeLink
from server.memory.domain.code_change import CodeState
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.fact_scope import FactScope, wire_of
from server.memory.domain.trust import VerificationState
from server.memory.domain.use_guidance import UseGuidance


class MemoryForFileInput(BaseModel):
    org: str
    namespace: str
    # The file's path from the repository's root ("src/Storages/MergeTreeData.cpp"); a
    # path with no directory is the root's file of that name.
    path: str = Field(min_length=1, max_length=1024)
    # Optional tag filter (any-of), e.g. the "repo:<id>" tags the coding plugins send
    # for a checkout with a remote. Empty = no tag filter. With no `extra_namespaces`,
    # the first "repo:" tag names the repository whose code links are read.
    tags: list[str] = Field(default_factory=list, max_length=16)
    # At most this many rows, across every namespace read but the taken-up ones.
    top_k: int = Field(default=8, ge=1, le=50)
    # Cap on the rendered block's rows other than decisions and constraints, which print
    # whole outside it; the hook injects `rendered` verbatim. The header, removal footer and
    # "… more" line can exceed it: the header and footer always print, the "… more" line
    # whenever a row is left out.
    token_budget: int = Field(default=300, ge=50, le=4000)
    # Conflicted rows are still live facts a reader should see; duplicates,
    # superseded and rejected rows are not.
    include_conflicted: bool = True
    # The repository's primary code namespace (its team file rules and design decisions),
    # read beside `namespace`. Each is checked for read access like `namespace` would be
    # and skipped silently when unreadable; its rows carry `namespace` and render as
    # "Team rule (by <actor>):", or "Decision (by <actor>):" for a decision, which carries
    # its source. The tag filter applies to `namespace` (and its `repo:` tags to the
    # caller's other own namespaces), never to these: a code namespace is already the
    # repository's.
    extra_namespaces: list[str] = Field(default_factory=list, max_length=2)
    # Also read the first three memory namespaces the caller took up, beyond `namespace`
    # and `extra_namespaces`, for rows about the file: at most two of each, after the
    # other rows and on top of `top_k`. Default false.
    include_taken_up: bool = False


class _MemoryForFileHit(BaseModel):
    memory_key: str
    memory_type: str
    # The stored JSON text, cut at 600 bytes (a decision or constraint at 48 bytes a token
    # of the memory_for_file_whole_tokens ceiling); `rendered` prints it decoded. The full
    # row is a memory.get away.
    value: str
    # True when `value` was cut.
    value_truncated: bool = False
    tags: list[str] = Field(default_factory=list)
    confidence: float = 1.0
    pinned: bool = False
    status: str = "active"
    agent: str = ""
    updated_at: datetime | None = None
    # Where the row lives: the request's namespace, one of its extra_namespaces,
    # another of the caller's own namespaces, for a row the caller wrote there (a
    # deployment whose default scope is all_mine), or a namespace the caller took up.
    namespace: str = ""
    # Who wrote the row (`human:<subject>` / `process:<subject>`);
    # a team row (rule or decision) renders with it.
    actor: str = ""
    # Set when this row and an older one of the same namespace
    # are cross-linked by the conflict check (`conflict_with`): the first older row's
    # key, author and kind (`decision`, or `rule` for any row that is not a decision).
    # This row is placed above it.
    supersedes_key: str = ""
    supersedes: str = ""
    supersedes_kind: Literal["rule", "decision", ""] = ""
    matched_files: list[str] = Field(default_factory=list)
    # Where the row was cited from (a document section, a file, a URL); '' when unset.
    source_resource_id: str = ""
    # The row's attestation (`memory.verify`), as on memory.get; an attested row whose value
    # was cut and has no stored hash reads stale.
    verification: VerificationState = "none"
    # The worst state of the row's links to code in the file, compared with the
    # repository's indexed head: `fresh`, `moved`, `changed` (that code changed since the
    # row was written), `unresolved` (renamed or removed and not followed) or `missing`
    # (gone). '' when it holds no such link; `rendered` marks its line `unlinked` when
    # its text names a file by its path.
    code_state: CodeState | Literal[""] = ""
    use_guidance: UseGuidance | None = None
    # True when the row's recheck time has passed: still served, but check it at its source
    # and confirm (memory.verify) or replace it; `rendered` marks its line `recheck due`.
    recheck_due: bool = False
    # The row's links to code in the file that are now at another path or symbol than it
    # was written against, each with where the code is and what the row's text still calls
    # it (`was_path`, `was_symbol`); `rendered` names them on the row's line.
    code_moved: list[CodeLink] = Field(default_factory=list)
    # The PR or issue whose merge or close makes the row out of date; off the wire when
    # none does.
    event: EventFlag | None = None
    # Where the row applies, from its tags, as on memory.get; only on a scoped row.
    fact_scope: FactScope = "everywhere"
    # The branch a branch row is kept for; only on a branch row.
    fact_branch: str = ""

    @model_validator(mode="after")
    def _scope(self) -> _MemoryForFileHit:
        self.fact_scope, self.fact_branch = wire_of(self.tags)
        return self

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.event is None:
            data.pop("event", None)
        return without_unscoped_fields(data)


class _MemoryForFilePrintedRow(BaseModel):
    # Where the row lives, as on its hit.
    namespace: str
    memory_key: str
    # The row's line in `rendered`, as printed there: the row for this file, with its
    # code state there.
    line: str
    # True for a team row, a decision or a constraint: it states what holds for the
    # file, so a reader leaves its line in under every file that names it.
    binding: bool = False


class MemoryForFileOutput(BaseModel):
    @model_serializer(mode="wrap")
    def _omit_zero_instruction_drops(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        # A request that names no repository, or whose repository's instruction files
        # carry none of these rows, pays no tokens for the count.
        data: dict[str, Any] = handler(self)
        if not self.in_instruction_file_dropped:
            data.pop("in_instruction_file_dropped", None)
        return data

    # The path matched, normalised to repo-relative form.
    path: str
    # Number of `hits` returned (after the `top_k` cut, with the taken-up rows).
    total: int
    # Matching rows: `constraint`-tagged first, then pinned, then by confidence,
    # then newest; a row the conflict check linked to an older one of its namespace is
    # placed above it (two typed decisions keep their order). The rows the caller wrote in
    # their other namespaces (a deployment whose default scope is all_mine) follow these,
    # in the same order among themselves. The rows of the taken-up namespaces
    # (`include_taken_up`) are last, namespace by namespace in the take-up order.
    hits: list[_MemoryForFileHit]
    # Prompt-ready block: decisions and constraints whole, the other rows cut at token_budget;
    # a row the caller wrote in another of their namespaces on one capped line, in the room
    # the others left; a taken-up namespace's row on one capped line that names its
    # namespace and author, after the other rows and outside token_budget. A row that
    # names code says on its line its code state, the commit
    # its link was anchored at and the day it was first written, and one sentence after the
    # header says
    # what was compared: no code for an unlinked row, the repository as indexed for the
    # others, never the caller's checkout. Empty when total == 0.
    rendered: str = ""
    # Size of `rendered` at 4 chars per token; 0 when it is empty.
    tokens_estimate: int = 0
    # True when `token_budget` or the decision ceiling left rows out of `rendered`; `hits`
    # still lists them. A taken-up namespace's row is never left out.
    truncated: bool = False
    # The rows `rendered` prints, in its order, each with its line there: a reader that
    # was already given that line removes it, unless the row is `binding`. These are the
    # rows the op records as served to the agent. Not in the MCP result, which would
    # repeat `rendered`.
    printed: list[_MemoryForFilePrintedRow] = Field(default_factory=list)
    # Rows the read selected that the memory authority no longer serves at the revision
    # read (rewritten, retired, deleted, redacted or expired since): dropped with no
    # refill, so a short answer says why. 0 with ClickHouse as the only authority.
    stale_dropped: int = 0
    # Rows left out because an instruction file of the request's repository (the
    # `X-Loom-Repo` header) already carries them, at their current text, in a file the
    # request's client loads. Absent when 0.
    in_instruction_file_dropped: int = 0
    # The memory namespaces the caller took up that `include_taken_up` left unread: the
    # read stops at three.
    namespaces_skipped: list[str] = Field(default_factory=list)
