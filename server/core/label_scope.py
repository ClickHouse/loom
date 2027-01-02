"""Which tables carry the label columns, and the columns themselves (docs/architecture/labels.md).

A row written from reads of other namespaces is stored in its target's derived shadow
(`naming.shadow_of`) with the label entries it needs a reader to hold. A head table carries
the four head columns; a dependent table, whose rows a read takes without their head (chunks,
embeddings), carries the label set id and the removals. Every content table the erasure census
knows is one of the two, a content shard's head table (`CONTENT_HEAD_TABLES`), or is listed in
`UNLABELLED_TABLES` with the reason it needs neither (`tests/unit/test_label_table_census.py`).

`memory.set`, `memory.pin`, `knowledge.upsert` and the working-memory writes
(`working_memory.set`, `working_memory.append`, `working_memory.replace`) compute their own
label and store a labelled write in its target's shadow with the label columns
(`server/memory/app/labels.py`); a copy (a copy rule's, `memory.copy_to`,
`memory.cross_promote`) computes its own from the row it copies; every other version write
carries the columns from the row it replaces, so a row keeps its label through rewrites.

A read of a labelled or dependent table takes its whole namespace condition from here
(`where`, `namespaces_sql`, `admits`): the namespaces the request reads, and the rows whose
removals lapsed for a reader that does not hold them left out, and each target's shadow rows
whose label set the request may read let in. The request's `LabelScope` comes from the
loader the platform installs at boot (`namespace_labels.request_scope`); without one, as in
the CLI and unit tests, a scope is the plain namespace filter. A reply names a served shadow
row's target, never the shadow (`present`, `present_answer`).

A label can also carry per-item entries, an interned item set (`ItemRef`, `item_set_id`):
the loader admits such a set only when every item's current list admits the request
(`install_item_check`), and a read's `per_item` mode, never wider than its block's
`per_item_ceiling` or the rows its request serves (`per_item_scope.rows_served`), says
whether it lets those rows in. A set an item's collection limit refuses the request, and
every list admits, is read on the reader's own rows alone (`LabelScope.own_only`), as is
every set whose lists admit a request that serves its own per-item rows and no per-item
document. Such rows are read on a table that names its writer (`OWN_ACTOR_COLUMNS`), and
on a memory row's search documents through the `loom.memory` row each is of, matched by
its key (`OWN_ACTOR_KEYS`): a chunk in either spelling of an anonymous user or session,
and a key's point-write chunk by its agent, user and key (`DocumentKey.loose`).
An open publication request admits the people it names to one version of one kept
row (`RequestedRow`, `LabelScope.requested`), and to no other row of its label set.

Whether a removal lapsed is one pure rule (`lapsed`) over the facts of its target
(`grant_facts`), built from the org's grants, collection tree and label state
(`Primitives`). The same rule over those facts before and after a grant or setting change
(`with_change`, `newly_lapsed`) names the removals the change would lapse, which a dry run
reports and which the read predicate applies once the change is made.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, cast, get_args
from uuid import UUID

from pydantic import BaseModel

from server.core import ch_params, collection_tree, naming, per_item_scope, readiness, set_ids
from server.core.hashing import hash_text, sha256_value
from server.core.per_item_scope import Rows
from server.core.principals import EVERYONE, PUBLIC
from server.core.read_envelope import WithheldReason
from server.core.set_ids import pg_int64

# The migration that adds the columns and the label state tables
# (schemas/migrations/350_label_state.sql). A default label is written only once every live
# build reads it (`namespace_labels.filter_reach`).
LABEL_READER_MIGRATION: Final = 350
# The migration that records which namespaces each run read (schemas/migrations/373_run_reads.sql),
# and the label-write gate: reads are recorded, and a write is labelled from them, only once
# every live build runs it. Every build at or above it reads every labelled table through
# this module.
LABEL_MIGRATION: Final = 373
# The first build that stores a labelled write (schemas/migrations/394_write_labels_gate.sql,
# no statement). The build before it runs `LABEL_MIGRATION` too, but stores such a write
# unlabelled in its target, so the write-labels capability is enforced only from here.
WRITE_LABELS_MIGRATION: Final = 394
# The first build that reads a working-memory block under its namespace and the namespace's
# derived shadow (schemas/migrations/408_working_memory_labels_gate.sql, no statement). The
# builds before it store a working-memory write unlabelled in its target and keep only their
# own text when they append to a block stored in the shadow, so a labelled block is stored,
# and the write-labels capability is enforced, only once every live build runs it.
LABELLED_BLOCKS_MIGRATION: Final = 408
# The migration that adds the label columns to the derived tables that carry removals
# (schemas/migrations/420_derived_label_columns.sql). A derivation writes them, and derives
# from a row that carries removals, only once every live build runs it: an older build's
# rewrite of a derived row drops the columns.
DERIVED_LABEL_MIGRATION: Final = 420
# The migration that adds the interned item sets (schemas/migrations/427_label_item_sets.sql).
# Every build at or above it runs each item's check before it serves a row whose label set
# carries items; no such row is written before every live build runs it.
PER_ITEM_LABEL_MIGRATION: Final = 427
# The migration that records per-item reads (schemas/migrations/435_run_read_items.sql): a
# read records the mirrored items it serves once every live build runs it, and a bot is
# declared to keep contexts apart only then.
PER_ITEM_MIGRATION: Final = 435
# The write gate of per-item rows (schemas/migrations/463_per_item_write_gate.sql): a write
# drawn from per-item reads is stored with its items only once every live build runs it,
# since every build at or above it keeps a row's items on each write over that row.
PER_ITEM_WRITE_MIGRATION: Final = 463
# The migration that gives task rows, task events, runs, run intents and run board rows
# their line (schemas/migrations/466_task_per_item.sql): a task outcome or run line carries
# an item once every live build serves a kept line's placeholder and leaves out a refused
# one.
LINE_PER_ITEM_MIGRATION: Final = 466
# The migration that gives task rows and events their readers
# (schemas/migrations/468_question_readers.sql): a question, or its answer, carries an item
# once every live build reads a question's line and readers.
QUESTION_READERS_MIGRATION: Final = 468
# The gate of kept versions (schemas/migrations/477_kept_sides_gate.sql): a write drawn
# from per-item reads is stored only once every live build runs it, since a build below
# it reads a person's kept version beside a shared one as its key's other version and
# removes it with its next write or delete of the shared one.
KEPT_SIDES_MIGRATION: Final = 477
# The first build whose conversation plane holds a turn in its target's derived shadow
# (schemas/migrations/499_turn_per_item_gate.sql, no statement): it numbers, dedupes,
# saves and erases such a turn with its thread's, and never compacts it into a summary. A
# turn drawn from per-item reads is stored with its items only once every live build runs
# it.
TURN_PER_ITEM_MIGRATION: Final = 499
# The first build that erases the turns a capture stores with its facts in its target's
# derived shadow (schemas/migrations/507_capture_turns_apart_gate.sql, no statement): its
# session erasure counts and deletes their evidence rows there, and its person erasure
# deletes those a fact it erases links. A capture drawn from per-item reads stores its
# turns there only once every live build runs it, and none of them before.
CAPTURE_TURNS_MIGRATION: Final = 507
# The first build that erases the chunks an evidence import stores with no user in its
# target's derived shadow (schemas/migrations/533_import_chunks_apart_gate.sql, no
# statement): its user erasure deletes and counts such a chunk, and its links there, when
# the user's row of the chunk's parent key lies in the target. It also names a chunk with
# no user in the target by the links of the chunks there its caller admits, where an older
# build takes every link at its session and index. An import that would store a chunk with
# no user in the shadow, or in the target under a label that carries a removal, is refused
# until every live build runs it.
IMPORT_CHUNKS_MIGRATION: Final = 533
# The first build whose label namespace erasure takes the turns a capture stored apart
# beside the facts it takes, which carry no label column, and whose census counts them
# (schemas/migrations/555_label_reach_turns_gate.sql, no statement): an older build's step
# leaves them, and no census finds them once the facts are gone. So that erasure starts
# only once every live build runs it. It comes after the build that takes a derived
# shadow's reached mark episodes (schemas/migrations/539_document_mark_labels.sql), which
# the same wait covers.
LABEL_REACH_TURNS_MIGRATION: Final = 555
# A row's label columns: its label set id and its removals (`label_set_id`,
# `reach_removed`).
RowLabel = tuple[int, tuple[str, ...]]
# What every reader but its holder reads in place of a kept task or run line's text.
KEPT_PRIVATE_TEXT: Final = "kept private by its author"
# The tables whose rows carry a task or run line (`item_set_id`, `kept_person`): what the
# rollback check reads and what a user erasure blanks of a line kept for the user.
LINE_TABLES: Final = frozenset(
    {
        "loom.tasks",
        "loom.task_events",
        "loom.agent_runs",
        "loom.run_state",
        "loom.run_checks",
        "loom.run_intents",
    }
)

# The head tables: those a write that stores content writes.
LABELLED_TABLES: Final = frozenset(
    {
        "loom.documents",
        "loom.memory",
        "loom.memory_records",
        "loom.conversations",
        "loom.session_briefs",
        "loom.skills",
        "loom.knowledge_reports",
        # Loaded ahead of each turn by any namespace-wide reader of its namespace, so a block
        # written after a restricted read is labelled too.
        "loom.working_memory",
    }
)
# A content shard's heads (docs/architecture/content-shards.md), in each shard's
# database: they carry the head columns, and every other content table is read through
# them. Kept apart from `LABELLED_TABLES`, whose tables are the cell's.
CONTENT_HEAD_TABLES: Final = frozenset({"content.heads"})
# The tables whose rows a read takes without their head.
DEPENDENT_TABLES: Final = frozenset(
    {
        "loom.chunks",
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.conversation_embeddings",
        "loom.memory_record_fields",
        # the narrow coded copy of each chunk's vector, which a vector scan reads
        "loom.chunk_ivf",
    }
)
# How a derived table keeps a labelled row's content from a reader outside its label:
# `resolves_source`, it serves a row only with the source rows it came from, read under
# the label scope; `carries_removals`, it holds text of its own and carries the removals
# of its sources (`DEPENDENT_COLUMNS_DDL`), read through `where`. A row derived from heads
# carries their removals and a `label_set_id` of 0, since a derivation never reads a shadow
# row (`labels.derivable`); an item's links, facets and derivation record copy their
# head's label columns, its set id included, and a shadow document's mark episodes carry
# those of the document version each describes.
DerivedRule = Literal["resolves_source", "carries_removals"]
# A derived table another plane adds registers here in its own change
# (`tests/unit/test_derived_tables.py`).
DERIVED_TABLES: Final[Mapping[str, DerivedRule]] = MappingProxyType(
    {
        # Served only once every source row reads back under the scope
        # (`summary_sources.current_summary_sources`).
        "loom.session_summaries": "resolves_source",
        # Each fact is served with the loom.memory rows it was derived from.
        "loom.derived_facts": "resolves_source",
        # The entity graph: a fact is served once a loom.memory row backs it
        # (`store.graph_support`), and no row with a label or removals feeds it at this
        # build: the extractor takes none, and a write of one states no relation and
        # projects no edge (`graph_holders.derives_graph`). A build that does not run
        # `DERIVED_LABEL_MIGRATION` projected entities and edges from rows that carry
        # removals, and no graph read tests one, so a request whose scope leaves out rows of
        # a namespace reads none of its graph (`app.graph_support.withheld`).
        **dict.fromkeys(
            (
                "loom.entity_triples",
                "loom.entity_edges",
                "loom.entity_triple_rows",
                "loom.entity_edge_rows",
                "loom.entity_triple_memories",
                "loom.entity_edge_memories",
                "loom.entity_name_keys",
                "loom.entity_canonical_map",
                "loom.entity_type_rows",
                "loom.entity_vectors",
                "loom.entity_degree",
                "loom.entity_decisions",
            ),
            "resolves_source",
        ),
        # Served with its decision, a loom.memory row read under the scope. A purged
        # decision has no row: the cascade counts read the label its purge recorded
        # (`purged_label`, the head's name and removal entries), the one label field a
        # resolving table holds (`tests/unit/test_derived_tables.py`).
        "loom.decision_sources": "resolves_source",
        # Served with its memory row.
        "loom.memory_code_links": "resolves_source",
        # Served with the document heads they name, read under the scope.
        "loom.document_links": "resolves_source",
        "loom.document_link_targets": "resolves_source",
        "loom.document_anchors": "resolves_source",
        "loom.address_aliases": "resolves_source",
        "loom.link_audit_labels": "resolves_source",
        # Text of their own: a summary, a community's name, a thread's title.
        "loom.entity_summaries": "carries_removals",
        "loom.entity_communities": "carries_removals",
        "loom.conversation_threads": "carries_removals",
        # An item's links, facets and derivation record, copied from its head; the link
        # ends through `item_link_ends_mv`.
        "loom.item_links": "carries_removals",
        "loom.item_link_ends": "carries_removals",
        "loom.document_facets": "carries_removals",
        "loom.item_derivations": "carries_removals",
        # A link's target check: the link row's removals, and in `holder_removed` those of
        # the rows that hold its target, which decide per reader whether it resolves.
        "loom.link_target_checks": "carries_removals",
        # A shadow document's mark episodes, each with the label columns of the document
        # version it describes and `withheld` (`mark_writes.write_wave`); a target's carry
        # 0 and [].
        "loom.document_marks": "carries_removals",
    }
)
# The derived tables that carry `label_set_id` and `reach_removed`.
CARRYING_DERIVED: Final = frozenset(t for t, r in DERIVED_TABLES.items() if r == "carries_removals")
# A table that holds every version of a head table carries the head columns too.
LABELLED_HISTORY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.memory_versions": "loom.memory",
        "loom.memory_record_versions": "loom.memory_records",
        "loom.session_brief_revisions": "loom.session_briefs",
    }
)

# A head row's label: the sorted entries a reader must hold ('<namespace>#<incarnation>' or
# 'user:<subject>'), their set id (0: unlabelled), the removals the row carries
# ('<namespace>#<incarnation>:<rule>') and the run it was derived in.
HEAD_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"input_namespaces": (), "label_set_id": 0, "reach_removed": (), "derived_from_run": ""}
)
DEPENDENT_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"label_set_id": 0, "reach_removed": ()}
)
# The dependent columns as a table that adds them declares them.
DEPENDENT_COLUMNS_DDL: Final = (
    "`label_set_id` UInt64 DEFAULT 0, `reach_removed` Array(String) DEFAULT []"
)
# The tables whose rows carry their writer, by the column that names it: the memory rows,
# and their history, whose every version names the writer of that version. A write that
# revises or deletes a row (never a read) passes its writer as `own_actor`, so the writer
# of a shadow row it can no longer read may still revise or delete it.
OWN_ACTOR_COLUMNS: Final[Mapping[str, str]] = MappingProxyType(
    {"loom.memory": "actor", "loom.memory_versions": "actor"}
)


class DocumentKey(NamedTuple):
    """How a row of a table of a memory row's search documents names that row: its columns
    of the row's `loom.memory` key (agent, user, session, key), and whether it may spell an
    anonymous user or session as '' or '-' and holds a key's point-write documents under
    the key's own session (`SET_CHUNK_SESSION_PREFIX`), whatever session the row has
    (`loose`)."""

    columns: tuple[str, str, str, str]
    loose: bool = False


# The tables of a memory row's search documents, which name no writer, by how each row
# names the row it is a document of: a read's own-row term finds the writer on that row
# (`_own_sql`). An embedding row carries its memory row's key as the row does.
OWN_ACTOR_KEYS: Final[Mapping[str, DocumentKey]] = MappingProxyType(
    {
        "loom.memory_embeddings": DocumentKey(("agent", "user_id", "session_id", "memory_key")),
        "loom.memory_chunks": DocumentKey(
            ("agent", "user_id", "session_id", "parent_memory_key"), loose=True
        ),
    }
)
# The session a key's point-write chunks are stored under, followed by the key
# (`server.memory.domain.set_chunk_session`).
SET_CHUNK_SESSION_PREFIX: Final = "memory.set:"
# What starts a person entry of a label, as against a namespace entry.
PERSON_ENTRY_PREFIX: Final = "user:"
# What ends a kept person entry, `user:<P>#kept`: a write kept for its person, which reads
# as `user:<P>` does.
KEPT_SUFFIX: Final = "#kept"


def is_person_entry(entry: str) -> bool:
    """Whether a label entry names a person ('user:<subject>') rather than a namespace."""
    return entry.startswith(PERSON_ENTRY_PREFIX)


# What a build before person entries appends to every entry it reads from a run, a person
# entry this build recorded too (`entry_parts`, at incarnation 0): a write it labels from
# such a run carries `user:<P>#0` or `user:<P>/<bot>#0`.
OLDER_PERSON_SUFFIX: Final = "#0"


def person_parts(entry: str) -> tuple[str, str]:
    """`(<p>, <bot>)` of a person entry `user:<P>/<bot>`, the person lower-cased, and
    `(<p>, '')` of the plain `user:<P>`; either form read without the `OLDER_PERSON_SUFFIX`
    an older build's write carries."""
    named = entry.removeprefix(PERSON_ENTRY_PREFIX).removesuffix(OLDER_PERSON_SUFFIX)
    person, _, bot = named.partition("/")
    return person.lower(), bot


def kept_entry(person: str) -> str:
    """The kept person entry of `person`, lower-cased: `user:<p>#kept`."""
    return f"{PERSON_ENTRY_PREFIX}{person.lower()}{KEPT_SUFFIX}"


def is_kept_entry(entry: str) -> bool:
    """Whether a label entry is a kept person entry (`user:<P>#kept`)."""
    return is_person_entry(entry) and entry.endswith(KEPT_SUFFIX)


def holds_kept(entries: Iterable[str]) -> bool:
    """Whether a label of `entries` is a kept one: it holds a kept entry, its person's or a
    writer identity's. A row of such a label is its person's own version of its key,
    beside the version every other reader reads."""
    return any(is_kept_entry(e) for e in entries)


def holds_audience_entry(entries: Iterable[str]) -> bool:
    """Whether a label of `entries` holds a person entry that is not a kept one: one an
    audience read put there (`user:<P>` or `user:<P>/<bot>`), which neither a share nor a
    disclosure removes."""
    return any(is_person_entry(e) and not is_kept_entry(e) for e in entries)


# The writer identities a kept entry names in place of a person, for a write whose writer
# has none: a bot's family (`bot:<family>`), a token alone (`tok:<jti>`), or a sign-in
# session that reads as nobody (`ses:<sid>`).
_WRITER_IDENTITIES: Final = ("bot:", "tok:", "ses:")
# The same, as a regular expression a lower-cased user that is spelled like one matches:
# the statements that find a user's entries leave out the kept entry it would name.
WRITER_IDENTITY_PATTERN: Final = "^(" + "|".join(_WRITER_IDENTITIES) + ")"


