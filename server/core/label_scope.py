"""Which tables carry the label columns, and the columns themselves (docs/architecture/labels.md).

A row written from reads of other namespaces is stored in its target's derived shadow
(`naming.shadow_of`) with the label entries it needs a reader to hold. A head table carries
the four head columns; a dependent table, whose rows a read takes without their head (chunks,
embeddings), carries the label set id and the removals. Every content table the erasure census
knows is one of the two or is listed in `UNLABELLED_TABLES` with the reason it needs neither
(`tests/unit/test_label_table_census.py`).

`memory.set`, `memory.pin` and `knowledge.upsert` store a labelled write in its target's
shadow with the label columns (`server/memory/app/labels.py`); a copy rule's copy computes
its own from the row it copies; every other version write carries the columns from the row
it replaces, so a row keeps its label through rewrites.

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
`per_item_ceiling`, says whether it lets those rows in.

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
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, cast, get_args

from pydantic import BaseModel

from server.core import collection_tree, naming, readiness, set_ids
from server.core.principals import EVERYONE, PUBLIC

# The migration that adds the columns and the label state tables
# (schemas/migrations/332_label_state.sql). A default label is written only once every live
# build reads it: this build answers a namespace that has one as missing.
LABEL_READER_MIGRATION: Final = 332
# The migration that records which namespaces each run read (schemas/migrations/358_run_reads.sql),
# and the label-write gate: reads are recorded, and a write is labelled from them, only once
# every live build runs it. Every build at or above it reads every labelled table through
# this module.
LABEL_MIGRATION: Final = 358
# The migration that adds the label columns to the derived tables that carry removals
# (schemas/migrations/376_derived_label_columns.sql). A derivation writes them, and derives
# from a row that carries removals, only once every live build runs it: an older build's
# rewrite of a derived row drops the columns.
DERIVED_LABEL_MIGRATION: Final = 376
# The migration that adds the interned item sets (schemas/migrations/377_label_item_sets.sql).
# Every build at or above it runs each item's check before it serves a row whose label set
# carries items; no such row is written before every live build runs it.
PER_ITEM_LABEL_MIGRATION: Final = 377
# The migration that records per-item reads (schemas/migrations/400_run_read_items.sql): a
# read records the mirrored items it serves once every live build runs it, and a bot is
# declared to keep contexts apart only then.
PER_ITEM_MIGRATION: Final = 400
# The write gate of per-item rows (schemas/migrations/402_per_item_write_gate.sql): a write
# drawn from per-item reads is stored with its items only once every live build runs it,
# since every build at or above it keeps a row's items on each write over that row.
PER_ITEM_WRITE_MIGRATION: Final = 402
# The migration that gives task rows, task events and run board rows their line
# (schemas/migrations/409_task_per_item.sql): a task outcome or run board line carries an
# item once every live build serves a kept line's placeholder and leaves out a refused one.
LINE_PER_ITEM_MIGRATION: Final = 409
# The migration that gives task rows and events their readers
# (schemas/migrations/410_question_readers.sql): a question, or its answer, carries an item
# once every live build reads a question's line and readers.
QUESTION_READERS_MIGRATION: Final = 410
# What every reader but its holder reads in place of a kept task or run board line's text.
KEPT_PRIVATE_TEXT: Final = "kept private by its author"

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
# The tables whose rows a read takes without their head.
DEPENDENT_TABLES: Final = frozenset(
    {
        "loom.chunks",
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.conversation_embeddings",
        "loom.memory_record_fields",
    }
)
# How a derived table keeps a labelled row's content from a reader outside its label:
# `resolves_source`, it serves a row only with the source rows it came from, read under
# the label scope; `carries_removals`, it holds text of its own and carries the removals
# of its sources (`DEPENDENT_COLUMNS_DDL`), read through `where`. A derivation never reads
# a shadow row (`labels.derivable`), so a derived row's `label_set_id` stays 0.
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
        # (`graph_support`), and the extractor reads no shadow row.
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
        # Served with its decision, a loom.memory row read under the scope.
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
    }
)
# The derived tables that carry `label_set_id` and `reach_removed`.
CARRYING_DERIVED: Final = frozenset(t for t, r in DERIVED_TABLES.items() if r == "carries_removals")
# A table that holds every version of a head table carries the head columns too.
LABELLED_HISTORY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.memory_versions": "loom.memory",
        "loom.memory_record_versions": "loom.memory_records",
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
# The tables whose rows carry their writer, by the column that names it. A write that
# revises or deletes a row (never a read) passes its writer as `own_actor`, so the writer
# of a shadow row it can no longer read may still revise or delete it.
OWN_ACTOR_COLUMNS: Final[Mapping[str, str]] = MappingProxyType({"loom.memory": "actor"})
# What starts a person entry of a label, as against a namespace entry.
PERSON_ENTRY_PREFIX: Final = "user:"
# What ends a kept person entry, `user:<P>#kept`: a write kept for its person, which reads
# as `user:<P>` does.
KEPT_SUFFIX: Final = "#kept"


def is_person_entry(entry: str) -> bool:
    """Whether a label entry names a person ('user:<subject>') rather than a namespace."""
    return entry.startswith(PERSON_ENTRY_PREFIX)


def kept_entry(person: str) -> str:
    """The kept person entry of `person`, lower-cased: `user:<p>#kept`."""
    return f"{PERSON_ENTRY_PREFIX}{person.lower()}{KEPT_SUFFIX}"


def is_kept_entry(entry: str) -> bool:
    """Whether a label entry is a kept person entry (`user:<P>#kept`)."""
    return is_person_entry(entry) and entry.endswith(KEPT_SUFFIX)


# The writer identities a kept entry names in place of a person, for a write whose writer
# has none: a bot's family (`bot:<family>`), a token alone (`tok:<jti>`), or a sign-in
# session that reads as nobody (`ses:<sid>`).
_WRITER_IDENTITIES: Final = ("bot:", "tok:", "ses:")


def is_writer_entry(entry: str) -> bool:
    """Whether a label entry is the kept entry of a writer identity
    (`user:bot:<family>#kept`, `user:tok:<jti>#kept`, `user:ses:<sid>#kept`), read by that
    writer identity alone (`entry_admitted`)."""
    return is_kept_entry(entry) and person_of(entry).startswith(_WRITER_IDENTITIES)


def person_of(entry: str) -> str:
    """The person a person entry names, lower-cased: `<p>` of `user:<P>`, its bot form
    `user:<P>/<bot>` and its kept form `user:<P>#kept`."""
    return (
        entry.removeprefix(PERSON_ENTRY_PREFIX).removesuffix(KEPT_SUFFIX).partition("/")[0].lower()
    )


def entry_namespace(entry: str) -> str:
    """The namespace of a label entry (`<namespace>` of `<namespace>#<incarnation>`); a
    person entry whole."""
    if is_person_entry(entry):
        return entry
    head, sep, _ = entry.rpartition("#")
    return head if sep else entry


# The label columns of a group's newest version, each under its column's name: a read that
# resolves versions with argMax tests the label condition (`namespaces_sql`) in its HAVING,
# where these names stand for the aggregates.
NEWEST_LABEL: Final = (
    "argMax(reach_removed, version) AS reach_removed, argMax(label_set_id, version) AS label_set_id"
)


def head_defaults() -> dict[str, Any]:
    """`HEAD_COLUMNS` as a new row stores them: fresh lists, never shared."""
    return {c: list(v) if isinstance(v, tuple) else v for c, v in HEAD_COLUMNS.items()}


def dependent_defaults() -> dict[str, Any]:
    """`DEPENDENT_COLUMNS` as a new row stores them: fresh lists, never shared."""
    return {c: list(v) if isinstance(v, tuple) else v for c, v in DEPENDENT_COLUMNS.items()}


def carried(
    row: Mapping[str, Any] | Any, columns: Mapping[str, Any] = HEAD_COLUMNS
) -> dict[str, Any]:
    """The label `columns` of `row`, the row a write replaces or the head a dependent row is
    built from (a mapping or an object with those attributes), each as it is stored: a
    column the row lacks takes its default."""
    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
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
    """A removal as a row carries it (`<namespace>#<incarnation>:<rule>`) as its parts;
    None for text of another shape."""
    holder, _, rule = entry.rpartition(":")
    namespace, _, incarnation = holder.rpartition("#")
    if namespace and incarnation.isdigit() and rule in _RULES:
        return namespace, int(incarnation), cast("RemovalRule", rule)
    return None


@dataclass(frozen=True, slots=True)
class GrantFacts:
    """What holds now for one target's removals: its default label, whether the public
    reaches it, each removed namespace's incarnation (absent: 0), the removed namespaces
    granted to the public and to everyone in the org (org-readable code included), and
    which of the latter are org-readable code."""

    target: str
    default_label: frozenset[str] = frozenset()
    public_reachable: bool = False
    incarnations: Mapping[str, int] = field(default_factory=dict)
    granted_public: frozenset[str] = frozenset()
    granted_everyone: frozenset[str] = frozenset()
    org_readable: frozenset[str] = frozenset()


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


def _public(p: Primitives) -> frozenset[str]:
    """What the public reaches by a grant of its own: a collection granted to it (never its
    children) and a repository whose audience grants name it."""
    return p.public_direct | p.audience_public


def grant_facts(target: str, names: Iterable[str], p: Primitives) -> GrantFacts:
    """What holds now for `target`'s removals of `names` under `p`. A collection is granted
    to everyone when it or an ancestor holds the grant; org-readable code counts as
    granted to everyone too. The public reaches the target by a grant of its own, or as a
    working namespace whose whole default label the public reaches."""
    wanted = sorted(set(names))
    public = _public(p)
    org_readable = p.org_readable.intersection(wanted)
    everyone = {
        n
        for n in wanted
        if any(a in p.everyone_direct for a in collection_tree.lineage(p.parent, n))
    }
    label = p.default_label.get(target, ())
    reachable = target in public or (
        target in p.working_for and bool(label) and public.issuperset(label)
    )
    return GrantFacts(
        target=target,
        default_label=frozenset(label),
        public_reachable=reachable,
        incarnations=MappingProxyType({n: p.incarnations.get(n, 0) for n in wanted}),
        granted_public=public.intersection(wanted),
        granted_everyone=frozenset(everyone | org_readable),
        org_readable=org_readable,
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

    @property
    def writer_entry(self) -> str:
        """The kept entry of the request's writer identity, when it is one a kept entry
        names in place of a person (`is_writer_entry`); '' for none."""
        entry = kept_entry(self.writer) if self.writer else ""
        return entry if is_writer_entry(entry) else ""

    @property
    def persons(self) -> tuple[frozenset[str], str]:
        """The person entries the context holds exactly, and the prefix of the bot forms
        it holds ('' for none): the person's own entry and every bot's form of it to the
        person read as, with no audience or with their own; the request's bot form of the
        person its audience names alone, when it reads as nobody or as that person (a
        delegation reads no further than its person)."""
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
        return frozenset(exact), prefix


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
    exact, prefix = ctx.persons
    return entry in exact or bool(prefix and entry.startswith(prefix))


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


# Which per-item rows a read lets in: `admitted`, those whose every item's list admits the
# request; `none`, no row whose label carries items; `own`, of those, only the rows the
# reader wrote (`own_actor` on a table that names its writer, else as `none`).
PerItemMode = Literal["admitted", "none", "own"]
_LETS_IN: Final[Mapping[str, int]] = MappingProxyType({"none": 0, "own": 1, "admitted": 2})


def _stricter(a: PerItemMode, b: PerItemMode) -> PerItemMode:
    return a if _LETS_IN[a] <= _LETS_IN[b] else b


# The check of a request's reader against each item's current list: the items it admits,
# or None when it could not be verified, which admits none. The knowledge plane installs it
# at boot (`install_item_check`); without one every per-item label set is refused.
ItemCheck = Callable[[str, Sequence[ItemRef]], Awaitable[frozenset[ItemRef] | None]]
_item_check: ItemCheck | None = None


def install_item_check(fn: ItemCheck) -> None:
    """Set the check every per-item label set of this process is read through."""
    global _item_check
    _item_check = fn


def item_check() -> ItemCheck | None:
    return _item_check


# The item rows one request loads, and so the items it checks: a set counts its
# `item_count` once. Past it the request's remaining per-item label sets are refused, and
# no reply says so.
# not a setting: a bound on the work one request does, far above what a reader holds
LABEL_ITEM_ROWS_LOADED_MAX: Final = 20_000
# The most per-item rows the reads of a block let in (`per_item_ceiling`).
_ceiling: ContextVar[PerItemMode] = ContextVar("loom_per_item_ceiling", default="admitted")


@contextmanager
def per_item_ceiling(mode: PerItemMode) -> Iterator[None]:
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


def lets_in_per_item() -> bool:
    """Whether a read here may let in a row whose label carries items: not under a `none`
    ceiling, where the loader checks no item."""
    return _ceiling.get() != "none"


# The label set ids one shadow's term binds; past it the term reads `loom.label_sets` in a
# subquery that applies `entry_admitted`, and binds beside it the shadow's checked sets
# that carry items, of which the loader lets in at most this many, so a statement never
# binds an unbounded array.
# not a setting: a statement shape, the same on every deployment
SHADOW_IDS_BOUND_MAX: Final = 1_000


@dataclass(frozen=True, slots=True)
class LabelScope:
    """What one request may read of one set of targets. `targets` are the namespaces the
    gate authorized, sorted, or None for an org-wide read. `unheld` maps a target to the
    lapsed entries its rows may carry that the request does not hold; `summary_unread`
    says the removals could not be read, so a row carrying any entry the request does not
    hold (`allowed`) is left out. `shadows` maps a target's shadow to the label sets the
    request may read there, and `withhold` to those its caller reads and its audience does
    not, which a coverage count reports and no read serves. `per_item` maps a shadow to
    those of its readable sets that carry items, each item's list having admitted the
    request: a read under another `PerItemMode` leaves them out. `org`, `admit` and
    `caller_admit` (the caller's without the audience, set only under one) let a shadow
    term past `SHADOW_IDS_BOUND_MAX` ids apply the same rule in SQL."""

    targets: tuple[str, ...] | None
    unheld: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    summary_unread: bool = False
    shadows: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    allowed: frozenset[str] = frozenset()
    withhold: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    org: str = ""
    admit: AdmitContext | None = None
    caller_admit: AdmitContext | None = None
    per_item: Mapping[str, frozenset[int]] = field(default_factory=dict)

    @property
    def narrows(self) -> bool:
        """Whether the condition leaves out rows of the targets themselves, beyond their
        names: a read that ranks from a copy without the label columns (postings, index
        candidates) applies it to the rows it ranks."""
        return bool(self.unheld) or self.summary_unread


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


def without_shadows(scope: LabelScope) -> LabelScope:
    """`scope` over its targets' own rows: no shadow row is read or withheld."""
    if not scope.shadows and not scope.withhold:
        return scope
    return replace(scope, shadows={}, withhold={}, per_item={})


class _Render(NamedTuple):
    """How one render treats rows of a target's shadow: the per-item mode it applies, the
    writer column of the table ('' when it names none or no writer was given), and whether
    a write's own-writer clause lets in every shadow row that writer wrote."""

    mode: PerItemMode
    writer: str
    write: bool


def _render(per_item: PerItemMode, own_actor: str, table: str) -> _Render:
    """The mode a render applies, the stricter of `per_item` and the block's ceiling;
    `own` without a writer column renders as `none`. An `own` read binds `own_actor` to
    its own per-item rows alone: the clause that lets a write that revises or deletes rows
    reach every shadow row of its writer is a write's, under the other modes."""
    writer = OWN_ACTOR_COLUMNS.get(table, "") if own_actor else ""
    mode = _stricter(per_item, _ceiling.get())
    if mode == "own" and not writer:
        mode = "none"
    return _Render(mode, writer, bool(writer) and per_item != "own")


class _Shadow(NamedTuple):
    """One readable shadow under a render: the label sets any row of it is read by, and
    the per-item sets read only on the reader's own rows (`own`)."""

    name: str
    ids: list[int]
    own: list[int]


def _readable_shadows(
    scope: LabelScope, targets: Iterable[str], mode: PerItemMode
) -> list[_Shadow]:
    """Each shadow of `targets` holding a label set the request may read under `mode`,
    with those sets."""
    out = []
    for target in targets:
        shadow = naming.shadow_of(target)
        ids = scope.shadows.get(shadow, ())
        items = scope.per_item.get(shadow, frozenset()) if mode != "admitted" else frozenset()
        plain = [i for i in ids if i not in items]
        own = sorted(items) if mode == "own" else []
        if plain or own:
            out.append(_Shadow(shadow, plain, own))
    return out


def namespaces_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "ls",
    own_actor: str = "",
    table: str = "",
    per_item: PerItemMode = "admitted",
) -> str:
    """The whole namespace condition of a read under `scope`, as one parenthesized term
    over `column` (and the label columns beside it under `alias`), each value bound in
    `params` under a name that starts with `prefix`. With nothing to leave out it is the
    plain filter: `namespace = {..}` for one target, `namespace IN {..}` for several, and
    for an org-wide read every name but the reserved ones. It holds a label column only
    where a removal lapsed for the request, a shadow is readable, or the removals were not
    read. Applied where version resolution has already happened (a `FINAL` WHERE, the
    outer level of an `argMax` read), never before it. A write that revises or deletes
    rows of `table` passes its writer as `own_actor`: each target's shadow rows that
    writer wrote are let in too (`OWN_ACTOR_COLUMNS`). `per_item` says which rows whose
    label carries items are let in (`PerItemMode`)."""
    col, a = _column(column, alias)
    render = _render(per_item, own_actor, table)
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
        alternatives, s = [], 0
        for i, (entries, members) in enumerate(_groups(scope).items()):
            if len(members) == 1:
                params[f"{prefix}_t{i}"] = members[0]
                names = [f"{col} = {{{prefix}_t{i}:String}}"]
            else:
                params[f"{prefix}_g{i}"] = members
                names = [f"{col} IN {{{prefix}_g{i}:Array(String)}}"]
            for shadow in _readable_shadows(scope, members, render.mode):
                term = (f"{prefix}_s{s}", f"{prefix}_l{s}")
                own = ""
                if shadow.own:
                    params[f"{prefix}_o"] = own_actor
                    own = f"{a}{render.writer} = {{{prefix}_o:String}}"
                names.append(_shadow_term(scope, params, col, a, term, shadow, own=own))
                s += 1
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
        condition = " OR ".join(alternatives)
    if scope.summary_unread:
        unread = f"empty({a}reach_removed)"
        if scope.allowed:
            params[f"{prefix}_a"] = sorted(scope.allowed)
            unread = (
                f"({unread} OR arrayAll(e -> has({{{prefix}_a:Array(String)}},"
                f" replaceRegexpOne(e, '{_RULE_TAIL}', '')), {a}reach_removed))"
            )
        condition = f"({condition}) AND {unread}"
    return f"({condition})"


