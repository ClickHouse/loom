"""The content profile's fault cases. A case belongs to the change that adds its mechanism
and lands with that change's code: `PLAN` names every case and its one owner, and
`registry` refuses a case registered twice, one its owner's plan does not hold and one that
does not name what its fault acts on. The census (census.py) counts the content-shard
tables, lease kinds and workers a case lists as covered. `faults_section` reads a content
run's report as the content scale ladder's faults section.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from scripts.gates.testsupport.fault_gate.schedule import Phase, Step

# What a case's fault may act on: Loom's processes, a fault proxy on Loom's side of a store
# connection, a ClickHouse or Postgres container, the bucket, the stub upstream and its
# permission feed, or the stub embedder.
TARGETS = frozenset(
    {"process", "proxy", "clickhouse", "postgres", "bucket", "upstream", "embedder"}
)

# Owner (the change that adds the mechanism) -> the names of its cases.
PLAN: Mapping[str, frozenset[str]] = {
    "content-writers": frozenset(
        {
            "writer-takeover-mid-batch",
            "lost-lease-take",
            "bucket-count-change",
            "batch-log-write-failure",
            "crash-before-sync-entries",
            "holder-lost-mid-forward",
            "stale-lease-address",
            "handover-during-forward",
            "erasure-forwarded-during-backfill",
            "cut-head-insert-then-erasure",
            "handover-holder-dies",
            "lease-with-no-wait",
            "upsert-after-erasure",
            "two-writes-one-head",
            "killed-before-head-insert",
        }
    ),
    "postings-per-namespace": frozenset({"recount-killed-midway"}),
    "content-directory": frozenset(
        {
            "stale-directory-after-flip",
            "directory-read-fails",
            "two-cells-one-shard",
            "rewound-sequence",
        }
    ),
    "resident-vector-search": frozenset(
        {
            "member-lost-mid-search",
            "every-member-restarted",
            "keyed-misses-at-peak",
            "warm-read-fails",
            "returned-before-warm",
            "restarted-after-registry-read",
            "replica-added-or-restarted",
            "parts-searched-before-warm",
            "warm-up-killed",
            "access-widened-during-search",
            "erased-during-search",
            "training-killed",
            "erased-during-relist",
            "lagging-principal-bitmap",
        }
    ),
    "access-groups": frozenset({"stale-principals-cache"}),
    "permission-feed-evidence": frozenset(
        {"feed-gap", "feed-cursor-reset", "lease-lost-during-revocation"}
    ),
    "content-backup-restore": frozenset(
        {
            "shard-restored",
            "org-restore-while-another-writes",
            "restore-then-erasure-and-narrowing",
            "backup-during-batches",
            "erasure-after-backup-start",
            "killed-before-head-insert-then-restore",
            "whole-shard-restore-while-writing",
            "postgres-restored-before-erasure",
            "masking-held-past-backup",
            "postgres-restored-before-finished-erasure",
            "postgres-restored-before-source-key",
            "restored-vectors-of-erased-document",
            "backup-during-training",
        }
    ),
    "ingest-pipeline-at-scale": frozenset(
        {"vector-after-erasure", "embedder-down-past-backpressure", "turn-slot-holder-killed"}
    ),
    "dedicated-shards-and-namespace-move": frozenset(
        {
            "erasure-during-move",
            "interrupted-move",
            "move-target-lost",
            "erasure-before-move-start",
            "erased-at-move-step-3",
            "org-move-interrupted",
            "cold-namespace-searched",
        }
    ),
    "content-erasure-scopes": frozenset(
        {
            "masking-killed",
            "compaction-killed",
            "masking-killed-after-staging",
            "group-deletion-race",
            "lone-list-erased",
            "killed-before-head-insert-after-passes",
        }
    ),
    "erasure-at-pb": frozenset({"org-deletion-killed"}),
    "content-tier-cutover": frozenset({"cutover-shard-lost"}),
    "legal-holds-on-content-shards": frozenset(
        {
            "key-deletion-races-hold",
            "lease-lost-writing-held-keys",
            "hold-survives-erasure-and-retirement",
            "hold-aged-past-log-window",
            "erased-under-document-hold",
            "hold-after-erasure",
            "hold-released-after-masking",
            "erased-then-hold",
        }
    ),
}


# The content mechanisms the plan gives to one owner, which need a case of that owner (or
# its row until the case lands): (kind, name) -> owner. A kind is a shard table, a lease
# kind (its name's text before the first ':') or a worker of server/workers/registry.py.
OWNED: Mapping[tuple[str, str], str] = {
    ("table", "hold_waits"): "legal-holds-on-content-shards",
    ("table", "pass_sets"): "content-erasure-scopes",
    ("table", "vector_codes"): "resident-vector-search",
    ("table", "vector_centres"): "resident-vector-search",
    ("table", "access_principal_groups"): "resident-vector-search",
    ("lease", "content-writer"): "content-writers",
    ("lease", "content-drain"): "ingest-pipeline-at-scale",
    ("lease", "content-model-switch"): "ingest-pipeline-at-scale",
    ("worker", "content_embed_drain"): "ingest-pipeline-at-scale",
    ("lease", "content-turn-slot"): "ingest-pipeline-at-scale",
    ("worker", "knowledge_source_sync"): "ingest-pipeline-at-scale",
    ("worker", "knowledge_source_requests"): "ingest-pipeline-at-scale",
    ("lease", "content-warm"): "resident-vector-search",
    ("worker", "content_warmth"): "resident-vector-search",
    ("worker", "content_recount"): "postings-per-namespace",
    ("worker", "content_masking"): "content-erasure-scopes",
    ("worker", "content_compaction"): "content-erasure-scopes",
}


@dataclass(frozen=True)
class Case:
    """One fault case: what it shows, what its fault acts on (TARGETS), its phase on the
    content profile's timeline, and the content-shard tables, lease kinds and workers it
    covers."""

    name: str
    owner: str
    shows: str
    targets: tuple[str, ...]
    phase: Phase
    tables: tuple[str, ...] = ()
    leases: tuple[str, ...] = ()
    workers: tuple[str, ...] = ()


class CaseRefused(ValueError):
    """A case the registry does not take."""


def registry(cases: Iterable[Case]) -> dict[str, Case]:
    """The cases by name, each checked against the plan."""
    taken: dict[str, Case] = {}
    for case in cases:
        if case.name in taken:
            raise CaseRefused(f"case {case.name} is registered twice")
        if case.name not in PLAN.get(case.owner, ()):
            raise CaseRefused(f"case {case.name} is not a case of {case.owner} in the plan")
        if not case.targets:
            raise CaseRefused(f"case {case.name} does not declare what its fault acts on")
        unknown = sorted(set(case.targets) - TARGETS)
        if unknown:
            raise CaseRefused(f"case {case.name} acts on unknown targets {unknown}")
        taken[case.name] = case
    return taken


# The owner of each child.py command's cases, and the content-shard tables they cover.
_CHILD_CASES: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "directory": ("content-directory", ("placement",)),  # directory_cases.py
    "access": ("access-groups", ("access_groups", "access_members")),  # access_cases.py
    "recount": ("postings-per-namespace", ("postings", "term_df")),  # recount_cases.py
    "feed": ("permission-feed-evidence", ("heads", "access_groups")),  # feed_cases.py
}


def _child_case(
    command: str, name: str, shows: str, targets: tuple[str, ...], workers: tuple[str, ...] = ()
) -> Case:
    """A case of child.py's `command`: one step that runs it in a child, covering its
    command's tables and the workers `workers`."""
    owner, tables = _CHILD_CASES[command]
    phase = Phase(name, 2, (Step("child_case", args={"command": command, "case": name}),))
    return Case(name, owner, shows, targets, phase, tables=tables, workers=workers)


