"""The shard statements of the erasure steps on content namespaces
(docs/architecture/content-shards.md#erasure): the versions a user erasure ends or scrubs,
and the documents a label reach ends versions of, a page at a time in key order. Each goes
through the shard's writer client, which sends it under the decision settings and
sequential consistency. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.domain.content_batch import PERSON_COLUMNS
from server.knowledge.store import vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.memory.domain.trust import names_user

NAMING: Final = "/* content:erasure_naming */"

# A flag for each person column of a version's newest head row that names the user
# (`named_<column>`), and whether a head row names them in any.
_NEWEST_NAMED = ", ".join(
    f"{names_user(f'argMax({c}, head_version)')} AS named_{c}" for c in PERSON_COLUMNS
)
_ANY_NAMED = " OR ".join(map(names_user, PERSON_COLUMNS))
_NAMED = " OR ".join(f"named_{c}" for c in PERSON_COLUMNS)


def _naming_sql(mine: str) -> str:
    """The versions of `$ns` whose newest head row is the user's, or names them in a person
    column, but erased ones, past the key `after`, of `doc_keys` alone when it names any and
    of the documents the shard owns where `mine` keeps them (`vector_codes.owned_term`): the
    versions any head row of which names them, read by their key, then each one's newest
    row, in key order."""
    return f"""{NAMING}
SELECT * FROM (
    SELECT ns_id, doc_key, content_version,
           argMax(source_uri, head_version) AS uri,
           toString(argMax(state, head_version)) AS newest_state,
           argMax(user_id, head_version) AS writer,
           {_NEWEST_NAMED}
    FROM heads
    WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
      AND (ns_id, doc_key, content_version) IN (
          SELECT ns_id, doc_key, content_version FROM heads
          WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
            AND (user_id = {{user_id:String}} OR {_ANY_NAMED}))
      AND (ns_id, doc_key, content_version) > {{after:Tuple(UInt64, FixedString(16), UInt64)}}
      AND (empty({{doc_keys:Array(FixedString(16))}})
           OR doc_key IN {{doc_keys:Array(FixedString(16))}}){mine}
    GROUP BY ns_id, doc_key, content_version
)
WHERE newest_state != 'erased'
  AND (writer = {{user_id:String}} OR {_NAMED})
ORDER BY ns_id, doc_key, content_version
LIMIT {{limit:UInt32}}
"""


# Before every version's key.
START: Final = (0, bytes(16), 0)


@dataclass(frozen=True)
class Naming:
    """A version whose newest head row names a person: its writer (`writer`) or the person
    columns that name them (`named`)."""

    ns_id: int
    doc_key: bytes
    content_version: int
    source_uri: str
    writer: bool
    named: tuple[str, ...]

    @property
    def key(self) -> tuple[int, bytes, int]:
        return (self.ns_id, self.doc_key, self.content_version)


async def naming(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Sequence[int],
    user_id: str,
    spellings: Sequence[str],
    limit: int,
    *,
    after: tuple[int, bytes, int] = START,
    doc_keys: Sequence[bytes] = (),
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> list[Naming]:
    """Up to `limit` versions of `ns_ids` on the shard behind `c` whose newest head row is
    `user_id`'s, or names one of `spellings` (lower-cased) in a person column, in key order
    past `after` (ns_id, doc_key, content_version), of `doc_keys` alone when given, and of
    the documents the shard owns of a namespace of `owned` (`vector_codes.owned_term`); no
    erased version."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": sorted(ns_ids),
        "user_id": user_id,
        "spellings": sorted(spellings),
        "limit": limit,
        "after": tuple(after),
        "doc_keys": sorted(set(doc_keys)),
    }
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    rows = await c.query_all(_naming_sql(mine), params)
    return [
        Naming(
            int(r["ns_id"]),
            bytes(r["doc_key"]),
            int(r["content_version"]),
            str(r["uri"]),
            str(r["writer"]) == user_id,
            tuple(c for c in PERSON_COLUMNS if r[f"named_{c}"]),
        )
        for r in rows
    ]


# -- a label reach -----------------------------------------------------------------------

LABEL_REACHED: Final = "/* content:erasure_label_reached */"


@dataclass(frozen=True)
class Reach:
    """What an erasure of a label namespace reaches in one content namespace: the versions
    whose newest head row holds a label set of `sets` or a removal entry of `entries`, and
    the sets its plan admits (None: every one)."""

    sets: tuple[int, ...]
    entries: tuple[str, ...]
    admitted: tuple[int, ...] | None

    @classmethod
    def of(
        cls, sets: Iterable[int], entries: Iterable[str], admitted: Iterable[int] | None
    ) -> Reach:
        return cls(tuple(sets), tuple(entries), None if admitted is None else tuple(admitted))

    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = {"sets": list(self.sets), "entries": list(self.entries)}
        if self.admitted is not None:
            out["admitted"] = list(self.admitted)
        return out


