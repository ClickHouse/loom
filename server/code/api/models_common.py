"""What every code.* input shares: the identity block, the `namespaces` list rule,
and the serializer helpers that keep a disclosure off the wire until it fired.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from server.code.domain.lesson import CodeLesson
from server.core.content_tag import CONTENT
from server.core.naming import present
from server.operations.base import MCP_HIDDEN

# The overlay's own bounds (server/code/app/index/pr_overlay.py): files parsed, characters
# of diff. A file over `code_ingest_max_file_bytes` is accepted and not parsed
# (`pr_overlay.capped_read`).
PR_FILES_MAX = 50
PR_DIFF_MAX_CHARS = 1_500_000
# not a setting: a bound of the request's `working_files`, which a client reads from the op's
# schema
WORKING_FILES_MAX = 50
# not a setting: a bound of the request's `working_deleted`, which a client reads from the
# op's schema
WORKING_DELETED_MAX = 200
# not a setting: a bound of the answer's `overlay_changes`, which a client reads from the op's
# output schema; `overlay_changes_more` counts the rest
CHANGES_MAX = 200
# not a setting: the most characters of a decision's line a code answer cites
# (`CodeDecisionRef.line`), which the op's output schema publishes; a fenced line fits in
# it whole
DECISION_LINE_CHARS = 300


class _CodeIdentity(BaseModel):
    """org/namespace default to the deployment's code plane; agent/user_id
    ride along for trace attribution (never authorization)."""

    org: str = ""
    namespace: str = ""
    agent: str = "-"
    user_id: str = "-"
    # trace attribution: which integration is calling (clickgap|claude-code|…)
    consumer: str = ""


class _KeepsNamedNamespace(BaseModel):
    """Keeps the model's `namespace` as the request named it. The transport fills an
    absent `namespace` with the code plane's default only after validation
    (`gates.with_target`), so a read given `repo_group` leads with the member the caller
    named (`groups.scope_of`), never with that default, and a report over every readable
    repository is not narrowed to it (`code.agent_use`)."""

    _named_namespace: str = PrivateAttr(default="")

    @model_validator(mode="after")
    def _keep_named_namespace(self) -> Self:
        self._named_namespace = present(getattr(self, "namespace", "")) or ""
        return self

    @property
    def named_namespace(self) -> str:
        """The namespace the request named, '' when it named none."""
        return self._named_namespace


class _NamedNamespace(_CodeIdentity, _KeepsNamedNamespace):
    """The identity block, with `namespace` kept as the request named it."""


def _relative_hint(path: str) -> bool:
    return (
        len(path) <= 1024
        and _safe_path(path)
        and "." not in path.split("/")
        and "\\" not in path
        and ":" not in path
        and path.isprintable()
        and bool(path.strip())
    )


class _FocusPaths(BaseModel):
    """Paths supplied by this caller for the current lookup only."""

    focus_paths: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Prefer up to 20 active paths in close matches, empty by default.",
        json_schema_extra=MCP_HIDDEN,
    )

    @model_validator(mode="after")
    def _relative_focus(self) -> Self:
        for path in self.focus_paths:
            if not _relative_hint(path):
                raise ValueError("expected a repository-relative focus path up to 1024 characters")
        return self


class _ResultLessons(BaseModel):
    """The `lessons` a code answer carries for the files it returns."""

    # Attach `lessons`: the memories about the answer's top files (for
    # code.context_pack, a `task` briefing's only). False = none.
    # Not in the MCP listing (every session pays for it) but accepted there.
    include_lessons: bool = Field(default=True, json_schema_extra=MCP_HIDDEN)
    # The memory namespaces `lessons` reads besides the repository's team rules (over
    # MCP the caller's memory home, filled in); one the caller cannot read is skipped.
    lesson_namespaces: list[str] = Field(
        default_factory=list, max_length=4, json_schema_extra=MCP_HIDDEN
    )


def _drop_empty_lessons(data: dict[str, Any]) -> dict[str, Any]:
    """`lessons` and `lessons_left_out` stay off the wire until they say something."""
    for key in ("lessons", "lessons_left_out"):
        if not data.get(key):
            data.pop(key, None)
    return data


class _LessonsOut(BaseModel):
    # An output with its own serializer calls `_drop_empty_lessons` there: a subclass's
    # serializer replaces this one.
    @model_serializer(mode="wrap")
    def _drop_empty(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return _drop_empty_lessons(handler(self))

    # The memories about the answer's top files, best first, capped at
    # `code_result_lessons_tokens`, at what a code.search page left of its `token_budget`
    # and at the room the reply leaves; each row {path, memory_key, namespace, excerpt,
    # code_state}, with `rev`, `first_written`, `changed_since`, `code_moved`,
    # `dependencies_changed`, `dependencies_changed_more`, `dependencies_note` and
    # `supersedes_key` when set, and `source_class` (`imported` or `external`) for a memory
    # copied from outside Loom, `imported` for one that names no class or one Loom does
    # not know.
    # `code_state` is the worst state of the row's links to code in the file: `fresh`,
    # `moved`, or `changed`, `unresolved` or `missing` when that code differs from what the
    # memory was written against; `unlinked` for a row with no link whose text names a
    # file by its path, which the read has no comparison for; '' for a row that names the
    # file only in `files`. The links are checked against the repository's trunk: on an
    # answer from another branch a row that check found `fresh` or `moved` reads
    # `unknown`, with no `rev` or `code_moved`, and a `changed`, `unresolved` or
    # `missing` row reads as on trunk.
    # `rev` is the first 12 characters of the commit that link was
    # anchored at, `first_written` the day a row with a code state was first written,
    # which a later write of its text does not move. `code_state` and `rev` describe
    # the repository as indexed, not the caller's checkout. `changed_since` is
    # the commit that put its code in a `changed`, `unresolved` or `missing` state, when
    # known; `code_moved` lists its links to code in the file that is now at another path
    # or symbol than the memory was written against, each a code link's non-empty fields:
    # where the code is (`path`, with `symbol`, `start_line` and `end_line` for a
    # definition), its `state` (with `changed_since` when it changed) and what the
    # memory's text still calls it (`was_path`, with `was_symbol` for a definition);
    # `dependencies_changed` names up to five definitions that code calls or reads and that
    # changed since the memory was written, on an answer from trunk whose row's code is
    # `fresh` or `moved`, `dependencies_changed_more` counts the others, and
    # `dependencies_note` says both in a sentence;
    # `supersedes_key` the key of the older row it replaces.
    lessons: list[CodeLesson] = Field(default_factory=list)
    # How many rows about those files the lessons' token cap, a cut or the reply's room left
    # out (a task briefing's reply pages its lessons instead), with the rows another row
    # read for the answer supersedes.
    lessons_left_out: int = 0


class CodeDecisionRef(BaseModel):
    """One decision or constraint a code answer cites: a row `memory.for_file` lists for a
    path (`via: path`), or a decision a linked run recorded (`via: run`)."""

    memory_key: str
    # The namespace that holds the row: the repository's trunk code namespace for a
    # path-linked row.
    namespace: str
    kind: Literal["decision", "constraint"] = "decision"
    # The row's line as `memory.for_file` lays it out (a run's: `scenario -> outcome`), at
    # most 300 characters, fence included. Copied text on it is fenced on every transport.
    line: Annotated[str, CONTENT] = Field(default="", max_length=DECISION_LINE_CHARS)
    via: Literal["path", "run"] = "path"
    # The run that recorded it; '' for a path-linked row.
    run_id: str = ""


class _PrPostImage(BaseModel):
    """An open PR's post-image sent by the caller, for the ops whose `pr_number`
    overlays the PR on the index. A caller holding the PR's checkout (a CI review
    job) sends the changed files' text and the PR's diff, and the overlay parses
    them instead of reading `refs/pull/N/head` from a git mirror, so any Loom on
    the service answers, one with no mirror (yet) included. Read for this
    request only: nothing sent here is written to the index or stored."""

    # Repo-relative path -> the file's full text at the PR's head, for the files the PR adds
    # or modifies (at most 50, within the request body cap; one over
    # `code_ingest_max_file_bytes` is not parsed). Needs `pr_number`.
    pr_files: dict[str, str] = Field(
        default_factory=dict, max_length=PR_FILES_MAX, json_schema_extra=MCP_HIDDEN, fail_fast=True
    )
    # The PR's unified diff against its merge-base (at most 1,500,000 characters):
    # its hunks say which functions the PR modifies, its paths name the files it
    # deletes, and its `index` lines name each file's old blob.
    pr_diff: str = Field(default="", max_length=PR_DIFF_MAX_CHARS, json_schema_extra=MCP_HIDDEN)
    # The PR's head and base commits as the caller knows them; they label the
    # answer (`overlay_head_sha`) and never reach git. '' = derived from the text.
    pr_head_sha: str = Field(default="", max_length=64, json_schema_extra=MCP_HIDDEN)
    pr_base_sha: str = Field(default="", max_length=64, json_schema_extra=MCP_HIDDEN)

    @model_validator(mode="after")
    def _check_post_image(self) -> _PrPostImage:
        if not (self.pr_files or self.pr_diff):
            return self
        if not int(getattr(self, "pr_number", 0) or 0):
            raise ValueError("pr_files and pr_diff need the pr_number they belong to")
        for path in self.pr_files:
            if not _safe_path(path):
                raise ValueError(f"pr_files path {path!r} is not a repo-relative path")
        return self


# What describes a commit the server holds, a pull request or several namespaces: not with a
# working tree.
_NOT_A_WORKING_TREE = ("pr_number", "pr_files", "pr_diff", "merge_sha", "at_commit", "presence")


class _WorkingTree(BaseModel):
    """Edited files of the caller's checkout, committed or not, that the answer describes in
    place of their indexed text. Read for this request only: the text is not written to the
    index, stored or logged. Refused with 403 `WRONG_REPOSITORY` when the namespace indexes
    another repository, or not the path of a file sent."""

    # Repo-relative path -> the file's full text as the checkout holds it, for each edited or
    # new file (at most 50, within the request body cap). A file the answer could not use is
    # in `overlay_unused` and is answered from the index. Not with `pr_number`, `merge_sha`,
    # `at_commit` or `presence`.
    working_files: dict[str, str] = Field(
        default_factory=dict,
        max_length=WORKING_FILES_MAX,
        json_schema_extra=MCP_HIDDEN,
        fail_fast=True,
    )
    # Repo-relative paths the checkout no longer holds, a renamed file's old path included
    # (at most 200): their index rows are left out of the answer.
    working_deleted: list[str] = Field(
        default_factory=list,
        max_length=WORKING_DELETED_MAX,
        json_schema_extra=MCP_HIDDEN,
        fail_fast=True,
    )
    # The unified diff of the same edits (at most 1,500,000 characters): its hunks say which
    # functions were modified. Needs the files it changes; `code.review_brief` needs it.
    working_diff: str = Field(
        default="", max_length=PR_DIFF_MAX_CHARS, json_schema_extra=MCP_HIDDEN
    )

    @model_validator(mode="after")
    def _check_working_tree(self) -> Self:
        if not (self.working_files or self.working_deleted or self.working_diff):
            return self
        for name in _NOT_A_WORKING_TREE:
            if getattr(self, name, None):
                raise ValueError(f"working_files describe the checkout; leave out {name}")
        if not (self.working_files or self.working_deleted):
            raise ValueError("working_diff needs its files: send the files the diff changes")
        for path in (*self.working_files, *self.working_deleted):
            if not _safe_path(path):
                raise ValueError(f"working tree path {path!r} is not a repo-relative path")
        if both := self.working_files.keys() & set(self.working_deleted):
            raise ValueError(f"{min(both)!r} is in both working_files and working_deleted")
        return self


def _safe_path(path: str) -> bool:
    parts = path.split("/")
    return bool(path) and not path.startswith("/") and ".." not in parts and "" not in parts


def _trim_namespaces(v: list[str]) -> list[str]:
    """A `namespaces` list on the wire: trimmed, 1..128 characters each,
    duplicates removed in order (code.search fan-out and code.symbol presence share
    the rule)."""
    out: list[str] = []
    for raw in v:
        ns = raw.strip()
        if not ns or len(ns) > 128:
            raise ValueError("each namespaces entry must be 1..128 characters")
        if ns not in out:
            out.append(ns)
    return out


_GIT_SHA = re.compile(r"[0-9a-f]{7,64}")


def _git_sha(v: str) -> str:
    """A commit id on the wire: empty, or 7..64 hex characters (a SHA-1 or
    SHA-256 object name, full or abbreviated), lower-cased. These values
    reach `git` as revision arguments — at once, or later from the index
    state they are stored in — where anything else could be read as an
    option (`--output=<path>` makes `git log` write a file)."""
    sha = v.strip().lower()
    if sha and not _GIT_SHA.fullmatch(sha):
        raise ValueError("must be a commit sha: 7..64 hex characters")
    return sha


def _lead_namespaces(namespace: str, namespaces: list[str]) -> list[str]:
    """`namespace`, when named and absent from a non-empty list, leads it; a
    blank or "-" namespace names none."""
    if namespaces and present(namespace) and namespace not in namespaces:
        return [namespace, *namespaces]
    return namespaces


def _drop_empty_presence_keys(data: dict[str, Any]) -> dict[str, Any]:
    """The presence block is on the wire only when it fired: an empty
    `presence` / `summary` is dropped from the payload."""
    if not data.get("presence"):
        data.pop("presence", None)
    if not data.get("summary"):
        data.pop("summary", None)
    return data


def _lead_first(data: dict[str, Any]) -> dict[str, Any]:
    """The `lead` block first on the wire when it holds an entry, off it otherwise: an
    agent reads the answers a text search cannot give before the source."""
    lead = data.pop("lead", None)
    return {"lead": lead, **data} if lead else data


def _drop_unfired_symbol_blocks(data: dict[str, Any]) -> dict[str, Any]:
    """The neighbours block and the citing documents ride only when they
    fired, so a plain lookup's payload carries neither."""
    if not data.get("documented_in"):
        data.pop("documented_in", None)
    if not data.get("neighbours"):
        for k in ("neighbours", "anchors", "neighbour_tokens", "anchors_capped"):
            data.pop(k, None)
    return data


