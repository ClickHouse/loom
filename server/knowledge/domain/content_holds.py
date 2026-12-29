"""Legal holds on a content namespace's shard heads, as values and SQL
(docs/architecture/legal-holds.md#holds-on-content-shards): the targets of its active holds
as its shard statements bind them, and the fragments that find what they keep.

A hold names a document as main's holds do (`server.knowledge.domain.legal_holds`): by a
`source:<name>` tag of its head, its address, or the repository whose document set holds it.
Its head is its newest head row that is not erased or withdrawn, so a deleted document's
tombstone counts and an erased version names nothing. A hold keeps a version that it names
and whose newest head is not `erased`, `withdrawn` or `taken_back`, but only while it holds
a key that opens it once its source key is gone: a source or repository target keeps the
source keys that seal the versions it names, a document target each named version's document
key (a `held_keys` row on the shard). The hold rule ends with an `erased` head every version
whose sealing key is gone and that no active hold keeps (`rule_statement`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final
from uuid import UUID

from server.code.domain.index.repo_documents import ADDRESS_ROOT, address_prefix
from server.core import ch_params
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import GROUP_ZERO
from server.knowledge.domain.content_seal import DOC_ADDRESS_BYTES, doc_address
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import SOURCE_TAG_PREFIX, source_tag

# The newest states of a version no hold keeps: an erased one, and the rows of a batch that
# never headed its document.
UNKEPT_STATES: Final = ("erased", "withdrawn", "taken_back")
# The states the hold rule ends: a version a reader may still open.
ENDED_BY_RULE: Final = ("live", "superseded", "deleted")

_NEWEST = "(content_version, head_version)"
_UNKEPT = "(" + ", ".join(f"'{s}'" for s in UNKEPT_STATES) + ")"
# The text of a repository document's address up to its second colon, `repo-doc:<id>:`:
# the prefix a repository target names (`address_prefix`). '' for any other address.
_REPO_PREFIX = (
    f"if(startsWith(uri, '{ADDRESS_ROOT}'), "
    f"substring(uri, 1, position(uri, ':', {len(ADDRESS_ROOT) + 1})), '')"
)


@dataclass(frozen=True)
class Targets:
    """Hold targets as tables one statement joins: (name, hold_no) of each source tag and
    repository address prefix, and (doc_key, hold_no) of each document, each bound in as
    many parameters as it needs (`ch_params.bound_rows`), and those parameters."""

    names: str
    docs: str
    params: dict[str, Any]


@dataclass(frozen=True)
class ShardHolds:
    """The active holds of one content namespace, as its shard statements bind them: each
    source tag, document key and repository address prefix a hold names, with its number."""

    tags: tuple[tuple[str, int], ...] = ()
    docs: tuple[tuple[bytes, int], ...] = ()
    repos: tuple[tuple[str, int], ...] = ()

    def empty(self) -> bool:
        return not (self.tags or self.docs or self.repos)

    @property
    def key_holds(self) -> frozenset[int]:
        """The holds that keep source keys: those with a source or repository target."""
        return frozenset(h for _, h in (*self.tags, *self.repos))

    @property
    def doc_holds(self) -> frozenset[int]:
        """The holds that keep document keys: those with a document target."""
        return frozenset(h for _, h in self.docs)

    @property
    def holds(self) -> frozenset[int]:
        return self.key_holds | self.doc_holds

    def covers(self, other: ShardHolds) -> bool:
        """Whether each target of `other`, with its hold, is one of these: what a step read
        from these keeps everything `other` keeps."""
        return (
            set(other.tags) <= set(self.tags)
            and set(other.docs) <= set(self.docs)
            and set(other.repos) <= set(self.repos)
        )

    def of_docs(self, doc_keys: Collection[bytes]) -> ShardHolds:
        """These holds with the document targets of `doc_keys` alone: all a statement over
        those documents' heads compares."""
        return replace(self, docs=tuple(p for p in self.docs if p[0] in doc_keys))

    def bound(self) -> Targets:
        """The targets as tables a statement joins. A namespace's active holds may name
        more targets than one form field carries, and a statement that compared each head
        with every target would hold a copy of the list for each row it reads."""
        params: dict[str, Any] = {}
        names = ch_params.bound_rows(
            params,
            "held_names",
            ("name", "hold_no"),
            ("String", "UInt32"),
            (*self.tags, *self.repos),
        )
        docs = ch_params.bound_rows(
            params, "held_docs", ("doc_key", "hold_no"), ("FixedString(16)", "UInt32"), self.docs
        )
        return Targets(names, docs, params)