def is_writer_entry(entry: str) -> bool:
    """Whether a label entry is the kept entry of a writer identity
    (`user:bot:<family>#kept`, `user:tok:<jti>#kept`, `user:ses:<sid>#kept`), read by that
    writer identity alone (`entry_admitted`)."""
    return is_kept_entry(entry) and person_of(entry).startswith(_WRITER_IDENTITIES)


def person_of(entry: str) -> str:
    """The person a person entry names, lower-cased (`person_parts`), of its kept form
    `user:<P>#kept` too."""
    return person_parts(entry.removesuffix(KEPT_SUFFIX))[0]


def entry_namespace(entry: str) -> str:
    """The namespace of a label entry (`<namespace>` of `<namespace>#<incarnation>`); a
    person entry whole."""
    return entry_parts(entry)[0]


def label_names(entries: Iterable[str]) -> tuple[list[str], bool]:
    """What a reader is shown of a label: the namespaces its `entries` name, sorted, a
    person's entry left out, and whether one of them names a person."""
    names: set[str] = set()
    person = False
    for entry in entries:
        if is_person_entry(entry):
            person = True
        else:
            names.add(entry_namespace(entry))
    return sorted(names), person


def entry_parts(entry: str) -> tuple[str, int]:
    """`(namespace, incarnation)` of a label entry or a removal's holder
    (`<namespace>#<incarnation>`); a person entry whole, at incarnation 0. The one parser
    of the entry form, as `Removal` is its one formatter."""
    if is_person_entry(entry):
        return entry, 0
    head, sep, incarnation = entry.rpartition("#")
    return (head, int(incarnation)) if sep else (entry, 0)


def newest_label(order: str = "version") -> str:
    """The label columns of a group's row with the greatest `order` (its newest version),
    each under its column's name: a read that resolves versions with argMax tests the label
    condition (`namespaces_sql`) in its HAVING, where these names stand for the
    aggregates."""
    return ", ".join(f"argMax({c}, {order}) AS {c}" for c in ("reach_removed", "label_set_id"))


# The writer of a group's newest version of `loom.memory` or its history, the tables that
# name it (`OWN_ACTOR_COLUMNS`), under its column's name: an argMax read whose HAVING tests
# the condition rendered on one of them selects it beside `newest_label`, where an own-row
# term tests it, as `fill` renders it at `/*newest_writer*/` while the condition holds one
# (`_tests_writer`).
NEWEST_WRITER: Final = (
    f"argMax({OWN_ACTOR_COLUMNS['loom.memory']}, version) AS {OWN_ACTOR_COLUMNS['loom.memory']}"
)


def head_defaults() -> dict[str, Any]:
    """`HEAD_COLUMNS` as a new row stores them: fresh lists, never shared."""
    return {c: list(v) if isinstance(v, tuple) else v for c, v in HEAD_COLUMNS.items()}


def _getter(row: object) -> Callable[[str, Any], Any]:
    """The column reader of `row`, a mapping of column to value or an object with the
    columns as attributes: `get(column, default)`."""
    if isinstance(row, Mapping):
        return row.get
    return lambda column, default: getattr(row, column, default)


def carried(row: object, columns: Mapping[str, Any] = HEAD_COLUMNS) -> dict[str, Any]:
    """The label `columns` of `row`, the row a write replaces or the head a dependent row is
    built from, each as it is stored: a column the row lacks takes its default. `row` is a
    mapping of column to value, or an object with the columns as attributes."""
    get = _getter(row)
    out: dict[str, Any] = {}
    for column, default in columns.items():
        value = get(column, None)
        if isinstance(default, tuple):
            out[column] = list(value or ())
        elif isinstance(default, int):
            out[column] = int(value or 0)
        else:
            out[column] = str(value or "")
    return out


def is_labelled(row: object) -> bool:
    """Whether `row` (as `carried` reads it) holds a head column other than its default."""
    return carried(row) != head_defaults()


def copy_widens(row: object, into: str | None) -> bool:
    """Whether a copy of `row` (as `carried` reads it) stored in `into` would be served to
    readers `row` is not, or carry a label column into a namespace that holds none: `row`
    is stored in a derived shadow, or holds a label set or entries, or carries a removal
    and the copy leaves its namespace. A read tests a removal against the summary of the
    namespace it reads, which lists only that namespace's removals, so only a copy into
    the row's own namespace keeps a removal tested. Elsewhere every removal is refused,
    the destination's own too: no reader of the destination needs it, and a row that
    carries one makes the destination refuse a snapshot or an export. `into` None: a store
    with no label columns (`loom.shared`), which keeps no removal, so every one is
    refused."""
    label = carried(row)
    namespace = str(_getter(row)("namespace", "") or "")
    if naming.is_shadow(namespace) or label["label_set_id"] or label["input_namespaces"]:
        return True
    return into != namespace and bool(label["reach_removed"])


# --- Reading labelled rows ------------------------------------------------------------

# Why a row's label dropped a namespace it read: the target's default label holds it, or
# every reader of the target reaches it (granted to the public, to everyone in the org, or
# org-readable code). The removal lapses once its rule no longer holds (`lapsed`).
RemovalRule = Literal["default_label", "public", "everyone", "org_readable"]
_RULES: Final = frozenset(get_args(RemovalRule))
# What a removal entry adds to the namespace it names: its rule.
_RULE_TAIL: Final = ":[a-z_]+$"
_RULE_TAIL_RE: Final = re.compile(_RULE_TAIL)


@dataclass(frozen=True, slots=True)
class Removal:
    """One `label_removals` entry: rows of `target`, and of its shadow, written while
    `rule` held carry `entry` in `reach_removed`."""

    target: str
    namespace: str
    incarnation: int
    rule: RemovalRule
    est_rows: int = 0
    cleared: bool = False

    @property
    def entry(self) -> str:
        """What a row carries in `reach_removed`: `<namespace>#<incarnation>:<rule>`."""
        return f"{self.namespace}#{self.incarnation}:{self.rule}"

    @property
    def holder(self) -> str:
        """What a reader holds to read past the entry: `<namespace>#<incarnation>`."""
        return f"{self.namespace}#{self.incarnation}"


def removal_holder(entry: str) -> str:
    """What a reader holds to read past a removal entry (`Removal.holder` of
    `Removal.entry`), as `namespaces_sql` strips the rule in SQL."""
    return _RULE_TAIL_RE.sub("", entry)


def removal_parts(entry: str) -> tuple[str, int, str]:
    """`(namespace, incarnation, rule)` of a removal entry `<ns>#<inc>:<rule>`, or of a
    namespace's label entry `<ns>#<inc>` with the rule ''."""
    holder = removal_holder(entry)
    namespace, incarnation = entry_parts(holder)
    return namespace, incarnation, entry[len(holder) + 1 :]


@dataclass(frozen=True, slots=True)
class SummaryEntry(Removal):
    """A `label_removals` row whole: its entry, when a count last estimated it
    (`counted_at`; None when the read did not ask for it) and who wrote it (`actor`)."""

    counted_at: datetime | None = None
    actor: str = ""


# The `label_removals` columns of a `SummaryEntry`, every column but `org` and `version`:
# what a read of whole entries selects and a write of one sets.
SUMMARY_COLUMNS: Final = (
    "namespace",
    "removed_namespace",
    "incarnation",
    "rule",
    "est_rows",
    "counted_at",
    "cleared",
    "actor",
)


def summary_entry(row: Mapping[str, Any]) -> SummaryEntry:
    """A `label_removals` row as read, with the columns the read asked for."""
    return SummaryEntry(
        target=str(row["namespace"]),
        namespace=str(row["removed_namespace"]),
        incarnation=int(row["incarnation"]),
        rule=cast("RemovalRule", str(row["rule"])),
        est_rows=int(row.get("est_rows") or 0),
        cleared=bool(row.get("cleared")),
        counted_at=row.get("counted_at"),
        actor=str(row.get("actor") or ""),
    )


def removal_key(entry: str) -> tuple[str, int, RemovalRule] | None:
    """`removal_parts` of text a row carries in `reach_removed`, its rule one of
    `RemovalRule`; None for text of another shape."""
    try:
        namespace, incarnation, rule = removal_parts(entry)
    except ValueError:  # an incarnation that is no number
        return None
    if "#" in entry and namespace and rule in _RULES:
        return namespace, incarnation, cast("RemovalRule", rule)
    return None


@dataclass(frozen=True, slots=True)
class TargetGrants:
    """What the grants and label settings hold now for one target over some namespaces,
    which a write's removals read: the target's default label, whether the public reaches
    it, the namespaces granted to the public and to everyone in the org (org-readable code
    included), and those of the latter that are org-readable code, the rule a write
    records for them."""

    target: str
    default_label: frozenset[str] = frozenset()
    public_reachable: bool = False
    granted_public: frozenset[str] = frozenset()
    granted_everyone: frozenset[str] = frozenset()
    org_readable: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class GrantFacts(TargetGrants):
    """What holds now for one target's removals: its `TargetGrants` over the removed
    namespaces, and each one's incarnation (absent: 0), which a lapse reads too."""

    incarnations: Mapping[str, int] = field(default_factory=dict)


def lapsed(entries: Iterable[Removal], facts: GrantFacts) -> frozenset[str]:
    """The entries of `entries` whose rule no longer holds under `facts`: the one lapse
    rule. An entry of an earlier incarnation of its namespace (one erased since) always
    lapses; otherwise a `default_label` entry lapses once the target's default label
    leaves the namespace out, a `public` one once the namespace is not granted to the
    public, and an `everyone` or `org_readable` one once it is not granted to everyone
    in the org, or once the public reaches the target."""
    out: set[str] = set()
    for r in entries:
        if r.incarnation != facts.incarnations.get(r.namespace, 0):
            gone = True
        elif r.rule == "default_label":
            gone = r.namespace not in facts.default_label
        elif r.rule == "public":
            gone = r.namespace not in facts.granted_public
        else:
            gone = r.namespace not in facts.granted_everyone or facts.public_reachable
        if gone:
            out.add(r.entry)
    return frozenset(out)


# Why a removal lapsed, in the order `lapse_reason` tests them.
LapseReason = Literal[
    "namespace_erased",
    "default_label_narrowed",
    "audience_public_dropped",
    "public_revoked",
    "target_public",
    "everyone_revoked",
    "org_readable_cleared",
]


@dataclass(frozen=True, slots=True)
class Primitives:
    """The org facts the lapse rule reads, from which `grant_facts` builds each target's:
    each namespace's incarnation (absent: 0); the collections with a live `everyone` or
    `public` grant of their own; the collection tree (each collection's parent, '' for a
    root); of the namespaces asked, the code ones, those the directory marks org-readable
    and those whose audience grants name the public; each namespace's default label, and
    the working namespaces (`working_for` set)."""

    incarnations: Mapping[str, int] = field(default_factory=dict)
    everyone_direct: frozenset[str] = frozenset()
    public_direct: frozenset[str] = frozenset()
    parent: Mapping[str, str] = field(default_factory=dict)
    code: frozenset[str] = frozenset()
    org_readable: frozenset[str] = frozenset()
    audience_public: frozenset[str] = frozenset()
    default_label: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    working_for: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class GrantChange:
    """One change of a grant or setting that a dry run previews: a revoke or a grant of
    `everyone` or `public` (`subject`) on `namespace`, a move of the collection under
    `parent` ('' detaches it), whether a repository's audience grants name the public, a
    code namespace's org-readable flag, or a namespace's new default label with whether
    it is a working namespace after the change (`working_for`; None leaves it as it is)."""

    kind: Literal["revoke", "grant", "move", "audience", "org_readable", "default_label"]
    namespace: str
    subject: str = ""
    parent: str | None = None
    audience_public: bool | None = None
    org_readable: bool | None = None
    default_label: tuple[str, ...] = ()
    working_for: bool | None = None


def public_reach(p: Primitives) -> frozenset[str]:
    """What the public reaches by a grant of its own: a collection granted to it (never its
    children) and a repository whose audience grants name it."""
    return p.public_direct | p.audience_public


def target_grants(target: str, names: Iterable[str], p: Primitives) -> TargetGrants:
    """What holds now for `target` over `names` under `p`. A collection is granted to
    everyone when it or an ancestor holds the grant; org-readable code counts as granted
    to everyone too. The public reaches the target by a grant of its own, or as a working
    namespace whose whole default label the public reaches."""
    wanted = set(names)
    public = public_reach(p)
    org_readable = p.org_readable & wanted
    everyone = {
        n
        for n in wanted
        if any(a in p.everyone_direct for a in collection_tree.lineage(p.parent, n))
    }
    label = p.default_label.get(target, ())
    reachable = target in public or (
        target in p.working_for and bool(label) and public.issuperset(label)
    )
    return TargetGrants(
        target=target,
        default_label=frozenset(label),
        public_reachable=reachable,
        granted_public=public & wanted,
        granted_everyone=frozenset(everyone | org_readable),
        org_readable=org_readable,
    )


def grant_facts(target: str, names: Iterable[str], p: Primitives) -> GrantFacts:
    """What the lapse rule reads for `target`'s removals of `names` under `p`: their
    `target_grants`, and each one's incarnation."""
    wanted = set(names)
    g = target_grants(target, wanted, p)
    # Every field `TargetGrants` declares, so the lapse rule reads what a write reads.
    shared = {f.name: getattr(g, f.name) for f in fields(TargetGrants)}
    return GrantFacts(
        **shared,
        incarnations=MappingProxyType({n: p.incarnations.get(n, 0) for n in sorted(wanted)}),
    )


def lapse_reason(r: Removal, facts: GrantFacts, p: Primitives) -> LapseReason:
    """Why the lapsed removal `r` no longer holds: its namespace was erased since, the
    target's default label dropped it, the public grant it rested on went (a repository's
    audience grant, for code), the public reaches the target, or the `everyone` grant or
    the org-readable flag it rested on went."""
    if r.incarnation != facts.incarnations.get(r.namespace, 0):
        return "namespace_erased"
    if r.rule == "default_label":
        return "default_label_narrowed"
    if r.rule == "public":
        return "audience_public_dropped" if r.namespace in p.code else "public_revoked"
    if facts.public_reachable:
        return "target_public"
    return "everyone_revoked" if r.rule == "everyone" else "org_readable_cleared"


def with_change(p: Primitives, change: GrantChange) -> Primitives:
    """`p` with the one fact `change` changes, as a new value: `p` and the maps it holds are
    never written. A grant of `everyone` changes nothing a lapse reads."""
    n = change.namespace

    def toggled(held: frozenset[str], on: bool | None) -> frozenset[str]:
        return held | {n} if on else held - {n}

    if change.kind == "revoke" and change.subject == EVERYONE:
        return replace(p, everyone_direct=p.everyone_direct - {n})
    if change.kind == "revoke" and change.subject == PUBLIC:
        return replace(p, public_direct=p.public_direct - {n})
    if change.kind == "grant" and change.subject == PUBLIC:
        return replace(p, public_direct=p.public_direct | {n})
    if change.kind == "move":
        return replace(p, parent=MappingProxyType({**p.parent, n: change.parent or ""}))
    if change.kind == "audience":
        return replace(p, audience_public=toggled(p.audience_public, change.audience_public))
    if change.kind == "org_readable":
        return replace(p, org_readable=toggled(p.org_readable, change.org_readable))
    if change.kind == "default_label":
        labels = {**p.default_label, n: tuple(sorted(set(change.default_label)))}
        working = p.working_for
        if change.working_for is not None:
            working = toggled(working, change.working_for)
        return replace(p, default_label=MappingProxyType(labels), working_for=working)
    return p


def newly_lapsed(
    entries: Iterable[Removal], before: Primitives, after: Primitives
) -> dict[str, list[Removal]]:
    """The entries of `entries` that hold under `before` and lapse under `after`, by
    target. Cleared entries are kept: a cleared entry still names rows that carry it."""
    of_target: dict[str, list[Removal]] = {}
    for r in entries:
        of_target.setdefault(r.target, []).append(r)
    out: dict[str, list[Removal]] = {}
    for target, held in of_target.items():
        names = {r.namespace for r in held}
        was = lapsed(held, grant_facts(target, names, before))
        now = lapsed(held, grant_facts(target, names, after))
        if gone := [r for r in held if r.entry in now and r.entry not in was]:
            out[target] = gone
    return out


class Withheld(NamedTuple):
    """A target a change would hide rows in: the rows its newly lapsed entries hold, as
    the summary estimates them over the target and its shadow (shadow rows the caller may
    not read included), and whether every one of those entries was counted; an entry no
    count has estimated yet adds nothing to `rows`, which is then a lower bound. `by_rule`
    splits `rows` by the rule each entry rested on."""

    target: str
    rows: int
    counted: bool
    by_rule: Mapping[str, int]


class HeldPersons(NamedTuple):
    """The person entries a context holds: those it holds `exact`ly, and the `prefix` of
    the bot forms it holds ('' for none)."""

    exact: frozenset[str]
    prefix: str


@dataclass(frozen=True, slots=True)
class AdmitContext:
    """What a request holds to read a label: the entries `<namespace>#<incarnation>` of the
    namespaces its effective reach reads now (its caller's, under its delegation and its
    audience); the person it reads as, lower-cased (`reader`: a person's own or personal
    token, a delegation's or a strict acting-for caller's person; '' for none); the run
    family of a request that follows the bot rules (`bot`); and the audience it reads for
    (`audience`, lower-cased; '' for the caller alone); and the writer identity its writes
    are attributed to (`writer`, `reader_identity.writer_identity`; '' for none)."""

    allowed: frozenset[str] = frozenset()
    reader: str = ""
    bot: str = ""
    audience: str = ""
    writer: str = ""
    # The person entries the context holds, worked out once: every entry of every label
    # set a read checks asks for them.
    persons: HeldPersons = field(init=False, repr=False, compare=False)

    @property
    def writer_entry(self) -> str:
        """The kept entry of the request's writer identity, when it is one a kept entry
        names in place of a person (`is_writer_entry`); '' for none."""
        entry = kept_entry(self.writer) if self.writer else ""
        return entry if is_writer_entry(entry) else ""

    def __post_init__(self) -> None:
        """The person read as holds their own entry and every bot's form of it, with no
        audience or with their own; the request's bot holds its form of the person its
        audience names alone, when it reads as nobody or as that person (a delegation
        reads no further than its person)."""
        exact: set[str] = set()
        prefix = ""
        own = f"{PERSON_ENTRY_PREFIX}{self.reader}"
        if self.reader and self.audience in ("", own):
            exact.add(own)
            prefix = f"{own}/"
        if (
            self.bot
            and is_person_entry(self.audience)
            and self.reader in ("", person_of(self.audience))
        ):
            exact.add(f"{self.audience}/{self.bot}")
        object.__setattr__(self, "persons", HeldPersons(frozenset(exact), prefix))


