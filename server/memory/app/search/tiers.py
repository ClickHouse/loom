"""The anchor_first / recent_first tiers placed ahead of the similarity hits, the
body-length floor, and the belted finish of the paraphrase path."""

from __future__ import annotations

import json
import logging
from typing import Any

from server.core import request_work
from server.core.error_summary import error_summary
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_scope
from server.memory.app.instruction_hide import count_stated, drop_stated
from server.memory.app.read_receipts import note_row
from server.memory.app.search import pg_validation
from server.memory.app.search.context import StaleVersions
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.domain.decision_filters import keeps_high
from server.memory.domain.provenance import fenced_class
from server.memory.domain.search_sql import hard_tag_filter
from server.memory.domain.trust import attests
from server.observability import degradations

log = logging.getLogger(__package__)


def _apply_min_body_chars(hits: list[Any], input: Any) -> list[Any]:
    """Drop hits whose body is shorter than `min_body_chars`.
    Off at 0. Keeps order; a shorter list is the honest answer, not a
    readmitted filler."""
    n = int(getattr(input, "min_body_chars", 0) or 0)
    if n <= 0 or not hits:
        return hits
    return [h for h in hits if len((getattr(h, "content_excerpt", "") or "").strip()) >= n]


def _reader_user_id(input: Any) -> str:
    """The user axis for the tier and body readers, the way the similarity
    legs read it: a request that names no user — `user_id`
    absent or "-" under read_scope=namespace — reads every user's rows ("*",
    the repository wildcard), so a row written under a caller-chosen user_id
    is not invisible to anchor_first, recent_first and bodies=unit. A named
    user (or a read_scope that pinned one) stays that user. The user is read off the
    input itself: an input that holds no such field fails here instead of reading every
    user."""
    uid = str(input.user_id or "").strip()
    return uid if uid and uid != "-" else "*"


def _tier_sessions(input: Any) -> tuple[str, list[str]]:
    """The session axis of the tier's identity and the session set its rows are kept to.
    A read bounded to a session reads that session, inside the set when it names one too;
    a read bounded to a set alone reads every session of the set ("*", the repository
    wildcard, under the set); a read bounded to neither reads the rows written for no
    session ("-"). Both are read off the input itself: an input that holds neither field
    fails here instead of reading every session."""
    session_ids = [str(s) for s in input.session_ids]
    session_id = str(input.session_id or "")
    return session_id or ("*" if session_ids else "-"), session_ids


def _names_the_wildcard(input: Any) -> bool:
    """Whether the read names `*` as its user or its session. To the legs it is a name
    (`user_session_bounds`), the name of a user or session that wrote no row; the
    repository the tier reads through takes it as every user or every session. Such a
    read takes no tier row, so the tier serves nothing the legs could not."""
    return "*" in (input.user_id, input.session_id)


def _tier_window(tier_rows: list[Any], hits: list[Any], input: Any) -> list[Any]:
    """Compose a tier (anchor_first / recent_first rows) with the similarity hits: the tier
    sits inside `top_k` and displaces the tail."""
    top_k = int(getattr(input, "top_k", 0) or 0)
    merged = tier_rows + hits
    return merged[:top_k] if top_k else merged


# tier -> the order its rows are read in: the anchor is what a task set out to do (its oldest
# rows), the recent tier what it just did (its newest).
_TIER_ORDER = {"anchor_first": "created_at_asc", "recent_first": "created_at_desc"}


