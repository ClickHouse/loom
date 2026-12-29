"""A namespace's mirrors: the erasure saga erases them with the namespace they belong to,
and the sync writes a mirrored source's documents into one
(docs/architecture/document-sources.md, The mirror)."""

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Final

from server.auth.directory import directory
from server.core.ch import sequential_reads
from server.core.errors import BackendUnavailableError
from server.core.naming import is_mirror_name, new_mirror_name
from server.core.ttl_cache import TtlCache
from server.knowledge.app.sources import sources_lease
from server.knowledge.domain.sources import MIRROR_ACCESS, MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import mirror_latch
from server.knowledge.store.mirrors import (
    add_mirror,
    forget_frozen,
    forget_mirrors,
    mirrors_of,
    owners_of,
)

_sleep = asyncio.sleep  # the wait a test replaces

# not a setting: how late a read in this process finds a mirror another process registered
SINGLE_MIRROR_TTL_S: Final = 10.0
# (org, namespace) -> its one live mirror, '' for none or several (`single_live_mirror`). A
# mirror this process registers drops its namespace's entry.
_single: TtlCache[tuple[str, str], str] = TtlCache(
    SINGLE_MIRROR_TTL_S, name="knowledge.single_mirrors", maxsize=10_000
)


async def homed(src: KnowledgeSource) -> KnowledgeSource:
    """`src` naming its namespace's live mirror, where a mirrored or observed source's
    copies live (`domain.home` reads it): a registry row stores none, and the sync sets it
    for a turn. Unchanged for any other source, and in a namespace with no mirror, which
    holds no copy of it."""
    if not _unhomed(src):
        return src
    mirror = await live_mirror(src.org, src.namespace)
    return dataclasses.replace(src, mirror=mirror) if mirror else src


async def homed_all(org: str, sources: Sequence[KnowledgeSource]) -> tuple[KnowledgeSource, ...]:
    """Each of `sources`, all of `org`, as `homed` gives it, from one read of the live
    mirrors of the namespaces whose mirrored sources name none."""
    namespaces = sorted({src.namespace for src in sources if _unhomed(src)})
    live = await live_mirrors(org, namespaces) if namespaces else {}
    return tuple(
        dataclasses.replace(src, mirror=live[src.namespace])
        if _unhomed(src) and src.namespace in live
        else src
        for src in sources
    )


def _unhomed(src: KnowledgeSource) -> bool:
    """A mirrored or observed source that names no mirror, as its registry row reads."""
    return src.access in MIRROR_ACCESS and not src.mirror


async def assigned_home(src: KnowledgeSource) -> str:
    """Where the copies of `src`, a source assigned to a worker subject, live: its
    namespace, or for a mirrored one its namespace's live mirror, "" when it has none, so
    the source holds no copy. Never makes a mirror."""
    if src.access != MIRRORED_ACCESS:
        return src.namespace
    return await live_mirror(src.org, src.namespace)


async def assigned_homes(src: KnowledgeSource) -> list[str]:
    """Every place the copies of `src`, a source assigned to a worker subject, can live
    whatever its access now: its namespace, and its namespace's live mirror when it has
    one. A switch of its access leaves its copies at the previous home until they are
    retired, and restorable there after. Never makes a mirror."""
    mirror = await live_mirror(src.org, src.namespace)
    return [src.namespace, mirror] if mirror else [src.namespace]


async def live_mirror(org: str, namespace: str) -> str:
    """The namespace's live mirror, or "" when it has none."""
    return (await live_mirrors(org, [namespace])).get(namespace, "")


async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
    """Each of `namespaces` that has a live mirror -> that mirror, the first by name where
    it has several, in one read on every replica's writes, so a mirror another replica
    made is found."""
    with sequential_reads():
        live = await mirrors_of(org, list(namespaces), live_only=True)
    homes: dict[str, str] = {}
    for mirror, ns in live.items():  # in name order
        homes.setdefault(ns, mirror)
    return homes


async def every_mirror(org: str, namespace: str) -> list[str]:
    """Every mirror the namespace has had, written `deleted` or not, in name order, in one
    read on every replica's writes; none when it never had one."""
    with sequential_reads():
        return sorted(await mirrors_of(org, [namespace]))


