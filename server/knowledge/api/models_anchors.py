"""The anchors of a document as writes and reads answer them: the code its sections
describe, and what is wrong with the anchors it could not track."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from server.knowledge.domain.anchor_grammar import AnchorKind, Channel, WarningCode

AnchorState = Literal["fresh", "moved", "changed", "missing", "pending", "unresolved"]
CoverageOnly = Literal["", "glob", "file_no_names", "auto_off"]


class AnchorWarningOut(BaseModel):
    """What is wrong with one anchor or with the document's anchors; the document is
    stored either way."""

    code: WarningCode
    # The anchor as written; '' for a document-wide warning.
    declared: str = ""
    # Where it was declared: `frontmatter`, `inline` or `automatic`; '' document-wide.
    channel: Channel | Literal[""] = ""
    # The section's address; '' for the document level.
    section: str = ""
    # A machine detail: the bad rule, the limit, the reference that named no repository.
    detail: str = ""


class AnchorOut(BaseModel):
    """One anchor of a document: what a section declares it describes, and how the code
    it names stands."""

    anchor_key: str
    # The section's address; '' for the document level.
    section: str
    section_key: str
    channel: Channel
    kind: AnchorKind
    # The anchor as written.
    declared: str
    state: AnchorState
    # Why an `unresolved` anchor did not resolve: `repository_unknown`, `ambiguous`,
    # `not_found`, `not_indexed` or `no_repository_scope`; '' otherwise.
    reason: str = ""
    # True when the anchor follows code changes: a symbol, or a file whose section cites
    # names it defines.
    tracks: bool
    # Why the anchor only says which code the section covers: `glob`, or a file anchor
    # whose section cites none of its names (`file_no_names`); '' for one that tracks.
    coverage_only: CoverageOnly = ""
    # The code details below go only to a caller who reads the repository; for any
    # other caller they are empty and `code_details` is False.
    code_details: bool = False
    repo_id: str = ""
    path: str = ""
    name: str = ""
    start_line: int = 0
    end_line: int = 0
    # The commit the anchor was taken at, and the one it was last checked at.
    anchored_commit: str = ""
    checked_commit: str = ""
