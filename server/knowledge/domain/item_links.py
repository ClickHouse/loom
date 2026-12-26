"""Links between items as values: what an assertion holds, the item that owns it, the
identity of the writer, and the asserter grammar that names who stated a link
(docs/architecture/links.md#tables-and-keys).

A link is an owned, typed assertion `(relation, from, to, basis, authority, asserter)`
of one item, the owner. Each row carries the owner (`ItemRef`) and the identity of the
writer (`Writer`). An asserter names one rule of one source, or one declarer:

| Asserter                                  | Who states it                             |
| ----------------------------------------- | ----------------------------------------- |
| `field:<metadata field>`                  | a declared field of the item              |
| `stated:text`                             | an address written in the item's text     |
| `extractor:<source key>/<id>@<version>`   | a source's reference extractor            |
| `block:<source key>/<block id>@<version>` | a source's machine block                  |
| `board:<source>/<owner>/<number>`         | a source's listing of a board             |
| `person:<folded principal>`               | a person                                  |
| `agent:<actor>`                           | an agent                                  |
| `lineage:decision`                        | Loom, from a decision's lineage           |

The source key is the source's name for a namespace source and its id for a mirrored
one, so `(owner namespace, asserter)` names one rule version of one source. Only
decision lineage asserts a decision relation (`relations.is_reserved`), on links a
decision owns (`check_lineage`).

The table names, their keys and the end-row fragments (`END_AS_LINK`, `END_KEY_IN`) are
here, not in the store, so the erasure's store layer, which may import another plane's
domain layer only, shares them.

A read takes a link's rows from one end (`EndRow`) and makes one logical link of them
(`collapse`, then `merge_forms` across the address forms of one item), serves a node's
links strongest first, then newest (`hub_order`), walks them hop by hop (`plan_hop`,
`take_steps`), and continues a cut read from a `WalkCursor`
(docs/architecture/links.md#reading-links).

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, NamedTuple

from pydantic import Field

from server.core.cursor_envelope import Check, filters_digest
from server.core.datetimes import to_naive_utc
from server.knowledge.domain.addresses import canonical, key, parse_decision_address
from server.knowledge.domain.screen import strip_link_signature
from server.memory.domain.trust import fold_principal

if TYPE_CHECKING:
    from server.knowledge.domain.discussion import TurnMap
    from server.knowledge.domain.extraction import CompiledExtractor, ContainerSpec, MatchNote
    from server.knowledge.domain.facets import FacetResult
    from server.knowledge.domain.hidden_text import HiddenSpan
    from server.knowledge.domain.machine_blocks import Evaluated
    from server.knowledge.domain.source_profile import StoredProfile

# schemas/migrations/317_item_links.sql: the tables.
LINK_STORE_MIGRATION: Final = 317
# schemas/migrations/324_item_link_writers.sql: every link, alias and derivation-record
# write waits until every live replica runs it, so no replica that cannot alias or
# retract what it stores still serves.
LINK_WRITE_MIGRATION: Final = 324
# schemas/migrations/386_served_text_derive_gate.sql: a record without the `text` part
# every derive of this build stamps (`source_profile.TEXT_CLASS`) reads behind only once
# every live replica derives from the text a read serves, so an item an earlier build
# derived from the stored text, hidden passages in, is derived again.
SERVED_TEXT_MIGRATION: Final = 386
# The rows and estimated bytes of one link or alias insert, far under the server's
# min_insert_block_size_rows and _bytes, so one statement is one part and one block of
# its view: an item's new versions and tombstones land together or not at all.
STATEMENT_ROWS_MAX: Final = 100_000  # not a setting: one statement must stay one part
STATEMENT_BYTES_MAX: Final = 64 * 1024 * 1024  # not a setting: as STATEMENT_ROWS_MAX
# What a row adds to the estimate beside its strings: its numbers, times and enums.
_ROW_FIXED_BYTES: Final = 96
ASSERTER_CHARS_MAX: Final = 256  # not a setting: the stored asserter bound
LINK_TABLE: Final = "loom.item_links"
ENDS_TABLE: Final = "loom.item_link_ends"
ALIAS_TABLE: Final = "loom.address_aliases"
ALIAS_OWNERS_TABLE: Final = "loom.address_alias_owners"
DERIVATION_TABLE: Final = "loom.item_derivations"
FACET_TABLE: Final = "loom.document_facets"
FACET_ITEMS_TABLE: Final = "loom.document_facet_items"
AUDIT_TABLE: Final = "loom.link_audit_labels"
STATED_ASSERTER: Final = "stated:text"
# The one asserter of the links a decision's lineage states, which only it owns.
LINEAGE_ASSERTER: Final = "lineage:decision"
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
# An asserter entry that ends in one of these owns every asserter it starts.
_PREFIX_ENDS: Final = (":", "/", "@")
_SOURCE_KINDS: Final = frozenset({"field", "stated", "extractor", "block", "board"})


@dataclass(frozen=True, slots=True)
class TableKey:
    """The columns after org that make one row per key of a table (every version of a
    key shares them), with their types as a bound list of keys takes them."""

    columns: tuple[str, ...]
    types: tuple[str, ...]

    @property
    def sql(self) -> str:
        """The key as a tuple expression."""
        return f"({', '.join(self.columns)})"

    @property
    def array_type(self) -> str:
        """The type of a bound list of keys."""
        return f"Array(Tuple({', '.join(self.types)}))"

    def typed(self, value: Sequence[Any]) -> tuple[Any, ...]:
        """A key as read, typed as it is bound: a JSON reader answers a UInt64 as text."""
        return tuple(
            int(v) if t.startswith("UInt") else str(v)
            for v, t in zip(value, self.types, strict=True)
        )


_S = "String"
LINK_KEY: Final = TableKey(
    ("namespace", "owner_uri", "asserter", "relation", "to_key", "from_key"),
    (_S, _S, _S, _S, "UInt64", "UInt64"),
)
# address_aliases' key, which address_alias_owners holds in another order.
ALIAS_KEY: Final = TableKey(
    ("alias_key", "namespace", "canonical_address", "owner_uri"), ("UInt64", _S, _S, _S)
)
# document_facets' key, which document_facet_items holds in another order.
FACET_KEY: Final = TableKey(("namespace", "field", "value", "source_uri"), (_S, _S, _S, _S))
DERIVATION_KEY: Final = TableKey(("namespace", "source_uri"), (_S, _S))
AUDIT_KEY: Final = TableKey(
    ("namespace", "source_name", "extractor_id", "extractor_version", "sample_id"),
    (_S, _S, _S, "UInt32", _S),
)
# LINK_KEY read off an end row: an out row's end is the link's from-end. The erasure's
# user step and the purge below a floor both bind it.
END_AS_LINK: Final = (
    "(namespace, owner_uri, asserter, relation, "
    "if(direction = 'out', other_key, end_key), if(direction = 'out', end_key, other_key))"
)
# The end rows' sort key starts with end_key, so a statement on the end rows of some links
# binds their address keys too (`link_ends`), beside END_AS_LINK: what prunes its read.
END_KEY_IN: Final = "end_key IN {ends:Array(UInt64)}"
_END_KEYS_AT: Final = (LINK_KEY.columns.index("to_key"), LINK_KEY.columns.index("from_key"))


class Basis(StrEnum):
    """How a link was stated."""

    DECLARED = "declared"
    STATED = "stated"
    INFERRED = "inferred"
    DECIDED = "decided"


class Authority(StrEnum):
    """How far a link is trusted."""

    STRONG = "strong"
    LEAD = "lead"


class AliasReason(StrEnum):
    """Why an alias names an item."""

    MOVED = "moved"
    LOOKUP_FORM = "lookup_form"
    EXTERNAL_KEY = "external_key"


AsserterKind = Literal["source", "person", "agent", "lineage"]
# The asserter entries a writer owns: one entry, or several (`owns`).
AsserterClass = str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LinkAssertion:
    """One link an owner states. Both addresses are canonical (`addresses.canonical`):
    the row builder refuses another form. `ceiling` "lead" keeps the link a lead whatever
    its relation's authority class; it is not stored."""

    relation: str
    from_address: str
    to_address: str
    basis: Basis
    authority: Authority
    asserter: str
    attributes: Mapping[str, str] = field(default_factory=dict, hash=False)
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    authority_rule: str = ""
    ceiling: Literal["", "lead"] = ""


