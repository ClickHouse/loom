"""What an org may hold: its limits on live memories, live knowledge sources and code
repositories, and the usage the first two are checked against
(docs/architecture/org-quotas.md).

Limits: `org_default_max_memories` and `org_default_max_documents` (0 = no limit) and
`code_self_service_max_repos`, each replaced for one org by a `tenant.quota` runtime
override (/v1/admin/tenant_quota.set), which every process adopts with the other overrides.

Usage, with the ClickHouse authority: the last count of every org's live heads, which the
`org_usage_measure` worker writes to loom.org_usage and every process reads every
`org_usage_refresh_s`, plus what this process admitted since (its tally). No request reads a
store for it. Under the Postgres authority each commit keeps an exact count and checks the
limit in its own transaction (`server.core.usage_counts`); a process refuses early only an
org it saw at its limit (its hints), after one read of the org's count.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.core import pg
from server.core import runtime_overrides as ro
from server.core.errors import QuotaExceededError
from server.core.repo_base import _CHClient, _default_client
from server.settings import settings

log = logging.getLogger("loom.org_quota")

MEMORIES = "memories"
DOCUMENTS = "documents"
CODE_REPOS = "code_repos"
COUNTED_UNITS = (MEMORIES, DOCUMENTS)
UNITS = (*COUNTED_UNITS, CODE_REPOS)

TABLE = "loom.org_usage"
# The row each measure pass writes beside its org rows: an org with no row of that pass
# held no live head as of it.
PASS_ROW = ""

# not a setting: the tally's resolution in seconds
BUCKET_S = 10
# A bucket is dropped one bucket after the count that covers it, so clock skew between
# hosts of a few seconds counts a head twice (an early refusal), never not at all.
_SKEW_S = BUCKET_S

_READ_SQL = (
    f"SELECT org, memories, documents, toUnixTimestamp64Milli(measured_at) AS at_ms, version "
    f"FROM {TABLE} FINAL WHERE version > {{cursor:UInt64}}"
)

# (org, unit) → the org's own limit, from loom.runtime_overrides.
_limits: dict[tuple[str, str], int] = {}
# Override rows already reported as unusable: said once per row.
_unusable: set[tuple[str, ...]] = set()


@dataclass
class _Measure:
    memories: int
    documents: int
    at: float  # epoch seconds, the ClickHouse clock at the pass's start


# org → its last count; an org with none holds no live head as of the last pass.
_measures: dict[str, _Measure] = {}
# The start of the last pass this process read (0: none yet).
_pass_at = 0.0
# The newest loom.org_usage version this process read.
_cursor = 0
# When the refresh loop first found a counted limit set (0: none set), the age a count
# that never came has.
_limited_since = 0.0
# (org, unit) → bucket start → net heads this process admitted in it.
_tally: dict[tuple[str, str], dict[int, int]] = {}

# The live heads the running op retires right after the write it is making (a
# consolidation's members, the source of a move): they count against what it adds.
_retiring: ContextVar[int] = ContextVar("org_quota_retiring", default=0)

# Under the Postgres authority, the (org, unit) pairs this process saw at or past their
# limit, oldest first: only these are refused before a write spends work.
_HINTS_CAP = 10_000  # not a setting: a bound on memory
_hints: dict[tuple[str, str], None] = {}


def adopt(snapshot: ro.Snapshot) -> None:
    """Take the org limits of a `runtime_overrides.load()` snapshot; a row that is not
    `{"limit": n}` with n >= 1 for a known unit is skipped with one warning."""
    global _limits
    limits: dict[tuple[str, str], int] = {}
    for key, value in snapshot.get(ro.TENANT_QUOTA, {}).items():
        try:
            org, unit = key
            n = value["limit"]
            if unit not in UNITS or type(n) is not int or n < 1:
                raise ValueError(f"{value!r}")
        except (TypeError, ValueError, KeyError) as e:
            if key not in _unusable:
                _unusable.add(key)
                log.warning("tenant.quota override %r is not usable (%s); skipped", key, e)
            continue
        limits[(org, unit)] = n
    _limits = limits


def set_limit(org: str, unit: str, limit: int) -> None:
    _limits[(org, unit)] = limit


def clear_limit(org: str, unit: str) -> None:
    _limits.pop((org, unit), None)


def own_limit(org: str, unit: str) -> int | None:
    """The org's own limit, or None when the default applies."""
    return _limits.get((org, unit))


def limit(org: str, unit: str) -> int:
    """The limit `org` is held to in `unit`; 0 = none."""
    own = _limits.get((org, unit))
    if own is not None:
        return own
    if unit == MEMORIES:
        return settings.org_default_max_memories
    if unit == DOCUMENTS:
        return settings.org_default_max_documents
    return settings.code_self_service_max_repos


