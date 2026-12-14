"""The sentences Loom answers an agent or a person about its documents, worded once.

`TEMPLATES` holds every fixed template and `REFUSALS` every refusal, each under its key
of the string catalogue; the functions below pick and fill them: how a write that stored
nothing names the live revision (`conflict_note`), where a document's text is fixed
(`write_mode`, `fix_clause`, `get_line`), what a marked section's note says (`hit_note`,
`mark_note`), a repository's check state (`check_line`), an anchor warning
(`warning_text`) and how a line names a section (`location`). A template's `[...]` part
is printed only when every value it names is set (`_fill`). Pure: no I/O."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from server.knowledge.domain.sections import ALT_SEPARATOR
from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS
from server.memory.domain import code_change, review_policy, trust

if TYPE_CHECKING:
    from server.knowledge.domain.anchor_grammar import AnchorWarning
    from server.knowledge.domain.text_owner import TextOwner
    from server.knowledge.domain.write_outcome import DocumentCurrent

WriteMode = Literal[
    "publish",
    "draft",
    "protected",
    "repository",
    "source",
    "source_draft",
    "source_protected",
    "file",
    "file_protected",
    "file_refused",
]
# a reader's review verdict on a document that is not a repository's
ReaderVerdict = Literal["publish", "draft", "locked", "review_required"]
TrustClass = Literal["possibly_stale", "code_changed_body", "code_moved", "back"]
NAMED = 2  # anchors a note and a lean hit name before "+N more"
COMMIT_CHARS = 12  # every commit a sentence prints; fields carry the full sha
BRANCH_FIX_ONCE = "A mark your branch already fixes clears at the merge: don't confirm it."
LEAVE_DRAFT = "a draft waiting for review already changes this section: leave it"
# how a sentence names a repository to a caller who cannot read it, when the document
# names it by no reference of its own: the namespace's default, or nothing on the page
DEFAULT_REPOSITORY = "this namespace's default repository"
UNREADABLE_REPOSITORY = "a repository you cannot read"
NO_SOURCE_NAME = "its source"
_LEVEL = " (level with the index)"  # check.checked's tail when the check is level

TEMPLATES: dict[str, str] = {
    # How a note names a writer (`actor_label`) and when it wrote (`written_when`).
    "actor.person": "{name} (person)",
    "actor.agent": "{name} (agent)",
    "actor.worker": "Loom ({name})",
    "written_when": "{at:%Y-%m-%d %H:%M} UTC",
    # Where to fix a section's text, by write mode (`fix_clause`).
    "fix.publish": "fix it with knowledge.upsert",
    "fix.draft": "your fix will be held as a draft for review",
    "fix.protected": "protected: tell the user what should change",
    "fix.repository": "fix {repo_path} in {repo} and commit",
    "fix.source": "fix it in {source_name}",
    "fix.source_draft": "fix it in {source_name}",
    "fix.source_protected": "fix it in {source_name}",
    "fix.file": "upload a new revision",
    "fix.file_protected": "protected: tell the user what should change",
    "fix.file_refused": (
        "uploads by agents are refused here; tell the user a new revision is needed"
    ),
    "LEAVE_DRAFT": LEAVE_DRAFT,
    # How to change a document, on knowledge.get (`get_line`).
    "get.publish": "send expected_revision: {revision} when you write this document",
    "get.unnumbered": (
        "write this document without expected_revision: it has no revision number yet, and "
        "that write numbers it"
    ),
    "get.draft": "your write will be held as a draft for review",
    "get.protected": "protected: only a person can change it",
    "get.repository": (
        "edit {repo_path} in {repo} and commit; if you are not working in that repository, "
        "tell the user"
    ),
    "get.source": "fix it in {source_name}; an edit here lasts until the next sync",
    "get.source_draft": (
        "fix it in {source_name}; an edit here is held as a draft for review and lasts until "
        "the next sync"
    ),
    "get.source_protected": (
        "fix it in {source_name}; Loom's copy is protected, so an edit here is refused"
    ),
    "get.file": "upload a new revision",
    "get.file_protected": "protected: only a person can change it",
    "get.file_refused": (
        "uploads by agents are refused here; tell the user a new revision is needed"
    ),
    # A marked section's note on a hit (`hit_note`) and on a mark (`mark_note`).
    "hit.label": " (code_state={state})",
    "hit.not_checked_since": " (not checked since {c}: {reason})",
    "hit.not_checked": " (not checked: {reason})",
    "hit.unreadable": (
        " (may be stale: the code this section describes changed since it was written; "
        "treat it as unverified, or ask someone who can read the repository)"
    ),
    "hit.changed_body": (
        "the body of {a1} changed in {c}[, now {n_at}; update the names in this section]"
        "[; {a2}][; +{n} more]; the section may still hold; {fix}"
    ),
    "hit.changed": (
        "the code this section describes changed: {p1}[; {p2}][; +{n} more]; check the code "
        "before relying on it; {fix}"
    ),
    "hit.changed_part": (
        "{a} ({signature_or_body})[, now {n_at}], anchored at {c_anchored}, changed in {c}"
    ),
    "hit.missing": (
        "the code this section describes is gone, changed in {c}: {edit1}[; {edit2}]"
        "[; +{n} more]; {fix}"
    ),
    "hit.unresolved": (
        "{a} was renamed or removed and could not be followed, changed in {c}: {edit1}"
        "[; {edit2}][; +{n} more]; {fix}"
    ),
    "hit.moved": "code moved: {moved_note}; update the names in this section",
    "hit.returned": (
        "code is back to the text this section was written against: {a1}[; {a2}][; +{n} more]"
    ),
    "edit.automatic": (
        "the section names `{name}`, which no longer exists: update or remove that name"
    ),
    "edit.frontmatter_path": "the `{declared_in}:` entry `{declared}` matches no file",
    "edit.frontmatter_symbol": "the `{declared_in}:` entry `{declared}` names no definition",
    "edit.inline": "the `loom:covers` line names `{declared}`",
    "once.indexed": code_change.INDEXED + ".",
    "BRANCH_FIX_ONCE": BRANCH_FIX_ONCE,
    "synth_stale": "[Loom: this section may be stale: {what_changed}, {c}]",
    # the commit is printed only to a caller who reads the mark's repositories
    "synth_stale_unread": "[Loom: this section may be stale: {what_changed}]",
    "cannot_check.code": "Only someone who can read {repos} can check this; ask a steward who can",
    # A repository's check state (`check_line`) and its reason (`reason_words`).
    "check.checked": "Loom has checked {repo} up to {c}",
    "check.checked_unread": "Loom has checked {repo}",
    "check.behind": "{repo}: checks are {lag} behind the index (checked up to {c})",
    "check.behind_unread": "{repo}: checks are behind the index",
    "check.failing": "{repo}: anchor checks fail: {error}",
    "check.failing_unread": "{repo}: anchor checks fail",
    "check.backfilling": (
        "{repo}: Loom is anchoring existing documents; marks start when it finishes"
    ),
    "check.not_checked": "{repo}: not checked: {reason}",
    "check.documents_off": (
        "{repo}: repository documents are off, so its Markdown files are not checked "
        "(loom docs enable --repo {repo_arg})"
    ),
    "reason.no_mirror": "no git mirror on this server",
    "reason.worker_off": "the anchor worker is off",
    "reason.not_indexed": "the repository is not indexed",
    "reason.unknown": "unknown to this server, or you cannot read it",
    "reason.behind": "checks trail the indexed code",
    "reason.failing": "the last checks failed",
    "reason.backfilling": "existing documents are still being anchored",
    # What is wrong with an anchor a write could not track (`warning_text`).
    "warning.bad_syntax": "`{declared}` is not an anchor: {detail}",
    "warning.bad_loom_repo": (
        "loom-repo: `{declared}` names no repository: write it as code.repos lists it "
        "(`widgets` or `acme/widgets`), with its host (`github.com/acme/widgets`), or by its id"
    ),
    "warning.no_repository_scope": (
        "this document names no repository: add a line such as `loom-repo: acme/widgets` (a "
        "repository as code.repos lists it) to its frontmatter, or set the namespace's default "
        "repository (document_repo)"
    ),
    "warning.limit_exceeded": "anchors past {detail} are not tracked",
    # a commit is printed only to a caller who reads every repository of the scope
    "warning.glob_matches_nothing": "{declared} matches no file[ at {c}]",
    "warning.glob_matches_nothing_repos": (
        "{declared} matches no file in this document's repositories"
    ),
    "warning.glob_ambiguous_repositories": (
        "`{declared}` matches files in more than one of this document's repositories, so it is "
        "not tracked"
    ),
    "warning.repository_unknown": (
        "repository `{declared}` is unknown to this server, or you cannot read it"
    ),
    "warning.repository_unknown_default": (
        "the namespace's default repository is unknown to this server, or you cannot read it"
    ),
    "warning.symbol_not_found": "`{declared}` names no definition[ at {c}]",
    "warning.symbol_ambiguous": (
        "`{declared}` names several definitions[ at {c}]: write it with its file (`path#Name`)"
    ),
    "warning.symbol_ambiguous_repositories": (
        "`{declared}` is defined in more than one of this document's repositories, so it is "
        "not tracked: write it with its file (`path#Name`)"
    ),
    "warnings_note": "Stored; {n} anchor{s} {is_are} not tracked: {first}[; +{more} more].",
    # How a line names a section (`location`): a repository's document by its file, any
    # other by its address and title. The document level and the preamble drop the
    # heading part.
    "hook.location_repository": "{repo_path} › {heading_path}",
    "hook.location": "[{source_uri}] {title} › {heading_path}",
}

REFUSALS: dict[str, str] = {
    # `expected_revision: 0` (create only) at an address that holds a live document.
    "conflict_create_only": "Not written: a document already exists at {uri} (revision {r}).",
    # `expected_revision: N` with another revision live.
    "conflict": (
        "Not written: {uri} is at revision {r} (by {actor_label}, {written_when}); you read "
        "{expected}. Read it again (knowledge.get) and redo your edit on it."
    ),
    # As `conflict`, for a live revision whose row records no writer (a server without
    # sign-in records none).
    "conflict_no_actor": (
        "Not written: {uri} is at revision {r} (written {written_when}); you read {expected}. "
        "Read it again (knowledge.get) and redo your edit on it."
    ),
    # `expected_revision: N` at an address where nothing is live.
    "conflict_nothing_live": (
        "Not written: no document is live at {uri}; you read revision {expected}. Read it "
        "again (knowledge.get) before you write it."
    ),
    # Any `expected_revision` at a live document no write numbered (revision 0, a row older
    # than revision numbers): no value names it; a text write without one numbers it.
    "conflict_unnumbered": (
        "Not written: {uri} has no revision number yet, so expected_revision cannot name "
        "it. Read it again (knowledge.get), redo your edit on it and send it without "
        "expected_revision."
    ),
    # A text write to a repository's document by anyone but the mirror (423).
    "mirrored_from_repository": (
        "{uri} is mirrored from {repo_path} in {repo}; edit that file and commit (if you are "
        "not working in that repository, tell the user). The mark clears when the commit "
        "reaches trunk; never confirm a section you changed in an unmerged branch."
    ),
}

_WORKER_PREFIX = "worker:"


def actor_label(actor: str) -> str:
    """How a note names a writer (`server.memory.app.provenance.writer_actor`): `dana
    (person)` for `human:dana`, `ci-bot (agent)` for `process:ci-bot` and any other
    token's actor, what a source's refusal calls a Loom worker that owns its documents'
    source fields, `Loom (<name>)` for another worker; '' for none."""
    if not actor:
        return ""
    if actor in SOURCE_METADATA_OWNERS:
        return SOURCE_METADATA_OWNERS[actor]
    if actor.startswith(_WORKER_PREFIX):
        return TEMPLATES["actor.worker"].format(name=actor.removeprefix(_WORKER_PREFIX))
    if review_policy.is_person(actor):
        return TEMPLATES["actor.person"].format(name=actor.removeprefix(trust.HUMAN_PREFIX))
    return TEMPLATES["actor.agent"].format(name=actor.removeprefix(trust.PROCESS_PREFIX))


def written_when(at: datetime | None) -> str:
    """`2026-12-12 10:04 UTC` for a time stored in UTC (naive) or with an offset; '' for
    none."""
    if at is None:
        return ""
    utc = at.astimezone(UTC) if at.tzinfo is not None else at
    return TEMPLATES["written_when"].format(at=utc)


def conflict_note(source_uri: str, current: DocumentCurrent, *, expected: int) -> str:
    """The sentence of a write that stored nothing because `current`, the live document,
    is not the revision it named (`expected`, 0 for create only)."""
    label = actor_label(current.actor)
    if current.written_at is None:  # nothing live: a live revision has its write time
        key = "conflict_nothing_live"
    elif current.revision == 0:
        key = "conflict_unnumbered"
    elif expected == 0:
        key = "conflict_create_only"
    else:
        key = "conflict" if label else "conflict_no_actor"
    return REFUSALS[key].format(
        uri=source_uri,
        r=current.revision,
        actor_label=label,
        written_when=written_when(current.written_at),
        expected=expected,
    )


def refusal_text(code: str, **fields: Any) -> str:
    """The refusal `code` filled with `fields`; a field it names and `fields` lacks raises
    KeyError."""
    return REFUSALS[code].format_map(fields)


_OPTIONAL = re.compile(r"\[([^\[\]]*)\]")
_NAMES = re.compile(r"\{(\w+)")


def _fill(key: str, **fields: Any) -> str:
    """TEMPLATES[key] filled with `fields`, each `[...]` part dropped unless every value it
    names is set."""

    def part(m: re.Match[str]) -> str:
        return m.group(1) if all(fields[n] for n in _NAMES.findall(m.group(1))) else ""

    return _OPTIONAL.sub(part, TEMPLATES[key]).format_map(fields)


def _c(commit: str) -> str:
    return commit[:COMMIT_CHARS]


# ---- Served marks: what a reader is told of a document's marks (marks_read.served) ----


@dataclass(frozen=True)
class ServedPlace:
    path: str
    name: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class ServedClose:
    at: datetime
    how: str
    by: str
    by_kind: str
    by_channel: str
    note: str
    revision: int
    commit: str  # '' for a caller who cannot read the part's repository
    commit_author: str


@dataclass(frozen=True)
class ServedPart:
    key: str
    kind: str
    channel: str
    declared: str
    declared_in: str
    repo_id: str  # the part's repository ('' for a source)
    code_namespace: str  # its trunk code namespace; '' for a caller who cannot read it
    change_readable: bool  # the caller reads the part's repository
    state: str
    change_kind: str
    open: bool
    # '' and None for a caller who cannot read the part's repository
    anchored_commit: str
    first_commit: str
    latest_commit: str
    latest_author: str
    place: ServedPlace | None
    was: ServedPlace | None
    opened_at: datetime
    returned_at: datetime | None
    closed: ServedClose | None


@dataclass(frozen=True)
class ServedMark:
    """One open mark as one reader is told it."""

    mark_id: str
    cause: Literal["code", "source"]
    section_key: str
    section: str  # the section's address; '' for the document level
    section_path: tuple[str, ...]
    repo_ids: tuple[str, ...]  # the repositories of its open parts
    code_namespaces: tuple[str, ...]
    # parallel to repo_ids: the display name to a reader, else the reference the
    # document declares (marks_read.declared_label)
    repo_labels: tuple[str, ...]
    worst_state: str
    demotes: bool
    sorts_last: bool
    change_readable: bool  # the caller reads every part's repository
    # '' unless change_readable
    first_commit: str
    latest_commit: str
    latest_commit_author: str
    section_sha256: str
    opened_at: datetime
    changed_at: datetime
    parts: tuple[ServedPart, ...]
    # every open changed part is a body change its repository labels instead of demoting
    body_label: bool

    @property
    def open_parts(self) -> list[ServedPart]:
        return [p for p in self.parts if p.open]


@dataclass(frozen=True)
class CheckView:
    """One repository's check state as a note needs it."""

    # the display name to a reader, else the reference the document declares
    repo_label: str
    state: str
    reason: str
    # '' and 0 for a caller who cannot read the repository
    checked_commit: str
    lag_s: int
    error: str
    documents_off: bool
    anchored: bool  # the trunk holds a live anchor
    repo_id: str
    readable: bool


