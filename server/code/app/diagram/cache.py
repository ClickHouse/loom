"""The caches of code.diagram replies: the per-commit cache (`CommitCache` kind
`diagram`), and the process cache of service diagrams, which span namespaces."""

from __future__ import annotations

from typing import Any

from server.code.api.models_diagram import CodeDiagramOutput
from server.code.app.commit_cache import CommitCache
from server.core.ttl_cache import TtlCache

# (org, namespace, key, commit) -> a reply's JSON, weighed by its length: a reply is at
# most 48,000 characters (`fit_to_reply`), so the 256-entry cap binds before 32 MiB.
_DIAGRAM_L1: TtlCache[tuple[str, str, str, str], str] = TtlCache(
    900, name="code.commit.diagram", maxsize=256, weigh=len, maxweight=32 << 20
)
# A reply's shape change is a new version: replicas of two builds share the table.
DIAGRAM_CACHE = CommitCache("diagram", version=1, l1=_DIAGRAM_L1)

# (org, group, highlighted member or '', ((member, (head, graph stamp)), ...), max_nodes,
# max_edges) -> a service diagram's reply as drawn, which `_served` copies for each call.
# Never in CommitCache, which is keyed by one namespace: an erasure of a member would leave
# its rows under another member's key. The key holds every member's stamp, so a member
# that ingests is a miss; the caller is authorized before every lookup.
SERVICE_CACHE: TtlCache[tuple[Any, ...], CodeDiagramOutput] = TtlCache(
    300, name="code.diagram_service", maxsize=128
)
