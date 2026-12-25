"""The mined decisions a deployment decision stratum draws its precision sample from, read
from the lineage edges (`loom.decision_sources`, docs/architecture/decision-lineage.md):
one statement, so each origin's sample is fixed by the edges alone."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.lineage import EXTRACTOR_AGENT

# Per decision key with a live edge: its first live edge by item time (where it was first
# said: the origin, the item and its revision, its source) and its newest edge's memory id.
# The outer query keeps the origins, item times, sources and item namespaces asked, and
# gives each origin its own first `n` in the hash order of the seed, whatever the other
# origins hold.
_CANDIDATES: Final = f"""
SELECT first_origin AS origin, namespace, memory_key, memory_id, first_doc_namespace AS
       doc_namespace, first_source_uri AS source_uri, first_doc_revision AS doc_revision,
       first_source_name AS source_name
FROM (
    SELECT namespace, memory_key,
           argMin(origin, assumeNotNull(item_time)) AS first_origin,
           argMin(doc_namespace, assumeNotNull(item_time)) AS first_doc_namespace,
           argMin(source_uri, assumeNotNull(item_time)) AS first_source_uri,
           argMin(doc_revision, assumeNotNull(item_time)) AS first_doc_revision,
           argMin(source_name, assumeNotNull(item_time)) AS first_source_name,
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
  AND first_doc_namespace IN {{namespaces:Array(String)}}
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
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The extractor's decisions of `namespaces` with a live edge whose first live edge
    by item time is of one of `origins`, said within [since, until] (naive UTC) in an item
    of `namespaces` written by one of `sources`: each origin's first `per_origin` in the
    hash order of `seed`, origin by origin. Rows of `origin`, `namespace`, `memory_key`,
    `memory_id`, `doc_namespace`, `source_uri`, `doc_revision` and `source_name`."""
    if not namespaces or not origins or not sources or per_origin <= 0:
        return []
    return await (ch or _default_client()).query_all(
        _CANDIDATES,
        {
            "org": org,
            "namespaces": list(namespaces),
            "origins": list(origins),
            "n": per_origin,
            "seed": seed,
            "since": since,
            "until": until,
            "sources": list(sources),
        },
    )
