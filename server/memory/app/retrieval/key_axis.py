"""The key axis: whether the fact leg also ranks by the memory-key
embedding. A deployment setting, a request override, or an automatic
per-namespace probe of key reuse cached per process here.

The probe reads every live row of the target namespace, so only a request that reads every
one of them is decided by it (`reads_every_row`). Any other request is decided off and never
waits on the probe: a row it cannot read could move the share across the threshold, and a
writer holding the share there would learn whether such a row holds a key it writes. The
probe runs in a context of its own, so it counts in no figure of the search that waits on
it, and the reply names the decision, never the share
(docs/architecture/labels.md#the-key-axis-probe).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import math
import time
from typing import Any

from server.core import label_scope
from server.core.errors import caller_text
from server.core.label_scope import LabelScope
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_narrowed
from server.memory.domain.import_keys import IMPORT_KEY_MATCH
from server.memory.domain.search_sql import label_of
from server.memory.domain.search_types import SearchQuery
from server.observability import degradations

log = logging.getLogger("server.memory.app.retrieval")


def key_axis_from_reuse(reused_share: float, threshold: float) -> bool:
    """Attribute-shaped keys are re-written (`user_task_worktree` once per
    session); extractor keys on chat are not. At or above the threshold the
    key axis is on."""
    return float(reused_share) >= float(threshold)


# (probed_at_monotonic, reused_share; None when the probe failed and there was no share
# yet, the failed probe's text or "")
_Entry = tuple[float, float | None, str]
# (org, namespace) -> its entry. The share is cached, not the decision, so a changed
# threshold applies at once. An entry past its TTL stays: it decides searches until the
# probe that replaces it lands, and the reply's `retrieval_work.key_axis` reads it.
_KEY_AXIS_AUTO: TtlCache[tuple[str, str], _Entry] = TtlCache(
    math.inf, name="memory.key_axis_shares", maxsize=50_000
)
_PROBES: SingleFlight[tuple[str, str], _Entry] = SingleFlight()


def _decide(share: float | None, settings_obj: Any) -> bool:
    if share is None:
        return False  # a failed probe reads as off, the cheaper side
    return key_axis_from_reuse(share, float(settings_obj.memory_search_key_axis_auto_reuse_share))


def reads_every_row(label: LabelScope, namespace: str) -> bool:
    """Whether the current request reads every row of `namespace` the probe counts: its read
    scope is the whole namespace (no `own_user` or `own_session` bound, no token pinned to a
    user; a scope that does not resolve counts as bound), and its label scope leaves none of
    the namespace's own rows out (`LabelScope.leaves_out`). The probe counts no row of the
    derived shadow, so the shadow rows a request reads decide nothing here."""
    return not request_narrowed() and not label.leaves_out(namespace)


def key_axis_auto_cached(org: str, namespace: str, settings_obj: Any | None = None) -> bool | None:
    """The auto decision for a namespace from its cached share; None when no probe has
    answered yet."""
    from server.settings import settings as _default_settings

    hit = _KEY_AXIS_AUTO.get((str(org), str(namespace)))
    if hit is None:
        return None
    return _decide(hit[1], _default_settings if settings_obj is None else settings_obj)


async def key_axis_auto_served(
    org: str, namespace: str, settings_obj: Any | None = None
) -> bool | None:
    """The auto decision a search of `namespace` took for the current request, for the
    reply's `retrieval_work`: off for a request that does not read every row of it, else the
    cached share's decision; None when no probe has answered yet. The request's scope of the
    namespace is the one its search loaded (`label_scope.scope` answers from the request's
    memo)."""
    if not reads_every_row(await label_scope.scope(org, [namespace]), namespace):
        return False
    return key_axis_auto_cached(org, namespace, settings_obj)


async def key_axis_auto(
    org: str, namespace: str, *, ch: Any, settings_obj: Any | None = None
) -> bool:
    """Decide the key axis for one namespace from its key reuse. A share older than
    memory_search_key_axis_auto_ttl_seconds still decides while one probe refreshes it in
    the background; only a namespace with no share yet waits, on that same probe."""
    from server.settings import settings as _default_settings

    _s = _default_settings if settings_obj is None else settings_obj
    ttl = float(_s.memory_search_key_axis_auto_ttl_seconds)
    key = (str(org), str(namespace))
    hit = _KEY_AXIS_AUTO.get(key)
    if hit is None or time.monotonic() - hit[0] >= ttl:
        # Every search of the namespace reads its answer: no caller's context.
        probe = _PROBES.start(
            key,
            functools.partial(_probe_key_reuse, key, hit, ch, ttl),
            context=contextvars.Context(),
        )
        if hit is None:
            hit = await asyncio.shield(probe)
    if hit[2]:  # each search served from a failed probe names it
        degradations.partial("memory.search", "key_axis_dropped", hit[2])
    return _decide(hit[1], _s)


async def _probe_key_reuse(
    key: tuple[str, str], stale: _Entry | None, ch: Any, ttl: float
) -> _Entry:
    """One GROUP BY over the namespace's keys, import keys left out, cached. A failed
    probe keeps the `stale` share it was to replace for another TTL; with none, it is
    cached as None (off, the cheaper side) with its text."""
    from server.auth.context import org_quota_key
    from server.core.ch import set_query_tag, set_quota_key

    org, namespace = key
    set_query_tag("memory.key_axis_probe")
    set_quota_key(org_quota_key(org))
    now = time.monotonic()
    entry: _Entry
    try:
        rows = await ch.query_all(
            """
            SELECT countIf(n > 1) / greatest(count(), 1) AS reused_share
            FROM (
                SELECT memory_key, count() AS n
                FROM loom.memory_embeddings FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tombstoned_at IS NULL
                  AND NOT match(memory_key, {import_key:String})
                GROUP BY memory_key
            )
            """,
            # An import key is a digest with no key vector: it says nothing about how
            # the namespace reuses its own keys.
            {"org": org, "ns": namespace, "import_key": IMPORT_KEY_MATCH},
        )
        entry = (now, float((rows[0] if rows else {}).get("reused_share") or 0.0), "")
    except Exception as e:  # noqa: BLE001 — a probe, never a failure; off is the cheaper side
        log.warning("memory.search: key-axis auto probe failed for %s/%s: %s", org, namespace, e)
        if stale is not None and stale[1] is not None:
            entry = (now, stale[1], "")
        else:
            entry = (now, None, caller_text(e))
    _KEY_AXIS_AUTO.put(key, entry, fresh_s=ttl)
    return entry


async def resolve_key_axis(q: SearchQuery, *, ch: Any, settings_obj: Any | None = None) -> bool:
    """The request's `key_axis` when given; else the deployment mode: on, off, or auto. Auto
    is the probe's decision for a request that reads every row of the namespace
    (`reads_every_row`), and off, with no probe, for any other: no row it cannot read moves
    that decision."""
    if q.key_axis is not None:
        return bool(q.key_axis)
    from server.settings import settings as _default_settings

    _s = _default_settings if settings_obj is None else settings_obj
    mode = _s.memory_search_key_axis
    if mode == "on":
        return True
    if mode == "off" or not reads_every_row(label_of(q), q.namespace):
        return False
    return await key_axis_auto(q.org, q.namespace, ch=ch, settings_obj=_s)