def entry_admitted(entry: str, ctx: AdmitContext) -> bool:
    """Whether `ctx` holds one label entry. A person entry `user:<P>` is held by P read as
    with no audience or the audience `user:<P>`; its bot form `user:<P>/<bot>` by those too,
    and by that bot's request under the audience exactly `user:<P>` that reads as nobody
    else, never under no audience, where the bot's answer could reach a group. A kept
    entry is held as the entry it extends; the kept entry of a writer identity by a request
    of that writer identity alone, under any audience."""
    if not is_person_entry(entry):
        return entry in ctx.allowed
    if is_writer_entry(entry):
        return entry == ctx.writer_entry
    entry = entry.removesuffix(KEPT_SUFFIX)
    held = ctx.persons
    return entry in held.exact or bool(held.prefix and entry.startswith(held.prefix))


def set_admitted(entries: Iterable[str], ctx: AdmitContext) -> bool:
    """Whether `ctx` holds every entry of a label set."""
    return all(entry_admitted(e, ctx) for e in entries)


# --- Per-item entries ----------------------------------------------------------------

# A label can carry per-item entries: the mirrored documents its row was derived from,
# each read only by a reader its own access list admits now. A label set names them by the
# id of an interned item set (`loom.label_item_sets`, `label_sets.item_set_id`), and its
# own id covers them (`label_identity`), so a row's columns stay as they are.


@dataclass(frozen=True, order=True, slots=True)
class ItemRef:
    """One per-item entry: a mirrored document, by its access mirror and its source URI,
    the pair a mirror's check takes."""

    mirror: str
    source_uri: str


# The row a whole purge of a document adds to every item set that held it, before it
# deletes the document's items (`document_purge`): a set holding it reads for nobody, and
# the same items are stored again under the id of a later generation (`item_set_id`), so
# no write at the address makes the retired set whole again. No item is ever this one.
RETIRED_ITEM: Final = ItemRef("", "")


def item_key(item: ItemRef) -> str:
    """An item as its set's id hashes it: its mirror and source URI joined by a unit
    separator. ValueError, before any row is written, for an item missing either part (the
    retired marker's form), and for a mirror or source URI holding a unit separator or a
    newline (what `set_ids.set_id` joins keys on): two item sets could then hash alike."""
    if not item.mirror or not item.source_uri:
        raise ValueError("an item names a mirror and a source URI")
    key = f"{item.mirror}\x1f{item.source_uri}"
    if "\n" in key or key.count("\x1f") != 1:
        raise ValueError("an item's mirror or source URI holds a newline or unit separator")
    return key


def item_set_id(items: Iterable[ItemRef], generation: int = 0) -> int:
    """The id of an item set, whatever the order or repetition of its items; 0 for none.
    A set of the same items that a purge retired is stored under its next generation's
    id (`labels.record_item_set`), the id of its item keys with `generation:<n>` beside
    them, which no item key equals."""
    keys = [item_key(i) for i in items]
    if keys and generation:
        keys.append(f"generation:{generation}")
    return set_ids.set_id(keys)


def label_identity(entries: Sequence[str], item_set: int) -> int:
    """A label set's id: that of its entries, and for a label that carries items, that of
    its entries with its item set's id beside them, so a label of items alone has an id,
    and is stored in a shadow, as any other label is."""
    if not item_set:
        return set_ids.set_id(entries)
    return set_ids.set_id((*entries, f"items:{item_set:016x}"))


def refuse_misnamed_set(label_set_id: int, entries: Sequence[str], item_set: int) -> None:
    """Raise ValueError when a label set that carries `item_set` is to be stored under
    another id than its `label_identity`: under that of its entries alone, a row judged by
    its entries (`admits` on a capped shadow) would read as one whose label carries none."""
    if item_set and label_set_id != label_identity(entries, item_set):
        raise ValueError(
            f"a label set carrying item set {item_set} is stored under its label's id,"
            f" not {label_set_id}"
        )


# A requested version of a row: its memory id, label set and content hash.
Version = tuple[str, int, str]


@dataclass(frozen=True, slots=True)
class RequestedRow:
    """One open publication request a read admits its holder to: the version of the row
    `memory_id` stored under the label set `label_set_id` with the content
    `content_sha256`, which the request asks to publish to `target`. A read admits that
    version (`version`), never the id alone, which every version of the row shares, nor the
    label set, which other rows share; the content hash keeps out a version stored under the
    same label set with other content, whichever path wrote it."""

    memory_id: str
    label_set_id: int
    content_sha256: str
    target: str

    @property
    def version(self) -> Version:
        return (self.memory_id, self.label_set_id, self.content_sha256)


def row_version(row: object) -> Version:
    """The (memory id, label set, content hash) of a fetched row, as `RequestedRow.version`
    names one: a row read without one of them matches no request."""
    get = _getter(row)
    return (
        str(get("memory_id", "") or ""),
        int(get("label_set_id", 0) or 0),
        hash_text(get("content_sha256", "")),
    )


# The table a requested row is read from: the live heads, where its memory id, label set and
# content hash name one version of one row. A history read serves none: an older version
# under the same label set is not the one the request asks about.
REQUESTED_TABLES: Final = frozenset({"loom.memory"})


# Which per-item rows a read lets in: `admitted`, those whose every item's list admits the
# request; `none`, no row whose label carries items; `own`, of those, only the rows the
# reader wrote (`own_actor` on a table that names its writer, else as `none`).
_LETS_IN: Final[Mapping[Rows, int]] = MappingProxyType(
    {Rows.NONE: 0, Rows.OWN: 1, Rows.ADMITTED: 2}
)


def _stricter(a: Rows, b: Rows) -> Rows:
    return a if _LETS_IN[a] <= _LETS_IN[b] else b


class ItemsChecked(NamedTuple):
    """What a check of items answers a request: the items whose current list admits it,
    and of the rest, those whose list admits it but whose collection sets a limit the
    request's clamp refuses (`per_item_scope.refusing`), each with that limit's name,
    which only the reader's own rows are read with. `platform` maps each item asked whose
    collection a platform grant admitted the caller on to that collection, so a request
    that keeps the answer notes that access wherever it uses it
    (`request_work.note_platform_access`)."""

    admitted: frozenset[ItemRef]
    clamped: Mapping[ItemRef, str] = MappingProxyType({})
    platform: Mapping[ItemRef, str] = MappingProxyType({})


# The check of a request's reader against each item's current list (`ItemsChecked`), or
# None when it could not be verified, which admits none. The knowledge plane installs it
# at boot (`install_item_check`); without one every per-item label set is refused.
ItemCheck = Callable[[str, Sequence[ItemRef]], Awaitable[ItemsChecked | None]]
_item_check: ItemCheck | None = None


def install_item_check(fn: ItemCheck) -> None:
    """Set the check every per-item label set of this process is read through."""
    global _item_check
    _item_check = fn


def item_check() -> ItemCheck | None:
    return _item_check


# Set inside `counting_items`: the check then answers for a count that serves no item.
_counting_items: ContextVar[bool] = ContextVar("loom_counting_items", default=False)


@contextmanager
def counting_items() -> Iterator[None]:
    """Check each item inside the block for a count that serves none (`counts_items`)."""
    token = _counting_items.set(True)
    try:
        yield
    finally:
        _counting_items.reset(token)


def counts_items() -> bool:
    """Whether the installed check answers for a count that serves no item: it reads each
    item's list as a read that counts what it leaves out reads it, so the request is not
    marked as one that read a mirror, and asks no source live. No read serves a row by
    such an answer."""
    return _counting_items.get()


# The item rows one request loads for the rows it serves: a set counts its `item_count`
# once. Past it the request's remaining per-item label sets are refused, and a refused set
# marks the request's per-item count incomplete (`left_out: null`). Its loads for a count
# alone charge a bound of their own of this size (`namespace_labels.ItemMemo.counted`), so
# a count never refuses a read's own rows and a request loads at most twice this many item
# rows for its reads. A set either kind loaded costs neither again: a read checks the items
# of a set a count loaded without charging this bound.
# A count whose scope is read apart from the request (`namespace_labels.scope_apart`)
# has bounds of its own beside these, and so does each scope a step that decides which rows
# it serves builds (`namespace_labels.item_loads_apart`), within `LABEL_ITEM_ROWS_APART_MAX`.
# not a setting: a bound on the work one request does, far above what a reader holds
LABEL_ITEM_ROWS_LOADED_MAX: Final = 20_000
# The item rows the scopes an audit filter builds apart for one request load in all, those
# for a count included (`namespace_labels.item_loads_apart`): as many as the two bounds
# above let a request load for its own reads. The tally is kept on the request's item memo,
# which binding its principal binds, so a request with no work bag (an evidence pack's
# stream) keeps one too. A scope is built apart only while they total less, so the build
# that reaches it adds at most both bounds again, and a scope built after it loads within
# the request's own bounds: a request that pages audit rows loads at most six times
# `LABEL_ITEM_ROWS_LOADED_MAX` item rows, a count read apart aside. A page of
# `audit_pages.fill` reads no batch past the first whose filter built a scope past it; the
# pages of `audit.org_wide_pages`, which cannot end early, read on within the request's
# own bounds.
LABEL_ITEM_ROWS_APART_MAX: Final = 2 * LABEL_ITEM_ROWS_LOADED_MAX
# The most per-item rows the reads of a block let in (`per_item_ceiling`).
_ceiling: ContextVar[Rows] = ContextVar("loom_per_item_ceiling", default=Rows.ADMITTED)


@contextmanager
def per_item_ceiling(mode: Rows) -> Iterator[None]:
    """Render every read inside the block under at most `mode`, whatever a call asks: a
    surface whose text reaches readers no check ran for reads under `none`. A write's
    own-writer clause (`own_actor` passed with a `per_item` other than `own`) is no read:
    it still lets in every shadow row of its writer, so the writer may revise or delete
    it."""
    token = _ceiling.set(_stricter(mode, _ceiling.get()))
    try:
        yield
    finally:
        _ceiling.reset(token)


def request_mode() -> Rows:
    """The mode a read here that asks for every row renders under: the stricter of the
    block's ceiling and the rows the request serves (`per_item_scope.rows_served`)."""
    return _stricter(_ceiling.get(), per_item_scope.rows_served())


def _mode(per_item: Rows) -> Rows:
    """The mode a read asking `per_item` renders under: never wider than `request_mode`."""
    return _stricter(per_item, request_mode())


def lets_in_per_item() -> bool:
    """Whether the block lets a read in it serve a row whose label carries items: not
    under a `none` ceiling, where the loader checks no item. The rows the request serves
    bound each render apart (`request_mode`). Under the request's `none` items the loader
    checks items to serve them only for a request that serves its own per-item rows, and
    to count them for one that counts what it leaves out."""
    return _ceiling.get() != Rows.NONE


# The label set ids one shadow's term binds; past it, and for a capped shadow, the term reads
# `loom.label_sets` in a subquery that applies `entry_admitted`, and binds beside it the
# shadow's checked sets that carry items, of which the loader lets in at most this many, so
# a statement never binds an unbounded array.
# not a setting: a statement shape, the same on every deployment
SHADOW_IDS_BOUND_MAX: Final = 1_000


@dataclass(frozen=True, slots=True)
class LabelScope:
    """What one request may read of one set of targets. `targets` are the namespaces the
    gate authorized, sorted, or None for an org-wide read. `unheld` maps a target to the
    lapsed entries its rows may carry that the request does not hold, and `lapsed_held` to
    those it holds, whose rows another reader of the target may not be served, so a write
    is judged beside none of them (`beside_write`); `summary_unread` says the removals
    could not be read, so a row carrying any entry the request does not hold (`allowed`)
    is left out. `shadows` maps a target's shadow to the label sets the request
    may read there, and `capped` names the shadows whose sets the loader could not read
    whole. `per_item` maps a shadow to those of its readable sets that carry items, each
    item's list having admitted the request: a read under another mode (`Rows`) leaves them
    out, and one under `own` reads them on the rows `own_actor`, the request's writer, wrote.
    `own_only` maps a shadow to the sets read on those rows alone: those whose items' lists
    admit the request but a collection limit of its clamp refuses
    (`ItemsChecked.clamped`), and, for a request that serves its own per-item rows and no
    per-item document (items `none`, rows `own`), every set whose items' lists admit it.
    They are read by a statement over a table that names its writer (`OWN_ACTOR_COLUMNS`),
    or over a memory row's search documents, whose term finds the writer on the memory row
    each document is of by its key (`OWN_ACTOR_KEYS`, `_own_sql`), and are no part of
    `shadows`, so a reader of the readable sets alone never serves them. `loaded` maps each
    shadow the loader read to the id of every set it loaded, and `kept` to those whose
    entries hold a kept entry, readable by the request or not: a keyed write never removes
    a version of one of them in passing (`server.memory.domain.labels.pair_of`), and a set
    a shadow's `loaded` lacks is read by its id before a pair is split; a past-time read,
    and the list of deleted documents where it judges an address, leave out the rows of
    those the request does not read (`unkept_and`). `org` and
    `admit` (what the request holds) let the term of a shadow past `SHADOW_IDS_BOUND_MAX`
    ids, or of a capped one, apply the same rule in SQL over `loom.label_sets`; without
    `admit` (the sets are not stored in ClickHouse) a term binds the ids the scope holds,
    and a capped shadow serves only those. `held` is what the request holds as the loader
    judged it, kept on either backend: a write's pin guard judges its own label set by it
    (`server.memory.store.conflict_candidates`). `requested` maps a shadow to the open publication
    requests naming the request that it still passes the check of (`RequestedRow`): under
    `admitted`, a read of the live heads (`REQUESTED_TABLES`) lets in the version each one
    names, and no other row of its set. `shadows_unread` says the label sets, or the grant
    of a namespace one names, could not be read, so `shadows` may lack a set the request
    reads: a read serves fewer rows, while a caller that keeps the readable sets past the
    request (an erasure's plan) refuses instead. `items_unchecked` says a set that carries
    items was refused without a check of every item because it was unread or an item's check
    unverified, and `items_past_bound` because a bound on what the request checks left it
    out: a shadow's ids, counted over the sets the scope checks, or the request's item rows,
    which the sets its earlier reads loaded spent too. Either way a read serves fewer rows,
    while a count or a citation that must be whole (the kept count,
    `namespace_labels.citing`) refuses. `removals_unverified` says the removals could not
    be read (a failed read, not `label_removals_max`) or the gate check that holds a lapsed
    entry could not verify, so a row this scope hides may be one the caller reads, and a
    citation refuses it too, and so does a document write or delete, as under
    `summary_unread`, `shadows_unread` and `items_unchecked` (`writes.refuse_unjudged`);
    under `items_past_bound` or a capped shadow, one judges the sets at its addresses by
    their ids instead (`writes.judge_addresses`). `items_judged` maps a shadow to its sets
    that carry items whose every item the loader checked, admitted or refused: a set it
    lacks was checked by no one (a mode that checks no item, a bound, an unverified check,
    a set the loader did not load). `withhold` maps a shadow to the label
    sets of no items its caller reads and the request's audience does not: a search whose
    answer counts reads their rows apart (`withheld_scope`) and counts them under `label`,
    and each read that takes the scope marks its count partial for the audience until one
    has (`namespace_labels._note_taken`). `uncounted` says the audience cut rows no read
    counts: those of a set that carries items, of a capped shadow, or of a shadow with more
    such sets than one term binds (`SHADOW_IDS_BOUND_MAX`), so each read that takes the
    scope reads partial for the audience. `shadows_only` names the targets the condition
    reads through their readable shadows alone, none of their own rows (`shadows_alone`):
    every target for `withheld_scope`, and for a caller each target of a derived shadow a
    read named without its target (`namespace_labels.request_scope`).
    `left_out` holds the documents, each admitted by the caller's check, of the rows the
    scope leaves out, by the key a left-out document is counted by
    (`per_item_scope.left_out_key`): the items of the `own_only` sets that a limit refuses;
    under `own` (`request_mode`) for a request that serves items, the items of the
    `per_item` sets, whose other writers' rows it leaves out; and under `own` and `none` for
    a request that serves no item and counts what it leaves out, the items of every set that
    carries items the check admits, whose other writers' rows, or every row, it leaves out.
    `clamped` names the limits that refuse the first. Each read that takes the scope counts
    them all (`namespace_labels._note_taken`). `platform_access` holds the (org, namespace)
    pairs a platform grant admitted the caller on while the scope was built, its gate's and
    its items' checks, which each read that takes the scope notes for the call
    (`request_work.note_platform_access`), so a request whose first read of the scope kept
    them off notes them where a later one takes it. `withheld` holds the namespaces the
    audience cut while the scope was built, by the reason each is noted under, which each
    read that takes the scope notes for the request (`reach.note_withheld`) as its build
    did; none for a build inside `reach.noted_apart`, whose cuts stay in that block. The
    condition reads none of `lapsed_held`, `shadows_unread`, `items_unchecked`,
    `items_past_bound`, `removals_unverified`, `withhold`, `uncounted`, `loaded`, `kept`,
    `left_out`, `clamped`, `platform_access`, `withheld`, `held` and `items_judged`, so
    `cache_key` leaves them out. `kept` decides one term beside the condition, `unkept_and`,
    which only the statements of a read of memory or of a document at a past time and of the
    list of deleted documents (`knowledge.store.documents.list_deleted`, which also binds
    `kept` itself for a request that reads no set of the shadow) add, and nothing caches
    what those answer (`memory.app.past_time`, `memory.app.changes`,
    `knowledge.app.past_time`; a list, a search and an ask at a past time take none of their
    caches), so no cached answer depends on it. `kept_person_entries` maps a shadow to the
    kept person entries its readable sets carry, those read on the reader's own rows alone
    included, which those sets' ids fix: a read takes the caller's own kept rows only from a
    shadow whose sets hold its entry, or a capped one (`memory.store.sql.own_kept_read`)."""

    targets: tuple[str, ...] | None
    unheld: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    lapsed_held: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    summary_unread: bool = False
    shadows: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    allowed: frozenset[str] = frozenset()
    capped: frozenset[str] = frozenset()
    org: str = ""
    admit: AdmitContext | None = None
    held: AdmitContext | None = None
    shadows_unread: bool = False
    per_item: Mapping[str, frozenset[int]] = field(default_factory=dict)
    items_unchecked: bool = False
    items_past_bound: bool = False
    items_judged: Mapping[str, frozenset[int]] = field(default_factory=dict)
    removals_unverified: bool = False
    uncounted: bool = False
    own_only: Mapping[str, frozenset[int]] = field(default_factory=dict)
    own_actor: str = ""
    kept_person_entries: Mapping[str, frozenset[str]] = field(default_factory=dict)
    loaded: Mapping[str, frozenset[int]] = field(default_factory=dict)
    kept: Mapping[str, frozenset[int]] = field(default_factory=dict)
    left_out: frozenset[tuple[str, str]] = frozenset()
    clamped: frozenset[str] = frozenset()
    requested: Mapping[str, tuple[RequestedRow, ...]] = field(default_factory=dict)
    withhold: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    shadows_only: frozenset[str] = frozenset()
    platform_access: frozenset[tuple[str, str]] = frozenset()
    withheld: tuple[tuple[str, WithheldReason], ...] = ()

    @property
    def narrows(self) -> bool:
        """Whether the condition leaves out rows of the targets themselves, beyond their
        names: a read that ranks from a copy without the label columns (postings) applies
        it to the rows it ranks."""
        return bool(self.unheld) or self.summary_unread or bool(self.shadows_only)

    @property
    def plain(self) -> bool:
        """Whether the condition is the plain namespace filter, so every reader of the
        targets reads the same rows: only then may what one reader was served be kept for
        another."""
        return not (self.narrows or self.shadows or self.capped or self.own_only or self.requested)

    def leaves_out(self, target: str) -> bool:
        """Whether the condition leaves out rows of `target` itself, beyond its name: a
        read through a namespace's clusters, whose probed clusters are the query's nearest
        whatever the reader may see in them, scans it. A derived shadow that is not one
        of the targets always has rows left out: they are kept by label set (`admits`)."""
        if naming.is_shadow(target) and target not in (self.targets or ()):
            return True
        return self.summary_unread or target in self.shadows_only or bool(self.unheld.get(target))

    @property
    def reads_labels(self) -> bool:
        """Whether the condition reads a label column of the row (a removal, or the label
        set of a readable shadow), so it holds of one version of a key and not another: a
        read that applies it merges versions first (`FINAL`). A read that selects those
        columns to test them selects them only then, so a scope with nothing to leave out
        renders the statement the plain filter had. A scope with sets read on the reader's
        own rows (`own_only`) reads the label set wherever a statement renders them."""
        return (
            self.narrows
            or bool(self.own_only)
            or bool(self.requested)
            or bool(_readable_shadows(self, self.targets or (), Rows.ADMITTED))
        )

    @property
    def readable_sets(self) -> Mapping[str, tuple[int, ...]]:
        """Each shadow's label sets a row of it may be read under: `shadows`, with the sets
        read on the reader's own rows alone (`own_only`). What a request notes it may have
        served, for its reply and for the label of what its run writes next."""
        if not self.own_only:
            return self.shadows
        return {
            shadow: tuple(sorted({*self.shadows.get(shadow, ()), *self.own_only.get(shadow, ())}))
            for shadow in {*self.shadows, *self.own_only}
        }

    @property
    def cache_key(self) -> tuple[Any, ...]:
        """The scope as one hashable value, the same whatever order its mappings were built
        in: what a cache of a read's answer keys on beside the read's own arguments, since a
        grant change moves the scope and leaves the rows as they were. Two scopes with one
        key render one condition under one per-item mode. Two that render one condition can
        still differ in key (an `allowed` set the condition does not read), which costs a
        cache entry, never another reader's answer. A shadow judged in SQL (`_shadow_term`)
        binds the org and what the request holds (`admit`, its person entries and its writer
        identity's kept entry too), so both are part of it, and a read under a mode other
        than `admitted` leaves out the sets of `per_item`, so they are part of it too, as
        are the sets read on the reader's own rows (`own_only`) and the requested versions
        (`requested`). So is the mode a read that asks for every row renders under, the
        stricter of the block's ceiling and the rows the request serves (`request_mode`),
        when the scope holds sets of either kind or requested versions, the only rows it
        decides: two requests of one principal can read under different modes. The writer
        an own-row term binds (`own_actor`) is part of it only where a term can bind it,
        beside `own_only` sets or `per_item` sets under `own`, so readers who hold the same
        sets under `admitted` share a key. A caller that caches by the key and reads under a
        narrower `per_item` keys on that as well, and under `own` on `own_actor` too. A
        scope that reads a target's shadow alone (`shadows_only`) ends in a marker, so it
        never shares a key with the scope of the same sets that reads the targets too, and
        names those targets after it unless they are all of them. It holds no set, only
        tuples, strings, numbers, booleans and None, so its JSON is the same in every
        process."""
        mode = request_mode() if self.per_item or self.own_only or self.requested else None
        key: tuple[Any, ...] = (
            self.targets,
            tuple(sorted(self.unheld.items())),
            self.summary_unread,
            tuple(sorted(self.shadows.items())),
            tuple(sorted(self.allowed)),
            tuple(sorted(self.capped)),
            self.org,
            None if self.admit is None else _admit_key(self.admit),
            tuple((s, tuple(sorted(ids))) for s, ids in sorted(self.per_item.items())),
            tuple((s, tuple(sorted(ids))) for s, ids in sorted(self.own_only.items())),
            self.own_actor if self.own_only or mode is Rows.OWN else "",
            mode,
        )
        if self.requested:
            key = (
                *key,
                tuple(
                    (s, tuple(sorted({r.version for r in rows})))
                    for s, rows in sorted(self.requested.items())
                ),
            )
        if not self.shadows_only:
            return key
        alone = tuple(sorted(self.shadows_only))
        if alone == tuple(sorted(self.targets or ())):
            return (*key, "shadows_only")
        return (*key, "shadows_only", alone)

    @property
    def digest(self) -> str:
        """`cache_key` hashed, the same in every process: what a store that every process
        shares keys a read's answer on. A stored answer outlives the build that counted it,
        so a change to what a condition admits under an unchanged key raises the store's
        kind (`mentor.KIND`)."""
        return sha256_value(self.cache_key)


