"""`knowledge.get` with `fresh`: each document a read serves, read again from its source
now (`server.live.app.fresh`), after the copy is authorized and before its page is cut to
the reply budget.

The answer carries what the source holds now (`fresh`), or why it was not read
(`fresh_unavailable`), beside the copy, which is served as stored: nothing a fresh read
returns is stored, and the broker's `live.leg` audit row of the read names the source,
its credential mode and the document. A mirrored copy the source no longer lets its
reader open answers as an address that holds no document; any other copy that reads
`no_access` (its source's own credential lost it) is served with that state.

No live text is served: a document's text is served only as the write path's screen
stored it, so a fresh read says whether the copy changed (a copy written without a
revision by its text's hash), and the source's sync, which a changed read asks for,
stores the new text through the screen. The upstream title is masked as a write masks a
title, the link is served as a stored link is, and the whole answer fits in
`FRESH_CHARS` of a reply.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any, Final

from server.auth.context import current_auth
from server.code.domain import units
from server.core.escaped_text import fitting_end
from server.core.fresh import Fresh, FreshUnavailable, outcome
from server.core.ifc import UNTRUSTED_CLASSES
from server.core.read_envelope import current_budget
from server.knowledge.api.models_knowledge import DocumentAnswer
from server.knowledge.app import screening
from server.knowledge.domain.source_fields import display_link
from server.knowledge.store.documents import DocumentRow
from server.live.app import broker, fresh
from server.memory.domain import prompt_fence
from server.memory.domain.provenance import fenced_class
from server.observability import metrics
from server.observability.budgets import request_time_left_s
from server.settings import settings

log = logging.getLogger(__name__)

# The latency budget shape of a read with `fresh`, which waits on its sources.
FRESH_SHAPE: Final = "fresh"
# not a setting: the most a fresh answer takes in a reply, its key included and, over MCP
# on a copied document, its fences too, which a read of several documents holds for each
# before any is read again
FRESH_CHARS: Final = 1024
# What a fresh answer that outgrows `FRESH_CHARS` leaves out first, in order, before its
# title is cut.
_YIELDING: Final = ("permalink", "revision", "status")
# The columns of a document row a fresh read names its copy by.
_ITEM_COLUMNS: Final = frozenset(
    {"namespace", "source_uri", "actor", "tags", "metadata", "content_sha256"}
)


def fresh_deadline() -> float:
    """When a fresh read stops (`time.monotonic()`): `knowledge_live_search_timeout_s` from
    now, or sooner, when what is left of the request's budget, which prices a read with
    `fresh` by its own shape, runs out first (`request_time_left_s`)."""
    left_s = request_time_left_s("knowledge.get")
    return time.monotonic() + min(settings.knowledge_live_search_timeout_s, left_s)


async def verify(
    org: str, namespace: str, row: DocumentRow, output: DocumentAnswer, *, mirrored: bool
) -> bool:
    """Read the copy `row`, which a read in `namespace` serves in `output`, from its source
    now, and set `output.fresh` or `output.fresh_unavailable`. False, with neither set, for
    a mirrored copy the source no longer lets its reader open, which the read answers as a
    missing address."""
    item = fresh.item_of(org, namespace, row.model_dump(include=set(_ITEM_COLUMNS)))
    result: Fresh | FreshUnavailable = (
        FreshUnavailable(reason="no_binding")
        if item is None
        else await fresh.verify(
            item, broker.request_reach(current_auth()), deadline=fresh_deadline()
        )
    )
    if isinstance(result, Fresh) and result.state == "no_access" and mirrored:
        log.debug("fresh read in %s: missing", namespace)
        return False
    if isinstance(result, Fresh):
        # Over MCP a copied document's fresh text is fenced, and its room holds the fences.
        copied = fenced_class(row.source_class) in UNTRUSTED_CLASSES
        fenced = current_budget().fences_copied_text and copied
        output.fresh = await _served(org, namespace, row.tags, result, fenced=fenced)
        label = outcome(result.state, result.changed)
    else:
        output.fresh_unavailable = label = result.reason
    metrics.record_fetch_fresh(outcome=label)
    log.debug("fresh read in %s: %s", namespace, label)
    return True


def unbound(output: DocumentAnswer) -> None:
    """Answer `output`, which no source holds (a catalogue card, Loom's own description of
    a source), `no_binding`, counted as a document no reader binds is."""
    output.fresh_unavailable = "no_binding"
    metrics.record_fetch_fresh(outcome="no_binding")


async def _served(
    org: str, namespace: str, tags: Sequence[str], result: Fresh, *, fenced: bool
) -> Fresh:
    """`result` as a read serves it: its title masked as a write masks a title, its link
    only when a read would serve it as a document's stored link, within `FRESH_CHARS` as
    the reply sends it, fenced when `fenced`."""
    title = await _masked_title(org, namespace, tags, result.title)
    served = result.model_copy(update={"title": title, "permalink": display_link(result.permalink)})
    return _within_room(served, fenced=fenced)


async def _masked_title(
    org: str, namespace: str, tags: Sequence[str], title: str | None
) -> str | None:
    """`title` with each value the screen reads as a credential masked but one the allow
    patterns of the copy's source match whole (`screening.masked_all`, off the event
    loop), as a write stores a title. The patterns are read only for a title that holds
    such a value; when they cannot be, every value is masked."""
    if not title:
        return title
    (bare,) = await screening.masked_all([title])
    if bare == title:
        return title
    try:
        policy = await screening.owner_policy(org, namespace, tags)
    except Exception as e:  # noqa: BLE001 — unread allow patterns mask every value, never fail the read
        log.warning(
            "fresh read: the source's allow patterns could not be read: %s", type(e).__name__
        )
        return bare
    (allowed,) = await screening.masked_all([title], policy.allow)
    return allowed


def _within_room(result: Fresh, *, fenced: bool) -> Fresh:
    """`result` in at most `FRESH_CHARS` of a reply, fenced when `fenced`: while the rest
    does not fit without its title, its link, then its revision and status, are left out,
    and the title is cut to the room left beside its fence. The time, the state and
    whether the copy changed always fit."""
    if _taken(result, fenced) <= FRESH_CHARS:
        return result
    title = result.title or ""
    result = result.model_copy(update={"title": None})
    for name in _YIELDING:
        if _taken(result, fenced) <= FRESH_CHARS:
            break
        result = result.model_copy(update={name: None})
    # A one-character title measures the field's key and, when fenced, its fence; a link
    # the fence writes as text is never longer, so the cut title fits beside it.
    room = FRESH_CHARS - _taken(result.model_copy(update={"title": "x"}), fenced) + 1
    cut = title[: fitting_end(title, 0, len(title), room)] if room > 0 else ""
    return result.model_copy(update={"title": cut or None})


def _taken(result: Fresh, fenced: bool) -> int:
    """What `result` takes in an answer, its key included, as `units.reply_chars` measures
    a reply; when `fenced`, as the MCP fence of a copied document sends it."""
    sent: dict[str, Any] = {"fresh": result.model_dump(mode="json")}
    if fenced:
        nonce = prompt_fence.new_nonce()  # a fence is as long under any nonce
        copied, _ = prompt_fence.fence_untrusted({**sent, "source_class": "imported"}, nonce)
        sent = {"fresh": copied["fresh"]}
    return units.reply_chars(sent)
