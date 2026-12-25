"""Each container of a source (a chat channel, a tracker project) keeps its own health and
synced-through time in the source's sync state, so one container's failure holds that
container alone. Pure: no I/O.

The entries live under the detail key `containers`, by container id: `{name,
synced_through, health, error, health_since, first_seen, failures, failing_items,
failing_item_ids}`.
They hold no read position: each engine keeps its own per-container map
(`slack_channels`). A turn records the containers it read (`source_sync.TurnResult.container`)
and names the containers the source has now; `merge` folds that into the stored entries,
dropping the ones the source no longer has and adding the ones no turn reached yet. A
container with an item still waiting keeps its time (`record`'s `hold`).

The source's synced-through time is the earlier of its last turn and the earliest over
its live containers (`source_synced_through`): a `stopped` container (a channel turned
private, shared with another organisation, archived, deleted or left) never counts, or one
archived channel would hold its source behind for good. A mirrored source's entries live in
its mirror's row, so its namespace row, which a read's coverage reads, keeps their earliest
time under `SYNCED_THROUGH`. A container past the source's freshness bound is behind
(`behind`), and the one behind longest is the one the listings name (`lagging`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal, TypedDict, TypeGuard, get_args

from server.core.datetimes import parse_iso_aware

ContainerHealth = Literal["ok", "failing", "rate_limited", "no_access", "stopped"]
HEALTHS: Final = frozenset(get_args(ContainerHealth))
# The healths a container fails with, counted in `failures` turn after turn and shown first.
TROUBLED: Final = frozenset({"failing", "rate_limited", "no_access"})
CONTAINERS: Final = "containers"  # the sync-state detail key
# A mirrored source's namespace row: its containers' earliest synced-through time, a time
# and nothing else, as the entries live in its mirror's row.
SYNCED_THROUGH: Final = "containers_synced_through"
CONTAINER_ID_MAX = 256  # not a setting: characters of a container id kept
CONTAINER_NAME_MAX = 200  # not a setting: characters of a display name kept
CONTAINERS_SHOWN_MAX = 50  # not a setting: entries a status shows; the rest are counted
FAILING_IDS_SHOWN = 5  # not a setting: item ids kept per container
ERROR_MAX = 64  # not a setting: an error is a fixed code, never an upstream's text
_TIME_MAX = 40  # not a setting: characters of a stored ISO UTC time kept
# An entry with no readable time sorts as the oldest.
_UNDATED: Final = datetime.min.replace(tzinfo=UTC)


class ContainerEntry(TypedDict):
    name: str
    # ISO UTC up to which the container's changes are in Loom; '' until its first
    # complete read.
    synced_through: str
    health: ContainerHealth
    error: str
    # ISO UTC: when `health` last changed, or when the container was first recorded.
    health_since: str
    # ISO UTC: when the container was first recorded, kept through every change of health;
    # one never read whole is read up to it (`_read_at`).
    first_seen: str
    # Turns in a row the container failed; 0 while it reads.
    failures: int
    # The container's items given up on, at the give-up count of failed passes or at once
    # when refused or too large, and the first FAILING_IDS_SHOWN of their ids.
    failing_items: int
    failing_item_ids: list[str]


class Seen(TypedDict):
    """One container's outcome in one turn, as `TurnResult.container` records it."""

    name: str
    health: ContainerHealth
    # None keeps the stored time.
    synced_through: str | None
    error: str


# A container of the source that no turn reached yet.
_UNREACHED = Seen(name="", health="ok", synced_through=None, error="")


def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _is_health(value: Any) -> TypeGuard[ContainerHealth]:
    return value in HEALTHS


def _entry(raw: Any) -> ContainerEntry | None:
    """A stored entry with every field of its type, a wrong one defaulted; None when it is
    no object or names no known health."""
    if not isinstance(raw, Mapping) or not _is_health(health := raw.get("health")):
        return None
    ids = raw.get("failing_item_ids")
    return ContainerEntry(
        name=_text(raw.get("name"), CONTAINER_NAME_MAX),
        synced_through=_text(raw.get("synced_through"), _TIME_MAX),
        health=health,
        error=_text(raw.get("error"), ERROR_MAX),
        health_since=_text(raw.get("health_since"), _TIME_MAX),
        first_seen=_text(raw.get("first_seen"), _TIME_MAX),
        failures=_count(raw.get("failures")),
        failing_items=_count(raw.get("failing_items")),
        failing_item_ids=[i for i in ids if isinstance(i, str)][:FAILING_IDS_SHOWN]
        if isinstance(ids, list)
        else [],
    )


