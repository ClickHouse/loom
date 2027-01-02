"""A content namespace writer's batch, as values (docs/architecture/content-writers.md).
Pure: no I/O.

A batch is a list of entries, each a change to one document of the writer's bucket: a new
content version, a head change that keeps its content (a narrowing, `hidden_visible`, a
label), a deletion, a restore, a take-back, an erasure, rows of the per-document tables
for a stored version alone (a carry), whose sealed columns the writer seals under the
version's document key (`seal_carried`), or a source turn's sync entries alone. Each entry
names the head it was built on (`over`) and the versions it carries columns from
(`built_from`), and the batch checks both against the heads it reads before it writes
anything (`check`), as main's commit checks its writer's read. It also inserts the vectors
the embedder returned for the bucket's documents (`Embedded`), each only while its
version's head is `live` (`landing`). Its rows are
inserted in a fixed order (`INSERT_ORDER`): the batch log first, every row a version needs,
then the heads, its commit point, then the sync entries. A head row's `head_version` is the
writer's epoch above its batch number within the epoch (`head_version`), so every holder's
rows sort above the one before it.
"""

from __future__ import annotations

import base64
import json
import math
import time
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

from server.core.vectors.prefix import CONTENT_DIMS, parse_prefix_label
from server.erasure.domain import scopes
from server.knowledge.domain.access_groups import GROUP_ZERO, Group, Member
from server.knowledge.domain.content_postings import CORPUS_TERM, Chunk, Posting, posting_rows
from server.knowledge.domain.content_seal import (
    DIRECT,
    DocumentKey,
    doc_address,
    place,
    seal,
    unseal,
)
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan
from server.knowledge.domain.legal_holds import HeldSet, source_names_of
from server.knowledge.domain.segments import Segment, window_text

# A batch number is the low 32 bits of `head_version`; a holder whose counter would pass
# the last one releases its lease and takes it again, under a new epoch.
EPOCH_SHIFT: Final = 32
LAST_BATCH: Final = (1 << EPOCH_SHIFT) - 1
LAST_EPOCH: Final = (1 << 32) - 1

# The tables a batch inserts before its heads, in the order it sends them; they go out
# concurrently, and every one is acknowledged before the head insert starts. The batch log
# leaves the code rows out, which a restore's replay codes again.
BEFORE_HEADS: Final = (
    "segments",
    "vectors",
    "vector_codes",
    "vector_codes_org",
    "chunk_terms",
    "postings",
    "pair_postings",
    "term_df",
    "datasets",
    "dataset_rows",
    "discussion_turns",
    "document_parses",
    "document_anchors",
    "document_facets",
    "document_facet_items",
    "document_links",
    "document_link_targets",
    "document_marks",
    "document_mark_events",
    "document_open_marks",
    "item_derivations",
    "knowledge_held_items",
    "item_links",
    "item_link_ends",
    "address_aliases",
    "address_alias_owners",
    "link_audit_labels",
    "embed_queue",
    "access_groups",
    "access_members",
    "access_principal_groups",
    "held_keys",
    "hold_waits",
    "document_blobs",
    "metering",
)
INSERT_ORDER: Final = (*BEFORE_HEADS, "heads", "sync_entries")
# Rows the batch log never carries: recomputed by a restore's replay.
NOT_LOGGED: Final = frozenset({"vector_codes", "vector_codes_org"})
# The key of a logged `term_df` row that names its delta's deduplication token, which a
# replay inserts the delta under.
TERM_DF_TOKEN: Final = "dedup_token"
# The state of a head that closes a batch that did not land: it never names an
# acknowledged state of its document.
WITHDRAWN: Final = "withdrawn"
# The state of a version its writer took back: its document then has no head until a
# write heads it again.
TAKEN_BACK: Final = "taken_back"


def head_version(epoch: int, batch: int) -> int:
    """The `head_version` of batch `batch` of epoch `epoch`."""
    if not 0 <= epoch <= LAST_EPOCH or not 0 <= batch <= LAST_BATCH:
        raise ValueError("an epoch and a batch number are each 32 bits")
    return epoch << EPOCH_SHIFT | batch


def epoch_of(version: int) -> int:
    return version >> EPOCH_SHIFT


def batch_of(version: int) -> int:
    return version & LAST_BATCH


def version_past(past: int, now_ns: int | None = None) -> int:
    """A new version's `content_version`: the writer's clock in nanoseconds, above `past`,
    the largest content version among its document's head rows, as main's commit makes a
    document version."""
    return max(time.time_ns() if now_ns is None else now_ns, past + 1)


class Op(StrEnum):
    """What an entry does to its document."""

    WRITE = "write"  # a new content version, live; the one it replaces superseded
    METADATA = "metadata"  # a new head row for the same content version
    DELETE = "delete"  # `deleted`, which a restore undoes
    RESTORE = "restore"  # `live` again, with its postings, pairs and term counts
    TAKE_BACK = "take_back"  # a writer's take-back of its own version, `taken_back`
    ERASE = "erase"  # an erasure step's `erased` head, deletion evidence
    SCRUB = "scrub"  # an erasure step's head row naming no erased person, its state kept
    CARRY = "carry"  # rows of the `CARRIED` tables for a stored version, and no head row
    SYNC = "sync"  # a source turn's sync entries alone, and no head row