def _shadow_term(
    scope: LabelScope,
    params: dict[str, Any],
    col: str,
    a: str,
    names: tuple[str, str],
    shadow: _Shadow,
    *,
    withheld: bool = False,
    own: str = "",
) -> str:
    """One shadow's rows whose label set is among its ids, its name and ids bound under
    `names`: the ids as one array, or past `SHADOW_IDS_BOUND_MAX` the shadow's sets that
    carry no items read in a subquery that keeps those every entry of which the request
    holds (`admit`), and its checked per-item sets bound beside it, since no statement can
    run an item's check; for a `withheld` term, those its caller holds (`caller_admit`)
    and the request does not. With `own` (the reader's writer term), the shadow's own-only
    per-item sets are read on the rows that writer wrote."""
    shadow_name, ids_name = names
    params[shadow_name] = shadow.name
    held = scope.caller_admit if withheld else scope.admit
    ids = shadow.ids
    terms = []
    if ids and (
        len(ids) <= SHADOW_IDS_BOUND_MAX or held is None or (withheld and scope.admit is None)
    ):
        params[ids_name] = ids
        terms.append(f"{a}label_set_id IN {{{ids_name}:Array(UInt64)}}")
    elif ids:
        params[f"{ids_name}_org"] = scope.org
        assert held is not None  # checked above
        rule = _admitted_sql(held, params, f"{ids_name}_a")
        if withheld:
            assert scope.admit is not None  # checked above
            rule += f" AND NOT {_admitted_sql(scope.admit, params, f'{ids_name}_r')}"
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
    exact, prefix = ctx.persons
    writer = {ctx.writer_entry} - {""}
    params[name], params[f"{name}_pe"], params[f"{name}_pp"] = (
        sorted(ctx.allowed),
        # A person read as a writer identity's spelling holds no writer identity's entry.
        sorted(
            {*exact, *(e + KEPT_SUFFIX for e in exact), *writer} - _others_writer(exact, writer)
        ),
        prefix,
    )
    return (
        f"arrayAll(e -> has({{{name}:Array(String)}}, e) OR has({{{name}_pe:Array(String)}}, e)"
        f" OR ({{{name}_pp:String}} != '' AND startsWith(e, {{{name}_pp:String}})),"
        " input_namespaces)"
    )


