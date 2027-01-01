"""Curated context-block assembler.

A token-budgeted curated block that removes distractor cost WITHOUT starving
breadth. Pure CPU (no LLM, no embedding, no CH), linear in the pool.

  1. DENSE planes always survive. Observations, derived/computed pinned rows,
     session summaries, and extracted facts are the distilled signal and are
     cheap; they are admitted FIRST and unconditionally (no budget pressure). A
     dense session summary is what lets the block shrink without starving — it
     carries several sessions' answer content in a fraction of the tokens of
     the raw chunks it replaces.
  2. VERBATIM CHUNKS face the budget. Raw passages are the bulk of the token
     cost and the distractor dilution; they are packed in relevance order to a
     token budget.
  3. MMR / near-duplicate dedup. A chunk whose token-set is ~contained in an
     already-admitted item (neighbor-expansion produces overlapping passages)
     is dropped — UNLESS it carries a unique signal (see #4).
  4. SOLE-CARRIER GUARD (the recall-safe floor). A chunk is NEVER dropped — by
     dedup OR by budget — if it carries a NUMBER, DATE, $ amount, or MULTI-WORD
     PROPER NAME not already present in an admitted item. The answer may hinge
     on that exact token and the read path cannot see the gold answer, so a sole
     carrier survives past budget. This is why the block does not chase an
     arbitrary low budget: accuracy > token target.

Hard constraints:
  1. NO score-knee cutoff — the tier-1 tail is bounded by top_k; the budget only
     trims redundant/signal-free chunks past it, never a relevance knee.
  2. NO chronological reorder of the reader context — relevance order; the
     event date is a per-line LABEL, and it chooses which row holds the last
     seat of a capped key (`cap_rows_per_key`), never where that seat is.
  3. NEVER de-atomize stored facts — fact-vs-fact dedup on the numeric-stripped
     signal is forbidden; dense planes are admitted whole, and a chunk is only
     dropped when it is BOTH a near-duplicate AND signal-free.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Final

from server.memory.domain import code_change
from server.memory.domain.fact_quality import can_suppress, fact_words
from server.memory.domain.memory_kinds import served_by_its_head
from server.memory.domain.memory_stage import may_be_undecided
from server.memory.domain.search_types import hit_row, hit_row_key, is_replaced
from server.memory.domain.transcript_rows import is_hint_key

# Token budget for the verbatim-chunk tail. A module constant, NOT a wire knob —
# context.pack threads its per-section budget down via max_block_tokens. The
# value mirrors the read-side reference footprint we curate toward. It is a
# TARGET, not a hard cap: the sole-carrier guard (recall-safe floor) keeps a
# signal-bearing chunk past this budget rather than drop the answer.
DEFAULT_BLOCK_TOKEN_BUDGET = 4408

# Near-duplicate threshold. A chunk whose token-set is >= (1 - this) contained
# in an already-admitted item is a redundant passage (neighbor-expansion
# overlap) — drop it UNLESS it is a sole carrier of a unique signal. 0.35 means
# "65%+ of this chunk's tokens are already present" => near-duplicate.
_MMR_CONTAINED_THRESHOLD = 0.35

# Dense planes — distilled, cheap, answer-bearing. Admitted FIRST and
# unconditionally (no budget pressure). "fact" rows from memory_embeddings join
# this set; chunks are the only plane the budget trims. "timeline" rows (the
# dedicated dated-timeline section) are dense too: distilled dated
# events presented as their own labeled chronological block, never deduped /
# budget-trimmed, never de-atomized (two short dated events that share prose are
# BOTH kept).
_DENSE_SOURCES = frozenset(
    {
        "fact",
        "summary",
        "entity_summary",
        "observation",
        "derived",
        "computed",
        "timeline",
    }
)

# Exact computed/resolved answers — pinned above the pool, never deduped, never
# dropped. derived/computed are injected elsewhere as pool_max+1 evidence rows;
# observation is the current-state knowledge-update lever, additive here.
_TIER0_SOURCES = frozenset({"derived", "computed", "observation"})
_SUMMARY_SOURCES = ("summary", "entity_summary")
# not a setting: the live facts one page seats because a replaced one matched
PROMOTED_MAX: Final = 3

# Sole-carrier signal extraction. NARROW by design: a too-broad signal (every
# capitalized word) would protect every chunk and the budget would never bite;
# a too-narrow one would drop a chunk carrying the answer. The tuned set is
# NUMBERS / DATES / $ amounts and MULTI-WORD proper names — the tokens an
# answer actually hinges on (counts, prices, intervals, named
# entities). Single capitalized words are deliberately excluded (too common to
# be load-bearing, and the dense fact plane already carries named single
# entities).
# A digit run that is NOT glued to letters — so "$1,247.50", "2024-04-15", "43"
# register, but a digit embedded in an alphanumeric token ("w0x", a SKU like
# "AB12C") does NOT (those carry no numeric answer signal). The negative
# look-around enforces the standalone-number boundary.
_NUM_DATE_RE = re.compile(r"(?<![A-Za-z0-9])\$?\d[\d,./:%-]*(?![A-Za-z0-9])")
_MULTI_PROPER_RE = re.compile(r'"[^"]+"|\b[A-Z][a-zA-Z0-9.&-]+(?:\s+[A-Z][a-zA-Z0-9.&-]+)+\b')
_NORM_RE = re.compile(r"[^a-z0-9]+")
# Generic "carriers" that are not load-bearing (the user/assistant framing).
_SIGNAL_STOP = frozenset({"the user", "user", "i"})


def _tokens_estimate(text: str) -> int:
    """~4 chars/token. Matches context_layout._tokens_estimate / passage_trim."""
    return max(1, len(text) // 4) if text else 0


def _norm(text: str) -> str:
    return _NORM_RE.sub(" ", (text or "").lower()).strip()


def _token_set(text: str) -> frozenset[str]:
    return frozenset(_norm(text).split())


def _signal_tokens(excerpt: str) -> frozenset[str]:
    """Numbers / dates / $ amounts / multi-word proper names in an excerpt.

    The sole-carrier payload an answer may hinge on. Returned normalized so the
    membership test against already-admitted signals is punctuation-stable.
    """
    sig: set[str] = set()
    for m in _NUM_DATE_RE.findall(excerpt or ""):
        n = _norm(m)
        if n and any(c.isdigit() for c in n):
            sig.add(n)
    for m in _MULTI_PROPER_RE.findall(excerpt or ""):
        n = _norm(m)
        if n and len(n) > 4 and n not in _SIGNAL_STOP:
            sig.add(n)
    sig.discard("")
    return frozenset(sig)


def _source_of(hit: Any) -> str:
    return getattr(hit, "source", "fact") or "fact"


def is_tier0(hit: Any) -> bool:
    """An exact computed or resolved answer (`_TIER0_SOURCES`): served on top of the
    `top_k` rows a search ranks, never counted among them."""
    return _source_of(hit) in _TIER0_SOURCES


def _rank_of(hit: Any) -> float:
    return float(getattr(hit, "rank_score", 0.0) or 0.0)


def is_named_match(hit: Any) -> bool:
    """Only a row the identifier step scored can hold a named answer's place."""
    return bool((getattr(hit, "score_components", None) or {}).get("named_match"))


