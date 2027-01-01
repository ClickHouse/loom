"""Per-request knobs of memory.search: the request's field when set, else the
deployment default."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.domain.context_block import (
    is_chunk_hit,
    is_period_hit,
    next_rows,
    surplus_chunks,
    without_held_values,
)


def fill_places(
    input: MemorySearchInput,
    kept: list[_MemorySearchHit],
    ranked: list[_MemorySearchHit],
    count: int,
    *,
    session_cap: int,
    per_key_cap: int,
) -> list[_MemorySearchHit]:
    """Fill a rejected name's places within the limits of the original request."""

    def choose(
        pool: list[_MemorySearchHit], block: list[_MemorySearchHit], places: int
    ) -> list[_MemorySearchHit]:
        return next_rows(
            pool,
            block,
            places,
            input.namespace,
            per_key_cap=per_key_cap,
            settled_only=input._serve_line is not None,
            session_cap=session_cap,
            summary_cap=int(getattr(input, "summary_cap", None) or 0),
            speaker_quota=int(getattr(input, "per_speaker_quota", None) or 0),
        )

    rows = choose(ranked, kept, count)
    share = float(getattr(input, "chunk_cap_share", None) or 0)
    if not share:
        return rows
    surplus = surplus_chunks(
        rows, top_k=input.top_k, max_share=share, held_chunks=sum(is_chunk_hit(h) for h in kept)
    )
    if not surplus:
        return rows
    # A surplus chunk cannot use the session or text slot of the fact
    # that would replace it. Recount only the rows that stay.
    excess = {id(h) for h in surplus}
    staying = [h for h in rows if id(h) not in excess]
    pool = [h for h in without_held_values(ranked) if not is_chunk_hit(h) and not is_period_hit(h)]
    facts = choose(pool, [*kept, *staying], len(surplus))
    if not facts:
        return rows
    staying.extend(facts)
    if len(staying) < count:
        # The cap is soft when no further fact fits.
        staying.extend(choose(ranked, [*kept, *staying], count - len(staying)))
    return sorted(staying, key=lambda h: -h.rank_score)


def tag_demoted(input: MemorySearchInput, hit: _MemorySearchHit) -> bool:
    """Current tags when available, otherwise the ones used for ranking."""
    demote = getattr(input, "demote_tags", None)
    if not demote:
        return False
    tags = hit._scope_tags if hit._scope_tags is not None else hit._row_tags
    return not set(demote).isdisjoint(tags or ())


def can_promote(
    input: MemorySearchInput,
    hit: _MemorySearchHit,
    *,
    by_name: bool,
    abstain: float = 0.0,
    filling: bool = False,
) -> bool:
    """A row filling a vacancy can have a warning or a demotion. It
    still needs to pass the unified answer's precision check."""
    check = getattr(input, "_answer_candidate", None)
    if filling and check is None and hit.score_components.get("below_floor"):
        return True
    minimum = getattr(input, "min_similarity", None) or 0.0
    if minimum > 0 and 1.0 - hit.distance < minimum:
        return False
    if not filling and tag_demoted(input, hit):
        return False
    return check is None or check(hit, abstain, by_name)


def _mention_boost_weight(input: MemorySearchInput) -> float:
    """The request's pool-consensus mention boost; unset or 0 = off."""
    return float(input.mention_boost or 0.0)


def _ground_relative_excerpts_enabled(input: MemorySearchInput) -> bool:
    """On unless the request's `ground_relative_dates` turns it off."""
    v = input.ground_relative_dates
    return True if v is None else bool(v)


def _reinforcement_weight(input: MemorySearchInput) -> float:
    """Per-request override or the server default for the reinforcement boost."""
    v = input.reinforcement_weight
    if v is not None:
        return float(v)
    from server.settings import settings as _s

    return float(_s.memory_search_reinforcement_weight)


def _recency_pool_weight(input: MemorySearchInput) -> float:
    """Per-request override or the server default for the recency pool re-rank; the namespace's
    retrieval_defaults land on the input before this runs, like every other defaulted knob."""
    v = input.recency_pool_weight
    if v is not None:
        return float(v)
    from server.settings import settings as _s

    return float(_s.memory_search_recency_pool_weight)


def _reinforcement_half_life(input: MemorySearchInput) -> float:
    v = input.reinforcement_half_life_days
    if v is not None:
        return float(v)
    from server.settings import settings as _s

    return float(_s.memory_search_reinforcement_half_life_days)


def _reinforcement_half_life_use_scale(input: MemorySearchInput) -> float:
    """How much the half-life grows with reinforcement; unset or 0 = fixed."""
    return float(input.reinforcement_half_life_use_scale or 0.0)


def _sensitivity_penalty(input: object) -> float:
    """Deployment default (`memory_search_sensitivity_demote`), zero when the
    query asks for a contact detail or a bank account — then the labelled row IS
    the answer. Per-request `sensitivity_penalty` wins."""
    from server.memory.domain.sensitivity import contact_intent
    from server.settings import settings

    v = getattr(input, "sensitivity_penalty", None)
    if v is not None:
        return float(v)
    if contact_intent(str(getattr(input, "query", "") or "")):
        return 0.0
    return float(settings.memory_search_sensitivity_demote)


def _resolve_prior_cap(input: object) -> float:
    """Per-request prior_cap, falling back to the deployment default.
    None (unset) -> settings.memory_prior_cap; explicit value wins."""
    from server.settings import settings

    v = getattr(input, "prior_cap", None)
    return float(settings.memory_prior_cap) if v is None else float(v)


def _source_class_boost_eligible() -> list[str] | None:
    """LOOM_MEMORY_SEARCH_SOURCE_CLASS_BOOST_ELIGIBLE as a list, None when
    unset (every row eligible — the neutral default)."""
    from server.settings import settings as _s

    raw = str(_s.memory_search_source_class_boost_eligible)
    vals = [v.strip() for v in raw.split(",") if v.strip()]
    return vals or None


def _noise_floor(input: Any, calibration: Any) -> float:
    """The similarity floor for this read: the request's
    `min_similarity` (which the namespace's retrieval_defaults land on the
    request, like every defaulted knob), else the calibrated floor."""
    v = getattr(input, "min_similarity", None)
    if v is not None:
        return float(v)
    from server.memory.app.embedder_calibration import effective_noise_floor
    from server.settings import settings as _s

    return float(effective_noise_floor(_s.memory_search_min_similarity, calibration))


def _floor_mode(input: Any) -> str:
    """The request's floor_mode, else the deployment default."""
    from server.settings import settings as _s

    mode = getattr(input, "floor_mode", None) or _s.memory_search_floor_mode
    return mode if mode in ("readmit", "ids_only", "drop") else "readmit"