def _admit_key(admit: AdmitContext) -> tuple[Any, ...]:
    """What `_admitted_sql` binds of `admit`, for `LabelScope.cache_key`: its entries and
    its person entries, each sorted, and its writer identity's kept entry."""
    exact, prefix = admit.persons
    return tuple(sorted(admit.allowed)), (tuple(sorted(exact)), prefix), admit.writer_entry


def _column(column: str, alias: str) -> tuple[str, str]:
    """The namespace column and the prefix of the label columns, under `alias`."""
    return (f"{alias}.{column}", f"{alias}.") if alias else (column, "")


def _groups(scope: LabelScope) -> dict[tuple[str, ...], list[str]]:
    """The targets grouped by the entries they leave out, in target order; one group
    with no target for a scope of none, which reads nothing."""
    groups: dict[tuple[str, ...], list[str]] = {}
    for target in scope.targets or ():
        groups.setdefault(tuple(scope.unheld.get(target, ())), []).append(target)
    return groups or {(): []}


def sets_unvouched(scope: LabelScope) -> Literal["unread", "past_bound"] | None:
    """Why `scope` may lack a label set of a shadow its request reads, None when it cannot:
    "unread" when the sets, or the grant of a namespace one names, went unread
    (`shadows_unread`) or a set that carries items was refused with an item check unread
    or unverified (`items_unchecked`); "past_bound" when a bound on what the request
    checks left such a set out (`items_past_bound`). A read under such a scope serves fewer
    rows; a caller whose answer must hold whole refuses (`namespace_labels._cited_scope`),
    and one that keeps what it judges past the request holds more
    (`legal_holds._Counted.narrowed`)."""
    if scope.shadows_unread or scope.items_unchecked:
        return "unread"
    return "past_bound" if scope.items_past_bound else None


def keeps_every_row(scope: LabelScope, target: str, sets: Collection[int] | None = None) -> bool:
    """Whether `scope` keeps every row of `target` and of its derived shadow, decided by
    the label state the scope was built from, never by a row: the removals were read and
    none of the target's lapsed entries is one the request does not hold (an entry whose
    grant could not be verified is one), the shadow's sets were read whole (not capped, no
    set unread) and each one the loader found is read under every mode (in `shadows`,
    carrying no items, none read on the reader's own rows alone), and the target's own rows
    are read. The sets are those the loader found (`loaded`), or `sets`, the shadow's live
    set ids read since, which a set stored after the scope's copy was cached joins. A count
    over every row of the namespace goes to such a caller alone. A request with no caller
    (a worker, auth off) has no reader to hide a row from: its plain scope loads no set and
    reads no shadow row, so it answers True on its copy, and on `sets` only while the
    shadow holds no live set. A row of a set no longer stored is kept from every scope, and
    this does not see it (`reads.shadow_holds_other_sets`)."""
    shadow = naming.shadow_of(target)
    if scope.summary_unread or scope.shadows_unread or target in scope.shadows_only:
        return False
    if scope.unheld.get(target) or shadow in scope.capped or scope.per_item.get(shadow):
        return False
    if scope.own_only.get(shadow):
        return False
    held = scope.loaded.get(shadow, ()) if sets is None else sets
    return set(scope.shadows.get(shadow, ())).issuperset(held)


def reads_plain(scope: LabelScope, target: str) -> bool:
    """Whether `scope` reads `target` as the plain filter does (`LabelScope.plain`), by
    the terms of the target's own name and its derived shadow's: every row of the target
    and none of the shadow. A scope is plain exactly when it reads each of its targets so,
    and a scope over many targets can read some of them so beside others it narrows. A
    figure that a plain read of one target answers from the target's name alone does so
    for each such target of a wider read too."""
    shadow = naming.shadow_of(target)
    if scope.summary_unread or target in scope.shadows_only or target in scope.unheld:
        return False
    return not any(
        shadow in held for held in (scope.shadows, scope.capped, scope.own_only, scope.requested)
    )


def without_shadows(scope: LabelScope) -> LabelScope:
    """`scope` over its targets' own rows: no shadow row is read."""
    return _of_set(scope, 0)


def shadows_alone(scope: LabelScope, targets: Iterable[str] | None = None) -> LabelScope:
    """`scope` over the readable shadows of `targets` (None: every target): no row of one
    of them itself is read (`LabelScope.shadows_only`). The other targets are read as
    `scope` reads them."""
    alone = frozenset(scope.targets or ()) if targets is None else frozenset(targets)
    return replace(scope, shadows_only=scope.shadows_only | alone)


def without_requested(scope: LabelScope) -> LabelScope:
    """`scope` with no version an open publication request lets in (`LabelScope.requested`):
    for a read of the live heads (`REQUESTED_TABLES`) that reports on a namespace's rows or
    reads beside the rows an answer serves (a namespace check, a finding's evidence, a
    code answer's lessons), which a request holder reads as any other reader does."""
    return replace(scope, requested={}) if scope.requested else scope


def with_removals_of(scope: LabelScope, other: LabelScope) -> LabelScope:
    """`scope` that also leaves out each row `other` leaves out by the removal entries it
    carries: an entry either leaves unheld is unheld, while either reads the removals unread
    so does the result, holding only the entries each unread one holds (`allowed`), and the
    result is `removals_unverified` where either is. For a read in one principal's scope of
    rows taken on another's authority, such as the source of a copy rule's run with nobody
    present, which reads as the rule's owner reads too (`copy_rules._evaluate`). Of `other`
    only the removal part is read: the shadows `scope` reads stay as they are."""
    unheld = {
        target: tuple(sorted({*scope.unheld.get(target, ()), *other.unheld.get(target, ())}))
        for target in {*scope.unheld, *other.unheld}
    }
    unread = [s for s in (scope, other) if s.summary_unread]
    allowed = frozenset.intersection(*(s.allowed for s in unread)) if unread else scope.allowed
    return replace(
        scope,
        unheld=unheld,
        summary_unread=bool(unread),
        allowed=allowed,
        removals_unverified=scope.removals_unverified or other.removals_unverified,
    )


def withheld_scope(scope: LabelScope) -> LabelScope:
    """What the request's audience withheld for their label under `scope`: the rows of the
    sets its caller reads and the audience does not (`LabelScope.withhold`), under the same
    removals, and none of a target's own rows, so `namespaces_sql` renders `(namespace =
    <shadow> AND label_set_id IN [...]) OR ...` with the removal term, or `(0)` for none.
    It binds the ids alone: the sets are those the loader read, at most
    `SHADOW_IDS_BOUND_MAX` a shadow. A count reads it and serves none of its rows. An
    org-wide scope (`targets` None) withholds nothing: its withheld scope names no target,
    so it reads no row rather than every namespace."""
    return LabelScope(
        targets=scope.targets or (),
        unheld=scope.unheld,
        summary_unread=scope.summary_unread,
        shadows=scope.withhold,
        allowed=scope.allowed,
        org=scope.org,
        shadows_only=frozenset(scope.targets or ()),
    )


def beside_write(scope: LabelScope, label_set_id: int) -> LabelScope:
    """`scope` over the rows a write of the label set `label_set_id` (0: unlabelled) is
    judged beside: its targets' own rows and, for a labelled write, the shadow rows of its
    own set where the request reads them, less every row that carries a lapsed removal
    entry. A write is never folded into, marked against or refused by a row whose readers
    differ from its own: an unlabelled one reads no shadow row, and a labelled one no row
    of another set, nor a row a publication request lets in. Nor does either read a row
    that carries an entry whose rule lapsed, whether the request holds it
    (`LabelScope.lapsed_held`) or not (`unheld`): another reader of the target is not
    served that row, but is served what the write's verdict leaves. While the removals are
    unread, which entries lapsed is unknown, so it reads no row that carries one."""
    own = _of_set(scope, label_set_id)
    if own.summary_unread:
        return replace(own, allowed=frozenset()) if own.allowed else own
    if not own.lapsed_held:
        return own
    unheld = {
        target: tuple(sorted({*own.unheld.get(target, ()), *own.lapsed_held.get(target, ())}))
        for target in {*own.unheld, *own.lapsed_held}
    }
    return replace(own, unheld=unheld, lapsed_held={})


def _of_set(scope: LabelScope, label_set_id: int) -> LabelScope:
    """`scope` over its targets' own rows and the shadow rows of the label set
    `label_set_id` (0: none) where the request reads them, under the removals `scope`
    applies, and no row a publication request lets in."""
    shadows = {
        shadow: (label_set_id,)
        for shadow, ids in scope.shadows.items()
        if label_set_id and label_set_id in ids
    }
    own_only = _only(scope.own_only, label_set_id)
    if (
        shadows == scope.shadows
        and not scope.capped
        and own_only == scope.own_only
        and not scope.requested
    ):
        return scope
    return replace(
        scope,
        shadows=shadows,
        capped=frozenset(),
        per_item=_only(scope.per_item, label_set_id),
        own_only=own_only,
        requested={},
    )


def _only(sets: Mapping[str, frozenset[int]], label_set_id: int) -> dict[str, frozenset[int]]:
    """Each shadow of `sets` that holds `label_set_id`, with that set alone."""
    return {
        shadow: frozenset({label_set_id})
        for shadow, ids in sets.items()
        if label_set_id and label_set_id in ids
    }


def sql_admitted(scope: LabelScope) -> dict[str, frozenset[str]]:
    """Each capped shadow whose term judges its sets in SQL (`_shadow_term`), with the
    entries the request holds: a row served there carries a set made of them alone,
    whether the loader read that set or not. A bot's form of the person the request reads
    as, held by its prefix, is noted as the person's plain entry, which reads no wider."""
    if scope.admit is None:
        return {}
    return dict.fromkeys(scope.capped, scope.admit.allowed | scope.admit.persons.exact)


class _Render(NamedTuple):
    """How one render treats rows of a target's shadow: the per-item mode it applies, the
    writer column of the table ('' when it names none or no writer is known), the writer
    its own-row terms bind, whether a write's own-writer clause lets in every shadow row
    that writer wrote, and for a table of search documents how its rows name the memory
    row its own-row terms find the writer on (`OWN_ACTOR_KEYS`)."""

    mode: Rows
    writer: str
    actor: str
    write: bool
    keys: DocumentKey | None = None

    @property
    def owns(self) -> bool:
        """Whether the render tells the reader's own rows from the rest."""
        return bool(self.writer or self.keys)


def _render(scope: LabelScope, per_item: Rows, own_actor: str, table: str) -> _Render:
    """The mode a render applies (`_mode`); `own` on a table that names no writer, by a
    column or by the memory row its documents are of, renders as `none`. An own-row term
    binds `own_actor`, or for a read that passes none the request's writer the scope holds
    beside its per-item sets (`LabelScope.own_actor`). An `own` read binds it to its own
    per-item rows alone: the clause that lets a write that revises or deletes rows reach
    every shadow row of its writer is a write's, under the other modes, and only a writer
    passed as `own_actor` takes it."""
    actor = own_actor or scope.own_actor
    writer = OWN_ACTOR_COLUMNS.get(table, "") if actor else ""
    keys = OWN_ACTOR_KEYS.get(table) if actor else None
    mode = _mode(per_item)
    if mode == Rows.OWN and not (writer or keys):
        mode = Rows.NONE
    write = bool(own_actor and writer) and per_item != Rows.OWN
    return _Render(mode, writer, actor, write, keys)


class _Shadow(NamedTuple):
    """One readable shadow under a render: the label sets any row of it is read by, the
    per-item sets read only on the reader's own rows (`own`), and the versions open
    publication requests let in (`versions`)."""

    name: str
    ids: list[int]
    own: list[int]
    versions: tuple[Version, ...] = ()


def _readable_shadows(
    scope: LabelScope, targets: Iterable[str], mode: Rows, owns: bool = False, table: str = ""
) -> list[_Shadow]:
    """Each shadow of `targets` holding a label set the request may read under `mode`,
    with those sets, and each capped one a statement can judge in SQL (`_shadow_term`).
    For a render that `owns` the reader's rows (`_Render.owns`), the sets read on the
    reader's own rows alone (`LabelScope.own_only`) join `own` under any mode but `none`. Under
    `admitted`, a render of the live heads (`REQUESTED_TABLES`) reads the requested
    versions (`requested_versions`)."""
    out = []
    for target in targets:
        shadow = naming.shadow_of(target)
        ids = scope.shadows.get(shadow, ())
        items = scope.per_item.get(shadow, frozenset()) if mode != Rows.ADMITTED else frozenset()
        plain = [i for i in ids if i not in items]
        own = set(items) if mode == Rows.OWN else set()
        if owns and mode != Rows.NONE:
            own |= scope.own_only.get(shadow, frozenset())
        versions = requested_versions(scope, shadow) if reads_requested(mode, table) else ()
        if plain or own or versions or (shadow in scope.capped and scope.admit is not None):
            out.append(_Shadow(shadow, plain, sorted(own), versions))
    return out


