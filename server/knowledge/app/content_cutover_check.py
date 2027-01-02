"""What the content tier's cutover copy and a content writer would refuse, read from the
deployment's stores without serving and without a write
(docs/operations/upgrades.md#the-content-cutover-check): `loom content cutover check` prints
it, and `loom doctor` prints it as its `content_cutover` line. Postgres mode only:
ClickHouse-only and Loom Lite have no content shards and never import this module.

Until the copy's end is recorded, it names each of main's waiting erasure rows an active
hold keeps that the copy would refuse, with the copy's own rule (`content_cutover.refusal`);
each row no active hold covers (`hold_waits.free_rows`), which the release leg has not
finished yet; and what content writes need: an active pooled shard, a batch log table a
writer starts on, and the writer listener's port and secret.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Any, Final

from server.core import ch, content_directory, shard_replaced_tables
from server.core.listed_names import quoted_scope
from server.erasure.app import hold_waits
from server.knowledge.app import content_cutover, legal_holds
from server.knowledge.domain.legal_holds import HoldsUnreadable, hold_label
from server.knowledge.store import batch_logs
from server.knowledge.store import content_cutover as store
from server.settings import settings

# What `loom doctor` says when nothing is named.
CLEAN: Final = (
    "no waiting erasure row refuses a namespace of the content cutover's copy or waits for "
    "the release leg, and a content writer lacks nothing, or the copy has ended"
)
# A waiting row no active hold covers: the release leg finishes it on the serving build.
_UNFINISHED: Final = content_cutover.Refusal.UNFINISHED
NO_POOLED: Final = (
    "no active pooled content shard is registered, which the copy places an org's "
    "namespaces on unless the org has a dedicated shard: register one (`loom content shard "
    "add --warehouse <name> --database <name> --writer <host:port> --apply`)"
)
NO_PORT: Final = (
    "content_writer_port (LOOM_CONTENT_WRITER_PORT) is unset, so a process holds no content "
    "writer lease and takes no content write: set the first port of the writer listener"
)
NO_SECRET: Final = (
    "content_writer_secret (LOOM_CONTENT_WRITER_SECRET) is unset, and a process with "
    "content_writer_port set does not start without it: set it on every server pod"
)


async def refusals() -> list[str]:
    """What the copy, or a content writer, would refuse, and the waits the release leg has
    not finished yet: a sentence each, with the step that clears it. Empty when none is
    left, or once the copy has ended."""
    if await store.record(store.COPIED):
        return []
    # The copy's reads name the tables the guard keeps every other reader from.
    with shard_replaced_tables.migrating():
        found = await _refused_waits()
    return found + await _needs()


async def _refused_waits() -> list[str]:
    """The waits the copy would refuse or the release leg has not finished, of every
    namespace it takes and has not verified that holds a waiting row."""
    waiting: defaultdict[str, list[str]] = defaultdict(list)
    for org, namespace in await hold_waits.waiting_versions():
        waiting[org].append(namespace)
    found = []
    for org, namespaces in sorted(waiting.items()):
        taken = set(await content_cutover.namespaces_of(org)) - await store.verified(org)
        for namespace in sorted(taken.intersection(namespaces)):
            found += await _waits(org, namespace)
    return found


async def _waits(org: str, namespace: str) -> list[str]:
    """Main's waiting rows of the namespace the copy would refuse, and those no active hold
    covers, which the release leg has not finished yet: a sentence per erasure, reason and
    holds."""
    rows = await store.waiting(org, namespace)
    if not rows:
        return []
    where = quoted_scope(org, namespace)
    try:
        # The free rows are waiting rows: every one of them fits the limit.
        free = {
            hold_waits.wait_key(r) for r in await hold_waits.free_rows(org, namespace, len(rows))
        }
        named: list[tuple[dict[str, Any], content_cutover.Refusal]] = []
        for r in rows:
            why = _UNFINISHED if hold_waits.wait_key(r) in free else content_cutover.refusal(r)
            if why:
                named.append((r, why))
        if not named:
            return []
        held = await legal_holds.held_set(org, namespace)
        uris = sorted({str(r["source_uri"]) for r, why in named if why != _UNFINISHED})
        covering = await legal_holds.held_documents(org, namespace, uris, held=held)
    except HoldsUnreadable as e:
        return [
            f"{where}: its legal holds could not be read ({e}), and the copy stops there: run "
            "the check again once they read"
        ]
    groups: Counter[tuple[str, str, content_cutover.Refusal, tuple[int, ...]]] = Counter()
    for r, why in named:
        uri = str(r["source_uri"])
        holds: Sequence[int] = ()
        if why != _UNFINISHED:
            holds = covering.get(uri) or held.covers(str(r["source_name"]) or None, uri)
        groups[(str(r["erasure_id"]), str(r["scope_type"]), why, tuple(holds))] += 1
    return [_wait_line(where, *group, n) for group, n in sorted(groups.items())]


def _wait_line(
    where: str,
    erasure: str,
    scope_type: str,
    why: content_cutover.Refusal,
    holds: Sequence[int],
    documents: int,
) -> str:
    plural = "" if documents == 1 else "s"
    if why == _UNFINISHED:
        return (
            f"{where}: erasure {erasure} of scope {scope_type} waits for {documents} "
            f"document{plural} no active legal hold keeps, and {why}: the release leg runs "
            "it on its next pass, and while it waits, the leg's log names why (`hold waits: "
            "erasure ... not finished`)"
        )
    named = ", ".join(hold_label(h) for h in holds) or "an active hold"
    return (
        f"{where}: erasure {erasure} of scope {scope_type} waits on {named} for {documents} "
        f"document{plural}, and {why}: release {named} "
        "(`knowledge.legal_hold.release`), and the release leg finishes the erasure"
    )


async def _needs() -> list[str]:
    """What content writes need and the deployment lacks: an active pooled shard, a batch
    log table a writer starts on (`batch_logs.check_replicated`), and the writer listener's
    port and secret."""
    found = []
    shards = (await content_directory.registry()).shards.values()
    if not any(s.kind == "pooled" and s.state == "active" for s in shards):
        found.append(NO_POOLED)
    try:
        await batch_logs.check_replicated(ch.get_client())
    except batch_logs.LogNotReplicated as e:
        found.append(str(e))
    if not settings.content_writer_port:
        found.append(NO_PORT)
    if not settings.content_writer_secret:
        found.append(NO_SECRET)
    return found


__all__ = ["CLEAN", "NO_POOLED", "NO_PORT", "NO_SECRET", "refusals"]