def withheld_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "lw",
) -> str:
    """The shadow rows the request's caller reads and its audience does not
    (`LabelScope.withhold`), as one parenthesized term, each value bound in `params`;
    `'0'` when there are none. A coverage-reporting read counts them (`countIf`) beside
    what it serves, and never selects them. No label set that carries items is withheld:
    its check runs for the request alone."""
    if not scope.withhold:
        return "0"
    col, a = _column(column, alias)
    terms = [
        _shadow_term(
            scope,
            params,
            col,
            a,
            (f"{prefix}_s{i}", f"{prefix}_i{i}"),
            _Shadow(shadow, list(ids), []),
            withheld=True,
        )
        for i, (shadow, ids) in enumerate(sorted(scope.withhold.items()))
    ]
    return f"({' OR '.join(terms)})"


def key_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "lk",
    own_actor: str = "",
    table: str = "",
    per_item: PerItemMode = "admitted",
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
    params[f"{prefix}_n"] = names_read(scope, own_actor=own_actor, table=table, per_item=per_item)
    return f"{col} IN {{{prefix}_n:Array(String)}}"


def names_read(
    scope: LabelScope, *, own_actor: str = "", table: str = "", per_item: PerItemMode = "admitted"
) -> list[str]:
    """The names `scope`'s condition reads: its targets and their readable shadows (every
    shadow, for a write's own-writer clause); none for an org-wide read."""
    targets = scope.targets or ()
    render = _render(per_item, own_actor, table)
    if render.write:
        shadows = [naming.shadow_of(t) for t in targets]
    else:
        shadows = [shadow.name for shadow in _readable_shadows(scope, targets, render.mode)]
    return [*targets, *shadows]


