"""The per-commit cache of code.diagram replies (`CommitCache` kind `diagram`)."""

from __future__ import annotations

from server.code.app.commit_cache import CommitCache
from server.core.ttl_cache import TtlCache

# (org, namespace, key, commit) -> a reply's JSON, weighed by its length: a diagram is at
# most about 110 KB, so 32 MiB keeps a few hundred.
_DIAGRAM_L1: TtlCache[tuple[str, str, str, str], str] = TtlCache(
    900, name="code.commit.diagram", maxsize=256, weigh=len, maxweight=32 << 20
)
# A reply's shape change is a new version: replicas of two builds share the table.
DIAGRAM_CACHE = CommitCache("diagram", version=1, l1=_DIAGRAM_L1)