# ---- Where a section is ----

_HEADING_PART = " › {heading_path}"


def location(owner: TextOwner, *, source_uri: str, title: str, section_path: Sequence[str]) -> str:
    """How a line names a section: `docs/specs/auth.md › Token validation` for a
    repository's document, else `[source_uri] Title › Heading`; the heading part is left
    out for the document level and the preamble (an empty `section_path`). Filled without
    `_fill`, whose `[...]` would take the address's brackets for an optional part."""
    if owner.kind == "repository":
        key, fields = "hook.location_repository", {"repo_path": owner.repo_path or source_uri}
    else:
        key, fields = "hook.location", {"source_uri": source_uri, "title": title}
    template = TEMPLATES[key]
    if not section_path:
        template = template.replace(_HEADING_PART, "")
    if key == "hook.location" and not title:
        template = template.replace(" {title}", "")
    return template.format_map({**fields, "heading_path": ALT_SEPARATOR.join(section_path)})


# ---- Where the text is fixed ----


def write_mode(owner: TextOwner, verdict: ReaderVerdict = "publish") -> WriteMode:
    """How a reader changes a document of `owner` under the review `verdict` it would
    get: a repository's document only in its repository, whatever the verdict."""
    if owner.kind == "repository":
        return "repository"
    return _MODES[owner.kind][verdict]


