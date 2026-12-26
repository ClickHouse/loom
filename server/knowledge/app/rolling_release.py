"""The release evaluator of cause `rolling_expired`: what a legal hold kept of a rolling
source's copies past their window (`rolling_sweep`) once the hold is released
(docs/architecture/source-governance.md#rolling-sources)."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from server.core.datetimes import parse_iso_aware, utc_now
from server.knowledge.app import document_state, hold_release
from server.knowledge.domain import rolling
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource, source_tag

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


hold_release.register("*", "rolling_expired", rolling_expired)
