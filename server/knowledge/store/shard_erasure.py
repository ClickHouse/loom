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

NAMING: Final = "/* content:erasure_naming */"

# A version names a person by its writer's `user_id`, or by a person column, compared
# lower-cased with the person's spellings.
_PERSON = " OR ".join(f"lower({c}) IN {{names:Array(String)}}" for c in PERSON_COLUMNS)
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
           {", ".join(f"argMax({c}, head_version) AS newest_{c}" for c in PERSON_COLUMNS)}
    FROM heads
    WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
      AND (ns_id, doc_key, content_version) IN (
          SELECT ns_id, doc_key, content_version FROM heads
          WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}
            AND (user_id = {{user_id:String}} OR {_PERSON}))
    GROUP BY ns_id, doc_key, content_version
)
WHERE newest_state != 'erased' AND (writer = {{user_id:String}} OR (
    newest_state != 'withdrawn'
    AND ({" OR ".join(f"lower(newest_{c}) IN {{names:Array(String)}}" for c in PERSON_COLUMNS)})))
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
    names: Sequence[str],
    limit: int,
) -> list[Naming]:
    """Up to `limit` versions of `ns_ids` on the shard behind `c` whose newest head row
    is `user_id`'s, or names one of `names` (lower-cased) in a person column, in key order;
    no erased version, and no withdrawn one that is not the user's."""
    rows = await c.query_all(
        _NAMING,
        {
            "org_id": org_id,
            "ns": sorted(ns_ids),
            "user_id": user_id,
            "names": sorted(names),
            "limit": limit,
        },
    )
    wanted = set(names)
    return [
        Naming(
            int(r["ns_id"]),
            bytes(r["doc_key"]),
            int(r["content_version"]),
            str(r["uri"]),
            str(r["writer"]) == user_id,
            tuple(c for c in PERSON_COLUMNS if str(r[f"newest_{c}"]).lower() in wanted),
        )
        for r in rows
    ]
