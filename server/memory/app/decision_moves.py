"""Mined decisions moved between the two stores of their collection when a source's path
changes (docs/architecture/decision-lineage.md, Path changes).

A per-item source's decisions live in its collection's mirror; a collection-wide source's in
the collection. When a source switches from per-item to collection-wide (`widen`), its
unreviewed decisions retire, and the new scope mines them again from the copies the switch
sends, while a decision a person stood behind moves into the collection with its memory id,
key and history (`_move_keys`). The dry run of the switch counts both from lineage
(`dry_run`). Only a decision every live or kept edge of which comes from the source's
documents is counted, retired or moved: one another source also supports stays where it is.
A switch the other way, a narrowing, splits by version the decisions a person stood behind
whatever else supports them, and retires too an unreviewed one another source supports one
of whose versions a document of the source wrote (`narrowing_of`, `retire_shared`,
`decision_narrowing`), and moves whole, with its memory id and history, one whose one part
holds every version, under the key that part's list origin derives (`move`), so the mirror
holds no key of the whole collection; the other source's documents are asked to be mined
again, so they state such a decision again from their own words (`mine_again`). In the
mirror a document is its source's by the source's id, which ends its address, so the
decisions of an earlier source of the same name stay where they are. A decision a person
stood behind moves only while one of those documents has a copy, in the mirror or sent to
the collection: one whose items all left before the switch stays in the mirror, read by no
one, as the switch carries none of them to the collection's readers. While the switch still
sends the copies, one with a copy in neither store may be one whose copies are on their way,
and is left `later` for the next assignment.

A move holds the decision's review lease from its first copy to the source's purge, so a
review, an attestation, a placement, the cascade or mining waits for it; a widening's move
judges the decision again under it, as a retire does. It writes the target first and deletes
the source last, at the decision's key, or a narrowing's at the key it moves to (`_at`),
every row the purge removes from the source that a move copies (`MOVE_TABLES`) written there
under that key. It is refused while the target holds another decision at that key or the
target's blacklist refuses the decision's active record, and left `busy` while ClickHouse
lacks a version or a record the Postgres authority holds of the key, or while the target
still holds the rows of a copy a stopped move left there with no head, which the move
removes first (`_finish_removals`). It writes every memory version as stored
through the authority's own insert, its search documents and chunks through their writers,
its proposals, then the rows no other writer owns, each counted against the source's, its
edges (`server/memory/store/decision_moves.py`) and, last, its records
(`records.copy_records`, whose checks run before anything is written), so a move stopped
partway holds no record at the target. The label of a change request's labelled ask is
recorded at the target before the ask is copied, or, for one filed while the copy ran, right
after the copy wrote it (`_carry_ask_labels`), so an erasure that reaches the label there
finds the copy as it finds the ask. The lineage link set is then sent under the decision's
new owner, with the scope links it held, and the decision purge removes every row of the key
in the source namespace, under its derived shadow's name too (where a labelled write of an
earlier build stored a decision), all but a served row there a person or a process stands
behind, which stays, as the cascade's delete leaves one (`_apart`), once its history there
lost the decision's texts but its own (`_redacted_there`); a row there written since the
move read it stays too, the key `purging` with its edges standing until a later call judges
it again (`_finish_gone`, which holds no review lease: the version check inside the fence
guards it; it reads the texts a kept row's history loses from the copy at the target, which
holds every record and memory version the move copied, since the source's are gone). Its
deletes run only while the source's head stands at the newest version the copy read, checked
inside the fence that holds the key's writes back (`decision_purge.purge_keys`'s `held_at`),
so a pin or an outcome, which take no review lease, written since the copy leaves the key
`busy`. Nor do they delete a change request written since a stamp the move draws before its
copy that the target lacks, such as an ask filed after the copy, which takes no lease
either: the purge names its key (`decision_purge.AsksLeft`), and the move copies those
requests with their asks' labels and purges again (`_carry_asks`). A `closed` decision,
which a reader writes once the memory settled the change or is gone, is one store's verdict
against its own head, so it is neither counted nor copied: the target reaches its own. The
stamp is drawn once no change request of the source at or below it can still land
(`decision_purge.request_stamp`), and the move copies the requests at or below it alone, so
each of those was there for the copy and none above it is in the copy: the target lacks one
at or below the stamp only where a redaction there deleted it since, and it is not brought
back. A carry draws its own stamp the same way, copies the requests above the key's and at
or below its own, and raises the key's to it for the checks of the store it copies out of
alone. The move stores the stamp in the control state before its copy, until its purge is
confirmed or its copy removed (`_keep_stamps`), so the purge that `_finish_gone` finishes
once the source's head is gone carries with the same stamp; one that finds none stored
checks every request and carries none, and a key whose request the target lacks stays
`purging`. A move of a key left `purging` while the source's head stands, over the copy the
earlier move landed, keeps that stamp, copies the requests above it alone, as a carry does,
and then raises it (`_move_stamps`): a request the target lacks at or below it was deleted
there since, as a redaction of the copy deletes them. A copy whose every record a redaction
there took landed too (`_landing`, `_records_redacted`). Every move that finds a head in the
target leaves out of its other copies what a redaction of a copy there removed, by the
versions the target holds redacted when the move reads them, before it copies
(`_target_redacted`): the records of those versions, paired with them as the redaction
paired the copy's, and the proposals built on them, the search documents and chunks of
another text than the target's live head, and the suggestions of the code links made from
another value than the ones the target's links hold a suggestion from. An ask or a person's
decision reads the memory's head again and draws its version once its write holds its place
(`change_requests.suggest`), which the purge's delete of the head comes before or waits for,
so none lands in the source once the deletes ran. A decision's address names the store that
holds it and its key, so the purge sends each link another decision holds to the decision's
source address with its target address (`purge_keys`'s `moved_to` and `renamed`), whichever
store that decision is in and whenever it moves. A confirmed move leaves a hash-only
`decision.version` audit row (action `moved`). `MOVE_TABLES` says what becomes of each table
the purge deletes from.

A move that stops after its copy began and before the source's deletes ran removes what it
copied under the same leases (`_remove_held_strays`), a link to the copy naming the decision
in the source again and a change request filed on the copy carried to the source first, as
the source's purge carries one to the target, but for a key whose kept row under the derived
shadow still states a text of the decision, or whose read or redaction of that row's history
failed: that key is left `purging`, its copy beside its whole source, for a later call to
redact and purge. A widening removes, under the review leases, a copy such a removal left of
a decision that stays in the mirror before that decision retires, carrying a request filed
on it with the stamp the move stored, and none where none is stored: a copy holding one the
source lacks is then left. A removal carries no request back where the source's key holds a
version a redaction stamped, or where that read fails (`_redacted`): under ClickHouse alone
a carry out of the source, and under either authority a repeat move over a landed copy,
bring the copy requests above the stamp the removal counts from, which a redaction at the
source since deleted there. The copy goes with every request on it, an ask an agent filed or
a decision a person recorded on it since the stamp too, as on a build that carries none. A
narrowing's purge of a key where such a copy stands beside other decisions' leftovers
(`purge_left`) checks and carries the requests of the copied decision's memory ids alone,
and over a redaction at the source, or a failed read of it, carries none and takes the key
with every request on it, as such a removal does, and the raise that stands for that is
stored, a failed read's too, so a key left `busy` for a later run carries none either; it
and the narrowing's removal of such a copy (`remove_moved`) carry with the stamp the
narrowing read once (`CopiesOf`), each for every memory id of the decision, whichever its
key holds, since a carry's raise stands for each id a later key counts from it, and leave
the stamp for the narrowing to delete once every copy of the decision is clear. The removal
of a copy whose source another writer deleted since (`_finish_gone`) carries none: no store
holds the decision any more, and its requests go with its last copy. A move that finds at
its target the rows of a copy a stopped move left but no head, as a removal left unconfirmed
leaves them under either authority, removes that copy first with the stamp stored
(`_finish_removals`). Each removal is purged again while it is not confirmed, and one left
unconfirmed is found again by its rows or its edges. A repeat runs every copy again, each
landing on what the target holds (the versions and records copy only what it lacks or the
source wrote since), so a move stopped between its copies and its purge completes with no
duplicate; a widening also purges a move whose source rows are already gone. A widening
starts new retires and moves for `SWITCH_BUDGET_S` and leaves the rest to the next
assignment.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, NamedTuple

from fastapi import HTTPException

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import control_state, label_scope, pg
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.errors import OverloadedError
from server.core.hashing import hash_text
from server.core.naming import shadow_of
from server.knowledge.app import document_state
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, mirror_uri_suffix
from server.memory.app import (
    decision_current,
    decision_gates,
    decision_lineage_links,
    decision_purge,
    labels,
    records,
)
from server.memory.app import decision_lineage_write as placing
from server.memory.app.decision_lineage import (
    content_authors_of,
    decision_frozen_reason,
    frozen_by,
    memory_key_of,
    restore_recorded,
    served,
)
from server.memory.app.decision_review import review_lease
from server.memory.app.decisions import parse_record_json
from server.memory.app.provenance import acting_as, writer_actor
from server.memory.domain import labels as label_rules
from server.memory.domain.change_requests import AskLabel
from server.memory.domain.decision_lineage_links import NONE_MOVED, ScopeLink
from server.memory.domain.decision_removal import DocRef
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import (
    AUTHOR_UNREAD,
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    MOVE_STAMP_PREFIX,
    MOVED_CAUSE,
    RESTORED,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    extractor_key,
    orphan_marked,
    own_edges,
    restore_edge,
)
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.redaction_lineage import (
    RecordStamp,
    Version,
    record_is_scrubbed,
    records_of_versions,
    run_start,
    same_text,
)
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    build_memory_version_row,
    change_requests,
    decision_sources,
    fetch_version_rows,
    insert_embedding_rows,
    insert_memory_versions,
    key_versions,
    kind_records,
    memory_rows_by_identity_keys,
    pg_memory,
)
from server.memory.store import decision_moves as store
from server.memory.store import decision_purge as purge_store
from server.memory.store.refusals import insert_content_rows

log = logging.getLogger(__name__)

MoveClass = Literal["copied", "rederived", "dropped"]
# A move's first step under the decision's review lease: '' to copy, else why not.
BeforeCopy = Callable[[], Awaitable[str]]

# What a move does with each table the decision purge deletes from, which is how the
# source side of a move goes (tests/unit/test_decision_move_tables.py pins the keys to
# `DECISION_PURGE_TABLES`): `copied`, written at the target before the purge, at the key
# the move writes the decision at (`_at`); `rederived`, rebuilt at the target by the path
# that builds them from the copied rows; `dropped`, deleted at the source and built again
# when they are next needed.
MOVE_TABLES: Final[Mapping[str, tuple[MoveClass, str]]] = {
    "pg:loom.memory_current": (
        "copied",
        "the head, by the authority's insert of every version (insert_memory_versions)",
    ),
    "pg:loom.memory_deliveries": (
        "copied",
        "the deliveries of the copied versions, committed by that same insert",
    ),
    "pg:loom.memory_unconfirmed": (
        "dropped",
        "markers of revisions whose delivery is unconfirmed; the target's insert writes its own",
    ),
    "pg:loom.memory_usage_counters": (
        "dropped",
        "usage counters, folded again from the target's own use",
    ),
    "pg:loom.memory_journal": (
        "dropped",
        "the source's journal rows; the target's insert journals the copied versions",
    ),
    "pg:loom.memory_vector_stage": (
        "dropped",
        "vectors staged for the source's revisions; the copied search documents carry them",
    ),
    "pg:loom.memory_redactions": (
        "dropped",
        "the record of a redaction of a source revision, whose copy holds its redacted text",
    ),
    "pg:loom.content_keys": (
        "dropped",
        "the source namespace's content keys; the target's insert seals under its own",
    ),
    "pg:loom.records": (
        "copied",
        "the key's head, as the target's head in copy_records' transaction",
    ),
    "pg:loom.record_fields": ("copied", "the head's field rows, with it"),
    "pg:loom.jobs": (
        "dropped",
        "the source's pending sends; copy_records reads only once none owes the key a row",
    ),
    "loom.memory_embeddings": (
        "copied",
        "the search documents, by insert_embedding_rows, so no provider is called",
    ),
    "loom.memory_vectors": (
        "rederived",
        "the vector index's copies, written by insert_embedding_rows with the documents",
    ),
    "loom.memory_vectors_staging": (
        "rederived",
        "a rebuild's staging copies, filled from the copied search documents",
    ),
    "loom.memory_chunk_vectors": (
        "rederived",
        "the chunk index's copies, written by insert_content_rows with the chunks",
    ),
    "loom.memory_chunk_vectors_staging": (
        "rederived",
        "a rebuild's staging copies, filled from the copied chunks",
    ),
    "loom.memory_ivf": ("rederived", "clusters the ivf build fills from the copied vectors"),
    "loom.memory_chunk_ivf": (
        "rederived",
        "clusters the chunk ivf build fills from the copied chunk vectors",
    ),
    "loom.memory_records": (
        "copied",
        "every record of the key, by copy_records, but those a redaction in the target took",
    ),
    "loom.memory_record_versions": (
        "copied",
        "by memory_record_versions_mv, from copy_records' inserts",
    ),
    "loom.memory_record_fields": ("copied", "the records' field rows, by copy_records"),
    "loom.memory_record_conflicts": (
        "dropped",
        "conflicts between field values, found again by the key's next record write",
    ),
    "loom.memory_chunks": ("copied", "a long value's chunks, by insert_content_rows"),
    "loom.memory_doc_stats": ("copied", "lexical statistics, by key"),
    "loom.memory_folds": ("copied", "the folded rows, by key"),
    "loom.memory_reinforcement": (
        "dropped",
        "the reinforcement row an older build folds into and reads, by key; this build reads"
        " the folded rows",
    ),
    "loom.entity_type_rows": (
        "dropped",
        "graph rows of the namespace's entities, built again by the decision's next write;"
        " the moved rows keep their entity names",
    ),
    "loom.entity_edge_rows": ("dropped", "graph rows, as entity_type_rows"),
    "loom.entity_triple_rows": ("dropped", "graph rows, as entity_type_rows"),
    "loom.entity_edge_memories": ("dropped", "graph key links, as entity_type_rows"),
    "loom.entity_triple_memories": ("dropped", "graph key links, as entity_type_rows"),
    "loom.entity_edges": ("dropped", "graph edges of the source namespace, as entity_type_rows"),
    "loom.entity_triples": (
        "dropped",
        "graph triples of the source namespace, as entity_type_rows",
    ),
    "loom.entity_vectors": ("dropped", "entity vectors, as entity_type_rows"),
    "loom.entity_canonical_map": ("dropped", "the source namespace's name map"),
    "loom.entity_name_keys": ("dropped", "the source namespace's blocking keys"),
    "loom.entity_degree": ("dropped", "the source namespace's degree rows"),
    "loom.entity_decisions": ("dropped", "the source namespace's one-time pass entries"),
    "loom.memory_categories": (
        "dropped",
        "category links to the source namespace's categories, as entity_type_rows",
    ),
    "loom.derived_facts": ("dropped", "facts derived from the value, as entity_type_rows"),
    "loom.memory_code_links": (
        "copied",
        "code links, by memory id; where a redaction in the target scrubbed a version, a"
        " suggestion not made from a value the target's links hold one from is blanked",
    ),
    "loom.memory_event_refs": ("copied", "event references, by memory id"),
    "loom.memory_change_requests": (
        "copied",
        "what agents asked to change, by memory id, each ask's label recorded at the target;"
        " one filed since the move's stamp is copied before the purge deletes it (_carry_asks)",
    ),
    "loom.memory_instruction_refs": ("copied", "instruction references, by memory id"),
    "loom.memory_belief_sources": ("copied", "belief sources, by memory id"),
    "loom.code_answers": ("dropped", "cached answers, answered again on demand"),
    "loom.memory_ask_precedents": ("dropped", "cached precedents, found again on demand"),
    "loom.memory_versions": (
        "copied",
        "by memory_versions_mv, from the inserts of every memory version",
    ),
    "loom.decision_proposals": (
        "copied",
        "every proposal, its record JSON's scope keys set as the records', but those built on"
        " a record a redaction in the target took",
    ),
    "loom.decision_rederivations": (
        "copied",
        "the pending re-derivations; one that ended stays with its removal's counts",
    ),
    "loom.decision_reviews": ("copied", "review records, by memory id, each once"),
    "loom.memory": ("copied", "every version, by insert_memory_versions"),
    "loom.decision_sources": (
        "copied",
        "every edge but a deleted one, its scope set as the records', after every row but"
        " the records",
    ),
}

# The record keys a widening sets: a decision of the whole collection names no list
# origin and no governing item.
WIDENED: Final[Mapping[str, str]] = {"scope": "", "origin_item": ""}
# not a setting: how long one `move` waits for its leases and for its source side's purge
# to be confirmed (its mutations are never awaited); a key past it is named as left
PURGE_WAIT_S: Final = 30.0
# not a setting: how long the assignment that switches a source's access starts new
# retires, moves and splits of its decisions, a purge's waits included; what it did not
# start is left for the next assignment, or for the narrowing's next run
SWITCH_BUDGET_S: Final = 20.0
# not a setting: the decisions retired or copied at once
MOVES_AT_ONCE: Final = 8
# not a setting: the decisions one purge removes from the source, their leases held at once
MOVES_A_PURGE: Final = 32
# not a setting: how long a move waits for a decision's review lease before it leaves it
LEASE_WAIT_S: Final = 1.0
# The pass a move's purge names on the source's edges.
_PASS: Final = "decision.move"


@dataclass(frozen=True, slots=True)
class MoveCounts:
    """What a switch of a source's path does with the decisions mined from its documents:
    those a person stood behind move with the documents (`move`), the rest retire."""

    move: int = 0
    retire: int = 0


@dataclass(frozen=True, slots=True)
class Moved:
    """One decision's move: `left` is '' once the target holds it whole and the source
    none of it, else why it stopped: `busy` (a lease, a pending send, a write since the
    copy, or a removed copy's history still being deleted at the target), `refused`,
    `gone` (no row at the source and no copy at the target), `stays` (a widening's move
    found the decision, under its lease, no longer served, no longer the source's alone,
    no longer one a person stands behind or with none of its documents' copies left),
    `purging` (a purge, of the source or of a copy left at the target, not yet
    confirmed), `failed`, or `later` (past the call's budget, or, in a widening, with
    none of its documents' copies found while the switch still sends them)."""

    memory_key: str
    left: str = ""


@dataclass(slots=True)
class Widened:
    """What a widening did with a source's decisions: the keys retired, moved, and left
    with the reason (`Moved.left`'s). A decision found no longer the source's alone, no
    longer served or, at its move, no longer one a person stands behind (`stays`) is left
    in the mirror, where the cascade judges it as the source's copies there retire, and
    so is one a person stands behind none of whose documents has a copy, in the mirror or
    sent to the collection, once the switch sent them (else it is left `later`); one with
    no row anywhere (`gone`) leaves nothing to move. None of them is in any list."""

    retired: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Docs:
    """A source's documents in one store, as the decisions mined from them cite them: those
    of `namespace` the source `name` wrote and, in its mirror, only those whose address
    ends in `suffix`, its id's (`mirror_uri_suffix`): there a document is its source's by
    the source's id, so a later source of the same name owns none of an earlier one's.
    `in_transit`: a switch still sends their copies to another store, so one with a copy
    in neither may be one not sent yet."""

    namespace: str
    name: str
    suffix: str = ""
    in_transit: bool = False

    def cite(self, edge: LineageEdge) -> bool:
        """Whether `edge` cites one of these documents."""
        return (
            edge.doc_namespace == self.namespace
            and edge.source_name == self.name
            and edge.source_uri.endswith(self.suffix)
        )


def _docs(namespace: str, name: str, source_id: str, *, in_transit: bool = False) -> _Docs:
    """The documents of the source `name` in `namespace`, its mirror when `source_id` is
    given."""
    return _Docs(namespace, name, mirror_uri_suffix(source_id) if source_id else "", in_transit)


@dataclass(frozen=True, slots=True)
class Found:
    """A decision a narrowing judges by version, as the read that found it holds it: its
    served head, every own edge in any state, and why a person or a process stands behind
    it ('' for none)."""

    row: MemoryRow
    edges: list[LineageEdge]
    frozen: str = ""


@dataclass(frozen=True, slots=True)
class _Judged:
    """A decision of a source's documents: its served head, its own live and kept edges,
    why a person or a process stands behind it ('' for none), and every own edge, in any
    state (`lineage`)."""

    row: MemoryRow
    edges: list[LineageEdge]
    frozen: str
    lineage: list[LineageEdge]


@dataclass(frozen=True, slots=True)
class _Copied:
    """One decision's copy: `left` '' with the newest source version it holds and the scope
    links the decision held at the source, or why it stopped; `wrote` once it may have
    written at the target."""

    left: str = ""
    version: int = 0
    links: list[ScopeLink] = field(default_factory=list)
    wrote: bool = False


@dataclass(frozen=True, slots=True)
class _CopyLeft:
    """What a stopped move copied that its target still holds, by the source's key: the
    keys holding its rows (`rows`), and the live or kept edges of the decision the target
    holds at each key that has any (`edges`)."""

    rows: set[str] = field(default_factory=set)
    edges: dict[str, list[LineageEdge]] = field(default_factory=dict)

    def keys(self) -> set[str]:
        return self.rows | self.edges.keys()


@dataclass(frozen=True, slots=True)
class _Strays:
    """What a removal of a move's copies left, by the source's key: copies whose removal
    is not confirmed (`left`), and copies a write made at the target since keeps
    (`kept`)."""

    left: set[str] = field(default_factory=set)
    kept: set[str] = field(default_factory=set)


# not a setting: a sentinel above every version (`next_version`, wall-clock nanoseconds);
# a check counting from it counts no change request
_ABOVE_EVERY_VERSION: Final = 2**63 - 1


@dataclass(frozen=True, slots=True)
class _Stamp:
    """A move's stamp of one decision, as `_keep_stamps` stores it: `since`, drawn before
    the copy, at or below which each store's change requests were there for it, and
    `raised`, by store, the stamp a carry of the decision's requests out of that store drew
    before its copy, once that copy landed (`_raise_stamps`), which bounds that store's
    checks alone: the other store's requests at or below it were never read by that
    carry."""

    since: int
    raised: Mapping[str, int] = field(default_factory=dict)

    def of(self, namespace: str) -> int:
        """The stamp the checks of `namespace`'s requests count from."""
        return self.raised.get(namespace, self.since)

    def lifted(self, namespace: str, to: int) -> _Stamp:
        """This stamp with `namespace`'s raised to `to`, where that is higher."""
        if to <= self.of(namespace):
            return self
        return _Stamp(self.since, {**self.raised, namespace: to})

    def body(self, moved_from: str) -> dict[str, Any]:
        """The control state's body for a move from `moved_from`."""
        raised = {"raised": dict(sorted(self.raised.items()))} if self.raised else {}
        return {"from": moved_from, "since": self.since, **raised}

    @staticmethod
    def read(body: Mapping[str, Any], moved_from: str) -> _Stamp | None:
        """The stamp `body` holds for a move from `moved_from`; None for another or one it
        cannot read."""
        since, raised = body.get("since"), body.get("raised", {})
        if body.get("from") != moved_from or not isinstance(since, int):
            return None
        if not isinstance(raised, dict) or not all(
            isinstance(k, str) and isinstance(v, int) for k, v in raised.items()
        ):
            return None
        return _Stamp(since, dict(raised))


@dataclass(frozen=True, slots=True)
class _Stamps:
    """The stamps a call's purges carry change requests with (`_purge`), as a move from
    `moved_from` stored them, by memory id: `stored`, what the control state holds as this
    call last wrote or read it, which a raise and a drop compare with, and `used`, what the
    call's own checks count from, raised by each of its carries whether or not the raise was
    stored (`_raise_stamps`); and `of`, the memory id of each key the call purges. A view of
    other keys (`at`) shares both, so a raise a removal's purge at the target makes is the
    one its caller drops."""

    moved_from: str
    stored: dict[str, _Stamp]
    used: dict[str, _Stamp]
    of: Mapping[str, str]

    @staticmethod
    def held(moved_from: str, by_id: Mapping[str, _Stamp], ids: Mapping[str, str]) -> _Stamps:
        """The stamps `by_id` of the keys `ids` (key -> memory id) with one."""
        return _Stamps(
            moved_from, dict(by_id), dict(by_id), {k: i for k, i in ids.items() if i in by_id}
        )

    def at(self, keys: Mapping[str, str]) -> _Stamps:
        """The stamps of `keys` (key -> the key of this view it names)."""
        of = {t: self.of[k] for t, k in keys.items() if k in self.of}
        return _Stamps(self.moved_from, self.stored, self.used, of)

    def by_key(self, namespace: str) -> dict[str, int]:
        """Key -> the stamp the checks of `namespace` count from
        (`decision_purge.purge_keys`'s `asks_since`)."""
        return {k: self.used[i].of(namespace) for k, i in self.of.items()}

    def stored_of(self, memory_ids: Iterable[str]) -> dict[str, _Stamp]:
        """Memory id -> stored stamp of those of `memory_ids` with one (`_drop_stamps`)."""
        return {i: self.stored[i] for i in memory_ids if i in self.stored}


@dataclass(frozen=True, slots=True)
class CopiesOf:
    """A decision whose stopped moves from `store` left copies that a caller clears one key
    at a time (`purge_left`, `remove_moved`): its key and memory id there, every memory id
    that key holds (`ids`, its own among them: `purge_store.incarnations`), and the stamp
    the moves stored as the caller read it once (`stamps`, `copies_of`), whose raise for
    the copies' store each carry out of it lifts in place (`_raise_stamps`). Each clearing
    checks and carries the change requests of every one of `ids`, not only those its key
    holds, so a carry's raise stands for each id a later key's check counts from it."""

    store: str
    key: str
    memory_id: str
    ids: frozenset[str]
    stamps: _Stamps


async def extractor_heads(
    org: str, namespace: str, keys: Collection[str], *, tombstoned: bool = True
) -> dict[str, MemoryRow]:
    """The extractor's newest row of each of `keys` in `namespace` (a tombstone too, unless
    not `tombstoned`), read sequentially through the memory authority; a key with none is
    absent."""
    if not keys:
        return {}
    idents = {(org, *extractor_key(namespace, k)): k for k in keys}
    with decision_reads(), own_write_reads():
        rows = await memory_rows_by_identity_keys(
            list(idents), sequential=True, include_tombstoned=tombstoned
        )
    return {idents[i]: row for i, row in rows.items()}


async def _source_keys(org: str, docs: _Docs) -> list[str]:
    """The keys of the extractor's decisions of `docs.namespace` with a live or kept edge
    from one of `docs`."""
    with decision_reads(), own_write_reads():
        return await store.source_keys(
            org, docs.namespace, docs.name, SUPPORTING_STATES, uri_suffix=docs.suffix
        )


async def _judge(
    org: str, docs: _Docs, keys: Collection[str], *, whole: bool = True
) -> dict[str, _Judged]:
    """Each of `keys` whose extractor head in `docs.namespace` is served and holds a live
    or kept own edge citing one of `docs` and, with `whole`, none citing another
    document, with why it is frozen (`decision_frozen_reason`; `unknown` when the author
    of its content was not read, which keeps it) and every own edge in any state."""
    namespace = docs.namespace
    heads = await extractor_heads(org, namespace, keys, tombstoned=False)
    wanted = {k: extractor_key(namespace, k) for k, row in heads.items() if served(row)}
    if not wanted:
        return {}
    with decision_reads(), own_write_reads():
        edges = await decision_sources.edges_of_decisions(org, list(wanted.values()))
    standing: dict[str, tuple[MemoryRow, list[LineageEdge], list[LineageEdge]]] = {}
    for k, m in wanted.items():
        row = heads[k]
        lineage = own_edges(str(row.memory_id), edges.get(m, []))
        own = [e for e in lineage if e.state in SUPPORTING_STATES]
        cited = sum(1 for e in own if docs.cite(e))
        if cited and (cited == len(own) or not whole):
            standing[k] = (row, own, lineage)
    if not standing:
        return {}
    held = await decision_current.held_versions_by_key(org, namespace, list(standing))
    with decision_reads():
        authors = await decision_sources.content_authors(
            org, namespace, [(k, row_content_sha256(row)) for k, (row, _, _) in standing.items()]
        )
    out: dict[str, _Judged] = {}
    for k, (row, own, lineage) in standing.items():
        active = next((r for r in held.get(k, []) if r.status == "active"), None)
        record = parse_record_json(active.record_json) if active is not None else {}
        frozen = decision_frozen_reason(
            row, record, restore_edge(own), content_author=authors.get(k)
        )
        out[k] = _Judged(row, own, frozen, lineage)
    return out


async def _carried(
    org: str, docs: _Docs, judged: Mapping[str, _Judged], *, sent_to: str = ""
) -> tuple[dict[str, _Judged], set[str]]:
    """`judged` without each decision a person stands behind none of whose documents has
    a copy now: live in `docs.namespace` or, with `sent_to`, at the address the switch
    sends it to there (its address without `docs.suffix`). Its items left before the
    switch, which takes none of them to new readers, so it neither moves nor retires.
    Beside it, the keys of those decisions while `docs.in_transit`: their copies may be
    on their way rather than gone, so they wait for a later call."""
    uris = {e.source_uri for j in judged.values() if j.frozen for e in j.edges}
    if not uris:
        return dict(judged), set()
    with decision_reads():
        here = await document_state.head_facts(org, docs.namespace, uris)
        live = {uri for uri, head in here.items() if not head.deleted}
        if sent_to and (rest := uris - live):
            sent = {uri.removesuffix(docs.suffix): uri for uri in rest}
            there = await document_state.head_facts(org, sent_to, sent)
            live |= {sent[uri] for uri, head in there.items() if not head.deleted}
    carried = {
        k: j
        for k, j in judged.items()
        if not j.frozen or any(e.source_uri in live for e in j.edges)
    }
    return carried, (set(judged) - carried.keys() if docs.in_transit else set())


async def dry_run(org: str, namespace: str, source_name: str, *, source_id: str = "") -> MoveCounts:
    """What a switch of the path of the source `source_name`, whose documents live in
    `namespace` (its mirror when `source_id`, its id, is given), does with the decisions
    mined from them, counted from their live and kept edges from those documents, the
    rule a widening retires and moves by: `move` those a person confirmed, pinned or
    edited (or whose author was not read) while one of those documents has a copy,
    `retire` the unreviewed. A count of this moment: mining changes it."""
    docs = _docs(namespace, source_name, source_id)
    return await _counts(org, docs, await _judge(org, docs, await _source_keys(org, docs)))


async def narrowing_of(
    org: str, namespace: str, source_name: str
) -> tuple[dict[str, str], dict[str, Found]]:
    """The decisions of `namespace` holding a live or kept own edge from `source_name`'s
    documents there, as a narrowing of the source finds them in one read of their lineage:
    the unreviewed ones only those documents support (key to memory id), which retire whole
    (`retire_unreviewed`), and the ones it judges by version (`decision_narrowing`): each a
    person or a process stands behind, whatever else supports it, and each unreviewed one
    another source supports too, which retires when it holds words only those documents
    gave (`retire_shared`)."""
    docs = _docs(namespace, source_name, "")
    judged = await _judge(org, docs, await _source_keys(org, docs), whole=False)
    found = _found(judged, docs)
    return {k: str(j.row.memory_id) for k, j in judged.items() if k not in found}, found


async def narrowing_preview(
    org: str, namespace: str, source_name: str
) -> tuple[MoveCounts, dict[str, Found]]:
    """What a narrowing of the source `source_name` does with the decisions mined from its
    documents in `namespace`, from one read of their lineage: the counts `dry_run`
    answers, and the decisions it judges by version (`narrowing_of`)."""
    docs = _docs(namespace, source_name, "")
    judged = await _judge(org, docs, await _source_keys(org, docs), whole=False)
    return await _counts(org, docs, judged), _found(judged, docs)


def _found(judged: Mapping[str, _Judged], docs: _Docs) -> dict[str, Found]:
    return {
        k: Found(j.row, j.lineage, j.frozen)
        for k, j in judged.items()
        if j.frozen or not all(docs.cite(e) for e in j.edges)
    }


def source_items(
    namespace: str, source_name: str, edges: Iterable[LineageEdge]
) -> frozenset[tuple[str, str]]:
    """The addresses among `edges` of `source_name`'s documents in `namespace`, by the
    match a narrowing of the source finds its decisions by (`narrowing_of`)."""
    docs = _docs(namespace, source_name, "")
    return frozenset(e.address for e in edges if docs.cite(e))


async def _counts(org: str, docs: _Docs, judged: Mapping[str, _Judged]) -> MoveCounts:
    """`dry_run`'s counts of `judged`: of the decisions every live or kept own edge of
    which cites one of `docs`, those a person or a process stands behind while one of
    those documents has a copy (`move`, `_carried`) and the unreviewed (`retire`)."""
    whole = {k: j for k, j in judged.items() if all(docs.cite(e) for e in j.edges)}
    carried, _ = await _carried(org, docs, whole)
    move = sum(1 for j in carried.values() if j.frozen)
    return MoveCounts(move=move, retire=len(carried) - move)


async def _audit(inp: Any) -> None:
    """The audit row of an in-process `memory.delete_version`, as the transport writes
    it for a call: the writer actor and the input as `audit.input_subject` shapes it.
    Best effort, as there."""
    from server.observability import audit

    await audit.emit(
        "memory.delete_version",
        org=inp.org,
        namespace=inp.namespace,
        actor=writer_actor("-"),
        subject=audit.input_subject(inp),
    )


async def _retire(
    org: str,
    docs: _Docs,
    memory_key: str,
    memory_id: str,
    *,
    whole: bool = True,
    unasked: set[DocRef] | None = None,
) -> str:
    """Retire one unreviewed decision under its review lease, read again there (`_judge`,
    with `whole`): its live own edges dropped first, so its tombstone never reads as a
    person's delete, then the row withdrawn at the version read (no refusal, so the new
    scope may mine the same words again), its pending proposals superseded and the
    documents of another source whose edges went asked to be mined again (`mine_again`;
    with `whole`, every edge cites `docs`), each one an ask did not reach added to
    `unasked` when given. `retired`; `kept` when a person stood behind it since, so it
    moves; `stays` when it is no longer the source's to retire (no longer served, or,
    with `whole`, another source supports it too); `left` when another row took the key
    or its tombstone did not land. Its edges are written back whenever its tombstone did
    not land, a delete that raised included."""
    from server.memory.api.models_crud import MemoryDeleteVersionInput
    from server.memory.app.handlers import handle_memory_delete_version

    namespace = docs.namespace
    async with review_lease(org, memory_id):
        judged = (await _judge(org, docs, [memory_key], whole=whole)).get(memory_key)
        if judged is None:
            return "stays"
        if str(judged.row.memory_id) != memory_id:
            return "left"
        if judged.frozen:
            return "kept"
        dropped = await decision_sources.drop_edges(org, judged.edges, wait=True)
        inp = MemoryDeleteVersionInput(
            org=org,
            namespace=namespace,
            agent=EXTRACTOR_AGENT,
            memory_key=memory_key,
            version=judged.row.version,
            withdraw_version=True,
        )
        try:
            tombstoned = (await handle_memory_delete_version(inp)).tombstoned
        except Exception:
            # The row may still be served: the cascade finds a decision by its edges.
            head = (await extractor_heads(org, namespace, [memory_key])).get(memory_key)
            if head is not None and served(head):
                await decision_sources.write_edges(dropped, at_read=True)
            raise
        if not tombstoned:
            await decision_sources.write_edges(dropped, at_read=True)
            return "left"
        await _audit(inp)
        await placing.supersede_pending(org, memory_key_of(judged.row))
        theirs = [e for e in judged.edges if not docs.cite(e)]
        missed = await mine_again(org, namespace, memory_key, theirs)
        if unasked is not None:
            unasked |= missed
    return "retired"


async def _retire_judged(
    org: str, docs: _Docs, judged: Mapping[str, _Judged], *, until: float
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed of `judged` (`_retire_each`), none started past `until`: the
    keys retired, and every other judged decision with what it is, `kept` (a person
    stands behind it: it moves), `left` or `later`; one no longer the source's (`stays`)
    is in neither."""
    ids = {k: str(j.row.memory_id) for k, j in judged.items() if not j.frozen}
    retired, others = await _retire_each(
        org, docs, ids, spent=lambda: time.monotonic() >= until, whole=True
    )
    return retired, {k: "kept" for k, j in judged.items() if j.frozen} | others


async def retire_unreviewed(
    org: str,
    namespace: str,
    source_name: str,
    ids: Mapping[str, str],
    *,
    spent: Callable[[], bool],
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed decisions `ids` (key to memory id) of `namespace` that only
    `source_name`'s documents there support (`narrowing_of`), as a narrowing of the source
    does (`decision_narrowing`): the mirror mines them again from the copies the switch
    sends. None starts once `spent` answers True. The keys retired, and every other with
    why it was left (`_retire_each`)."""
    docs = _docs(namespace, source_name, "")
    return await _retire_each(org, docs, ids, spent=spent, whole=True)


async def retire_shared(
    org: str,
    namespace: str,
    source_name: str,
    ids: Mapping[str, str],
    *,
    spent: Callable[[], bool],
    unasked: set[DocRef] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed decisions `ids` (key to memory id) of `namespace` that
    `source_name`'s documents there support while another source supports them too, as a
    narrowing does with one that holds words only the source's documents gave
    (`decision_narrowing`): every live or kept own edge dropped, the other source's too,
    whose documents are then asked to be mined again (`mine_again`), so the decision is
    stated again from their words alone; each one an ask did not reach is added to
    `unasked` when given. None starts once `spent` answers True. The keys retired, and
    every other with why it was left (`_retire_each`)."""
    docs = _docs(namespace, source_name, "")
    return await _retire_each(org, docs, ids, spent=spent, whole=False, unasked=unasked)


async def _retire_each(
    org: str,
    docs: _Docs,
    ids: Mapping[str, str],
    *,
    spent: Callable[[], bool],
    whole: bool,
    unasked: set[DocRef] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """`_retire` each decision of `ids` (key to memory id), none started once `spent`
    answers True: the keys retired, and every other with why it was left (`kept` when a
    person stood behind it since, `left`, or `later` when not started); one no longer the
    source's (`stays`) is in neither."""

    async def retire(memory_key: str) -> str:
        if spent():
            return "later"
        return await _retire(org, docs, memory_key, ids[memory_key], whole=whole, unasked=unasked)

    unreviewed = sorted(ids)
    got = await bounded_gather(
        MOVES_AT_ONCE, (retire(k) for k in unreviewed), return_exceptions=True
    )
    retired: list[str] = []
    others: dict[str, str] = {}
    for k, outcome in zip(unreviewed, got, strict=True):
        if isinstance(outcome, BaseException):
            log.warning("decision %s/%s not retired: %s", docs.namespace, k, outcome)
            others[k] = "left"
        elif outcome == "retired":
            retired.append(k)
        elif outcome != "stays":
            others[k] = outcome
    return retired, others


async def mine_again(
    org: str, namespace: str, memory_key: str, edges: Collection[LineageEdge]
) -> frozenset[DocRef]:
    """Ask the next mining of the document of each live edge of `edges`, another source's,
    which a narrowing took off the decision `memory_key` of `namespace`, to mine it again
    at its revision (`decision_mining.ask_compare`, naming the key), so the decision is
    stated again in `namespace` from that document's words alone, a whole mining billed
    to its source's budget. Only a narrowing asks, and it runs once every live process
    keeps the asks (`decision_gates.scope_ready`, past `COMPARE_ASKS_MIGRATION`). Best
    effort: the decision is taken off already, and an ask not sent leaves it to that
    document's next change. The documents an ask did not reach, which the narrowing
    counts (`Narrowed.unasked`): its work is private, whose log lines are dropped."""
    docs = frozenset(e.address for e in edges if e.state == "live")
    if not docs:
        return frozenset()
    from server.knowledge.app import decision_mining

    try:
        await decision_mining.ask_compare(org, namespace, [(*d, memory_key) for d in sorted(docs)])
    except Exception:  # noqa: BLE001 — the decision comes back at its documents' next change
        return docs
    return frozenset()


async def _strays(
    org: str,
    memory_ids: Mapping[str, str],
    *,
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
) -> _CopyLeft:
    """What the target holds, at the key a move writes each of `memory_ids` (key -> the
    memory id of its head at the source) at (`_at`), of rows a move copied from the
    source, whole or in part: a row under a memory id the source's versions of the key
    held, a record whose id the source's records of the key hold, or a live or kept edge
    under such a memory id, which is what a removal leaves once its rows are gone and
    before its edges are written `deleted`. Ids are kept by a copy and drawn afresh by
    every other write, so no other decision's rows match."""
    keys = sorted(memory_ids)
    if not keys:
        return _CopyLeft()
    of_target = {_at(renamed, k): k for k in keys}
    with decision_reads(), own_write_reads():
        edges = await decision_sources.edges_of_decisions(
            org, [extractor_key(to_store, t) for t in of_target]
        )
    edges_at = {key[4]: of_key for key, of_key in edges.items() if of_key}
    ids_there = await purge_store.incarnations(org, to_store, sorted(of_target))
    records_there = await purge_store.record_ids(org, to_store, sorted(of_target))
    found = sorted(of_target[t] for t in set(ids_there) | set(records_there) | set(edges_at))
    if not found:
        return _CopyLeft()
    ids = await purge_store.incarnations(org, from_store, found)
    held_records = await purge_store.record_ids(org, from_store, found)
    mine = {k: ids.get(k, set()) | {memory_ids[k]} for k in found}
    edged = {
        k: [
            e
            for e in edges_at.get(_at(renamed, k), [])
            if e.state in SUPPORTING_STATES and str(e.memory_id) in mine[k]
        ]
        for k in found
    }
    return _CopyLeft(
        {
            k
            for k in found
            if ids_there.get(_at(renamed, k), set()) & mine[k]
            or records_there.get(_at(renamed, k), set()) & held_records.get(k, set())
        },
        {k: of_key for k, of_key in edged.items() if of_key},
    )


async def _remove_held_strays(
    org: str,
    memory_ids: Mapping[str, str],
    *,
    leased: Collection[str],
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    until: float,
    stamps: _Stamps | None,
    asks_of: Mapping[str, Collection[str]] | None = None,
) -> _Strays:
    """Purge from the target what a move copied of the decisions `memory_ids` (key -> its
    memory id) that the source still holds under that id (`_strays`), at the key the move
    writes each at (`_at`): a move that stopped before the source's deletes ran. The caller
    holds the review leases `leased` names, those of `memory_ids` among them. A target head
    that is not one of the source's own versions of the key under a memory id the source's
    key held (`_copied_head`) is a write made there since the copy, which keeps its rows, as
    does one written while the purge waits for its fence (`decision_purge.HeadsMoved`). A
    change request filed on the copy since the move's stamp in `stamps` (by the source's
    key) for the target's checks, which a raise for the source's leaves as drawn, whose
    decision stays in the source, is carried there before the purge deletes it (`_purge`,
    `decision_purge.AsksLeft`), which raises the target's; for a key with none (a later
    call's that finds no stamp stored) none is carried, and a copy holding one the source
    lacks is left; where the source's key holds a redacted version, or that read fails, none
    is carried and the copy goes with every request on it (`_redacted`); `asks_of` (by the
    source's key) names the memory ids whose requests count in place of those the copy holds
    (`_purge`). Where such a write finds only the decision's edges, a removal whose rows
    went before the key was written again, those edges alone are written `deleted`
    (`_edges_deleted`): the purge would take the other write's rows with them. The purge is
    called again while a key is not confirmed, until `until` (`_purge`). The keys whose copy
    is left, their removal not confirmed (or, on a failure, logged, every key of
    `memory_ids`), and those whose copy a write there keeps. A later widening finds such a
    copy again by its rows or its edges."""
    try:
        heads = await extractor_heads(org, from_store, memory_ids)
        held = {k: i for k, i in memory_ids.items() if k in heads and str(heads[k].memory_id) == i}
        found = await _strays(org, held, from_store=from_store, to_store=to_store, renamed=renamed)
        at = {k: _at(renamed, k) for k in found.keys()}
        there = await extractor_heads(org, to_store, at.values())
        taken = {
            k
            for k, t in at.items()
            if t in there and not await _copied_head(org, there[t], from_store, k, held[k])
        }
        edged = {k: found.edges[k] for k in taken - found.rows}
        undeleted = await _edges_deleted(edged)
        kept = taken - edged.keys()
        left = {t: k for k, t in at.items() if k not in taken}
        versions = {t: int(there[t].version) for t in left if t in there}
        # The decision stays in the source: a link to its copy names it there again.
        confirmed, stale = await _purge(
            org,
            to_store,
            sorted(left),
            until=until,
            moved_to=from_store,
            renamed={t: k for t, k in left.items() if t != k},
            held=versions,
            leased=leased,
            stamps=None if stamps is None else stamps.at(left),
            asks_of=None if asks_of is None else {t: asks_of[k] for t, k in left.items()},
        )
        kept |= {k for t, k in left.items() if t in stale}
        return _Strays({k for t, k in left.items() if t not in confirmed | stale} | undeleted, kept)
    except Exception as e:  # noqa: BLE001 — a copy left behind is removed by the next widening
        log.warning("decisions of %s: copies in %s not removed: %s", from_store, to_store, e)
        return _Strays(set(memory_ids))


async def _edges_deleted(edges: Mapping[str, list[LineageEdge]]) -> set[str]:
    """Write `deleted` the edges a removal left (key -> the decision's live or kept edges
    at the key it was copied to), as a confirmed purge writes them, at a key whose rows
    another decision holds since. The keys whose edges are not all written: one rewritten
    since its read waits for the next removal."""
    left: set[str] = set()
    for memory_key, of_key in sorted(edges.items()):
        written = await decision_sources.set_edge_state(
            of_key, state="deleted", cause=MOVED_CAUSE, pass_id=_PASS
        )
        if written != len(of_key):
            left.add(memory_key)
    return left


async def _copied_head(
    org: str, head: MemoryRow, from_store: str, memory_key: str, memory_id: str
) -> bool:
    """Whether `head`, the target's newest row at the key a move of the source's decision
    `memory_key` (whose head is under `memory_id`) wrote, is a row the move copied: under a
    memory id the source's key held, its head's or an earlier incarnation's, which a copy
    stopped partway leaves newest (`_write_target` copies the versions oldest first), at
    a version the source holds of the key. A copy keeps both and every other write draws
    them afresh. Versions are each store's own stamps, so no order between the two stores'
    says which write came last."""
    if str(head.memory_id) != memory_id:
        with decision_reads(), own_write_reads():
            held = await purge_store.incarnations(org, from_store, [memory_key])
        if str(head.memory_id) not in held.get(memory_key, set()):
            return False
    with decision_reads(), own_write_reads():
        versions = await store.memory_versions(org, from_store, memory_key)
    return int(head.version) in versions


async def _remove_strays(
    org: str,
    memory_keys: Collection[str],
    *,
    from_store: str,
    to_store: str,
    until: float,
    renamed: Mapping[str, str] = NONE_MOVED,
    copies: CopiesOf | None = None,
) -> _Strays:
    """`_remove_held_strays` for those of `memory_keys` whose target holds a copy, at the
    key a move writes each at (`_at`), under their review leases, taken here: a move holds
    them from its first copy through its purge, so no copy in progress is taken for one
    left behind. The keys whose copy is left, a key whose lease another holds or that was
    not reached by `until` included, for the caller to keep where its next run finds them
    (on a failure, logged, every key of `memory_keys`), and those whose copy a write made
    at the target since keeps. A change request filed on a copy since the stamp the move
    that made it stored (`_stamps`) is carried to the source first; with none stored none
    is carried, and a copy holding one the source lacks is left. The stamp is deleted once
    the copy is no longer left. With `copies` (the decision and its stamp as a caller that
    clears its other copies read them, `copies_of`), the removal checks and carries the
    requests of every one of its ids with that stamp, a carry raises it in place, and the
    caller deletes it once every copy is clear (`drop_move_stamp`)."""
    try:
        heads = await extractor_heads(org, from_store, memory_keys)
        found = await _strays(
            org,
            {k: str(h.memory_id) for k, h in heads.items()},
            from_store=from_store,
            to_store=to_store,
            renamed=renamed,
        )
        ids = {k: str(heads[k].memory_id) for k in found.keys()}
        if not ids:
            return _Strays()
        async with _leased(org, ids, until=until) as missed:
            held = {k: i for k, i in ids.items() if k not in missed}
            if copies is None:
                by_id = await _stamps(org, held.values(), from_store=from_store)
                used = _Stamps.held(from_store, by_id, held)
            else:
                used = copies.stamps
            strays = await _remove_held_strays(
                org,
                held,
                leased=held.values(),
                from_store=from_store,
                to_store=to_store,
                renamed=renamed,
                until=until,
                stamps=used,
                asks_of=None if copies is None else dict.fromkeys(held, copies.ids),
            )
            if copies is None:
                removed = used.stored_of(i for k, i in held.items() if k not in strays.left)
                await _drop_stamps(org, removed, from_store=from_store)
        return _Strays(strays.left | missed.keys(), strays.kept)
    except Exception as e:  # noqa: BLE001 — a copy left behind is removed by the next widening
        log.warning("decisions of %s: copies in %s not removed: %s", from_store, to_store, e)
        return _Strays(set(memory_keys))


class _Versions(NamedTuple):
    """What a move copies of a decision's memory versions (`_versions_to_copy`): the copy of
    each version the target lacks, oldest first; the source's newest version; the memory
    ids its versions held; each version the copy adds, with its content hash and whether
    it deletes the key; and every version the source holds."""

    rows: list[dict[str, Any]]
    version: int
    ids: set[str]
    added: list[Version]
    source: frozenset[int]


async def _versions_to_copy(
    org: str, head: MemoryRow, *, from_store: str, to_store: str, to_key: str
) -> _Versions:
    """Every memory version of the decision `head` heads that the target lacks at `to_key`,
    oldest first, as its copy: its memory id, version, trace and expiry reason kept, a
    writer's own edit (`memory.update_by_id`) among them. Read before anything is written:
    OverloadedError while the Postgres authority's journal holds a version of the key
    ClickHouse, which the versions are read from, does not hold yet."""
    memory_key = head.memory_key
    with decision_reads(), own_write_reads():
        versions = await store.memory_versions(org, from_store, memory_key)
        there = set(await store.memory_versions(org, to_store, to_key))
    rows = await fetch_version_rows(
        org, from_store, [(memory_key, v) for v in versions], sequential=True
    )
    own = sorted(
        (r for r in rows if (r.agent, r.user_id, r.session_id) == EXTRACTOR_WRITER),
        key=lambda r: int(r.version),
    )
    ids = {str(r.memory_id) for r in own} | {str(head.memory_id)}
    await require_delivered(org, from_store, memory_key, ids, versions)
    adds = [row for row in own if int(row.version) not in there]
    copies = [
        build_memory_version_row(
            row,
            namespace=to_store,
            memory_key=to_key,
            source_trace=row.source_trace,
            expire_reason=row.expire_reason,
        )
        for row in adds
    ]
    added = [
        Version(int(r.version), row_content_sha256(r), tombstoned=r.tombstoned_at is not None)
        for r in adds
    ]
    newest = max((int(r.version) for r in own), default=0)
    return _Versions(copies, newest, ids, added, frozenset(int(r.version) for r in own))


async def require_delivered(
    org: str,
    namespace: str,
    memory_key: str,
    memory_ids: Collection[str],
    versions: Collection[int],
    *,
    before: int | None = None,
) -> None:
    """OverloadedError while the Postgres authority's journal holds a version of the
    extractor's key in `namespace`, under one of `memory_ids`, that `versions`, read from
    ClickHouse, lack, and that is older than `before` when given: a judgment or a copy of
    the key's versions waits for it to be delivered. Nothing to wait for under ClickHouse
    alone."""
    if not pg.enabled():
        return
    key = (org, *extractor_key(namespace, memory_key))
    journal = await pg_memory.key_versions(key, sorted(memory_ids))
    missing = {v.version for v in journal}.difference(versions)
    if any(before is None or v < before for v in missing):
        raise OverloadedError("a version of the decision is not in ClickHouse yet")


@dataclass(frozen=True, slots=True)
class _Redacted:
    """What a redaction of a copy of the decision in the target removed there, which a move's
    copies leave out (`_target_redacted`), told by the versions the target holds scrubbed:
    `scrubbed`, whether it holds one; `live`, the content hash of the target's live head
    once the copy lands ('' for none), whose text a redaction keeps; `records`, the ids of
    the source's records of the scrubbed versions, which the redaction deleted with them,
    and the proposals built on them (`redaction_lineage.records_of_versions`); `suggested`,
    the values the target's code links hold a suggestion from (`store.suggested_inputs`);
    and `head`, the source's head when its value is the live head's, whose chunks a copy may
    add."""

    scrubbed: bool = False
    live: str = ""
    records: frozenset[str] = frozenset()
    suggested: frozenset[str] = frozenset()
    head: MemoryRow | None = None

    def documents[R: Mapping[str, Any]](self, rows: Iterable[R]) -> list[R]:
        """The search documents of `rows` a copy writes: a fence, which holds no text, and
        each holding the live head's text (its real `content_sha256`, the version it was
        embedded from). A redaction deletes every other one there, one with no real hash
        judged by its excerpt, which a copy leaves out too."""
        return [
            r for r in rows if _fence(r) or same_text(hash_text(r.get("content_sha256")), self.live)
        ]

    def chunks[R: Mapping[str, Any]](
        self, rows: Iterable[R], there: Iterable[Mapping[str, Any]]
    ) -> list[R]:
        """The chunks of `rows`, the source's, a copy writes. A chunk names no version, and a
        redaction deletes every chunk there that is not of the live head's value: so each
        the target holds at the same index and text (`there`), whose state the source's
        takes, such as the tombstone a later value's write left, and each live one of the
        source head's value where that is the live head's (`head`)."""
        rows = list(rows)

        def place(row: Mapping[str, Any]) -> tuple[int, str]:
            return int(row["chunk_index"]), hash_text(row["content_sha256"])

        held = {place(r) for r in there}
        value = frozenset() if self.head is None else _value_chunks(self.head, rows)
        return [
            r
            for r in rows
            if place(r) in held or (r.get("tombstoned_at") is None and place(r) in value)
        ]


_NOTHING_REDACTED: Final = _Redacted()


def _fence(row: Mapping[str, Any]) -> bool:
    """Whether a search document is a fence: no excerpt, terms or vector, no text at all."""
    return not (
        row.get("content_excerpt")
        or int(row.get("embedding_dim") or 0)
        or row.get("entities")
        or row.get("concepts")
    )


def _value_chunks(head: MemoryRow, rows: Iterable[Mapping[str, Any]]) -> frozenset[tuple[int, str]]:
    """The `(chunk_index, content_sha256)` of each chunk a write of `head`'s value writes at
    its key, under the chunk rule of this build or an earlier one (`set_chunks`), planned as
    far as the highest index of `rows`."""
    from server.memory.app.set_chunks import passage_identities, set_chunk_identities

    reach = 1 + max((int(r["chunk_index"]) for r in rows), default=-1)
    kind = str(getattr(head, "memory_type", "") or "")
    planned = set_chunk_identities(head.value, kind, head.memory_key, at_least=reach)
    return planned | passage_identities(head.value, kind)


def _live(history: Iterable[Version]) -> Version | None:
    """The live head of a key's versions: the newest, unless it deletes the key or a
    redaction scrubbed it, as a redaction reads such a key as holding none."""
    held = list(history)
    newest = max((v.version for v in held), default=None)
    at = [v for v in held if v.version == newest]
    return None if not at or any(v.tombstoned or v.redacted for v in at) else at[0]


def _upto(held: Sequence[Version], source: Collection[int]) -> int | None:
    """The newest version the target holds (`held`) of the versions the source holds
    (`source`): an earlier copy wrote every record it copied above it. None for none."""
    return max((v.version for v in held if v.version in source), default=None)


def _records_gone(
    held: Sequence[Version], stamps: Sequence[RecordStamp], source: Collection[int]
) -> dict[str, bool]:
    """The source's records of `stamps` an earlier copy could have written to the target and
    the versions `held` there pair with, each with whether a redaction of the copy there
    deleted it with the versions it scrubbed, paired as that redaction paired the copy's
    records (`redaction_lineage.records_of_versions`, the target's live head's run of copies
    keeping its own). A record written with a memory version is stamped after it
    (`records.write_record` draws its own), so one stamped below the first version the
    source holds above the newest the target holds of its versions (`_upto`), or at any
    stamp where it holds none above, was there for that copy; one stamped at or above that
    version was not, and is not named. A record with no version of its own, a history record
    (`records.write_closed_record`), may have been written at any time: one the target's
    versions pair with none, as for another text than theirs, no redaction there takes, and
    it is not named. A copy writes every record at one version drawn after the versions it
    copies (`records.copy_records`), so each is paired at that newest version, not at the
    source's own stamp: a later version repeating the record's text, such as a pin, pairs it
    at the target and not at the source. A record an erasure scrubbed states no text and is
    paired by its stamp alone, at the newest version up to `upto` holding the text of the
    version its own stamp falls on (`_paired_at`). Not counted: a version written in the
    target while a copy ran, between its versions and its records; a version written there
    after its redaction ran, which repeating a taken record's text after another text pairs
    that record with a version no redaction scrubbed; a record's own copy stamp once a later
    repeat copied versions the source wrote since that copy, where the record is paired at
    the newest of those; and whether a record an erasure scrubbed has a version of its own:
    a history record the earlier copy never wrote, as where that copy stopped before its
    records or the source wrote it since, before any version it wrote since that copy, is
    paired as a version's record, so it may be named, and the source's purge then deletes
    its one copy, which states no text. No text tells such a stub from a version's erased
    record a redaction there took, and writing that one back would restore a record the
    redaction removed, so both are named. Empty where the target holds no version of the
    source's."""
    upto = _upto(held, source)
    if upto is None:
        return {}
    after = min((v for v in source if v > upto), default=None)
    earlier = [
        s._replace(first_version=_paired_at(held, s, upto))
        for s in stamps
        if after is None or s.first_version < after
    ]
    # A redaction of every version takes each record the versions pair with at all.
    paired = set(records_of_versions(held, [v.version for v in held], earlier, live=None))
    scrubbed = [v.version for v in held if v.redacted]
    live = _live(held)
    gone = set(
        records_of_versions(held, scrubbed, earlier, live=None if live is None else live.version)
    )
    return {s.record_id: s.record_id in gone for s in earlier if s.record_id in paired}


def _paired_at(held: Sequence[Version], stamp: RecordStamp, upto: int) -> int:
    """The stamp `_records_gone` pairs the source's record `stamp` at among the versions
    `held` in the target: `upto`, the newest the target holds of the source's, above which
    the earlier copy wrote every record. A record an erasure scrubbed states no text, and
    one paired by its stamp alone goes with the newest version at or below it, so it is
    stamped at the newest version at or below `upto` holding the text of the version its own
    stamp falls on, the newest non-tombstone version the target holds at or before the older
    of its stamp and `upto`. Only a copy the target no longer holds where a purge of records
    deletes it first (`records.records_held`) is decided by this pairing (`_target_redacted`
    keeps every other), and both steps are needed for it: its own version's text, where a
    redaction of that version took the copy though the newest version stands, and the newest
    version up to `upto` holding that text, where a pin of it took the copy with the pin. A
    version above `upto` that repeats the text after another text is not counted: the
    redaction kept a copy such a version stood for, and that copy the target still holds."""
    if not record_is_scrubbed(stamp.record_json):
        return upto
    marks = [v for v in held if not v.tombstoned and v.version <= upto]
    own = max(
        (v for v in marks if v.version <= stamp.first_version),
        key=lambda v: v.version,
        default=None,
    )
    if own is None:
        return upto
    return max(v.version for v in marks if v.content_sha256 == own.content_sha256)


def _texts_taken(held: Sequence[Version], source: Collection[int]) -> bool:
    """Whether a redaction of a copy in the target took every record the copy could have
    written there, where the source holds no record to pair (`_records_gone`): a copy's
    record states a text of a version it copied, at or below the newest the target holds
    of the source's versions (`_upto`; every version with none of them left), and pairs
    with the newest version there holding that text, so for each such text that version
    is scrubbed and comes before the target's live head's run of copies, whose record a
    redaction keeps (`redaction_lineage.records_of_versions`)."""
    upto = _upto(held, source)
    newest: dict[str, int] = {}
    for v in held:
        if not v.tombstoned and (upto is None or v.version <= upto):
            newest[v.content_sha256] = max(v.version, newest.get(v.content_sha256, v.version))
    scrubbed = {v.version for v in held if v.redacted}
    live = _live(held)
    run = None
    if live is not None:
        texts = {v.version: v.content_sha256 for v in held}
        run = run_start(sorted(texts), texts, live.version)
    return bool(newest) and all(
        at in scrubbed and (run is None or at < run) for at in newest.values()
    )


async def _target_redacted(
    org: str,
    head: MemoryRow,
    there: MemoryRow | None,
    versions: _Versions,
    *,
    from_store: str,
    to_store: str,
    to_key: str,
) -> _Redacted:
    """What a redaction of a copy of the decision `head` heads removed in the target at
    `to_key` (`_Redacted`), read before the move writes: nothing where the target holds no
    head there (`there`), as for a first move. The versions the target holds
    (`key_versions`, under the Postgres authority the journal's too), with those the copy
    adds (`versions`), tell whether one is scrubbed and which is the live head once the copy
    lands; the source's records and the target's code links are read only where one is, and
    the target's records only where the pairing (`_records_gone`) names one taken. A record
    the target still holds where a purge of records deletes it first
    (`records.records_held`: its row in `loom.memory_records`; under the Postgres authority
    a head, a row a pending send carries, or a row there at a status other than active) is
    one no purge of records there has reached yet, so it is never left out, whatever the
    pairing names: the source's state of it, such as an erasure's rewrite, is copied over
    it. One a purge stopped partway through goes as the pairing names it. A redaction there
    between its scrub and its purge of records, or whose purge stopped after its Postgres
    step, thus leaves its records held: the move writes the source's state of them over
    them, a tombstone too (under Postgres then the key's head), and the proposals built on
    them, which a rerun of the redaction removes again."""
    if there is None:
        return _NOTHING_REDACTED
    ids = sorted(versions.ids | {str(there.memory_id)})
    with decision_reads(), own_write_reads():
        held = await key_versions((org, *extractor_key(to_store, to_key)), ids)
    history = [*held, *versions.added]
    if not any(v.redacted for v in history):
        return _NOTHING_REDACTED
    live = _live(history)
    live_sha = hash_text(live.content_sha256) if live is not None else ""
    with decision_reads(), own_write_reads():
        stamps = await kind_records(
            (org, *extractor_key(from_store, head.memory_key)), [SCHEMA_NAME]
        )
        suggested = await store.suggested_inputs(org, to_store, ids)
    gone = {r for r, taken in _records_gone(held, stamps, versions.source).items() if taken}
    gone -= await records.records_held(org, to_store, to_key, gone)
    found = _Redacted(True, live_sha, frozenset(gone), frozenset(suggested))
    live_value = same_text(hash_text(row_content_sha256(head)), live_sha)
    return replace(found, head=head) if live_value else found


async def _copy_search(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    to_key: str,
    redacted: _Redacted = _NOTHING_REDACTED,
) -> None:
    """The key's search documents and a long value's chunks, again in the target at
    `to_key` through the paths that write their index copies with them; the chunks under
    the session that key derives (`set_chunk_session_id`). A search document keeps the
    vector of the key it was embedded at: a decision's key is a digest, read by no
    reader. Where a redaction of a copy in the target removed text (`redacted`), none that
    holds it (`_Redacted.documents`, `_Redacted.chunks`)."""
    with decision_reads(), own_write_reads():
        documents = await store.embedding_rows(org, from_store, memory_key)
        chunks = await store.chunk_rows(org, from_store, memory_key)
        if redacted.scrubbed:
            documents = redacted.documents(documents)
            if chunks:
                chunks = redacted.chunks(chunks, await store.chunk_rows(org, to_store, to_key))
    if documents:
        await insert_embedding_rows(
            [{**r, "namespace": to_store, "memory_key": to_key} for r in documents]
        )
    if chunks:
        old, new = set_chunk_session_id(memory_key), set_chunk_session_id(to_key)
        await insert_content_rows(
            get_client(),
            "loom.memory_chunks",
            [
                {
                    **r,
                    "namespace": to_store,
                    "session_id": new,
                    "parent_memory_key": to_key,
                    "source_url": new if r.get("source_url") == old else r.get("source_url"),
                }
                for r in chunks
            ],
        )


async def _copy_proposals(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    to_key: str,
    set_keys: Mapping[str, Any],
    drop: Collection[str] = (),
) -> None:
    """The key's proposals, again in the target at `to_key`, each record JSON's scope keys
    set as the records' (`set_keys`), but those built on a record of `drop`
    (`base_record_id`): a redaction of a copy in the target deleted them with it."""
    with decision_reads(), own_write_reads():
        rows = await store.proposal_rows(org, from_store, memory_key)
    await store.insert_proposals(
        [
            {
                **r,
                "namespace": to_store,
                "memory_key": to_key,
                "record_json": records.stored_record_json(
                    records.restamped_record(r["record_json"], set_keys)
                ),
            }
            for r in rows
            if str(r.get("base_record_id") or "") not in drop
        ]
    )


async def _copy_keyed(
    org: str,
    memory_key: str,
    ids: Collection[str],
    *,
    from_store: str,
    to_store: str,
    to_key: str,
    scope: str,
    stamp: int,
    landed: int | None = None,
    suggested: Collection[str] | None = None,
) -> None:
    """The keyed copies of the key at `to_key`, its change requests last among them, those
    at a version no newer than the move's `stamp` and, over a copy an earlier move landed,
    newer than `landed`, the stamp that move stored for the source's checks, as a carry
    copies them (`_carry_key`), with their asks' labels (`_with_ask_labels`), and its code
    links with a suggestion only where made from a value of `suggested` when given, then
    the edges, only once every other one wrote whole (`store.copy_rows`): RuntimeError
    naming what wrote short, so no edge stands at the target beside rows written short. A
    request above the stamp is left to the purge's check, which finds the target lacks it
    and carries it (`_carry_asks`)."""

    async def rows() -> None:
        short = await store.copy_rows(
            org,
            memory_key,
            ids,
            from_namespace=from_store,
            to_namespace=to_store,
            to_key=to_key,
            suggested=suggested,
        )
        if not await store.copy_change_requests(
            org,
            ids,
            from_namespace=from_store,
            to_namespace=to_store,
            to_key=to_key,
            since=landed,
            until=stamp,
        ):
            short.append("loom.memory_change_requests")
        if short:
            raise RuntimeError(f"copies written short: {', '.join(short)}")

    await _with_ask_labels(org, ids, rows, from_store=from_store, to_store=to_store)
    with decision_reads(), own_write_reads():
        if not await store.copy_edges(
            org,
            memory_key,
            from_namespace=from_store,
            to_namespace=to_store,
            to_key=to_key,
            scope=scope,
        ):
            raise RuntimeError("edges written short")


async def _with_ask_labels[T](
    org: str,
    ids: Collection[str],
    copy: Callable[[], Awaitable[T]],
    *,
    from_store: str,
    to_store: str,
) -> T:
    """Run `copy`, which copies the change requests of the memory ids `ids` from
    `from_store` to `to_store`, with the label of each of their labelled asks recorded under
    `to_store` first (`_carry_ask_labels`), and answer what it answers. Filing an ask
    (`memory.suggest_change`) takes no lease, so the target's labelled asks are read after
    the copy, and the label of one filed since the first read is recorded then. Raises what
    `copy` or a label raises."""
    with decision_reads(), own_write_reads():
        first = frozenset(await change_requests.labelled_asks(org, from_store, ids))
        await _carry_ask_labels(org, first, from_store=from_store, to_store=to_store)
        done = await copy()
        at_target = frozenset(await change_requests.labelled_asks(org, to_store, ids))
        await _carry_ask_labels(org, at_target - first, from_store=from_store, to_store=to_store)
    return done


async def _carry_asks(
    org: str,
    ids: Mapping[str, Collection[str]],
    *,
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    stamps: _Stamps,
) -> set[str]:
    """Copy into `to_store` the change requests of each key a purge of `from_store` found it
    lacks one of (`decision_purge.AsksLeft`: key -> every memory id whose requests count for
    it, those it holds or those the purge's `asks_of` names), those written since the key's
    stamp for `from_store`'s checks (`stamps`; a key with none carries none), each key's at
    the key the move writes the decision at there (`_at`, `_carry_key`): an ask filed after
    the move's copy, or, for a removal of that copy, one filed on the copy, whose decision
    stays in the source. Each key's carry raises its stamp for `from_store`'s checks to the
    one it drew before its copy (`_raise_stamps`): a request at or below it that `to_store`
    lacks was there once the copy landed, and a write there deleted it since, so it is not
    carried back. A removal's, or a narrowing's whole purge's (`purge_left`), carry back
    into the move's source carries no request of a key whose source holds a redacted
    version, or whose read of them failed (`_redacted`): its stamp for `from_store`'s checks
    is raised above every version instead, so its copy is removed with every request on it.
    The keys carried, or raised so; one whose carry failed is left for the next call, its
    purge not run."""
    held = {k: of_key for k, of_key in ids.items() if k in stamps.of}
    gone: set[str] = set()
    if to_store == stamps.moved_from:
        gone = await _redacted(org, held, to_store=to_store, renamed=renamed)
    # Such a key's copy goes with every request on it: its check counts none.
    carried = dict.fromkeys(gone, _ABOVE_EVERY_VERSION)
    for memory_key, of_key in sorted(held.items()):
        if memory_key in gone:
            continue
        since = stamps.used[stamps.of[memory_key]].of(from_store)
        to = await _carry_key(
            org,
            memory_key,
            of_key,
            since=since,
            from_store=from_store,
            to_store=to_store,
            to_key=_at(renamed, memory_key),
        )
        if to is not None:
            carried[memory_key] = to
    raises = {stamps.of[k]: to for k, to in carried.items()}
    await _raise_stamps(org, stamps, raises, namespace=from_store)
    return set(carried)


async def _redacted(
    org: str,
    ids: Collection[str],
    *,
    to_store: str,
    renamed: Mapping[str, str],
) -> set[str]:
    """Of the keys `ids` whose copy a removal or a whole purge takes, those whose key in the
    move's source `to_store` holds a version a redaction stamped, under either of its names
    (`store.redacted_keys`); every key where that read failed. The removal's check of the
    copy counts from the stamp for the target's checks, and requests above it reach the copy
    from the source too: under ClickHouse alone a carry out of the source raises the
    source's stamp alone (`_raise_stamps`), and under either authority a repeat move over a
    landed copy copies the source's requests above the stamp it kept and raises the source's
    alone (`_move_held`). A redaction at the source since deleted such a request there, and
    carrying it back would undo that delete. A version's `redacted_at` is when its redaction
    began, before it deleted the key's change requests (`curation.redact_version`), so no
    time tells such a request from one filed on the copy since the stamp: any redacted
    version counts, and an ask an agent filed or a decision a person recorded on the copy is
    lost with it, as a removal takes them on a build that carries none."""
    at = {_at(renamed, k): k for k in ids}
    try:
        with decision_reads(), own_write_reads():
            redacted = await store.redacted_keys(org, to_store, at)
    except Exception as e:  # noqa: BLE001 — a copy whose source was not read goes with its requests
        log.warning(
            "decisions of %s: redactions not read, carrying none back;"
            " the removal takes every request: %s",
            to_store,
            e,
        )
        return set(ids)
    if gone := {at[t] for t in redacted if t in at}:
        log.info(
            "decisions %s of %s: redacted at the source, carrying none back;"
            " the removal takes every request",
            sorted(gone),
            to_store,
        )
    return gone


async def _carry_key(
    org: str,
    memory_key: str,
    ids: Collection[str],
    *,
    since: int,
    from_store: str,
    to_store: str,
    to_key: str,
) -> int | None:
    """Copy into `to_store` at `to_key` the change requests of `ids` in `from_store` above
    `since` and at or below a stamp drawn first, once none at or below it can still land
    there (`decision_purge.request_stamp`), with their asks' labels (`_with_ask_labels`). A
    request above that stamp is left to the purge's next check. The stamp; None, logged,
    when the fence was busy, a send was left, or the copy or a label failed."""
    try:
        until = await decision_purge.request_stamp(org, from_store)
        if until is None:
            raise OverloadedError("the source's change requests are held by another fence")

        async def copy() -> bool:
            return await store.copy_change_requests(
                org,
                ids,
                from_namespace=from_store,
                to_namespace=to_store,
                to_key=to_key,
                since=since,
                until=until,
            )

        if not await _with_ask_labels(org, ids, copy, from_store=from_store, to_store=to_store):
            raise RuntimeError("change requests written short")
    except Exception as e:  # noqa: BLE001 — a request not carried keeps its key's purge from running
        log.warning("decision %s/%s: change requests not carried: %s", from_store, memory_key, e)
        return None
    return until


async def _raise_stamps(
    org: str, stamps: _Stamps, raises: Mapping[str, int], *, namespace: str
) -> None:
    """Raise, for the checks of `namespace`'s requests, the stamp of each decision of
    `raises` (memory id -> the stamp a carry of its requests out of `namespace` drew before
    its copy, which landed): in `stamps` for this call's own checks, and in the control
    state while it holds the stamp this call last stored there, compared as `_drop_stamps`
    compares, then in `stamps` as stored. The other store's checks keep their stamp. One not
    stored, logged where it failed, leaves the stored stamp lower, and a later call carries
    again a request the other store deleted since."""
    state = control_state.control_state()

    async def lift(memory_id: str, to: int) -> None:
        old = stamps.stored[memory_id]
        new = old.lifted(namespace, to)
        if new == old:
            return
        held_body, raised_body = old.body(stamps.moved_from), new.body(stamps.moved_from)

        async def decide(held: control_state.Versioned | None) -> control_state.Change[bool]:
            if held is not None and held.body == raised_body:
                return control_state.keep(True)  # this write, read back
            if held is None or held.body != held_body:
                return control_state.keep(False)
            return control_state.write(raised_body, True)

        try:
            done = await control_state.mutate(state, _stamp_key(org, memory_id), decide)
        except Exception as e:  # noqa: BLE001 — a stamp not raised carries a deleted request again
            log.warning("decision %s: move stamp not raised: %s", memory_id, e)
            return
        if done.result:
            stamps.stored[memory_id] = new

    for memory_id, to in raises.items():
        stamps.used[memory_id] = stamps.used[memory_id].lifted(namespace, to)
    await bounded_gather(MOVES_AT_ONCE, (lift(i, to) for i, to in sorted(raises.items())))


async def _carry_ask_labels(
    org: str, asks: Iterable[AskLabel], *, from_store: str, to_store: str
) -> None:
    """Record under `to_store` the label of each of `asks` (`labels.record_carried`): its
    label set under the target's shadow and its removal entries in the target's summary,
    as the ask's own write recorded them under `from_store`. An erasure of a namespace the
    label names, or of the person it holds, then finds the copy as it finds the source's
    ask. Raises what a label read or write raises."""
    for ask in sorted(asks):
        label = await _ask_label_set(org, ask, from_store=from_store, to_store=to_store)
        if label is not None:
            await labels.record_carried(org, to_store, label, actor=writer_actor("-"))


async def _ask_label_set(
    org: str, ask: AskLabel, *, from_store: str, to_store: str
) -> label_rules.LabelSet | None:
    """The label `ask` carries, with the items of its label set in `from_store`'s shadow.
    None for one whose set only `to_store`'s shadow holds: an ask filed at the target on a
    copy there, whose own write recorded its label (LabelStateUnavailable when neither
    shadow holds the set)."""
    items: tuple[label_scope.ItemRef, ...]
    item_set, items = 0, ()
    if ask.label_set_id:
        try:
            item_set, items = await labels.items_of_set(
                org, shadow_of(from_store), ask.label_set_id
            )
        except LabelStateUnavailable:
            await labels.items_of_set(org, shadow_of(to_store), ask.label_set_id)
            return None
    entries, removed = label_rules.row_label(ask.columns)
    return label_rules.LabelSet(
        entries,
        removed,
        label_rules.NOT_COMPUTED,
        label_rules.NOT_COMPUTED,
        checked=False,
        items=items,
        item_set_id=item_set,
    )


async def _blacklisted(org: str, memory_key: str, *, from_store: str, to_store: str) -> bool:
    """Whether the target's blacklist refuses the decision's active record, the check a
    decision's write runs (`check_version_blacklist`)."""
    from server.memory.app.decision import check_version_blacklist

    held = await decision_current.held_versions(org, from_store, memory_key)
    active = next((r for r in held if r.status == "active"), None)
    if active is None:
        return False
    try:
        await check_version_blacklist(org, to_store, parse_record_json(active.record_json))
    except HTTPException as e:
        if e.status_code != 422:
            raise
        return True
    return False


async def _write_target(
    org: str,
    head: MemoryRow,
    there: MemoryRow | None,
    *,
    from_store: str,
    to_store: str,
    to_key: str,
    set_keys: Mapping[str, Any],
    stamp: int,
    landed: int | None = None,
) -> _Copied:
    """Steps one to three of a move of the decision `head` heads to `to_key`, under its
    review lease, which the caller holds: unless refused, every memory version, its search
    documents, its proposals, the keyed rows, the change requests at or below the move's
    `stamp` among them, its edges and, last, its records, with the scope links it holds at
    the source. Over the copy an earlier move landed, `landed` is that move's stamp for the
    source's checks (`_move_stamps`), and the change requests are those above it alone.
    Where the target holds a version a redaction scrubbed when it is read, before the copies
    (`_target_redacted`), the copies leave out what that redaction removed: the records of
    the scrubbed versions and the proposals built on them, the search documents and chunks
    of another text than the live head's, and a code link's suggestion made from another
    value than the target's links hold one from (the versions copy only what the target
    lacks, so a scrubbed one stays as it is). A redaction that runs after that read is not
    seen, and the rows it deletes may be written again. The records go last so that a move
    stopped before them holds none at the target: an older build takes records stating a
    part's versions at their times for its own copy of that part, and would purge the
    collection's decision onto it (rolling-upgrade rule 1124).
    Their checks run first (`records.check_copy`), as the versions' reads and the
    authority's delivery check do (`_versions_to_copy`), so a target another decision's
    active record holds is refused, and a version the journal has not delivered answers
    `busy`, before anything is written. Refused when the target's head `there` at `to_key`
    is another decision, or, where the target holds no head yet, when its blacklist refuses
    this one; `busy` where the target holds no head yet but a history of the key, a history
    left by a removed copy whose delete still runs, which the version copy would take for
    versions it holds. A head there under an earlier incarnation of the source's key is the
    start of this decision's own copy, which a move stopped partway left (`_copied_head`):
    the move goes on over it."""
    memory_key = head.memory_key
    try:
        if there is not None and str(there.memory_id) != str(head.memory_id):
            if not await _copied_head(org, there, from_store, memory_key, str(head.memory_id)):
                return _Copied("refused")
        if there is None:
            with decision_reads(), own_write_reads():
                if await store.memory_versions(org, to_store, to_key):
                    return _Copied("busy")
            if await _blacklisted(org, memory_key, from_store=from_store, to_store=to_store):
                return _Copied("refused")
        await records.check_copy(
            org, memory_key, from_namespace=from_store, to_namespace=to_store, to_key=to_key
        )
        links = await decision_lineage_links.scope_links(org, from_store, memory_key)
        versions = await _versions_to_copy(
            org, head, from_store=from_store, to_store=to_store, to_key=to_key
        )
        redacted = await _target_redacted(
            org, head, there, versions, from_store=from_store, to_store=to_store, to_key=to_key
        )
    except records.CopyRefused:
        return _Copied("refused")
    except Exception as e:  # noqa: BLE001 — one decision's move must not stop the others
        log.warning("decision %s/%s not copied: %s", from_store, memory_key, e)
        return _Copied("busy" if isinstance(e, OverloadedError) else "failed")
    try:
        # One insert each, through the authority's own path.
        for copy in versions.rows:
            await insert_memory_versions([copy])
        await _copy_search(
            org,
            memory_key,
            from_store=from_store,
            to_store=to_store,
            to_key=to_key,
            redacted=redacted,
        )
        await _copy_proposals(
            org,
            memory_key,
            from_store=from_store,
            to_store=to_store,
            to_key=to_key,
            set_keys=set_keys,
            drop=redacted.records,
        )
        scope = str(set_keys.get("scope") or "")
        await _copy_keyed(
            org,
            memory_key,
            versions.ids,
            from_store=from_store,
            to_store=to_store,
            to_key=to_key,
            scope=scope,
            stamp=stamp,
            landed=landed,
            suggested=redacted.suggested if redacted.scrubbed else None,
        )
        await records.copy_records(
            org,
            memory_key,
            from_namespace=from_store,
            to_namespace=to_store,
            to_key=to_key,
            set_keys=set_keys,
            drop=redacted.records,
        )
    except records.CopyRefused:
        return _Copied("refused", wrote=True)
    except OverloadedError:
        return _Copied("busy", wrote=True)
    except Exception as e:  # noqa: BLE001 — one decision's move must not stop the others
        log.warning("decision %s/%s not copied: %s", from_store, memory_key, e)
        return _Copied("failed", wrote=True)
    return _Copied(version=versions.version, links=links, wrote=True)


async def _link(
    org: str, to_store: str, memory_key: str, *, memory_id: str, links: list[ScopeLink]
) -> bool:
    """The decision's lineage link set sent under its new owner, with the scope links it
    held (`links`), under its review lease, which the caller holds; whether it was sent.
    The purge erases the old owner's links, the one place the scope links are kept, so a
    key whose set was not sent is not purged."""
    try:
        if not await decision_lineage_links.ready():
            return False
        held = decision_lineage_links.Held(org, to_store, memory_key, memory_id)
        await held.send(add=links)
    except Exception as e:  # noqa: BLE001 — one decision's links must not stop the others
        log.warning("decision %s/%s: lineage links not sent: %s", to_store, memory_key, e)
        return False
    return True


def _stamp_key(org: str, memory_id: str) -> str:
    return f"{MOVE_STAMP_PREFIX}{org}/{memory_id}"


async def _keep_stamps(
    org: str, memory_ids: Mapping[str, str], *, from_store: str, since: int
) -> list[str]:
    """Store the move's stamp `since` for each decision of `memory_ids` (key -> memory id)
    in the control state before its copy, until its purge is confirmed, its copy removed or
    its key found gone (`_drop_stamps`), for a later call that finishes either with it
    (`_finish_gone`, `_remove_strays`). A narrowing that clears a decision's copies reads it
    once (`copies_of`) for each of its `purge_left` and `remove_moved` calls, and deletes it
    only once every copy is clear (`drop_move_stamp`). Under Postgres the purge deletes the
    source's head before it checks the change requests, so a carry that failed leaves a key
    whose next call finds no head there, and a removal left unconfirmed leaves a copy a
    later widening removes, neither of which draws a stamp of its own. The keys whose stamp
    is stored, in order; one whose stamp is not is not copied."""
    body = _Stamp(since).body(from_store)

    async def decide(_: control_state.Versioned | None) -> control_state.Change[None]:
        return control_state.write(body, None)

    async def keep(memory_key: str) -> bool:
        try:
            key = _stamp_key(org, memory_ids[memory_key])
            await control_state.mutate(control_state.control_state(), key, decide)
        except Exception as e:  # noqa: BLE001 — a key whose stamp is not stored is not purged
            log.warning("decision %s/%s: move stamp not stored: %s", from_store, memory_key, e)
            return False
        return True

    keys = sorted(memory_ids)
    kept = await bounded_gather(MOVES_AT_ONCE, (keep(k) for k in keys))
    return [k for k, ok in zip(keys, kept, strict=True) if ok]


async def _finish_removals(
    org: str,
    ids: Mapping[str, str],
    there: Mapping[str, MemoryRow],
    *,
    leased: Collection[str],
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    until: float,
) -> set[str]:
    """Remove, before a move of `ids` (key -> memory id) stores its own stamp, each copy an
    earlier stopped move left at the target with rows it copied (`_strays`) but no head at
    the key it is written at (`_at`; `there`: the target's heads), as a removal left
    unconfirmed leaves it under either authority: one whose deletes of the copy's history
    still run once its head's ran, or, under Postgres, one left at a change request to carry
    or a content send once the authority's deletes ran. It goes with the stamp that move
    stored, so a request filed on that copy is carried back first (`_remove_held_strays`),
    as `_finish_gone` finishes a purge with it. The caller holds the review leases `leased`
    names. The stamp is deleted once the copy is removed. The keys whose copy is still left,
    or whose stamp was not read, which the move leaves `busy` with nothing copied: its own
    stamp stored over that one would lose the request, and its copy would find the left
    history (`_write_target`)."""
    headless = {k: i for k, i in ids.items() if _at(renamed, k) not in there}
    found = await _strays(org, headless, from_store=from_store, to_store=to_store, renamed=renamed)
    if not (left := {k: headless[k] for k in found.keys()}):
        return set()
    by_id, unread = await _read_stamps(org, left.values(), from_store=from_store)
    held = {k: i for k, i in left.items() if i not in unread}
    stamps = _Stamps.held(from_store, by_id, held)
    strays = await _remove_held_strays(
        org,
        held,
        leased=leased,
        from_store=from_store,
        to_store=to_store,
        renamed=renamed,
        until=until,
        stamps=stamps,
    )
    removed = stamps.stored_of(i for k, i in held.items() if k not in strays.left)
    await _drop_stamps(org, removed, from_store=from_store)
    return {k for k, i in left.items() if i in unread or k in strays.left}


async def _move_stamps(
    org: str,
    ids: Mapping[str, str],
    at: Mapping[str, str],
    there: Mapping[str, MemoryRow],
    *,
    from_store: str,
    to_store: str,
    since: int,
) -> tuple[dict[str, _Stamp], dict[str, int]]:
    """The stamp of each move of `ids` (key -> memory id) that the control state holds once
    this returns, and the stamp of the source's checks of each key whose target holds the
    copy an earlier move of the decision landed (`_landing`; `there`: the target's heads
    at the keys `at` names), whose stamp is stored. Such a key keeps that stamp: every
    change request of the source at or below it was in the target once that copy or a
    later carry landed, so one the target lacks was deleted there since, as a redaction of
    the copy deletes them, and the copy brings only those above it, as a carry does
    (`_carry_key`); and should this move stop, the removal of the copy still carries a
    request filed on it since that move (`_remove_held_strays`). Each other key's stamp is
    `since`, stored over any other (`_keep_stamps`); one not stored is left out, as is one
    whose target holds a head under the source's id and whose stored stamp was not read:
    storing over it could drop the stamp a landed copy needs."""
    # The copy a move of this decision landed holds its head under the source's id.
    standing = {
        k: at[k] for k, i in ids.items() if at[k] in there and str(there[at[k]].memory_id) == i
    }
    prior, unread = await _read_stamps(org, [ids[k] for k in standing], from_store=from_store)
    kept: dict[str, _Stamp] = {}
    if held := {k: to_key for k, to_key in standing.items() if ids[k] in prior}:
        land = await _landing(org, held, from_store=from_store, to_store=to_store)
        kept = {k: prior[ids[k]] for k in land.landed}
    fresh = {k: i for k, i in ids.items() if k not in kept and i not in unread}
    stored = await _keep_stamps(org, fresh, from_store=from_store, since=since)
    stamps = {**dict.fromkeys(stored, _Stamp(since)), **kept}
    return stamps, {k: stamp.of(from_store) for k, stamp in kept.items()}


async def _stamps(org: str, memory_ids: Collection[str], *, from_store: str) -> dict[str, _Stamp]:
    """The stamp `_keep_stamps` stored for each decision of `memory_ids` moved from
    `from_store`, as a later call raised it, by memory id; one with none stored, or unread,
    logged, is left out."""
    return (await _read_stamps(org, memory_ids, from_store=from_store))[0]


async def _read_stamps(
    org: str, memory_ids: Collection[str], *, from_store: str
) -> tuple[dict[str, _Stamp], set[str]]:
    """The stamps `_stamps` answers, and the memory ids whose read failed, logged."""
    state = control_state.control_state()
    unread: set[str] = set()

    async def stamp(memory_id: str) -> _Stamp | None:
        try:
            held = await state.read(_stamp_key(org, memory_id))
        except Exception as e:  # noqa: BLE001 — a stamp not read: a later call carries no request, a move answers busy
            log.warning("decision %s of %s: move stamp not read: %s", memory_id, from_store, e)
            unread.add(memory_id)
            return None
        return None if held is None else _Stamp.read(held.body, from_store)

    ids = sorted(set(memory_ids))
    found = await bounded_gather(MOVES_AT_ONCE, (stamp(i) for i in ids))
    return {i: held for i, held in zip(ids, found, strict=True) if held is not None}, unread


async def _drop_stamps(org: str, stamps: Mapping[str, _Stamp], *, from_store: str) -> None:
    """Delete the stamp of each decision of `stamps` (memory id -> the stamp the control
    state holds as its call last stored or read it) moved from `from_store`, whose purge is
    confirmed, or whose source stands and whose copy is removed or was never written, while
    it is that one: one another move stored since, which may run beside a call that holds
    no review lease, is its own. Logged where one is left, which holds a namespace name and
    numbers under a key naming the org and the memory id until a later move of the
    decision stores its own or the org's deletion."""
    state = control_state.control_state()

    async def drop(memory_id: str) -> None:
        key = _stamp_key(org, memory_id)
        try:
            held = await state.read(key)
            if held is None or held.body != stamps[memory_id].body(from_store):
                return
            if not await state.delete_if(key, held.rev, held.gen):
                log.warning("decision %s: move stamp left: changed since its read", memory_id)
        except Exception as e:  # noqa: BLE001 — a later move of the decision stores its own
            log.warning("decision %s: move stamp left: %s", memory_id, e)

    await bounded_gather(MOVES_AT_ONCE, (drop(i) for i in sorted(stamps)))


class _Apart(NamedTuple):
    """What the derived shadow of a move's source holds of its keys (`_apart`): the version
    of each key's newest row there, and the row there that stays, by its key, with why
    (`decision_purge.purge_keys`' `kept_there`)."""

    held: dict[str, int]
    kept: dict[str, MemoryRow]
    marks: dict[str, str]


async def _apart(org: str, namespace: str, memory_keys: Collection[str]) -> _Apart:
    """The newest row of each of `memory_keys` under its other name
    (`decision_purge.rows_under_other_name`: the derived shadow, where a labelled write of
    an earlier build stored a decision with its identity and id), by its version, and the
    keys whose row there is served with a person or a process behind it, judged as the
    cascade judges the row beside a head (`frozen_by` over the row, its own kept edge and
    the author of its content, the orphaned purge's mark keeping none), each with the mark
    its `deleted` edges take: `RESTORED` for a restore, whatever reason comes first, read
    from the row's own `kept` edge (`restore_recorded`) or from its own `deleted` edge's
    `kept_by`, where a confirm that stopped partway wrote it; else the reason `frozen_by`
    gives, which reads the author only for an edit; else `AUTHOR_UNREAD` for a row whose
    author was not read, which stays. Read before
    any of the purge's deletes: the author is read from the versions under `namespace`
    first. A move's purge takes every other row there, as the cascade's delete of a
    decision takes both names, and the history of a row it keeps loses the decision's
    texts first (`_redacted_there`), so no text of the decision but the words a person
    stands behind stays where no later erasure of it, which works on its key at the
    target, reaches; the lineage worker's residue pass judges a kept row again by its
    mark (`decision_residue`)."""
    keys = {(org, *extractor_key(namespace, k)): k for k in memory_keys}
    found = {
        keys[i]: row for i, row in (await decision_purge.rows_under_other_name(list(keys))).items()
    }
    standing = {k: row for k, row in found.items() if served(row)}
    kept: dict[str, MemoryRow] = {}
    marks: dict[str, str] = {}
    if standing:
        with decision_reads(), own_write_reads():
            edges = await decision_sources.edges_of_decisions(
                org, [extractor_key(namespace, k) for k in standing]
            )
            authors = await content_authors_of(org, namespace, list(standing.values()))
        for k, row in standing.items():
            held = edges.get(extractor_key(namespace, k), [])
            if orphan_marked(held):
                continue
            own = own_edges(str(row.memory_id), held)
            edge = restore_edge(own)
            author = authors.get(k)
            if restore_recorded(row, edge) or any(
                e.state == "deleted" and e.kept_by == RESTORED for e in own
            ):
                mark = RESTORED
            else:
                # The reason the row shows, which needs no author but an edit; else the
                # author not read keeps it.
                mark = frozen_by(row, edge, content_author=author) or (
                    AUTHOR_UNREAD if author is None else ""
                )
            if mark:
                kept[k], marks[k] = row, mark
    return _Apart({k: int(row.version) for k, row in found.items()}, kept, marks)


async def _redacted_there(
    org: str, namespace: str, memory_key: str, row: MemoryRow, *, copy: MemoryRow | None
) -> bool:
    """Whether a move's purge may take the source's name alone under `row`, the row a person
    or a process keeps under the key's other name (`_apart`): the memory versions of that
    row's history that state a text the move takes from the source redacted, none left
    (`decision_purge.redact_kept_history`), the texts read from the source, or from the
    move's `copy` at its target once the source's are gone (`_finish_gone`). So, as under
    the cascade's delete, the decision's texts go with it to the target, where a later
    erasure of it reaches them. A version the redaction refuses as the row's live head,
    which only a head written there since the read can be, ends the wait, logged. A read or
    a redaction that fails leaves the key waiting, logged, and the other keys go on. The
    key's change requests stay (`keep_requests`) for the purge that follows (`_purge`): a
    move's carries each one the target lacks before it deletes them, as for any key, and a
    narrowing's of a decision it copied into other keys (`purge_moved`) carries none and
    deletes them with the decision's rows."""
    key = extractor_key(namespace, memory_key)
    try:
        out = await decision_purge.redact_kept_history(org, key, row, copy=copy, keep_requests=True)
    except Exception as e:  # noqa: BLE001 — one key's redaction must not stop its group's purge
        log.warning(
            "decision %s/%s: redaction under the other name failed: %s", namespace, memory_key, e
        )
        return False
    if out.refused:
        log.warning(
            "decision %s/%s: %d version(s) refused under the other name",
            namespace,
            memory_key,
            out.refused,
        )
        return True
    return not out.left


async def _purge(
    org: str,
    namespace: str,
    memory_keys: Collection[str],
    *,
    until: float,
    moved_to: str | None,
    renamed: Mapping[str, str] = NONE_MOVED,
    held: Mapping[str, int] | None = None,
    leased: Collection[str] = (),
    both_names: bool = False,
    with_ids: Mapping[str, Collection[str]] | None = None,
    stamps: _Stamps | None = None,
    asks_in: str | None = None,
    asks_of: Mapping[str, Collection[str]] | None = None,
    copies: Mapping[str, MemoryRow] | None = None,
) -> tuple[set[str], set[str]]:
    """The decision purge of each of `memory_keys` in `namespace`, a move's source side or a
    copy's removal at its target, called again while some are not yet confirmed (its
    mutations are never awaited), until `until`. `both_names`, a move's source side: the
    rows under each key's other name go too, but those a person or a process stands behind,
    judged first (`_apart`) and passed with the version read there and their marks
    (`decision_purge.purge_keys`' `both_names`), and a key whose kept row's history there
    still states a text of the decision, or whose read or redaction failed
    (`_redacted_there`), is left unconfirmed, nothing of it deleted; a copy is written under
    the target's name alone, so its removal takes that name alone. `copies`: with
    `both_names`, the head of each key's copy at the target, whose records and memory
    versions the texts of a kept row's history are read from once the source's are gone
    (`_finish_gone`). `moved_to`: the store that holds each decision once its rows here are
    gone, at the key `renamed` names for it (its own for none), where a link another
    decision holds to it names it again (None for none: the link is dropped). `held`: the
    head version of each key the caller read under the review leases it holds (`leased`,
    memory ids), at which the purge finds its head or deletes nothing of it
    (`decision_purge.purge_keys`). `with_ids`: memory ids found at each key beyond its
    versions' and head's, taken with it (`decision_purge.purge_keys`). `stamps`: the move's
    stamps, of each key with one, counted for `namespace`'s checks. `asks_in`: the store
    that must hold a key's change requests before its deletes run, at the key `renamed`
    names (`moved_to` for None): for a purge that drops the key's links, the one the
    decision whose copy it removes stays in. `asks_of`: the memory ids whose requests count
    for each key it names in place of those the key holds: every id of the decision whose
    copies a caller clears (`CopiesOf`). A key whose change requests written since its stamp
    that store lacks, such as an ask filed after the copy or on it, is purged only once they
    are carried there (`_carry_asks`), which raises its stamp for `namespace`; for a key
    with none, as a later call's that finds no stamp stored (`_stamps`), every request
    counts and none is carried, and such a key is left unconfirmed. The keys confirmed, and
    those whose head moved before any of their deletes ran: a write since the read."""
    asks_in = asks_in or moved_to
    left = sorted(memory_keys)
    apart = _Apart({}, {}, {})
    if both_names and left:
        apart = await _apart(org, namespace, left)
        there = copies or {}
        # A key whose kept row there still states a text the move takes, or whose read or
        # redaction failed, waits for a later call, its source whole.
        waiting = {
            k
            for k, row in apart.kept.items()
            if not await _redacted_there(org, namespace, k, row, copy=there.get(k))
        }
        left = [k for k in left if k not in waiting]
    confirmed: set[str] = set()
    stale: set[str] = set()
    # A call returned, so its deletes may have run: a head found moved after it is no
    # write the caller missed, and its key is not named stale.
    deleting = False
    delay = 0.5
    while left:
        try:
            done = await decision_purge.purge_keys(
                org,
                [extractor_key(namespace, k) for k in left],
                identity=purge_store.EXTRACTOR,
                lineage=True,
                cause=MOVED_CAUSE,
                pass_id=_PASS,
                vectors="now",
                held_at=held,
                leased=leased,
                moved_to=moved_to,
                renamed=renamed,
                asks_in=asks_in,
                asks_since=(
                    decision_purge.NO_STAMPS if stamps is None else stamps.by_key(namespace)
                ),
                asks_of=asks_of,
                with_ids=with_ids,
                both_names=both_names,
                held_there=apart.held,
                kept_there=apart.marks,
            )
        except decision_purge.HeadsMoved as e:
            if not deleting:
                stale.update(e.keys)
            left = [k for k in left if k not in e.keys]
            continue
        except decision_purge.AsksLeft as e:
            if asks_in is None:
                raise  # only a purge that names a store to hold them checks the requests
            # Under Postgres the authority's deletes ran before the check; under ClickHouse
            # alone none ran.
            deleting = deleting or pg.enabled()
            carried = (
                set()
                if stamps is None
                else await _carry_asks(
                    org,
                    e.ids,
                    from_store=namespace,
                    to_store=asks_in,
                    renamed=renamed,
                    stamps=stamps,
                )
            )
            left = [k for k in left if k not in e.ids or k in carried]
            if time.monotonic() > until:
                break
            continue
        deleting = True
        confirmed |= {k[4] for k in done}
        left = [k for k in left if k not in confirmed]
        if not left or time.monotonic() + delay > until:
            break
        await asyncio.sleep(delay)
        delay = min(delay * 2, 4.0)
    return confirmed, stale


async def _audit_moved(
    org: str, to_store: str, from_store: str, moved: Mapping[str, MemoryRow]
) -> None:
    """The hash-only audit row of each confirmed move (the key it was moved to -> the
    decision's head as the move read it). A move copies the decision's label columns, so
    each row carries the label of that head as stored in `to_store`
    (`decision_current.audit_version`): a narrowing moves a collection's decision into the
    mirror with its label, and a widening moves it back, where a finished move's retry
    (`_finish_gone`) writes nothing a note reaches."""
    for memory_key, head in sorted(moved.items()):
        await decision_current.audit_version(
            org,
            to_store,
            {
                "memory_key": memory_key,
                "action": "moved",
                "from_namespace": from_store,
                "memory_id": str(head.memory_id),
            },
            row={**label_scope.carried(head), "namespace": to_store},
        )


def _at(renamed: Mapping[str, str], memory_key: str) -> str:
    """The key a move writes the decision `memory_key` at in its target: its own, unless
    `renamed` names another (a narrowing's move under the part's list origin)."""
    return renamed.get(memory_key, memory_key)


@contextlib.asynccontextmanager
async def _leased(
    org: str, memory_ids: Mapping[str, str], *, until: float
) -> AsyncIterator[dict[str, str]]:
    """The review leases of the decisions `memory_ids` (key -> memory id) held for the
    block, taken one at a time in memory id order. The keys whose lease was not taken,
    each with why: `busy`, another holds it past `LEASE_WAIT_S`, or `later`, not tried
    by `until`."""
    async with contextlib.AsyncExitStack() as stack:
        missed: dict[str, str] = {}
        for memory_key, memory_id in sorted(memory_ids.items(), key=lambda kv: kv[1]):
            if time.monotonic() >= until:
                missed[memory_key] = "later"
                continue
            try:
                await stack.enter_async_context(review_lease(org, memory_id, wait_s=LEASE_WAIT_S))
            except OverloadedError:
                missed[memory_key] = "busy"
        yield missed


async def _move_held(
    org: str,
    heads: Mapping[str, MemoryRow],
    *,
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    set_keys: Mapping[str, Any],
    docs: _Docs | None,
    until: float,
    before_copy: BeforeCopy | None = None,
) -> tuple[dict[str, str], list[str], _Stamps | None]:
    """Steps one to five of the moves of `heads` (key -> its source head), under their
    review leases, which the caller holds: each read again there, and with `docs`, the
    source's documents, judged again as a widening judges it (`_judge`, `_carried`), then
    `before_copy`, whose answer other than '' stops every move there with nothing copied,
    the move's stamp drawn (`decision_purge.request_stamp`), a copy an earlier stopped move
    left at the target with no head removed with that move's stamp (`_finish_removals`), the
    move's stamp stored, or, over the copy an earlier move of the decision landed, that
    move's stamp kept (`_move_stamps`), a move whose stamp is not stored `busy` with nothing
    copied, its target written at the key it moves to with the change requests at or below
    the stamp drawn, over a landed copy those above the kept stamp alone, which is then
    raised to it (`_at`, `_write_target`), its link set sent, then the source purged at the
    version copied, with the change requests written since the stamp that the target lacks
    carried there first (`_purge`), which names it in the target in each link another
    decision holds to it, and the stamp deleted unless the key is left `purging` or its copy
    is the caller's to remove. Key -> '' for a move done, else why it stopped; the keys
    whose copy began and whose source's deletes never ran, whose copy the caller removes;
    and the stamps, raised by any carry (None for none drawn)."""
    leased = {str(h.memory_id) for h in heads.values()}
    now = await extractor_heads(org, from_store, heads)
    out = {
        k: "busy"
        for k, h in heads.items()
        if k not in now or str(now[k].memory_id) != str(h.memory_id)
    }
    todo = {k: now[k] for k in heads if k not in out}
    if docs is not None:
        # Placement, a person's delete, a review withdrawn or the last item gone since the
        # widening's read keeps it in the source: it moves only while the rule a widening
        # judges by holds. While the switch still sends the copies, one with none left
        # waits for them (`later`).
        judged, waiting = await _carried(org, docs, await _judge(org, docs, todo), sent_to=to_store)
        out |= {
            k: "later" if k in waiting else "stays"
            for k in todo
            if k not in judged or not judged[k].frozen
        }
        todo = {k: row for k, row in todo.items() if k not in out}
    if todo and before_copy is not None and (why := await before_copy()):
        return out | dict.fromkeys(todo, why), [], None
    # Drawn before any copy, once no change request of the source at or below it can still
    # land: each of those was there for the copy, and none above it is in the copy
    # (`_purge`).
    since = await decision_purge.request_stamp(org, from_store) if todo else None
    if since is None:
        return out | dict.fromkeys(todo, "busy"), [], None
    ids = {k: str(row.memory_id) for k, row in todo.items()}
    at = {k: _at(renamed, k) for k in todo}
    there = await extractor_heads(org, to_store, at.values())
    stays = await _finish_removals(
        org,
        ids,
        there,
        leased=leased,
        from_store=from_store,
        to_store=to_store,
        renamed=renamed,
        until=until,
    )
    held, over = await _move_stamps(
        org,
        {k: i for k, i in ids.items() if k not in stays},
        at,
        there,
        from_store=from_store,
        to_store=to_store,
        since=since,
    )
    out |= {k: "busy" for k in todo if k not in held}
    todo = {k: row for k, row in todo.items() if k in held}
    stamps = _Stamps.held(from_store, {ids[k]: held[k] for k in todo}, ids)
    got = await bounded_gather(
        MOVES_AT_ONCE,
        (
            _write_target(
                org,
                row,
                there.get(at[k]),
                from_store=from_store,
                to_store=to_store,
                to_key=at[k],
                set_keys=set_keys,
                stamp=since,
                landed=over.get(k),
            )
            for k, row in todo.items()
        ),
    )
    copies = dict(zip(todo, got, strict=True))
    out |= {k: c.left for k, c in copies.items() if c.left}
    undo = [k for k, c in copies.items() if c.left and c.wrote]
    copied = sorted(k for k, c in copies.items() if not c.left)
    # Over a landed copy, the source's requests at or below this stamp are in the target
    # now, or were deleted there since: the source's checks count from it, as once a carry
    # landed (`_raise_stamps`).
    await _raise_stamps(
        org, stamps, {ids[k]: since for k in copied if k in over}, namespace=from_store
    )
    sent = await bounded_gather(
        MOVES_AT_ONCE,
        (_link(org, to_store, at[k], memory_id=ids[k], links=copies[k].links) for k in copied),
    )
    linked = [k for k, ok in zip(copied, sent, strict=True) if ok]
    out |= {k: "busy" for k in copied if k not in linked}
    undo += [k for k in copied if k not in linked]
    versions = {k: copies[k].version for k in linked}
    confirmed, stale = await _purge(
        org,
        from_store,
        linked,
        until=until,
        moved_to=to_store,
        renamed=renamed,
        both_names=True,
        held=versions,
        leased=leased,
        stamps=stamps,
    )
    out |= {k: "" if k in confirmed else "busy" if k in stale else "purging" for k in linked}
    undo += sorted(stale)
    # A key left `purging` keeps its stamp for `_finish_gone`, and one whose copy the
    # caller removes for that removal, or the one a later widening makes. One whose move
    # ran over a landed copy keeps the stamp it kept until its purge is confirmed: a move
    # that stopped before writing leaves that copy serving, and the key's next move or
    # removal counts from that stamp.
    ended = [
        k for k in todo if k not in undo and (out[k] == "" if k in over else out[k] != "purging")
    ]
    await _drop_stamps(org, stamps.stored_of(ids[k] for k in ended), from_store=from_store)
    await _audit_moved(
        org,
        to_store,
        from_store,
        {at[k]: todo[k] for k in sorted(confirmed)},
    )
    return out, undo, stamps


@dataclass(frozen=True, slots=True)
class _Landing:
    """What the target holds of a move's copies, by the source's key (`_landing`): the
    memory ids of the source's edges under which it holds a live or kept edge at the key
    the move writes at (`edged`), its heads at those keys, by that key (`heads`), the
    copies that landed, each with its head there (`landed`), those stopped before their
    records (`cut`), the keys whose head there is under another id (`taken`), and, for
    those and the copies no record decided, the target's edges under those ids (`edges`)."""

    edged: dict[str, set[str]]
    heads: dict[str, MemoryRow]
    landed: dict[str, MemoryRow]
    cut: set[str]
    taken: set[str]
    edges: dict[str, list[LineageEdge]]


async def _landing(org: str, at: Mapping[str, str], *, from_store: str, to_store: str) -> _Landing:
    """What the target holds of the copies of moves of the keys `at` (the source's key ->
    the key a move writes it at, `_at`). A copy landed where the target holds a live or
    kept edge at that key under a memory id the source's edges of the key name, its head
    under one of those ids, and records, which a move writes last, unless the source's key
    holds no record in any version and none of the copy's edges, in any state, names one
    (`record_ids`), as for a decision with none, whose move copies none. A copy writes its
    head before its edges, and both before its records, so a head and edges with no record
    while the source's key holds records or one of the copy's edges names one are what a
    move stopped before its records left, or a removal of a copy whose deletes ran; but a
    redaction of the copy there deletes the records of the versions it scrubs, so one whose
    every record the earlier copy could have written and the target's versions pair with
    went with a version the target holds scrubbed, or whose source holds none while each
    version a copy's record could pair with is scrubbed, landed (`_records_redacted`)."""
    with decision_reads(), own_write_reads():
        edged = await store.copied_keys(org, at, from_namespace=from_store, to_namespace=to_store)
    heads = await extractor_heads(org, to_store, [at[k] for k in edged])
    copied = {
        k: heads[at[k]]
        for k, ids in edged.items()
        if at[k] in heads and str(heads[at[k]].memory_id) in ids
    }
    recorded: dict[str, set[str]] = {}
    sourced: dict[str, set[str]] = {}
    unrecorded: set[str] = set()
    if copied:
        with decision_reads(), own_write_reads():
            recorded = await purge_store.record_ids(org, to_store, [at[k] for k in copied])
            if unrecorded := {k for k in copied if at[k] not in recorded}:
                sourced = await purge_store.record_ids(org, from_store, sorted(unrecorded))
    taken = {k for k in edged if at[k] in heads and k not in copied}
    there: dict[MemoryKey, list[LineageEdge]] = {}
    if edges_of := taken | (unrecorded - sourced.keys()):
        with decision_reads(), own_write_reads():
            there = await decision_sources.edges_of_decisions(
                org, [extractor_key(to_store, at[k]) for k in sorted(edges_of)]
            )
    edges = {
        k: [e for e in there.get(extractor_key(to_store, at[k]), []) if str(e.memory_id) in ids]
        for k, ids in edged.items()
        if k in edges_of
    }
    # Records the source still holds, or an edge a placement pinned to a record, which the
    # move copies before the records, show a copy stopped before its records, unless a
    # redaction there took every one of them with its version.
    cut = {k for k in unrecorded if k in sourced or any(e.record_ids for e in edges[k])}
    cut -= await _records_redacted(
        org,
        {k: at[k] for k in cut},
        {k: {*edged[k], str(copied[k].memory_id)} for k in cut},
        sourced,
        from_store=from_store,
        to_store=to_store,
    )
    landed = {k: head for k, head in copied.items() if k not in cut}
    return _Landing(edged, heads, landed, cut, taken, edges)


async def _records_redacted(
    org: str,
    at: Mapping[str, str],
    ids: Mapping[str, Collection[str]],
    sourced: Collection[str],
    *,
    from_store: str,
    to_store: str,
) -> set[str]:
    """The keys of `at` (the source's key -> the key its copy is at in the target) whose
    copy, holding no record, a redaction there took the records of, one that had landed
    whole, told by the target's versions read under the memory ids `ids` names for the key
    and the source's (`key_versions`, with the journal's under the Postgres authority, so a
    version not in ClickHouse yet still bounds the records the earlier copy could have
    written): for a key of `sourced`, whose source holds records, it holds one the earlier
    copy could have written that the target's versions pair with, and each of those belongs
    to a version the target holds scrubbed (`_records_gone`); for one whose source holds
    none, as a purge of the source that deleted its records but was not confirmed leaves it,
    each version a copy's record could pair with is scrubbed (`_texts_taken`)."""

    async def took(memory_key: str) -> bool:
        with decision_reads(), own_write_reads():
            held = await key_versions(
                (org, *extractor_key(to_store, at[memory_key])), sorted(ids[memory_key])
            )
            if not any(v.redacted for v in held):
                return False
            of_source = await key_versions(
                (org, *extractor_key(from_store, memory_key)), sorted(ids[memory_key])
            )
            source = {v.version for v in of_source}
            if memory_key not in sourced:
                return _texts_taken(held, source)
            stamps = await kind_records(
                (org, *extractor_key(from_store, memory_key)), [SCHEMA_NAME]
            )
        written = _records_gone(held, stamps, source)
        return bool(written) and all(written.values())

    keys = sorted(at)
    took_all = await bounded_gather(MOVES_AT_ONCE, (took(k) for k in keys))
    return {k for k, ok in zip(keys, took_all, strict=True) if ok}


async def _finish_gone(
    org: str,
    memory_keys: Collection[str],
    *,
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    until: float,
) -> dict[str, str]:
    """The moves of `memory_keys`, keys with no row left at the source: one whose copy
    landed at the target (`_landing`) had its purge sent and not confirmed, and only that
    purge is finished, with the stamp the move stored (`_stamps`): a change request written
    since it that the target lacks, such as one a carry that failed left, is carried then
    (`_purge`), and a key with no stamp stored carries none and stays `purging` while the
    target lacks a request its source holds; the stamp is deleted once the purge is
    confirmed. Any other is `gone`, a head there under another id included, which is no copy
    of the move's and keeps its key: the decision's edges there alone are written `deleted`
    (`_edges_deleted`), as a removal finds them where another write took the key, and the
    key is `purging` until they are. A copy writes its head before its edges, and both
    before its records, so edges with no head at the target, or a head and edges with no
    record while the source's key still holds records or one of the copy's edges names one,
    are what a move stopped before its records or a removal of a copy left unconfirmed,
    whose source is gone since, unless a redaction there took the records the copy wrote,
    which leaves a copy that landed (`_records_redacted`): that copy is removed, at the
    head's version where it has one, and the key is `purging` until the removal is
    confirmed. The removal checks and carries no change request: no store holds the decision
    any more, so a request filed on that copy goes with that last copy, as the decision
    purge takes the source's requests with its rows. A key `gone` after either ends there,
    and its move's stamp is deleted with it. An edge names records only once a placement
    pins it, so a decision no other document was placed onto, such as one only the document
    it was mined from states, has edges that name none: its copy stopped before its records,
    whose source's records a purge took with its rows, reads as one of a decision with none
    and is kept, its move finished, by choice, since a copy is deleted only where the stores
    show what it lacks. The finished purge takes the rows under the source's derived shadow
    too, judged again (`_apart`) with no review lease held: every reason to keep a row there
    writes a version, so the version check inside the fence there
    (`decision_purge.purge_keys`' `held_there`) is what guards the read. The texts a row it
    keeps there loses from its history are read from the landed copy (`_purge`'s `copies`),
    since the source's records and versions are gone: a row a person pinned, edited or
    restored after the first call judged it one to take."""
    if not memory_keys:
        return {}
    at = {k: _at(renamed, k) for k in memory_keys}
    land = await _landing(org, at, from_store=from_store, to_store=to_store)
    edged, heads, cut, landed = land.edged, land.heads, land.cut, land.landed
    out = dict.fromkeys(memory_keys, "gone")
    if land.taken:
        edges = {k: [e for e in land.edges[k] if e.state in SUPPORTING_STATES] for k in land.taken}
        out |= dict.fromkeys(
            await _edges_deleted({k: es for k, es in edges.items() if es}), "purging"
        )
    if strays := {at[k]: k for k in edged if at[k] not in heads or k in cut}:
        removed, _ = await _purge(
            org,
            to_store,
            sorted(strays),
            until=until,
            moved_to=None,
            held={t: int(heads[t].version) for t in strays if t in heads},
        )
        out |= dict.fromkeys((k for t, k in strays.items() if t not in removed), "purging")
    # A key `gone` once its cut copy is removed, or a head under another id took it, ends
    # here, and so does the stamp its move stored. The drop compares the stamp with the one
    # read here: this call holds no review lease, and a move of the decision that started
    # since stored its own, which it must not take.
    if ended := {i for k in edged.keys() - landed.keys() if out[k] == "gone" for i in edged[k]}:
        await _drop_stamps(
            org, await _stamps(org, ended, from_store=from_store), from_store=from_store
        )
    if landed:
        ids = {k: str(head.memory_id) for k, head in landed.items()}
        by_id = await _stamps(org, ids.values(), from_store=from_store)
        stamps = _Stamps.held(from_store, by_id, ids)
        confirmed, _ = await _purge(
            org,
            from_store,
            sorted(landed),
            until=until,
            moved_to=to_store,
            renamed=renamed,
            both_names=True,
            copies=landed,
            stamps=stamps,
        )
        out |= {k: "" if k in confirmed else "purging" for k in landed}
        await _drop_stamps(org, stamps.stored_of(ids[k] for k in confirmed), from_store=from_store)
        await _audit_moved(
            org,
            to_store,
            from_store,
            {at[k]: landed[k] for k in sorted(confirmed)},
        )
    return out


async def _move_keys(
    org: str,
    memory_keys: Collection[str],
    *,
    from_store: str,
    to_store: str,
    renamed: Mapping[str, str],
    set_keys: Mapping[str, Any],
    until: float,
    docs: _Docs | None = None,
    before_copy: BeforeCopy | None = None,
) -> dict[str, str]:
    """`move` for each of `memory_keys`, each to the key `renamed` names for it (its own
    for none), their leases held together, with one purge of the source for them all,
    each judged again under its lease with `docs`, the source's documents, and
    `before_copy` run there first (`_move_held`); a copy that began and whose source's
    deletes never ran is then removed under the same leases (`_remove_held_strays`), the
    key keeping why its move stopped, but for a key left `purging` because its kept row's
    history under the source's derived shadow still states a text of the decision, or its
    read or redaction failed (`_purge`), which keeps its copy beside its whole source for a
    later call. Key -> '' for a move done, else why it stopped."""
    heads = await extractor_heads(org, from_store, memory_keys)
    out = await _finish_gone(
        org,
        [k for k in memory_keys if k not in heads],
        from_store=from_store,
        to_store=to_store,
        renamed=renamed,
        until=until,
    )
    if not heads:
        return out
    ids = {k: str(h.memory_id) for k, h in heads.items()}
    try:
        async with _leased(org, ids, until=until) as missed:
            out |= missed
            moved, undo, stamps = await _move_held(
                org,
                {k: heads[k] for k in sorted(heads) if k not in missed},
                from_store=from_store,
                to_store=to_store,
                renamed=renamed,
                set_keys=set_keys,
                docs=docs,
                until=until,
                before_copy=before_copy,
            )
            out |= moved
            if undo:
                strays = await _remove_held_strays(
                    org,
                    {k: ids[k] for k in undo},
                    leased=[i for k, i in ids.items() if k not in missed],
                    from_store=from_store,
                    to_store=to_store,
                    renamed=renamed,
                    until=until,
                    stamps=stamps,
                )
                if stamps is not None:
                    removed = stamps.stored_of(ids[k] for k in undo if k not in strays.left)
                    await _drop_stamps(org, removed, from_store=from_store)
    except Exception as e:  # noqa: BLE001 — a lease lost or a purge that raised: the next widening finishes or removes the copies
        log.warning("decisions of %s not moved: %s", from_store, e)
        out |= {k: "failed" for k in heads if k not in out}
    return out


async def move(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    to_key: str,
    set_keys: Mapping[str, Any],
    before_copy: BeforeCopy | None = None,
) -> Moved:
    """Move the extractor's decision `memory_key` from `from_store` to `to_store`, two
    stores of one collection, at `to_key`, with its memory id, every memory version and
    every record, the record keys of `set_keys` set: a narrowing's move of a decision
    whole, under the key its part's list origin derives, so the mirror holds no key of the
    whole collection. The target is written whole first, then the source purged, under
    the decision's review lease, and each link another decision holds to it names it at
    `to_key` (`_purge`); a repeat writes the target again, landing on what it holds, and
    one whose source row is gone only finishes the source's purge. `before_copy` runs
    first under that lease, with the decision read again there, so what it takes off the
    decision cannot come back before the copy: '' goes on, anything else is why the move
    stopped there."""
    until = time.monotonic() + PURGE_WAIT_S
    done = await _move_keys(
        org,
        [memory_key],
        from_store=from_store,
        to_store=to_store,
        renamed={memory_key: to_key},
        set_keys=set_keys,
        until=until,
        before_copy=before_copy,
    )
    return Moved(memory_key, done[memory_key])


async def remove_moved(org: str, copies: CopiesOf, *, to_store: str, to_key: str) -> str:
    """Remove from `to_store` what a move of the decision `copies` names to `to_key` copied
    there and left, the source still holding the decision under the same memory id: a
    move that stopped before the source's purge, its copy's removal not confirmed
    (`_move_keys`). Under the decision's review lease, taken here, as a widening removes
    such a copy (`_remove_strays`); a link another decision holds to the copy names the
    decision at the source again. A change request filed on the copy under any of the
    decision's ids is carried to the source with the move's stamp as the caller read it
    (`copies_of`), which a carry raises in place; the caller deletes it once every copy of
    the decision is clear (`drop_move_stamp`), so a copy it clears after a `busy` one
    carries with it too. '' once nothing of the copy is left, waiting up to
    `PURGE_WAIT_S`; `busy` for a lease another holds or a removal not confirmed; `refused`
    for a copy a write made at `to_key` since keeps (`_copied_head`). Where that write finds
    only the copy's edges, those are written `deleted` (`_edges_deleted`)."""
    out = await _remove_strays(
        org,
        [copies.key],
        from_store=copies.store,
        to_store=to_store,
        until=time.monotonic() + PURGE_WAIT_S,
        renamed={copies.key: to_key},
        copies=copies,
    )
    if copies.key in out.kept:
        return "refused"
    return "busy" if copies.key in out.left else ""


async def purge_left(
    org: str,
    namespace: str,
    memory_key: str,
    memory_ids: Collection[str],
    *,
    copy: CopiesOf | None = None,
) -> str:
    """The decision purge of `memory_key` in `namespace`, a key that holds what other
    decisions left there with no row of theirs: their history, records or edges, as a
    removal not confirmed leaves them, or a memory retention window, which deletes a key's
    rows and versions and none of its records or edges. `memory_ids`: every memory id the
    key's versions and live or kept edges carry, whose review leases the purge holds, so a
    removal of theirs that runs, or a move whose versions landed there, keeps the key
    (`busy`). A decision's records name no memory id, but a move writes them last, after
    versions whose ids these leases cover (`_write_target`). The purge takes those ids' rows
    by id too (`with_ids`), all but those a row of the namespace at another key holds that
    no head at this key holds (`decision_purge._own_ids`), and drops each link another
    decision holds to the key. It runs only while the key still holds no head, or, with
    `copy` (a decision whose move began at its store, `copies_of`), the head that move
    copied (`_copied_head`), at the version read: a head a write made since keeps the key,
    `refused` under one of `memory_ids` (that decision, or a write over the copy, stands
    there), else `busy`, for the caller to read the key again. With `copy`, a change request
    filed since the stamp that move stored under any of the decision's ids (its `ids`,
    whether or not this key holds them), as on that copy, is carried to the source at its
    key before the key's deletes run, as a removal of a move's copy carries one (`_purge`),
    and the carry raises the stamp in place; with no stamp none is carried, and a key
    holding one the source lacks stays `busy`. Where the decision's key at the source holds
    a redacted version, or that read fails, none is carried back and the key goes with every
    request on it, as a removal's copy does: the carry raises the stamp's raise for this
    store above every version, so the checks of the decision's other keys here count none
    either (`_redacted`); a failed read's raise is stored too, so a key left `busy` for a
    later run carries none either. The requests of the other decisions' ids go with the key.
    The caller deletes the stamp once every copy of the decision is clear
    (`drop_move_stamp`). '' once the purge is confirmed and no decision holds a link to the
    key any more; `busy` while one does, its holder's set not sent, or while the holders
    cannot be read (the key, which the caller would move a decision to, is named by no link
    that would then name that decision), or while the purge is not confirmed, waiting up to
    `PURGE_WAIT_S`."""
    until = time.monotonic() + PURGE_WAIT_S
    async with _leased(org, {i: i for i in memory_ids}, until=until) as missed:
        if missed:
            return "busy"
        held: dict[str, int] = {}
        head = (await extractor_heads(org, namespace, [memory_key])).get(memory_key)
        if head is not None:
            if copy is None or not await _copied_head(
                org, head, copy.store, copy.key, copy.memory_id
            ):
                return "refused" if str(head.memory_id) in memory_ids else "busy"
            held[memory_key] = int(head.version)
        renamed = NONE_MOVED if copy is None else {memory_key: copy.key}
        confirmed, _ = await _purge(
            org,
            namespace,
            [memory_key],
            until=until,
            moved_to=None,
            renamed=renamed,
            held=held,
            leased=sorted(memory_ids),
            with_ids={memory_key: memory_ids},
            stamps=None if copy is None else copy.stamps.at(renamed),
            asks_in=None if copy is None else copy.store,
            asks_of=None if copy is None else {memory_key: copy.ids},
        )
        if memory_key not in confirmed:
            return "busy"
    return "busy" if await decision_lineage_links.key_named(org, namespace, memory_key) else ""


async def copies_of(
    org: str, memory_key: str, memory_id: str, memory_ids: Collection[str], *, from_store: str
) -> CopiesOf:
    """The decision `memory_id` at `memory_key` in `from_store`, whose moves from there left
    copies, with every memory id its key holds (`memory_ids`, `purge_store.incarnations`)
    and the stamp a move stored before its copy (`_keep_stamps`), none where none is stored
    or it is unread, logged: for a caller that clears those copies with `purge_left` and
    `remove_moved`, passing it to each, whose carries out of the copies' store raise the
    stamp's raise for that store in place, which the checks there count from, and deletes
    the stamp once every copy is clear (`drop_move_stamp`)."""
    by_id = await _stamps(org, [memory_id], from_store=from_store)
    return CopiesOf(
        from_store,
        memory_key,
        memory_id,
        frozenset({*memory_ids, memory_id}),
        _Stamps.held(from_store, by_id, {memory_key: memory_id}),
    )


async def drop_move_stamp(org: str, copies: CopiesOf) -> None:
    """Delete the stamp `copies_of` read, as the control state holds it once the carries
    raised it, once every copy of the decision is clear, while it is still that one
    (`_drop_stamps`)."""
    stamps = copies.stamps
    await _drop_stamps(org, stamps.stored_of(stamps.of.values()), from_store=stamps.moved_from)


async def purge_moved(org: str, namespace: str, heads: Mapping[str, MemoryRow]) -> set[str]:
    """The decision purge of each decision of `heads` (key -> its head, read under its
    review lease, which the caller holds) in `namespace`, whose versions a narrowing
    copied into decisions of the mirror under other keys: its deletes run only while its
    head stands at the version read, its rows under the derived shadow's name go too as a
    move's source side's do (`_purge`'s `both_names`), and a link another decision holds to
    it is dropped. Called again while one is not confirmed, up to PURGE_WAIT_S. The keys
    confirmed, of which none whose head moved since the read is."""
    confirmed, _ = await _purge(
        org,
        namespace,
        sorted(heads),
        until=time.monotonic() + PURGE_WAIT_S,
        moved_to=None,
        held={k: int(h.version) for k, h in heads.items()},
        leased=[str(h.memory_id) for h in heads.values()],
        both_names=True,
    )
    return confirmed


async def widen(
    org: str,
    *,
    mirror: str,
    collection: str,
    source_name: str,
    source_id: str,
    in_transit: bool,
) -> Widened:
    """The source `source_name` (id `source_id`) of `collection`, whose per-item copies
    lived in its `mirror`, is now read by the whole collection: its unreviewed decisions
    there retire, those a person stood behind move into the collection while one of
    their documents has a copy (`_move_keys`, `MOVES_A_PURGE` at a time, each judged again
    under its lease), a move an earlier call left with no row at the mirror is purged
    there, and a copy an earlier move left of a decision that stays in the mirror is
    removed, as the sync worker; a decision whose copy is not yet removed is left
    `purging` and does not retire. `in_transit`: the switch still sends the source's
    copies to the collection, so a decision a person stood behind with a copy in
    neither store is left `later`, not left out as one whose items left. A repeat
    finishes what an earlier call left; what is not started within `SWITCH_BUDGET_S` is
    left `later`. Nothing before every live server reads a scoped decision key
    (`decision_gates.scope_ready`), when no decision is mined into a mirror."""
    out = Widened()
    if not await decision_gates.scope_ready():
        return out
    until = time.monotonic() + SWITCH_BUDGET_S
    docs = _docs(mirror, source_name, source_id, in_transit=in_transit)
    with acting_as(SYNC_WORKER_ACTOR):
        keys = await _source_keys(org, docs)
        judged, waiting = await _carried(
            org, docs, await _judge(org, docs, keys), sent_to=collection
        )
        unjudged = [k for k in keys if k not in judged and k not in waiting]
        present = await extractor_heads(org, mirror, unjudged)
        removing = (
            await _remove_strays(
                org,
                [k for k in keys if (k in judged and not judged[k].frozen) or k in present],
                from_store=mirror,
                to_store=collection,
                until=until,
            )
        ).left
        # A decision whose copy is left in the collection does not retire yet: the retire
        # drops the edges by which the next widening finds it, and so the copy.
        retiring = {k: j for k, j in judged.items() if k not in removing}
        out.retired, others = await _retire_judged(org, docs, retiring, until=until)
        out.left = dict.fromkeys(sorted(removing), "purging")
        out.left |= dict.fromkeys(sorted(waiting), "later")
        out.left |= {k: why for k, why in others.items() if why != "kept"}
        gone = [k for k in unjudged if k not in present]
        residue: set[str] = set()
        if gone:
            with decision_reads(), own_write_reads():
                residue = set(
                    await store.copied_keys(
                        org, {k: k for k in gone}, from_namespace=mirror, to_namespace=collection
                    )
                )
        keep = sorted({k for k, why in others.items() if why == "kept"} | residue)
        if not keep:
            return out
        from server.memory.app.kind_records import ensure_kind_schema

        await ensure_kind_schema(org, collection, KINDS[SCHEMA_NAME])
        for start in range(0, len(keep), MOVES_A_PURGE):
            chunk = keep[start : start + MOVES_A_PURGE]
            if time.monotonic() >= until:
                out.left |= dict.fromkeys(chunk, "later")
                continue
            done = await _move_keys(
                org,
                chunk,
                from_store=mirror,
                to_store=collection,
                renamed=NONE_MOVED,
                set_keys=WIDENED,
                until=until,
                docs=docs,
            )
            out.moved += [k for k in chunk if not done[k]]
            out.left |= {k: why for k, why in done.items() if why not in ("", "stays", "gone")}
    return out


__all__ = [
    "LEASE_WAIT_S",
    "MOVES_AT_ONCE",
    "MOVES_A_PURGE",
    "MOVE_TABLES",
    "PURGE_WAIT_S",
    "SWITCH_BUDGET_S",
    "WIDENED",
    "BeforeCopy",
    "CopiesOf",
    "Found",
    "MoveClass",
    "MoveCounts",
    "Moved",
    "Widened",
    "copies_of",
    "drop_move_stamp",
    "dry_run",
    "extractor_heads",
    "mine_again",
    "move",
    "narrowing_of",
    "narrowing_preview",
    "purge_left",
    "purge_moved",
    "remove_moved",
    "require_delivered",
    "retire_shared",
    "retire_unreviewed",
    "source_items",
    "widen",
]