_MODES: dict[str, dict[str, WriteMode]] = {
    # review_required reads as protected: knowledge.upsert drafts rather than refuses
    "loom": {
        "publish": "publish",
        "draft": "draft",
        "locked": "protected",
        "review_required": "protected",
    },
    "source": {
        "publish": "source",
        "draft": "source_draft",
        "locked": "source_protected",
        "review_required": "source_protected",
    },
    # an ingest is never held as a draft: the policy refuses an agent's upload
    "file": {
        "publish": "file",
        "draft": "file_refused",
        "locked": "file_protected",
        "review_required": "file_refused",
    },
}


def _owner_fields(owner: TextOwner) -> dict[str, str]:
    return {
        "repo_path": owner.repo_path,
        "repo": owner.repo_name or owner.repo,
        "source_name": owner.source_name or NO_SOURCE_NAME,
    }


def fix_clause(owner: TextOwner, mode: WriteMode, *, draft_clears: bool) -> str:
    """Where a reader fixes a marked section: leave it to the waiting draft that already
    changes it, else by write mode."""
    if draft_clears:
        return LEAVE_DRAFT
    return TEMPLATES[f"fix.{mode}"].format_map(_owner_fields(owner))


def get_line(owner: TextOwner, mode: WriteMode, *, revision: int) -> str:
    """knowledge.get's line on how to change the document: the revision to send as
    `expected_revision`, or where its text is owned. A live revision no write numbered
    (0) is named by no value, so its writer sends none."""
    key = "get.unnumbered" if mode == "publish" and revision == 0 else f"get.{mode}"
    return TEMPLATES[key].format_map({**_owner_fields(owner), "revision": revision})