@dataclass(frozen=True, slots=True)
class ItemRef:
    """The item a write is for, its owner; the identity is the `Writer`'s."""

    org: str
    namespace: str
    # the stored address, a mirrored copy's suffix kept; '' for a source-level alias
    owner_uri: str
    revision: int
    # the source key: the source's name, or its id when mirrored; '' for a pushed item
    source_name: str = ""
    # the namespace whose registry and profile govern the item; '' = `namespace`
    registry_namespace: str = ""
    # the item head's label set and removals, which every row derived from it copies
    # (docs/architecture/labels.md, "Derived rows")
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()

    def label_columns(self) -> dict[str, Any]:
        """The head's label columns as a link, facet value or derivation record of the item
        stores them."""
        return {"label_set_id": self.label_set_id, "reach_removed": list(self.reach_removed)}


@dataclass(frozen=True, slots=True)
class Writer:
    """The identity tuple every written row carries, with `actor` from
    `provenance.writer_actor()` (or the worker's) and `source_class` from
    `provenance.source_class_for(...)`. A derivation record stores no `source_class`:
    `loom.item_derivations` has no such column, so its row keeps the identity tuple and
    `actor` only."""

    actor: str
    source_class: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"


@dataclass(frozen=True, slots=True)
class DerivationCounts:
    """What one derivation of an item wrote and dropped, as its record stores it."""

    links_written: int = 0
    links_retracted: int = 0
    links_invalid: int = 0
    links_refused: int = 0
    links_capped: int = 0
    matches_dropped: int = 0
    facets_written: int = 0
    facets_dropped: int = 0
    counts: Mapping[str, int] = field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class LineageLink:
    """One link of a decision's lineage, both ends canonical: `decided_in` from a source
    item to the decision, `supersedes` from a version to the version it replaced, and
    `restates` or `revises` from the decision to an earlier-said decision of another
    scope."""

    relation: Literal["decided_in", "supersedes", "restates", "revises"]
    from_address: str
    to_address: str


def check_lineage(owner_uri: str, links: Sequence[LineageLink]) -> None:
    """ValueError, a caller's bug and never a request's, unless `owner_uri` is a decision
    address with no version and each link fits its relation: a `decided_in` from an
    address that is no decision to the owner, a `supersedes` between two versions of the
    owner, and a `restates` or `revises` from the owner to another decision with no
    version."""
    owner = parse_decision_address(owner_uri)
    if owner is None or owner.version:
        raise ValueError(f"lineage owner is no decision: {owner_uri}")
    whole = (owner.namespace, owner.memory_key)
    for link in links:
        start = parse_decision_address(link.from_address)
        end = parse_decision_address(link.to_address)
        match link.relation:
            case "decided_in":
                fits = link.to_address == owner_uri and start is None
            case "supersedes":
                fits = (
                    link.from_address != link.to_address
                    and start is not None
                    and end is not None
                    and bool(start.version and end.version)
                    and (start.namespace, start.memory_key) == whole
                    and (end.namespace, end.memory_key) == whole
                )
            case "restates" | "revises":
                fits = (
                    link.from_address == owner_uri
                    and end is not None
                    and not end.version
                    and (end.namespace, end.memory_key) != whole
                )
            case _:
                fits = False
        if not fits:
            raise ValueError(f"lineage link does not fit {link.relation}: {link}")


def owns(asserter: str, cls: AsserterClass) -> bool:
    """Whether a writer whose class is `cls` owns `asserter`. An entry ending in `:`, `/`
    or `@` owns every asserter it starts; any other entry owns exactly that asserter, so
    `board:o/7` never owns `board:o/70` and `person:alice` never `person:alice2`. The
    store's statements bind the same rule (`store.item_links._owns_term`)."""
    entries = (cls,) if isinstance(cls, str) else cls
    return any(
        asserter.startswith(e) if e.endswith(_PREFIX_ENDS) else asserter == e for e in entries
    )


def link_ends(keys: Iterable[Sequence[Any]]) -> list[int]:
    """The address keys at both ends of each link key (LINK_KEY) of `keys`, which
    END_KEY_IN binds."""
    return sorted({k[i] for k in keys for i in _END_KEYS_AT})


def _asserter(kind: str, *parts: str, exact: bool = False) -> str:
    """`<kind>:` and the joined `parts`. ValueError for an empty part, a control
    character or a result over ASSERTER_CHARS_MAX; with `exact`, also for one ending in
    `:`, `/` or `@`, which `owns` would read as a prefix of other asserters."""
    if not all(parts) or any(_CONTROL.search(p) for p in parts):
        raise ValueError("asserter_invalid")
    out = f"{kind}:{''.join(parts)}"
    if len(out) > ASSERTER_CHARS_MAX or (exact and out.endswith(_PREFIX_ENDS)):
        raise ValueError("asserter_invalid")
    return out


def field_asserter(name: str) -> str:
    """`field:<name>`: a link a declared metadata field states."""
    return _asserter("field", name)


def extractor_asserter(source_key: str, extractor_id: str, version: int) -> str:
    """`extractor:<source key>/<id>@<version>`: a source's reference extractor."""
    return _asserter("extractor", source_key, "/", extractor_id, "@", str(version))


def extractor_versions(source_key: str, extractor_id: str) -> str:
    """`extractor:<source key>/<id>@`: every version of a source's reference extractor,
    as `owns` reads an entry ending in `@`."""
    return _asserter("extractor", source_key, "/", extractor_id, "@")


def block_asserter(source_key: str, block_id: str, version: int) -> str:
    """`block:<source key>/<id>@<version>`: a source's machine block."""
    return _asserter("block", source_key, "/", block_id, "@", str(version))


def board_asserter(board_id: str) -> str:
    """`board:<id>`: a board listing's rows, `board:<source>/<owner>/<number>` for a
    source's listing of one board. An id ending in `/` is kept, which `owns` reads as the
    class of every asserter it starts: `board:<source>/`, all of a source's listings."""
    return _asserter("board", board_id)


