"""The content profile's fault cases: the plan that gives each case one owner, the registry
each owner adds its cases to, and the rungs every case runs at.

A case belongs to the change that adds its mechanism and lands with that mechanism's code,
so each case is written once: `PLAN` names every case of the content shards and the one
change that owns it, and `registry` refuses a case its owner's plan does not name, a name
registered twice and a case that does not declare what its fault acts on. A case names the
content-shard tables, lease kinds and workers it covers, which is how the census (census.py)
counts a content mechanism as covered.

Every case runs at every rung: locally (L) on the run's own containers and processes, and at
each hosted rung (H1, H2, H3) on services of the rung's own, never on a shared one. A fault
on Loom's side of a store connection goes through the fault proxy
(tests/integration/_fault_proxy.py) at every rung.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # schedule.py builds the content timeline from these cases.
    from scripts.gates.testsupport.fault_gate.schedule import Phase

RUNGS = ("L", "H1", "H2", "H3")

# What a case's fault acts on, and where it acts at the local rung and at a hosted one.
TARGETS: Mapping[str, tuple[str, str]] = {
    "process": ("the run's Loom processes", "the rung's Loom pods"),
    "proxy": ("the run's fault proxies", "the rung's fault proxy sidecars"),
    "clickhouse": ("the run's ClickHouse containers", "ClickHouse services of the rung's own"),
    "postgres": ("the run's Postgres containers", "a managed Postgres of the rung's own"),
    "bucket": ("the run's bucket prefix", "the run's bucket prefix"),
    "upstream": ("the stub upstream and its permission feed", "the stub upstream"),
    "embedder": ("the stub embedder", "the stub embedder"),
}

# Owner (the change that adds the mechanism) -> its cases, each with what it checks.
PLAN: Mapping[str, Mapping[str, str]] = {
    "content-writers": {
        "writer-takeover-mid-batch": (
            "a writer taken over mid-batch; the old writer's late insert lands after the take"
        ),
        "lost-lease-take": (
            "a Postgres failover loses an acknowledged lease take while the old holder's"
            " insert is in flight"
        ),
        "bucket-count-change": "a namespace's writer-bucket count changed during writes",
        "batch-log-write-failure": "a batch-log write fails",
        "crash-before-sync-entries": "a crash between the head insert and `sync_entries`",
        "holder-lost-mid-forward": "the lease holder lost mid-forward",
        "stale-lease-address": "a stale holder address in the lease row",
        "handover-during-forward": "a handover during a forwarded write",
        "erasure-forwarded-during-backfill": (
            "an erasure forwarded during a sustained backfill completes within its bound"
        ),
        "cut-head-insert-then-erasure": (
            "a head insert's connection cut, the document erased, then the insert lands: the"
            " erasure waits for the send's end and no version serves after its acknowledgement"
        ),
        "handover-holder-dies": (
            "a handover request whose holder dies before it answers: the lease is taken after"
            " the full wait and no write is lost"
        ),
        "lease-with-no-wait": (
            "a namespace idle past the lease sweep, and a new namespace, take their writer"
            " lease with no wait under synchronous durability"
        ),
        "upsert-after-erasure": (
            "an upsert that read a version before its erasure, queued behind the forwarded"
            " erasure step, is refused with DocumentErased"
        ),
        "two-writes-one-head": (
            "two writes that read the same head: one commits, the other answers HeadMoved"
        ),
        "killed-before-head-insert": (
            "a writer killed before the head insert of an update, a metadata-only write and"
            " a restore: the next holder's closing record writes no head for a version that"
            " has one, and the prior head stays newest"
        ),
    },
    "postings-per-namespace": {
        "recount-killed-midway": (
            "the daily recount killed midway: the namespace stays marked and the next run"
            " repeats it"
        ),
    },
    "content-directory": {
        "stale-directory-after-flip": "reads through a stale directory after a flip",
        "directory-read-fails": "a directory read fails mid-request",
        "two-cells-one-shard": "two orgs from two cells on one pooled shard: no cross-org read",
        "rewound-sequence": "a rewound id sequence: no cross-org read",
    },
    "resident-vector-search": {
        "member-lost-mid-search": (
            "a warehouse's member lost mid-search: its namespaces move to the other members"
            " or the spare and read their keyed rows cold"
        ),
        "every-member-restarted": (
            "every member restarted at once: the warehouse is named in `coverage` and no"
            " search reads a scanned table cold"
        ),
        "keyed-misses-at-peak": (
            "keyed misses at the peak's rate and a 0% hit rate on a serving member: the"
            " scanned tables stay cached, or are warmed again before a search reads them"
        ),
        "warm-read-fails": (
            "a search-only member's warm read fails or times out: its start time is cleared"
            " and no search after the batch's acknowledgement reaches it"
        ),
        "returned-before-warm": (
            "a member returned to the rotation before its warm statements finish stays out"
        ),
        "restarted-after-registry-read": (
            "a member restarted after a process read the warehouse's row: the next statement"
            " to it refuses before reading"
        ),
        "replica-added-or-restarted": (
            "a replica added or restarted while searches run: the time until its cache holds"
            " the warehouse's scanned set, and what searches answer meanwhile"
        ),
        "parts-searched-before-warm": "a new part and a merged part searched before they are warm",
        "warm-up-killed": "a warm-up killed midway",
        "access-widened-during-search": (
            "a document's access widened while searches run: vector search finds it once the"
            " batch that re-inserts its code rows commits"
        ),
        "erased-during-search": "a version erased while searches run",
        "training-killed": (
            "a slice's training killed during its codes' rewrite: searches keep one consistent"
            " set of centres and lists, and the training runs again"
        ),
        "erased-during-relist": (
            "a document erased during a slice's re-list, and one erased before it whose"
            " masking runs during it: no code row of either is left, and the centres are"
            " recomputed without their vectors"
        ),
        "lagging-principal-bitmap": (
            "a lagging `access_principal_groups` bitmap after a revocation: the head check"
            " refuses the row"
        ),
    },
    "access-groups": {
        "stale-principals-cache": "a stale principals cache after a revocation",
    },
    "permission-feed-evidence": {
        "feed-gap": "a permission feed gap: mirrored reads fail closed",
        "feed-cursor-reset": "a feed cursor reset: mirrored reads fail closed",
        "lease-lost-during-revocation": "a writer loses its lease while it applies a revocation",
    },
    "content-backup-restore": {
        "shard-restored": "a shard restored and reconciled",
        "org-restore-while-another-writes": "a pooled per-org restore while another org writes",
        "restore-then-erasure-and-narrowing": (
            "a per-org restore, then an erasure and a narrowing of a replayed document, which"
            " win over the replayed head"
        ),
        "backup-during-batches": (
            "a backup taken while batches commit, then restored: every acknowledged batch"
            " comes back whole and no failed one appears"
        ),
        "erasure-after-backup-start": (
            "an erasure acknowledged after a backup starts, its mask held past the heads"
            " table's copy, then a restore: the erased version never serves"
        ),
        "killed-before-head-insert-then-restore": (
            "a writer killed before its head insert, the document erased, the shard restored:"
            " the document stays erased"
        ),
        "whole-shard-restore-while-writing": (
            "a whole-shard restore while the old service is reachable and a holder keeps"
            " writing: no acknowledged batch is lost"
        ),
        "postgres-restored-before-erasure": (
            "the cell's Postgres restored to before a namespace erasure and a source's"
            " creation: the namespace stays erased, ids are not reissued, and the lost"
            " source's documents are listed"
        ),
        "masking-held-past-backup": (
            "a masking pass held past a backup taken after an erasure, then the shard"
            " restored days later: the version never serves"
        ),
        "postgres-restored-before-finished-erasure": (
            "the cell's Postgres restored to before a finished namespace erasure, then the"
            " shard restored: the old namespace id's rows never come back"
        ),
        "postgres-restored-before-source-key": (
            "the cell's Postgres restored to before a source key was made, then the source"
            " re-synced: the new key takes a new number and the lost key's versions answer"
            " as missing"
        ),
        "restored-vectors-of-erased-document": (
            "a document erased, then its shard restored from a backup holding its vector and"
            " code rows: no search returns it and the first masking pass removes both"
        ),
        "backup-during-training": (
            "a backup taken while a slice trains, then restored: the newest complete"
            " generation holds a code row for every live vector before the namespace serves"
        ),
    },
    "ingest-pipeline-at-scale": {
        "vector-after-erasure": (
            "an embedder vector arriving after its document's erasure or supersession"
        ),
        "embedder-down-past-backpressure": (
            "the embedder down past the queue's backpressure bound: syncs pause, nothing is"
            " lost, and the vector clock is reported"
        ),
        "turn-slot-holder-killed": "a turn-slot holder killed: its slot frees and no org starves",
    },
    "dedicated-shards-and-namespace-move": {
        "erasure-during-move": "an erasure during a namespace move",
        "interrupted-move": "an interrupted namespace move",
        "move-target-lost": (
            "a move's target shard lost after the flip and before the target's increment:"
            " the source copy is kept and a restore loses no acknowledged document"
        ),
        "erasure-before-move-start": (
            "an erasure acknowledged before a move starts, its masking held until the copy"
            " passed it: the target never serves the erased version"
        ),
        "erased-at-move-step-3": "a namespace erased at step 3 of a move: no row remains",
        "org-move-interrupted": (
            "an org move between cells interrupted in each phase: it resumes or aborts with"
            " no lost write, no resurrected row and no cross-org read"
        ),
        "cold-namespace-searched": (
            "a namespace set cold, then searched: it is named in `coverage`, nothing is read"
            " from object storage, and its move back starts once"
        ),
    },
    "content-erasure-scopes": {
        "masking-killed": "the masking pass killed midway, then I2",
        "compaction-killed": "the compaction pass killed midway, then I2",
        "masking-killed-after-staging": (
            "the masking pass killed after staging its run and before its deletes apply: the"
            " next run stages the same versions and no row outside an ended set is deleted"
        ),
        "group-deletion-race": (
            "an access group's deletion by the compaction pass races a batch that references"
            " the group: the batch's group and members survive"
        ),
        "lone-list-erased": (
            "a document whose chunks fill a list alone, erased: after compaction the list's"
            " centre is the mean of what it keeps, or zero"
        ),
        "killed-before-head-insert-after-passes": (
            "a writer killed before the head insert of an update, a metadata-only write and"
            " a restore: after the closing record and both passes the prior version reads"
        ),
    },
    "erasure-at-pb": {
        "org-deletion-killed": "an org deletion killed after each of its steps, then I2 and I3",
    },
    "content-tier-cutover": {
        "cutover-shard-lost": (
            "the cutover's shard lost before its backup verifies, with a write and an erasure"
            " acknowledged meanwhile: the rebuilt shard serves the write and not the erased"
            " document"
        ),
    },
    "legal-holds-on-content-shards": {
        "key-deletion-races-hold": "a source-key deletion racing a hold's placement",
        "lease-lost-writing-held-keys": "a writer loses its lease while it writes `held_keys`",
        "hold-survives-erasure-and-retirement": (
            "a hold placed, its namespace erased, the key retirement run, and a direct write"
            " at the same address: every held version still reads"
        ),
        "hold-aged-past-log-window": (
            "a document hold aged past the batch-log window, then the shard restored, and"
            " separately the org restored, then the namespace erased: the held version reads"
        ),
        "erased-under-document-hold": (
            "a namespace erased under a document hold while writes arrive: they answer"
            " ERASURE_RUNNING until the acknowledgement"
        ),
        "hold-after-erasure": (
            "a hold placed after a namespace erasure under another hold was acknowledged"
            " keeps nothing the erasure ended"
        ),
        "hold-released-after-masking": (
            "a hold released after the masking pass and past the batch-log window: nothing"
            " it held serves and the residue census counts none of it"
        ),
        "erased-then-hold": (
            "a document erased, then a hold whose predicate matches it, then the masking"
            " pass: the hold keeps nothing of it"
        ),
    },
}


# The content mechanisms the plan gives to one owner, whose cases alone may cover them:
# (kind, name) -> owner. A kind is a shard table, a lease kind (its name's prefix before the
# first ':') or a worker of server/workers/registry.py.
OWNED: Mapping[tuple[str, str], str] = {
    ("table", "hold_waits"): "legal-holds-on-content-shards",
    ("table", "pass_sets"): "content-erasure-scopes",
    ("table", "vector_codes"): "resident-vector-search",
    ("table", "vector_centres"): "resident-vector-search",
    ("table", "access_principal_groups"): "resident-vector-search",
    ("lease", "content-writer"): "content-writers",
    ("lease", "content-warm"): "resident-vector-search",
    ("worker", "content_warmth"): "resident-vector-search",
    ("worker", "content_recount"): "postings-per-namespace",
    ("worker", "content_masking"): "content-erasure-scopes",
    ("worker", "content_compaction"): "content-erasure-scopes",
}


@dataclass(frozen=True)
class Case:
    """One fault case: its phase on the content profile's timeline, what its fault acts on
    (TARGETS) and the content-shard tables, lease kinds (name prefixes) and workers it
    covers."""

    name: str
    owner: str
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
        if case.name not in PLAN.get(case.owner, {}):
            raise CaseRefused(f"case {case.name} is not a case of {case.owner} in the plan")
        if not case.targets:
            raise CaseRefused(f"case {case.name} does not declare what its fault acts on")
        unknown = sorted(set(case.targets) - set(TARGETS))
        if unknown:
            raise CaseRefused(f"case {case.name} acts on unknown targets {unknown}")
        taken[case.name] = case
    return taken


# The registered cases, which each owner adds with its mechanism.
CASES: Mapping[str, Case] = registry(())


def legs(case: Case) -> dict[str, tuple[str, ...]]:
    """Rung -> where the case's fault acts at that rung."""
    return {rung: tuple(TARGETS[t][rung != "L"] for t in case.targets) for rung in RUNGS}