# A place in a statement for `scope`'s condition (`fill`): `/*names*/` for the whole
# condition and `/*key*/` for the names alone, each optionally over an alias (`/*names:m*/`).
_PLACE: Final = re.compile(r"/\*(names|key)(?::(\w+))?\*/")


def fill(
    sql: str, scope: LabelScope, params: dict[str, Any], *, per_item: PerItemMode = "admitted"
) -> str:
    """`sql` with `scope`'s condition in each of its places, every value bound in `params`:
    the whole condition (`namespaces_sql`) at `/*names*/`, where versions are resolved (the
    `WHERE` after `FINAL`, the outer level or `HAVING` of an `argMax` read, each row of an
    append-only table), and the names alone (`key_sql`) at `/*key*/`, before that or on a
    table that holds no label column. `/*names:m*/` and `/*key:m*/` render over the alias
    `m`."""
    rendered: dict[str, str] = {}

    def term(place: re.Match[str]) -> str:
        if place[0] not in rendered:
            render = namespaces_sql if place[1] == "names" else key_sql
            rendered[place[0]] = render(scope, params, alias=place[2] or "", per_item=per_item)
        return rendered[place[0]]

    return _PLACE.sub(term, sql)


def pg_namespaces(
    scope: LabelScope,
    args: list[Any],
    *,
    column: str = "namespace",
    row: str = "row",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: PerItemMode = "admitted",
) -> str:
    """`namespaces_sql` for Postgres, over a head whose label fields sit in the `jsonb`
    column `row`: each value appended to `args` and named by its `$n`. A row with no
    removal field reads as one that carries none. `own_actor`, `table` and `per_item`
    render as `namespaces_sql` renders them."""

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    col, a = _column(column, alias)
    removed = f"({a}{row}->'reach_removed')"
    render = _render(per_item, own_actor, table)

    def carries(entries: Iterable[str]) -> str:
        return f"coalesce({removed} ?| {bind(list(entries))}::text[], false)"

    def sets(ids: list[int]) -> str:
        return f"({a}{row}->>'label_set_id')::numeric = ANY({bind(ids)}::numeric[])"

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
            names = [f"{col} = ANY({bind(members)}::text[])"]
            for shadow in _readable_shadows(scope, members, render.mode):
                if shadow.ids:
                    names.append(f"({col} = {bind(shadow.name)}::text AND {sets(shadow.ids)})")
                if shadow.own:
                    names.append(
                        f"({col} = {bind(shadow.name)}::text AND {sets(shadow.own)}"
                        f" AND {a}{row}->>'{render.writer}' = {bind(own_actor)}::text)"
                    )
            part = " OR ".join(names)
            if entries:
                part = f"(({part}) AND NOT {carries(entries)})"
            alternatives.append(part)
        if render.write:
            shadows = [naming.shadow_of(t) for t in scope.targets]
            alternatives.append(
                f"({col} = ANY({bind(shadows)}::text[])"
                f" AND {a}{row}->>'{render.writer}' = {bind(own_actor)}::text)"
            )
        condition = " OR ".join(alternatives)
    if scope.summary_unread:
        unread = f"coalesce(jsonb_array_length({removed}), 0) = 0"
        if scope.allowed:
            unread = (
                f"({unread} OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text({removed})"
                f" AS e(v) WHERE NOT (regexp_replace(e.v, '{_RULE_TAIL}', '')"
                f" = ANY({bind(sorted(scope.allowed))}::text[]))))"
            )
        condition = f"({condition}) AND {unread}"
    return f"({condition})"