def _own_sql(
    scope: LabelScope,
    params: dict[str, Any],
    render: _Render,
    a: str,
    prefix: str,
    names: tuple[str, str],
) -> str:
    """The reader's own rows of the shadow term whose name and ids `names` binds
    (`_shadow_term`), the writer bound under `{prefix}_o`: those whose writer column holds
    it, or on a table of search documents, those whose memory row of the shadow, at its
    current version, the reader wrote under one of the term's own sets (`OWN_ACTOR_KEYS`).
    The memory row is read by its key, so the subquery reads the shadow's rows of those
    sets alone. A loose table's row matches in either spelling of an anonymous user or
    session, and a key's point-write chunk the key's every row of that writer."""
    if render.writer:
        return f"{a}{render.writer} = {{{prefix}_o:String}}"
    assert render.keys is not None  # a render that owns rows names a writer or a key
    shadow, ids = names
    params[f"{prefix}_oo"] = scope.org
    agent, user, session, key = (f"{a}{column}" for column in render.keys.columns)
    row = "agent, user_id, session_id, memory_key"
    if render.keys.loose:
        params[f"{prefix}_op"] = SET_CHUNK_SESSION_PREFIX
        user, session = _dashed(user), _dashed(session)
        row = (
            f"agent, {_dashed('user_id')}, arrayJoin([{_dashed('session_id')},"
            f" concat({{{prefix}_op:String}}, memory_key)]), memory_key"
        )
    return (
        f"({agent}, {user}, {session}, {key}) IN (SELECT {row} FROM loom.memory FINAL"
        f" WHERE org = {{{prefix}_oo:String}} AND namespace = {{{shadow}:String}}"
        f" AND label_set_id IN {{{ids}_k:Array(UInt64)}} AND actor = {{{prefix}_o:String}}"
        " AND tombstoned_at IS NULL)"
    )


def _dashed(column: str) -> str:
    """`column` with '' read as '-', the spelling of an anonymous user or session."""
    return f"if({column} = '', '-', {column})"


def reads_requested(mode: Rows, table: str) -> bool:
    """Whether a render under `mode` of `table` lets in the rows open publication requests
    name: only under `admitted`, so a read that leaves per-item rows out (`none`, `own`)
    or a dry run's conflict check never reaches one, and only on the live heads."""
    return mode == Rows.ADMITTED and table in REQUESTED_TABLES


def requested_versions(scope: LabelScope, shadow: str) -> tuple[Version, ...]:
    """The versions of `shadow`'s requested rows, sorted, once each."""
    return tuple(sorted({r.version for r in scope.requested.get(shadow, ())}))


def namespaces_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "ls",
    shadows_only: bool = False,
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """The whole namespace condition of a read under `scope`, as one parenthesized term
    over `column` (and the label columns beside it under `alias`), each value bound in
    `params` under a name that starts with `prefix`. With nothing to leave out it is the
    plain filter: `namespace = {..}` for one target, `namespace IN {..}` for several, and
    for an org-wide read every name but the reserved ones. It holds a label column only
    where a removal lapsed for the request, a shadow is readable, or the removals were not
    read. Applied where version resolution has already happened (a `FINAL` WHERE, the
    outer level of an `argMax` read), never before it to decide what is served. A find of
    keys ahead of a heads read may take it as a pre-filter (`reads._rows_by_ids`): it
    keeps every key with a version the condition admits, and the heads read judges each
    head again. `shadows_only`: the targets' readable shadows alone, for a read beside one
    of the targets themselves (`0` when none is readable, `reads_shadows`). A write that
    revises or deletes rows of `table` passes its writer as `own_actor`: each target's
    shadow rows that writer wrote are let in too (`OWN_ACTOR_COLUMNS`). `per_item` says
    which rows whose label carries items are let in (`per_item_scope.Rows`). On such a
    table, and on a table of a memory row's search documents (`OWN_ACTOR_KEYS`), a row of
    a set the scope reads on the reader's own rows alone (`LabelScope.own_only`), or under
    `own` of a set that carries items, is let in when the request wrote it, or wrote that
    memory row (`_own_sql`). A target whose shadow alone the scope reads (`shadows_only`
    of `LabelScope`) renders as every target does under `shadows_only`."""
    col, a = _column(column, alias)
    render = _render(scope, per_item, own_actor, table)
    alone = frozenset(scope.targets or ()) if shadows_only else scope.shadows_only
    if scope.targets is None:
        params[f"{prefix}_r"] = naming.RESERVED_NAME_PATTERN
        condition = f"NOT match({col}, {{{prefix}_r:String}})"
        hidden = []
        for i, (target, entries) in enumerate(sorted(scope.unheld.items())):
            params[f"{prefix}_p{i}"], params[f"{prefix}_u{i}"] = target, list(entries)
            hidden.append(
                f"({col} = {{{prefix}_p{i}:String}}"
                f" AND hasAny({a}reach_removed, {{{prefix}_u{i}:Array(String)}}))"
            )
        if hidden:
            condition += f" AND NOT ({' OR '.join(hidden)})"
    else:
        alternatives, slot = [], 0
        for i, (entries, members) in enumerate(_groups(scope).items()):
            names = []
            read = [m for m in members if m not in alone]
            if len(read) == 1:
                params[f"{prefix}_t{i}"] = read[0]
                names.append(f"{col} = {{{prefix}_t{i}:String}}")
            elif read:
                params[f"{prefix}_g{i}"] = read
                names.append(f"{col} IN {{{prefix}_g{i}:Array(String)}}")
            for shadow in _readable_shadows(scope, members, render.mode, render.owns, table):
                term = (f"{prefix}_s{slot}", f"{prefix}_l{slot}")
                own = ""
                if shadow.own:
                    params[f"{prefix}_o"] = render.actor
                    own = _own_sql(scope, params, render, a, prefix, term)
                names.append(_shadow_term(scope, params, col, a, term, shadow, own=own))
                slot += 1
            if not names:
                continue
            part = " OR ".join(names)
            if entries:
                params[f"{prefix}_u{i}"] = list(entries)
                part = (
                    f"(({part}) AND NOT hasAny({a}reach_removed, {{{prefix}_u{i}:Array(String)}}))"
                )
            alternatives.append(part)
        if render.write:
            params[f"{prefix}_o"] = own_actor
            for i, target in enumerate(scope.targets):
                params[f"{prefix}_w{i}"] = naming.shadow_of(target)
                alternatives.append(
                    f"({col} = {{{prefix}_w{i}:String}}"
                    f" AND {a}{render.writer} = {{{prefix}_o:String}})"
                )
        condition = " OR ".join(alternatives) or "0"
    if scope.summary_unread:
        condition = f"({condition}) AND {_unread_sql(scope, params, a, prefix)}"
    return f"({condition})"


def removals_and(
    scope: LabelScope, target: str, params: dict[str, Any], *, prefix: str = "lr"
) -> str:
    """The part of `scope`'s condition that leaves out rows of `target` or its shadow by
    the removal entries they carry, as one `AND …` clause to append to a WHERE ('' when it
    leaves out none), each value bound in `params` under a name that starts with
    `prefix`: for a read that picks those rows by another key, such as a shadow's rows by
    label set, and admits only what `namespaces_sql` would."""
    terms = []
    if entries := scope.unheld.get(target):
        params[f"{prefix}_u"] = list(entries)
        terms.append(f"NOT hasAny(reach_removed, {{{prefix}_u:Array(String)}})")
    if scope.summary_unread:
        terms.append(_unread_sql(scope, params, "", prefix))
    return "".join(f" AND {t}" for t in terms)


def removals_admit(scope: LabelScope, target: str, removed: Collection[str]) -> bool:
    """Whether `scope` keeps a row of `target` or its shadow that carries the removal
    entries `removed`, as `removals_and` judges it in SQL: for a fetched row (`admits`), or
    rows read by another key and judged after the read."""
    unheld = scope.unheld.get(target, ())
    return _held_while_unread(scope, removed) and not any(e in unheld for e in removed)


def _held_while_unread(scope: LabelScope, removed: Collection[str]) -> bool:
    """While the removals are unread, whether every entry of `removed` is one the request
    holds (`allowed`), as `_unread_sql` judges it."""
    return not scope.summary_unread or all(removal_holder(e) in scope.allowed for e in removed)


def shadow_removals_and(
    scope: LabelScope, shadows: Iterable[str], params: dict[str, Any], *, prefix: str = "lr"
) -> str:
    """`removals_and` for a read of several shadows of `scope`'s targets in one statement,
    which tells their rows apart by `namespace`: it leaves out each shadow's rows that
    carry a removal entry of its target the request does not hold, and while the removals
    are unread, as `removals_and` does, every row that carries one it does not hold. The
    entries are looked up by the row's shadow in one term, whatever the number of shadows:
    a term for each shadow costs every row a test of each."""
    unheld = {
        shadow: list(entries)
        for shadow in sorted(set(shadows))
        if (entries := scope.unheld.get(naming.target_of(shadow)))
    }
    terms = []
    if unheld:
        # A shadow with no unheld entries is not in the shadows' array: `indexOf` answers
        # 0, and `arrayElement` answers an empty array for an index out of range.
        params[f"{prefix}_s"], params[f"{prefix}_u"] = list(unheld), list(unheld.values())
        terms.append(
            f"NOT hasAny(reach_removed, arrayElement({{{prefix}_u:Array(Array(String))}},"
            f" indexOf({{{prefix}_s:Array(String)}}, namespace)))"
        )
    if scope.summary_unread:
        terms.append(_unread_sql(scope, params, "", prefix))
    return "".join(f" AND {t}" for t in terms)


def _unread_sql(scope: LabelScope, params: dict[str, Any], a: str, prefix: str) -> str:
    """While the removals are unread, a row is kept only when every entry it carries is
    one the request holds (`allowed`)."""
    unread = f"empty({a}reach_removed)"
    if scope.allowed:
        params[f"{prefix}_a"] = sorted(scope.allowed)
        unread = (
            f"({unread} OR arrayAll(e -> has({{{prefix}_a:Array(String)}},"
            f" replaceRegexpOne(e, '{_RULE_TAIL}', '')), {a}reach_removed))"
        )
    return unread


def _shadow_term(
    scope: LabelScope,
    params: dict[str, Any],
    col: str,
    a: str,
    names: tuple[str, str],
    shadow: _Shadow,
    *,
    own: str = "",
) -> str:
    """One shadow's rows whose label set the request may read, its name and ids bound under
    `names`: the ids as one array, or past `SHADOW_IDS_BOUND_MAX` ids and for a capped
    shadow the shadow's sets that carry no items read in a subquery that keeps those every
    entry of which the request holds (`admit`), which also admits the sets the loader could
    not read, and its checked per-item sets bound beside it, since no statement can run an
    item's check. With `own` (the reader's writer term), the shadow's own-only per-item
    sets are read on the rows that writer wrote. The requested rows are read by their
    (memory id, label set, content hash). The statement needs no decision settings
    for the subquery: the query condition cache keeps no filter that holds a subquery, so
    no run reuses what an earlier one found before the sets changed."""
    shadow_name, ids_name = names
    params[shadow_name] = shadow.name
    ids = shadow.ids
    terms = []
    whole = len(ids) <= SHADOW_IDS_BOUND_MAX and shadow.name not in scope.capped
    if whole or scope.admit is None:
        if ids:
            params[ids_name] = ids
            terms.append(f"{a}label_set_id IN {{{ids_name}:Array(UInt64)}}")
    else:
        params[f"{ids_name}_org"] = scope.org
        rule = _admitted_sql(scope.admit, params, f"{ids_name}_a")
        terms.append(
            f"{a}label_set_id IN (SELECT label_set_id"
            f" FROM loom.label_sets FINAL WHERE org = {{{ids_name}_org:String}}"
            f" AND namespace = {{{shadow_name}:String}} AND removed = 0 AND item_set_id = 0"
            f" AND {rule})"
        )
        checked = scope.per_item.get(shadow.name, frozenset())
        if items := [i for i in ids if i in checked]:
            params[f"{ids_name}_i"] = items
            terms.append(f"{a}label_set_id IN {{{ids_name}_i:Array(UInt64)}}")
    if own:
        params[f"{ids_name}_k"] = shadow.own
        terms.append(f"({a}label_set_id IN {{{ids_name}_k:Array(UInt64)}} AND {own})")
    if shadow.versions:
        params[f"{ids_name}_q"] = list(shadow.versions)
        terms.append(
            f"({a}memory_id, {a}label_set_id, {a}content_sha256)"
            f" IN {{{ids_name}_q:Array(Tuple(UUID, UInt64, FixedString(64)))}}"
        )
    sets = terms[0] if len(terms) == 1 else f"({' OR '.join(terms)})"
    return f"({col} = {{{shadow_name}:String}} AND {sets})"


def _others_writer(exact: Iterable[str], writer: set[str]) -> set[str]:
    """The kept forms of `exact` that are a writer identity's entry other than the
    request's own (`writer`): `entry_admitted` holds none of them."""
    return {k for e in exact if is_writer_entry(k := e + KEPT_SUFFIX)} - writer


def _admitted_sql(ctx: AdmitContext, params: dict[str, Any], name: str) -> str:
    """`set_admitted` over a label set's `input_namespaces`, for `ctx`, each value bound in
    `params` under a name that starts with `name`: every entry a namespace entry `ctx`
    holds, or a person entry it holds exactly or by its bot-form prefix, or the kept form
    of one it holds exactly, or the kept entry of its writer identity."""
    exact = ctx.persons.exact
    writer = {ctx.writer_entry} - {""}
    params[name], params[f"{name}_pe"], params[f"{name}_pp"] = (
        sorted(ctx.allowed),
        # A person read as a writer identity's spelling holds no writer identity's entry.
        sorted(
            {*exact, *(e + KEPT_SUFFIX for e in exact), *writer} - _others_writer(exact, writer)
        ),
        ctx.persons.prefix,
    )
    return (
        f"arrayAll(e -> has({{{name}:Array(String)}}, e) OR has({{{name}_pe:Array(String)}}, e)"
        f" OR ({{{name}_pp:String}} != '' AND startsWith(e, {{{name}_pp:String}})),"
        " input_namespaces)"
    )


def key_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "lk",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """The namespace names alone of `scope`'s condition, the same for every version of a
    key: the targets and their readable shadows (every shadow, for a write's own-writer
    clause), or for an org-wide read every name but the reserved ones. The pruning term of
    a read that resolves versions after its WHERE, and the form for a statement that holds
    no label column."""
    col, _ = _column(column, alias)
    if scope.targets is None:
        params[f"{prefix}_r"] = naming.RESERVED_NAME_PATTERN
        return f"NOT match({col}, {{{prefix}_r:String}})"
    params[names_param(prefix)] = _key_names(scope, own_actor, table, per_item)
    return f"{col} IN {{{names_param(prefix)}:Array(String)}}"


def _key_names(scope: LabelScope, own_actor: str, table: str, per_item: Rows) -> list[str]:
    """The names `key_sql` and `pg_key` bind for a scope of named targets: the targets
    (less those whose shadow alone it reads, `LabelScope.shadows_only`) and their readable
    shadows under `per_item` (`read_names`), or every target's shadow for a write's
    own-writer clause."""
    render = _render(scope, per_item, own_actor, table)
    targets = scope.targets or ()
    names = [t for t in targets if t not in scope.shadows_only]
    if render.write:
        return [*names, *map(naming.shadow_of, targets)]
    shadows = _readable_shadows(scope, targets, render.mode, render.owns, table)
    return [*names, *(shadow.name for shadow in shadows)]


def names_param(prefix: str = "lk") -> str:
    """The parameter `key_sql` binds a scope's list of namespaces under, for a read that
    cuts a long list across statements."""
    return f"{prefix}_n"


def pieces(targets: Iterable[str]) -> Iterator[list[str]]:
    """`targets`, sorted and once each, in pieces whose scope binds each of its lists in
    one ClickHouse form field (`ch_params`). `key_sql` binds a target beside its shadow,
    which the scope may read, so a target counts for both. A read over more targets than
    one piece runs once per piece, under that piece's scope."""
    return ch_params.chunks_multi(sorted(set(targets)), widths=_key_width)


def _key_width(target: str) -> tuple[int]:
    """What `target` and its shadow add to `key_sql`'s list."""
    return (ch_params.rendered_width(target) + ch_params.rendered_width(naming.shadow_of(target)),)


def read_names(scope: LabelScope, per_item: Rows = Rows.ADMITTED, *, table: str = "") -> list[str]:
    """The namespaces a read under a scope of named targets reads rows of: the targets
    (less those whose shadow alone it reads, `LabelScope.shadows_only`) and their readable
    shadows under `per_item`, on `table` as `reads_shadows` reads them. What a statement
    beside the rows binds (their retirements), which carries no label column and so only
    narrows what the rows' condition already admits."""
    targets = scope.targets or ()
    names = [t for t in targets if t not in scope.shadows_only]
    return [*names, *reads_shadows(scope, targets, per_item, table=table)]


def reads_shadows(
    scope: LabelScope, targets: Iterable[str], per_item: Rows = Rows.ADMITTED, *, table: str = ""
) -> list[str]:
    """The shadows of `targets` the request may read a row of under `per_item`, never
    wider than the block's ceiling or the rows the request serves (`_mode`); on a `table`
    that names its writer, or a table of search documents (`OWN_ACTOR_KEYS`), those whose
    sets it reads on the reader's own rows alone too (`LabelScope.own_only`)."""
    render = _render(scope, per_item, "", table)
    shadows = _readable_shadows(scope, targets, render.mode, render.owns, table)
    return [shadow.name for shadow in shadows]


def kept_read(scope: LabelScope, target: str) -> frozenset[int] | None:
    """The kept sets of `target`'s shadow the request reads: a key with a version of one
    may hold two versions the request reads under one identity, its person's kept version
    and the shared one. Those of its readable sets, those it reads on the reader's own
    rows alone (`LabelScope.own_only`) and those of the versions open publication requests
    let in (`requested`) among them, whichever a read's table and mode render. None when
    the shadow's sets were read short (`capped`), so its term may admit a kept set the
    loader did not reach."""
    shadow = naming.shadow_of(target)
    if shadow in scope.capped:
        return None
    read = {
        *scope.shadows.get(shadow, ()),
        *scope.own_only.get(shadow, ()),
        *(r.label_set_id for r in scope.requested.get(shadow, ())),
    }
    return scope.kept.get(shadow, frozenset()).intersection(read)


