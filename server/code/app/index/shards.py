"""Entry shards: which workers pod runs a code entry's passes, in Postgres mode.

In Postgres mode every workers pod (`leader.runs_shards()`: its lifespan found that it
serves no traffic, contends for the workers lease and runs its workers in process) runs
the sharded workers over the code entries it owns, whether or not it leads: the code
workers whose work is per entry and reads the entry's mirror (`WorkerSpec.sharded`). An
entry's owner is the rendezvous-hash winner of its mirror key (`git_dir`, else
`git_remote`) among the members, so the branches of one repository land on one pod, and a
pod that joins or leaves moves only the entries it wins or won.

A member of a group is a host whose presence row in `loom.leases` was renewed within
`code_shard_grace_s`: `code_shard/<host>` for the default group,
`code_shard_group/<group>/<host>` for a named one, which never begins with `code_shard/`,
so a build that knows no groups reads the default group's rows alone. A pod serves the
groups of `code_shard_groups` (the default group when it is empty) and renews a row in
each. It takes its rows once its mirror warm-up has cloned the mirrors it would own
(`warmed`, `start_presence`), or before its warm-up while a group it serves is forming: no
member of that group has been one for `code_shard_forming_s`, as when every pod of a group
starts within a few minutes of the first, where each would otherwise keep every entry
(`join_cold_cell`). It gives the rows up while it stands aside for a drifted configuration
or a shut cell gate, and keeps them through a shutdown: a restart within the grace moves
no entry, since the row the host's last process renewed still counts, and the take that
replaces it keeps the time the host joined (`leases.take_presence`). A pass reads each
group's members once (`owned`). Each run still takes its entry's lease without waiting, or
writes what a second run repeats harmlessly, as two pods whose reads of the members differ
may both start one.

A pod keeps the mirrors it would own if it were a member (`kept`): the warm-up clones only
those, and the mirror sweep removes one it has not kept for the grace (`long_unkept`),
counted from the end of the last run of its entries in this process (`running`).

An entry runs in the one group it names (`entry_group`: `RepoConfig.shard_group`, "" the
default group; a namespace with no entry on this pod is placed in the default group), and
a pod owns an entry only when the entry's group is one it serves and it wins the
rendezvous hash among that group's members. Every pod reads the whole set of entries and
keeps its own groups', so identical lists on every pod work. Moving an entry to another
group moves its owner and its mirror on the next pass, as a change of members does. With
no group named anywhere every entry is the default group's and nothing differs.

ClickHouse-only, and any process that is not a workers pod, owns every entry: `owned` and
`kept` return their argument and send no statement.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import socket
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any

from server.code.domain.index import shard_group
from server.core import leases, readiness
from server.core.background import detached_task
from server.core.ch import set_query_tag
from server.settings import settings
from server.workers import leader

logger = logging.getLogger("loom.code_index.shards")

MEMBER_PREFIX = "code_shard/"
# A named group's rows: `code_shard_group/<group>/<host>`. Not under MEMBER_PREFIX, so a
# build that knows no groups never counts a group's pod as a member of its pool.
GROUP_PREFIX = "code_shard_group/"
# How long a presence row outlives its last renewal before the host's next process may
# take it; membership counts `code_shard_grace_s` from that renewal instead.
_PRESENCE_TTL_S = 60.0  # not a setting: only how soon a restarted process takes its row
# How often the presence loop checks its row and whether the pod stands aside.
_PRESENCE_CHECK_S = _PRESENCE_TTL_S / 6

# Mirror key -> when (monotonic) this pod first found it did not keep that mirror.
_unkept_since: dict[str, float] = {}
# Mirror key -> runs of its entries in flight in this process (`running`).
_running: Counter[str] = Counter()
# Set once the mirror warm-up has cloned what this pod would own.
_warm = asyncio.Event()
# Until when (monotonic) this pod waits for the pods starting with it, running no entry,
# and for each group it serves that is forming, until when.
_forming_until = 0.0
_forming_by: dict[str, float] = {}


def host() -> str:
    """This pod's member name: its hostname, which a StatefulSet keeps across restarts."""
    return socket.gethostname()


def mirror_key(cfg: Any) -> str:
    """What an entry is placed by: its mirror, which the branches of a repository share."""
    return str(cfg.git_dir or cfg.git_remote)


def owner(key: str, members: Iterable[str]) -> str | None:
    """The rendezvous-hash winner of `key` among `members`; None with no member."""
    return max(
        members,
        key=lambda m: hashlib.sha256(f"{m}\n{key}".encode()).digest(),
        default=None,
    )


def groups() -> tuple[str, ...]:
    """The shard groups this pod serves: `code_shard_groups`, the default group ("") alone
    when it is empty."""
    return shard_group.parse_list(settings.code_shard_groups)


def member_prefix(of: str) -> str:
    """The lease-name prefix of group `of`'s presence rows; a row is that prefix + the host."""
    return f"{GROUP_PREFIX}{of}/" if of else MEMBER_PREFIX


