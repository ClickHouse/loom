"""The mined decisions a deployment decision stratum draws its precision sample from, read
from the lineage edges (`loom.decision_sources`, docs/architecture/decision-lineage.md):
one statement, so each origin's sample is fixed by the edges and by what the drawer's
read serves of the documents they name."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.lineage import EXTRACTOR_AGENT

# Per decision key with a live edge: its first live edge by item time (where it was first
# said: the origin, the item and its revision, its source) and its newest edge's memory id.
# Edges said at one time are told apart by their document, which is one edge's per key, so
# every read files a decision under the same edge. The outer query keeps the origins, item
# times and sources asked and the decisions whose first item the drawer's read serves
# (`/*names*/` and `/*served*/` over the documents, read only at the addresses a live edge
# names), and gives each origin its own first `n` in the hash order of the seed, whatever
# the other origins hold.
_CANDIDATES: Final = f"""
SELECT first_origin AS origin, namespace, memory_key, memory_id, first_doc_namespace AS
       doc_namespace, first_source_uri AS source_uri, first_doc_revision AS doc_revision,
       first_source_name AS source_name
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
    WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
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
            WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
              AND agent = '{EXTRACTOR_AGENT}' AND state = 'live'
        )/*served*/
  )
ORDER BY origin, cityHash64({{seed:UInt64}}, namespace, memory_key), namespace, memory_key
LIMIT {{n:UInt32}} BY origin"""


async def mined_candidates(
    org: str,
    namespaces: Sequence[str],
    *,
    origins: Sequence[str],
    per_origin: int,
    seed: int,
    since: datetime,
    until: datetime,
    sources: Sequence[str],
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The extractor's decisions of `namespaces` with a live edge whose first live edge
    by item time is of one of `origins`, said within [since, until] (naive UTC) in an item
    of `namespaces` written by one of `sources`, whose document, live or deleted, the
    request's label condition keeps over the namespaces' own rows and `exclude` (a term
    over `namespace` and `source_uri` that sets its values in the parameters it is given)
    does not leave out: each origin's first `per_origin` in the hash order of `seed`,
    origin by origin. Rows of `origin`, `namespace`, `memory_key`, `memory_id`,
    `doc_namespace`, `source_uri`, `doc_revision` and `source_name`."""
    if not namespaces or not origins or not sources or per_origin <= 0:
        return []
    params: dict[str, Any] = {
        "org": org,
        "namespaces": list(namespaces),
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