def _reached(label_set: str, removed: str) -> str:
    """A head row whose label set, the column `label_set`, is one of the reach's sets, or
    whose removal entries, the column `removed`, hold one of its entries."""
    sets = f"{label_set} IN {{sets:Array(UInt64)}}"
    return f"({sets} OR hasAny({removed}, {{entries:Array(String)}}))"


def _versions_sql(reach: Reach, where: str) -> str:
    """Each version of the namespace `$ns_id` by its newest head row, of the documents with
    a head row `reach` reaches, as `where` keeps them, but one an erasure ended, whose rows
    the masking pass takes: an `erased` version, and a `withdrawn` one, whose batch did not
    land, once its newest row keeps no key (an erasure's `cb.ERASED_COLUMNS`). Its address,
    whether it is `withdrawn` or `taken_back`, whether `reach` reaches it (`reached`) and
    whether its plan takes it (`taken`)."""
    taken = (
        "reached" if reach.admitted is None else "reached AND set_id IN {admitted:Array(UInt64)}"
    )
    at = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
    return f"""
SELECT doc_key, content_version, uri, newest = 'withdrawn' AS withdrawn,
       newest = 'taken_back' AS taken_back,
       {_reached("set_id", "removed")} AS reached, {taken} AS taken
FROM (
    SELECT doc_key, content_version,
           argMax(source_uri, head_version) AS uri,
           toString(argMax(state, head_version)) AS newest,
           argMax(wrapped_key, head_version) AS wrapped,
           argMax(label_set_id, head_version) AS set_id,
           argMax(reach_removed, head_version) AS removed
    FROM heads
    WHERE {at}{where} AND doc_key IN (
        SELECT doc_key FROM heads
        WHERE {at}{where} AND {_reached("label_set_id", "reach_removed")})
    GROUP BY doc_key, content_version
)
WHERE newest != 'erased' AND (newest != 'withdrawn' OR wrapped != '')"""


@dataclass(frozen=True)
class ReachedDocument:
    """A document with a version a label reach takes, and the versions the erasure ends of
    it: every one when its latest version is taken, else the taken ones alone. The latest
    version is the newest that is neither withdrawn nor taken back (`label_reached`)."""

    doc_key: bytes
    source_uri: str
    versions: tuple[int, ...]


def _reach_params(
    org_id: int, ns_id: int, reach: Reach, owned: Mapping[int, tuple[int, int]] | None
) -> tuple[dict[str, Any], str]:
    """The parameters of `_versions_sql` and its `where`, which keeps the documents the
    shard owns of a namespace of `owned` (`vector_codes.owned_term`)."""
    params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, **reach.params()}
    return params, vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))


async def label_reached(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    reach: Reach,
    limit: int,
    *,
    after: bytes | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> list[ReachedDocument]:
    """Up to `limit` documents of `ns_id` on the shard behind `c` with a version `reach`
    takes, in key order past the document `after`, of those the shard owns where `owned`
    keeps them, each with the versions the erasure ends. The latest version that is neither
    withdrawn nor taken back decides between all and the taken ones, as in the cell: a
    withdrawn version never heads its document, and a move's take-back deletes the copy's
    row of the cell's `loom.documents` (`move._remove_copy`)."""
    params, where = _reach_params(org_id, ns_id, reach, owned)
    params["limit"] = limit
    if after is not None:
        params["after"] = after
        where += " AND doc_key > {after:FixedString(16)}"
    rows = await c.query_all(
        f"""{LABEL_REACHED}
SELECT doc_key, argMax(uri, content_version) AS address,
       if(argMaxIf(taken, content_version, NOT withdrawn AND NOT taken_back),
          groupArray(content_version),
          groupArrayIf(content_version, taken)) AS versions
FROM ({_versions_sql(reach, where)})
GROUP BY doc_key
HAVING countIf(taken) > 0
ORDER BY doc_key
LIMIT {{limit:UInt32}}""",
        params,
    )
    return [
        ReachedDocument(bytes(r["doc_key"]), str(r["address"]), tuple(sorted(r["versions"])))
        for r in rows
    ]


async def count_outside(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    reach: Reach,
    *,
    leaving: Mapping[bytes, Sequence[int]] | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> int:
    """The versions of `ns_id` on the shard behind `c` that `reach` reaches and its plan
    leaves, of the documents the shard owns where `owned` keeps them, less those `leaving`
    names (doc_key -> versions): a held document's, whose wait ends them."""
    params, where = _reach_params(org_id, ns_id, reach, owned)
    outside = (
        f"SELECT count() AS n FROM ({_versions_sql(reach, where)}) WHERE reached AND NOT taken"
    )
    n = await _count(c, outside, params)
    pairs = sorted((k, v) for k, vs in (leaving or {}).items() for v in vs)
    named = " AND (doc_key, content_version) IN {pairs:Array(Tuple(FixedString(16), UInt64))}"
    for part in ch_params.chunks(pairs):
        n -= await _count(c, outside + named, {**params, "pairs": part})
    return n


async def _count(c: ch.ContentShardClient, sql: str, params: dict[str, Any]) -> int:
    rows = await c.query_all(f"{LABEL_REACHED}\n{sql}", params)
    return int(rows[0]["n"]) if rows else 0
