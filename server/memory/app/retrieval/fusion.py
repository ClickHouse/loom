"""Ordering the fused fact pool: the composite rank sort for the
cosine-ordered modes, and reciprocal-rank fusion of the lexical and semantic
orders for rrf, with the lexical weight adapted to how code-shaped the query
is.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from server.memory.domain.search_types import SearchHit, SearchQuery, hit_sort_key

_CODE_EXTENSIONS = frozenset(
    {
        "cpp",
        "h",
        "hpp",
        "cc",
        "cxx",
        "c",
        "sql",
        "py",
        "sh",
        "xml",
        "txt",
        "cmake",
        "md",
        "yaml",
        "yml",
        "json",
        "rs",
        "go",
        "js",
        "ts",
        "java",
        "html",
        "proto",
        "toml",
        "ini",
        "cfg",
    }
)


def _shared_rank(values: Sequence[float], *, higher_is_better: bool) -> list[int]:
    """Best rank of each tie group. Equal values share it, so the ranks read 1, 2, 2, 4."""
    order = sorted(range(len(values)), key=lambda i: values[i], reverse=higher_is_better)
    ranks = [0] * len(values)
    for place, index in enumerate(order):
        previous = order[place - 1] if place else None
        if previous is not None and values[index] == values[previous]:
            ranks[index] = ranks[previous]
        else:
            ranks[index] = place + 1
    return ranks


def _lexical_value(hit: Any) -> float:
    """Recorded token overlap.

    Fact rows store it as `lexical`, record rows as `record_lexical`. A hit
    that carries components and neither key matched no token: its `rank_score`
    is cosine, a parent boost or a prior. A caller that sets no components is
    naming the overlap with `rank_score`.
    """
    components = getattr(hit, "score_components", None)
    if isinstance(components, dict):
        if "lexical" in components:
            return float(components["lexical"] or 0.0)
        if "record_lexical" in components:
            return float(components["record_lexical"] or 0.0)
        return 0.0
    return float(getattr(hit, "rank_score", 0.0) or 0.0)


def rrf_scores(hits: Sequence[Any], *, w_lex: float, k: float = 60.0) -> list[float]:
    """Reciprocal-rank fusion of the lexical and semantic orders of `hits`,
    one score per input position.

    Only a positive token overlap takes a lexical term. A miss ranked by
    distance, or by a prior folded into `rank_score`, copies another signal
    onto the lexical leg. Equal overlaps share a rank, and equal distances
    share a semantic rank. The scores depend on the hits alone;
    `hit_sort_key` orders equal fused scores.
    """
    lexical = [_lexical_value(hit) for hit in hits]
    distance = [float(getattr(hit, "distance", 0.0) or 0.0) for hit in hits]
    lexical_rank = _shared_rank(lexical, higher_is_better=True)
    semantic_rank = _shared_rank(distance, higher_is_better=False)
    return [
        1.0 / (k + semantic_rank[i]) + (w_lex / (k + lexical_rank[i]) if lexical[i] > 0.0 else 0.0)
        for i in range(len(hits))
    ]


def _rrf_code_shape(query_text: str) -> float:
    """Fraction of query tokens that look like code/path fragments rather
    than prose: CamelCase identifiers (`MergeTreeIndexBloomFilter`), file
    extensions (`cpp`, `sql`), path separators, or bare digit runs.

    High for the tokenized-file-path queries a code-review agent sends;
    ~0 for a natural-language question. Pure function of the query text
    (no corpus round-trip), so it's cheap and unit-testable.
    """
    tokens = query_text.split()
    if not tokens:
        return 0.0
    codey = 0
    for t in tokens:
        core = "".join(c for c in t if c.isalnum())
        is_camel = (
            any(t[i].islower() and t[i + 1].isupper() for i in range(len(t) - 1))
            or sum(1 for c in t if c.isupper()) >= 2
        )
        is_ext = core.lower() in _CODE_EXTENSIONS
        is_path = "/" in t or "\\" in t
        is_num = core.isdigit()
        if is_camel or is_ext or is_path or is_num:
            codey += 1
    return codey / len(tokens)


def _rrf_lexical_weight_from_shape(shape: float, *, lo: float, hi: float, floor: float) -> float:
    """Map a code-shape fraction onto the lexical-leg weight [floor, 1.0].

    shape <= lo (prose) -> 1.0 (full lexical weight, plain RRF).
    shape >= hi (code/path)-> floor (lean on the semantic leg).
    Linear between. Pure so the fusion math is unit-testable.
    """
    hi = max(hi, lo + 1e-6)
    frac = min(1.0, max(0.0, (shape - lo) / (hi - lo)))
    return 1.0 - frac * (1.0 - floor)


def _rrf_lexical_weight(q: SearchQuery) -> float:
    """Weight for the RRF lexical leg from query composition.

    Returns 1.0 (equal weight) when the request turns adaptive weighting off
    (`rrf_adaptive_lexical=False`) or the query is empty. Otherwise
    code/path-shaped queries down-weight the lexical leg (whose token matches
    on shared file paths are near-noise) so fusion leans semantic; prose keeps
    full weight.
    """
    from server.settings import settings as _settings

    if q.rrf_adaptive_lexical is False or not q.query_text:
        return 1.0
    return _rrf_lexical_weight_from_shape(
        _rrf_code_shape(q.query_text),
        lo=_settings.memory_rrf_code_shape_lo,
        hi=_settings.memory_rrf_code_shape_hi,
        floor=_settings.memory_rrf_lexical_weight_floor,
    )


def _rerank_fact_pool(hits: list[SearchHit], q: SearchQuery) -> list[SearchHit]:
    """Phase 11 of `vector_search`: order the fused pool — by the SQL's
    composite rank_score for the cosine-ordered modes, by reciprocal-rank
    fusion for rrf; lexical and related keep the SQL order."""
    # Vector modes ordered by the bare value-embedding cosine in
    # SQL (so the codes-first read applies); re-rank in Python by the
    # composite rank_score the SQL computed. Lexical mode is already
    # composite-ordered in SQL.
    if q.search_mode in ("semantic", "hybrid", "bm25_hybrid", "graph", "temporal"):
        # Key breaks the near-ties. `graph` and `temporal` belong here: unsorted,
        # their fused pool keeps gather order — the ANN fact rows first, the
        # chunk leg's rows appended after them — and the `hits[:top_k]` slice
        # returns facts only. Their rank_score is cosine-based like semantic's,
        # so one sort applies.
        hits.sort(key=hit_sort_key)
    elif q.search_mode == "rrf":
        rrf_k = 60.0
        # A code/path-shaped query down-weights the lexical leg, whose matches
        # on shared path tokens are near-noise; 1.0 when adaptivity is off.
        w_lex = _rrf_lexical_weight(q)
        scores = rrf_scores(hits, w_lex=w_lex, k=rrf_k)
        # Only the score changes; `replace` carries every other field of the
        # hit, so a field added to SearchHit cannot go missing under rrf.
        rrf_scored = [
            replace(
                h,
                rank_score=score,
                score_components={
                    **h.score_components,
                    "rrf": float(score),
                    "rrf_lexical_weight": float(w_lex),
                    "rank_score": float(score),
                },
            )
            for h, score in zip(hits, scores, strict=True)
        ]
        rrf_scored.sort(key=hit_sort_key)
        hits = rrf_scored
    return hits
