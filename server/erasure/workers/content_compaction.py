"""The compaction pass on content shards (`server.erasure.app.content_compaction`). Postgres
authority only: only content shards hold its rows. It holds no lease of its own.

The worker looks every 10 minutes, and a pass over every shard starts once
`content_compaction_interval_hours` after the last one started; each shard rewrites its
masked parts once its own compaction bound is due
(`server.erasure.domain.compaction_bound`). The cursor on its status row holds that start,
the shards whose run failed, each with the compaction bound the pass took for it, and the
shards whose rewrite waits for a writer replica, each with when its bound ends, so the next
lease holder keeps them: each look runs a failed shard again with that bound, its daily step
and its rewrite only if none went through since the pass started, and a waiting shard's
rewrite alone, until it goes through. The cursor names at most `_NAMED` shards; the others
wait for the next pass. It also keeps the last shard a pass finished, and the next pass
starts past it, round to it. A pass cut short leaves the rest of the cursor as it was, and
the next look starts a pass again from past the last shard it finished.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

WORKER = "content_compaction"

# Not a setting: the most shards the cursor names. A shard id has at most 19 digits, a
# bound's end 10 and a bound in hours 3, so 100 shards, the pass's start and the last shard
# it finished fit in what the status row stores (`pass_context.MAX_CURSOR`), which cuts a
# longer cursor to text no look can read.
_NAMED: Final = 100


async def run_pass() -> dict[str, Any]:
    from server.erasure.app import content_compaction

    with record_pass(WORKER) as rec:
        now = int(time.time())
        started, failed, deferred, left, after = _cursor()
        due = now - started >= settings.content_compaction_interval_hours * 3600
        if not due and not failed and not deferred:
            pass_context.mark_idle()
            rec.outcome = {"last_pass_started": started}
            return rec.outcome
        if due:
            # A pass cut short leaves the last pass's start and shards, and where it got to.
            def finished(shard_id: int) -> None:
                nonlocal after
                after = shard_id
                pass_context.set_cursor(cursor_text(started, failed, deferred, left, after))

            result = await content_compaction.run(after=after, finished=finished)
            started, left = now, 0
        else:
            since = datetime.fromtimestamp(started, UTC)
            result = await content_compaction.retry(failed, deferred, since)
        pass_context.set_cursor(cursor_text(started, result.failed, result.deferred, left, after))
        rec.outcome = result.as_dict()
    return rec.outcome


def cursor_text(
    started: int,
    failed: dict[int, int],
    deferred: dict[int, int],
    left: int = 0,
    after: int | None = None,
) -> str:
    """The cursor the next look reads: the pass's start and up to `_NAMED` shards, those
    whose run failed first, each with its bound in hours, then those whose rewrite waits,
    the nearest their bound's end first, how many shards since the pass it had no room for
    (`left`, past the `left` before), which wait for the next pass, and the last shard a
    pass finished (`after`)."""
    waiting = sorted((ends, s) for s, ends in deferred.items() if s not in failed)
    named = {s: failed[s] for s in sorted(failed)[:_NAMED]}
    kept = {s: ends for ends, s in waiting[: _NAMED - len(named)]}
    left += len(failed) - len(named) + len(waiting) - len(kept)
    return json.dumps(
        {"started": started, "failed": named, "deferred": kept, "left": left, "after": after}
    )


def _cursor() -> tuple[int, dict[int, int], dict[int, int], int, int | None]:
    """When the last pass over every shard started, Unix seconds (0 before the first), the
    shards whose run failed since, each with its bound in hours, those whose rewrite waits
    for a writer replica, each with when its bound ends, how many the cursor had no room
    for, and the last shard a pass finished (None before the first). Each is read apart: one
    the look cannot read leaves the others."""
    return (
        _read("started", int, 0),
        _read("failed", _failed, {}),
        _read("deferred", _per_shard, {}),
        _read("left", int, 0),
        _read("after", int, None),
    )


def _read[T](key: str, parse: Callable[[Any], T], empty: T) -> T:
    """The cursor's `key` read by `parse`; `empty` when it holds none or one it cannot read."""
    value = pass_context.resume_key(key)
    if value is None:
        return empty
    try:
        return parse(value)
    except (TypeError, ValueError, AttributeError):
        return empty


def _failed(value: Any) -> dict[int, int]:
    """The cursor's failed shards, each with its bound in hours. An earlier build writes a
    list of shards, each of which takes the shortest bound,
    `content_compaction_interval_hours` (docs/architecture/rolling-upgrades.md, rule 4)."""
    if isinstance(value, list):
        return dict.fromkeys(map(int, value), settings.content_compaction_interval_hours)
    return _per_shard(value)


def _per_shard(value: Any) -> dict[int, int]:
    """A cursor map of shards, each with a number (JSON keys are strings)."""
    return {int(s): int(n) for s, n in (value or {}).items()}


async def waiting_past_bound(ch: Any) -> tuple[dict[int, float], int]:
    """From the cursor the worker's last look left on `ch`: the shards whose rewrite waits
    for a writer replica past their compaction bound, each with the hours past it now, and
    how many shards the cursor had no room for. Raises what the read raises, and on a
    cursor it cannot read."""
    from server.workers import status_store

    text = await status_store.read_resume_cursor(WORKER, ch=ch)
    cursor = json.loads(text) if text else {}
    now = time.time()
    late = {
        shard: (now - ends) / 3600
        for shard, ends in _per_shard(cursor.get("deferred")).items()
        if ends < now
    }
    return late, int(cursor.get("left") or 0)