# ---- A marked section's note ----


def _anchor(p: ServedPart) -> str:
    """The anchor as a note names it: where it was written against, else as declared."""
    if p.kind == "symbol":
        name = p.was.name if p.was and p.was.name else p.declared.removeprefix("#")
    elif p.kind == "file":
        name = p.was.path if p.was else p.declared
    else:
        name = p.declared
    return f"`{name}`"


def _now_at(p: ServedPart) -> str:
    """Where the part's code is now, when not where it was anchored; '' otherwise."""
    if p.place is None or p.place == p.was:
        return ""
    if p.kind != "symbol":
        return f"`{p.place.path}`"
    lines = f":{p.place.start_line}-{p.place.end_line}" if p.place.start_line > 0 else ""
    return f"`{p.place.name}` at {p.place.path}{lines}"


def _edit(p: ServedPart) -> str:
    """The edit that drops a part whose code is gone, by how it was declared."""
    if p.channel == "automatic":
        name = p.was.name if p.was and p.was.name else p.declared.removeprefix("#")
        return TEMPLATES["edit.automatic"].format(name=name)
    if p.channel == "frontmatter":
        key = "edit.frontmatter_symbol" if p.kind == "symbol" else "edit.frontmatter_path"
        return TEMPLATES[key].format(declared_in=p.declared_in, declared=p.declared)
    return TEMPLATES["edit.inline"].format(declared=p.declared)