def unkept_and(
    scope: LabelScope,
    target: str,
    params: dict[str, Any],
    *,
    of: str = "",
    table: str = "",
    name: str = "uk",
) -> str:
    """The `AND` term that leaves out the rows of the kept sets of `target`'s shadow
    (`LabelScope.kept`) that a read of `target` under the request's mode (`request_mode`)
    does not read on `table`, as `namespaces_sql` renders it there: other people's own
    versions of memory keys, or revisions of documents, whose shared ones it reads. A set
    read on the reader's own rows alone (per-item `own`, or `LabelScope.own_only`) on a
    table that names its writer (`OWN_ACTOR_COLUMNS`) is read, so it is not left out: the
    condition judges each of its rows by its writer. A read at a past time applies the
    term where it reads rows by the names alone (after `FINAL`, or in a read without it),
    before it groups a key's versions or finds a document's newest ingestion, so such a
    version or revision decides nothing for this reader among what it groups
    (`memory.store.past_time`, `memory.store.past_time_search`,
    `knowledge.store.past_time`); a read that tests the whole condition on each row
    leaves those rows out already. `of` qualifies the two columns it tests by their table
    or an alias (`memory_versions.` where the statement's select list names an aggregate
    after one of them, as an alias shadows its column); its values are set in `params`
    under names that start with `name` and `_`, so a statement that judges the shadows of
    several targets binds each one's under a name of its own.

    '' when the read names no set of the shadow, which it then reads no row of (`key_sql`);
    a capped shadow whose sets are stored in ClickHouse is read by every request through
    its term's subquery. Otherwise the term is sent whatever the shadow keeps, so whether
    the shadow holds another person's kept set changes no statement and no column it reads,
    only the values it binds and, past one form field of sets, how many parameters bind
    them:

    - a shadow the loader read whole, and a capped one under the Postgres memory authority,
      which keeps the sets in Postgres (no `admit`) and reads only the sets the loader
      read, bind the ids of the loaded kept sets the read does not read, an empty list when
      there are none, in as many parameters as they take, tested with `has`
      (`ch_params.one_of_unfolded`). The loader puts each loaded set the request may read
      in `shadows` (`auth.namespace_labels._readable_sets`), so none of those is bound.
      ClickHouse folds an `IN` over an empty list out of the plan, and the statement then
      reads no `label_set_id`, which the bytes it reads would tell; a list read through a
      subquery would keep the query condition cache from holding the statement's filter,
      so a change read that touches few keys would read its whole range on every run;
    - a capped shadow whose sets are stored in ClickHouse (`admit`) binds no list: a
      subquery of `loom.label_sets` reads the shadow's sets that hold a kept entry and that
      its term (`_shadow_term`) does not read, removed, carrying items, or holding an entry
      the request does not hold (`_admitted_sql`), less the checked per-item sets the term
      binds and the sets it reads on the reader's own rows. It binds no id of another
      person's set. The subquery keeps the condition cache
      from holding the filter of every statement the term is in, those that read the shadow
      by its names alone (`key_sql`) included, so for such a reader a change read reads its
      whole range on every run; for the same reason it needs no decision settings.

    A kept set the term does not name stays among what the read groups and is judged as any
    hidden version or revision is, so it still hides what it decides, which serves less,
    never more: one past a capped shadow's cut under the Postgres memory authority; on a
    shadow loaded whole, one stored since the copy the scope was built from was loaded,
    until the org's label-set watermark moves or the copy's TTL passes; and on a shadow
    loaded whole or a capped one under the Postgres memory authority, a removed kept set,
    which the loader does not load, where the subquery of a capped shadow under ClickHouse
    leaves it out."""
    render = _render(scope, Rows.ADMITTED, "", table)
    read = _readable_shadows(scope, [target], render.mode, render.owns, table)
    if not read:
        return ""
    shadow = read[0]
    params[f"{name}_shadow"] = shadow.name
    if shadow.name in scope.capped and scope.admit is not None:
        checked = scope.per_item.get(shadow.name, frozenset())
        params[f"{name}_org"], params[f"{name}_p"], params[f"{name}_k"] = (
            scope.org,
            PERSON_ENTRY_PREFIX,
            KEPT_SUFFIX,
        )
        params[f"{name}_i"] = sorted({i for i in shadow.ids if i in checked}.union(shadow.own))
        rule = _admitted_sql(scope.admit, params, f"{name}_a")
        sets = (
            f"{of}label_set_id IN (SELECT label_set_id FROM loom.label_sets FINAL"
            f" WHERE org = {{{name}_org:String}} AND namespace = {{{name}_shadow:String}}"
            f" AND arrayExists(e -> startsWith(e, {{{name}_p:String}})"
            f" AND endsWith(e, {{{name}_k:String}}),"
            f" input_namespaces) AND NOT (removed = 0 AND item_set_id = 0 AND {rule})"
            f" AND label_set_id NOT IN {{{name}_i:Array(UInt64)}})"
        )
    else:
        sets, bound = ch_params.one_of_unfolded(
            f"{of}label_set_id", sorted(_kept_unread(scope, shadow)), f"{name}_sets", of="UInt64"
        )
        params |= bound
    return f" AND NOT ({of}namespace = {{{name}_shadow:String}} AND {sets})"


def _kept_unread(scope: LabelScope, shadow: _Shadow) -> frozenset[int]:
    """The loaded kept sets of `shadow` that its render does not read."""
    return scope.kept.get(shadow.name, frozenset()).difference(shadow.ids, shadow.own)


def kept_unread(scope: LabelScope, target: str, *, table: str = "") -> frozenset[int] | None:
    """The kept sets of `target`'s shadow that `unkept_and` binds on `table`: the loaded kept
    sets a read of `target` under the request's mode does not read, an empty set when there
    are none. None when the read names no set of the shadow, and so none of its rows. Under
    the Postgres memory authority, which holds no `admit`, these are the sets its term
    leaves out, a capped shadow's included; a capped shadow whose sets are stored in
    ClickHouse is judged by the term's subquery instead, past the sets the loader read."""
    render = _render(scope, Rows.ADMITTED, "", table)
    read = _readable_shadows(scope, [target], render.mode, render.owns, table)
    return _kept_unread(scope, read[0]) if read else None


# A place in a statement for `scope`'s condition (`fill`): `/*label*/` for the whole
# condition and `/*key*/` for the names alone, each optionally over an alias (`/*label:m*/`);
# `/*newest_label*/` for the label columns of an argMax read's newest version (by `version`,
# or by the column after a colon), `/*newest_writer*/` for its writer (`NEWEST_WRITER`), and
# `/*label_columns*/` for the columns themselves. A place named like one of them that `fill`
# does not render (`/*<name>_label*/`, `/*newest_<name>*/`) is its statement's own
# filler's, to render before `fill`: left in, it would stay a comment, and the statement
# would fail to parse or read past the condition.
_PLACE: Final = re.compile(r"/\*(label_columns|newest_\w+|\w+_label|label|key)(?::(\w+))?\*/")
_FILLED: Final = frozenset({"label_columns", "newest_label", "newest_writer", "label", "key"})
# What ends or nests a `HAVING` clause, and the place of the whole condition
# (`_havings_testing_label`).
_HAVING_TOKENS: Final = re.compile(r"[()]|/\*label(?::\w+)?\*/|\b(?:SELECT|WHERE|UNION)\b")


def _havings_testing_label(sql: str) -> int:
    """The `HAVING` clauses of `sql` that test the whole condition (`/*label*/`) in their
    own clause, which a closing parenthesis, or a `SELECT`, `WHERE` or `UNION` of its own
    level, ends: each an argMax read that resolves each group's newest version first."""
    count = 0
    for having in re.finditer(r"\bHAVING\b", sql):
        depth = 0
        for token in _HAVING_TOKENS.finditer(sql, having.end()):
            if token[0] == "(":
                depth += 1
            elif token[0] == ")":
                depth -= 1
                if depth < 0:
                    break
            elif token[0].startswith("/*label"):
                count += 1
                break
            elif depth == 0:
                break
    return count


def _tests_writer(scope: LabelScope, per_item: Rows, table: str) -> bool:
    """Whether `scope`'s condition on `table`, under `per_item`, tests the writer column:
    a target's readable shadow holds sets read on the reader's own rows (`_Shadow.own`). A
    read passes no writer of its own, so no write's own-writer clause applies."""
    render = _render(scope, per_item, "", table)
    if not render.writer or scope.targets is None:
        return False
    shadows = _readable_shadows(scope, scope.targets, render.mode, render.owns, table)
    return any(shadow.own for shadow in shadows)


def fill(
    sql: str,
    scope: LabelScope,
    params: dict[str, Any],
    *,
    per_item: Rows = Rows.ADMITTED,
    table: str = "",
) -> str:
    """`sql` with `scope`'s condition in each of its places, every value bound in `params`:
    the whole condition (`namespaces_sql`) at `/*label*/`, where versions are resolved (the
    `WHERE` after `FINAL`, the outer level or `HAVING` of an `argMax` read, each row of an
    append-only table), and the names alone (`key_sql`) at `/*key*/`, before that or on a
    table that holds no label column. `/*label:m*/` and `/*key:m*/` render over the alias
    `m`. A select list whose outer level or `HAVING` tests the condition carries the label
    columns it tests only while the condition reads them (`reads_labels`), so a scope with
    nothing to leave out selects none: `/*newest_label*/` adds each group's newest version
    of them (`newest_label`; `/*newest_label:newest*/` orders by `newest`),
    `/*newest_writer*/` the writer of the newest version (`NEWEST_WRITER`) on a `table`
    that names its writer (`OWN_ACTOR_COLUMNS`), only while an own-row term of the
    condition tests it in the `HAVING` (`_tests_writer`), and `/*label_columns*/` the
    columns of the row itself. The last two take no column or alias: a place that names
    one raises ValueError, as do `/*newest_writer*/` on a table that names no writer, a
    place named like these that `fill` does not render (`_PLACE`), and a statement on a
    table that names its writer with fewer `/*newest_writer*/` places than `HAVING` clauses
    that test `/*label*/` (`_havings_testing_label`), where an own-row term would test a
    column a group does not hold. `table` renders both places as `namespaces_sql` does."""
    if table in OWN_ACTOR_COLUMNS and sql.count("/*newest_writer*/") < _havings_testing_label(sql):
        raise ValueError("each HAVING that tests /*label*/ selects /*newest_writer*/ beside it")
    rendered: dict[str, str] = {}

    def term(place: re.Match[str]) -> str:
        if place[0] not in rendered:
            kind, arg = place[1], place[2] or ""
            if kind not in _FILLED:
                raise ValueError(f"{place[0]}: a place its statement's own filler renders")
            if kind == "label_columns" and arg:
                raise ValueError(f"{place[0]}: the row's own label columns take no alias")
            if kind == "newest_writer" and (arg or table not in OWN_ACTOR_COLUMNS):
                raise ValueError(f"{place[0]}: no column, on a table that names its writer")
            if kind in ("label", "key"):
                render = namespaces_sql if kind == "label" else key_sql
                rendered[place[0]] = render(
                    scope, params, alias=arg, per_item=per_item, table=table
                )
            elif not scope.reads_labels:
                rendered[place[0]] = ""
            elif kind == "newest_label":
                rendered[place[0]] = f", {newest_label(arg or 'version')}"
            elif kind == "newest_writer":
                writer = _tests_writer(scope, per_item, table)
                rendered[place[0]] = f", {NEWEST_WRITER}" if writer else ""
            else:
                rendered[place[0]] = f", {', '.join(DEPENDENT_COLUMNS)}"
        return rendered[place[0]]

    return _PLACE.sub(term, sql)