NO_HOLDS: Final = ShardHolds()


def shard_holds(held: HeldSet) -> ShardHolds:
    """`held`'s targets as a content namespace's shard statements bind them: a source by its
    tag, a document by its address's shard key, a repository by its address prefix."""

    def pairs[T](found: Mapping[str, tuple[int, ...]], key: Any) -> tuple[tuple[T, int], ...]:
        return tuple(sorted((key(v), h) for v, holds in found.items() for h in holds))

    return ShardHolds(
        tags=pairs(held.sources, source_tag),
        docs=pairs(held.docs, doc_address),
        repos=pairs(held.repos, address_prefix),
    )


def bucket_range(bucket: int, writer_buckets: int) -> tuple[bytes, bytes]:
    """The first and last document keys of writer bucket `bucket` of `writer_buckets`, as
    `content_directory.doc_bucket` places a key by its first 8 bytes, big-endian: a range of
    the heads' primary key."""
    if not 0 <= bucket < writer_buckets:
        raise ValueError("a bucket is one of its namespace's writer buckets")
    first = -(-(bucket << 64) // writer_buckets)
    last = -(-((bucket + 1) << 64) // writer_buckets) - 1
    rest = DOC_ADDRESS_BYTES - 8
    return first.to_bytes(8, "big") + bytes(rest), last.to_bytes(8, "big") + b"\xff" * rest


def named_sql(where: str, targets: Targets) -> str:
    """(doc_key, by_key, by_doc) of each document of the heads `where` selects that a hold
    of `targets` names: the holds that name it by a source or repository target, and those
    that name it by a document target. Each head's source tags and address prefix are
    joined to the target tables, so the cost grows with the heads and the targets, not
    with their product."""
    return f"""
SELECT doc_key, by_key, by_doc FROM (
    SELECT h.doc_key AS doc_key,
           arraySort(arrayDistinct(groupArrayArray(k.holds))) AS by_key,
           any(d.by_doc) AS by_doc
    FROM (
        SELECT doc_key, name FROM (
            SELECT doc_key, any(source_uri) AS uri,
                   argMaxIf(tags, {_NEWEST}, state NOT IN ('erased', 'withdrawn')) AS newest_tags
            FROM heads WHERE {where}
            GROUP BY doc_key
        )
        ARRAY JOIN arrayPushBack(
            arrayFilter(x -> startsWith(x, '{SOURCE_TAG_PREFIX}'), newest_tags), {_REPO_PREFIX}
        ) AS name
    ) AS h
    LEFT JOIN (
        SELECT name, groupArray(hold_no) AS holds FROM ({targets.names}) GROUP BY name
    ) AS k ON k.name = h.name
    LEFT JOIN (
        SELECT doc_key, arraySort(groupArray(hold_no)) AS by_doc FROM ({targets.docs})
        GROUP BY doc_key
    ) AS d ON d.doc_key = h.doc_key
    GROUP BY h.doc_key
)
WHERE notEmpty(by_key) OR notEmpty(by_doc)"""


def kept_versions_sql(where: str, targets: Targets) -> str:
    """(doc_key, content_version, source_uri, source_id, key_no, wrapped_key_base64, by_key,
    by_doc) of each version of the heads `where` selects that a hold of `targets` names and
    whose newest head is not of `UNKEPT_STATES`, with the key its newest head records."""
    return f"""
SELECT v.doc_key AS doc_key, v.content_version AS content_version, v.uri AS source_uri,
       v.source_id AS source_id, v.key_no AS key_no,
       base64Encode(v.wrapped_key) AS wrapped_key_base64, n.by_key AS by_key, n.by_doc AS by_doc
FROM (
    SELECT doc_key, content_version, any(source_uri) AS uri,
           toString(argMax(state, head_version)) AS newest,
           argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key
    FROM heads WHERE {where}
    GROUP BY doc_key, content_version
) AS v
INNER JOIN ({named_sql(where, targets)}) AS n ON n.doc_key = v.doc_key
WHERE v.newest NOT IN {_UNKEPT} AND v.wrapped_key != ''"""


# A namespace's heads, or those of a writer bucket's key range, or of the keys given.
NAMESPACE: Final = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
BUCKET: Final = (
    f"{NAMESPACE} AND doc_key >= {{first:FixedString(16)}} AND doc_key <= {{last:FixedString(16)}}"
)
KEYED: Final = f"{NAMESPACE} AND doc_key IN {{doc_keys:Array(FixedString(16))}}"


def bucket_params(bucket: int, writer_buckets: int) -> dict[str, bytes]:
    """The parameters of `BUCKET` for bucket `bucket` of `writer_buckets`."""
    first, last = bucket_range(bucket, writer_buckets)
    return {"first": first, "last": last}


def source_keys_sql(targets: Targets) -> str:
    """(source_id, key_no, hold_no) of each source key that seals a version of a writer
    bucket's key range (`BUCKET`) that a source or repository target of `targets` names:
    what the key transaction re-wraps."""
    return (
        "/* content:hold_source_keys */ SELECT DISTINCT source_id, key_no, "
        f"arrayJoin(by_key) AS hold_no FROM ({kept_versions_sql(BUCKET, targets)}) "
        "WHERE notEmpty(by_key)"
    )


def lacking_sql(targets: Targets) -> str:
    """(doc_key_hex, content_version, source_uri, source_id, key_no, wrapped_key_base64,
    hold_no) of each version of the documents `{doc_keys}` a document target of `targets`
    names whose `held_keys` row of that hold is not on the shard."""
    return f"""/* content:held_keys_lacking */
SELECT hex(doc_key) AS doc_key_hex, content_version, source_uri, source_id, key_no,
       wrapped_key_base64, hold_no
FROM ({kept_versions_sql(KEYED, targets)}) ARRAY JOIN by_doc AS hold_no
WHERE (doc_key, content_version, hold_no) NOT IN (
    SELECT doc_key, content_version, hold_no FROM held_keys WHERE {KEYED})"""


HELD_KEYS_READ: Final = (
    "/* content:held_keys_read */ SELECT hex(doc_key) AS doc_key_hex, content_version, hold_no, "
    "base64Encode(wrapped_key) AS wrapped_key_base64 FROM held_keys FINAL "
    f"WHERE {NAMESPACE} AND (doc_key, content_version) IN "
    "{versions:Array(Tuple(FixedString(16), UInt64))} AND hold_no IN {holds:Array(UInt32)}"
)


# The `held_keys` rows of the versions given, of any hold: a read opens a version through
# the row of a hold Postgres finds active.
HELD_KEYS_ANY: Final = (
    "/* content:held_keys_open */ SELECT hex(doc_key) AS doc_key_hex, content_version, "
    "hold_no, base64Encode(wrapped_key) AS wrapped_key_base64 FROM held_keys FINAL "
    f"WHERE {NAMESPACE} AND (doc_key, content_version) IN "
    "{versions:Array(Tuple(FixedString(16), UInt64))}"
)


def named_read_sql(targets: Targets) -> str:
    """The holds of `targets` that name each of the documents `{doc_keys}`: a user erasure's
    skip."""
    return (
        "/* content:hold_named */ SELECT hex(doc_key) AS doc_key_hex, by_key, by_doc "
        f"FROM ({named_sql(KEYED, targets)})"
    )


def _literal(value: Any) -> str:
    """An erased column's value (`cb.ERASED_COLUMNS`) as SQL: group 0, a placeholder person,
    or empty."""
    if value == GROUP_ZERO:
        return f"toFixedString(unhex('{GROUP_ZERO.hex()}'), 16)"
    if isinstance(value, str) and value.isalnum() or value == "-":
        return f"'{value}'"
    if value in ("", b""):
        return "''"
    if value == []:
        return "[]"
    if isinstance(value, int):
        return str(value)
    raise ValueError(f"an erased column's value {value!r} has no literal")


# Every head column an `erased` head of the rule writes: the version's newest row's, but the
# columns an erased head clears (`cb.ERASED_COLUMNS`), its state and its head version.
_RULE_COLUMNS: Final = tuple(
    c for c in cb.HEAD_ROW if c not in ("org_id", "ns_id", "doc_key", "content_version")
)
_COPIED: Final = tuple(
    c for c in _RULE_COLUMNS if c not in ("head_version", "state", *cb.ERASED_COLUMNS)
)


def _rule_column(column: str) -> str:
    if column == "head_version":
        return "v.top + 1"
    if column == "state":
        return "'erased'"
    if column in cb.ERASED_COLUMNS:
        return _literal(cb.ERASED_COLUMNS[column])
    return f"v.newest_{column}"


def rule_statement(
    guard: str,
    org_id: int,
    ns_id: int,
    holds: ShardHolds,
    live: Sequence[tuple[UUID, int]],
    kept: Sequence[tuple[UUID, int, int]],
) -> tuple[str, dict[str, Any]]:
    """The hold rule over a writer bucket's key range (`BUCKET`) of the namespace, and all
    its parameters except the bucket's range (`bucket_params`), sent while the step holds
    the bucket's lease: an `erased` head, one head version above the newest, with no key,
    for every version whose newest head is of `ENDED_BY_RULE`, whose sealing key is not one
    of `live` (source_id, key_no), and that no hold of `holds` keeps. A hold keeps a version
    it names when it holds the key that opens it: a source or repository target its source
    key (`kept`, (source_id, key_no, hold_no) of the rows Postgres holds), a document target
    its `held_keys` row. `guard` is the placement guard of an erasure's head insert
    (`content_placement.head_guard`), or a restore's `1`. Each list is a table bound in as
    many parameters as it needs, once for every bucket."""
    targets = holds.bound()
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_id": ns_id,
        "doc_holds": sorted(holds.doc_holds),
        **targets.params,
    }
    live_rows = ch_params.bound_rows(
        params, "live", ("source_id", "key_no"), ("UUID", "UInt16"), sorted(set(live))
    )
    kept_rows = ch_params.bound_rows(
        params,
        "kept",
        ("source_id", "key_no", "hold_no"),
        ("UUID", "UInt16", "UInt32"),
        sorted(set(kept)),
    )
    newest = ",\n           ".join(
        f"argMax({c}, head_version) AS newest_{c}" for c in ("key_no", *_COPIED)
    )
    columns = ", ".join(("org_id", "ns_id", "doc_key", "content_version", *_RULE_COLUMNS))
    values = ", ".join(_rule_column(c) for c in _RULE_COLUMNS)
    ended = "(" + ", ".join(f"'{s}'" for s in ENDED_BY_RULE) + ")"
    sql = f"""/* content:hold_rule */
INSERT INTO heads ({columns})
SELECT v.org_id, v.ns_id, v.doc_key, v.content_version, {values}
FROM (
    SELECT org_id, ns_id, doc_key, content_version, max(head_version) AS top,
           toString(argMax(state, head_version)) AS newest_now,
           {newest}
    FROM heads WHERE {BUCKET}
    GROUP BY org_id, ns_id, doc_key, content_version
) AS v
LEFT JOIN ({named_sql(BUCKET, targets)}) AS n ON n.doc_key = v.doc_key
LEFT JOIN (
    SELECT source_id, key_no, groupArray(hold_no) AS holds FROM ({kept_rows})
    GROUP BY source_id, key_no
) AS s ON s.source_id = v.newest_source_id AND s.key_no = v.newest_key_no
LEFT JOIN (
    SELECT doc_key, content_version, groupArray(hold_no) AS holds FROM held_keys
    WHERE {BUCKET} AND hold_no IN {{doc_holds:Array(UInt32)}}
    GROUP BY doc_key, content_version
) AS k ON k.doc_key = v.doc_key AND k.content_version = v.content_version
WHERE v.newest_now IN {ended}
  AND (v.newest_source_id, v.newest_key_no) NOT IN ({live_rows})
  AND NOT hasAny(s.holds, n.by_key)
  AND NOT hasAny(k.holds, n.by_doc)
  AND {guard}
SETTINGS join_use_nulls = 0"""
    return sql, params
