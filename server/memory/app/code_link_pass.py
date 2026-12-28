"""What one pass of the code-link worker counts, the reads it makes of a repository and
how far they search, and the lease a repository's recheck holds."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from server.code.app.anchor_reads import MirrorLimits, RepoReads
from server.memory.store.key_write_lock import KeyWriteLocks
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# One host rechecks a repository at a time; the lease outlives the worker's pass budget.
repository_locks = KeyWriteLocks(wait_s=1.0, ttl_s=900)
# The lease on reading the memory queue, renewed while the pass holds it. An erasure waits
# for it, so one a killed process held expires in minutes, not after a whole pass budget.
queue_locks = KeyWriteLocks(wait_s=1.0, ttl_s=120)


@dataclass
class PassResult:
    queued: int = 0  # queue entries read
    linked: int = 0
    unlinked: int = 0
    rechecked: int = 0
    suggested: int = 0
    # memories whose text was brought up to a rename their links followed
    renamed: int = 0
    # revisions the namespace's review rule refused: the text stays, and nothing of it
    # is left due
    review_required: int = 0
    # ranges that changed too many files to read whole for a definition renamed as it
    # moved: it is looked for in the files that hold its lines
    wide_ranges: int = 0
    # changes over several commits whose versions were read for the commit that made them,
    # and those given their newest commit: more versions than a walk or the pass may read
    since_walks: int = 0
    since_capped: int = 0
    # callees of linked code (`code_link_deps`): the marks made and those taken off again, as
    # by a revert, the ones a range changed that too many definitions use to be marked, the
    # symbols with more call sites than are read, and the versions that did not parse
    deps_marked: int = 0
    deps_cleared: int = 0
    deps_hubs: int = 0
    deps_cut: int = 0
    deps_unparsed: int = 0
    # PR and issue refs written from memories' text (`server.memory.app.event_refs`)
    event_refs: int = 0
    # memories whose refs took the head's `updated_at` as when their text was written: no
    # version of that text is in the history
    event_written_fallback: int = 0
    # memories gone or tombstoned whose refs the ref sweep deleted
    event_refs_dropped: int = 0
    errors: list[str] = field(default_factory=list)
    # legs left alone because this host has no mirror of their repository, and ranges no
    # callee was followed over, each with why
    skipped: list[str] = field(default_factory=list)
    # under Postgres, the reads by seq (`code_link_cursors`): revisions read, namespaces
    # left behind and since when, rescan entries pending
    revisions: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "queued": self.queued,
            "linked": self.linked,
            "unlinked": self.unlinked,
            "rechecked": self.rechecked,
            "suggested": self.suggested,
            "renamed": self.renamed,
            "review_required": self.review_required,
            "wide_ranges": self.wide_ranges,
            "since_walks": self.since_walks,
            "since_capped": self.since_capped,
            "deps_marked": self.deps_marked,
            "deps_cleared": self.deps_cleared,
            "deps_hubs": self.deps_hubs,
            "deps_cut": self.deps_cut,
            "deps_unparsed": self.deps_unparsed,
            "event_refs": self.event_refs,
            "event_written_fallback": self.event_written_fallback,
            "event_refs_dropped": self.event_refs_dropped,
            "skipped": self.skipped[:5],
            "errors": len(self.errors),
        } | ({"revisions": self.revisions} if self.revisions is not None else {})

    def skip(self, leg: str, why: str) -> None:
        """A leg (one repository's link or recheck) not run because this host has no
        mirror to read (`why`, `code.mirror_gap`), or a range whose callees could not be
        followed: named once in the pass's outcome and the log, and no failure of the pass.
        The leg's links stay as they are for a pass on a host that has the mirror; those of
        such a range are computed whole again."""
        entry = f"{leg}: {why}"
        if entry not in self.skipped:
            self.skipped.append(entry)
            log.info("memory links: %s skipped: %s", leg, why)

    def failed(self, error: str, e: BaseException, leg: str) -> None:
        """A leg that raised (one repository's link or recheck): `error` joins the pass's
        errors, and `e` is noted on the worker's pass under `leg`, so the pass counts as
        partial, not clean."""
        self.errors.append(error)
        pass_context.note_failure(e, leg)


@dataclass
class Budget:
    judgements: int
    # False for a recheck made in a caller's request: a memory's text is revised by the
    # link worker, as itself, and stays due until then
    revises: bool = True


def repo_reads(org: str, cns: str) -> RepoReads:
    """A pass's reads of one repository, its mirror searches bounded by the memory link
    settings as they are now."""
    limits = MirrorLimits(
        changed_files=settings.memory_code_links_mirror_changed_files,
        naming_files=settings.memory_code_links_mirror_naming_files,
        changed_files_name="memory_code_links_mirror_changed_files",
        naming_files_name="memory_code_links_mirror_naming_files",
    )
    return RepoReads(org, cns, limits=limits, label="memory links")


def is_observation(row: Mapping[str, Any]) -> bool:
    """Whether `row` (a memory head or a link) is of a raw tool observation: any memory
    whose key starts `obs:`, as `observe.record` writes it. It is never linked and names
    no PR or issue."""
    return str(row["memory_key"]).startswith("obs:")


def claim_of(value: Any) -> str | None:
    """A stored value's text (the column holds JSON); None when it is not text."""
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        decoded = value
    return decoded if isinstance(decoded, str) else None


def text_of(value: Any) -> str:
    """A stored value as text: its claim, else the value as stored."""
    claim = claim_of(value)
    return claim if claim is not None else str(value)


def lock_name(org: str, namespace: str) -> str:
    """The lease a repository's recheck pass holds, and a writer of its links takes to insert."""
    return "code_links/" + hashlib.sha256(f"{org}\x1f{namespace}".encode()).hexdigest()[:40]