def person_asserter(actor: str) -> str:
    """`person:<folded principal>`: an assertion a person made, under any spelling."""
    return _asserter("person", fold_principal(actor), exact=True)


def agent_asserter(actor: str) -> str:
    """`agent:<actor>`: an assertion an agent made."""
    return _asserter("agent", actor, exact=True)


def asserter_kind(asserter: str) -> AsserterKind:
    """Who stands behind an asserter: a source's rule (`field`, `stated`, `extractor`,
    `block`, `board`), a person, an agent or a decision's lineage. ValueError for an
    unknown prefix, so a row no class owns is never diffed."""
    if asserter == LINEAGE_ASSERTER:
        return "lineage"
    prefix, sep, _ = asserter.partition(":")
    if sep and prefix in _SOURCE_KINDS:
        return "source"
    if sep and prefix == "person":
        return "person"
    if sep and prefix == "agent":
        return "agent"
    raise ValueError("asserter_invalid")


# ---- writing an owner's links ----

# The alias reasons a derive owns on an item; a `moved` alias is the move writer's.
DERIVE_ALIAS_REASONS: Final = frozenset({AliasReason.LOOKUP_FORM, AliasReason.EXTERNAL_KEY})
# Every alias reason: what a retraction owns.
ALL_ALIAS_REASONS: Final = frozenset(AliasReason)
# Why an assertion was refused by the relation registry, and why it was invalid: each is
# counted on the owner's derivation record and the source's sync state, never stored.
REFUSALS: Final = frozenset(
    {
        "relation_unknown",
        "relation_retired",
        "derived_relation",
        "relation_reserved",
        "endpoint_type",
        "self_link",
    }
)
INVALIDS: Final = frozenset(
    {
        "address_invalid",
        "asserter_invalid",
        "attribute_missing",
        "attribute_type",
        "attribute_unknown",
        "attributes_max",
        "validity",
    }
)
# Why a contributor held back a link it read: a target that holds a contact, a person's
# while `person_edges` is off, or a value that names no link. Counted on the owner's
# derivation record, never stored.
HELD_BACK: Final = frozenset({"contact_dropped", "person_edges_off", "field_value"})
# The derivation record's count of an item whose last derive failed alone, on an error no
# retry would pass: the sync's catch-up leaves its `pending` record for a while.
FAILED_ALONE: Final = "failed_alone"
# The open validity and the "not removed" time, as a DateTime64 column's zero reads.
EPOCH: Final = datetime(1970, 1, 1)
_WEB: Final = re.compile(r"(?i)https?://")

# One owned key of `address_alias_owners` after (org, namespace, owner_uri).
AliasKey = tuple[int, str]  # (alias_key, canonical_address)


class OwnedKey(NamedTuple):
    """One owned key of `item_links` after (org, namespace, owner_uri)."""

    asserter: str
    relation: str
    to_key: int
    from_key: int


def stored_address(raw: str) -> tuple[str, bool]:
    """The address a link end or an alias stores and keys, and whether it lost a
    signature: a web address first loses the query parameters that sign it
    (`screen.strip_link_signature`), then every address takes its canonical form.
    ValueError as `canonical` raises."""
    a = raw.strip()
    if _WEB.match(a):
        stripped = strip_link_signature(a)
        return canonical(stripped), stripped != a
    return canonical(a), False


def owned_key(a: LinkAssertion, org: str) -> OwnedKey:
    """The key `a` is stored under for its owner."""
    return OwnedKey(a.asserter, a.relation, key(org, a.to_address), key(org, a.from_address))


class LiveRow(NamedTuple):
    """The newest version of one owned key of `item_links`, a tombstone too: its columns
    after (org, namespace, owner_uri), times naive UTC."""

    asserter: str
    relation: str
    from_address: str
    to_address: str
    from_key: int
    to_key: int
    basis: str
    authority: str
    authority_rule: str
    attributes: Mapping[str, str]
    valid_from: datetime
    valid_to: datetime
    asserted_revision: int
    asserted_at: datetime
    removed: int
    removed_at: datetime
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    version: int
    # the owner head's label columns the version was written with
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()

    @property
    def key(self) -> OwnedKey:
        return OwnedKey(self.asserter, self.relation, self.to_key, self.from_key)


class LiveAlias(NamedTuple):
    """The newest version of one alias an owner asserts, a tombstone too: its columns
    after (org, namespace, owner_uri), times naive UTC."""

    alias_key: int
    canonical_address: str
    alias_address: str
    reason: str
    source_name: str
    asserted_revision: int
    asserted_at: datetime
    removed: int
    removed_at: datetime
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    version: int

    @property
    def key(self) -> AliasKey:
        return (self.alias_key, self.canonical_address)


@dataclass(frozen=True, slots=True)
class AliasAssertion:
    """One alias an owner states: `alias_address` names the item at `canonical_address`.
    Both are canonical; the alias address is stored without signature parameters."""

    alias_address: str
    canonical_address: str
    reason: AliasReason


@dataclass(frozen=True, slots=True)
class LinkWrite:
    """A new version of one wanted link under its owned key, at a version past the live
    row it replaces."""

    key: OwnedKey
    assertion: LinkAssertion
    asserted_at: datetime
    version: int

    @property
    def ends(self) -> tuple[int, int]:
        """The keys of its (from, to) addresses."""
        return self.key.from_key, self.key.to_key


@dataclass(frozen=True, slots=True)
class AliasWrite:
    """A new version of one wanted alias."""

    assertion: AliasAssertion
    asserted_at: datetime
    version: int


@dataclass(frozen=True, slots=True)
class LinkDiff:
    """What replaces an owner's live links of one asserter class by the wanted ones: new
    versions, and tombstones that copy the live rows (both addresses and keys, so the
    view removes both end rows)."""

    inserts: tuple[LinkWrite, ...] = ()
    tombstones: tuple[LiveRow, ...] = ()


@dataclass(frozen=True, slots=True)
class AliasDiff:
    """`LinkDiff` for an owner's aliases of some reasons."""

    inserts: tuple[AliasWrite, ...] = ()
    tombstones: tuple[LiveAlias, ...] = ()


def passing(now_ns: int, version: int) -> int:
    """A version that passes `version` under clock skew, and past a tombstone a source's
    retraction wrote at `greatest(version + 1, now)`."""
    return max(now_ns, version + 1)