def _drop_unset_symbol_context(data: dict[str, Any]) -> dict[str, Any]:
    """The uses and ranking disclosures ride only when they say something:
    `uses` when a read answered (an empty list is an answer), `uses_skipped`
    when a requested read did not, `uses_tokens` when a block was budgeted,
    `picked_by` when context was given. Otherwise the key is off the wire."""
    if data.get("uses") is None:
        data.pop("uses", None)
    if not data.get("uses_skipped"):
        data.pop("uses_skipped", None)
    if not data.get("uses_tokens"):
        data.pop("uses_tokens", None)
    if not data.get("picked_by"):
        data.pop("picked_by", None)
    if not data.get("hierarchy"):
        data.pop("hierarchy", None)  # only a type with edges carries it
    return _drop_unset_resolved_by(data)


def _drop_unset_resolved_by(data: dict[str, Any]) -> dict[str, Any]:
    """`resolved_by` rides only when a tolerant form bound the name; an
    exact hit's payload omits it."""
    if not data.get("resolved_by"):
        data.pop("resolved_by", None)
    return data


class OverlayUnused(BaseModel):
    """A changed file the answer did not use: its index rows answer for it."""

    path: Annotated[str, CONTENT]
    # too_large (over `code_ingest_max_file_bytes`) | not_parsed (its parse failed, or no
    # text was sent for a file the diff changes) | over_cap (past the files one request
    # reads) | language (the index reads no symbols, or no calls, of its language) | busy
    # (it was not read to its end in the request's time: ask again)
    reason: str


