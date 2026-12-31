"""The overlap of a source with the other registrations of its upstream tenant
(docs/architecture/document-sources.md, "Covered items and duplicate registrations").

After a turn of a source whose kind reports a tenant that ended a full listing
(`source_sync.ended_full_listing`: a full and complete turn, or a walk that moved its
`full_listed_at`), the items it and each other central registration of the tenant both
hold are counted, one statement per registration that reads the other's copies only at
the source's own item addresses (`documents.shared_items`), and kept in the source's sync
state (`OVERLAPS_KEY`), where `knowledge.source.inspect` reads them; any other turn
leaves the counts the state holds. A count that describes a shared source's copies read
per item, the source's own or the other registration's, goes only to a caller shown a
mirror's figures (`shown`, `sources._fill_overlaps`). A source holding its own credential
whose options hold no tenant learns it after any turn that ends ok, asked of the upstream
and written into its row (`source_covering.shared_tenant`); a connected source's turn
keeps its own in the turn's state. The counts hold no person data; a read that fails
leaves the counts the state holds.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from server.auth import authz
from server.auth.fail_closed import keeping_unverified
from server.core.ch import sequential_reads
from server.core.logging_config import log_value
from server.knowledge.api.models_sources import KnowledgeSourceOverlap
from server.knowledge.app import source_covering, source_draw
from server.knowledge.domain.source_passes import counts_shown
from server.knowledge.domain.sources import (
    MIRROR_ACCESS,
    KnowledgeSource,
    copy_tag,
    mirror_uri_suffix,
)
from server.knowledge.store import documents
from server.knowledge.store import sources as source_store

if TYPE_CHECKING:
    from server.knowledge.app.source_sync import TurnResult

log = logging.getLogger("loom.knowledge.overlap")

# The sync-state key of the counts: {other registration's source id: items both hold}.
OVERLAPS_KEY = "overlaps"
# The other registrations one turn counts, the first by namespace and name.
MAX_REGISTRATIONS = 20  # not a setting: bounds one turn's statements and its stored state


async def after_turn(
    src: KnowledgeSource, state: dict[str, str], turn: TurnResult, *, deadline: float
) -> None:
    """After a turn of `src` from its sync `state`: a central source whose options hold no
    tenant learns and keeps it once the turn ended ok, and, when the turn ended a full
    listing, `src`'s overlaps are counted into `turn`'s kind state (`OVERLAPS_KEY`). The
    turn's `mirror` names a mirrored source's home, and a connected turn's
    `registrations` those of its tenant its cover read. Never raises."""
    if src.kind not in source_covering.TENANT_KINDS:
        return
    from server.knowledge.app import source_sync  # it imports this module

    if src.credential_mode == "connected":
        # Its turn kept it in its state, learned with the token the turn held.
        tenant = str(turn.kind_state.get(source_covering.TENANT_STATE) or "")
    elif not source_covering.central(src):
        return
    elif src.tenant_key or not source_sync.ends_ok(turn):
        tenant = src.tenant_key
    else:
        tenant = await _learned(src, deadline)
    if not tenant:
        return
    try:
        if not await source_sync.ended_full_listing(src, state, turn):
            return
        counts = await _counted(src, tenant, turn.mirror, turn.registrations)
    except Exception as e:  # noqa: BLE001 — a count that does not read keeps the stored one
        log.warning(
            "source %s: overlaps not counted: %s", log_value(src.source_id), type(e).__name__
        )
        return
    if counts is not None:
        turn.kind_state[OVERLAPS_KEY] = counts


async def _learned(src: KnowledgeSource, deadline: float) -> str:
    """The tenant key of `src`, a central source whose options hold none, asked of its
    upstream by `deadline` and written into its row; '' when it does not answer. It is
    asked in a draw scope of its own on the turn's budget: a budget store outage met there
    sticks to that scope, so it leaves the tenant unlearned and the turn as it ended."""
    try:
        with source_draw.sync_scope(src, deadline=deadline):
            tenant = await source_covering.shared_tenant(src, deadline=deadline)
        if tenant:
            await _keep_tenant(src, tenant)
    except Exception as e:  # noqa: BLE001 — an unlearned tenant is asked again after the next turn
        log.warning("source %s: tenant not learned: %s", log_value(src.source_id), type(e).__name__)
        return ""
    return tenant


async def _counted(
    src: KnowledgeSource, tenant: str, mirror: str, found: list[KnowledgeSource] | None
) -> dict[str, int] | None:
    """{other registration's source id: items it and `src` both hold} for the other
    central registrations of `tenant`, the first MAX_REGISTRATIONS by namespace and name:
    `found`, those a connected turn's cover read, else read here; no statement when there
    are none. None while `src` keeps its copies in the mirror and `mirror` is unknown."""
    own = copy_set(src, mirror)
    if own is None:
        return None
    from server.knowledge.app import mirrors  # it imports this module through sources

    if found is None:
        found = await source_covering.tenant_registrations(src.org, tenant)
    others = [r for r in found if r.source_id != src.source_id][:MAX_REGISTRATIONS]
    homes = await mirrors.single_live_mirrors(
        src.org, (r.namespace for r in others if r.access in MIRROR_ACCESS)
    )
    counts: dict[str, int] = {}
    for other in others:
        theirs = copy_set(other, homes.get(other.namespace, ""))
        if theirs is not None:
            counts[other.source_id] = await documents.shared_items(src.org, own, theirs)
    return counts


def copy_set(src: KnowledgeSource, mirror: str) -> documents.CopySet | None:
    """Where `src`'s live copies are and how its addresses end: its namespace, or for a
    source whose copies live in the mirror (`MIRROR_ACCESS`) `mirror`, its namespace's
    mirror; None for such a source whose mirror is not known."""
    if src.access not in MIRROR_ACCESS:
        return documents.CopySet(src.namespace, copy_tag(src), "")
    if not mirror:
        return None
    return documents.CopySet(mirror, copy_tag(src), mirror_uri_suffix(src.source_id))


async def _keep_tenant(src: KnowledgeSource, tenant: str) -> None:
    """Write `tenant` into the options of `src`'s row under the namespace's sources lease,
    while the row is still the same active registration, holds none, and holds the
    credential `tenant` was asked with: a rotation during the turn keeps its own answer."""
    from server.knowledge.app import sources as source_ops  # it imports this module

    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            current = await source_store.latest_source(src.org, src.namespace, src.name)
        if (
            current is not None
            and current.active
            and current.source_id == src.source_id
            and not current.tenant_key
            and (current.credential_enc, current.secret_enc) == (src.credential_enc, src.secret_enc)
        ):
            await source_store.insert_source(dataclasses.replace(current, tenant_key=tenant))


async def shown(
    src: KnowledgeSource, detail: Mapping[str, Any]
) -> list[KnowledgeSourceOverlap] | None:
    """`src`'s overlaps as its sync-state `detail` holds them, the most first, each other
    registration that is still active named where the caller reads its namespace and
    unnamed elsewhere; None before a turn counted them. A count against a registration
    whose copies are read per item (not `counts_shown`) describes copies only some readers
    of its namespace read, so it goes to no caller. A namespace whose check could not
    verify is noted and left unnamed, and marks the answer the server's through the
    private work an inspect over a mirror runs in (`fail_closed.keeping_unverified`)."""
    stored = detail.get(OVERLAPS_KEY)
    if not isinstance(stored, dict):
        return None
    counts = {str(k): v for k, v in stored.items() if type(v) is int and v >= 0}
    rows = await source_store.latest_by_id(src.org, sorted(counts))
    live = [r for r in rows if r.active and r.source_id in counts and counts_shown(r)]
    with keeping_unverified():
        readable = set(
            await authz.readable_among(
                src.org, [r.namespace for r in live], unverified="source_overlaps_unverified"
            )
        )
    out = [
        KnowledgeSourceOverlap(
            namespace=r.namespace if r.namespace in readable else "",
            name=r.name if r.namespace in readable else "",
            items=counts[r.source_id],
        )
        for r in live
    ]
    return sorted(out, key=lambda o: (-o.items, o.namespace, o.name))
