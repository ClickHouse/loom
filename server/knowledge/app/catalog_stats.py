"""What the catalogue shows of a source that a read cannot afford to compute: its items and
their states, its copies counted per item and access list, and its four clocks, written to
`loom.knowledge_source_stats` one generation at a time (docs/features/knowledge.md,
Catalogue).

`refresh` runs for a source shown to every reader of its namespace from the catalogue leg
of the governance pass, under its sync turn's lease, and for a mirrored source at the end
of its sync turn, in the turn's private scope: every row of a mirrored source lives in its
mirror, so nothing derived from a mirror leaves it. A generation is one `computed_at`.
The clocks row is written every refresh; the item rows and the count rows each only when
they changed (their digest) or their newest generation is older than STATS_REWRITE_S, so
an unchanged source writes one row a refresh and the table's TTL never takes its only
generation. The copies are counted again only when the source wrote since its newest count
generation, or that generation is older than STATS_REWRITE_S. A source with more than
STATS_ROWS_MAX item and access-list groups gets no count rows at all (`counts: too_many`),
never a partial figure. Nothing is written until every live replica runs the table's
migration (`require_stats_fleet`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, get_args

from server.auth import machines
from server.core import ch
from server.core.datetimes import as_aware_utc, parse_iso_aware
from server.knowledge.app import catalog_tags
from server.knowledge.domain import catalog_card, modes, slack
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.source_contract import (
    ClockName,
    LagBounds,
    clamp_deletion,
    default_bounds,
)
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    KnowledgeSource,
    is_worker_source,
    item_key,
    json_object,
    sync_of_state,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.catalog import StatRow, stat_row
from server.observability.metrics import record_source_clock_lag
from server.settings import settings

ROUTE = "knowledge.catalog.refresh"
STATS_ROWS_MAX = 20_000  # not a setting: item and access-list groups one source's count reads
STATS_REWRITE_S = 86_400  # not a setting: an unchanged generation is rewritten daily, in the TTL
REFRESH_AFTER_S = 900  # not a setting: the worker's cadence; a newer clocks row is not refreshed
CLOCKS: tuple[ClockName, ...] = get_args(ClockName)
CHAT_KIND = "slack"


async def require_stats_fleet() -> bool:
    """Whether every live replica runs the stats table's migration, so every build that
    erases a namespace deletes its rows. Until then nothing is written."""
    return await machines.fleet_at(ch.get_client(), catalog_store.STATS_MIGRATION)


def refresh_due(newest: datetime | None, now: datetime) -> bool:
    """Whether a source whose newest clocks row is `newest` (None: none) is refreshed."""
    return newest is None or now - as_aware_utc(newest) >= timedelta(seconds=REFRESH_AFTER_S)


@dataclass(frozen=True, slots=True)
class Item:
    """One item of a source as its item row records it."""

    key: str
    name: str
    follow_state: str = ""
    content_at: datetime | None = None


def items_of(src: KnowledgeSource, detail: Mapping[str, Any]) -> list[Item]:
    """The items the source is configured with, each named by its `name` or id, a chat
    source's channels by the name, status and last recent listing its sync state holds;
    an item with no `<type>:<id>` key (a filter) is none."""
    channels = detail.get("slack_channels") if src.kind == CHAT_KIND else None
    out: dict[str, Item] = {}
    for raw in src.items:
        key = item_key(raw)
        if not catalog_card.ITEM_KEY_RE.fullmatch(key) or key in out:
            continue
        name = str(raw.get("name") or raw.get("id") or key)
        entry = channels.get(str(raw.get("id"))) if isinstance(channels, Mapping) else None
        if isinstance(entry, Mapping):
            out[key] = Item(
                key,
                str(entry.get("name") or name),
                follow_state=str(entry.get("status") or ""),
                content_at=slack.parse_ts(str(entry.get("since") or "")),
            )
        else:
            out[key] = Item(key, name)
    return list(out.values())


def bounds_for(src: KnowledgeSource) -> LagBounds:
    """The source's lag bounds from the settings, its deletion bound clamped to
    `knowledge_source_deletion_lag_max_seconds`."""
    deletion_max = settings.knowledge_source_deletion_lag_max_seconds
    bounds = default_bounds(
        sync_interval_s=settings.knowledge_source_sync_interval_seconds,
        acl_stale_s=settings.knowledge_source_acl_stale_seconds,
        deletion_max_s=deletion_max,
        worker_withhold_s=settings.knowledge_source_worker_copy_withhold_seconds,
        worker=is_worker_source(src),
    )
    return clamp_deletion(bounds, deletion_max)


def wrote_at(src: KnowledgeSource, detail: Mapping[str, Any]) -> datetime | None:
    """When the source last wrote: a worker's last verified turn, else its last sync."""
    if is_worker_source(src):
        return schedule.parsed_time(schedule.turn_state(dict(detail)).verified_at)
    return schedule.parsed_time(sync_of_state(dict(detail)).get("last_synced_at"))


