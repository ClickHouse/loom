"""The anchors of a document as writes and reads answer them: the code its sections
describe, and what is wrong with the anchors it could not track."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from server.knowledge.domain.anchor_grammar import AnchorKind, AutoOffBy, Channel, WarningCode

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
    # Why the anchor only says which code the section covers: `glob`, a file anchor
    # whose section cites none of its names (`file_no_names`), or a file anchor where
    # automatic anchors are off (`auto_off`); '' for one that tracks.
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


class AutomaticOut(BaseModel):
    """Whether the names a document writes as code become anchors, and what turned them
    off."""

    allowed: bool
    # The first switch that turned them off: `repository`, `excluded_path`, `namespace`,
    # `document` or `frontmatter`; '' when allowed, when the document names no
    # repository, or when only a marker above its first heading turns them off ('' in
    # `off_sections`).
    off_by: AutoOffBy | Literal[""] = ""
    # The repository's exclusion glob that matched, when `off_by` is `excluded_path`.
    excluded_by: str = ""
    # The addresses of the sections a `<!-- loom:auto-anchors off -->` marker turns off
    # ('' for the whole document, when the marker sits above the first heading).
    off_sections: list[str] = []


class DocumentRulesOut(BaseModel):
    """A namespace's rules for its documents' anchors."""

    namespace: str
    # The id of the repository this namespace's documents describe when nothing in a
    # document names one; '' for none.
    document_repo: str = ""
    # That repository's owner/name, for a caller who reads it; '' otherwise.
    document_repo_name: str = ""
    # The repository as the administrator wrote it (a URL as host/owner/name), for every
    # member.
    document_repo_ref: str = ""
    # Whether the names repository-scope documents here write as code become anchors.
    document_auto_anchors: bool = True
    # Who last switched `document_auto_anchors`, and when (UTC).
    auto_anchors_set_by: str = ""
    auto_anchors_set_at: datetime | None = None
    # Who last changed the rules, and when (UTC).
    updated_by: str = ""
    updated_at: datetime | None = None