def measure_mode() -> bool:
    """Whether usage is the ClickHouse measure plus this process's tally: under the
    ClickHouse authority. Under the Postgres authority the commits count it."""
    return not pg.enabled()


def limits_set() -> bool:
    """Whether any org is held to a memories or documents limit: until one is, nothing
    is counted or read."""
    if settings.org_default_max_memories or settings.org_default_max_documents:
        return True
    return any(unit in COUNTED_UNITS for _, unit in _limits)


def _measured_at(org: str) -> float:
    m = _measures.get(org)
    return max(m.at if m is not None else 0.0, _pass_at)


def usage(org: str, unit: str) -> int:
    """The org's live heads of `unit` as this process sees them: the last count plus what
    it admitted since."""
    m = _measures.get(org)
    counted_n = getattr(m, unit) if m is not None else 0
    return max(0, counted_n + sum(_tally.get((org, unit), {}).values()))


def headroom(org: str, unit: str) -> int | None:
    """How many more live heads of `unit` the org may add, or None when it has no limit
    here."""
    cap = limit(org, unit)
    if cap <= 0 or not measure_mode():
        return None
    return cap - usage(org, unit)


def _refusal(org: str, unit: str, cap: int, adding: int) -> QuotaExceededError:
    at = _measured_at(org)
    when = datetime.fromtimestamp(at, UTC).isoformat() if at else None
    return QuotaExceededError(unit, cap, usage(org, unit), adding, when)


def check(org: str, unit: str, n: int) -> None:
    """Refuse with QUOTA_EXCEEDED a write that adds `n` live heads of `unit` to `org` past
    its limit, before it spends any work. A write made inside `retiring(k)` adds n - k: one
    that adds none is admitted whatever the org holds, so an org over its limit can merge
    or move its way back under it."""
    n -= _retiring.get()
    if n <= 0 or not measure_mode():
        return
    cap = limit(org, unit)
    if cap > 0 and usage(org, unit) + n > cap:
        raise _refusal(org, unit, cap, n)


def take(org: str, unit: str, n: int) -> None:
    """`check`, then count the `n` heads as admitted: what an insert site calls with no
    await in between, so two writes of this process never pass on one place."""
    check(org, unit, n)
    if n > 0:
        record(org, unit, n)