def pg_key(
    scope: LabelScope,
    args: list[Any],
    *,
    column: str = "namespace",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: PerItemMode = "admitted",
) -> str:
    """`key_sql` for Postgres, each value appended to `args` and named by its `$n`: the
    namespace names alone, for a read that judges each head it fetched by its label fields
    (`admits`)."""
    col, _ = _column(column, alias)
    if scope.targets is None:
        args.append(naming.RESERVED_NAME_PATTERN)
        return f"{col} !~ ${len(args)}::text"
    args.append(names_read(scope, own_actor=own_actor, table=table, per_item=per_item))
    return f"{col} = ANY(${len(args)}::text[])"


def admits(
    row: Mapping[str, Any] | Any,
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    per_item: PerItemMode = "admitted",
) -> bool:
    """Whether `scope`'s condition keeps `row`, one row already fetched (a mapping, or an
    object with the columns as attributes): its namespace is a target (for an org-wide
    read, any name but a reserved one) or a readable shadow of one, and it carries no
    entry the request leaves out. With `own_actor` and `table`, a target's shadow row that
    writer wrote is kept too, and `per_item` keeps the rows whose label carries items as
    `namespaces_sql` keeps them."""
    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    namespace = str(get("namespace", "") or "")
    target = naming.target_of(namespace)
    removed = [str(e) for e in get("reach_removed", ()) or ()]
    held = not scope.summary_unread or all(
        _RULE_TAIL_RE.sub("", e) in scope.allowed for e in removed
    )
    if scope.targets is None:
        if naming.is_reserved_name(namespace):
            return False
    elif namespace not in scope.targets:
        if target not in scope.targets or not naming.is_shadow(namespace):
            return False
        render = _render(per_item, own_actor, table)
        mine = bool(render.writer) and str(get(render.writer, "") or "") == own_actor
        if render.write and mine:
            return held  # the writer's own row, whatever label set it carries
        label = int(get("label_set_id", 0) or 0)
        if label not in scope.shadows.get(namespace, ()):
            return False
        if render.mode != "admitted" and label in scope.per_item.get(namespace, ()):
            if not (render.mode == "own" and mine):
                return False
    unheld = scope.unheld.get(target, ())
    return held and not any(e in unheld for e in removed)