async def _prepend_tier(
    hits: list[Any],
    input: Any,
    tier: str,
    counted: StaleVersions,
    *,
    work: dict[str, Any],
) -> tuple[list[Any], int]:
    """Run-scoped tier: place the request's `anchor_first` oldest / `recent_first` newest
    memories of this identity (and of `run_id` when the request names one) ahead of the
    similarity hits, de-duplicated, within top_k. The identity's session is the one the
    read is bounded to; a read bounded to a session set reads the rows of the set's
    sessions (`_tier_sessions`), and a read that names `*` as its user or session reads
    no tier row (`_names_the_wildcard`). Rows carry score_components[tier] = 1.0 and
    rank_score 0, so a consumer can tell the tier from a match. Returns the hits and how
    many tier rows it read the Postgres authority no longer serves; `counted`, the versions
    already counted as dropped, gains this tier's. A row an instruction file of the
    request's repository already carries is left out, counted in `work`. Under hard tags
    that name a people tag the search withholds its store parts
    (`request_work.withhold_store_parts`)."""
    n = int(getattr(input, tier, 0) or 0)
    if n <= 0 or _names_the_wildcard(input):
        return hits, 0
    # The identity is read before the guarded read: an input that lacks a field of it
    # fails here, where a tier that caught the error would serve the search without one.
    session_id, session_ids = _tier_sessions(input)
    agent, user_id = str(input.agent or "*"), _reader_user_id(input)
    run_id = str(input.run_id or "")
    try:
        from server.memory.api.models_search import _MemorySearchHit
        from server.memory.store import Identity, list_by_namespace

        tag_filter = hard_tag_filter(input)
        if not keeps_high(tag_filter):
            # A read that names a person reports no store figures.
            request_work.withhold_store_parts()
        ident = Identity(
            org=input.org,
            namespace=input.namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
        )
        rows = await list_by_namespace(
            ident,
            session_ids=session_ids,
            order_by=_TIER_ORDER[tier],
            limit=n * 4 if run_id else n,
            # The request's hard filter, matched exactly as every memory.search leg does.
            tag_filter=tag_filter,
            scope=request_scope(),
            # A 'high' row is never in a search leg; it is readable by key only.
            exclude_high_sensitivity=True,
        )
    except Exception as e:  # noqa: BLE001 — a tier never fails a search
        degradations.partial("memory.search", f"{tier}_dropped", e)
        log.debug("%s tier read failed: %s", tier, e)
        return hits, 0
    if run_id:
        rows = [r for r in rows if str(getattr(r, "run_id", "") or "") == run_id]
    rows = rows[:n]
    have = {str(getattr(h, "memory_key", "")) for h in hits}
    tier_rows: list[Any] = []
    for r in rows:
        key = str(getattr(r, "memory_key", ""))
        if not key or key in have:
            continue
        val = getattr(r, "value", "")
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str)
        try:
            hit = _MemorySearchHit(
                memory_key=key,
                memory_type=str(getattr(r, "memory_type", "semantic") or "semantic"),
                content_excerpt=text[:1200],
                distance=1.0,
                similarity=0.0,
                rank_score=0.0,
                created_at=str(getattr(r, "created_at", "") or ""),
                # the class the fence reads the row's text by, and whether an attestation
                # binds it, which memory.ask's probation reads
                source_class=fenced_class(str(getattr(r, "source_class", "") or "")),
                verified=attests(
                    getattr(r, "verified_by", ""),
                    getattr(r, "verified_sha256", ""),
                    getattr(r, "content_sha256", ""),
                ),
                score_components={tier: 1.0},
            )
        except Exception as exc:  # noqa: BLE001 — a row the hit model refuses is left out
            degradations.partial("memory.search", "tier_row_dropped", exc)
            continue
        who = [getattr(r, c, None) for c in ("agent", "user_id", "session_id")]
        if None not in who:
            hit._row_identity = (str(who[0]), str(who[1]), str(who[2]))
        hit._row_namespace = str(getattr(r, "namespace", "") or "")
        hit._row_version = int(getattr(r, "version", 0) or 0)
        # The body served: guidance takes the head's review only for this one.
        hit._row_content_sha256 = hash_text(getattr(r, "content_sha256", ""))
        note_row(r)  # the row this tier read, for a receipt
        # `_apply_bodies` reads them: a constraint keeps its excerpt.
        tier_rows.append(stamp_row_tags(hit, getattr(r, "tags", None)))
    try:
        tier_rows, stale = await _served(tier_rows, input, counted)
    except Exception as e:  # noqa: BLE001 — a tier never fails a search
        # Its rows are left out, none of them checked; the response says so.
        log.warning("%s tier check failed: %s", tier, error_summary(e))
        degradations.partial("memory.search", f"{tier}_unchecked", error_summary(e))
        return hits, 0
    # what the pool's trims left out (`drop_stated`) stays out of the tiers too
    stated = await drop_stated(
        input.org, input.namespace, tier_rows, op="memory.search", surface="search"
    )
    count_stated(work, stated)
    # the tiers join after the pool's code annotation: theirs is read here
    from server.memory.app.code_link_reads import annotate_hits

    await annotate_hits(input, tier_rows)
    return _tier_window(tier_rows, hits, input), stale


async def _served(
    tier_rows: list[Any], input: Any, counted: StaleVersions
) -> tuple[list[Any], int]:
    """The tier rows the authority still serves, and how many it no longer does. Checked
    after the page, so a version the page already counted is not counted again
    (`counted` gains this tier's)."""
    flags = await pg_validation.stale_flags(input.org, input.namespace, tier_rows)
    kept: list[Any] = []
    stale = 0
    for hit, refused in zip(tier_rows, flags, strict=True):
        if not refused:
            kept.append(hit)
            continue
        if refused == pg_validation.Verdict.HIDDEN:
            continue  # answers as a row of a key with no head: not counted
        if hit._row_identity is None:  # refused unread: counted, never keyed
            stale += 1
            continue
        doc, version = pg_validation.doc_key(hit, input.namespace), pg_validation.doc_version(hit)
        if counted.get(doc) != version:
            stale += 1
        counted[doc] = version
    return kept, stale


async def _prepend_anchor(
    hits: list[Any], input: Any, counted: StaleVersions, *, work: dict[str, Any]
) -> tuple[list[Any], int]:
    return await _prepend_tier(hits, input, "anchor_first", counted, work=work)


async def _prepend_recent(
    hits: list[Any], input: Any, counted: StaleVersions, *, work: dict[str, Any]
) -> tuple[list[Any], int]:
    return await _prepend_tier(hits, input, "recent_first", counted, work=work)