class OverlayChangeWire(BaseModel):
    """One call, definition or citation that the edits changed."""

    # added | removed | moved (it is at another line now, a citation also in another file) |
    # unresolved (it names a definition or a file the edits remove)
    change: str
    path: Annotated[str, CONTENT]
    # The line in the sent text; for `removed` and `unresolved` the indexed line. 0 for a
    # citation that names no line: of a path, an error code or a registration string.
    line: int
    # The indexed line; 0 for `added`, and where `line` is 0.
    was_line: int = 0
    # The calling function's qualified name; "" for a definition or a citation.
    caller: Annotated[str, CONTENT] = ""
    # The called function's qualified name, or the definition's; for a citation, its text.
    callee: Annotated[str, CONTENT] = ""


class _WorkingTreeOut(BaseModel):
    # On the wire only for a request that sent a working tree, each field only when it says
    # something: an output that inherits this passes its payload through
    # `_drop_unset_overlay`.

    # The changed files the answer did not use, each with the reason.
    overlay_unused: list[OverlayUnused] = Field(default_factory=list)
    # What the edits changed among the rows this answer read (at most 200).
    overlay_changes: list[OverlayChangeWire] = Field(default_factory=list, max_length=CHANGES_MAX)
    # How many changes `overlay_changes` leaves out.
    overlay_changes_more: int = 0
    # True when the sent text was compared with the index. Without it, no
    # `overlay_changes` means "not compared", never "no difference".
    overlay_changes_known: bool = False


_OVERLAY_KEYS = ("overlay", "overlay_head_sha", "overlay_added", "overlay_note")


def _drop_unset_overlay(data: dict[str, Any]) -> dict[str, Any]:
    """The overlay disclosure rides only when the request named a PR (`pr_number`) or sent a
    working tree: `overlay: true` with the head the post-image came from, or
    `overlay: false` with the reason. A request without one omits the keys, and an empty key
    of `_WorkingTreeOut` is omitted."""
    if not data.get("overlay") and not data.get("overlay_note"):
        for k in _OVERLAY_KEYS:
            data.pop(k, None)
    for k in _WorkingTreeOut.model_fields:
        if not data.get(k):
            data.pop(k, None)
    return data