def present(namespace: str) -> str:
    """The namespace a reply names for a row served from `namespace`: its target, never
    its shadow."""
    return naming.target_of(namespace)


# A character a namespace name may hold, which a shadow named inside text does not follow;
# and one that would carry a name on past the shadow's suffix.
_NAME_CHAR: Final = r"[A-Za-z0-9_.~-]"
_NAME_GOES_ON: Final = r"[A-Za-z0-9_-]"


def present_answer(answer: Any, shadows: Collection[str]) -> Any:
    """`answer` (a model, mapping, list or value) as a reply sends it once the request served
    rows of `shadows`: every value or mapping key that names one of them names its target
    instead, and so does every mention inside a text (a `memory:` or `knowledge:`
    reference, a rendered line). Two counts a mapping keyed by namespace held under a
    target and its shadow are added up. Only the containers that change are copied; the
    stored rows the server keeps are not touched, so the read's record and its receipts
    keep the shadow."""
    named = sorted(s for s in shadows if naming.is_shadow(s))
    if not named:
        return answer
    alternatives = "|".join(re.escape(naming.target_of(s)) for s in named)
    mention = re.compile(
        f"(?<!{_NAME_CHAR})({alternatives}){re.escape(naming.SHADOW_SUFFIX)}(?!{_NAME_GOES_ON})"
    )

    def text(value: str) -> str:
        return mention.sub(r"\1", value) if naming.SHADOW_SUFFIX in value else value

    def keyed(value: Mapping[Any, Any]) -> Any:
        out: dict[Any, Any] = {}
        changed = False
        for k, v in value.items():
            key = text(k) if isinstance(k, str) else k
            new = walk(v)
            changed = changed or key is not k or new is not v
            if key in out:
                held = out[key]
                both_counts = isinstance(held, int) and isinstance(new, int)
                out[key] = held + new if both_counts else held
            else:
                out[key] = new
        return out if changed else value

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return text(value)
        if isinstance(value, BaseModel):
            changed = {}
            for name in type(value).model_fields:
                old = getattr(value, name)
                new = walk(old)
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


