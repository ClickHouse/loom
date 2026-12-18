"""TTL-cached namespace visibility for the search tier split.

`memory.search` splits the token's already-authorized namespaces into private
and public so it can try private first and skip public when private already
answered well. Deciding that split needs `loom.namespaces.visibility`, which
is a `FINAL` query; running it on **every** multi-namespace search is a
ClickHouse round trip on the hot path that often buys nothing (an org whose
namespaces are all public finds no private one and searches everything anyway).

Visibility is namespace configuration. It changes when an operator changes it,
which is approximately never relative to search rate, so it is cached.

**This is not an authorization input.** The caller has already resolved which
namespaces the token may read; this only orders them, and decides which of
them an all_mine search keeps when it is cut at its cap. A stale entry can
therefore cost relevance (a just-privatised namespace keeps being searched in
the public tier for up to `_TTL_S`) but cannot widen access. Access control
lives in the token and `ctx.namespaces`.

Fails open by design: on any error the caller gets no answer for the namespaces
it could not read. With no answer at all, a search is the flat concurrent
fan-out, which searches everything; otherwise a namespace without an answer
counts as private and is read in the first pass. Under the all_mine fan-out
cap a failed lookup cuts in plain order.

Under the Postgres authority the misses are read from the registry's Postgres head, and
a registry notice drops the entry of the namespace it names, or every entry of the org
for a move that names none (`grant_cache.on_namespace`), so a change made in another
process is not served once its notice arrived.
"""

from __future__ import annotations

import logging

from server.core import grant_cache, pg, pg_registry
from server.core.ttl_cache import TtlCache

log = logging.getLogger(__name__)

# Matches the capture-consent cache. Long enough that a busy namespace answers
# from memory, short enough that an operator flipping visibility sees search
# ordering follow within a minute.
_TTL_S = 60.0

# (org, namespace) -> visibility
_cache: TtlCache[tuple[str, str], str] = TtlCache(_TTL_S, name="identity.visibility", maxsize=5000)


def reset() -> None:
    """Drop every entry. For tests, and for an operator-facing cache flush."""
    _cache.clear()


# The registry notices heard of each org under the Postgres authority: a read that heard one
# while it ran keeps nothing, since it may have read the row before that change committed.
_heard_of: dict[str, int] = {}


def _heard(org: str, namespace: str | None) -> None:
    _heard_of[org] = _heard_of.get(org, 0) + 1
    if namespace is None:
        _cache.pop_where(lambda key, _: key[0] == org)
    else:
        _cache.pop((org, namespace))


grant_cache.on_namespace(_heard)


async def visibility_map(org: str, namespaces: list[str]) -> dict[str, str]:
    """Resolve `namespace -> visibility` for `namespaces` under `org`.

    Answers cached namespaces from memory and queries only the misses. Returns a
    partial map on error rather than raising; a namespace absent from the result
    has no row or could not be read, and the caller decides what that means.
    """
    out: dict[str, str] = {}
    missing: list[str] = []
    for ns in namespaces:
        hit = _cache.get((org, ns))
        if hit is not None:
            out[ns] = hit
        else:
            missing.append(ns)

    if not missing:
        return out

    from server.core.ch import get_client
    from server.observability.otel import traced

    heard = _heard_of.get(org, 0)
    store = "pg" if pg.enabled() else "ch"
    try:
        with traced(
            f"{store}.query.namespace_visibility",
            namespaces=len(missing),
            cached=len(out),
        ):
            if store == "pg":
                rows = await pg_registry.select(
                    ("namespace", "visibility"),
                    "org = $1 AND namespace = ANY($2::text[])",
                    org,
                    missing,
                )
            else:
                rows = await get_client().query_all(
                    """
                    SELECT namespace, toString(visibility) AS visibility
                    FROM loom.namespaces FINAL
                    WHERE org = {org:String} AND namespace IN {ns:Array(String)}
                    """,
                    params={"org": org, "ns": missing},
                )
    except Exception as e:  # noqa: BLE001 — fail open: callers search every namespace
        log.warning("namespace visibility lookup failed (non-fatal): %s", e)
        return out

    keep = _heard_of.get(org, 0) == heard
    for r in rows:
        ns = str(r["namespace"])
        vis = str(r.get("visibility") or "private")
        if keep:
            _cache.put((org, ns), vis)
        out[ns] = vis
    return out