# The head states an op writes for the version it acts on.
STATE_OF: Final = MappingProxyType(
    {
        Op.WRITE: "live",
        Op.METADATA: "",  # keeps the version's state
        Op.DELETE: "deleted",
        Op.RESTORE: "live",
        Op.TAKE_BACK: TAKEN_BACK,
        Op.ERASE: "erased",
        Op.SCRUB: "",
        Op.CARRY: "",  # writes no head row
        Op.SYNC: "",  # writes no head row
    }
)
# The ops an erasure step sends, which the writer runs ahead of its queued batches.
ERASURE_OPS: Final = frozenset({Op.ERASE, Op.SCRUB})
# The head columns that name a person other than the version's writer: a user erasure's
# scrub sets them, and only them.
PERSON_COLUMNS: Final = tuple(scopes.PERSON_COLUMNS)

# The head columns an entry may set. The writer sets the keys, `head_version`, `state`,
# `writer_bucket`, `access_group` and the sealing columns; `ins_time` is the server's.
HEAD_COLUMNS: Final = frozenset(
    {
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "source_uri",
        "source_link",
        "source_id",
        "title",
        "tags",
        "revision",
        "content_sha256",
        "actor",
        "source_class",
        "author_kind",
        "hidden_checked",
        "hidden_visible",
        "hidden_reviewed",
        "hidden_visible_by",
        "hidden_visible_at",
        "published_by",
        "protected_by",
        "protected_at",
        "protected_channel",
        "retention_days",
        "org_retention_days",
        "warm_days",
        "input_namespaces",
        "label_set_id",
        "reach_removed",
        "derived_from_run",
        "access_checked_at",
    }
)


# Every column a head row is inserted with, at its default where a row leaves it out:
# one insert's rows share their columns. `ins_time` is the server's.
HEAD_DEFAULTS: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "source_link": "",
        "source_id": DIRECT,
        "title": "",
        "tags": [],
        "revision": 0,
        "content_sha256": "",
        "erased_hashes": [],
        "wrapped_key": b"",
        "key_no": 0,
        "enc": "",
        "actor": "",
        "source_class": "",
        "author_kind": "",
        "hidden_checked": 0,
        "hidden_visible": [],
        "hidden_reviewed": [],
        "hidden_visible_by": "",
        "hidden_visible_at": None,
        "published_by": "",
        "protected_by": "",
        "protected_at": None,
        "protected_channel": "",
        "retention_days": 0,
        "org_retention_days": 0,
        "warm_days": 0,
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "derived_from_run": "",
        "access_checked_at": "",
    }
)
HEAD_KEYS: Final = (
    "org_id",
    "ns_id",
    "doc_key",
    "content_version",
    "head_version",
    "state",
    "org",
    "namespace",
    "writer_bucket",
    "source_uri",
    "access_group",
)
HEAD_ROW: Final = (*HEAD_KEYS, *HEAD_DEFAULTS)
# What an `erased` head changes of its version's newest row. It keeps the version's keys,
# address, revision and content hashes as deletion evidence, and holds no key, no sealed
# metadata, no title, tag or link, and no person; it names group 0, not the version's
# group, so no group is kept for it.
ERASED_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "access_group": GROUP_ZERO,
        "wrapped_key": b"",
        "key_no": 0,
        "enc": "",
        "title": "",
        "source_link": "",
        "tags": [],
        "user_id": "-",
        "session_id": "-",
        "actor": "",
        "hidden_visible": [],
        "hidden_reviewed": [],
        **dict.fromkeys(PERSON_COLUMNS, ""),
    }
)

# The cell's per-document tables whose rows of a content document its shard holds
# (`census.CONTENT_MOVED`), each with its sort key after (org_id, ns_id), which places the
# values its sealed columns hold (`seal_carried`) and which a replay finds a row by
# (tests/unit/test_content_replay.py checks them against schemas/content_schema.sql).
PER_DOCUMENT: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "datasets": ("doc_key", "content_version", "dataset_id"),
        "dataset_rows": ("doc_key", "content_version", "dataset_id", "snapshot_id", "row_id"),
        "discussion_turns": ("doc_key", "revision"),
        "document_parses": ("doc_key",),
        "document_anchors": ("code_namespace", "path", "qualified_name", "doc_key", "anchor_key"),
        "document_facets": ("field", "value", "doc_key"),
        "document_facet_items": ("doc_key", "field", "value"),
        "document_links": ("doc_key", "kind", "edge_id"),
        "document_link_targets": ("target_namespace", "target_key", "kind", "doc_key", "edge_id"),
        "document_marks": ("doc_key", "cause", "mark_id"),
        "document_mark_events": ("repo_id", "day", "doc_key", "mark_id"),
        "document_open_marks": ("doc_key", "section_key", "cause"),
        "item_derivations": ("doc_key",),
        "knowledge_held_items": ("doc_key", "match_hmac"),
        "item_links": ("doc_key", "asserter", "relation", "to_key", "from_key"),
        "item_link_ends": ("end_key", "relation", "direction", "other_key", "doc_key", "asserter"),
        "address_aliases": ("alias_key", "canonical_address", "doc_key"),
        "address_alias_owners": ("doc_key", "alias_key", "canonical_address"),
        "link_audit_labels": ("source_name", "extractor_id", "extractor_version", "sample_id"),
    }
)
# A per-document table's column that holds the document's text or a participant, sealed
# under the document key, ends so; an entry holds its value plain.
SEALED_SUFFIX: Final = "_enc"

# The tables whose rows an entry carries, a write's or a carry's (the per-document tables, a
# hold's kept key and wait, an upload's sealed original), each with the version columns the
# writer fills in for the version it writes or carries them for.
CARRIED: Final = MappingProxyType(
    {
        **dict.fromkeys(PER_DOCUMENT, ("doc_key", "content_version")),
        "held_keys": ("doc_key", "content_version"),
        "hold_waits": ("doc_key",),
        "document_blobs": (),
    }
)