def instant(t: datetime | None) -> datetime:
    """A time as a DateTime64(3, 'UTC') column holds it, naive; the open bound for None."""
    if t is None:
        return EPOCH
    t = to_naive_utc(t)
    return t.replace(microsecond=t.microsecond // 1000 * 1000)


def _identity(w: Writer) -> tuple[str, ...]:
    return (w.agent, w.user_id, w.session_id, w.actor, w.source_class)


def _link_payload(a: LinkAssertion, w: Writer) -> tuple[Any, ...]:
    """What makes a rewrite: the addresses, basis, authority and its rule, the attributes,
    the validity and the writer's identity; never the revision or the version."""
    return (
        a.from_address,
        a.to_address,
        str(a.basis),
        str(a.authority),
        a.authority_rule,
        tuple(sorted(a.attributes.items())),
        instant(a.valid_from),
        instant(a.valid_to),
        *_identity(w),
    )


def _live_link_payload(r: LiveRow) -> tuple[Any, ...]:
    return (
        r.from_address,
        r.to_address,
        r.basis,
        r.authority,
        r.authority_rule,
        tuple(sorted(r.attributes.items())),
        instant(r.valid_from),
        instant(r.valid_to),
        r.agent,
        r.user_id,
        r.session_id,
        r.actor,
        r.source_class,
    )


def tombstone[R: (LiveRow, LiveAlias)](row: R, *, actor: str, now: datetime, now_ns: int) -> R:
    """A tombstone of a live link or alias: its addresses, keys and owner identity kept,
    so the erasure of the asserting user still finds it; `actor` the remover."""
    return row._replace(
        removed=1, removed_at=now, actor=actor, version=passing(now_ns, row.version)
    )


def diff(
    live: Mapping[OwnedKey, LiveRow],
    wanted: Mapping[OwnedKey, LinkAssertion],
    *,
    writer: Writer,
    asserters: AsserterClass,
    retired: frozenset[str],
    rewrite: bool,
    now: datetime,
    now_ns: int,
) -> LinkDiff:
    """Replace the live links of `asserters` with `wanted` (each of `asserters`, by its
    owned key, `owned_key`). A key not live, or live as a tombstone, is inserted at
    `now`; a live key whose payload differs is rewritten, keeping its `asserted_at`; an
    equal one writes nothing; a live key not wanted is tombstoned, unless its relation is
    `retired`: only a retraction removes those. Every version over a key read is past it
    (`passing`). `rewrite` (the owner's record is pending: its last write may have
    stopped between statements) rewrites every wanted key and sends every owned tombstone
    read again, so the end rows a failed view block lost are written."""
    inserts: list[LinkWrite] = []
    for k, a in wanted.items():
        row = live.get(k)
        if row is None:
            inserts.append(LinkWrite(k, a, now, now_ns))
        elif row.removed:
            inserts.append(LinkWrite(k, a, now, passing(now_ns, row.version)))
        elif rewrite or _live_link_payload(row) != _link_payload(a, writer):
            inserts.append(LinkWrite(k, a, row.asserted_at, passing(now_ns, row.version)))
    tombstones: list[LiveRow] = []
    for k, row in live.items():
        if k in wanted or not owns(row.asserter, asserters):
            continue
        if row.removed:
            if rewrite:
                tombstones.append(row._replace(version=passing(now_ns, row.version)))
        elif row.relation not in retired:
            tombstones.append(tombstone(row, actor=writer.actor, now=now, now_ns=now_ns))
    return LinkDiff(tuple(inserts), tuple(tombstones))


def alias_diff(
    live: Mapping[AliasKey, LiveAlias],
    wanted: Sequence[AliasAssertion],
    *,
    org: str,
    item: ItemRef,
    writer: Writer,
    reasons: frozenset[str],
    rewrite: bool,
    now: datetime,
    now_ns: int,
) -> AliasDiff:
    """`diff` for an owner's aliases of `reasons`. A wanted alias whose key is live under
    a reason the writer does not own is left to its writer. No tombstone is sent again:
    the owner-keyed table this reads is the view's target, where a tombstone whose block
    was lost still reads live, so it is tombstoned again."""
    inserts: list[AliasWrite] = []
    wanted_keys: set[AliasKey] = set()
    for a in wanted:
        k = (key(org, a.alias_address), a.canonical_address)
        wanted_keys.add(k)
        row = live.get(k)
        if row is None:
            inserts.append(AliasWrite(a, now, now_ns))
        elif row.removed:
            inserts.append(AliasWrite(a, now, passing(now_ns, row.version)))
        elif row.reason in reasons and (
            rewrite or _live_alias_payload(row) != _alias_payload(a, item, writer)
        ):
            inserts.append(AliasWrite(a, row.asserted_at, passing(now_ns, row.version)))
    tombstones = [
        tombstone(row, actor=writer.actor, now=now, now_ns=now_ns)
        for k, row in live.items()
        if k not in wanted_keys and not row.removed and row.reason in reasons
    ]
    return AliasDiff(tuple(inserts), tuple(tombstones))


def _alias_payload(a: AliasAssertion, item: ItemRef, w: Writer) -> tuple[str, ...]:
    return (a.alias_address, str(a.reason), item.source_name, *_identity(w))


def _live_alias_payload(r: LiveAlias) -> tuple[str, ...]:
    return (
        r.alias_address,
        r.reason,
        r.source_name,
        r.agent,
        r.user_id,
        r.session_id,
        r.actor,
        r.source_class,
    )


def cap(
    wanted: Mapping[OwnedKey, LinkAssertion], limit: int
) -> tuple[dict[OwnedKey, LinkAssertion], int]:
    """At most `limit` of `wanted`: the strong links before the leads, each in the order
    given (the contributors' order), and how many were cut."""
    ranked = sorted(wanted.items(), key=lambda ka: ka[1].authority != Authority.STRONG)
    room = max(0, limit)
    return dict(ranked[:room]), max(0, len(ranked) - room)


def _row_bytes(row: Mapping[str, Any]) -> int:
    """A row's estimated insert size: its strings and map entries, and a fixed width."""
    size = _ROW_FIXED_BYTES
    for v in row.values():
        if isinstance(v, str):
            size += len(v)
        elif isinstance(v, Mapping):
            size += sum(len(k) + len(x) for k, x in v.items())
    return size


def statements[R: Mapping[str, Any]](
    per_item: Iterable[tuple[Sequence[R], Sequence[R]]], *, rows_max: int, bytes_max: int
) -> list[list[R]]:
    """The inserts that carry each item's (new versions, tombstones), whole items packed
    in order, each item's new versions before its tombstones, so a reader sees its old
    set or its new one and a failure leaves more links, never fewer. A statement starts
    before an item that would pass either bound; an item past a bound alone is one
    statement, never split."""
    out: list[list[R]] = []
    rows: list[R] = []
    size = 0
    for inserts, tombstones in per_item:
        item = [*inserts, *tombstones]
        if not item:
            continue
        added = sum(_row_bytes(r) for r in item)
        if rows and (len(rows) + len(item) > rows_max or size + added > bytes_max):
            out.append(rows)
            rows, size = [], 0
        rows += item
        size += added
    if rows:
        out.append(rows)
    return out


# The rows one statement of one page of a source's retraction writes at most, the views'
# copies included (a link's tombstone and its two end rows, a facet's tombstone and its
# item-keyed copy): a few seconds of a loaded server, inside the tightest bound a
# statement of it runs under, the per-statement bound of a turn lease or claim
# (`leases.statement_bound`: 9 s under a 60 s claim, 18 s under the two-minute turn
# lease).
RETRACT_PAGE_ROWS: Final = 3_000_000  # not a setting: bounds one statement's work
RETRACT_PAGE_MAX: Final = 50_000  # not a setting: the items of one page at most
# A page holds at most this many times the items of the page before: after a short run
# of sparse items a page grows a step at a time, not straight to RETRACT_PAGE_MAX.
RETRACT_PAGE_GROWTH: Final = 4  # not a setting: as RETRACT_PAGE_MAX
_ROWS_PER_LINK: Final = 3  # a tombstone and its two end rows


def first_page(links_per_item: int) -> int:
    """The items of a retraction's first page: as many as `RETRACT_PAGE_ROWS` holds when
    each item has `links_per_item` links, the most any item may hold. At the cap's upper
    bound (`links_per_item_cap`) its facet rows fit as well: an item's facet values are
    bounded far lower."""
    return max(1, RETRACT_PAGE_ROWS // (_ROWS_PER_LINK * links_per_item))


def next_page(items: int, rows: int, *, floor: int) -> int:
    """The items of a retraction's next page: as many as `RETRACT_PAGE_ROWS` holds at the
    rows per item the page before's largest statement wrote (`items`, `rows`), at most
    `RETRACT_PAGE_GROWTH` times its items and `RETRACT_PAGE_MAX`, and at least `floor`."""
    held = RETRACT_PAGE_ROWS * items // max(rows, 1)
    return max(floor, min(RETRACT_PAGE_MAX, RETRACT_PAGE_GROWTH * items, held))


@dataclass(frozen=True, slots=True)
class WriteCounts:
    """What one write of an owner's links did: the rows written and tombstoned, the
    assertions refused as invalid (attribute, address, validity) and by the registry by
    reason, those past the per-item cap, and every reason counted (the invalid ones, a
    signature stripped, a contributor's drops). The `pending` record of a catch-up copy
    whose derive failed alone carries the `FAILED_ALONE` marker in `reasons` instead."""

    written: int = 0
    retracted: int = 0
    invalid: int = 0
    refused: Mapping[str, int] = field(default_factory=dict)
    capped: int = 0
    reasons: Mapping[str, int] = field(default_factory=dict)
    # the reference extractors' matches dropped before asserting (`Contribution`)
    matches_dropped: int = 0
    # the facet rows written, and the facet values the item's rules dropped
    facets_written: int = 0
    facets_dropped: int = 0

    @classmethod
    def of(
        cls,
        reasons: Mapping[str, int],
        *,
        written: int,
        retracted: int,
        capped: int,
        matches_dropped: int = 0,
        facets_written: int = 0,
        facets_dropped: int = 0,
    ) -> WriteCounts:
        """The counts of a write that counted `reasons`."""
        return cls(
            written=written,
            retracted=retracted,
            invalid=sum(n for r, n in reasons.items() if r in INVALIDS),
            refused={r: n for r, n in reasons.items() if r in REFUSALS},
            capped=capped,
            reasons=dict(reasons),
            matches_dropped=matches_dropped,
            facets_written=facets_written,
            facets_dropped=facets_dropped,
        )

    def derivation(self) -> DerivationCounts:
        """The counts as a derivation record stores them."""
        return DerivationCounts(
            links_written=self.written,
            links_retracted=self.retracted,
            links_invalid=self.invalid,
            links_refused=sum(self.refused.values()),
            links_capped=self.capped,
            matches_dropped=self.matches_dropped,
            facets_written=self.facets_written,
            facets_dropped=self.facets_dropped,
            counts=self.reasons,
        )


@dataclass
class ExtractorCount:
    """What one reference extractor did: the matches it accepted, the link and mention
    outputs it asserted, every candidate or output it did not assert, by reason,
    exclusions included, and the items its scan stopped short in, at the scan budget or
    the reads, so the rest of each went unread."""

    matched: int = 0
    linked: int = 0
    dropped: Counter[str] = field(default_factory=Counter)
    read_in_part: int = 0

    def add(self, other: ExtractorCount) -> None:
        self.matched += other.matched
        self.linked += other.linked
        self.dropped.update(other.dropped)
        self.read_in_part += other.read_in_part

    @classmethod
    def stored(cls, value: object) -> ExtractorCount:
        """The counts a sync state stores, read back; a value of another shape reads as
        none."""
        out = cls()
        if not isinstance(value, Mapping):
            return out
        out.matched = _count(value.get("matched"))
        out.linked = _count(value.get("linked"))
        dropped = value.get("dropped")
        if isinstance(dropped, Mapping):
            out.dropped.update({str(r): n for r, v in dropped.items() if (n := _count(v))})
        out.read_in_part = _count(value.get("read_in_part"))
        return out

    def stored_form(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "linked": self.linked,
            "dropped": dict(self.dropped),
            "read_in_part": self.read_in_part,
        }


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


@dataclass
class FacetRuleCount:
    """What one facet rule did over a turn's items: the values it produced, those it
    dropped, and the items whose template matched no generation."""

    written: int = 0
    dropped: int = 0
    unmatched: int = 0


# not a setting: the ignored machine blocks one sync turn's state lists
BLOCK_ISSUES_KEPT: Final = 20


@dataclass
class LinkTally:
    """One sync turn's sum of its writes' counts, as the source's sync state records it."""

    written: int = 0
    retracted: int = 0
    invalid: int = 0
    capped: int = 0
    refused: Counter[str] = field(default_factory=Counter)
    # each reference extractor's counts, by label (`<origin>/<id>@<version>`)
    extractors: dict[str, ExtractorCount] = field(default_factory=dict)
    # the labels of every extractor the turn's derives ran; None while none read a profile
    running: set[str] | None = None
    # the facet rows written, the facet values dropped, and each facet rule's counts
    facets_written: int = 0
    facets_dropped: int = 0
    facet_rules: dict[str, FacetRuleCount] = field(default_factory=dict)
    # the last BLOCK_ISSUES_KEPT machine blocks the turn's derives ignored, oldest first:
    # {"address", "block", "reason"}
    block_issues: list[dict[str, str]] = field(default_factory=list)

    def add(self, c: WriteCounts) -> None:
        self.written += c.written
        self.retracted += c.retracted
        self.invalid += c.invalid
        self.capped += c.capped
        self.refused.update(c.refused)
        self.facets_written += c.facets_written
        self.facets_dropped += c.facets_dropped

    def add_facets(self, result: FacetResult) -> None:
        """One item's facet values by rule: produced, dropped and unmatched."""
        for rule_id, n in result.produced().items():
            self.facet_rules.setdefault(rule_id, FacetRuleCount()).written += n
        for dropped, n in result.dropped.items():  # `<rule id>:<reason>`
            rule_id = dropped.rpartition(":")[0]
            self.facet_rules.setdefault(rule_id, FacetRuleCount()).dropped += n
        for rule_id, n in result.unmatched.items():
            self.facet_rules.setdefault(rule_id, FacetRuleCount()).unmatched += n

    def add_block_issues(self, address: str, issues: Iterable[tuple[str, str]]) -> None:
        """The blocks one item's derive ignored, as (block rule id, reason), the last
        BLOCK_ISSUES_KEPT of the turn kept."""
        self.block_issues += [{"address": address, "block": b, "reason": r} for b, r in issues]
        del self.block_issues[:-BLOCK_ISSUES_KEPT]

    def add_extractors(self, counts: Mapping[str, ExtractorCount]) -> None:
        for label, c in counts.items():
            self.extractors.setdefault(label, ExtractorCount()).add(c)

    def ran(self, labels: Iterable[str]) -> None:
        """A derive ran the extractors `labels` under the source's profile."""
        self.running = (self.running or set()) | set(labels)

    def extractor_counts(self, stored: object) -> dict[str, dict[str, Any]]:
        """Each extractor's counts since its version first ran: the `stored` ones with
        this turn's added, a label naming one version. Once a derive read the profile, a
        label it no longer runs is dropped."""
        out = {
            str(label): ExtractorCount.stored(v)
            for label, v in (stored.items() if isinstance(stored, Mapping) else ())
        }
        for label, c in self.extractors.items():
            out.setdefault(label, ExtractorCount()).add(c)
        if self.running is not None:
            out = {label: c for label, c in out.items() if label in self.running}
        return {label: c.stored_form() for label, c in sorted(out.items())}

    def detail(self) -> dict[str, Any]:
        return {
            "links_written": self.written,
            "links_retracted": self.retracted,
            "links_invalid": self.invalid,
            "links_capped": self.capped,
            "links_refused": dict(self.refused),
            "facets_written": self.facets_written,
            "facets_dropped": self.facets_dropped,
            "facet_rules": {
                rule_id: {"written": c.written, "dropped": c.dropped, "unmatched": c.unmatched}
                for rule_id, c in sorted(self.facet_rules.items())
            },
            "block_issues": list(self.block_issues),
        }


@dataclass(frozen=True, slots=True)
class DeriveInput:
    """What a contributor reads of a stored item: its stored row, never a fetch."""

    item: ItemRef
    owner_address: str  # canonical(owner_uri)
    title: str
    # the text an agent's read serves of the stored row (`hidden_text.served`): no passage
    # a read leaves out
    text: str
    tags: tuple[str, ...]
    metadata: Mapping[str, Any]
    profile: StoredProfile  # the source's profile: the defaults while none is stored
    writer_is_sync: bool
    # the highest number known under each container prefix of the wave's items
    known_numbers: Mapping[str, int] = field(default_factory=dict)
    # the profile's reference extractors and container rule, compiled before the wave's
    # contributors run; no container rule is None
    extractors: tuple[CompiledExtractor, ...] = ()
    container: ContainerSpec | None = None
    # the ids of the extractors the profile names that this build does not run (a later
    # build's default, a rule it cannot compile): their links are kept as stored
    unloaded: tuple[str, ...] = ()
    # a preview's: the matches kept as notes per item
    notes: int = 0
    # the profile's facet rule patterns and map lookups by rule id, built before the
    # wave's contributors run, and the facet values one item keeps
    # (`knowledge_facets_per_item_max`), read on the event loop; None for an input whose
    # derive runs no facet rule: the facets contributor refuses None when the profile has
    # facet rules
    facet_compiled: Mapping[str, Any] = field(default_factory=dict)
    facet_limit: int | None = None
    # the passages `text` keeps (a hidden slide or sheet, a passage a person shows to
    # agents), offsets into it: no facet value is read of them
    hidden: tuple[tuple[int, int], ...] = ()
    # the ranges of the stored text `text` leaves out, in order (`Served.cuts`): a facet
    # value's span is stored as offsets into the stored text (`hidden_text.stored_span`)
    cuts: tuple[tuple[int, int], ...] = ()
    # for a profile with block rules, the text they read, the row's as the derive holds
    # it (a write's stored text, a dry run's served one), and the passages it hides: no
    # block is read of them but one written as an HTML comment that no other passage
    # overlaps, which the text hides by its form, so a write reads such a block though
    # no read serves it
    block_text: str = ""
    block_hidden: tuple[HiddenSpan, ...] = ()
    # the item's turn map, read on the event loop for a profile with block rules: who
    # wrote each block, offsets into `block_text`
    turn_map: TurnMap | None = None
    # the item's machine blocks under its profile's block rules, read in the
    # contributors' step before any contributor runs; None for a profile with none
    blocks: Evaluated | None = None
    # the source kind's own derive, built for the source's profile (`KindSpec.derive_extra`)
    # once every live replica runs its gate; None otherwise
    kind_derive: Callable[[DeriveInput], Contribution] | None = None


@dataclass(frozen=True, slots=True)
class Contribution:
    """What a contributor asserts for one item, and what it dropped before asserting, by
    reason; a reference extractor's also its matches dropped, its counts by extractor
    label, the asserters whose links it holds and, for a preview, its notes."""

    links: tuple[LinkAssertion, ...] = ()
    aliases: tuple[AliasAssertion, ...] = ()
    counts: Mapping[str, int] = field(default_factory=dict)
    matches_dropped: int = 0
    extractors: Mapping[str, ExtractorCount] = field(default_factory=dict)
    # asserters whose references are unknown, not absent: past a scan's stop, or of an
    # extractor this build does not run (an entry ending in `@`, every version, as `owns`
    # reads it). The write keeps the live links they hold as stored.
    held: frozenset[str] = frozenset()
    notes: tuple[MatchNote, ...] = ()
    # the facets contributor's values and drops; None from every other contributor
    facets: FacetResult | None = None
    # the machine blocks the item's derive ignored, as (block rule id, reason), and
    # every block it read, from the blocks contributor
    block_issues: tuple[tuple[str, str], ...] = ()
    blocks: Evaluated | None = None


@dataclass(frozen=True, slots=True)
class Contributor:
    """One writer of a derive: the profile digest class it reads, the asserter prefixes
    it writes and the pure step that reads an item. A derive owns only its contributors'
    prefixes, so a build never tombstones rows another build's contributors wrote."""

    digest_class: str
    asserters: tuple[str, ...]
    run: Callable[[DeriveInput], Contribution]
    # Whether it reads references in the item's text: it also reads the pages a source's
    # write quoted after it (`server.knowledge.domain.unfurl`), whose links are leads.
    reads_text: bool = False


# --- Reading links -----------------------------------------------------------------------

# The wire bounds of a links read (`models_links.LinksRequest`), which a cursor checks too.
LINKS_DEPTH_WIRE_MAX: Final = 64  # not a setting: knowledge_links_traverse_max_hops bounds a read
LINKS_LIMIT_WIRE_MAX: Final = 20_000  # not a setting: as the node cap's ceiling
CURSOR_CHARS_MAX: Final = 2_048  # not a setting: the cursor's wire bound
# A relation as a read names it: its name, inverse name or an upstream spelling.
RelationName = Annotated[str, Field(min_length=1, max_length=64)]
# The links of one seed sorted by authority, then recency, before any later ones follow in
# key order: the node cap's ceiling, so every seed a read can serve whole is served sorted.
SEED_ORDER_MAX: Final = 20_000  # not a setting: as the node cap's ceiling
DIRECTION_CODE: Final[Mapping[str, int]] = MappingProxyType({"out": 1, "in": 2})
_AUTHORITY_RANK: Final = MappingProxyType({"strong": 0, "lead": 1})
_BASIS_RANK: Final = MappingProxyType({"declared": 0, "decided": 1, "stated": 2, "inferred": 3})
Direction = Literal["out", "in"]


@dataclass(frozen=True, slots=True)
class AuthorityTerms:
    """The one authority rule of a link read, in SQL: `where` (fixed text, never empty)
    keeps the rows a read serves, `served` is the authority each is served at, and
    `params` binds their values."""

    where: str
    served: str
    params: Mapping[str, Any] = field(default_factory=dict, hash=False)


class EndRow(NamedTuple):
    """One row of `item_link_ends` as a read takes it: the assertion seen from `end_key`,
    `direction` saying whether that end is the link's from-end (`out`) or its to-end
    (`in`), and `authority` as served (`AuthorityTerms.served`)."""

    end_key: int
    relation: str
    direction: str
    namespace: str
    owner_uri: str
    asserter: str
    other_key: int
    end_address: str
    other_address: str
    basis: str
    authority: str
    authority_rule: str
    attributes: Mapping[str, str]
    valid_from: datetime
    valid_to: datetime
    asserted_at: datetime

    @property
    def link(self) -> tuple[str, int, int]:
        """The logical link this row is part of at its end: `(relation, direction code,
        other_key)`, the end's key order."""
        return (self.relation, DIRECTION_CODE[self.direction], self.other_key)


class LinkPosition(NamedTuple):
    """Where a node's served links stand: one whole logical link. `rank` 0 (strong) or 1
    (lead) places it in the node's sorted block, where `recency` is minus its newest
    visible assertion in milliseconds; rank 2 places it past the block in key order, with
    `recency` 0. `direction` is the code from the node (1 out, 2 in)."""

    rank: int
    recency: int
    relation: str
    direction: int
    other_key: int

    @property
    def link(self) -> tuple[str, int, int]:
        return (self.relation, self.direction, self.other_key)


class RowPosition(NamedTuple):
    """The last row one page of a key read: the next page of the same read starts past it.
    Never in a cursor: one logical link may hold more rows than a page."""

    relation: str
    direction: int
    other_key: int
    namespace: str
    owner_uri: str
    asserter: str

    @property
    def link(self) -> tuple[str, int, int]:
        return (self.relation, self.direction, self.other_key)


@dataclass(frozen=True, slots=True)
class LogicalLink:
    """One link however many rows assert it, seen from `end_key`: its rows' asserters
    and the items that own them, the strongest authority, that authority's basis and
    attributes, the union of their validity (None: open) and the newest assertion."""

    end_key: int
    direction: Direction
    other_key: int
    other_address: str
    relation: str
    asserters: tuple[str, ...]
    # `(namespace, owner_uri)` of each item whose row asserts it
    owners: tuple[tuple[str, str], ...]
    authority: str
    basis: str
    attributes: Mapping[str, str] = field(hash=False)
    valid_from: datetime | None
    valid_to: datetime | None
    asserted_at: datetime

    @property
    def link(self) -> tuple[str, int, int]:
        """`(relation, direction code, other_key)`: its place in its end's key order."""
        return (self.relation, DIRECTION_CODE[self.direction], self.other_key)

    @property
    def from_key(self) -> int:
        return self.end_key if self.direction == "out" else self.other_key

    @property
    def to_key(self) -> int:
        return self.other_key if self.direction == "out" else self.end_key


def _open(at: datetime) -> datetime | None:
    return None if at.replace(tzinfo=None) == EPOCH else at


def _part(r: EndRow) -> LogicalLink:
    direction: Direction = "out" if r.direction == "out" else "in"
    return LogicalLink(
        r.end_key,
        direction,
        r.other_key,
        r.other_address,
        r.relation,
        (r.asserter,),
        ((r.namespace, r.owner_uri),),
        r.authority,
        r.basis,
        r.attributes,
        _open(r.valid_from),
        _open(r.valid_to),
        r.asserted_at,
    )


def _union(starts: list[datetime | None], *, latest: bool) -> datetime | None:
    """The bound of a union of intervals: open (None) when any part is open."""
    if any(t is None for t in starts):
        return None
    known = [t for t in starts if t is not None]
    return max(known) if latest else min(known)


def _join(parts: Sequence[LogicalLink]) -> LogicalLink:
    """One link of `parts`: the position of the first in key order, every asserter and
    owner once, the strongest authority with the best basis among its parts (declared, decided,
    stated, inferred) and the attributes of its part first in asserter order, validity
    unioned, the newest assertion."""
    if len(parts) == 1:
        return parts[0]
    first = min(parts, key=lambda p: (p.link, p.end_key))
    top = min(_AUTHORITY_RANK.get(p.authority, 2) for p in parts)
    strongest = [p for p in parts if _AUTHORITY_RANK.get(p.authority, 2) == top]
    return LogicalLink(
        first.end_key,
        first.direction,
        first.other_key,
        first.other_address,
        first.relation,
        tuple(sorted({a for p in parts for a in p.asserters})),
        tuple(sorted({o for p in parts for o in p.owners})),
        strongest[0].authority,
        min((p.basis for p in strongest), key=lambda b: _BASIS_RANK.get(b, 4)),
        min(strongest, key=lambda p: p.asserters).attributes,
        _union([p.valid_from for p in parts], latest=False),
        _union([p.valid_to for p in parts], latest=True),
        max(p.asserted_at for p in parts),
    )


def collapse(rows: Iterable[EndRow]) -> list[LogicalLink]:
    """One logical link per `(end, relation, direction, other end)` of `rows`, in the order
    each first appears. A read takes only the rows at the served authority, so a link
    read with `strong` lists no lead asserter."""
    groups: dict[tuple[int, str, int, int], list[LogicalLink]] = {}
    for r in rows:
        groups.setdefault((r.end_key, *r.link), []).append(_part(r))
    return [_join(parts) for parts in groups.values()]


def merge_forms(
    links: Sequence[LogicalLink], nodes: Callable[[LogicalLink], tuple[str, str] | None]
) -> list[LogicalLink]:
    """`links` with those whose two ends resolve to the same nodes (`nodes`: the addresses
    of the nodes a link's end and other end name, None while not known) under one
    relation and direction joined into one: two address forms of one item name one link.
    The joined link keeps its first member's position in key order. A link whose nodes
    are not known stays as it is."""
    groups: dict[tuple[Any, ...], list[LogicalLink]] = {}
    for link in links:
        name = nodes(link) or (link.end_key, link.other_key)
        groups.setdefault((*name, link.relation, link.direction), []).append(link)
    return [_join(parts) for parts in groups.values()]


def render(link: LogicalLink, inverse_of: Callable[[str], str]) -> tuple[str, Direction]:
    """The relation and direction as the link's end node reads them: its own name for a
    link from it, its inverse name (or its own when it has none) for a link to it."""
    if link.direction == "out":
        return link.relation, "out"
    return inverse_of(link.relation) or link.relation, "in"


def _millis(at: datetime) -> int:
    """Milliseconds since the epoch; a naive time is UTC, as ClickHouse answers one."""
    return int((at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() * 1000)


def position_of(link: LogicalLink, *, sorted_block: bool) -> LinkPosition:
    """`link`'s position at its end: in the node's sorted block, or past it in key order."""
    if sorted_block:
        rank = 0 if link.authority == Authority.STRONG else 1
        return LinkPosition(rank, -_millis(link.asserted_at), *link.link)
    return LinkPosition(2, 0, *link.link)


def hub_order(links: Iterable[LogicalLink]) -> list[LogicalLink]:
    """`links` in their served order from the start: strong before lead, the newest
    assertion first, then key order. Read over visible rows only, so a row the reader
    cannot see never moves a link."""
    return sorted(links, key=lambda link: position_of(link, sorted_block=True))


# --- A walk over several hops ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WalkLimits:
    """The bounds of one links read, read from the settings once a request so one read
    never mixes values: the hops it walks, the nodes one answer lists (the items read
    included), the visible links past which a node it reaches is a hub, and the most
    items one step of a derived rule reads from: as many as a links read starts from."""

    max_hops: int
    max_nodes: int
    hub_degree: int
    max_seeds: int


class WalkPoint(NamedTuple):
    """Where a walk stands: the hop, the address key of the node whose links it serves
    there and the position of one of them. A walk serves its links in this order, so a
    point names everything served before it."""

    hop: int
    node: int
    position: LinkPosition


# A position before every link of a node: no assertion is this new.
WALK_START: Final = LinkPosition(0, -(1 << 63), "-", 1, 1)


@dataclass(frozen=True, slots=True)
class FrontierNode:
    """A node a hop expands: its address key and address, the links it serves there in
    served order, and the address of the node each one's other end names, by
    `LogicalLink.link`."""

    key: int
    address: str
    links: Sequence[LogicalLink]
    others: Mapping[tuple[str, int, int], str]


@dataclass(frozen=True, slots=True)
class WalkStep:
    """One link a walk serves: where, the address of the node it is served at, the link
    as that node reads it, the address of its other end, and whether the walk reaches
    that node first here."""

    point: WalkPoint
    node: str
    link: LogicalLink
    other: str
    reaches: bool

    @property
    def edge(self) -> tuple[str, str, str]:
        """The link as the graph holds it once: `(from, to, stored relation)`."""
        ends = (self.node, self.other) if self.link.direction == "out" else (self.other, self.node)
        return (*ends, self.link.relation)


def plan_hop(
    hop: int,
    frontier: Sequence[FrontierNode],
    reached: Collection[str],
    seen: Collection[tuple[str, str, str]],
) -> list[WalkStep]:
    """The links hop `hop` serves, in walk order: its frontier nodes by address key, each
    node's links in served order. A link already served, from either end or at an earlier
    hop (`seen`), is served once; a node reached already (`reached`), or earlier in the
    hop, is not reached again."""
    out: list[WalkStep] = []
    now_reached, now_seen = set(reached), set(seen)
    for node in sorted(frontier, key=lambda n: n.key):
        for link in node.links:
            other = node.others[link.link]
            step = WalkStep(
                WalkPoint(hop, node.key, position_of(link, sorted_block=True)),
                node.address,
                link,
                other,
                other not in now_reached,
            )
            if step.edge in now_seen:
                continue
            now_seen.add(step.edge)
            now_reached.add(other)
            out.append(step)
    return out


def take_steps(
    steps: Sequence[WalkStep], *, after: WalkPoint | None, room: int
) -> tuple[list[WalkStep], bool]:
    """The steps one page serves: those past `after` while they reach `room` new nodes at
    most, and whether `room` stopped the page."""
    kept: list[WalkStep] = []
    for step in steps:
        if after is not None and step.point <= after:
            continue
        if step.reaches:
            if room == 0:
                return kept, True
            room -= 1
        kept.append(step)
    return kept, False


# --- The cursor of a links read ----------------------------------------------------------

CursorMode = Literal["limit", "nodes", "reply"]
_MODES: Final = frozenset({"limit", "nodes", "reply"})
_KEY_MAX: Final = (1 << 64) - 1  # not a setting: an address key is a UInt64


@dataclass(frozen=True, slots=True)
class WalkCursor:
    """Where a links read stopped: the node whose links continue (its address key in
    hex), the hop it is at, the last whole link served there and the time of the first
    page. `limit` continues one node's own links, of a node cut by its limit or of a page
    of them with a `limit` that a cap stopped, `nodes` a read cut by the node cap;
    `reply`, which a read cut by its reply budget issues, continues as `nodes`."""

    mode: CursorMode
    hop: int
    node: str
    after: LinkPosition
    as_of: datetime

    def fields(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "hop": self.hop,
            "node": self.node,
            "after": list(self.after),
            "as_of": self.as_of.astimezone(UTC).isoformat(),
        }

    @classmethod
    def of(cls, fields: Mapping[str, Any]) -> WalkCursor:
        """The cursor of `fields` that `CHECKS` passed."""
        return cls(
            fields["mode"],
            fields["hop"],
            fields["node"],
            LinkPosition(*fields["after"]),
            datetime.fromisoformat(fields["as_of"]),
        )


def node_name(node_key: int) -> str:
    """A node as a cursor names it: its address key in hex, whatever its address's size."""
    return f"{node_key:016x}"


def _whole(value: object, first: int, last: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and first <= value <= last


def _is_mode(value: object) -> bool:
    return value in _MODES


def _is_node(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) == 16 and all(c in "0123456789abcdef" for c in value)
    )


def _is_position(value: object) -> bool:
    if not isinstance(value, list) or len(value) != 5:
        return False
    rank, recency, relation, direction, other_key = value
    return (
        _whole(rank, 0, 2)
        and _whole(recency, -(1 << 63), 0)
        and (rank < 2 or recency == 0)
        and isinstance(relation, str)
        and 0 < len(relation) <= 64
        and _whole(direction, 1, 2)
        and _whole(other_key, 1, _KEY_MAX)
    )


def _is_instant(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


CHECKS: Final[Mapping[str, Check]] = MappingProxyType(
    {
        "mode": _is_mode,
        "hop": lambda v: _whole(v, 1, LINKS_DEPTH_WIRE_MAX),
        "node": _is_node,
        "after": _is_position,
        "as_of": _is_instant,
    }
)


def walk_digest(
    seeds: Sequence[str],
    *,
    relations: Sequence[str] | None,
    authority: str,
    direction: str,
    depth: int,
    limit: int | None,
    as_of: datetime | None = None,
) -> str:
    """The digest a links cursor is bound to: the seeds and every field that selects or
    bounds the links read, so a cursor continues only the read that issued it. `as_of`
    counts only when sent, so a cursor of a read of the present continues on a build that
    reads the present alone."""
    fields: dict[str, Any] = {
        "seeds": list(seeds),
        "relations": None if relations is None else list(relations),
        "authority": authority,
        "direction": direction,
        "depth": depth,
        "limit": limit,
    }
    if as_of is not None:
        fields["as_of"] = as_of.astimezone(UTC).isoformat()
    return filters_digest(fields)
