"""The mined decisions a deployment decision stratum reads from the lineage edges
(`loom.decision_sources`, docs/architecture/decision-lineage.md): the candidates its
precision sample is drawn from, one statement, so each origin's sample is fixed by the
edges and by what the drawer's read serves of the documents they name; and the edges on
the documents it labelled, which its report scores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch_params, label_scope
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.lineage import EXTRACTOR_AGENT

# Per decision key with a live edge, of the namespace and of the live mirror that holds
# its per-item decisions (`stores`): its first live edge by item time (where it was first
# said: the origin, the item and its revision, its source) and its newest edge's memory
# id. Two edges of one key said at the same time are ordered by their document's address,
# which no two edges of one key share, so every read files a decision under the same edge.
# The middle query keeps the origins, item times and sources asked and the decisions whose
# first item the drawer's read serves (`/*names*/` and `/*served*/` over the documents of
# the namespace and its mirrors, read only at the addresses a live edge names), and one
# row per key and memory id, the namespace's: a decision moving from the mirror into the
# namespace is stored in both under its key and id until the mirror's rows are purged, and
# is drawn once, as the copy that remains. The outer query gives each origin its own first
# `n` in the hash order of the seed, whatever the other origins hold.
_CANDIDATES: Final = f"""
SELECT origin, namespace, memory_key, memory_id, doc_namespace, source_uri, doc_revision,
       source_name
FROM (
    SELECT first_origin AS origin, namespace, memory_key, memory_id,
           first_doc_namespace AS doc_namespace, first_source_uri AS source_uri,
           first_doc_revision AS doc_revision, first_source_name AS source_name
    FROM (
        SELECT namespace, memory_key,
               argMin((origin, doc_namespace, source_uri, doc_revision, source_name),
                      (assumeNotNull(item_time), doc_namespace, source_uri)) AS first_edge,
               first_edge.1 AS first_origin,
               first_edge.2 AS first_doc_namespace,
               first_edge.3 AS first_source_uri,
               first_edge.4 AS first_doc_revision,
               first_edge.5 AS first_source_name,
               min(assumeNotNull(item_time)) AS first_said,
               toString(argMax(memory_id, version)) AS memory_id
        FROM loom.decision_sources FINAL
        WHERE org = {{org:String}} AND namespace IN {{stores:Array(String)}}
          AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'
          AND state = 'live' AND source_uri != '' AND item_time IS NOT NULL
        GROUP BY namespace, memory_key
    )
    WHERE first_origin IN {{origins:Array(String)}}
      AND first_said >= {{since:DateTime64(3)}} AND first_said <= {{until:DateTime64(3)}}
      AND first_source_name IN {{sources:Array(String)}}
      AND (first_doc_namespace, first_source_uri) IN (
          SELECT namespace, source_uri FROM loom.documents FINAL
          WHERE org = {{org:String}} AND /*names*/
            AND (namespace, source_uri) IN (
                SELECT doc_namespace, source_uri FROM loom.decision_sources
                WHERE org = {{org:String}} AND namespace IN {{stores:Array(String)}}
                  AND agent = '{EXTRACTOR_AGENT}' AND state = 'live'
            )/*served*/
      )
    ORDER BY memory_key, memory_id, namespace != {{own_store:String}}
    LIMIT 1 BY memory_key, memory_id
)
ORDER BY origin, cityHash64({{seed:UInt64}}, namespace, memory_key), namespace, memory_key
LIMIT {{n:UInt32}} BY origin"""


async def mined_candidates(
    org: str,
    namespace: str,
    mirrors: Sequence[str] = (),
    *,
    item_mirror: str = "",
    origins: Sequence[str],
    per_origin: int,
    seed: int,
    since: datetime,
    until: datetime,
    sources: Sequence[str],
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The extractor's decisions of `namespace`, and of `item_mirror` ('' for none: the
    live mirror of `namespace` that holds the decisions mined from its per-item items),
    with a live edge whose first live edge by item time is of one of `origins`, said
    within [since, until] (naive UTC) in an item of `namespace` or one of its `mirrors`
    written by one of `sources`, whose document, live or deleted, the request's label
    condition keeps over those namespaces' own rows and `exclude` (a term over
    `namespace` and `source_uri` that sets its values in the parameters it is given)
    does not leave out: each origin's first `per_origin` in the hash order of `seed`,
    origin by origin. A row's `namespace` is the one that stores the decision,
    `item_mirror` for a per-item one, which no read here admits to the caller: its
    caller does (`decision_mirror.Admission`). A decision both store, under its key and
    memory id, while it moves from the mirror into the namespace is one row, the
    namespace's.
    Rows of `origin`, `namespace`, `memory_key`, `memory_id`, `doc_namespace`,
    `source_uri`, `doc_revision` and `source_name`."""
    if not origins or not sources or per_origin <= 0:
        return []
    namespaces = [namespace, *mirrors]
    params: dict[str, Any] = {
        "org": org,
        "own_store": namespace,
        "stores": [namespace, item_mirror] if item_mirror else [namespace],
        "origins": list(origins),
        "n": per_origin,
        "seed": seed,
        "since": since,
        "until": until,
        "sources": list(sources),
    }
    scope = label_scope.without_shadows(await label_scope.scope(org, namespaces))
    names = label_scope.namespaces_sql(scope, params)
    served = exclude(params) if exclude is not None else ""
    sql = _CANDIDATES.replace("/*names*/", names).replace(
        "/*served*/", f" AND {served}" if served else ""
    )
    return await (ch or _default_client()).query_all(sql, params)


# The live edges of the extractor's decisions of the namespaces on each document address at
# one revision, with their quotes and the memory id and version of the row each was written
# for; `source_uri` narrows the read by its bloom index.
_ON_ITEMS: Final = f"""
SELECT namespace, memory_key, toString(memory_id) AS memory_id, version, doc_namespace,
       source_uri, quotes
FROM loom.decision_sources FINAL
WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
  AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'
  AND state = 'live' AND source_uri IN {{uris:Array(String)}}
  AND (doc_namespace, source_uri, doc_revision) IN {{items:Array(Tuple(String, String, UInt64))}}
ORDER BY namespace, memory_key, doc_namespace, source_uri"""


async def edges_on_items(
    org: str,
    namespaces: Sequence[str],
    items: Sequence[tuple[str, str, int]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live edges of the extractor's decisions of `namespaces` on each of `items`
    (doc_namespace, source_uri, revision) at that revision: rows of `namespace`,
    `memory_key`, `memory_id`, `version`, `doc_namespace`, `source_uri` and `quotes`, one
    read for each slice of the items that fits one form field (`ch_params.chunks`), every
    read made together."""
    if not namespaces or not items:
        return []
    client = ch or _default_client()
    found = await asyncio.gather(
        *(
            client.query_all(
                _ON_ITEMS,
                {
                    "org": org,
                    "namespaces": list(namespaces),
                    "uris": sorted({uri for _, uri, _ in part}),
                    "items": part,
                },
            )
            for part in ch_params.chunks(sorted(set(items)))
        )
    )
    return [row for rows in found for row in rows]
