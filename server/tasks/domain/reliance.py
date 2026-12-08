"""Reliance: one state for each item a run was served or its client reported.

The record is the run's read receipts: the items Loom's answers carried under the run,
with the revision each read held. The report is the run row's `memories_used`: the
memory keys the client named as relied on, as the run's last `run.complete` kept them.
The record is best effort and expires, so a reported item without one is `not_recorded`.
No state means a mismatch.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Literal, NamedTuple

from server.memory.domain.read_receipts import MEMORY

RelianceState = Literal["returned", "reported", "reported_and_served", "not_recorded"]


class Served(NamedTuple):
    """One item of the run's receipts, with the (content hash, version) pairs as stored:
    an empty hash and a zero version are not recorded. `namespace` holds the item."""

    namespace: str
    kind: str
    key: str
    seen: Sequence[tuple[str, int]]
    last_served: datetime


class Reported(NamedTuple):
    """One entry of the report: a memory key, with the revision relied on where the
    client named one."""

    key: str
    version: int = 0
    sha256: str = ""


class Revision(NamedTuple):
    """One content the run was served. `versions` are the stored versions it was read
    under, ascending; empty when the record holds it by its hash alone."""

    sha256: str
    versions: tuple[int, ...]


class Reliance(NamedTuple):
    namespace: str
    kind: str
    key: str
    state: RelianceState
    revisions: tuple[Revision, ...]
    last_served: datetime | None


def revisions_of(seen: Iterable[tuple[str, int]]) -> tuple[Revision, ...]:
    """The revisions `seen` names, highest version first and one held by hash alone last.

    One content is one revision under every stored version it was read at (a row and its
    search document are written at different versions), so pairs group on the hash. A
    pair with no hash is the read of a stored row: it joins the revision that lists its
    version, and is a revision of its own when none does."""
    by_hash: dict[str, set[int]] = {}
    hashless: set[int] = set()
    for sha256, version in seen:
        if sha256:
            by_hash.setdefault(sha256, set()).update({version} - {0})
        elif version:
            hashless.add(version)
    hashed: set[int] = set().union(*by_hash.values())
    revisions = [Revision(sha256, tuple(sorted(versions))) for sha256, versions in by_hash.items()]
    revisions += [Revision("", (version,)) for version in hashless - hashed]
    return tuple(sorted(revisions, key=lambda r: (-max(r.versions, default=0), r.sha256)))


def _names(report: Reported, revisions: Iterable[Revision]) -> bool:
    """Whether the report names a revision the record holds. A zero version or an empty
    hash names none."""
    return any(
        (report.version and report.version in revision.versions)
        or (report.sha256 and report.sha256 == revision.sha256)
        for revision in revisions
    )


def reliance(
    served: Iterable[Served], reported: Iterable[Reported], run_namespace: str
) -> list[Reliance]:
    """One item per reported key in the order reported, then the served items no report
    names in the order given. A report is of memory keys of the run's own namespace, so
    it matches a memory item of `run_namespace` only: another namespace's item with a
    reported key is `returned`. A key reported twice counts as its first entry."""
    record = list(served)

    def reportable(item: Served) -> bool:
        return item.kind == MEMORY and item.namespace == run_namespace

    memories = {item.key: item for item in record if reportable(item)}
    out: dict[str, Reliance] = {}
    for report in reported:
        if report.key in out:
            continue
        item = memories.get(report.key)
        if item is None:
            out[report.key] = Reliance(run_namespace, MEMORY, report.key, "not_recorded", (), None)
            continue
        revisions = revisions_of(item.seen)
        state: RelianceState = "reported_and_served" if _names(report, revisions) else "reported"
        out[report.key] = Reliance(
            run_namespace, MEMORY, item.key, state, revisions, item.last_served
        )
    return [
        *out.values(),
        *(
            Reliance(
                item.namespace,
                item.kind,
                item.key,
                "returned",
                revisions_of(item.seen),
                item.last_served,
            )
            for item in record
            if not reportable(item) or item.key not in out
        ),
    ]