def _changed_part(p: ServedPart) -> str:
    return _fill(
        "hit.changed_part",
        a=_anchor(p),
        signature_or_body=p.change_kind or "body",
        n_at=_now_at(p),
        c_anchored=_c(p.anchored_commit),
        c=_c(p.latest_commit),
    )


def _gone_part(p: ServedPart) -> str:
    return _changed_part(p) if p.state == "changed" else _edit(p)


def _code_group(parts: Sequence[tuple[ServedPart, ServedMark]], n: int, fix: str) -> str:
    """The note of the changed, unresolved and missing parts, worst first, worded by the
    worst state; `n` parts past the named ones."""
    first, second = parts[0][0], parts[1][0] if len(parts) > 1 else None
    if first.state == "changed" and all(m.body_label for _, m in parts):
        return _fill(
            "hit.changed_body",
            a1=_anchor(first),
            c=_c(first.latest_commit),
            n_at=_now_at(first),
            a2=_anchor(second) if second else "",
            n=n,
            fix=fix,
        )
    if first.state == "changed":
        return _fill(
            "hit.changed",
            p1=_changed_part(first),
            p2=_changed_part(second) if second else "",
            n=n,
            fix=fix,
        )
    return _fill(
        "hit.missing" if first.state == "missing" else "hit.unresolved",
        a=_anchor(first),
        c=_c(first.latest_commit),
        edit1=_gone_part(first),
        edit2=_gone_part(second) if second else "",
        n=n,
        fix=fix,
    )


