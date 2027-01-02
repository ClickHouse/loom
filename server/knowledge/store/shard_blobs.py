"""The statements that find and delete a content namespace's originals (`document_blobs`)
that no live version names (docs/architecture/content-shards.md#originals): the masking
pass's, a user erasure's and a move's take-back's (`content_originals`). A version names
the originals it serves in its heads' `originals`; an original is needed while the newest
head row of a version that names it is `live`. Each delete reads the heads again while it
applies, so a version whose head landed since the read keeps what it names. Each goes
through the shard's writer client, which sends it under the decision settings and
sequential consistency. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Final, NamedTuple

from server.core import ch, governance_journal

# The originals one page of the masking pass reads and its delete binds, as main's sweep
# reads them (`blob_gc`): a page's keys fit one parameter.
PAGE: Final = 800  # not a setting: what one parameter carries
# A delete reads the heads while it applies.
_DELETE: Final = {"allow_nondeterministic_mutations": 1}

_NS = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
_NAMESPACES = "org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)}"
_UPLOADS = "hold_no = 0"


class Original(NamedTuple):
    """An original's rows of one hold number in a namespace: an upload's (`hold_no` 0),
    sealed under the namespace's source-0 subkey, or a copy a hold keeps under its own."""

    sha256: str
    hold_no: int


START: Final = Original("", 0)


def live_named_sql(where: str, candidates: str) -> str:
    """(ns_id, sha256) of each original of `candidates`, an `IN` operand of digests as text,
    that a live version of the heads `where` selects names: the versions any head row of
    which names one, read by their key, then each one's newest row, so a version a later
    head ended names nothing here."""
    return f"""SELECT ns_id, toFixedString(sha, 64) FROM (
    SELECT ns_id, argMax(originals, head_version) AS named FROM heads
    WHERE {where} AND (ns_id, doc_key, content_version) IN (
        SELECT ns_id, doc_key, content_version FROM heads ARRAY JOIN originals AS sha
        WHERE {where} AND sha IN {candidates})
    GROUP BY ns_id, doc_key, content_version
    HAVING argMax(state, head_version) = 'live'
) ARRAY JOIN named AS sha"""


# -- the masking pass ----------------------------------------------------------------------

_WITH_ORIGINALS = (
    "/* content:originals_namespaces */ SELECT DISTINCT org_id, ns_id FROM document_blobs "
    "WHERE (org_id, ns_id) IN {keys:Array(Tuple(UInt64, UInt64))}"
)
_NAMESPACE_UPLOADS = f"(SELECT toString(sha256) FROM document_blobs WHERE {_NS} AND {_UPLOADS})"
# A page of a namespace's originals after a key, each an upload's no live version names or
# any hold's copy, none of whose rows was written at or after the grace's start.
_UNNEEDED = f"""/* content:originals_unneeded */
SELECT toString(sha256) AS sha, hold_no FROM document_blobs
WHERE {_NS}
  AND sha256 >= {{after_sha:FixedString(64)}}
  AND (sha256, hold_no) > ({{after_sha:FixedString(64)}}, {{after_hold:UInt32}})
  AND (hold_no != 0 OR (ns_id, sha256) NOT IN ({live_named_sql(_NS, _NAMESPACE_UPLOADS)}))
GROUP BY sha256, hold_no
HAVING max(created_at) < {{before:DateTime64(3)}}
ORDER BY sha256, hold_no
LIMIT {{limit:UInt32}}"""
# The rows of a page's originals written before the grace's start, so one stored again
# since keeps its new rows, and an upload's only while no live version names it.
_DELETE_UNNEEDED = f"""/* content:originals_delete */
DELETE FROM document_blobs
WHERE {_NS}
  AND (sha256, hold_no) IN {{doomed:Array(Tuple(FixedString(64), UInt32))}}
  AND created_at < {{before:DateTime64(3)}}
  AND (hold_no != 0 OR (ns_id, sha256) NOT IN ({live_named_sql(_NS, "{uploads:Array(String)}")}))"""


async def namespaces_with_originals(
    c: ch.ContentShardClient, keys: Sequence[tuple[int, int]]
) -> set[tuple[int, int]]:
    """Of the (org_id, ns_id) namespaces `keys`, those with an original on the shard behind
    `c`."""
    if not keys:
        return set()
    rows = await c.query_all(_WITH_ORIGINALS, {"keys": sorted(set(keys))})
    return {(int(r["org_id"]), int(r["ns_id"])) for r in rows}


async def unneeded(
    c: ch.ContentShardClient, org_id: int, ns_id: int, before: datetime, after: Original = START
) -> list[Original]:
    """A page of `PAGE` originals of a namespace after `after`, in key order, that the
    masking pass may delete once the holds and Postgres spare them: an upload's that no
    live version names, and a hold's copy, each with no row written at or after `before`."""
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "after_sha": after.sha256,
        "after_hold": after.hold_no,
        "before": before,
        "limit": PAGE,
    }
    rows = await c.query_all(_UNNEEDED, params)
    return [Original(str(r["sha"]), int(r["hold_no"])) for r in rows]


