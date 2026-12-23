"""Every statement of the security canary's results, `loom.security_canaries`: one insert
per round, and the reads of a round, the newest round, the newest round that passed, and
the evidence pack's pages. Each read is bounded by `window_s` seconds back on `started_at`
or by the pack's window, so it reads the `(org, started_at)` prefix of the table's key. A
caller that reads straight after a round was written wraps its reads in
`own_write_reads()`; Health's reads once a minute need no such consistency."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.repo_base import _CHClient, _default_client

TABLE: Final = "loom.security_canaries"
_SINCE: Final = "started_at >= now64(3) - toIntervalSecond({window_s:UInt32})"


async def insert_round(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """A round's rows, in one insert that a majority of the replicas hold before a reader
    (Health, `loom doctor --security`) asks, or that is refused within the quorum timeout."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, list(rows), settings=sequential_quorum_insert_settings()
        )


async def latest_round(
    org: str, *, window_s: int, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The org's newest round within `window_s`: `round_id`, `started_at`, `ended_at`."""
    ch = ch or _default_client()
    # Aliases apart from the columns: one named as a column would replace it in WHERE.
    found = await ch.query_one(
        "SELECT round_id, min(started_at) AS first_started, max(ended_at) AS last_ended"
        f" FROM {TABLE} WHERE org = {{org:String}} AND {_SINCE}"
        " GROUP BY round_id ORDER BY first_started DESC, round_id DESC LIMIT 1",
        params={"org": org, "window_s": window_s},
    )
    if found is None:
        return None
    return {
        "round_id": found["round_id"],
        "started_at": found["first_started"],
        "ended_at": found["last_ended"],
    }


async def round_checks(
    org: str, round_id: str, *, window_s: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """One round's rows: `check`, `result`, `detail`, `started_at`, `ended_at`."""
    ch = ch or _default_client()
    return await ch.query_all(
        "SELECT `check`, result, detail, started_at, ended_at"
        f" FROM {TABLE} WHERE org = {{org:String}} AND {_SINCE}"
        " AND round_id = {round_id:String} ORDER BY `check` LIMIT 100",
        params={"org": org, "round_id": round_id, "window_s": window_s},
    )


async def last_pass(
    org: str, *, window_s: int, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The org's newest round within `window_s` whose every check passed: `round_id`,
    `started_at`."""
    ch = ch or _default_client()
    found = await ch.query_one(
        "SELECT round_id, min(started_at) AS first_started"
        f" FROM {TABLE} WHERE org = {{org:String}} AND {_SINCE}"
        " GROUP BY round_id HAVING countIf(result != 'pass') = 0"
        " ORDER BY first_started DESC, round_id DESC LIMIT 1",
        params={"org": org, "window_s": window_s},
    )
    if found is None:
        return None
    return {"round_id": found["round_id"], "started_at": found["first_started"]}


async def results_between(
    org: str,
    since: datetime,
    until: datetime,
    *,
    after: tuple[datetime, str, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The org's rows started in [since, until), in key order, after `after`
    (`started_at`, `round_id`, `check`): one keyset page of the evidence pack."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "since": since, "until": until, "limit": limit}
    past = ""
    if after is not None:
        past = (
            " AND (started_at, round_id, `check`)"
            " > ({a_ts:DateTime64(3)}, {a_round:String}, {a_check:String})"
        )
        params |= {"a_ts": after[0], "a_round": after[1], "a_check": after[2]}
    return await ch.query_all(
        "SELECT round_id, `check`, result, detail, started_at, ended_at"
        f" FROM {TABLE} WHERE org = {{org:String}}"
        " AND started_at >= {since:DateTime64(3)} AND started_at < {until:DateTime64(3)}"
        f"{past} ORDER BY started_at, round_id, `check` LIMIT {{limit:UInt32}}",
        params=params,
    )


async def count_between(
    org: str, since: datetime, until: datetime, *, ch: _CHClient | None = None
) -> int:
    """How many rows `results_between` pages over [since, until)."""
    ch = ch or _default_client()
    found = await ch.query_one(
        f"SELECT count() AS n FROM {TABLE} WHERE org = {{org:String}}"
        " AND started_at >= {since:DateTime64(3)} AND started_at < {until:DateTime64(3)}",
        params={"org": org, "since": since, "until": until},
    )
    return int((found or {}).get("n") or 0)