def _moved_link(p: ServedPart) -> dict[str, Any]:
    """A moved part as `code_change.moved_note` reads a memory's relocated link."""
    place, was = p.place, p.was
    assert place is not None and was is not None
    return {
        "path": place.path,
        "symbol": place.name,
        "start_line": place.start_line,
        "end_line": place.end_line,
        "was_path": was.path,
        "was_symbol": was.name,
    }


_RANK = code_change.STATE_RANK


def _lead(parts: Sequence[tuple[ServedPart, ServedMark]], fix: str) -> str:
    """The first non-empty group, in the order code changes, moves, returns; the parts
    past its first NAMED and every later group's count as `+N more`. A returned part
    is no alarm: alone it says the code is back."""
    code = sorted(
        (x for x in parts if x[0].state in ("changed", "unresolved", "missing")),
        key=lambda x: -_RANK[x[0].state],
    )
    moved = [x for x in parts if x[0].state == "moved" and x[0].place and x[0].was]
    back = [x for x in parts if x[0].state == "returned"]
    groups = [g for g in (code, moved, back) if g]
    if not groups:
        return ""
    lead, later = groups[0], sum(len(g) for g in groups[1:])
    n = max(len(lead) - NAMED, 0) + later
    if lead is code:
        return _code_group(code, n, fix)
    if lead is moved:
        note = code_change.moved_note([_moved_link(p) for p, _ in moved[:NAMED]])
        return TEMPLATES["hit.moved"].format(moved_note=note + (f"; +{n} more" if n else ""))
    return _fill(
        "hit.returned",
        a1=_anchor(back[0][0]),
        a2=_anchor(back[1][0]) if len(back) > 1 else "",
        n=n,
    )


def reason_words(state: str, reason: str) -> str:
    """Why a repository is not checked, in words; '' when it is."""
    if state == "checked":
        return ""
    return TEMPLATES[f"reason.{reason}" if state == "not_checked" else f"reason.{state}"]


def _not_checked(check: CheckView) -> str:
    reason = reason_words(check.state, check.reason)
    if check.checked_commit:
        return TEMPLATES["hit.not_checked_since"].format(c=_c(check.checked_commit), reason=reason)
    return TEMPLATES["hit.not_checked"].format(reason=reason)