def _key_part(value: Any) -> int | str | bytes:
    """A sort key value as a sealed value's place takes it: a UUID and a day as text."""
    if isinstance(value, int | str | bytes):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"a sort key column holds a {type(value).__name__}")


def seals(table: str, row: Mapping[str, Any]) -> bool:
    """Whether `row` of `table` holds a column the writer seals."""
    return table in PER_DOCUMENT and any(c.endswith(SEALED_SUFFIX) for c in row)


def _places(table: str, row: Mapping[str, Any], org_id: int, ns_id: int) -> Callable[[str], bytes]:
    """The place of each sealed column of `row` of `table`: the row's ids, document and
    version and the rest of its sort key (`PER_DOCUMENT`), so a value opens in no other
    row."""
    rest = [
        _key_part(row[c]) for c in PER_DOCUMENT[table] if c not in ("doc_key", "content_version")
    ]
    doc_key, version = bytes(row["doc_key"]), int(row["content_version"])
    return lambda column: place(table, column, org_id, ns_id, doc_key, version, *rest)


def seal_carried(
    table: str, row: Mapping[str, Any], key: DocumentKey | None, org_id: int, ns_id: int
) -> dict[str, Any]:
    """`row` of `table`, its version's columns filled in, as its shard stores it: each
    sealed column of a per-document table, which an entry holds plain, sealed under its
    version's document key `key` at its own place (`_places`). ValueError for a row with a
    sealed column and no key."""
    if not seals(table, row):
        return dict(row)
    if key is None:
        raise ValueError(f"a {table} row seals its text under its version's document key")
    at = _places(table, row, org_id, ns_id)
    out = dict(row)
    for c, value in row.items():
        if c.endswith(SEALED_SUFFIX):
            out[c] = seal(value, key, at(c))
    return out


def open_carried(
    table: str, row: Mapping[str, Any], key: DocumentKey, org_id: int, ns_id: int
) -> dict[str, Any]:
    """`row` of `table` as its shard stores it, with each sealed column opened under its
    plain name, the inverse of `seal_carried`: `row` holds the rest of the table's sort key
    (`PER_DOCUMENT`), its document key and its version. SealBroken for a value sealed under
    another key or at another place."""
    at = _places(table, row, org_id, ns_id)
    out: dict[str, Any] = {}
    for c, value in row.items():
        if c.endswith(SEALED_SUFFIX):
            out[c.removesuffix(SEALED_SUFFIX)] = unseal(str(value), key, at(c))
        else:
            out[c] = value
    return out


def unseal_carried(
    table: str, row: Mapping[str, Any], key: DocumentKey, org_id: int, ns_id: int
) -> dict[str, Any]:
    """`row` of `table` as its shard stores it, each sealed column opened under its own
    name, the inverse of `seal_carried`: the values an entry carries, where `open_carried`
    names them plain for a reader. An empty sealed column, one a row left at its default,
    stays empty."""
    if table not in PER_DOCUMENT:
        return dict(row)
    at = _places(table, row, org_id, ns_id)
    return {
        c: unseal(str(v), key, at(c)) if c.endswith(SEALED_SUFFIX) and v else v
        for c, v in row.items()
    }


