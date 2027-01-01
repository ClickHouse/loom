"""The shard statements of the erasure steps on content namespaces
(docs/architecture/content-shards.md#erasure): the versions a user erasure ends or scrubs, a
page at a time in key order. Each goes through the shard's writer client, which sends it
under the decision settings and sequential consistency. ClickHouse-only and Loom Lite never
call this module.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import ch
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