def _clauses(
    marks: Sequence[ServedMark],
    checks: Sequence[CheckView],
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
) -> list[str]:
    """The bracketed clauses of a note: a repository not checked, a change the caller
    cannot read (whose parts are then left out), and what changed."""
    out: list[str] = []
    unchecked = [c for c in checks if c.state != "checked"]
    if unchecked:
        out.append(_not_checked(unchecked[0]))
    code = [m for m in marks if m.cause == "code"]
    if any(not m.change_readable for m in code):
        out.append(TEMPLATES["hit.unreadable"])
    parts = [(p, m) for m in code if m.change_readable for p in m.open_parts]
    lead = _lead(parts, fix_clause(owner, mode, draft_clears=draft_clears))
    if lead:
        out.append(f" ({lead})")
    return out


def _label(marks: Sequence[ServedMark], checks: Sequence[CheckView]) -> str:
    """The section's code state as its note's label: `unknown` when a repository is not
    checked, else its worst open part's; '' when every part is back (it reads fresh)."""
    if any(c.state != "checked" for c in checks):
        return TEMPLATES["hit.label"].format(state="unknown")
    states = [p.state for m in marks if m.cause == "code" for p in m.open_parts]
    alarms = [s for s in states if s in _RANK and s != "returned"]
    return TEMPLATES["hit.label"].format(state=max(alarms, key=_RANK.__getitem__)) if alarms else ""


def hit_note(
    marks: Sequence[ServedMark],
    checks: Sequence[CheckView],
    *,
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
) -> str:
    """A search hit's note, with its leading space: the code state label, then what
    changed, where to fix the text and what to check; '' when nothing applies. `marks`
    are the open marks that apply to the hit, already served to its reader; `checks`
    the repositories of its section's anchors and marks."""
    clauses = _clauses(marks, checks, owner, mode, draft_clears)
    return _label(marks, checks) + "".join(clauses) if clauses else ""


def _bare(clause: str) -> str:
    return clause.removeprefix(" (").removesuffix(")")


def mark_note(
    mark: ServedMark,
    check: CheckView | None,
    *,
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
) -> str:
    """One mark's note as `hit_note` words it, without the label and the brackets."""
    clauses = _clauses([mark], [check] if check else [], owner, mode, draft_clears)
    return "; ".join(_bare(c) for c in clauses)


def trust_class(mark: ServedMark) -> TrustClass:
    """How a list counts the mark: possibly stale when it ranks its section lower, else a
    body change its repository labels, else code moved, else back (every open part
    returned: counted nowhere)."""
    if mark.demotes:
        return "possibly_stale"
    states = {p.state for p in mark.open_parts}
    if "changed" in states:
        return "code_changed_body"
    return "code_moved" if "moved" in states else "back"


def cannot_check_note(mark: ServedMark) -> str:
    """Who can check a mark whose change the caller cannot read, naming each repository
    as the caller may see it; '' when the caller reads it all."""
    if mark.change_readable:
        return ""
    unread = {p.repo_id for p in mark.parts if not p.change_readable}
    labels = [
        label for rid, label in zip(mark.repo_ids, mark.repo_labels, strict=True) if rid in unread
    ]
    return TEMPLATES["cannot_check.code"].format(repos=", ".join(labels or [UNREADABLE_REPOSITORY]))


_FIRST_CLAUSE = {
    "changed": TEMPLATES["hit.changed"].partition(":")[0],
    "missing": TEMPLATES["hit.missing"].partition(",")[0],
    "unresolved": TEMPLATES["hit.unresolved"].partition(",")[0],
}


def synth_stale_line(mark: ServedMark) -> str:
    """The line a synthesis window carries before a section with a demoting mark: the
    first clause of its note (its worst open code part's, as `_lead` orders them) and the
    commit that marked it."""
    first = max(
        (p for p in mark.open_parts if p.state in _FIRST_CLAUSE),
        key=lambda p: _RANK[p.state],
        default=None,
    )
    clause = _FIRST_CLAUSE[first.state if first else "changed"]
    what_changed = clause.format(a=_anchor(first) if first else "")
    if not mark.latest_commit:  # a repository the caller cannot read
        return TEMPLATES["synth_stale_unread"].format(what_changed=what_changed)
    return TEMPLATES["synth_stale"].format(what_changed=what_changed, c=_c(mark.latest_commit))


