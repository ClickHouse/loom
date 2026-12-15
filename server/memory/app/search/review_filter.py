"""`reviewed_only`: a search serves only memory rows a person other than their writer
attested at their current content.

The legs narrow their scan to rows whose search copy carries a live attestation, a
superset: a process's attestation and a writer's own set that flag too. The check here
decides, on the head of each row, before the page is cut and on every later page. It
fails closed: a row the read did not return, and every row of a read that failed, is
dropped. A row that passes is stamped; `keep_stamped` serves no hit without the stamp,
so a stage that adds rows after the cut cannot pass the filter.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from server.core.errors import ValidationError
from server.core.hashing import hash_text
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search.context import SearchContext
from server.memory.app.search.pg_validation import doc_key
from server.memory.app.search_tag_filter import tagged_row_hit
from server.memory.domain.copy_rules import served_reviewed
from server.memory.domain.search_types import is_shared_row, names_row
from server.memory.store.reads import guidance_heads
from server.memory.store.rows import IdentityKey
from server.observability import degradations

log = logging.getLogger(__name__)


def refuse_combinations(input: MemorySearchInput) -> None:
    """Refuse the fields `reviewed_only` cannot hold beside it, by name: a time field
    (the check reads current reviews), the tiers that place rows outside the ranked pool,
    the bodies that serve document units, and a search without the memory leg."""
    if not input.reviewed_only:
        return
    # A value the namespace's retrieval defaults filled is named as such: the caller sent none.
    by_default = "bodies" in input._namespace_defaults_applied
    bodies = f'bodies "{input.bodies}"' + (
        ' (the namespace\'s retrieval default; send bodies "full")' if by_default else ""
    )
    refused = {
        "as_of": input.as_of is not None,
        "known_as_of": input.known_as_of is not None,
        "recent_first": input.recent_first > 0,
        "anchor_first": input.anchor_first > 0,
        bodies: input.bodies in ("unit", "source"),
        "legs without memory": input.legs is not None and "memory" not in input.legs,
    }
    for field, sent in refused.items():
        if sent:
            raise ValidationError(f"reviewed_only cannot be combined with {field}")


def head_passes(head: dict[str, Any] | None) -> bool:
    """Whether the head `guidance_heads` read for a row passes the rule
    (`copy_rules.served_reviewed`); a row with no head does not."""
    if head is None:
        return False
    return served_reviewed(
        SimpleNamespace(
            tombstoned_at=head.get("tombstoned_at"),
            status=str(head.get("status") or ""),
            actor=str(head.get("actor") or ""),
            verified_by=str(head.get("verified_by") or ""),
            verified_sha256=hash_text(head.get("verified_sha256")),
            content_sha256=hash_text(head.get("content_sha256")),
        )
    )


def stored_row_hit(hit: _MemorySearchHit) -> bool:
    """Whether a hit is a row of `loom.memory` a check by its head can read: its leg read
    the row's identity, and it is no chunk, digest, summary, computed row or shared copy."""
    return names_row(hit) and tagged_row_hit(hit) and not is_shared_row(hit)


async def enforce_reviewed_only(
    hits: list[_MemorySearchHit], input: MemorySearchInput, work: dict[str, Any]
) -> list[_MemorySearchHit]:
    """The hits of `hits` that pass the rule, in their order, each stamped `_reviewed`.
    One keyed read of the heads of the whole list, each row keyed by its own namespace;
    `work["review_filter_dropped"]` counts what was dropped. A read that fails drops every
    row and names `review_check_rows_dropped` in `degraded`."""
    keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if stored_row_hit(hit)
    }
    heads: dict[IdentityKey, dict[str, Any]] = {}
    if keys:
        try:
            heads = await guidance_heads(sorted(set(keys.values())))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a failed review read must drop the rows, not serve them
            degradations.partial("memory.search", "review_check_rows_dropped", e)
            log.warning("memory.search: review check unread, %d rows dropped", len(keys))
    kept = []
    for i, key in keys.items():
        if head_passes(heads.get(key)):
            hits[i]._reviewed = True
            kept.append(hits[i])
    work["review_filter_dropped"] = int(work.get("review_filter_dropped", 0)) + (
        len(hits) - len(kept)
    )
    return kept


def keep_stamped(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """`hits` without the rows the check did not stamp, which a stage added after it ran;
    the parked tail and the reader's order lose them too."""
    kept = [h for h in hits if h._reviewed]
    ctx.page_tail = [h for h in ctx.page_tail if h._reviewed]
    ctx.reader_order = [h for h in ctx.reader_order if h._reviewed]
    if dropped := len(hits) - len(kept):
        work = ctx.actual_work
        work["review_filter_dropped"] = int(work.get("review_filter_dropped", 0)) + dropped
    return kept
