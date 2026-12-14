"""Entry shards: which workers pod runs a code entry's passes, in Postgres mode.

In Postgres mode every workers pod (`leader.runs_shards()`: it serves no traffic,
contends for the workers lease and runs its workers in process) runs `code_ingest` and
the compiler tiers over the code entries it owns, whether or not it leads. An entry's
owner is the rendezvous-hash winner of its mirror key (`git_dir`, else `git_remote`)
among the members, so the branches of one repository land on one pod, and a pod that
joins or leaves moves only the entries it wins or won.

A member is a host whose presence row `code_shard/<host>` in `loom.leases` was renewed
within `code_shard_grace_s`. A pod takes its row once its mirror warm-up has cloned the
mirrors it would own (`warmed`, `start_presence`), gives it up while it stands aside for
a drifted configuration or a shut cell gate, and keeps it through a shutdown: a restart
within the grace moves no entry, since the row the host's last process renewed still
counts. A pass reads the members once (`owned`). Each run still takes its entry's lease
without waiting, which keeps two pods off one entry while their reads of the members
differ.

A pod keeps the mirrors it would own if it were a member (`kept`): the warm-up clones only
those, and the mirror sweep removes one it has not kept for the grace (`long_unkept`).

ClickHouse-only, and any process that is not a workers pod, owns every entry: `owned` and
`kept` return their argument and send no statement.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import time
from collections.abc import Iterable, Sequence
from typing import Any

from server.core import leases, readiness
from server.core.background import detached_task
from server.core.ch import set_query_tag
from server.settings import settings
from server.workers import leader

logger = logging.getLogger("loom.code_index.shards")

MEMBER_PREFIX = "code_shard/"
# How long a presence row outlives its last renewal before the host's next process may
# take it; membership counts `code_shard_grace_s` from that renewal instead.
_PRESENCE_TTL_S = 60.0  # not a setting: only how soon a restarted process takes its row
# How often the presence loop checks its row and whether the pod stands aside.
_PRESENCE_CHECK_S = _PRESENCE_TTL_S / 6

# Mirror key -> when (monotonic) this pod first found it did not keep that mirror.
_unkept_since: dict[str, float] = {}
# Set once the mirror warm-up has cloned what this pod would own.
_warm = asyncio.Event()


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


async def members() -> list[str]:
    """The hosts whose presence row was renewed within `code_shard_grace_s`.
    LeaseUnavailable when Postgres cannot answer."""
    names = await leases.names_renewed_within(MEMBER_PREFIX, settings.code_shard_grace_s)
    return [name.removeprefix(MEMBER_PREFIX) for name in names]


async def owned[T](entries: Sequence[T]) -> list[T]:
    """The entries this pod runs: on a workers pod the ones it wins among the members,
    none while it is not one; elsewhere every entry, with no statement."""
    if not leader.runs_shards():
        return list(entries)
    found, me = await members(), host()
    return [cfg for cfg in entries if owner(mirror_key(cfg), found) == me]


async def kept[T](entries: Sequence[T]) -> list[T]:
    """The entries whose mirror this pod keeps: the ones it would win were it a member;
    elsewhere every entry, with no statement."""
    if not leader.runs_shards():
        return list(entries)
    me = host()
    found = {*await members(), me}
    return [cfg for cfg in entries if owner(mirror_key(cfg), found) == me]


async def heirs(entries: Sequence[Any]) -> dict[str, str] | None:
    """Mirror key -> the member that would own it were this pod lost, for the entries this
    pod keeps ('' with no other member). None outside a workers pod."""
    if not leader.runs_shards():
        return None
    me = host()
    others = set(await members()) - {me}
    return {
        mirror_key(cfg): owner(mirror_key(cfg), others) or ""
        for cfg in entries
        if owner(mirror_key(cfg), {*others, me}) == me
    }


async def long_unkept[T](entries: Sequence[T]) -> list[T]:
    """The entries whose mirror this pod has not kept for `code_shard_grace_s`, counted in
    this process: the mirror sweep removes their mirrors and checkouts. Nothing outside a
    workers pod, with no statement."""
    if not leader.runs_shards():
        return []
    keep = {mirror_key(cfg) for cfg in await kept(entries)}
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


def start_presence() -> asyncio.Task[None] | None:
    """Keep this workers pod's presence row from its warm-up on; None elsewhere."""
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
    name = MEMBER_PREFIX + host()
    lease: leases.Lease | None = None
    while True:
        try:
            if _aside():
                if lease is not None:
                    await lease.release()
                    lease = None
            elif lease is None or lease.lost:
                # A row this host's last process left is taken once it expires.
                lease = await leases.take(name, ttl_s=_PRESENCE_TTL_S, renew=True)
        except Exception as e:  # noqa: BLE001 — the pod's membership must outlive a failed take
            logger.warning("code shard presence %s: %s", name, e.__cause__ or e)
        await asyncio.sleep(_PRESENCE_CHECK_S)


def _reset_for_tests() -> None:
    global _warm
    _unkept_since.clear()
    _warm = asyncio.Event()


__all__ = [
    "MEMBER_PREFIX",
    "heirs",
    "host",
    "kept",
    "long_unkept",
    "members",
    "mirror_key",
    "owned",
    "owner",
    "start_presence",
    "warmed",
]