def pg_namespaces(
    scope: LabelScope,
    bind: Callable[[Any], str],
    *,
    column: str = "namespace",
    row: str = "row",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`namespaces_sql` for Postgres, over a head whose label fields sit in the `jsonb`
    column `row`, or with `row` '' in columns of their own (`reach_removed text[]`, and
    `label_set_id bigint` holding the id signed, `set_ids.pg_int64`): `bind` binds each
    value and returns its placeholder. A row with no removal field reads as one that
    carries none. `own_actor`, `table` and `per_item` render as `namespaces_sql` renders
    them, and so does a target whose shadow alone it reads (`LabelScope.shadows_only`); a
    requested version binds its memory id as `uuid`, the column's type."""
    col, a = _column(column, alias)
    render = _render(scope, per_item, own_actor, table)
    writer = render.writer
    if row:
        removed = f"({a}{row}->'reach_removed')"
        count, elements = f"jsonb_array_length({removed})", f"jsonb_array_elements_text({removed})"
    else:
        removed = f"{a}reach_removed"
        count, elements = f"cardinality({removed})", f"unnest({removed})"

    def field(name: str) -> str:
        return f"{a}{row}->>'{name}'" if row else f"{a}{name}"

    def carries(entries: Iterable[str]) -> str:
        if row:
            return f"coalesce({removed} ?| {bind(list(entries))}::text[], false)"
        return f"({removed} && {bind(list(entries))}::text[])"

    def in_sets(ids: list[int]) -> str:
        if row:
            return f"({field('label_set_id')})::numeric = ANY({bind(ids)}::numeric[])"
        return f"{field('label_set_id')} = ANY({bind([pg_int64(i) for i in ids])}::bigint[])"

    def in_versions(versions: Sequence[Version]) -> str:
        ids = bind([UUID(m) for m, _, _ in versions])
        shas = bind([c for _, _, c in versions])
        if row:
            sets = bind([i for _, i, _ in versions])
            return (
                f"({a}memory_id, ({field('label_set_id')})::numeric, {a}content_sha256) IN"
                f" (SELECT * FROM unnest({ids}::uuid[], {sets}::numeric[], {shas}::text[]))"
            )
        sets = bind([pg_int64(i) for _, i, _ in versions])
        return (
            f"({a}memory_id, {field('label_set_id')}, {a}content_sha256) IN"
            f" (SELECT * FROM unnest({ids}::uuid[], {sets}::bigint[], {shas}::text[]))"
        )

    if scope.targets is None:
        condition = f"{col} !~ {bind(naming.RESERVED_NAME_PATTERN)}::text"
        hidden = [
            f"({col} = {bind(target)}::text AND {carries(entries)})"
            for target, entries in sorted(scope.unheld.items())
        ]
        if hidden:
            condition += f" AND NOT ({' OR '.join(hidden)})"
    else:
        alternatives = []
        for entries, members in _groups(scope).items():
            read = [m for m in members if m not in scope.shadows_only]
            names = [f"{col} = ANY({bind(read)}::text[])"] if read else []
            for shadow in _readable_shadows(scope, members, render.mode, bool(writer), table):
                if shadow.ids:
                    names.append(f"({col} = {bind(shadow.name)}::text AND {in_sets(shadow.ids)})")
                if shadow.versions:
                    names.append(
                        f"({col} = {bind(shadow.name)}::text AND {in_versions(shadow.versions)})"
                    )
                # A table that names no writer column serves none of the reader's own rows.
                if shadow.own and writer:
                    names.append(
                        f"({col} = {bind(shadow.name)}::text AND {in_sets(shadow.own)}"
                        f" AND {field(writer)} = {bind(render.actor)}::text)"
                    )
            if not names:
                continue
            part = " OR ".join(names)
            if entries:
                part = f"(({part}) AND NOT {carries(entries)})"
            alternatives.append(part)
        if render.write:
            shadows = [naming.shadow_of(t) for t in scope.targets]
            alternatives.append(
                f"({col} = ANY({bind(shadows)}::text[])"
                f" AND {field(writer)} = {bind(own_actor)}::text)"
            )
        condition = " OR ".join(alternatives) or "FALSE"
    if scope.summary_unread:
        condition = f"({condition}) AND {_pg_unread(scope, bind, count, elements)}"
    return f"({condition})"


def pg_shadow_removals_and(
    scope: LabelScope, shadows: Iterable[str], bind: Callable[[Any], str]
) -> str:
    """`shadow_removals_and` for Postgres, over heads whose label fields sit in the `jsonb`
    column `row`: `bind` binds each value and returns its placeholder."""
    removed = "(row->'reach_removed')"
    terms = [
        f"NOT (namespace = {bind(shadow)}::text"
        f" AND coalesce({removed} ?| {bind(list(entries))}::text[], false))"
        for shadow in sorted(set(shadows))
        if (entries := scope.unheld.get(naming.target_of(shadow)))
    ]
    if scope.summary_unread:
        count, elements = f"jsonb_array_length({removed})", f"jsonb_array_elements_text({removed})"
        terms.append(_pg_unread(scope, bind, count, elements))
    return "".join(f" AND {t}" for t in terms)


def _pg_unread(scope: LabelScope, bind: Callable[[Any], str], count: str, elements: str) -> str:
    """`_unread_sql` for Postgres, over a row's removal entries as their `count` and their
    `elements`."""
    unread = f"coalesce({count}, 0) = 0"
    if scope.allowed:
        unread = (
            f"({unread} OR NOT EXISTS (SELECT 1 FROM {elements}"
            f" AS e(v) WHERE NOT (regexp_replace(e.v, '{_RULE_TAIL}', '')"
            f" = ANY({bind(sorted(scope.allowed))}::text[]))))"
        )
    return unread


def pg_key(
    scope: LabelScope,
    bind: Callable[[Any], str],
    *,
    column: str = "namespace",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`key_sql` for Postgres, `bind` binding each value and returning its placeholder: the
    namespace names alone, for a read that judges each head it fetched by its label fields
    (`admits`)."""
    col, _ = _column(column, alias)
    if scope.targets is None:
        return f"{col} !~ {bind(naming.RESERVED_NAME_PATTERN)}::text"
    return f"{col} = ANY({bind(_key_names(scope, own_actor, table, per_item))}::text[])"


def pg_namespaces_with_key(
    scope: LabelScope, bind: Callable[[Any], str], *, table: str = ""
) -> str:
    """`pg_namespaces` over a head's `row`, ANDed with the names alone (`pg_key`), both
    rendered for one `table`: for a read of exact keys. The condition, with a readable
    shadow, holds the namespace only inside an OR of a term per name, which Postgres does
    not make the bound of a key's index lookup; the names, a term of their own, make each
    key one lookup per name. They hold every name the condition admits, so the rows are
    the condition's."""
    condition = pg_namespaces(scope, bind, table=table)
    return f"({pg_key(scope, bind, table=table)} AND {condition})"


def admits(
    row: object,
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> bool:
    """Whether `scope`'s condition keeps `row`, one row already fetched (a mapping, or an
    object with the columns as attributes): its namespace is a target (for an org-wide
    read, any name but a reserved one) or a readable shadow of one, and it carries no
    entry the request leaves out. A shadow row is readable when the scope holds its label
    set, or, where the shadow's term judges its sets in SQL (`_shadow_term`), when the
    request holds every entry of the row's `input_namespaces` as the term does and its set
    carries no items; a row that carries no entries there (a dependent row) needs its set
    held. With `own_actor` and `table`, a target's shadow row that writer wrote is kept
    too, and `per_item` keeps the rows whose label carries items, as `namespaces_sql`
    keeps them, a row of a set read on the reader's own rows alone included, and a
    requested row by its version (`row_version`). No row of a target whose shadow alone
    the scope reads (`LabelScope.shadows_only`) is kept."""
    get = _getter(row)
    namespace = str(get("namespace", "") or "")
    target = naming.target_of(namespace)
    removed = [str(e) for e in get("reach_removed", ()) or ()]
    if scope.targets is None:
        if naming.is_reserved_name(namespace):
            return False
    elif namespace in scope.shadows_only:
        return False
    elif namespace not in scope.targets:
        # Past the targets only a target's shadow: any other name is its own target.
        if target not in scope.targets:
            return False
        render = _render(scope, per_item, own_actor, table)
        mine = bool(render.writer) and str(get(render.writer, "") or "") == render.actor
        if render.write and mine:
            # The writer's own row, whatever label set it carries: as in the statement's
            # own-row term, only the unread removals' part applies to it.
            return _held_while_unread(scope, removed)
        label = int(get("label_set_id", 0) or 0)
        own_only = render.mode != Rows.NONE and label in scope.own_only.get(namespace, ())
        requested = reads_requested(render.mode, table) and row_version(row) in requested_versions(
            scope, namespace
        )
        if not ((mine and own_only) or requested or _shadow_admits(get, namespace, scope)):
            return False
        if render.mode != Rows.ADMITTED and label in scope.per_item.get(namespace, ()):
            if not (render.mode == Rows.OWN and mine):
                return False
    return removals_admit(scope, target, removed)


def _shadow_admits(get: Callable[..., Any], shadow: str, scope: LabelScope) -> bool:
    """Whether a fetched row of `shadow` is of a label set the scope reads (`admits`). A
    set the term judges in SQL carries no items: its id is that of its entries alone
    (`label_identity`)."""
    ids = scope.shadows.get(shadow, ())
    label = int(get("label_set_id", 0) or 0)
    if label in ids:
        return True
    if scope.admit is None or (len(ids) <= SHADOW_IDS_BOUND_MAX and shadow not in scope.capped):
        return False  # the term binds the ids alone
    entries = [str(e) for e in get("input_namespaces", ()) or ()]
    carries_none = label == label_identity(entries, 0)
    return bool(entries) and carries_none and set_admitted(entries, scope.admit)


def foreign_per_item(row: object, scope: LabelScope, own_actor: str) -> bool:
    """Whether `row`, a row a read serves under `scope`, is per-item content another
    principal wrote: a row of a target's shadow, written by an actor other than
    `own_actor`, whose label set carries items (`LabelScope.per_item`) or whose label
    holds a person's kept entry (`holds_kept`)."""
    get = _getter(row)
    namespace = str(get("namespace", "") or "")
    if not naming.is_shadow(namespace) or str(get("actor", "") or "") == own_actor:
        return False
    label = int(get("label_set_id", 0) or 0)
    if label in scope.per_item.get(namespace, ()):
        return True
    return holds_kept(str(e) for e in get("input_namespaces", ()) or ())


def judged_rows[R](
    rows: Sequence[R], *, deleted_column: str, version_column: str = "version"
) -> list[R]:
    """The rows `admits` judges one key or address by, of its newest row under each name
    it is held under (`naming.key_names`), each a mapping of column to value or an object
    with the columns as attributes: its live rows, those with no stamp in
    `deleted_column`, else its newest deleted one by `version_column`, the later in `rows`
    of two at one version. A tombstone carries the label of the row it replaced, so a row
    deleted or moved stays hidden from a caller who could not read it, and a live row under
    the other name outranks it."""
    live = [row for row in rows if _getter(row)(deleted_column, None) is None]
    return live or sorted(rows, key=lambda row: int(_getter(row)(version_column, 0)))[-1:]


def decides(row: object, scope: LabelScope) -> bool:
    """Whether `row` takes part in judging its key or address under `scope` where a read
    answers from deleted rows too: every row but a person's kept version `scope` does not
    admit (`holds_kept` over its entries), which decides nothing. So every other reader
    judges the key by the shared row as when no one kept a version, and learns nothing of
    the kept one."""
    return admits(row, scope) or not holds_kept(_getter(row)("input_namespaces", None) or ())


def admitted_judged[R](
    rows: Sequence[R], scope: LabelScope, *, deleted_column: str = "superseded_at"
) -> list[R]:
    """Of `rows`, a key's or address's newest row under each name it is held under, the
    rows it is judged by (`judged_rows`) that `scope` admits. Empty when `scope` admits
    none of them, which answers as a key or address that holds nothing: a tombstone a live
    or newer row under the other name outranks is admitted for no reader, whatever label
    that row carries. A read that answers from deleted rows passes only the rows that
    decide (`decides`)."""
    judged = judged_rows(rows, deleted_column=deleted_column)
    return [row for row in judged if admits(row, scope)]


def present(namespace: str) -> str:
    """The namespace a reply names for a row served from `namespace`: its target, never
    its shadow."""
    return naming.target_of(namespace)


# What a shadow named as a namespace inside text does not follow: a character a namespace
# name may hold, which makes it part of a longer name, or a `/`, which makes it a segment
# of a key, a URI or a path. And a character that would carry a name on past its suffix.
_NAME_CHAR: Final = r"[A-Za-z0-9_.~/-]"
_NAME_GOES_ON: Final = r"[A-Za-z0-9_-]"
# The fields that hold what a row's writer wrote, sent as stored: its text (a memory value,
# a document's text, title and description) and the clips of it a reply carries (a search
# hit's excerpt or narrowed span, a chunk's heading breadcrumb), and the identifiers it
# chose, by the end of their names (a memory key, a source URI, a path, a tag).
STORED_TEXT_FIELDS: Final = frozenset(
    {"value", "content", "title", "description", "content_excerpt", "excerpt", "span", "section"}
)
STORED_ID_SUFFIXES: Final = ("key", "keys", "uri", "uris", "path", "paths", "tags")


def present_answer(answer: Any, shadows: Collection[str]) -> Any:
    """`answer` (a model, mapping, list or value) as a reply sends it once the request served
    rows of `shadows`: every value or mapping key that names one of them names its target
    instead, and so does every mention inside a text the server composed (the namespace of
    a `memory:` or `knowledge:` reference, a rendered line), but not one inside a key or a
    URI (`_NAME_CHAR`). What a writer wrote is sent as stored (`_as_stored`). The values a
    mapping keyed by namespace held under a target and its shadow are merged (`_merged`).
    Only the containers that change are copied; the stored rows the server keeps are not
    touched, so the read's record and its receipts keep the shadow."""
    named = sorted(s for s in shadows if naming.is_shadow(s))
    if not named:
        return answer
    alternatives = "|".join(re.escape(naming.target_of(s)) for s in named)
    mention = re.compile(
        f"(?<!{_NAME_CHAR})({alternatives}){re.escape(naming.SHADOW_SUFFIX)}(?!{_NAME_GOES_ON})"
    )

    def text(value: str) -> str:
        return mention.sub(r"\1", value) if naming.SHADOW_SUFFIX in value else value

    def field_value(name: Any, value: Any) -> Any:
        return value if _as_stored(name, value) else walk(value)

    def keyed(value: Mapping[Any, Any]) -> Any:
        out: dict[Any, Any] = {}
        changed = False
        for k, v in value.items():
            key = text(k) if isinstance(k, str) else k
            new = field_value(k, v)
            changed = changed or key != k or new is not v
            if key not in out:
                out[key] = new
            elif key == k:  # the target's own entry, met after its shadow's
                out[key] = _merged(new, out[key])
            else:
                out[key] = _merged(out[key], new)
        return out if changed else value

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return text(value)
        if isinstance(value, BaseModel):
            changed = {}
            for name in type(value).model_fields:
                old = getattr(value, name)
                new = field_value(name, old)
                if new is not old:
                    changed[name] = new
            return value.model_copy(update=changed) if changed else value
        if isinstance(value, Mapping):
            return keyed(value)
        if isinstance(value, (list, tuple)):
            parts = [walk(v) for v in value]
            if all(n is o for n, o in zip(parts, value, strict=True)):
                return value
            if hasattr(value, "_fields"):  # a named tuple
                return type(value)(*parts)
            return tuple(parts) if isinstance(value, tuple) else parts
        return value

    return walk(answer)


def _as_stored(name: Any, value: Any) -> bool:
    """Whether `value`, under the field `name`, is what a row's writer wrote: any value of
    a field of `STORED_TEXT_FIELDS`, whatever its shape (a memory's value is any JSON), and
    a text, or a list of texts, of a field whose name ends in one of `STORED_ID_SUFFIXES`."""
    if not isinstance(name, str):
        return False
    if name in STORED_TEXT_FIELDS:
        return True
    if not name.endswith(STORED_ID_SUFFIXES):
        return False
    texts = value if isinstance(value, (list, tuple)) else (value,)
    return all(isinstance(v, str) for v in texts)


def _merged(target: Any, shadow: Any) -> Any:
    """The one value a reply keeps under a key a target and its shadow both held: counts
    added, flags joined, lists joined in order, mappings merged key by key; for any other
    pair (two times, two texts) the target's value, or the shadow's where the target holds
    none."""
    if isinstance(target, bool) and isinstance(shadow, bool):
        return target or shadow
    if type(target) is int and type(shadow) is int:
        return target + shadow
    if isinstance(target, (list, tuple)) and isinstance(shadow, (list, tuple)):
        return [*target, *shadow]
    if isinstance(target, Mapping) and isinstance(shadow, Mapping):
        out = dict(target)
        for k, v in shadow.items():
            out[k] = _merged(out[k], v) if k in out else v
        return out
    return shadow if target is None else target


# The request binding: the platform installs the loader at boot, with the check of
# whether an org may hold a row not every reader of its namespace reads.
Loader = Callable[[str, tuple[str, ...] | None], Awaitable[LabelScope]]
LabelsPossible = Callable[[str], Awaitable[bool]]
_loader: Loader | None = None
_labels_possible: LabelsPossible | None = None


async def _every_org(org: str) -> bool:
    """The check that comes with a loader installed without one: every org may hold a
    labelled row, so every read that would ask holds its figures back."""
    return True


def install(loader: Loader, labels_possible: LabelsPossible = _every_org) -> None:
    """Set the loader every `scope` call of this process asks, and the check
    `may_hold_labelled_rows` asks, which the platform passes
    (`namespace_labels.install`)."""
    global _loader, _labels_possible
    _loader, _labels_possible = loader, labels_possible


# The loader of a write no request carries, bound by `judged_as`; None elsewhere.
_judged: ContextVar[Loader | None] = ContextVar("loom_label_judged", default=None)


def scoped() -> bool:
    """Whether `scope` answers through a loader here: the installed one, or the one
    `judged_as` binds, in the workers child too. A read whose label scope was never
    loaded is refused where it does, so it cannot take the plain filter by omission."""
    return _loader is not None or _judged.get() is not None


def judging() -> bool:
    """Whether a `judged_as` binding answers `scope` here: the block is a write that runs in
    no request, judged as no principal, so a guard hides from it each row that scope leaves
    out, as from a request that cannot read the row."""
    return _judged.get() is not None


@contextmanager
def judged_as(loader: Loader | None) -> Iterator[None]:
    """Every `scope` of the block answers through `loader`, ahead of the installed loader
    and in a process with none (the workers child, the CLI), for a write that runs in no
    request: a queued extraction's replay, the observe worker's distillation, the curator's
    dry run of a drafted answer, `reflection_distill`'s contrast reflection and an instance
    transfer's import are judged in the scope of no principal
    (`namespace_labels.unattended_loader`), which reads only the rows every reader of the
    namespace reads, and so are the weekly reminder's counts, whose inbox's readers are not
    known. None binds nothing, so the block reads as any other."""
    if loader is None:
        yield
        return
    bound = _judged.set(loader)
    try:
        yield
    finally:
        _judged.reset(bound)


# The loader a write no request carries judges its peers in, bound by `peers_judged_as`;
# None elsewhere.
_peers: ContextVar[Loader | None] = ContextVar("loom_label_peers", default=None)


@contextmanager
def peers_judged_as(loader: Loader | None) -> Iterator[None]:
    """A write that runs in no request and rewrites rows it reads, held to their hash,
    judges its peers through `loader`, the scope of no principal
    (`namespace_labels.unattended_loader`): every read of the block marked
    `judging_peers` answers through it, and every other read, of the write's own rows
    among them, as it would outside. `judged_as` cannot bind such a write: its own row
    would read as missing when it carries a removal entry whose rule lapsed. None binds
    nothing."""
    if loader is None:
        yield
        return
    bound = _peers.set(loader)
    try:
        yield
    finally:
        _peers.reset(bound)


@contextmanager
def judging_peers() -> Iterator[None]:
    """The block reads a write's peers: the rows under other keys it may merge into, be
    stored as a duplicate of, be refused by, flag in conflict or refine, the other rows of
    its key, a pinned row of its key under another agent, user or session, the rows a
    restored row was a duplicate of or in conflict with, and the frozen decisions the
    extractor weighs a candidate against. Inside `peers_judged_as`, every `scope` of the
    block answers through its loader, as inside `judged_as`, and `judging` is true;
    elsewhere the block reads as any other."""
    with judged_as(_peers.get()):
        yield


async def may_hold_labelled_rows(org: str) -> bool:
    """Whether a row of `org` may be one that not every reader of its namespace reads, as
    the installed check answers it (True when it cannot read the org's label state). In a
    process with none installed, which has no loader either, False outside `judged_as`,
    where every read takes the plain filter and no row is hidden from any reader, and True
    inside it, where the bound loader may hide one, as `_every_org` answers."""
    if _labels_possible is not None:
        return await _labels_possible(org)
    return _judged.get() is not None


def readiness_check() -> readiness.CheckResult:
    """A process that serves requests has its loader: without one, every read would take
    the plain namespace filter and serve rows whose removal lapsed."""
    return readiness.result(_loader is not None, "the label scope loader is not installed")


async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
    """The current request's scope over `targets` (None: every namespace of `org`). For a
    caller, the installed loader reads a derived shadow's own name among them as the scope
    of its target, of the shadow's rows alone unless the target is named too
    (`namespace_labels.request_scope`). Inside `judged_as`, and in a `judging_peers` block
    inside `peers_judged_as`, the scope its loader answers; the plain namespace filter when
    no loader is installed."""
    key = None if targets is None else tuple(sorted(set(targets)))
    if (judged := _judged.get()) is not None:
        return await judged(org, key)
    if _loader is None:
        return LabelScope(targets=key)
    return await _loader(org, key)


# Set inside `unnoted_scope`: the loader notes none of what the scope it answers lets in.
_unnoted: ContextVar[bool] = ContextVar("loom_label_scope_unnoted", default=False)


async def unnoted_scope(org: str, targets: Iterable[str] | None) -> LabelScope:
    """`scope(org, targets)` for a check that serves no row, such as a wait for publication
    (`pg_validation.caller_scope`): the loader notes none of what the scope lets in
    (`noting`), no shadow on the reply and no platform grant on the call's audit rows, which
    stay those of the reads that serve rows, each of which notes them when it takes the
    scope. The gate checks a load makes still note what they note for the request, such as
    the namespaces the audience cut."""
    token = _unnoted.set(True)
    try:
        return await scope(org, targets)
    finally:
        _unnoted.reset(token)


def noting() -> bool:
    """Whether the loader notes what the scope it answers lets in: not inside
    `unnoted_scope`."""
    return not _unnoted.get()


async def _current(org: str, targets: Iterable[str] | None, requested: bool) -> LabelScope:
    """`scope(org, targets)`, with no requested version (`without_requested`) when
    `requested` is False."""
    current = await scope(org, targets)
    return current if requested else without_requested(current)


def every_row(*namespaces: str) -> LabelScope:
    """The plain filter of `namespaces`, which leaves out no row of them: what a write reads
    of the rows it decides on, whatever its caller may read, so each rewrite carries the
    row's label columns into its versions and no row is skipped, written over blind or left
    out of a refusal or scrub; and what a read takes where no loader is installed. A read
    that serves rows takes the request's `scope`. Every function that calls it is listed
    with its reason beside the label scope check's exemptions."""
    return LabelScope(targets=tuple(sorted(set(namespaces))))


async def admits_row(org: str, namespace: str, row: object) -> bool:
    """`admits` of `row`, one row a keyed read of `namespace` fetched, under the current
    request's `scope(org, [namespace])`."""
    return admits(row, await scope(org, [namespace]))


async def kept_rows[R](org: str, namespace: str, rows: Iterable[R]) -> list[R]:
    """Those of `rows`, fetched by a keyed read of `namespace`, that `admits` keeps under
    the current request's `scope(org, [namespace])`."""
    held = await scope(org, [namespace])
    return [row for row in rows if admits(row, held)]


async def hides(org: str, namespace: str, row: object) -> bool:
    """Whether `admits_row` leaves out `row`, a row of `namespace` that a write read
    whatever its caller may read; False for no row (None). A read answers such a row as
    missing, so a refusal over it names none of its content, and of the row at most the id
    a write that lands above it answers too."""
    return row is not None and not await admits_row(org, namespace, row)


async def where(
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "ls",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
    requested: bool = True,
) -> str:
    """`namespaces_sql` of the current request's `scope(org, targets)`; with `requested`
    False, of that scope with no requested version (`without_requested`)."""
    current = await _current(org, targets, requested)
    return namespaces_sql(
        current,
        params,
        column=column,
        alias=alias,
        prefix=prefix,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


async def where_stored(
    params: dict[str, Any],
    *,
    org: str,
    stored: Iterable[str],
    table: str = "",
    requested: bool = True,
) -> str:
    """`where` for a read of rows at the names they are stored under (`stored`), such as a
    page's addresses: the scope of those names' targets (`naming.target_of`), each read
    with its readable shadow whichever of the two names the addresses hold. The stored
    names bind the read's addresses alone."""
    return await where(
        params,
        org=org,
        targets={naming.target_of(n) for n in stored},
        table=table,
        requested=requested,
    )


async def terms(
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    alias: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
    requested: bool = True,
) -> tuple[str, str]:
    """The whole condition and the names alone of the current request's `scope(org,
    targets)`, as `fill` renders them at `/*label*/` and `/*key*/`: the first
    (`namespaces_sql`) for the labelled rows a statement reads where versions are resolved,
    the second (`key_sql`) for a step before version resolution or a table beside them that
    holds no label column (a ledger, a projection, a link table). `table` renders both as
    `namespaces_sql` does, and `requested` False renders them with no requested version
    (`without_requested`)."""
    current = await _current(org, targets, requested)
    return (
        namespaces_sql(current, params, column=column, alias=alias, table=table, per_item=per_item),
        key_sql(current, params, column=column, alias=alias, table=table, per_item=per_item),
    )


async def filled(
    sql: str,
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    per_item: Rows = Rows.ADMITTED,
    table: str = "",
    requested: bool = True,
) -> str:
    """`fill` of the current request's `scope(org, targets)`; `requested` False fills it with
    no requested version (`without_requested`), as `terms` renders it."""
    return fill(
        sql, await _current(org, targets, requested), params, per_item=per_item, table=table
    )


async def where_pg(
    args: list[Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    row: str = "row",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
    requested: bool = True,
) -> str:
    """`pg_namespaces` of the current request's `scope(org, targets)`, each value appended
    to `args` and named by its `$n`; with `requested` False, of that scope with no
    requested version (`without_requested`), as `where` renders it."""
    current = await _current(org, targets, requested)
    return pg_namespaces(
        current,
        binder(args),
        column=column,
        row=row,
        alias=alias,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


def binder(args: list[Any]) -> Callable[[Any], str]:
    """The `bind` of `pg_namespaces` for a statement whose values are `args`: it appends
    each value and names it by its `$n`."""

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    return bind


# --- Content tables that carry no label column, each with its reason ---------------------

_PROMOTED = (
    "a promoted copy of a memory row: promotion copies no row that carries a label or a "
    "removal, so no copy holds derived content"
)
_INDEX_COPY = (
    "a graph index copy of base rows: each candidate is read again on its base row, whose "
    "read applies the label condition, and no shadow is indexed"
)
_CLUSTERED_COPY = (
    "a coded copy of base rows that a clustered read proposes keys from: each candidate is "
    "read again on its base row, whose read applies the label condition"
)
_DERIVED_FROM_ITEM = (
    "derived from the items it points at or describes; a reader is checked on those items"
)
_CODE = (
    "the code index of a repository and what code ops derive from it: written from the "
    "repository's files and history and read under the repository's own access"
)
_KEYS_OF_ROWS = (
    "keys and identifiers of the rows it points at, no text; a read through it is checked "
    "on those rows"
)
_LEDGER = (
    "a record of calls, runs, jobs and their outcomes for audit, quotas and operators; no "
    "search or fetch serves it as content"
)
_OPERATOR_COPY = "an operator's copy of an org's rows for transfer or restore; no request reads it"
_REPLAY = "a stored answer, replayed only to the caller whose call made it"
_CACHE = "a cache keyed by its input, served only to a call in the same namespace with that input"
_PIPELINE = (
    "derived by Loom's own pipelines (extraction, consolidation, the entity graph, word "
    "statistics) from rows of its own namespace, and read in that namespace"
)
_ENTITY_SUGGESTIONS = (
    "pairs of entity addresses the suggestion pass proposes to a namespace's admins, with "
    "their evidence, derived from its entity records and from the links of its own items "
    "that carry no label set and no removal entry, which every reader of it reads whatever "
    "grants or settings change later"
)
_OWN_CORRECTIONS = (
    "a person's corrections of their own sessions, recorded by the session capture: one "
    "line each of what was wrong and what to do instead, the turn they typed, and the key "
    "and hash of a memory the session was served; an offer is served to its author alone, "
    "at every include_per_item value and after the author leaves an item's list, as only a "
    "capture no per-item read attributes records them, and it stores its own rows for "
    "every reader, and an event to its author and the namespace's admins"
)
_CAPTURE_TURNS = (
    "the turns a capture stores, beside the facts it stores: a capture that per-item reads "
    "attribute stores them in the target's derived shadow only beside a fact it stores "
    "there, under the user that fact is stored under, where a read serves them only through "
    "the links of a memory it serves; a read that serves a session's turns reads the "
    "namespace alone, the check of who may delete a session counts one only for its writer "
    "and an admin, and an erasure or the chunk repair finds them by session or id, and an "
    "erasure of a name the label of those facts names through the links of the facts it "
    "takes and the raw-turn chunks it reaches"
)
_LABEL_COPY = (
    "a copy of each document's newest label columns, read only to judge the held rows of "
    "the document by the head it copies; no read serves its rows"
)
_DOCUMENT_PART = (
    "part of a document's stored form (bytes, parses, anchors, links, marks, held values, "
    "tables), written with the document and read through it"
)
_DRAFT = (
    "an agent's held edit of a document, read through the document it is held over; each "
    "version holds the label its author's write computed in the head columns "
    "(`HEAD_COLUMNS`), with their names and types, which its reads judge it by beside the "
    "document's (`drafts.label_served`), its publish stores on the document, the label "
    "upkeep counts and an erasure of a label namespace reaches (`steps_labels.reached_drafts`)"
)
_SOURCE_STATE = (
    "a source's sync state (listings, statistics, members, presenters, uploads, pushes), "
    "written by its sync from the upstream or by a person's present"
)
_CONFIG = (
    "the registry and configuration of namespaces, sources, grants, rules, live "
    "registrations and composite reads, which an admin, the operator's configuration or "
    "the sync writes"
)
_ADMIN_TEXT = (
    "text a namespace's writers or admins write about it (guides, schema checks, suites, "
    "corrections, reviews, learnings); no write stores a read of another namespace there"
)
_REVIEW_QUEUE = (
    "candidates a namespace's admins review: what its writers' sessions propose, the "
    "definitions a model drafts from a gap's questions or from an upstream query log, the "
    "live operations proposed from proven query shapes, and the answers the curator drafts "
    "from shared documents that carry no label set and no removal, each answer served "
    "where the request reads the document it cites"
)
_TASKS = (
    "work items agents hand one another in a namespace, listed to its members as tasks; no "
    "search or fetch serves them as content"
)
_IDENTITY = "who a person is and what they consented to: identifiers, no content"
_ENTITY_RECORD = (
    "the identity records of a namespace's entity kinds, written only by the source that "
    "owns each key (a catalogue or an identity stream) from its upstream"
)
_LABEL_STATE = (
    "the label entries of the label sets, their item sets and the removal records: "
    "namespace names, subjects, item addresses and rules, read only to decide a label"
)
_PUBLICATION_REQUESTS = (
    "the version of a kept row a publication request names (its id, label set and content "
    "hash), its target and the people it names: no content, read only to admit those people "
    "to that version"
)
_RUN_READS = (
    "the namespaces each run read and the people it read as or for: names and subjects, "
    "no content, read only to label the run's writes"
)
_ANSWER_FEEDBACK = (
    "an assistant answer's record and its labels: the answer's hash, the names and item "
    "keys of the namespaces it read, and each labeler's own note; never served as content, "
    "and a namespace erasure deletes every row that names the namespace"
)
_DECISION_SAMPLE = (
    "a namespace's decision sample tasks: each task's rule, its items named by address, "
    "revision and memory key, its labellers' claims, labels and adjudications (spans, "
    "pointers and dates) and its report's figures, never an item's text; a reply names an "
    "item only when the reader's label condition admits its document or the reader's "
    "access list admits its copy at its exact address"
)
_MINING_STATE = (
    "a document's mining state: its address, the revision to mine and where its mining "
    "stands, never its text or its writer; only the mining worker fetches a row, and a "
    "reply carries counts (a source's by state, a pass's held for a channel's notice), a "
    "source's last mining time and newest reason code, and the namespace of a namespace's "
    "uploads its reader's scope admits, never a row or an address"
)
_CAPTURE_WAITING = (
    "a capture waiting to land in loom.memory, its row and that row's label columns kept "
    "whole; no search or fetch serves it, only its landing reads it"
)

_CHANGE_ASKS = (
    "an agent's ask to change a memory, stored in the memory's namespace and served only "
    "with that memory's head, under the label of what its asker read, kept in the label "
    "columns, which a reader's label scope must admit for each ask of a change "
    "(`change_requests._served`)"
)

_CONTENT_THROUGH_HEAD = (
    "a content shard's rows of a document, served only through a join with the document's "
    "head (`CONTENT_HEAD_TABLES`), which carries the label"
)
_CONTENT_EPISODES = (
    "a content shard's mark episodes, served only through a join with the document's head "
    "(`CONTENT_HEAD_TABLES`), a derived shadow's only where the reader's label condition "
    "admits the label columns each carries, those of the version it describes"
)
_CONTENT_NO_DOCUMENT = (
    "a content shard's derived rows of no document (term counts, list centres, access "
    "bitmaps), which a read uses only to rank or withhold the heads it checks"
)

UNLABELLED_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.shared": _PROMOTED,
        "loom.shared_versions": _PROMOTED,
        "loom.chunk_vectors": _INDEX_COPY,
        "loom.chunk_vectors_2": _INDEX_COPY,
        "loom.chunk_vectors_3": _INDEX_COPY,
        "loom.chunk_vectors_4": _INDEX_COPY,
        "loom.memory_vectors": _INDEX_COPY,
        # A build's copies before it moves them into the index table; no search reads them.
        "loom.chunk_vectors_staging": _INDEX_COPY,
        "loom.memory_vectors_staging": _INDEX_COPY,
        # Each vector class's graph table and the staging table its build fills.
        **dict.fromkeys(
            (
                "loom.code_hnsw",
                "loom.code_hnsw_staging",
                "loom.conversations_hnsw",
                "loom.conversations_hnsw_staging",
                "loom.entities_hnsw",
                "loom.entities_hnsw_staging",
                "loom.tracker_hnsw",
                "loom.tracker_hnsw_staging",
                "loom.other_hnsw",
                "loom.other_hnsw_staging",
            ),
            _INDEX_COPY,
        ),
        "loom.memory_chunk_vectors": _INDEX_COPY,
        "loom.memory_chunk_vectors_staging": _INDEX_COPY,
        "loom.content_batch_logs": (
            "a content writer's batches, read only by a writer that takes a bucket, to close "
            "the epoch before its own: no reply carries one, and its rows are served only from "
            "the shard, through heads that carry their label sets"
        ),
        "loom.content_org_lists": (
            "an org's IVF lists over its content namespaces: each list's sums of its members' "
            "vectors and the tree above them, which a whole-org search routes a query by; a "
            "read takes list ids from them and serves none, and its rows are served only from "
            "the shards, through heads that carry their label sets"
        ),
        "loom.memory_ivf": _CLUSTERED_COPY,
        "loom.memory_chunk_ivf": _CLUSTERED_COPY,
        "loom.vector_centroids": (
            "the cluster centres a vector read routes a query by, each the mean of a cluster "
            "of one namespace's coded copy (`loom.chunk_ivf`): a read takes cluster ids from "
            "them and serves none"
        ),
        "loom.vector_access_sets": (
            "each distinct access list among an access mirror's documents, the hashes of "
            "its access keys and its copy rows: a mirror's read takes set ids from them to "
            "narrow its key ranges, serves none, and the per-row access check decides every "
            "row"
        ),
        **dict.fromkeys(
            (
                "loom.address_alias_owners",
                "loom.document_facet_items",
            ),
            _DERIVED_FROM_ITEM,
        ),
        **dict.fromkeys(
            (
                "loom.code_answers",
                "loom.code_call_sites_unresolved",
                "loom.code_caller_guards",
                "loom.code_chunks",
                "loom.code_chunks_prefix",
                "loom.code_context_packs",
                "loom.code_contract_facets",
                "loom.code_coverage_files",
                "loom.code_coverage_watches",
                "loom.code_doc_stats",
                "loom.code_edges",
                "loom.code_files",
                "loom.code_gh_items",
                "loom.code_index_state",
                "loom.code_ingest_refusals",
                "loom.code_paths_batches",
                "loom.code_paths_parts",
                "loom.code_pr_decision_reads",
                "loom.code_pr_history",
                "loom.code_pr_reviews",
                "loom.code_registrations",
                "loom.code_repair_done",
                "loom.code_review_briefs",
                "loom.code_scip_batches",
                "loom.code_scip_parts",
                "loom.code_summaries",
                "loom.code_symbol_ids",
                "loom.code_symbol_names",
                "loom.code_symbol_stats",
                "loom.code_symbols",
                "loom.code_term_df",
                "loom.code_term_freq",
                "loom.code_test_facets",
                "loom.code_test_map",
                "loom.code_unit_risk",
                "loom.code_unit_signal",
                "loom.ontology_code_refs",
            ),
            _CODE,
        ),
        **dict.fromkeys(
            (
                "loom.decision_rederivations",
                "loom.memory_code_link_queue",
                "loom.memory_event_refs",
                "loom.memory_instruction_refs",
                "loom.memory_belief_sources",
                "loom.memory_chunk_sources",
                "loom.operator_edges",
                "loom.speaker_outside_rows",
            ),
            _KEYS_OF_ROWS,
        ),
        **dict.fromkeys(
            (
                "loom.agent_events",
                "loom.agent_events_private",
                "loom.agent_run_claims",
                "loom.agent_runs",
                "loom.agent_spend_hourly",
                "loom.citation_credits",
                "loom.code_hook_events",
                "loom.code_run_links",
                "loom.code_search_outcome",
                "loom.code_search_trace",
                "loom.compliance_exports",
                "loom.consolidation_runs",
                "loom.delete_version_checks",
                "loom.document_mark_events",
                "loom.erasure_hold_waits",
                "loom.events",
                "loom.knowledge_ingest_cancels",
                "loom.knowledge_ingestions",
                "loom.memory_copy_rule_runs",
                "loom.memory_drops",
                "loom.memory_exposures",
                "loom.memory_extraction_queue",
                "loom.memory_projection_failures",
                "loom.memory_suggestion_jobs",
                "loom.memory_usage_events",
                "loom.memory_webhook_outbox",
                "loom.procedure_runs",
                "loom.read_receipts",
                "loom.read_receipts_private",
                "loom.run_checks",
                "loom.run_intents",
                "loom.run_state",
                "loom.search_misses",
                "loom.search_trace_log",
                "loom.session_outcomes_by_user",
                "loom.stewardship_events",
                "loom.subject_last_seen",
                "loom.task_events",
            ),
            _LEDGER,
        ),
        "loom.tasks": _TASKS,
        "loom.capture_inbox": _CAPTURE_WAITING,
        **dict.fromkeys(
            (
                "loom.instance_transfers",
                "loom.instance_transfer_parts",
                "loom.instance_transfer_orgs",
            ),
            _OPERATOR_COPY,
        ),
        "loom.idempotency": _REPLAY,
        "loom.live_handles": _REPLAY,
        **dict.fromkeys(
            (
                "loom.llm_response_cache",
                "loom.embedding_cache",
                "loom.code_commit_cache",
                "loom.code_search_memo",
                "loom.memory_ask_precedents",
            ),
            _CACHE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_term_freq",
                "loom.chunk_terms",
                "loom.content_term_stats",
                "loom.conversation_states",
                "loom.decision_proposals",
                "loom.discussion_turns",
                "loom.knowledge_gaps",
                "loom.memory_categories",
                "loom.memory_doc_stats",
                "loom.memory_folds",
                "loom.memory_record_conflicts",
                "loom.memory_reinforcement",
                "loom.memory_spelling_freq",
                "loom.memory_suggestion_rejections",
                "loom.memory_suggestions",
                "loom.memory_term_freq",
                "loom.query_nodes",
                "loom.session_brief_marks",
                "loom.session_term_freq",
            ),
            _PIPELINE,
        ),
        "loom.entity_pairs": _ENTITY_SUGGESTIONS,
        "loom.memory_user_corrections": _OWN_CORRECTIONS,
        "loom.memory_change_requests": _CHANGE_ASKS,
        # Each document's newest row of `loom.documents`, its label columns among them, which
        # its view copies: only the held rows' label term reads it, to judge a held row by
        # the row it copies, and no read serves a row of it.
        "loom.document_label_heads": _LABEL_COPY,
        "loom.memory_evidence": _CAPTURE_TURNS,
        **dict.fromkeys(
            (
                "loom.blob_uploads",
                "loom.context_blobs",
                "loom.dataset_rows",
                "loom.datasets",
                "loom.document_blobs",
                "loom.document_open_marks",
                "loom.document_parses",
                "loom.knowledge_held_items",
            ),
            _DOCUMENT_PART,
        ),
        "loom.document_drafts": _DRAFT,
        **dict.fromkeys(
            (
                "loom.knowledge_group_members",
                "loom.knowledge_mirrors",
                "loom.knowledge_source_changes",
                "loom.knowledge_source_kept_items",
                "loom.knowledge_source_listings",
                "loom.knowledge_source_passes",
                "loom.knowledge_presenter_listing",
                "loom.knowledge_presenter_sets",
                "loom.knowledge_source_presenters",
                "loom.knowledge_source_push",
                "loom.knowledge_source_stats",
                "loom.knowledge_source_unread",
                "loom.knowledge_uploads",
                "loom.knowledge_source_archive_imports",
                "loom.knowledge_catalog_index",
            ),
            _SOURCE_STATE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_vector_state",
                "loom.code_repo_audience",
                "loom.collections",
                "loom.document_rules",
                "loom.knowledge_composites",
                "loom.knowledge_source_cards",
                "loom.knowledge_source_controls",
                "loom.knowledge_source_rules",
                "loom.knowledge_sources",
                "loom.legal_holds",
                "loom.live_sources",
                "loom.live_specs",
                "loom.memory_copy_rules",
                "loom.memory_vector_state",
                "loom.code_vector_state",
                "loom.conversations_vector_state",
                "loom.entities_vector_state",
                "loom.tracker_vector_state",
                "loom.other_vector_state",
                "loom.namespace_grants",
                "loom.namespace_invites",
                "loom.namespaces",
                "loom.query_history_sources",
                "loom.conflict_allowlist",
                "loom.speaker_suppressions",
            ),
            _CONFIG,
        ),
        **dict.fromkeys(
            (
                "loom.corrections",
                "loom.decision_reviews",
                "loom.knowledge_schema_checks",
                "loom.knowledge_suite_drafts",
                "loom.knowledge_suite_results",
                "loom.knowledge_suites",
                "loom.learnings_supporters",
                "loom.namespace_guides",
            ),
            _ADMIN_TEXT,
        ),
        "loom.learnings_queue": _REVIEW_QUEUE,
        "loom.skill_reviews": (
            "a reviewer's approval of one skill revision: its name, revision and file hash, "
            "the reviewer and the time, no text; read only for a revision the skill's own "
            "read served, which applies the label condition"
        ),
        **dict.fromkeys(
            (
                "loom.connected_accounts",
                "loom.delegation_consents",
                "loom.person_aliases",
                "loom.principal_groups",
            ),
            _IDENTITY,
        ),
        "loom.entity_records": _ENTITY_RECORD,
        "loom.label_sets": _LABEL_STATE,
        "loom.label_item_sets": _LABEL_STATE,
        "loom.label_removals": _LABEL_STATE,
        "loom.publication_requests": _PUBLICATION_REQUESTS,
        "loom.label_items_gone": (
            "the label sets of a shadow whose items left Loom: namespace names and set ids, "
            "no content, read only to list them for the people who may delete their rows"
        ),
        "loom.run_reads": _RUN_READS,
        "loom.answer_feedback": _ANSWER_FEEDBACK,
        "loom.decision_strata": _DECISION_SAMPLE,
        "loom.decision_mining": _MINING_STATE,
        **dict.fromkeys(
            (
                "content.segments",
                "content.document_blobs",
                "content.postings",
                "content.pair_postings",
                "content.chunk_terms",
                "content.vectors",
                "content.vector_codes",
                "content.vector_codes_org",
                "content.access_groups",
                "content.access_members",
                "content.sync_entries",
                "content.held_keys",
                "content.datasets",
                "content.dataset_rows",
                "content.discussion_turns",
                "content.document_parses",
                "content.document_anchors",
                "content.document_facets",
                "content.document_facet_items",
                "content.document_links",
                "content.document_link_targets",
                "content.document_mark_events",
                "content.document_open_marks",
                "content.item_derivations",
                "content.knowledge_held_items",
                "content.item_links",
                "content.item_link_ends",
                "content.address_aliases",
                "content.address_alias_owners",
                "content.link_audit_labels",
            ),
            _CONTENT_THROUGH_HEAD,
        ),
        "content.document_marks": _CONTENT_EPISODES,
        **dict.fromkeys(
            (
                "content.term_df",
                "content.term_changes",
                "content.vector_centres",
                "content.access_principal_groups",
            ),
            _CONTENT_NO_DOCUMENT,
        ),
    }
)