def clocks_of(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    *,
    listed_at: datetime | None,
    now: datetime,
) -> modes.Clocks:
    """The four clocks: content from the last complete turn (else the last sync, a
    worker's last verified turn); permissions, for a mirrored source, from its mirror's
    listing start (`listed_at`); discoverability, which no source has yet; deletion from
    the last complete listing (a worker's last verified turn), which always withholds for
    mirrored and worker copies."""
    worker = is_worker_source(src)
    mirrored = src.access != NAMESPACE_ACCESS
    bounds = bounds_for(src)
    written = wrote_at(src, detail)
    content_at = written if worker else parse_iso_aware(detail.get("last_complete_at")) or written
    deletion_at = written if worker else parse_iso_aware(detail.get("full_listed_at"))
    evidence: dict[ClockName, tuple[datetime | None, int, bool]] = {
        "content": (content_at, bounds.content_s, True),
        "permissions": (listed_at, bounds.permissions_s, mirrored),
        "discoverability": (None, bounds.discoverability_s, False),
        "deletion": (deletion_at, bounds.deletion_s, True),
    }
    clocks = {
        name: modes.Clock(
            at if applies else None,
            bound,
            modes.clock_state(
                name,
                at,
                bound,
                now,
                applies=applies,
                deletion_action="flag",
                always_withhold=mirrored or worker,
            ),
        )
        for name, (at, bound, applies) in evidence.items()
    }
    return modes.Clocks(**clocks)


def listing_state(clocks: modes.Clocks, mirrored: bool) -> str:
    """A mirrored item's listing-state code: fresh within the permissions bound, stale past
    it, unknown with no listing; '' for an item shown to every reader."""
    if not mirrored:
        return ""
    if clocks.permissions.at is None:
        return "unknown"
    return "fresh" if clocks.permissions.state == "current" else "stale"


def _iso(at: datetime | None) -> str | None:
    return as_aware_utc(at).isoformat() if at is not None else None


def clocks_body(clocks: modes.Clocks, *, deletion_incident: bool, counts: str) -> dict[str, Any]:
    """The clocks row's body: each clock's time, bound and state, whether the deletion
    clock is past twice its bound for a source that raises it, and how the copies were
    counted (`read`, `kept` from an earlier generation, or `too_many`)."""
    shown = {name: getattr(clocks, name) for name in CLOCKS}
    return {
        "clocks": {
            name: {"at": _iso(c.at), "bound_s": c.bound_s, "state": c.state}
            for name, c in shown.items()
        },
        "deletion_incident": deletion_incident,
        "counts": counts,
    }


def clocks_from_body(body: str) -> modes.Clocks | None:
    """The clocks a clocks row's body holds; None for a body this build cannot read."""
    raw = json_object(body).get("clocks")
    if not isinstance(raw, Mapping):
        return None
    try:
        return modes.Clocks(
            **{
                name: modes.Clock(
                    parse_iso_aware(raw[name]["at"]), int(raw[name]["bound_s"]), raw[name]["state"]
                )
                for name in CLOCKS
            }
        )
    except (KeyError, TypeError, ValueError):
        return None


def digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """The digest of a generation's rows, over every column but its time and its body."""
    shown = [{k: v for k, v in r.items() if k not in ("computed_at", "body")} for r in rows]
    return hashlib.sha256(json.dumps(shown, sort_keys=True, default=str).encode()).hexdigest()


def _with_digest(rows: list[StatRow]) -> tuple[list[StatRow], str]:
    """`rows` with the generation's digest in each body."""
    d = digest(rows)
    return [{**r, "body": json.dumps({"digest": d})} for r in rows], d


def counts_due(
    newest: tuple[datetime, str] | None, written: datetime | None, now: datetime
) -> bool:
    """Whether the copies are counted again: no count generation, one older than
    STATS_REWRITE_S, or a write since it (or no known write time)."""
    if newest is None:
        return True
    at = as_aware_utc(newest[0])
    return now - at >= timedelta(seconds=STATS_REWRITE_S) or written is None or written > at


def rewrite_due(newest: tuple[datetime, str] | None, d: str, now: datetime) -> bool:
    """Whether a generation of digest `d` is written: none yet, another digest, or the
    newest one older than STATS_REWRITE_S."""
    if newest is None or newest[1] != d:
        return True
    return now - as_aware_utc(newest[0]) >= timedelta(seconds=STATS_REWRITE_S)


