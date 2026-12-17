"""The processes that write this cell's ClickHouse, as `loom cell prepare`, `attach` and
`restore` count them beside the heartbeats (docs/architecture/cells.md, "Processes on
another Postgres").

Every server process, workers child and participant command (`loom provider`, the
analytics export, maintenance and `loom sql-access`) registers in
`loom._provider_participants` before its first write, and beats there until it retires,
whatever Postgres it uses. Under the Postgres authority the cell row of a server process
and of a workers child carries its participant id (`instances.cell_row`). A participant
that no recent cell row of the cell's Postgres carries writes this ClickHouse unseen by the
heartbeats: it beats into another Postgres, runs under the ClickHouse authority, is still
booting, or is a participant command.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import instances
from server.core.provider_process import process_identity
from server.insights.app.provider_barrier import HEARTBEAT_S
from server.insights.store import provider_participants

# A cell row carries its participant this much longer than the participant counts, so a
# skew between the two stores' clocks never leaves a stopped cell process uncounted.
_SKEW_S = 10.0  # not a setting: a margin for clock skew between ClickHouse and Postgres


@dataclass(frozen=True)
class Since:
    """One moment on each store's clock: Postgres stamps the instance and cell rows,
    ClickHouse the participants (a `DateTime64(3)` text)."""

    postgres: datetime
    clickhouse: str


@dataclass(frozen=True)
class Participant:
    """A participant not retired: its last beat (ClickHouse's text), whether that beat is
    inside the live window, and whether a cell row of the cell's Postgres carries it."""

    participant_id: str
    host: str
    last_beat: str
    live: bool
    accounted: bool = False

    def __str__(self) -> str:
        return f"participant {self.participant_id} on {self.host}"


def names(found: Iterable[Participant]) -> str:
    return ", ".join(str(p) for p in list(found)[:5])


def _window(window_s: float) -> float:
    # A participant beats every HEARTBEAT_S whatever LOOM_INSTANCE_HEARTBEAT_SECONDS says,
    # so a window never spans fewer than three of its beats.
    return max(window_s, 3 * HEARTBEAT_S)


async def writing(ch: Any, *, window_s: float, since: str = "") -> list[Participant]:
    """Each participant not retired whose last beat plus `window_s` reaches past `since`
    (ClickHouse's text) or past now, judged on ClickHouse's clock, but this process's own:
    a command connected through `run_connected` registers as one."""
    rows = await provider_participants.recent(
        ch, window_s=_window(window_s), live_s=_window(instances.live_window_s()), since=since
    )
    me = str(process_identity())
    return [
        Participant(
            participant_id=str(r["participant_id"]),
            host=str(r["host_proof"]).split("|")[0] or "an unknown host",
            last_beat=str(r["last_beat"]),
            live=bool(r["live"]),
        )
        for r in rows
        if str(r["participant_id"]) != me
    ]


async def counted(
    ch: Any, conn: Any, *, window_s: float, since: Since | None = None
) -> list[Participant]:
    """`writing`, each marked `accounted` when a cell row of the cell's Postgres whose
    last beat is inside the same window carries it (read on `conn`, or else the pool)."""
    found = await writing(ch, window_s=window_s, since="" if since is None else since.clickhouse)
    if not found:
        return []
    carried = await instances.read_carried_participants(
        conn,
        window_s=_window(window_s) + _SKEW_S,
        since=None if since is None else since.postgres,
    )
    return [dataclasses.replace(p, accounted=p.participant_id in carried) for p in found]


async def unaccounted(ch: Any, conn: Any, *, window_s: float) -> list[Participant]:
    """The participants beating inside `window_s` that no cell row of the cell's Postgres
    carries."""
    return [p for p in await counted(ch, conn, window_s=window_s) if not p.accounted]