# The request binding: the platform installs the loader at boot.
Loader = Callable[[str, tuple[str, ...] | None], Awaitable[LabelScope]]
_loader: Loader | None = None


def install(loader: Loader) -> None:
    """Set the loader every `scope` call of this process asks."""
    global _loader
    _loader = loader


def installed() -> bool:
    return _loader is not None


def readiness_check() -> readiness.CheckResult:
    """A process that serves requests has its loader: without one, every read would take
    the plain namespace filter and serve rows whose removal lapsed."""
    return readiness.result(installed(), "the label scope loader is not installed")


def plain(targets: Iterable[str]) -> LabelScope:
    """The plain filter of `targets`, which leaves out no row of them: what a write reads of
    the rows it decides on, so one a reader may not see is never skipped or written over
    blind, and what a read takes where no request scope was loaded. Every function that
    reads under it is listed with its reason beside the label scope check's exemptions."""
    return LabelScope(targets=tuple(sorted(set(targets))))


async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
    """The current request's scope over `targets` (None: every namespace of `org`); the
    plain namespace filter when no loader is installed."""
    key = None if targets is None else tuple(sorted(set(targets)))
    if _loader is None:
        return LabelScope(targets=key)
    return await _loader(org, key)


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
    per_item: PerItemMode = "admitted",
) -> str:
    """`namespaces_sql` of the current request's `scope(org, targets)`."""
    return namespaces_sql(
        await scope(org, targets),
        params,
        column=column,
        alias=alias,
        prefix=prefix,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


async def terms(
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    alias: str = "",
    per_item: PerItemMode = "admitted",
) -> tuple[str, str]:
    """`names` and `key` of the current request's `scope(org, targets)`, as `fill` renders
    them: the whole condition (`namespaces_sql`), for the labelled rows a statement reads
    where versions are resolved, and the names alone (`key_sql`), for a step before version
    resolution or a table beside them that holds no label column (a ledger, a projection,
    a link table)."""
    current = await scope(org, targets)
    return (
        namespaces_sql(current, params, column=column, alias=alias, per_item=per_item),
        key_sql(current, params, column=column, alias=alias, per_item=per_item),
    )


async def filled(
    sql: str,
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    per_item: PerItemMode = "admitted",
) -> str:
    """`fill` of the current request's `scope(org, targets)`."""
    return fill(sql, await scope(org, targets), params, per_item=per_item)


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
    per_item: PerItemMode = "admitted",
) -> str:
    """`pg_namespaces` of the current request's `scope(org, targets)`."""
    return pg_namespaces(
        await scope(org, targets),
        args,
        column=column,
        row=row,
        alias=alias,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


# --- Content tables that carry no label column, each with its reason ---------------------

_PROMOTED = (
    "a promoted copy of a memory row: promotion copies no row that carries a label or a "
    "removal, so no copy holds derived content"
)
_INDEX_COPY = (
    "a graph index copy of base rows: each candidate is read again on its base row, whose "
    "read applies the label condition, and no shadow is indexed"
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
_DOCUMENT_PART = (
    "part of a document's stored form (bytes, parses, anchors, links, marks, drafts, held "
    "values, tables), written with the document and read through it"
)
_HISTORY = "the version history of a head table, under the head's namespace and key"
_SOURCE_STATE = (
    "a source's sync state (listings, statistics, members, uploads, pushes), written by its "
    "sync from the upstream"
)
_CONFIG = (
    "the registry and configuration of namespaces, sources, grants, rules and live "
    "registrations, which an admin or the sync writes"
)
_ADMIN_TEXT = (
    "text a namespace's writers or admins write about it (guides, schema checks, suites, "
    "corrections, reviews, learnings); no write stores a read of another namespace there"
)
_TASKS = (
    "work items agents hand one another in a namespace, listed to its members as tasks; no "
    "search or fetch serves them as content"
)
_IDENTITY = "who a person is and what they consented to: identifiers, no content"
_LABEL_STATE = (
    "the label entries of the label sets, their item sets and the removal records: "
    "namespace names, subjects, item addresses and rules, read only to decide a label"
)
_RUN_READS = (
    "the namespaces each run read and the people it read as or for: names and subjects, "
    "no content, read only to label the run's writes"
)

UNLABELLED_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.shared": _PROMOTED,
        "loom.shared_versions": _PROMOTED,
        "loom.chunk_vectors": _INDEX_COPY,
        "loom.memory_vectors": _INDEX_COPY,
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
                "loom.code_pr_decision_reads",
                "loom.code_pr_history",
                "loom.code_pr_reviews",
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
                "loom.code_hook_events",
                "loom.code_run_links",
                "loom.code_search_outcome",
                "loom.code_search_trace",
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
        **dict.fromkeys(
            (
                "loom.instance_transfers",
                "loom.instance_transfer_parts",
                "loom.instance_transfer_orgs",
            ),
            _OPERATOR_COPY,
        ),
        "loom.idempotency": _REPLAY,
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
                "loom.conversation_states",
                "loom.decision_proposals",
                "loom.discussion_turns",
                "loom.knowledge_gaps",
                "loom.memory_categories",
                "loom.memory_doc_stats",
                "loom.memory_evidence",
                "loom.memory_record_conflicts",
                "loom.memory_reinforcement",
                "loom.memory_spelling_freq",
                "loom.memory_suggestion_rejections",
                "loom.memory_suggestions",
                "loom.memory_term_freq",
                "loom.memory_user_corrections",
                "loom.query_nodes",
                "loom.session_brief_marks",
                "loom.session_term_freq",
            ),
            _PIPELINE,
        ),
        **dict.fromkeys(
            (
                "loom.blob_uploads",
                "loom.context_blobs",
                "loom.dataset_rows",
                "loom.datasets",
                "loom.document_blobs",
                "loom.document_drafts",
                "loom.document_marks",
                "loom.document_open_marks",
                "loom.document_parses",
                "loom.knowledge_held_items",
            ),
            _DOCUMENT_PART,
        ),
        "loom.session_brief_revisions": _HISTORY,
        **dict.fromkeys(
            (
                "loom.knowledge_group_members",
                "loom.knowledge_mirrors",
                "loom.knowledge_source_changes",
                "loom.knowledge_source_kept_items",
                "loom.knowledge_source_listings",
                "loom.knowledge_source_push",
                "loom.knowledge_source_stats",
                "loom.knowledge_uploads",
                "loom.knowledge_source_archive_imports",
            ),
            _SOURCE_STATE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_vector_state",
                "loom.collections",
                "loom.document_rules",
                "loom.knowledge_source_cards",
                "loom.knowledge_source_controls",
                "loom.knowledge_source_rules",
                "loom.knowledge_sources",
                "loom.legal_holds",
                "loom.live_sources",
                "loom.live_specs",
                "loom.memory_copy_rules",
                "loom.memory_vector_state",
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
                "loom.learnings_queue",
                "loom.learnings_supporters",
                "loom.namespace_guides",
            ),
            _ADMIN_TEXT,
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
        "loom.label_sets": _LABEL_STATE,
        "loom.label_item_sets": _LABEL_STATE,
        "loom.label_removals": _LABEL_STATE,
        "loom.run_reads": _RUN_READS,
    }
)