def entry_group(cfg: Any) -> str:
    """The group an entry runs in (`RepoConfig.shard_group`; "" the default group)."""
    return str(getattr(cfg, "shard_group", "") or "")


def of_group[T](entries: Sequence[T], entry: Callable[[T], Any] = lambda e: e) -> list[T]:
    """The members of `entries` in a group this pod serves, each judged by `entry(item)`:
    for a caller whose items wrap an entry, that is placed by `owned` afterwards. Every
    item outside a workers pod."""
    if not leader.runs_shards():
        return list(entries)
    served = groups()
    return [e for e in entries if entry_group(entry(e)) in served]


async def _member_rows(of: str = "") -> dict[str, float]:
    """Host -> seconds it has been a member, across its restarts within the grace, for each
    member of group `of`. LeaseUnavailable when Postgres cannot answer."""
    prefix = member_prefix(of)
    rows = await leases.rows_renewed_within(prefix, settings.code_shard_grace_s)
    return {name.removeprefix(prefix): held for name, held in rows.items()}


async def members(of: str = "") -> list[str]:
    """The hosts of group `of` (the default group) whose presence row was renewed within
    `code_shard_grace_s`. LeaseUnavailable when Postgres cannot answer."""
    return sorted(await _member_rows(of))


async def _won[T](
    entries: Sequence[T],
    key: Callable[[T], str],
    group_of: Callable[[T], str],
    *,
    joined: bool,
) -> list[T]:
    """The entries, of the groups this pod serves (`group_of`), that this pod wins among
    their group's members, as if it were one with `joined`; every entry outside a workers
    pod, with no statement."""
    if not leader.runs_shards():
        return list(entries)
    me, served = host(), groups()
    found: dict[str, set[str]] = {}
    out = []
    for e in entries:
        g = group_of(e)
        if g not in served:
            continue
        if g not in found:
            found[g] = set(await members(g)) | ({me} if joined else set())
        if owner(key(e), found[g]) == me:
            out.append(e)
    return out


async def owned[T](
    entries: Sequence[T],
    key: Callable[[T], str] = mirror_key,
    group_of: Callable[[T], str] = entry_group,
) -> list[T]:
    """The entries this pod runs, each placed by `key` in the group `group_of` names: on a
    workers pod the ones of its groups it wins among the group's members, none of a group
    that waits for a forming cell's pods (`join_cold_cell`); elsewhere every entry."""
    won = await _won(entries, key, group_of, joined=False)
    # Asked after the read: a read that counts this pod's early row was made while it waits.
    now = time.monotonic()
    if now >= _forming_until:
        return won
    return [e for e in won if now >= _forming_by.get(group_of(e), 0.0)]


