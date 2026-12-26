"""The release evaluators of a rolling source's copies a legal hold kept
(docs/architecture/source-governance.md#rolling-sources): cause `rolling_expired`, past
their window (`rolling_sweep`), and a Drive source's `credential_revoked`, whose purge a
refused token queued (`source_sync.rolling_revocation`). A removed source's copies
(`source_removed`) go on release whatever its kind (`hold_release`): its terms' duty to
delete outlives its row."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.knowledge.app import document_state, hold_release
from server.knowledge.domain import rolling
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import LAST_OK_AT, KnowledgeSource, json_object, source_tag
from server.knowledge.store import sources as sources_store

log = logging.getLogger(__name__)


async def rolling_expired(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """Remove while the copy at the address is still past its expire age, and whatever a
    source gone, or now of a kind that is not rolling, left. A record in a mirror resolves
    to no source, since the release leg reads the registry of the record's namespace, so it
    is removed even where a mirror turn derived the copy again since: that turn's next
    listing fetches the file again. Cancel once the source keeps its copies (an attested
    source that sets no window), or the head is no longer its copy, or a derivation since
    wrote a copy within its age. Keep while the heads cannot be read."""
    if src is None or not src.active or not rolling.rolling_kind(src.kind):
        return {r.removal_id: "remove" for r in removals}
    window = rolling.rolling_of(src)
    if window is None:
        return {r.removal_id: "cancel" for r in removals}
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in removals]
        )
    except Exception as e:  # noqa: BLE001 — an unread head is no verdict: the records wait for the next pass
        log.warning("rolling release: %s: heads not read, %d kept: %s", src.name, len(removals), e)
        return {r.removal_id: "keep" for r in removals}
    tag = source_tag(src.name)
    now = utc_now()
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            out[r.removal_id] = "remove"  # gone already: the leg marks the record removed
        elif tag not in head.tags:
            out[r.removal_id] = "cancel"  # no longer this source's copy
        else:
            derived = parse_iso_aware(head.metadata.get("derived_at"))
            fresh = derived is not None and now - derived < window.expire_age
            out[r.removal_id] = "cancel" if fresh else "remove"
    return out


async def drive_revoked(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """Of a shared credential's source, whose own turns run the refused-token clock: cancel
    once the registration that wrote the record is active and read its folder store again
    after it, its token passing: no clock runs, and a turn ended ok since (`LAST_OK_AT`),
    so its copies are its own again. Else remove, as the terms' duty to delete outlives
    the source row: the source removed or stopped, its token still refused, or the row a
    later registration of the name. Keep while the sync state cannot be read. A worker or
    connected source's records, and those with no row to read (which `hold_release` hands
    every kind's evaluator), are judged as every kind's
    (`revocation_purge.revoked_verdicts`)."""
    if src is None or src.credential_mode != "shared":
        from server.knowledge.app import revocation_purge  # it imports the release leg

        return dict(await revocation_purge.revoked_verdicts(src, removals))
    if not src.active:
        return {r.removal_id: "remove" for r in removals}
    try:
        with sequential_reads(), decision_reads():
            states = await sources_store.read_states(
                src.org, src.namespace, {src.name: src.source_id}
            )
    except Exception as e:  # noqa: BLE001 — an unread sync state is no verdict: the records wait for the next pass
        log.warning("rolling release: %s: sync state unread: %s", src.name, type(e).__name__)
        return {r.removal_id: "keep" for r in removals}
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    ok_at = None if detail.get("revoked_since") else parse_iso_aware(detail.get(LAST_OK_AT))
    created = as_aware_utc(src.created_at)
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        written = as_aware_utc(r.changed_at)
        back = (
            ok_at is not None
            and created is not None
            and written is not None
            and created <= written < ok_at
        )
        out[r.removal_id] = "cancel" if back else "remove"
    return out


hold_release.register("*", "rolling_expired", rolling_expired)
hold_release.register("gdrive", "credential_revoked", drive_revoked)