def _read(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)


def once_per_reply(hits: Iterable[Any]) -> str:
    """What a reply says once of the knowledge hits it serves (each a model or its dump):
    that a code state describes the repository as indexed, and that a mark a branch
    already fixes clears at the merge when a repository document's section is marked;
    '' when no hit names code."""
    served = list(hits)
    said: list[str] = []
    if any(str(_read(h, "code_state") or "") in _RANK for h in served):
        said.append(TEMPLATES["once.indexed"])
    if any(
        _read(_read(h, "text_owner") or {}, "kind") == "repository" and _read(h, "stale_anchors")
        for h in served
    ):
        said.append(BRANCH_FIX_ONCE)
    return " ".join(said)


# ---- Check state ----


def _lag(seconds: int) -> str:
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{seconds // 3600} h"


def _state_line(check: CheckView) -> str:
    fields = {
        "repo": check.repo_label,
        "c": _c(check.checked_commit),
        "lag": _lag(check.lag_s),
        "error": check.error,
        "reason": reason_words(check.state, check.reason),
    }
    if check.state in ("not_checked", "backfilling"):
        return TEMPLATES[f"check.{check.state}"].format_map(fields)
    line = TEMPLATES[f"check.{check.state}" + ("" if check.readable else "_unread")].format_map(
        fields
    )
    level = check.state == "checked" and check.readable and check.lag_s == 0
    return line + _LEVEL if level else line


def check_line(check: CheckView) -> str:
    """A repository's check state in one line, the only wording of it: with its own
    Markdown off, that line alone when its trunk holds no anchor, else after the state."""
    if not check.documents_off:
        return _state_line(check)
    off = TEMPLATES["check.documents_off"].format(
        repo=check.repo_label, repo_arg=shlex.quote(check.repo_label)
    )
    return f"{_state_line(check)}; {off}" if check.anchored else off


# ---- Anchor warnings ----


def _warning_form(w: AnchorWarning) -> tuple[str, dict[str, str]]:
    declared, detail = w.declared, w.detail
    if w.code == "bad_syntax":
        if detail == "loom-repo":
            return "warning.bad_loom_repo", {"declared": declared}
        return "warning.bad_syntax", {"declared": declared, "detail": detail}
    if w.code == "limit_exceeded":
        return "warning.limit_exceeded", {"detail": detail}
    if w.code == "glob_matches_nothing":
        if detail == "repositories":
            return "warning.glob_matches_nothing_repos", {"declared": declared}
        if detail == "ambiguous_repositories":
            return "warning.glob_ambiguous_repositories", {"declared": declared}
        return "warning.glob_matches_nothing", {"declared": declared, "c": _c(detail)}
    if w.code == "repository_unknown":
        if declared:
            return "warning.repository_unknown", {"declared": declared}
        return "warning.repository_unknown_default", {}
    if w.code == "symbol_unresolved":
        if detail == "ambiguous_repositories":
            return "warning.symbol_ambiguous_repositories", {"declared": declared}
        reason, _, head = detail.partition("@")
        key = "warning.symbol_ambiguous" if reason == "ambiguous" else "warning.symbol_not_found"
        return key, {"declared": declared, "c": _c(head)}
    return "warning.no_repository_scope", {}


def warning_text(w: AnchorWarning, *, with_commit: bool = True) -> str:
    """What is wrong with one anchor (or the document's anchors), in one sentence;
    `with_commit` False leaves out the commit its detail names, for a caller who does not
    read every repository of the document's scope."""
    key, fields = _warning_form(w)
    if not with_commit and "c" in fields:
        fields["c"] = ""
    return _fill(key, **fields)


def warnings_note(warnings: Sequence[AnchorWarning]) -> str:
    """The sentence of a write stored with anchors it could not track: how many, and the
    first; '' for none."""
    if not warnings:
        return ""
    n = len(warnings)
    return _fill(
        "warnings_note",
        n=n,
        s="" if n == 1 else "s",
        is_are="is" if n == 1 else "are",
        first=warning_text(warnings[0]),
        more=n - 1,
    )