# The registered cases, which each owner adds with its mechanism.
CASES: Mapping[str, Case] = registry(
    (
        _child_case(
            "directory",
            "stale-directory-after-flip",
            "a reader a generation behind the shard's placement row re-reads the directory;"
            " two generations behind, it refuses",
            ("postgres", "clickhouse"),
        ),
        _child_case(
            "directory",
            "directory-read-fails",
            "a directory read cut mid-request refuses the read and answers nothing from a shard",
            ("proxy",),
        ),
        _child_case(
            "directory",
            "two-cells-one-shard",
            "two orgs placed from two cells with the same sequence values on one pooled shard"
            " get distinct ids and read only their own",
            ("postgres",),
        ),
        _child_case(
            "directory",
            "rewound-sequence",
            "place refuses the ids a rewound sequence issues again",
            ("postgres",),
        ),
        _child_case(
            "access",
            "stale-principals-cache",
            "principals kept from before a revocation admit nothing: the head check refuses a"
            " narrowed list, and main's check, reading its group evidence each time, a revoked"
            " membership",
            # principals kept stale in the process, with no fault on a store
            ("process",),
        ),
        _child_case(
            "recount",
            "recount-killed-midway",
            "a recount pass killed before it clears its mark leaves the namespace marked; the"
            " next pass repeats it and term_df equals the recount from live postings",
            ("process",),
            workers=("content_recount",),
        ),
        _child_case(
            "feed",
            "feed-gap",
            "a Drive cursor with no token of a shared drive the source now reads is a gap: the"
            " source's mirrored reads admit nobody until a permissions listing that started"
            " after it completes",
            ("upstream",),
        ),
        _child_case(
            "feed",
            "feed-cursor-reset",
            "a cursor the stub upstream no longer honours is a gap: the source's mirrored reads"
            " admit nobody until a permissions listing completes, and the feed resumes from the"
            " cursor the listing took before its first page",
            ("upstream",),
        ),
        _child_case(
            "feed",
            "lease-lost-during-revocation",
            "a revocation whose head row the writer did not acknowledge leaves the feed's cursor"
            " and drained time; the next drain applies it and the revoked reader is refused",
            ("process",),
        ),
    )
)


def faults_section(report: Mapping[str, Any]) -> dict[str, Any]:
    """A content run's report as the content scale ladder's faults section
    (`bench/content_scale_gates.py` `faults`): `{"cases": {name: {"held", "warm_s"}}}` for
    each registered case. A case records its problems under its own name in its phase, as
    `Runner.child_case` does, each also a violation that names the case. It is held when
    it recorded none and the run's oracle judged it: a run that did not reach its end (an
    error or an interrupt, so no `elapsed_min`), or whose oracle named a violation no case
    names, leaves no case held. `warm_s` is the seconds a case that restarts or adds a
    replica records its searches took to reach the warm figures (cold_reads.py), else
    None."""
    oracles = report.get("oracles") or []
    violations = [v for o in oracles for v in o["violations"]]
    # A violation reads "<invariant> <ref>: <detail>", and a case's ref is its name.
    placed = [v for v in violations if v.split(" ", 1)[-1].split(": ", 1)[0] in CASES]
    judged = "elapsed_min" in report and bool(oracles) and len(placed) == len(violations)
    facts = report.get("faults") or {}
    section: dict[str, dict[str, Any]] = {}
    for name, case in CASES.items():
        recorded = facts.get(case.phase.name, {})
        section[name] = {
            "held": judged and recorded.get(name) == [],
            "warm_s": recorded.get("warm_s"),
        }
    return {"cases": section}