async def single_live_mirrors(org: str, namespaces: Iterable[str]) -> dict[str, str]:
    """Each of `namespaces` that has exactly one live mirror -> that mirror, the one a read
    of its per-item copies binds (none while it has several); one read, none for no
    namespace."""
    names = sorted(set(namespaces))
    if not names:
        return {}
    with sequential_reads():
        live = await mirrors_of(org, names, live_only=True)
    found: dict[str, list[str]] = {}
    for mirror, ns in live.items():
        found.setdefault(ns, []).append(mirror)
    return {ns: mirrors[0] for ns, mirrors in found.items() if len(mirrors) == 1}


async def single_live_mirror(org: str, namespace: str) -> str:
    """The namespace's one live mirror (`single_live_mirrors`), '' for none or several,
    kept for `SINGLE_MIRROR_TTL_S`: a read of a namespace's per-item decisions asks on
    every request, and most namespaces have none."""
    key = (org, namespace)
    if (kept := _single.get(key)) is not None:
        return kept
    generation = _single.generation
    mirror = (await single_live_mirrors(org, [namespace])).get(namespace, "")
    _single.put(key, mirror, generation=generation)
    return mirror


async def home_of(org: str, namespace: str) -> str:
    """The namespace `namespace` is the mirror of, by its registry row whether or not the
    mirror was since forgotten: the namespace whose speaker keep-out entries hold its
    copies' people. `namespace` itself when it has no mirror's name or no row names it."""
    if not is_mirror_name(namespace):
        return namespace
    with sequential_reads():
        owners = await owners_of([(org, namespace)])
    return owners.get((org, namespace), namespace)


async def ensure_mirror(
    org: str, namespace: str, *, still_current: Callable[[], Awaitable[object]]
) -> str:
    """The namespace's live mirror, made under its sources lease if it has none, once the
    deployment's mirror latch is set: from the first mirror on, a client that does not
    declare session protection is refused session content whatever
    `knowledge_mirrored_sources_enabled` says (document-sources.md, The session rule).

    A new mirror is registered `mirror_latch.KEPT_SECONDS` after a fresh proof set the
    latch, so an absence any process kept from before the write has expired by then. The
    wait is outside the lease: it holds no other turn of the namespace. A live mirror is
    returned once `latch_before_write` answered. `BackendUnavailableError` when the latch
    could not be set. `still_current` raises under the lease when an erasure removed the
    asking source meanwhile, so no mirror outlives its namespace (rolling-upgrade rules 52
    and 54)."""
    if live := await live_mirror(org, namespace):
        await latch_before_write()
        return live
    await _latch(reuse_kept=False)
    await _sleep(mirror_latch.KEPT_SECONDS)
    async with sources_lease(org, namespace):
        if live := await live_mirror(org, namespace):
            # Another turn made it while this one waited, or a replica of the build
            # before, which sets no latch for it.
            await latch_before_write()
            return live
        await still_current()
        return await _register_mirror(org, namespace)


async def latch_before_write() -> None:
    """Before a turn writes a live mirror it found: the deployment's mirror latch set, or
    a kept `set` answered, so a mirror made by a build that set no latch, or whose latch a
    restore took back, is latched by the next turn that writes it. A kept `set` answers in
    place of a proof for `mirror_latch.KEPT_SECONDS`. `BackendUnavailableError` when the
    latch could not be set, before anything is written to the mirror."""
    await _latch(reuse_kept=True)


async def _latch(*, reuse_kept: bool) -> None:
    """Set the deployment's mirror latch (`mirror_latch.ensure`), or answer from a kept
    `set` with `reuse_kept`. A latch that could not be set answers 503 with a 5 s wait, as
    a session proof that was not read does (`session_admission.require`): nothing was
    written, and a resend runs the proof whole."""
    try:
        await mirror_latch.ensure(reuse_kept=reuse_kept)
    except mirror_latch.LatchUnavailable:
        raise BackendUnavailableError(
            "Session protection could not be set before a mirror is written; retry shortly",
            operation="session_protection",
            retry_after_s=5,
        ) from None


async def _register_mirror(org: str, namespace: str) -> str:
    """A new mirror for the namespace, registered once the latch has been set for
    `mirror_latch.KEPT_SECONDS` (`ensure_mirror`)."""
    mirror = new_mirror_name()
    while await directory().in_use(org, mirror):
        mirror = new_mirror_name()
    await add_mirror(org, namespace, mirror)
    _single.pop((org, namespace))
    return mirror


__all__ = [
    "assigned_home",
    "assigned_homes",
    "ensure_mirror",
    "forget_frozen",
    "forget_mirrors",
    "home_of",
    "latch_before_write",
    "live_mirror",
    "live_mirrors",
    "mirrors_of",
    "single_live_mirror",
]