def record(
    prior: ContainerEntry | None, seen: Seen, *, now: str, hold: bool = False
) -> ContainerEntry:
    """The container's entry after a turn that saw it as `seen`. A change of health, or a
    first record, starts `health_since` at `now`, and a first record sets `first_seen`;
    `failures` counts the turns in a row it failed, and a stopped container fails none.
    `hold` keeps the stored time whatever `seen` reached: an item of the container still
    waits, so it is not in Loom yet."""
    health = seen["health"]
    failures = 0
    if health in TROUBLED:
        failures = 1 + (prior["failures"] if prior and prior["health"] in TROUBLED else 0)
    synced = None if hold else seen["synced_through"]
    return ContainerEntry(
        name=seen["name"] or (prior["name"] if prior else ""),
        synced_through=synced if synced is not None else (prior["synced_through"] if prior else ""),
        health=health,
        error=seen["error"],
        health_since=prior["health_since"] if prior and prior["health"] == health else now,
        first_seen=prior["first_seen"] if prior and prior["first_seen"] else now,
        failures=failures,
        failing_items=prior["failing_items"] if prior else 0,
        failing_item_ids=prior["failing_item_ids"] if prior else [],
    )


def merge(
    prior: Any,
    seen: Mapping[str, Seen],
    current: Collection[str] | None,
    *,
    now: str,
    held: Collection[str] = (),
) -> tuple[dict[str, ContainerEntry], int]:
    """The stored entries `prior` updated by this turn's records `seen`, and how many
    malformed stored entries were dropped. `current` is the source's containers now: an
    entry outside it is dropped, and one of it with no entry and no record this turn is
    first seen, `ok` and never read. None keeps every stored entry (the turn did not learn
    them). A container in `held` keeps its stored time (`record`)."""
    stored = prior if isinstance(prior, Mapping) else {}
    known = None if current is None else {cid[:CONTAINER_ID_MAX] for cid in current}
    out: dict[str, ContainerEntry] = {}
    dropped = 0
    for cid, raw in stored.items():
        entry = _entry(raw)
        if entry is None or len(cid) > CONTAINER_ID_MAX:
            dropped += 1
        elif known is None or cid in known:
            out[cid] = entry
    for cid, outcome in seen.items():
        if known is None or cid in known:
            out[cid] = record(out.get(cid), outcome, now=now, hold=cid in held)
    if known is not None:
        for cid in sorted(known.difference(out)):
            out[cid] = record(None, _UNREACHED, now=now)
    return out, dropped


def count_failing(
    containers: dict[str, ContainerEntry],
    seen: Mapping[str, Seen],
    waits: Mapping[str, Any],
    listed_in: Mapping[str, str],
    *,
    passes: int,
) -> None:
    """Set `failing_items` and `failing_item_ids` of each container recorded `ok` this turn
    (`seen`): its items (`listed_in`, item id -> container id, from the engine's listing
    for Linear and from the file id's channel for Slack) whose `file_waits` entry
    (`[revision, passes, reason]`) reached `passes`, ids in order. Any other container,
    one that failed, stopped or was not reached, keeps its stored figures."""
    given_up: dict[str, list[str]] = {}
    for item, entry in waits.items():
        cid = listed_in.get(item)
        if cid is not None and _passes(entry) >= passes:
            given_up.setdefault(cid, []).append(item)
    for cid, outcome in seen.items():
        if outcome["health"] == "ok" and (entry := containers.get(cid)) is not None:
            ids = sorted(given_up.get(cid, ()))
            entry["failing_items"] = len(ids)
            entry["failing_item_ids"] = ids[:FAILING_IDS_SHOWN]


def _passes(entry: Any) -> int:
    if isinstance(entry, list) and len(entry) == 3 and isinstance(entry[1], int):
        return entry[1]
    return 0