def count_stats(groups: Sequence[Mapping[str, Any]], *, mirrored: bool) -> list[dict[str, Any]]:
    """One count per (item key, access list) of the copies' groups: a mirrored source's
    keyed by each list's digest, a namespace-wide source's summed per item."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for g in groups:
        access = str(g["access_json"]) if mirrored else ""
        key = (str(g["item_key"]), catalog_card.access_digest(access, mirrored=mirrored))
        oldest, newest = as_aware_utc(g["oldest_at"]), as_aware_utc(g["newest_at"])
        held = out.setdefault(
            key,
            {
                "item_key": key[0],
                "access_digest": key[1],
                "access_json": access,
                "documents": 0,
                "oldest_at": oldest,
                "newest_at": newest,
            },
        )
        held["documents"] += int(g["documents"])
        held["oldest_at"] = min(held["oldest_at"], oldest)
        held["newest_at"] = max(held["newest_at"], newest)
    return [out[k] for k in sorted(out)]


@dataclass(frozen=True, slots=True)
class RefreshResult:
    rows: int = 0  # rows the generation wrote
    counts: str = ""  # read | kept | too_many; '' when nothing was refreshed


async def _state(src: KnowledgeSource, at: str) -> dict[str, Any]:
    """The source's sync state: a mirrored source's own row under its mirror and id, else
    its namespace row. A failed read raises: nothing is written for the source."""
    if src.access == NAMESPACE_ACCESS:
        found = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
        return json_object((found.get(src.name) or {}).get("detail", ""))
    found = await source_store.read_states(src.org, at, {src.source_id: src.source_id})
    return json_object((found.get(src.source_id) or {}).get("detail", ""))


async def _listed_at(src: KnowledgeSource, at: str) -> datetime | None:
    """When the mirror's last complete listing of a mirrored source started."""
    if src.access == NAMESPACE_ACCESS:
        return None
    rows = await access_store.listings(src.org, [(at, src.source_id)])
    return as_aware_utc(rows[0]["started_at"]) if rows else None


async def refresh(src: KnowledgeSource, *, now: datetime, only_due: bool = False) -> RefreshResult:
    """One generation of the source's rows, in its copies' namespace (`domain.home`): its
    items, its copies counted when due, and its clocks. `only_due` refreshes nothing when
    its newest clocks row is younger than REFRESH_AFTER_S. A source whose copies have no
    known namespace writes nothing."""
    owner = catalog_tags.source_owner(src)
    if owner is None:
        return RefreshResult()
    at, tag = owner.copies
    mirrored = src.access != NAMESPACE_ACCESS
    now = now.replace(microsecond=now.microsecond // 1000 * 1000)  # the column's precision
    newest = await catalog_store.newest_generations(src.org, at, src.source_id)
    clocks_at = newest.get("clocks")
    if only_due and not refresh_due(clocks_at[0] if clocks_at else None, now):
        return RefreshResult()
    detail = await _state(src, at)
    clocks = clocks_of(src, detail, listed_at=await _listed_at(src, at), now=now)

    def row(kind: catalog_store.StatKind, **columns: Any) -> StatRow:
        return stat_row(
            src.org,
            at,
            src.source_id,
            home_namespace=src.namespace,
            source_name=src.name,
            kind=kind,
            computed_at=now,
            **columns,
        )

    listed = listing_state(clocks, mirrored)
    content = clocks.content
    items = [
        row(
            "item",
            item_key=i.key,
            item_name=i.name,
            item_private=mirrored,
            follow_state=i.follow_state,
            confirmation="confirmed",
            listing_state=listed,
            content_at=i.content_at,
            content_state=modes.clock_state(
                "content",
                i.content_at or content.at,
                content.bound_s,
                now,
                applies=True,
                deletion_action="flag",
                always_withhold=False,
            ),
        )
        for i in items_of(src, detail)
    ] or [row("item")]  # an empty generation is one row with no item key
    items, item_digest = _with_digest(items)
    out = items if rewrite_due(newest.get("item"), item_digest, now) else []

    counts = "kept"
    if counts_due(newest.get("count"), wrote_at(src, detail), now):
        groups = await catalog_store.count_rows(
            src.org, at, tags=[tag], actors=[owner.actor], limit=STATS_ROWS_MAX + 1
        )
        if len(groups) > STATS_ROWS_MAX:
            counts = "too_many"
        else:
            counts = "read"
            found = [row("count", **c) for c in count_stats(groups, mirrored=mirrored)]
            found, count_digest = _with_digest(found or [row("count")])
            if rewrite_due(newest.get("count"), count_digest, now):
                out += found

    incident = not mirrored and not is_worker_source(src)
    body = clocks_body(
        clocks,
        deletion_incident=incident
        and modes.deletion_incident(clocks.deletion.at, clocks.deletion.bound_s, now),
        counts=counts,
    )
    out.append(row("clocks", body=json.dumps(body)))
    await catalog_store.write_stats(out)
    for name in CLOCKS:
        if (clock := getattr(clocks, name)).at is not None:
            record_source_clock_lag(name, (now - as_aware_utc(clock.at)).total_seconds())
    return RefreshResult(rows=len(out), counts=counts)
