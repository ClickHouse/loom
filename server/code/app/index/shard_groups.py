"""Shard groups that no workers pod serves: the entries they run are indexed by nobody.

An entry runs in the one group it names (`RepoConfig.shard_group`) on the pods that serve
that group (`shards`). Every process reads the whole set of entries, so it can tell which
groups the entries need; the presence rows say which groups have a live pod. A group that
an entry needs and no pod serves, or that was serving within the last hour (the sweep
deletes a row an hour past its expiry) and no longer is, is a fault of the deployment's
pods: `gaps` names such groups, the `code_shard_group_empty` health problem reads the count,
`empty_group` marks the entries of such a group in `code.repos`, and the warning log of this
module names them.

Only a deployment that uses groups can have one: with every entry in the default group and
no named group seen, nothing is reported. The state is this process's, re-read by the code
repositories' refresh timer that every process runs (`repo_registry.start_refresher`). A
group has to stay empty for `code_shard_forming_s` before the health problem shows it: the
pods of a starting cell join over that window.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from typing import Any

from server.code.domain.index import shard_group
from server.core import leases, pg
from server.settings import settings

logger = logging.getLogger("loom.code_index.shard_groups")

# How long past its last renewal a presence row is still read: the sweep deletes a row an
# hour after its expiry (`leases.ROW_SWEEP`), so a group that stopped lately is still seen.
# not a setting: it is the sweep's own delay
_RECENT_S = 3600.0

# Named groups with a presence row renewed within the grace and the sweep's delay, or that
# this process serves: derived afresh by each `refresh`, so a group whose pods are long gone
# stops counting as in use.
_SEEN: set[str] = set()
# Group -> when (monotonic) this process first found it empty and needed.
_EMPTY_SINCE: dict[str, float] = {}
# The groups reported empty as this process last read them (`gaps`). None until the first
# read.
_GAPS: tuple[str, ...] | None = None
# Group -> live members as this process last read them; None until the first read.
_LIVE: dict[str, int] | None = None
# Whether the last read found a named group in use.
_IN_USE = False


def group_of_row(name: str) -> str | None:
    """The group a presence row's lease name belongs to ("" the default group); None for
    a name that is no presence row."""
    from server.code.app.index import shards

    if name.startswith(shards.GROUP_PREFIX):
        group, sep, host = name.removeprefix(shards.GROUP_PREFIX).partition("/")
        return group if group and sep and host else None
    rest = name.removeprefix(shards.MEMBER_PREFIX)
    return "" if name.startswith(shards.MEMBER_PREFIX) and rest and "/" not in rest else None


def _counts(rows: Mapping[str, float]) -> dict[str, int]:
    """Group -> how many of `rows` (lease names) are its presence rows."""
    out: dict[str, int] = {}
    for name in rows:
        group = group_of_row(name)
        if group is not None:
            out[group] = out.get(group, 0) + 1
    return out


def empty(live: Mapping[str, int], needed: Iterable[str], seen: Iterable[str]) -> set[str]:
    """The groups with no live member that need one: a group an entry names, or a named
    group in `seen`. Nothing while every entry is the default group's and no named group
    is in use."""
    needed, seen = set(needed), set(seen)
    if not (seen | needed) - {""}:
        return set()
    return {g for g in needed | {g for g in seen if g} if not live.get(g)}


async def refresh(ch: Any | None = None) -> None:
    """Re-read the presence rows and the groups the entries need. Nothing under
    ClickHouse only. Never raises: a failed read keeps the last reading."""
    global _GAPS, _LIVE, _IN_USE
    from server.code.app.index import shards
    from server.code.domain.index.repos import local_repos, registry_unread

    if not (pg.enabled() and settings.code_intel_enabled):
        _GAPS = _LIVE = None
        return
    if registry_unread():  # which groups the entries need is not known yet
        return
    try:
        grace = float(settings.code_shard_grace_s)
        live = _counts(await leases.rows_renewed_within("code_shard", grace))
        recent = _counts(await leases.rows_renewed_within("code_shard", grace + _RECENT_S))
        needed = {c.shard_group for c in local_repos()}
        if not recent:  # no workers pod has served: the web leader's child runs every entry
            _GAPS, _LIVE, _IN_USE = (), live, False
            return
    except Exception as e:  # noqa: BLE001 — the health signal keeps its last reading
        logger.warning("shard groups: not re-read: %s", e.__cause__ or e)
        return
    _SEEN.clear()
    _SEEN.update(g for g in recent if g)
    _SEEN.update(g for g in shards.groups() if g)
    now = time.monotonic()
    gone = empty(live, needed, _SEEN)
    for g in [g for g in _EMPTY_SINCE if g not in gone]:
        del _EMPTY_SINCE[g]
    for g in gone:
        _EMPTY_SINCE.setdefault(g, now)
    hold = float(settings.code_shard_forming_s)
    reported = {g for g, since in _EMPTY_SINCE.items() if now - since >= hold}
    named = tuple(sorted(shard_group.label(g) for g in reported))
    if _GAPS != named:
        _announce(_GAPS or (), named)
    _GAPS, _LIVE, _IN_USE = named, live, bool((_SEEN | needed) - {""})


def _announce(before: tuple[str, ...], now: tuple[str, ...]) -> None:
    if now:
        logger.warning(
            "shard groups with no live workers pod: %s; the entries they run are indexed by nobody",
            ", ".join(now),
        )
    elif before:
        logger.info("shard groups: every group an entry names has a live workers pod again")


def gaps() -> tuple[str, ...] | None:
    """The groups `refresh` last found empty (`default` the default group), none when
    nothing is wrong; None until this process first read it, and under ClickHouse only."""
    return _GAPS


def empty_group(group: str) -> bool:
    """Whether no workers pod of `group` was alive when this process last read the presence
    rows, in a deployment that uses groups (no hold-off: a status says what is now)."""
    return _IN_USE and _LIVE is not None and not _LIVE.get(group)


def no_pod_warning(group: str) -> str:
    """The sentence a change to `group` carries when no pod serves it, else ''. A named
    destination is judged by the last live membership even when it is the first group
    named: `_IN_USE` describes the entries before the change that names it. The default
    group is warned of in a deployment that uses groups only."""
    if _LIVE is None or _LIVE.get(group) or not (group or _IN_USE):
        return ""
    return (
        f"no workers pod serves the shard group {shard_group.label(group)} now: the entry is "
        "indexed by nobody until one starts"
    )


def reset_for_tests() -> None:
    global _GAPS, _LIVE, _IN_USE
    _SEEN.clear()
    _EMPTY_SINCE.clear()
    _GAPS = _LIVE = None
    _IN_USE = False
