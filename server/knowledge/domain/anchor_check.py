"""The anchor worker's gate and its per-repository pass detail.

The gate decides whether a pass may follow a trunk to its indexed head: only once the
repository documents of the fetch that brought the head are written (or documents are
off), so a fetch that fixes a section and changes its code never marks it. The pass
detail is the JSON a repository's `doc_anchors_pass` state row carries.

Pure: no I/O.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from typing import Any, ClassVar, Literal

from server.knowledge.domain.marks import iso

CURSOR_NS = "code_doc_anchors"  # the state namespace of the anchor worker's cursors
CHECKED_MARK = "doc_anchors_checked"  # the state key of the commit a trunk's anchors are checked at
PASS_KEY = "doc_anchors_pass"  # the state key of a trunk's last pass: value outcome, detail JSON
FETCH_TRAIL_S = 600  # how long the documents clause may hold the gate before it is forced


@dataclass(frozen=True)
class Gate:
    advance: bool
    forced: bool = False
    waiting: Literal["", "documents"] = ""
    blocked_since: datetime | None = None  # what the gate cursor keeps (None clears it)

    @property
    def word(self) -> Literal["", "documents", "forced"]:
        return "forced" if self.forced else self.waiting


def gate(
    *,
    head: str,
    checked: str,
    documents_on: bool,
    documents_head: str,
    documents_reach_head: bool,
    blocked_since: datetime | None,
    now: datetime,
) -> Gate:
    """Advance to `head` when documents are off, or the documents leg wrote `head` or a
    commit after it. Otherwise wait, unless the clause has blocked for FETCH_TRAIL_S:
    then advance, forced."""
    if not head or head == checked:
        return Gate(advance=False)
    if not documents_on or documents_head == head or documents_reach_head:
        return Gate(advance=True)
    since = blocked_since or now
    if (now - since).total_seconds() >= FETCH_TRAIL_S:
        return Gate(advance=True, forced=True)
    return Gate(advance=False, waiting="documents", blocked_since=since)


Outcome = Literal["", "ok", "waiting", "skipped", "failed"]


@dataclass(frozen=True)
class PassDetail:
    """The `detail` JSON of a repository's `doc_anchors_pass` state row; its value is the
    outcome."""

    at: str = ""  # ISO 8601 UTC, when the pass finished the repository
    outcome: Outcome = ""
    error: str = ""  # failed: the error, first 500 characters
    skipped_reason: str = ""  # skipped: why (no git mirror on this host)
    failures: int = 0  # consecutive failed passes
    head: str = ""  # the indexed head the pass saw
    checked: str = ""  # the checked commit after it
    behind_since: str = ""  # first pass that saw head != checked; '' when equal
    gate: Literal["", "documents", "forced"] = ""
    rechecked: int = 0
    raised: int = 0
    returned: int = 0
    baselined: int = 0
    resolved: int = 0
    expired: int = 0
    busy: int = 0
    doc_only: int = 0  # changed moves whose docstring-blind print was equal (no part)
    member_only: int = 0  # container moves whose own print was equal (no part)
    anchored: bool = False  # the trunk holds a live anchor
    scanned_until_ns: int = 0  # the dirty probe's watermark
    backlog: bool = False  # baselines or catch-up the repository's slice did not finish
    fingerprint_version: str = ""  # the fingerprint rules the baselines used
    pending_swept_at: str = ""  # last expiry of automatic pending names

    EMPTY: ClassVar[PassDetail]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | None) -> PassDetail:
        """The detail stored; unknown keys are ignored and bad JSON reads as empty."""
        try:
            held = json.loads(raw or "{}")
        except ValueError:
            return cls()
        if not isinstance(held, dict):
            return cls()
        names = {f.name: f for f in fields(cls)}
        kept: dict[str, Any] = {}
        for k, v in held.items():
            f = names.get(k)
            if f is not None and isinstance(v, type(getattr(cls(), k))):
                kept[k] = v
        return cls(**kept)

    def failed(self, error: str, *, at: datetime) -> PassDetail:
        return replace(
            self, outcome="failed", error=error[:500], failures=self.failures + 1, at=iso(at)
        )

    def differs_beyond_at(self, other: PassDetail) -> bool:
        """Whether the two differ in a field other than `at`: only then is it written."""
        return replace(self, at="") != replace(other, at="")


PassDetail.EMPTY = PassDetail()