def _live(containers: Any) -> list[tuple[str, ContainerEntry]]:
    """The well-formed entries of a stored map that are not stopped."""
    stored = containers if isinstance(containers, Mapping) else {}
    entries = ((cid, _entry(raw)) for cid, raw in stored.items())
    return [(cid, e) for cid, e in entries if e is not None and e["health"] != "stopped"]


def _read_at(entry: ContainerEntry) -> datetime | None:
    """Up to when a container is read: its synced-through time, or for one never read whole
    when it was first recorded (`first_seen`), so a container that never completes a read
    falls behind however often its health changes."""
    return parse_iso_aware(entry["synced_through"] or entry["first_seen"])


def synced_through(containers: Any) -> datetime | None:
    """The earliest time over the live containers of a stored map; None when it has
    none."""
    times = [at for _, e in _live(containers) if (at := _read_at(e)) is not None]
    return min(times, default=None)


def source_synced_through(last: datetime | None, detail: Mapping[str, Any]) -> datetime | None:
    """A source's synced-through time from its sync-state `detail`: the earlier of its last
    turn (`last`) and its live containers' earliest, read from its entries or, on a
    mirrored source's namespace row, from `SYNCED_THROUGH`; `last` for a source that
    records no containers."""
    times = (
        last,
        synced_through(detail.get(CONTAINERS)),
        parse_iso_aware(detail.get(SYNCED_THROUGH)),
    )
    return min((at for at in times if at is not None), default=None)


def behind(containers: Any, *, lag_bound_s: int, now: datetime) -> list[tuple[str, float]]:
    """(container id, seconds since it was read) of every live container past
    `lag_bound_s`, the oldest first."""
    read = sorted((at, cid) for cid, e in _live(containers) if (at := _read_at(e)) is not None)
    ages = ((cid, (now - at).total_seconds()) for at, cid in read)
    return [(cid, age) for cid, age in ages if age > lag_bound_s]


def lagging(containers: Any, *, lag_bound_s: int | None, now: datetime) -> str:
    """The name (its id when it has none) of the container behind longest; '' when none is
    behind or the bound is unknown. The one rule every listing names it by."""
    if lag_bound_s is None or not (late := behind(containers, lag_bound_s=lag_bound_s, now=now)):
        return ""
    cid = late[0][0]
    return _name(cid, containers[cid])


def _name(cid: str, entry: Mapping[str, Any]) -> str:
    """A container's name as surfaces show it: its id when it has none."""
    return (_text(entry.get("name"), CONTAINER_NAME_MAX) or cid)[:CONTAINER_NAME_MAX]


def shown(containers: Any) -> dict[str, Any]:
    """`containers`, at most CONTAINERS_SHOWN_MAX entries each with its `id` and a name (the
    id for one never named; the failing ones first, longest failing first, then the one
    read longest ago first, as `behind` dates it, and the stopped ones last), and
    `containers_total`, every well-formed entry; {} when the state holds none."""
    stored = containers if isinstance(containers, Mapping) else {}
    entries = [(cid, e) for cid, raw in stored.items() if (e := _entry(raw)) is not None]
    if not entries:
        return {}

    def order(item: tuple[str, ContainerEntry]) -> tuple[int, datetime, str]:
        cid, e = item
        if e["health"] in TROUBLED:
            rank, at = 0, parse_iso_aware(e["health_since"])
        else:
            rank, at = (2 if e["health"] == "stopped" else 1), _read_at(e)
        return rank, at or _UNDATED, cid

    entries.sort(key=order)
    return {
        CONTAINERS: [
            {"id": cid, **e, "name": _name(cid, e)} for cid, e in entries[:CONTAINERS_SHOWN_MAX]
        ],
        "containers_total": len(entries),
    }


__all__ = [
    "CONTAINERS",
    "CONTAINERS_SHOWN_MAX",
    "CONTAINER_ID_MAX",
    "CONTAINER_NAME_MAX",
    "ERROR_MAX",
    "FAILING_IDS_SHOWN",
    "HEALTHS",
    "SYNCED_THROUGH",
    "TROUBLED",
    "ContainerEntry",
    "ContainerHealth",
    "Seen",
    "behind",
    "count_failing",
    "lagging",
    "merge",
    "record",
    "shown",
    "source_synced_through",
    "synced_through",
]