def _block_rank(hit: Any) -> tuple[bool, float]:
    """A named fact also leads references added after its score was lifted,
    such as facts from digest descent. Tier zero has its own seats."""
    return is_named_match(hit), _rank_of(hit)


def seat_promoted(ranked: list[Any], top_k: int) -> list[Any]:
    """`ranked` with the live facts found through a replaced one (`matched_via_superseded`)
    that a cut at `top_k` would drop moved to the last places before it: at most
    `PROMOTED_MAX` on the page, and half of it unless places are free. They take the places
    of the lowest-ranked rows, never of a named answer, and a score just under the rows
    they follow, so a later sort keeps them there."""
    page, past = ranked[:top_k], ranked[top_k:]
    waiting = [h for h in past if getattr(h, "matched_via_superseded", None)]
    if not waiting:
        return ranked
    held = sum(1 for h in page if getattr(h, "matched_via_superseded", None))
    free = top_k - (len(ranked) - held - len(waiting))
    room = max(0, min(PROMOTED_MAX, max(top_k // 2, free)) - held)
    yields = [
        h
        for h in reversed(page)
        if not getattr(h, "matched_via_superseded", None) and not is_named_match(h)
    ]
    seated = waiting[: min(room, len(yields))]
    out = {id(h) for h in yields[: len(seated)]}
    kept = [h for h in page if id(h) not in out]
    score = min((_rank_of(h) for h in kept), default=_rank_of(page[0]))
    for h in seated:
        score = math.nextafter(score, -math.inf)
        h.rank_score = h.score_components["rank_score"] = score
    moved = {id(h) for h in seated}
    return [
        *kept,
        *seated,
        *(h for h in page if id(h) in out),
        *(h for h in past if id(h) not in moved),
    ]


def _raw_rank_of(hit: Any) -> float:
    """The fact's score before the fusion boosts (entity-ANN, date, key match)
    were added; the fused ``rank_score`` when the arm never recorded one."""
    comps = getattr(hit, "score_components", None) or {}
    raw = comps.get("rank_score_raw") if isinstance(comps, dict) else None
    if raw is None:
        return _rank_of(hit)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return _rank_of(hit)


def _calibrate_digests(summaries: list[Any], facts: list[Any]) -> None:
    """Calibrate digest cosines into the fact band, then apply the digest cap
    here as well: a digest whose text cites a fact in this pool is capped just
    under that fact. The fusion pass capped it once, but the band calibration
    below rewrites every digest's rank_score afterwards (a capped summary can
    come back above its fact), so the cap has to follow the calibration."""
    _normalize_summary_scores(summaries, facts)
    from server.memory.domain.fact_citations import defer_citing_rows

    defer_citing_rows([*facts, *summaries])


def _normalize_summary_scores(summaries: list[Any], pool: list[Any]) -> None:
    """Map each summary's raw cosine into the pool's rank_score band, in place.

    A summary leg returns ``rank_score = cosine`` (~[0, 1]); the fused fact pool
    emits a mode-dependent scale (rrf ~[0, 0.033]; additive ~[0, 2]). Appending a
    raw-cosine summary would either dominate an rrf pool or sink in an additive
    one — neither is "compete fairly by relevance". So linearly map a summary's
    cosine onto [pool_min, pool_max] preserving its RELATIVE strength: a summary
    that is near-top by cosine lands near the top of the pool band, a weak one
    near the floor. This keeps summaries as additive candidates that earn a
    high slot on relevance without swamping or being swamped by the facts.

    The band is the facts' RAW score band, before fusion boosts. A boost is
    additive on one row (an entity-ANN hit, a key match); reading the band off
    the fused score would let one boosted fact at 1.25 stretch the band over
    twenty un-boosted facts at 0.81, and a summary with cosine 0.53 would map
    to 0.94 and jump every one of them (with the key-match arm on, eight
    summaries could displace eight facts in one top ten).

    No-op when there is no fact pool to calibrate against (summaries then keep
    their cosine, which is a sensible standalone order).
    """
    if not summaries or not pool:
        return
    pool_scores = [_raw_rank_of(h) for h in pool]
    lo, hi = min(pool_scores), max(pool_scores)
    if hi <= lo:
        # Degenerate pool band — leave summaries just below the pool so they are
        # candidates but never outrank a real fact on a flat pool.
        for s in summaries:
            s.rank_score = lo
        return
    for s in summaries:
        cos = max(0.0, min(1.0, _rank_of(s)))
        s.rank_score = lo + cos * (hi - lo)


def _bound_lifts(rest: list[Any], on: bool) -> list[Any]:
    """`assemble_context_block(bound_component_lifts=True)`: after the
    summaries take their normalised scores and before the block's sort, chunks lifted by
    the parent boost above every un-lifted row are re-placed at the pool's ceiling + k·ε
    (`query_planner.bound_component_lift`) — here and not at fusion because the
    summaries join the pool only here, and the ceiling must be the whole pool's. Runs
    over the same stable sort the block uses, so ties keep the block's order; returns
    `rest` unchanged in membership. Off by default (every other caller unchanged); the
    search handler passes it for every mode but `rrf`, whose fused value is a rank sum
    the boost was never added to."""
    if on:
        from server.memory.domain.query_planner import bound_component_lift

        bound_component_lift(sorted(rest, key=_rank_of, reverse=True))
    return rest


def apply_speaker_quota(ranked: list[Any], quota: int) -> list[Any]:
    """Re-compose a rank-ordered list so every speaker (hit.speaker) gets up
    to `quota` of its best rows before the rest fills by rank.

    Per-speaker retrieval keeps one voice of a two-speaker dialogue from
    filling the window. Speaker order is the order of first appearance in `ranked`, so the
    best-ranked speaker still leads; rows without a speaker are remainder.
    Stable: within a speaker and within the remainder, rank order is kept.
    With fewer than two speakers there is nothing to balance.
    """
    if quota <= 0 or not ranked:
        return list(ranked)
    by_speaker: dict[str, list[Any]] = {}
    order: list[str] = []
    for h in ranked:
        sp = str(getattr(h, "speaker", "") or "")
        if not sp:
            continue
        if sp not in by_speaker:
            by_speaker[sp] = []
            order.append(sp)
        by_speaker[sp].append(h)
    if len(order) < 2:
        return list(ranked)
    head: list[Any] = []
    taken: set[int] = set()
    for sp in order:
        for h in by_speaker[sp][:quota]:
            head.append(h)
            taken.add(id(h))
    tail = [h for h in ranked if id(h) not in taken]
    return head + tail


PERIOD_KEY_PREFIX = "period_digest_"


def is_period_hit(hit: Any) -> bool:
    """A period digest: one derived row over K consecutive
    sessions, keyed `period_digest_<first>_<last>`."""
    return str(getattr(hit, "memory_key", "") or "").startswith(PERIOD_KEY_PREFIX)


def is_chunk_hit(hit: Any) -> bool:
    """A verbatim chunk row (source ``chunk``, type ``memory_chunk`` or a
    ``chunk:`` key): the transcript window, not an extracted fact."""
    if _source_of(hit) == "chunk":
        return True
    if str(getattr(hit, "memory_type", "") or "") == "memory_chunk":
        return True
    return str(getattr(hit, "memory_key", "") or "").startswith("chunk:")


def surplus_chunks(
    final: list[Any], *, top_k: int, max_share: float, held_chunks: int = 0
) -> list[Any]:
    """Lowest ranked chunks that can give a place to an eligible fact."""
    k = max(1, int(top_k))
    allowed = max(0, int(k * max(0.0, min(1.0, float(max_share)))) - held_chunks)
    chunks = [h for h in final if is_chunk_hit(h)]
    if len(chunks) <= allowed:
        return []
    return sorted(chunks, key=_rank_of)[: len(chunks) - allowed]


def cap_chunk_share(
    final: list[Any],
    pool: list[Any],
    *,
    top_k: int,
    max_share: float,
) -> tuple[list[Any], int]:
    """Fact rows first for a single-fact question. When more
    than ``max_share`` of the block is verbatim chunks, the lowest-ranked
    surplus chunks give their slots to the best-ranked non-chunk rows the
    pool holds outside the block. On single-hop conversation-QA windows (k=10), chunks
    outnumbered facts, and about a third of the misses with the gold in a
    stored fact row would have shown it in a facts-first top ten. Tier-0 rows and
    period digests are never displaced or admitted here, nor is a replaced row the block
    left to the row that holds its text (`without_held_values`). Returns
    (block, rows_replaced); the block keeps its rank order."""
    surplus = surplus_chunks(final, top_k=top_k, max_share=max_share)
    if not surplus:
        return final, 0
    in_block = {id(h) for h in final}
    candidates = [
        h
        for h in without_held_values(pool)
        if id(h) not in in_block and not is_chunk_hit(h) and not is_period_hit(h)
    ]
    if not candidates:
        return final, 0
    candidates.sort(key=lambda h: (-_rank_of(h), float(getattr(h, "distance", 1.0) or 1.0)))
    replace = min(len(surplus), len(candidates))
    if replace <= 0:
        return final, 0
    drop = {id(h) for h in surplus[:replace]}
    out = [h for h in final if id(h) not in drop] + candidates[:replace]
    out.sort(key=lambda h: -_rank_of(h))
    return out, replace


def keeps_served_place(hit: Any) -> bool:
    """Keep a named answer in place after the search has settled whether
    the fact is current and applies to the caller."""
    return (
        is_tier0(hit)
        or bool(getattr(hit, "governed", False))
        or is_named_match(hit)
        or code_change.holds_place(hit)
    )


def session_of_hit(hit: Any) -> str:
    """The source session a hit came from: the row's
    `session_id` when the leg projected it (facts), else the
    session encoded in a chunk or summary key — `chunk:<session_id>:<idx>`,
    `summary:<session_id>` — else ''."""
    sid = str(getattr(hit, "session_id", "") or "")
    if sid:
        return sid
    key = str(getattr(hit, "memory_key", "") or "")
    if key.startswith("chunk:"):
        rest = key[len("chunk:") :]
        return rest.rsplit(":", 1)[0] if ":" in rest else ""
    if key.startswith("summary:"):
        return key[len("summary:") :]
    return ""


def hit_date_key(hit: Any) -> str:
    """A sortable date for one hit: `valid_at`, else the event anchor, else
    `created_at`, normalised to `YYYY-MM-DD HH:MM:SS`; '' when undated (an
    epoch date counts as undated)."""
    for attr in ("valid_at", "temporal_anchor", "created_at"):
        raw = str(getattr(hit, attr, "") or "").strip().replace("T", " ")
        if raw and not raw.startswith("1970-01-01"):
            return raw[:19]
    return ""


# On a key's newest row that holds a better-ranked row's seat: the mark, and how far the
# seat's score is above the row's own.
NEWEST_OF_KEY = "newest_of_key"
NEWEST_OF_KEY_LIFT = "newest_of_key_lift"


def _seated(row: Any, score: float) -> Any:
    """`row` scored as the seat it takes, so a later sort by score leaves it there; its
    components say why it holds the seat and how to read its own score back."""
    comps = getattr(row, "score_components", None) or {}
    row.score_components = {
        **comps,
        NEWEST_OF_KEY: 1.0,
        NEWEST_OF_KEY_LIFT: score - _rank_of(row),
        "rank_score": score,
    }
    row.rank_score = score
    return row


def _holds_newest_seat(hit: Any) -> bool:
    """Whether `hit` holds a seat as its key's newest row (the mark `_seated` writes). The
    row that gave up the seat has left the block, so a step that drops rows keeps this one:
    dropped too, the key would show neither."""
    return NEWEST_OF_KEY in (getattr(hit, "score_components", None) or {})


def without_held_values(ranked: list[Any]) -> list[Any]:
    """`ranked` without the replaced rows whose text their key still holds: the value is
    served from the row that holds it, not as history. A chunk names no status, so it does
    not say what holds."""
    if not any(is_replaced(h) for h in ranked):
        return ranked
    held = {
        (hit_row(h), h.content_excerpt)
        for h in ranked
        if not is_replaced(h) and not is_chunk_hit(h)
    }
    return [h for h in ranked if not is_replaced(h) or (hit_row(h), h.content_excerpt) not in held]


def _key_group(hit: Any, settled_only: bool, namespace: str = "") -> tuple[str, str, bool, bool]:
    return (
        hit_row_key(hit, namespace).namespace,
        str(getattr(hit, "memory_key", "") or ""),
        is_replaced(hit),
        settled_only and may_be_undecided(hit),
    )


def _newest_rows(
    rows: list[Any], settled_only: bool, namespace: str = ""
) -> dict[tuple[str, str, bool, bool], Any]:
    newest: dict[tuple[str, str, bool, bool], tuple[str, Any]] = {}
    for hit in rows:
        date = hit_date_key(hit)
        key = _key_group(hit, settled_only, namespace)
        if date and (key not in newest or date > newest[key][0]):
            newest[key] = (date, hit)
    return {key: hit for key, (_, hit) in newest.items()}


def cap_rows_per_key(ranked: list[Any], cap: int, *, settled_only: bool = False) -> list[Any]:
    """`ranked` with at most `cap` rows of one (namespace, memory_key), the key's
    best-ranked, each in its place; a cap of 0 caps nothing. A key holds a row per writer
    and session, and the rows of a value that changed are served side by side, so above a
    cap of 1 the newest of the key's rows in `ranked` is always kept: when rank alone
    leaves it out, it takes the seat of the key's lowest-ranked kept row, with that seat's
    score (`_seated`). No other row moves; the list is never sorted by date. The seat is a
    place in `ranked`: a window that ends before it does not serve the row, and no later
    step of `assemble_context_block` drops the row from it (`_holds_newest_seat`). A cap of
    1 keeps the top-ranked row, for a caller that reads one row a key.

    Newest is the latest `hit_date_key`, the better-ranked row among equal dates; a key
    whose rows carry no date is capped by rank alone. A row the anchor pool added carries
    no `created_at`, so one with neither `valid_at` nor an event date counts as undated.
    The date has no bound at the read's instant, because the search has none: a
    present-time read serves a row whose `valid_at` is still ahead (its legs end validity
    at `valid_to` and do not start it at `valid_at`), and a valid-time `as_of` read drops
    every row dated after its instant before this step, so the newest row here is the one
    valid then.

    A key's replaced rows are capped apart from those that hold, and take no seat of
    theirs. So are its rows that may be undecided under `settled_only`, where the caller
    drops the undecided rows later."""
    if cap <= 0:
        return ranked
    seats: dict[tuple[str, str, bool, bool], list[int]] = {}
    out: list[Any] = []
    for h in ranked:
        ident = _key_group(h, settled_only)
        held = seats.setdefault(ident, [])
        if len(held) < cap:
            held.append(len(out))
            out.append(h)
    if cap > 1:
        for ident, h in _newest_rows(ranked, settled_only).items():
            held = seats[ident]
            if not any(out[i] is h for i in held):
                out[held[-1]] = _seated(h, _rank_of(out[held[-1]]))
    return out


def repeats_of_named(hits: list[Any], confirmed: set[int], *, quality_filter: bool) -> set[int]:
    """Only a named fact that survived the head read and still leads can
    suppress another answer. Apply the block's exact check and the optional
    fact filter now that both answers have had a chance to take its place."""
    repeated: set[int] = set()
    seen: set[str] = set()
    claims: list[frozenset[str]] = []
    for h in hits:
        if is_replaced(h) or getattr(h, "governed", False):
            continue
        current = id(h) in confirmed
        if not current and not seen:
            continue
        exact = _norm(h.content_excerpt)
        if not exact:
            continue
        if exact in seen and not _holds_newest_seat(h):
            repeated.add(id(h))
            continue
        if current:
            seen.add(exact)
        if not quality_filter or is_hint_key(h.memory_key):
            continue
        words = fact_words(h)
        if not words:
            continue
        if h.source == "fact":
            if any(words <= prev or prev <= words for prev in claims):
                repeated.add(id(h))
            elif current:
                claims.append(words)
        elif any(len(prev) >= 2 and prev <= words for prev in claims):
            repeated.add(id(h))
    return repeated


def next_rows(
    ranked: list[Any],
    block: list[Any],
    count: int,
    namespace: str,
    *,
    per_key_cap: int = 0,
    summary_cap: int = 0,
    session_cap: int = 0,
    speaker_quota: int = 0,
    settled_only: bool = False,
) -> list[Any]:
    """The first `count` rows of `ranked` that repeat neither the memory (`hit_row`, in a read
    of `namespace`) nor the text of a row of `block` or of one taken before it. A replaced
    row of `block` keeps no row out."""

    def names(hit: Any) -> set[tuple[str, ...]]:
        row = hit_row_key(hit, namespace)
        if is_named_match(hit):
            # A different writer or session can answer under the same key.
            # The head read can reject a replacement as well as the original.
            return {row}
        # An ID-only result has no excerpt to compare.
        keys = {row, hit_row(hit, namespace)}
        if text := _norm(hit.content_excerpt):
            keys.add((text,))
        return keys

    # A duplicate cannot take a place from its session. A row with no
    # place under any one limit cannot suppress a later copy either.
    seen = {name for hit in block if not is_replaced(hit) for name in names(hit)}
    fixed = {id(hit) for hit in block}
    candidates = [hit for hit in ranked if id(hit) not in fixed and seen.isdisjoint(names(hit))]
    all_rows = [*block, *candidates]
    newest = _newest_rows(all_rows, settled_only, namespace) if per_key_cap > 1 else {}
    if speaker_quota:
        candidates = [h for h in apply_speaker_quota(all_rows, speaker_quota) if id(h) not in fixed]
    keys: Counter[tuple[str, str, bool, bool]] = Counter()
    sessions: Counter[tuple[str, str]] = Counter()
    summaries = 0
    out: list[Any] = []
    for i, hit in enumerate([*block, *candidates]):
        held = i < len(block)
        if not held and len(out) >= count:
            break
        key = _key_group(hit, settled_only, namespace)
        if not held:
            if per_key_cap > 0 and keys[key] >= per_key_cap:
                continue
            if not seen.isdisjoint(names(hit)):
                continue
            # Only a new place can go to the newest row. An answer that
            # already passed its head read cannot lose its place.
            if keys[key] + 1 == per_key_cap and (last := newest.get(key)) is not None:
                if last is not hit and id(last) not in fixed and seen.isdisjoint(names(last)):
                    hit = _seated(last, _rank_of(hit))
        # A recent or pinned result may carry its session only in the row identity.
        row = hit_row_key(hit, namespace)
        sid = session_of_hit(hit) or row.session_id
        session = (row.namespace, "" if sid == "-" else sid)
        summary = _source_of(hit) in _SUMMARY_SOURCES
        if not held:
            if not _holds_newest_seat(hit):
                if summary and summary_cap > 0 and summaries >= summary_cap:
                    continue
                if session[1] and session_cap > 0 and sessions[session] >= session_cap:
                    continue
            seen.update(names(hit))
            out.append(hit)
        keys[key] += 1
        summaries += int(summary)
        if session[1]:
            sessions[session] += 1
    return out


def cap_summaries(ranked: list[Any], cap: int) -> list[Any]:
    """Count summaries already served when choosing a replacement as well."""
    if cap <= 0:
        return ranked
    count = 0
    out = []
    for hit in ranked:
        if _source_of(hit) in _SUMMARY_SOURCES:
            if count >= cap and not _holds_newest_seat(hit):
                continue
            count += 1
        out.append(hit)
    return out


def cap_rows_per_session(ranked: list[Any], cap: int) -> list[Any]:
    """`ranked` with at most `cap` rows of one (namespace, session): evidence completion, not
    early hit. A row of no session is neither counted nor capped, and one seated as its key's
    newest is kept and counted. A cap of 0 caps nothing."""
    if cap <= 0:
        return ranked
    served: dict[tuple[str, str], int] = {}
    out: list[Any] = []
    for h in ranked:
        if sid := session_of_hit(h):
            ident = (str(getattr(h, "namespace", "") or ""), sid)
            n = served.get(ident, 0)
            if n >= cap and not _holds_newest_seat(h):
                continue
            served[ident] = n + 1
        out.append(h)
    return out


def assemble_context_block(
    pool: list[Any],
    *,
    top_k: int,
    max_block_tokens: int = DEFAULT_BLOCK_TOKEN_BUDGET,
    per_key_cap: int = 0,
    per_speaker_quota: int = 0,
    per_session_cap: int = 0,
    summary_cap: int = 0,
    bound_component_lifts: bool = False,
    summary_chars: int = 0,
    settled_only: bool = False,
) -> list[Any]:
    """Curate the pool into a GENTLE, relevance-ordered, token-budgeted block.

    `pool` is the fully-fused, rank-ordered hit list (post global fusion,
    chronological override, rerank, chunk dedup) WITH the summary + observation
    hits already appended by the caller. `max_block_tokens` governs the
    VERBATIM-CHUNK tail only; dense planes are admitted unconditionally. The
    assembler is embedding-free.

    Behaviour:
      1. Tier-0 rows (derived/computed/observation) are PINNED first, in their
         incoming order, never deduped, never dropped.
      2. Session summaries are normalised into the pool's score band so they
         compete by relevance, then folded into the ranked rest.
      3. The tier-1 rest sorts by rank_score desc (STABLE — facts keep baseline
         order) and is bounded by ``top_k`` (the breadth bound; constraint #1).
      4. DENSE planes (fact/summary/observation) within that slice are admitted
         unconditionally — distilled, cheap, answer-bearing.
      5. VERBATIM CHUNKS are packed in relevance order to the effective budget.
         A chunk is dropped only when it is a near-duplicate of an admitted item
         (token-set ~contained) with no unique signal, OR it is past budget and
         carries no unique number/date/proper-name (the sole-carrier guard /
         recall-safe floor — a sole carrier survives past budget). A replaced row is
         charged to the budget alone: nothing is a near-duplicate of it.
      6. Exact-duplicate excerpts collapse (keep the higher-ranked); a row seated as
         its key's newest (step 7) stays beside the row it repeats. A replaced row
         collapses only with replaced rows, but where its key still holds its text it
         leaves before any cap. A session's hint note (`hint:<session>`, several
         claims), whatever its source, is otherwise admitted like a dense row and
         charges neither its words nor its tokens to the dedup and budget of step 5.
      7. With ``per_key_cap`` > 0, at most that many tier-1 rows share one
         (namespace, memory_key), its replaced rows counted apart; the rest of the
         key's rows yield their slot to the next key in rank order. Above a cap of 1
         the key's newest row is one of those kept, in the seat and with the score of
         the lowest-ranked one when rank alone leaves it out (`cap_rows_per_key`). The
         row that gave up the seat has left the block, so the dedup and budget of step
         5, the collapse of step 6 and the caps of steps 8 and 9 keep a row seated this
         way (`_holds_newest_seat`); the top_k slice alone bounds it. Tier-0 rows and
         the timeline section are not counted.
      8. With ``per_session_cap`` > 0, at most that many tier-1 rows share one
         (namespace, session_id); the rest of the session's rows yield their
         slot to the next session in rank order. The session
         is the row's session_id, else the one a chunk or summary key encodes
         (`session_of_hit`); rows with neither are never counted or capped. A row
         seated as its key's newest is served from a session at its cap and counts
         toward it. The cap applies after the per-key cap and before the top_k slice,
         so the block is filled from the ranked pool, never left short.
      9. With ``summary_cap`` > 0, at most that many digest rows (source
         summary / entity_summary) stay in the tier-1 slice, in rank order; the rest
         step aside for the next fact, and a digest seated as its key's newest stays
         and counts. A digest that dates an event at its session date
         otherwise outranks the anchored fact that dates it right (conversation-QA windows carry
         3–4 digests of 15). Tier-0 rows are not counted.

     10. A live fact found through a replaced one keeps one of the last places of the
         top_k slice when its rank leaves it out (`seat_promoted`).

    With ``settled_only`` the caller drops the undecided rows later, so a row that may be
    undecided takes no other row's place in steps 5 to 7: it charges nothing to the dedup
    and budget, collapses no repeat and is capped apart from the decided rows of its key.
    """
    if not pool:
        return []

    tier0 = [h for h in pool if is_tier0(h)]
    rest = [h for h in pool if not is_tier0(h)]

    # Session summaries (source="summary") and pre-built entity summaries
    # (source="entity_summary") are additive dense candidates: calibrate their
    # cosine into the fact pool's band so they slot in by relevance. The sort
    # below is stable, so facts keep their baseline order among themselves and
    # summaries interleave purely by their normalised relevance — they can never
    # displace a fact.
    summaries = [h for h in rest if _source_of(h) in _SUMMARY_SOURCES]
    facts = [h for h in rest if _source_of(h) not in _SUMMARY_SOURCES]
    if summaries:
        _calibrate_digests(summaries, facts)
    ranked = sorted(_bound_lifts(rest, bound_component_lifts), key=_block_rank, reverse=True)
    ranked = without_held_values(ranked)

    # Per-key cap: the (k+1)-th row of a key steps aside for the next key, and the key's
    # newest row is one of those kept.
    ranked = cap_rows_per_key(ranked, int(per_key_cap), settled_only=settled_only)

    # Per-speaker quota: each speaker's best rows first, up to the quota, in
    # order of the speakers' first appearance; then the remainder by rank.
    # Unattributed rows are remainder. A pure re-composition of the pool.
    if int(per_speaker_quota) > 0:
        ranked = apply_speaker_quota(ranked, int(per_speaker_quota))
    # Digest cap: the (n+1)-th summary row steps aside for the next fact.
    ranked = cap_summaries(ranked, int(summary_cap))

    ranked = cap_rows_per_session(ranked, int(per_session_cap))
    # Breadth bound (constraint #1): the tier-1 tail is the baseline top_k slice.
    # The curated budget only trims redundant / signal-free chunks WITHIN it; it
    # never imposes a relevance knee.
    if int(top_k) > 0:
        ranked = seat_promoted(ranked, int(top_k))[: int(top_k)]

    budget = int(max_block_tokens) if int(max_block_tokens) > 0 else DEFAULT_BLOCK_TOKEN_BUDGET

    kept: list[Any] = []
    used = 0
    seen_exact: set[tuple[bool, str]] = set()
    admitted_tokensets: list[frozenset[str]] = []
    admitted_signals: set[str] = set()

    for h in ranked:
        excerpt = getattr(h, "content_excerpt", "") or ""
        # Replaced rows collapse apart: `_norm` keeps ASCII letters and digits alone, so two
        # values of one key can read alike.
        replaced = is_replaced(h)
        text = _norm(excerpt)
        exact = (replaced, text)
        # A key's newest row in its seat is admitted whatever the checks below say; its
        # text, tokens and cost still count for the rows after it.
        seated = _holds_newest_seat(h)
        # A row the caller may drop later counts for no row after it.
        counts = can_suppress(h, settled_only=settled_only)
        # An exact-duplicate excerpt collapses (constraint #3 carve-out).
        if text and exact in seen_exact and not seated:
            continue
        # A hint note is admitted without charging its words or tokens to the rows after
        # it; an exact repeat still collapses.
        if is_hint_key(getattr(h, "memory_key", "")):
            kept.append(h)
            if counts:
                seen_exact.add(exact)
            continue

        # A summary served by its head (`summary_chars`, 0 = off) is judged and charged by
        # what is served: a chunk that repeats only its unserved tail is not redundant. The
        # exact collapse above reads the stored text, so two summaries with one head stay.
        if summary_chars > 0 and served_by_its_head(h):
            excerpt = excerpt[:summary_chars]
        tokset = _token_set(excerpt)
        sig = _signal_tokens(excerpt)
        unique_sig = sig - admitted_signals
        cost = _tokens_estimate(excerpt)
        is_dense = _source_of(h) in _DENSE_SOURCES

        # Dense planes (fact/summary/observation) are admitted unconditionally —
        # distilled, cheap, answer-bearing, and the mechanism that lets the block
        # shrink without starving (a summary replaces several raw chunks). They
        # face NEITHER the near-duplicate dedup NOR the budget: only the exact-
        # duplicate collapse above can drop a dense row. This is constraint #3 —
        # facts are never de-atomized; two distinct short facts that happen to
        # share most tokens ("fact about ev_a" / "fact about ev_b") are BOTH
        # kept.
        if not is_dense and not seated:
            # Near-duplicate (token-set ~contained in an admitted item) with NO
            # unique signal is a pure distractor chunk — drop it. A sole carrier
            # of a unique number/date/proper-name is kept even when redundant in
            # prose (the recall-safe override).
            if not unique_sig and tokset:
                is_near_dup = any(
                    len(tokset - at) / max(1, len(tokset)) <= _MMR_CONTAINED_THRESHOLD
                    for at in admitted_tokensets
                )
                if is_near_dup:
                    continue
            # Verbatim chunk past budget with no sole-carrier signal: drop.
            # Recall-safe floor: a chunk carrying a unique signal survives.
            if used + cost > budget and not unique_sig:
                continue

        kept.append(h)
        if not counts:
            continue
        used += cost
        if text:
            seen_exact.add(exact)
        # The value that holds reads much like the one it replaced, and a passage can say
        # why it changed: neither repeats a replaced row.
        if not replaced:
            admitted_tokensets.append(tokset)
            admitted_signals |= sig

    # Tier-0 rows are exact answers — keep them all on top of the curated tail.
    return list(tier0) + kept