async def delete_unneeded(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    doomed: Sequence[Original],
    before: datetime,
) -> None:
    """Delete the rows of a namespace's originals `doomed`, at most a page, written before
    `before`, an upload's only while no live version names it, returned once applied."""
    if not doomed:
        return
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "doomed": sorted(set(doomed)),
        "uploads": sorted({o.sha256 for o in doomed if o.hold_no == 0}),
        "before": before,
    }
    with governance_journal.not_journalled("content.masking"):
        await c.execute(_DELETE_UNNEEDED, params, settings=_DELETE)


# -- a user erasure ------------------------------------------------------------------------

_OWN = f"{_NAMESPACES} AND {_UPLOADS} AND user_id = {{user_id:String}}"
_USERS = (
    "/* content:originals_users */ SELECT DISTINCT ns_id, toString(sha256) AS sha "
    f"FROM document_blobs WHERE {_OWN}"
)
# The documents of a namespace with a version that names one of the originals given, but
# a version whose newest head row is erased or withdrawn, which no hold keeps.
_NAMING = f"""/* content:originals_naming */
SELECT DISTINCT hex(doc_key) AS doc_key_hex, sha FROM (
    SELECT doc_key, argMax(originals, head_version) AS named FROM heads
    WHERE {_NS} AND (doc_key, content_version) IN (
        SELECT doc_key, content_version FROM heads ARRAY JOIN originals AS sha
        WHERE {_NS} AND sha IN {{shas:Array(String)}})
    GROUP BY doc_key, content_version
    HAVING argMax(state, head_version) NOT IN ('erased', 'withdrawn')
) ARRAY JOIN named AS sha
WHERE sha IN {{shas:Array(String)}}"""
_USERS_UPLOADS = f"(SELECT toString(sha256) FROM document_blobs WHERE {_OWN})"
_DELETE_USERS = f"""/* content:originals_erase_user */
DELETE FROM document_blobs
WHERE {_OWN}
  AND (ns_id, toString(sha256)) NOT IN {{kept:Array(Tuple(UInt64, String))}}
  AND (ns_id, sha256) NOT IN ({live_named_sql(_NAMESPACES, _USERS_UPLOADS)})"""


async def users_originals(
    c: ch.ContentShardClient, org_id: int, ns_ids: Sequence[int], user_id: str
) -> list[tuple[int, str]]:
    """(ns_id, sha256) of each upload original `user_id` stored in the namespaces `ns_ids`
    of the shard behind `c`."""
    if not ns_ids:
        return []
    params = {"org_id": org_id, "ns": sorted(set(ns_ids)), "user_id": user_id}
    rows = await c.query_all(_USERS, params)
    return sorted((int(r["ns_id"]), str(r["sha"])) for r in rows)


async def naming(
    c: ch.ContentShardClient, org_id: int, ns_id: int, shas: Sequence[str]
) -> list[tuple[bytes, str]]:
    """(doc_key, sha256) of each document of a namespace with a version that names one of
    the originals `shas`, in any state but erased or withdrawn."""
    if not shas:
        return []
    params = {"org_id": org_id, "ns_id": ns_id, "shas": sorted(set(shas))}
    rows = await c.query_all(_NAMING, params)
    return [(bytes.fromhex(str(r["doc_key_hex"])), str(r["sha"])) for r in rows]


async def delete_users(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Sequence[int],
    user_id: str,
    kept: Sequence[tuple[int, str]],
) -> None:
    """Delete the rows of the upload originals `user_id` stored in the namespaces `ns_ids`
    that no live version names, but those of `kept` (ns_id, sha256), returned once applied:
    a step of the user's recorded erasure, which its saga or its release leg runs."""
    if not ns_ids:
        return
    params = {
        "org_id": org_id,
        "ns": sorted(set(ns_ids)),
        "user_id": user_id,
        "kept": sorted(set(kept)),
    }
    with governance_journal.journalled_by("erasure.request"):
        await c.execute(_DELETE_USERS, params, settings=_DELETE)


# -- a move's take-back --------------------------------------------------------------------

_DELETE_TAKEN_BACK = f"""/* content:originals_take_back */
DELETE FROM document_blobs
WHERE {_NS} AND {_UPLOADS} AND sha256 IN {{shas:Array(FixedString(64))}}
  AND (ns_id, sha256) NOT IN ({live_named_sql(_NS, "{texts:Array(String)}")})"""


async def delete_taken_back(
    c: ch.ContentShardClient, org_id: int, ns_id: int, shas: Sequence[str]
) -> None:
    """Delete the rows of a namespace's upload originals `shas` that no live version names:
    those a move's copy stored there, whose versions its take-back erased. Returned once
    applied."""
    if not shas:
        return
    found = sorted(set(shas))
    params = {"org_id": org_id, "ns_id": ns_id, "shas": found, "texts": found}
    with governance_journal.not_journalled("content.take_back"):
        await c.execute(_DELETE_TAKEN_BACK, params, settings=_DELETE)


__all__ = [
    "PAGE",
    "START",
    "Original",
    "delete_taken_back",
    "delete_unneeded",
    "delete_users",
    "live_named_sql",
    "namespaces_with_originals",
    "naming",
    "unneeded",
    "users_originals",
]
