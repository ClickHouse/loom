"""knowledge.covering's wire models: the document sections that describe a file or a
symbol of a repository, nearest first."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.knowledge.api.models_anchors import CheckStateOut, MarkOut
from server.knowledge.domain.text_owner import TextOwner
from server.memory.domain.use_guidance import UseGuidance


class KnowledgeCoveringInput(BaseModel):
    """The sections that describe one file or one symbol of a repository."""

    org: str
    # The session namespace; the transport checks it as a read.
    namespace: str
    # The file's path from the repository root, as the code index names it. Exactly one of
    # `path` and `symbol`.
    path: str = Field(default="", max_length=1024)
    # A qualified name (`Invoice.total`, `auth::verify`) or `path#Name`. Exactly one of
    # `path` and `symbol`.
    symbol: str = Field(default="", max_length=512)
    # The repository: its id (`repo:<10 hex>` or the 10 hex), any of its code namespaces,
    # or its owner/name or remote URL.
    repo: str = Field(min_length=1, max_length=256)
    # Other readable namespaces or collections to read beside the default scope; each is
    # checked as a read (403 for the first the caller cannot read). `@me` is your own files.
    namespaces: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=16
    )
    # At most this many rows, nearest first (1-50, default 10).
    limit: int = Field(default=10, ge=1, le=50)


class CoveringAnchor(BaseModel):
    """The anchor that ties a section to the file or symbol."""

    # The declaration as written: `#Invoice.total`, `src/billing/**`, `validateToken`.
    declared: str
    channel: Literal["frontmatter", "inline", "automatic"]
    kind: Literal["symbol", "file", "glob"]
    # Where it resolved: the file (symbol, file) or the glob's literal prefix ('' for none).
    path: str = ""
    # A symbol's name without its module part (`Invoice.total`); '' otherwise.
    name: str = ""
    # A symbol's lines at the commit the anchor was last checked at; 0 otherwise.
    start_line: int = 0
    end_line: int = 0
    # True when it follows code changes; false for coverage only (globs, files with no
    # cited name).
    tracks: bool


class CoveringRow(BaseModel):
    """One section that describes the file or symbol, by its nearest anchor."""

    namespace: str
    source_uri: str
    title: str
    # Where the document's text is changed.
    text_owner: TextOwner
    # How lines name the section: `docs/specs/auth.md › Token validation` for a
    # repository document, else `[source_uri] Title › Heading`.
    location: str
    # The section's address (heading, or path joined with ` > `, `[2]` for a duplicate);
    # '' for the document level.
    section: str
    section_path: list[str] = Field(default_factory=list)
    # 1 unless the section is the n-th of siblings with the same heading path.
    section_ordinal: int = 1
    # The section's body hash on trunk (normalized as `section_sha256` everywhere).
    section_sha256: str
    anchor: CoveringAnchor
    # The nearest anchor's class: symbol, then file, then glob.
    rank_class: Literal["symbol", "file", "glob"]
    # The section's open mark: its code mark, or for the document level its source mark
    # when it has no code mark; the demoting one when two qualify. Null when unmarked.
    mark: MarkOut | None = None
    use_guidance: UseGuidance
    # Whether coding sessions' file hooks offer this row, and why not: its namespace is not
    # one your sessions read (`not_taken_up`), the coding agent loads the file by itself
    # (`host_loaded`), or its glob has no literal directory (`glob_without_prefix`).
    in_hook: bool
    not_in_hook: Literal["", "not_taken_up", "host_loaded", "glob_without_prefix"] = ""


class KnowledgeCoveringOutput(BaseModel):
    # The repository's id (10 hex); the request's `repo` as sent when it is unknown.
    repo: str
    # Its trunk code namespace; '' when unknown or unreadable.
    code_namespace: str
    # Nearest first: symbol anchors, file anchors, then globs (longest literal prefix
    # first); inside each, marked sections first.
    rows: list[CoveringRow]
    # Readable covering sections before `limit`.
    total: int
    # The repository's check state: whether the marks follow its code.
    checked: CheckStateOut