async def owned_namespaces(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """`owned` for (org, code namespace) pairs: each is placed by the mirror of the entry
    that indexes it and in that entry's group, or by its name in the default group when
    this pod has no entry for it: a pod cannot read the mirror of an entry it does not
    list."""
    if not leader.runs_shards():
        return list(pairs)
    from server.code.domain.index.repos import configured_repos

    entries = {(c.org, c.namespace): c for c in configured_repos()}

    def key(pair: tuple[str, str]) -> str:
        cfg = entries.get(pair)
        return (mirror_key(cfg) if cfg else "") or "/".join(pair)

    def group_of(pair: tuple[str, str]) -> str:
        cfg = entries.get(pair)
        return entry_group(cfg) if cfg else ""

    return await owned(pairs, key=key, group_of=group_of)


async def kept[T](entries: Sequence[T]) -> list[T]:
    """The entries whose mirror this pod keeps: the ones of its groups it would win were it
    a member of each; elsewhere every entry."""
    return await _won(entries, mirror_key, entry_group, joined=True)


async def heirs(entries: Sequence[Any]) -> dict[str, str] | None:
    """Mirror key -> the member that would own it were this pod lost, for the entries this
    pod keeps ('' with no other member of the entry's group). None outside a workers pod."""
    if not leader.runs_shards():
        return None
    me, served = host(), groups()
    others: dict[str, set[str]] = {}
    out: dict[str, str] = {}
    for cfg in entries:
        g = entry_group(cfg)
        if g not in served:
            continue
        if g not in others:
            others[g] = set(await members(g)) - {me}
        key = mirror_key(cfg)
        heir = owner(key, others[g])
        if heir is None or owner(key, (heir, me)) == me:
            out[key] = heir or ""
    return out


@contextlib.contextmanager
def running(entries: Iterable[Any]) -> Iterator[None]:
    """Mark a run of `entries` in flight in this process for the block: the mirror sweep
    keeps their mirrors and checkouts, and starts their grace again once it ends. Nothing
    outside a workers pod."""
    keys = [mirror_key(cfg) for cfg in entries] if leader.runs_shards() else []
    _running.update(keys)
    try:
        yield
    finally:
        _running.subtract(keys)
        for key in keys:
            if _running[key] <= 0:
                del _running[key]
                _unkept_since[key] = time.monotonic()  # its grace starts now


async def long_unkept[T](entries: Sequence[T]) -> list[T]:
    """The entries whose mirror this pod has not kept for `code_shard_grace_s`, counted in
    this process from the end of the last run of them here: the mirror sweep removes their
    mirrors and checkouts. Nothing outside a workers pod, with no statement."""
    if not leader.runs_shards():
        return []
    keep = {mirror_key(cfg) for cfg in await kept(entries)} | set(_running)
    now, grace = time.monotonic(), float(settings.code_shard_grace_s)
    out = []
    for cfg in entries:
        key = mirror_key(cfg)
        if key in keep:
            _unkept_since.pop(key, None)
        elif now - _unkept_since.setdefault(key, now) >= grace:
            out.append(cfg)
    named = {mirror_key(cfg) for cfg in entries}
    for key in [k for k in _unkept_since if k not in named]:
        del _unkept_since[key]
    return out


def warmed() -> None:
    """The mirror warm-up has cloned the mirrors this pod would own (or has none to
    clone): the pod may join."""
    _warm.set()


async def join_cold_cell() -> None:
    """On a workers pod that is not a member of a group it serves, in a forming cell of that
    group (no member has been one for `code_shard_forming_s`: a group with no member after
    a full stop longer than the grace, a restore, a scale from zero, and then the pods
    starting with its first), join before the warm-up rather than after it, and wait,
    running none of that group's entries, until `code_shard_forming_s` after the first
    member joined. The pods that start by then are all members, so each warm-up clones its
    share among them, and no pod runs another's entries meanwhile. A pod that starts later
    joins after its warm-up, like one added to a running group. Each group forms on its
    own members. Nothing on a member (a restart within the grace), in a group with an older
    member, with `code_shard_forming_s` 0, or elsewhere."""
    global _forming_until
    forming = float(settings.code_shard_forming_s)
    if not leader.runs_shards() or forming <= 0:
        return
    waits: dict[str, float] = {}
    for g in groups():
        found = await _member_rows(g)
        if host() in found or any(held >= forming for held in found.values()):
            continue
        waits[g] = forming - max(found.values(), default=0.0)
    if not waits:
        return
    wait, now = max(waits.values()), time.monotonic()
    logger.info(
        "code shards: group %s is forming; joining, and warming up in %.0f s",
        ", ".join(shard_group.label(g) for g in waits),
        wait,
    )
    _forming_by.update({g: now + w for g, w in waits.items()})
    _forming_until = now + wait
    warmed()
    await asyncio.sleep(wait)


def start_presence() -> asyncio.Task[None] | None:
    """Keep this workers pod's presence rows, one per group it serves, from its warm-up on;
    None elsewhere."""
    if not (settings.code_intel_enabled and leader.runs_shards()):
        return None
    return detached_task(_keep_presence(), name="loom-code-shard-presence")


def _aside() -> bool:
    """The pod stands aside for a reason a restart does not end (a drifted configuration,
    a shut cell gate): its entries go to the others meanwhile. A drain is a restart."""
    return bool(leader.stand_aside_reason()) and not readiness.draining()


async def _keep_presence() -> None:
    set_query_tag("code.shard_presence")
    await _warm.wait()
    held: dict[str, leases.Lease] = {}
    while True:
        for g in groups():
            name = member_prefix(g) + host()
            try:
                if _aside():
                    if (lease := held.pop(name, None)) is not None:
                        await lease.release()
                elif (lease := held.get(name)) is None or lease.lost:
                    # A row this host's last process left is taken once it expires, and keeps
                    # the time the host joined while it was renewed within the grace.
                    taken = await leases.take_presence(
                        name, ttl_s=_PRESENCE_TTL_S, keeps_within_s=settings.code_shard_grace_s
                    )
                    if taken is not None:
                        held[name] = taken
                    else:
                        held.pop(name, None)
            except Exception as e:  # noqa: BLE001 — the pod's membership must outlive a failed take
                logger.warning("code shard presence %s: %s", name, e.__cause__ or e)
        await asyncio.sleep(_PRESENCE_CHECK_S)


def _reset_for_tests() -> None:
    global _warm, _forming_until
    _unkept_since.clear()
    _running.clear()
    _forming_by.clear()
    _warm = asyncio.Event()
    _forming_until = 0.0


__all__ = [
    "GROUP_PREFIX",
    "MEMBER_PREFIX",
    "entry_group",
    "groups",
    "heirs",
    "host",
    "join_cold_cell",
    "kept",
    "long_unkept",
    "member_prefix",
    "members",
    "mirror_key",
    "of_group",
    "owned",
    "owned_namespaces",
    "owner",
    "running",
    "start_presence",
    "warmed",
]