def record(org: str, unit: str, delta: int) -> None:
    """Count `delta` live heads of `unit` written for `org` (negative for deletes)."""
    if not delta or not measure_mode() or limit(org, unit) <= 0:
        return
    buckets = _tally.setdefault((org, unit), {})
    now = int(time.time() // BUCKET_S) * BUCKET_S
    buckets[now] = buckets.get(now, 0) + delta
    # Buckets older than two passes fold into one: an org keeps about 61.
    horizon = now - 2 * settings.org_usage_measure_interval_s
    old = [b for b in buckets if b < horizon]
    if len(old) > 1:
        total = sum(buckets.pop(b) for b in old)
        buckets[max(old)] = total


COUNT_SQL = (
    "SELECT coalesce(sum(n), 0)::bigint FROM loom.org_usage_counts WHERE org = $1 AND unit = $2"
)
_COUNTED_SQL = (
    "SELECT coalesce(sum(n), 0)::bigint AS n, max(counted_at) IS NOT NULL AS counted "
    "FROM loom.org_usage_counts WHERE org = $1 AND unit = $2"
)


async def counted_usage(org: str, unit: str) -> int | None:
    """Under the Postgres authority, the org's count of `unit` (`server.core.usage_counts`)
    in one primary-key read; None while the org is not counted, when its commits check
    nothing either and the sum may be off either way."""
    row = await pg.fetchrow(_COUNTED_SQL, org, unit)
    return int(row["n"]) if row["counted"] else None


async def refuse(org: str, unit: str, n: int, *, read: bool = False) -> None:
    """The early refusal, before a write that adds `n` live heads of `unit` spends work:
    `check` under the ClickHouse authority. Under the Postgres authority the commit is
    the check, so this reads the org's count only for an org this process saw at its
    limit, or always with `read` (a bulk op that commits in batches), refuses only a
    counted org, as the commit does, and drops the hint once the org has room or is not
    counted."""
    if measure_mode():
        check(org, unit, n)
        return
    n -= _retiring.get()
    cap = limit(org, unit)
    if n <= 0 or cap <= 0 or not (read or (org, unit) in _hints):
        return
    count = await counted_usage(org, unit)
    if count is not None and count + n > cap:
        hold(org, unit)
        raise QuotaExceededError(unit, cap, count, n, datetime.now(UTC).isoformat())
    _hints.pop((org, unit), None)


async def room(org: str, unit: str, *, read: bool = False) -> int | None:
    """How many more live heads of `unit` the org may add, or None when it has no limit
    here: `headroom` under the ClickHouse authority. Under the Postgres authority the
    org's count is read only for an org this process saw at its limit, or always with
    `read`; otherwise, or while the org is not counted, None, so nothing is held back
    before the commit checks."""
    if measure_mode():
        return headroom(org, unit)
    cap = limit(org, unit)
    if cap <= 0 or not (read or (org, unit) in _hints):
        return None
    count = await counted_usage(org, unit)
    if count is None or count < cap:
        _hints.pop((org, unit), None)
    return None if count is None else cap - count


def refuse_past_room(org: str, unit: str, n: int, left: int) -> None:
    """Refuse a write that adds `n` live heads of `unit` with QUOTA_EXCEEDED when they do
    not fit in `left`, the room `room` returned, at no further read. One that adds none
    is admitted, even to an org past its limit."""
    n -= _retiring.get()
    if n > 0 and n > left:
        cap = limit(org, unit)
        if measure_mode():
            raise _refusal(org, unit, cap, n)
        raise QuotaExceededError(unit, cap, cap - left, n, datetime.now(UTC).isoformat())


def hold(org: str, unit: str) -> None:
    """Note, under the Postgres authority, that `org` reached its limit in `unit`."""
    _hints.pop((org, unit), None)
    _hints[(org, unit)] = None
    if len(_hints) > _HINTS_CAP:
        del _hints[next(iter(_hints))]


def retiring_heads() -> int:
    """The live heads the running op retires after its write (`retiring`)."""
    return _retiring.get()


@contextmanager
def retiring(n: int) -> Iterator[None]:
    """Mark the writes made inside as followed by the retirement of `n` live heads by
    the same op, so a write that adds no more heads than that is admitted whatever the
    org holds."""
    token = _retiring.set(n)
    try:
        yield
    finally:
        _retiring.reset(token)


async def load_once() -> None:
    """What a process with no refresh loop (a CLI command) reads before it writes: the
    org limits and, under the ClickHouse authority while one is set, the counts."""
    adopt(await ro.load())
    if measure_mode() and limits_set():
        await refresh()


async def refresh(*, ch: _CHClient | None = None) -> int:
    """Read the counts written since the last read; the number of rows read."""
    global _cursor, _pass_at
    rows = await (ch or _default_client()).query_all(_READ_SQL, params={"cursor": _cursor})
    for r in rows:
        org, at = str(r["org"]), int(r["at_ms"]) / 1000
        if org == PASS_ROW:
            _pass_at = max(_pass_at, at)
        elif int(r["memories"]) or int(r["documents"]):
            _measures[org] = _Measure(int(r["memories"]), int(r["documents"]), at)
        else:
            _measures.pop(org, None)
        _cursor = max(_cursor, int(r["version"]))
    # The heads a count covers are in it: the buckets before it go.
    for key in list(_tally):
        covered = _measured_at(key[0]) - BUCKET_S - _SKEW_S
        buckets = _tally[key]
        for b in [b for b in buckets if b <= covered]:
            del buckets[b]
        if not buckets:
            del _tally[key]
    return len(rows)


def measure_age_s() -> float:
    """Seconds since the start of the last count this process read, or, before it read
    any, since it found a limit set; 0 where no limit is counted."""
    since = _pass_at or _limited_since
    if not measure_mode() or not limits_set() or not since:
        return 0.0
    return max(0.0, time.time() - since)


def measured() -> bool:
    """Whether this process read a count: before it, usage is only what it admitted."""
    return bool(_pass_at)


def start_refresh_loop() -> asyncio.Task[None]:
    """Every process reads the counts every `org_usage_refresh_s` while some limit is set
    under the ClickHouse authority, and reads nothing otherwise."""

    async def _loop() -> None:
        from server.core.ch import set_query_tag

        global _limited_since
        set_query_tag("org_quota.refresh")
        while True:
            limited = measure_mode() and limits_set()
            if not limited:
                _limited_since = 0.0
            elif not _limited_since:
                _limited_since = time.time()
            if limited:
                try:
                    await refresh()
                except Exception as e:  # noqa: BLE001 — keep the last counts; the tally grows
                    log.warning("org usage not read: %s", e)
            await asyncio.sleep(settings.org_usage_refresh_s)

    return asyncio.create_task(_loop(), name="loom-org-usage-refresh")


def reset() -> None:
    """Test hook: no limits, counts or tally, as at import."""
    global _pass_at, _cursor, _limited_since
    _limits.clear()
    _unusable.clear()
    _hints.clear()
    _measures.clear()
    _tally.clear()
    _pass_at, _cursor, _limited_since = 0.0, 0, 0.0


def _state() -> dict[str, Any]:
    """Test hook: what this process holds."""
    return {
        "measures": dict(_measures),
        "pass_at": _pass_at,
        "tally": dict(_tally),
        "hints": list(_hints),
    }