def head_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` as a head insert sends it: every column of `HEAD_ROW`, at its default where
    `row` leaves it out."""
    merged = {**HEAD_DEFAULTS, **row}
    return {c: merged[c] for c in HEAD_ROW}


@dataclass(frozen=True)
class Read:
    """The head an entry was built on: its content version and head version."""

    content_version: int
    head_version: int


@dataclass(frozen=True)
class Entry:
    """One change to one document. `head` holds the head columns it sets (`HEAD_COLUMNS`),
    `sealed` the head's metadata the writer seals in `enc`. A `WRITE` carries its segments,
    each chunk's embedding context and its access group; every other op acts on
    `content_version`, and a `METADATA` change may carry a new access group; a `RESTORE`
    carries its version's segments and contexts to index them again. `built_from` names the
    (doc_key, content_version) pairs it carries columns from, `rows` the rows of the
    `CARRIED` tables it writes. `erasure`: an erasure step's entry (`ERASURE_OPS`), which
    the writer runs ahead of its queued batches; a `SCRUB` sets person columns alone. A
    `CARRY` writes its rows for `content_version` and nothing else, so they reach the batch
    log, which a restore replays. `sync`: a source turn's sync entries, which the batch
    inserts after its heads; a `SYNC` carries them alone, its `source_uri` only choosing its
    writer bucket. `changed_at`: when the upstream last changed a write's document, which
    its org's embedding cap reads (`embed_controls`); None for a direct write, changed when
    it is written. `retiring`: the live documents its op deletes after it (a move's copy,
    its source), which the documents quota counts against what it adds, as main's
    `org_quota.retiring` does."""

    source_uri: str
    op: Op
    over: Read | None = None
    built_from: tuple[tuple[bytes, int], ...] = ()
    expected_revision: int | None = None
    content_version: int = 0
    revision: int = 0
    content_sha256: str = ""
    head: Mapping[str, Any] = field(default_factory=dict)
    sealed: Mapping[str, Any] = field(default_factory=dict)
    segments: tuple[Segment, ...] = ()
    contexts: tuple[str, ...] = ()
    group: Group | None = None
    source_id: UUID = DIRECT
    erased_hashes: tuple[str, ...] = ()
    sync: tuple[Mapping[str, Any], ...] = ()
    rows: Mapping[str, tuple[Mapping[str, Any], ...]] = field(default_factory=dict)
    erasure: bool = False
    changed_at: datetime | None = None
    retiring: int = 0

    def __post_init__(self) -> None:
        unknown = set(self.head) - HEAD_COLUMNS
        if unknown:
            raise ValueError(f"an entry sets head columns it may not: {sorted(unknown)}")
        if set(self.rows) - set(CARRIED):
            raise ValueError(f"an entry carries rows of tables it may not: {sorted(self.rows)}")
        if len(self.contexts) != len(self.segments):
            raise ValueError("an entry carries a context for each of its chunks")
        if self.op is Op.WRITE:
            if not self.segments:
                raise ValueError("a write carries its segments")
            if self.group is None:
                raise ValueError("a write carries its access group")
        elif self.op is Op.SYNC:
            if not self.sync or self.content_version or self.head or self.rows or self.segments:
                raise ValueError("a sync entry carries a turn's sync entries, and only them")
        elif self.content_version <= 0:
            raise ValueError(f"a {self.op} names the content version it acts on")
        elif self.segments and self.op is not Op.RESTORE:
            raise ValueError("only a write, or a restore that re-indexes, carries segments")
        if self.erasure != (self.op in ERASURE_OPS):
            raise ValueError("an erasure step's entries erase or scrub, and only they")
        if self.op is Op.SCRUB and (not self.head or set(self.head) - set(PERSON_COLUMNS)):
            raise ValueError("a scrub sets person columns, and only them")
        if self.op is Op.CARRY and (not self.rows or self.head or self.sealed or self.sync):
            raise ValueError("a carry writes rows of the carried tables, and only them")
        if self.changed_at is not None and self.changed_at.tzinfo is None:
            raise ValueError("an entry's changed_at names its time zone")

    @property
    def doc_key(self) -> bytes:
        return doc_address(self.source_uri)


@dataclass(frozen=True)
class StoredHead:
    """The newest head row of one (document, content version), as step 1 reads it."""

    doc_key: bytes
    content_version: int
    head_version: int
    state: str
    revision: int
    content_sha256: str
    erased_hashes: tuple[str, ...]
    tags: tuple[str, ...]
    row: Mapping[str, Any]


def stored_head(row: Mapping[str, Any]) -> StoredHead:
    return StoredHead(
        bytes(row["doc_key"]),
        int(row["content_version"]),
        int(row["head_version"]),
        str(row["state"]),
        int(row["revision"]),
        str(row["content_sha256"]),
        tuple(row["erased_hashes"]),
        tuple(row["tags"]),
        MappingProxyType(dict(row)),
    )


class Refusal(StrEnum):
    """Why an entry is not written. Nothing of it is."""

    ERASED = "erased"  # DocumentErased: an erasure removed what it was built from
    MOVED = "head_moved"  # HeadMoved: the document's head is past the one it read
    CONFLICT = "conflict"  # its expected_revision is not the live revision
    HELD = "legal_hold"  # LEGAL_HOLD: it would delete a held document or drop its tag
    HOLDS_UNREADABLE = "holds_unreadable"  # HOLDS_UNREADABLE: every document is held
    ABSENT = "absent"  # it acts on a version the shard holds no head of
    # QUOTA_EXCEEDED: it would take its org past a limit of its content namespaces, by
    # unit: its documents, its bytes stored, or the bytes it may write in an hour, which
    # frees itself as the hour ends.
    QUOTA_DOCUMENTS = "quota_exceeded:documents"
    QUOTA_STORED_BYTES = "quota_exceeded:stored_bytes"
    QUOTA_WRITTEN_BYTES = "quota_exceeded:written_bytes_per_hour"


@dataclass(frozen=True)
class Embedded:
    """A vector the embedder returned for one chunk of one version, with what its `vectors`
    row holds: its int8 values and scale, the digest of its embedding input and its chunk's
    `hidden` flag and passage. The bucket's writer inserts it in its next batch while the
    version's head is `live`. ValueError for values that are not int8 or not as many as the
    dimensions of the model's `prefix:<dims>:` label, or of an endpoint's model (any other
    label, `CONTENT_DIMS`), or a scale that is negative or not finite: a bad vector fails
    where it is made, never the batch that would insert it."""

    doc_key: bytes
    content_version: int
    chunk: int
    model: str
    values: tuple[int, ...]
    scale: float
    input_hmac: bytes
    hidden: bool
    hidden_passage: int

    def __post_init__(self) -> None:
        parsed = parse_prefix_label(self.model)
        dims = CONTENT_DIMS if parsed is None else parsed[0]
        if dims != len(self.values):
            raise ValueError(f"{len(self.values)} values are not a vector of {self.model!r}")
        if min(self.values) < -128 or max(self.values) > 127:
            raise ValueError("a vector of record holds int8 values")
        if not (math.isfinite(self.scale) and self.scale >= 0):
            raise ValueError("a vector of record's scale is finite and not negative")

    @property
    def version(self) -> tuple[bytes, int]:
        return (self.doc_key, self.content_version)


def landing(
    vectors: Sequence[Embedded],
    heads: Iterable[StoredHead],
    models: Sequence[str],
    written: Iterable[Mapping[str, Any]] = (),
) -> list[bool]:
    """Which of `vectors` a batch inserts: those of one of the namespace's `models` whose
    version's newest head, as step 1 read it, is `live`, unless a head row the batch writes
    (`written`) ends that version. A vector of a version that ended after it was queued, or
    of a model a switch retired, is dropped."""
    live = {(h.doc_key, h.content_version) for h in heads if h.state == "live"}
    ended = {
        (bytes(h["doc_key"]), int(h["content_version"])) for h in written if h["state"] != "live"
    }
    return [v.model in models and v.version in live and v.version not in ended for v in vectors]


def by_document(heads: Iterable[StoredHead]) -> dict[bytes, list[StoredHead]]:
    out: dict[bytes, list[StoredHead]] = {}
    for h in heads:
        out.setdefault(h.doc_key, []).append(h)
    return out


def current(heads: Sequence[StoredHead]) -> StoredHead | None:
    """A document's head, as its readers take it: the newest row of its newest content
    version. A head change acts on the head's version alone, so this is the row its newest
    batch wrote, but for an erasure step's row of an older version, which leaves the head
    in place. A `withdrawn` row is skipped: it closes a batch that did not land, under a
    later head version than the acknowledged head it leaves in place. None when there is
    no row, or when the newest is `erased` or `taken_back`, as no read serves either: a
    take-back leaves its document with no head, and the version it superseded stays
    superseded."""
    head = max(
        (h for h in heads if h.state != WITHDRAWN),
        key=lambda h: (h.content_version, h.head_version),
        default=None,
    )
    return None if head is None or head.state in ("erased", TAKEN_BACK) else head


def live_revision(heads: Sequence[StoredHead]) -> int:
    """The document's live revision, 0 when no version of it is live."""
    live = [h for h in heads if h.state == "live"]
    return max(live, key=lambda h: h.content_version).revision if live else 0


def _erased(entry: Entry, docs: Mapping[bytes, Sequence[StoredHead]]) -> bool:
    """Whether an erasure removed what `entry` was built on: its own revision or content
    hash has an erased head, or so does the version it acts on, the version it read or one
    it carries columns from."""
    own = docs.get(entry.doc_key, ())
    gone = [h for h in own if h.state == "erased"]
    if entry.revision and any(h.revision == entry.revision for h in gone):
        return True
    hashes = {s for h in gone for s in (h.content_sha256, *h.erased_hashes) if s}
    if entry.content_sha256 and entry.content_sha256 in hashes:
        return True
    pairs = list(entry.built_from)
    if entry.op is not Op.WRITE:
        pairs.append((entry.doc_key, entry.content_version))
    if entry.over is not None:
        pairs.append((entry.doc_key, entry.over.content_version))
    erased = {
        (h.doc_key, h.content_version) for hs in docs.values() for h in hs if h.state == "erased"
    }
    return any(p in erased for p in pairs)


def check(entries: Sequence[Entry], heads: Iterable[StoredHead]) -> list[Refusal | None]:
    """Step 1: each entry's refusal against the heads read under sequential consistency, or
    None to write it. An erasure step's entry is refused only for a version with no head.
    Any other op treats a withdrawn or taken-back version as one with none, and a head
    change acts only on the head it read: a row it wrote for another version would sort
    above the head and replace it. Of two entries of one document in a batch, both built on
    its head, the second is refused as moved: the first commits. A carry changes no head
    (`_carry_refusal`), and a turn's sync entries alone are never refused."""
    docs = by_document(heads)
    out: list[Refusal | None] = []
    taken: set[bytes] = set()
    for e in entries:
        own = docs.get(e.doc_key, [])
        if e.op is Op.SYNC:
            out.append(None)
            continue
        if e.op is Op.CARRY:
            out.append(_carry_refusal(e, own))
            continue
        # A withdrawn version was never acknowledged, and a taken-back one has no head:
        # only an erasure step acts on either.
        versions = {
            h.content_version for h in own if h.state not in (WITHDRAWN, TAKEN_BACK) or e.erasure
        }
        if e.op is not Op.WRITE and e.content_version not in versions:
            out.append(Refusal.ABSENT)
            continue
        if e.op in ERASURE_OPS:
            out.append(None)
            continue
        if _erased(e, docs):
            out.append(Refusal.ERASED)
            continue
        head = current(own)
        read = None if head is None else Read(head.content_version, head.head_version)
        elsewhere = e.op is not Op.WRITE and (
            head is None or head.content_version != e.content_version
        )
        if read != e.over or elsewhere or e.doc_key in taken:
            out.append(Refusal.MOVED)
            continue
        if e.expected_revision is not None and e.expected_revision != live_revision(own):
            out.append(Refusal.CONFLICT)
            continue
        taken.add(e.doc_key)
        out.append(None)
    return out


def carries_document_rows(entry: Entry) -> bool:
    """Whether `entry` carries rows of a per-document table (`PER_DOCUMENT`)."""
    return any(t in PER_DOCUMENT for t in entry.rows)


def _carry_refusal(entry: Entry, own: Sequence[StoredHead]) -> Refusal | None:
    """A carry's refusal: ABSENT for a version with no head row. A legal hold's rows go onto
    a version whatever its newest head's state. Per-document rows do not go onto an erased
    version (ERASED), nor onto a withdrawn or taken-back one, which has no head (ABSENT): a
    carry writes no head row, so the masking pass, which takes an ended version's rows by
    the head rows that end it, would never take them."""
    found = [h for h in own if h.content_version == entry.content_version]
    if not found:
        return Refusal.ABSENT
    if not carries_document_rows(entry):
        return None
    state = max(found, key=lambda h: h.head_version).state
    if state == "erased":
        return Refusal.ERASED
    return Refusal.ABSENT if state in (WITHDRAWN, TAKEN_BACK) else None


def held(entry: Entry, heads: Sequence[StoredHead], holds: HeldSet | None) -> Refusal | None:
    """Step 2: an entry that deletes a held document, or writes a head without a
    `source:<name>` tag a hold keeps it by, is refused as held. A write's head carries the
    tags it names, none when it names none; a head change keeps the stored tags unless it
    names others. `holds` None: they could not be read, or more were active than a build
    takes, so every document is held. An erasure step and a take-back are not a caller's
    deletion, and a carry and a turn's sync entries write no head: they are never refused
    here."""
    if entry.op in (*ERASURE_OPS, Op.TAKE_BACK, Op.RESTORE, Op.CARRY, Op.SYNC):
        return None
    head = current(heads)
    if head is None:
        return None
    before = source_names_of(head.tags)
    if entry.op is Op.WRITE or "tags" in entry.head:
        after = source_names_of(entry.head.get("tags", ()))
    else:
        after = before
    deletes = entry.op is Op.DELETE
    if not deletes and before <= after:
        return None
    if holds is None:
        return Refusal.HOLDS_UNREADABLE
    if deletes and holds.covers(before, entry.source_uri):
        return Refusal.HELD
    dropped = before - after
    return Refusal.HELD if dropped and holds.covers(dropped, entry.source_uri) else None


def chunk_terms(doc_key: bytes, rows: Iterable[Any]) -> list[dict[str, Any]]:
    """The `chunk_terms` rows of the postings (`content_postings.Posting`) of one version of
    document `doc_key`, a row a chunk: the low 32 bits of each of its term ids, the term's
    count in it at the same position, and its length. The corpus posting names no term."""
    chunks: dict[tuple[int, int, int, int], dict[str, Any]] = {}
    for p in rows:
        if p.term == CORPUS_TERM:
            continue
        found = chunks.setdefault(
            (p.org_id, p.ns_id, p.content_version, p.chunk),
            {"terms": [], "tfs": [], "chunk_length": p.chunk_length},
        )
        found["terms"].append(p.term & 0xFFFFFFFF)
        found["tfs"].append(p.term_count)
    return [
        {
            "org_id": org_id,
            "ns_id": ns_id,
            "doc_key": doc_key,
            "content_version": version,
            "chunk": chunk,
            **found,
        }
        for (org_id, ns_id, version, chunk), found in chunks.items()
    ]


def postings_and_pairs(
    *,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    group_index: int,
    segments: Sequence[Segment],
    contexts: Sequence[str],
) -> tuple[list[Posting], list[Posting]]:
    """The postings and the pairs (`content_postings.posting_rows`) of a version from its
    segments, in chunk order, and their contexts, as a write, a restore and the cutover copy
    index it: a chunk's text is its window's, and its hidden mark and passage are its
    segment's."""
    chunks = [
        Chunk(
            s.chunk,
            window_text(segments, i),
            contexts[i],
            ChunkMark(reason=s.hidden_reason, hidden=s.hidden),
        )
        for i, s in enumerate(segments)
    ]
    postings, pairs = posting_rows(
        org_id=org_id,
        ns_id=ns_id,
        doc_key=doc_key,
        content_version=content_version,
        group_index=group_index,
        chunks=chunks,
    )
    # A mark built without its passage gives 0, so only a chunk whose segment names one
    # takes new rows.
    passages = {s.chunk: s.hidden_passage for s in segments if s.hidden_passage}
    if passages:
        postings = [_with_passage(p, passages) for p in postings]
        pairs = [_with_passage(p, passages) for p in pairs]
    return postings, pairs


def _with_passage(p: Posting, passages: Mapping[int, int]) -> Posting:
    passage = passages.get(p.chunk)
    return p if passage is None else p._replace(hidden_passage=passage)


# A restore's marker: a `pass_sets` row in a partition no pass run's number takes, naming
# the deleted version a restore makes live again and the head it read. The batch inserts it
# before the version's rows, so a masking delete that could take them reads it and leaves
# the version while the restore's head can still land; a later run stages the version of
# one that did not land (docs/architecture/content-shards.md#the-masking-pass). No TTL takes
# a marker: it leaves with its namespace's drop.
RESTORES_RUN: Final = 0
RESTORING: Final = "restoring"


def restore_marker(
    ids: Mapping[str, Any], names: Mapping[str, Any], h: StoredHead
) -> dict[str, Any]:
    """The marker of a restore of stored version `h`, in the namespace `ids` and `names`
    give."""
    return {
        **ids,
        **names,
        "run": RESTORES_RUN,
        "kind": RESTORING,
        "doc_key": h.doc_key,
        "content_version": h.content_version,
        "head_version": h.head_version,
    }


# -- the batch log's payload ----------------------------------------------------------------


# The types JSON holds as they are, which `_plain` returns unchanged, but for a float that
# is not finite (`_finite`).
_JSON: Final = frozenset({str, int, float, bool, type(None)})
# The types `_plain` tags, each as a dict of one key.
_TAGGED: Final = frozenset({bytes, UUID, datetime, date, Decimal})
# A row whose values are all of these is encoded as it stands (`_encoded`).
_FLAT: Final = _JSON | _TAGGED
# Not a setting: the rows of one encode (`_encoded`), which holds the GIL from its start to
# its end. It bounds only that hold, a few milliseconds; no operator has a reason to tune it.
_ENCODE_ROWS: Final = 1000


def _finite(value: Any) -> bool:
    """Whether `value` is anything but a float that is not finite, which JSON holds as no
    number: a turn with no confidence holds NaN."""
    return type(value) is not float or math.isfinite(value)


def _plain(value: Any) -> Any:
    if not _finite(value):
        return {"f": repr(value)}
    if type(value) in _JSON:
        return value
    if isinstance(value, bytes):
        return {"b": base64.b64encode(value).decode()}
    if isinstance(value, UUID):
        return {"u": str(value)}
    if isinstance(value, datetime):
        return {"t": value.isoformat()}
    if isinstance(value, date):
        return {"day": value.isoformat()}
    if isinstance(value, Decimal):  # a dataset's number slot
        return {"dec": str(value)}
    if isinstance(value, (list, tuple)):
        if _JSON.issuperset(map(type, value)) and all(map(_finite, value)):
            return list(value)
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {"d": {k: _plain(v) for k, v in value.items()}}
    return value


def _tagged(value: Any) -> Any:
    """The tag `_plain` gives a value of `_TAGGED`, as the encoder's `default`: the encoder
    calls it for a value JSON does not hold."""
    if type(value) not in _TAGGED:
        raise TypeError(f"a batch log holds no {type(value).__name__}")
    return _plain(value)


_ENCODER: Final = json.JSONEncoder(separators=(",", ":"), sort_keys=True, default=_tagged)


def _encoded(rows: Sequence[Mapping[str, Any]]) -> str:
    """`rows` as a JSON array holds them, less its brackets, each value as `_plain` gives
    it. A dict whose values are all of `_FLAT` is encoded as it stands, its tagged values by
    the encoder's `default`, so no copy of it is made; any other row through `_plain`. The
    rows are encoded `_ENCODE_ROWS` at a time: a payload built on a worker thread then
    leaves the event loop the GIL between them."""
    out = []
    for i in range(0, len(rows), _ENCODE_ROWS):
        part = [
            r
            if type(r) is dict and _FLAT.issuperset(map(type, r.values()))
            else {k: _plain(v) for k, v in r.items()}
            for r in rows[i : i + _ENCODE_ROWS]
        ]
        out.append(_ENCODER.encode(part)[1:-1])
    return ",".join(out)


def _value(value: Any) -> Any:
    if isinstance(value, list):
        return [_value(v) for v in value]
    if isinstance(value, dict):
        if "b" in value:
            return base64.b64decode(value["b"])
        if "u" in value:
            return UUID(value["u"])
        if "t" in value:
            return datetime.fromisoformat(value["t"])
        if "day" in value:
            return date.fromisoformat(value["day"])
        if "dec" in value:
            return _number(value["dec"])
        if "f" in value:
            return float(value["f"])
        return {k: _value(v) for k, v in value["d"].items()}
    return value


def _number(text: Any) -> Decimal:
    """A dataset number slot's value; ValueError for one that is not a number, as the
    other tags' values raise."""
    try:
        return Decimal(text)
    except InvalidOperation as e:
        raise ValueError("a number slot holds no number") from e


def payload(rows: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    """A batch log's payload: every row the batch inserts, by table, as inserted (sealed
    where sealed), less the tables `NOT_LOGGED` names; a `term_df` row also names its
    delta's deduplication token (`TERM_DF_TOKEN`). The text is `json.dumps` of the tables'
    rows, each value as `_plain` gives it, with sorted keys and no spaces."""
    tables = [
        f"{_ENCODER.encode(table)}:[{_encoded(rows[table])}]"
        for table in sorted(rows)
        if table not in NOT_LOGGED and rows[table]
    ]
    return "{" + ",".join(tables) + "}"


_DECODER: Final = json.JSONDecoder()


def rows_of(text: str) -> dict[str, list[dict[str, Any]]]:
    """The rows a batch log's payload holds, by table, as the batch inserted them, parsed a
    row a call (`_rows_at`)."""
    found: dict[str, list[dict[str, Any]]] = {}
    at = 1
    while text.startswith('"', at):
        table, at = _DECODER.raw_decode(text, at)
        found[table], at = _rows_at(text, at + 1)
        at += 1
    return found


def heads_of(text: str) -> list[dict[str, Any]]:
    """`rows_of(text).get("heads", [])`, reading no table after the heads. A payload holds
    its tables in sorted order and without spaces, so the postings and pairs, most of a
    large payload, come after the heads and are never parsed."""
    at = 1
    while text.startswith('"', at):
        table, at = _DECODER.raw_decode(text, at)
        if table > "heads":
            break
        if table == "heads":
            return _rows_at(text, at + 1)[0]
        _, at = _array_at(text, at + 1, lambda item: item)
        at += 1
    return []


def _rows_at(text: str, at: int) -> tuple[list[dict[str, Any]], int]:
    """`_array_at` of a table's rows, each value as the batch inserted it (`_value`). Column
    names are interned per table."""
    names: dict[str, str] = {}

    def row(found: dict[str, Any]) -> dict[str, Any]:
        return {names.setdefault(k, k): _value(v) for k, v in found.items()}

    return _array_at(text, at, row)


def _array_at[T](text: str, at: int, item: Callable[[Any], T]) -> tuple[list[T], int]:
    """The JSON array that starts at `at` in `text`, each item as `item` makes it, and the
    index just past it. One `raw_decode` an item, so a worker thread hands the GIL back
    between items."""
    items = []
    at += 1
    while text[at] != "]":
        found, at = _DECODER.raw_decode(text, at)
        items.append(item(found))
        if text[at] == ",":
            at += 1
    return items, at + 1


def same_columns(rows: Sequence[Mapping[str, Any]]) -> list[Sequence[Mapping[str, Any]]]:
    """`rows` in groups that share their columns, in order: one insert's rows do. When every
    row has row 0's columns, the one group is `rows` itself, not a copy."""
    if rows:
        first = rows[0].keys()
        if all(r.keys() == first for r in rows):
            return [rows]
    groups: dict[frozenset[str], list[Mapping[str, Any]]] = {}
    for r in rows:
        groups.setdefault(frozenset(r), []).append(r)
    return list(groups.values())


def version_of(head: Mapping[str, Any]) -> tuple[bytes, int]:
    """The (doc_key, content_version) a head row names."""
    return bytes(head["doc_key"]), int(head["content_version"])


def withdrawn(
    heads: Iterable[Mapping[str, Any]], has_head: Container[tuple[bytes, int]], version: int
) -> list[dict[str, Any]]:
    """The `withdrawn` heads, at head version `version`, that close a batch that did not
    land, whose head rows were `heads`: one for each version they name that has no head
    (`has_head`), which only that batch could have made. A version with a head keeps its
    acknowledged one."""
    return [
        head_row({**h, "head_version": version, "state": WITHDRAWN})
        for h in heads
        if version_of(h) not in has_head
    ]


# -- an entry forwarded to its writer -------------------------------------------------------


def entry_to_wire(e: Entry) -> Any:
    """`e` as JSON values, for a write forwarded to its bucket's holder (`entry_from_wire`
    reads it back)."""
    group = e.group
    return _plain(
        {
            "source_uri": e.source_uri,
            "op": e.op.value,
            "over": None if e.over is None else [e.over.content_version, e.over.head_version],
            "built_from": [list(p) for p in e.built_from],
            "expected_revision": e.expected_revision,
            "content_version": e.content_version,
            "revision": e.revision,
            "content_sha256": e.content_sha256,
            "head": dict(e.head),
            "sealed": dict(e.sealed),
            # Every field of a segment but its context, which a write carries apart.
            "segments": [
                {k: v for k, v in asdict(s).items() if k != "context"} for s in e.segments
            ],
            "contexts": list(e.contexts),
            "group": None
            if group is None
            else {
                "id": group.id,
                "source_id": group.source_id,
                "access_json": group.access_json,
                "namespace_wide": group.namespace_wide,
                "members": [[m.principal, m.fetch_only] for m in group.members],
            },
            "source_id": e.source_id,
            "erased_hashes": list(e.erased_hashes),
            "sync": [dict(r) for r in e.sync],
            "rows": {t: [dict(r) for r in found] for t, found in e.rows.items()},
            "erasure": e.erasure,
            "changed_at": e.changed_at,
            "retiring": e.retiring,
        }
    )


def vector_to_wire(v: Embedded) -> Any:
    """`v` as JSON values, for vectors forwarded to their bucket's holder."""
    return _plain(asdict(v))


def vector_from_wire(value: Any) -> Embedded:
    """A vector `vector_to_wire` wrote; ValueError, KeyError, TypeError or AttributeError
    for one that is not."""
    d = _value(value)
    return Embedded(
        doc_key=bytes(d["doc_key"]),
        content_version=int(d["content_version"]),
        chunk=int(d["chunk"]),
        model=str(d["model"]),
        values=tuple(int(x) for x in d["values"]),
        scale=float(d["scale"]),
        input_hmac=bytes(d["input_hmac"]),
        hidden=bool(d["hidden"]),
        hidden_passage=int(d["hidden_passage"]),
    )


# A forwarded segment carries every field of the build that sent it, and a build that
# predates a new field reads past it (`entry_from_wire`).
_SEGMENT_FIELDS: Final = frozenset(f.name for f in fields(Segment))
_SPAN_FIELDS: Final = frozenset(f.name for f in fields(HiddenSpan))


def _known(d: Mapping[str, Any], names: frozenset[str]) -> dict[str, Any]:
    """The entries of `d` whose keys are in `names`."""
    return {k: v for k, v in d.items() if k in names}


def entry_from_wire(value: Any) -> Entry:
    """An entry `entry_to_wire` wrote; ValueError, KeyError, TypeError or AttributeError
    for one that is not."""
    d = _value(value)
    g = d["group"]
    return Entry(
        source_uri=str(d["source_uri"]),
        op=Op(d["op"]),
        over=None if d["over"] is None else Read(int(d["over"][0]), int(d["over"][1])),
        built_from=tuple((bytes(k), int(v)) for k, v in d["built_from"]),
        expected_revision=d["expected_revision"],
        content_version=int(d["content_version"]),
        revision=int(d["revision"]),
        content_sha256=str(d["content_sha256"]),
        head=d["head"],
        sealed=d["sealed"],
        segments=tuple(
            Segment(
                **{
                    **_known(s, _SEGMENT_FIELDS),
                    "path": tuple(s["path"]),
                    "speakers": tuple(s["speakers"]),
                    "blanks": tuple((int(a), int(b)) for a, b in s["blanks"]),
                    "spans": tuple(HiddenSpan(**_known(h, _SPAN_FIELDS)) for h in s["spans"]),
                }
            )
            for s in d["segments"]
        ),
        contexts=tuple(d["contexts"]),
        group=None
        if g is None
        else Group(
            bytes(g["id"]),
            g["source_id"],
            str(g["access_json"]),
            bool(g["namespace_wide"]),
            tuple(Member(bytes(p), bool(f)) for p, f in g["members"]),
        ),
        source_id=d["source_id"],
        erased_hashes=tuple(d["erased_hashes"]),
        sync=tuple(d["sync"]),
        rows={str(t): tuple(found) for t, found in d["rows"].items()},
        erasure=bool(d["erasure"]),
        changed_at=d["changed_at"],
        retiring=int(d["retiring"]),
    )
