"""The shard statements of the erasure steps on content namespaces
(docs/architecture/content-shards.md#erasure): the versions a user erasure ends or scrubs.
Each goes through the shard's writer client, which sends it under the decision settings
and sequential consistency. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.core import ch
from server.knowledge.domain.content_batch import PERSON_COLUMNS
from server.memory.domain.trust import PRINCIPAL_KINDS

NAMING: Final = "/* content:erasure_naming */"


def _names(column: str) -> str:
    """A person column (`kind:subject`) naming the user under one of their spellings
    (`spellings`, lower-cased), as the erasure's `predicates.names_user` compares it."""
    return (
        "has({spellings:Array(String)},"
        f" lowerUTF8(replaceRegexpOne({column}, '{PRINCIPAL_KINDS}', '')))"
    )


# A flag for each person column of a version's newest head row that names the user
# (`named_<column>`), and whether a head row names them in any.
_NEWEST_NAMED = ", ".join(
    f"{_names(f'argMax({c}, head_version)')} AS named_{c}" for c in PERSON_COLUMNS
)
_ANY_NAMED = " OR ".join(map(_names, PERSON_COLUMNS))
_NAMED = " OR ".join(f"named_{c}" for c in PERSON_COLUMNS)
# The versions of `$ns` whose newest head row is the user's, or names them in a person
# column, but erased ones: the versions any head row of which names them, read by their
# key, then each one's newest row. A version a user erasure ended or scrubbed is not read
# again, so each page reads the versions left.
_NAMING = f"""{NAMING}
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
    GROUP BY ns_id, doc_key, content_version
)
WHERE newest_state != 'erased'
  AND (writer = {{user_id:String}} OR {_NAMED})
ORDER BY ns_id, doc_key, content_version
LIMIT {{limit:UInt32}}
"""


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


async def naming(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Sequence[int],
    user_id: str,
    spellings: Sequence[str],
    limit: int,
) -> list[Naming]:
    """Up to `limit` versions of `ns_ids` on the shard behind `c` whose newest head row
    is `user_id`'s, or names one of `spellings` (lower-cased) in a person column, in key
    order; no erased version."""
    rows = await c.query_all(
        _NAMING,
        {
            "org_id": org_id,
            "ns": sorted(ns_ids),
            "user_id": user_id,
            "spellings": sorted(spellings),
            "limit": limit,
        },
    )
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
