"""Namespace-scoped canonical entity resolution.

This service maps mention-level entity strings to one canonical text inside a
single namespace. It never reads or writes aliases across namespaces: a shared
memory product must treat cross-namespace over-merge as a privacy bug.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from typing import Any, cast

from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.errors import VectorInputTooLargeError
from server.memory.api.models_search import SEARCH_ENTITY_FILTER_MAX
from server.memory.domain.graph_quality import (
    canonical_entity_text,
    entity_spellings,
    identifier_key,
    identifier_kind,
    identifier_mismatch,
)
from server.memory.store.entities import held_entity_spellings
from server.observability import degradations

_MIN_FUZZY_SCORE = 0.95
_MAX_NORMALIZED_ENTROPY = 0.55
_MIN_TOP_GAP = 0.02
_MAX_NAMESPACE_CANDIDATES = 5000
# not a setting: the documented entity-filter contract accepts at most 256 effective names.
_MAX_EFFECTIVE_ENTITY_FILTER = 256


@dataclass(frozen=True)
class EntityResolutionDecision:
    mention_text: str
    canonical_text: str
    confidence: float
    strategy: str


_ASCII_COMPACT_DELETE = str.maketrans(
    "", "", "".join(chr(i) for i in range(128) if not chr(i).isalnum())
)


def _compact_canonical(text: str) -> str:
    if text.isascii():
        return text.translate(_ASCII_COMPACT_DELETE)
    return "".join(char for char in text if char.isalnum())


def compact_entity_text(text: str) -> str:
    """Normalize away separators for near-exact product/org spellings."""

    return _compact_canonical(canonical_entity_text(text))


def entity_similarity(a: str, b: str) -> float:
    """String similarity over canonical and compact forms."""

    a_canon = canonical_entity_text(a)
    b_canon = canonical_entity_text(b)
    if not a_canon or not b_canon:
        return 0.0
    if a_canon == b_canon:
        return 1.0
    compact_a = _compact_canonical(a_canon)
    compact_b = _compact_canonical(b_canon)
    return _prepared_similarity(a_canon, b_canon, compact_a, compact_b)


def _prepared_similarity(a_canon: str, b_canon: str, compact_a: str, compact_b: str) -> float:
    """Score unequal, nonempty canonical names with their already prepared compact forms."""
    ratios = [
        SequenceMatcher(None, a_canon, b_canon).ratio(),
        SequenceMatcher(None, compact_a, compact_b).ratio() if compact_a and compact_b else 0.0,
    ]
    return float(max(ratios))


def _short_name_mismatch(a: str, b: str) -> bool:
    """Guard against high-similarity merges of genuinely distinct SHORT
    names, where a one-character edit flips the referent. Pure
    separator/punctuation variants (identical compact forms) are always
    safe; otherwise reject when the whole compacted surface, or any
    aligned differing token, is <= 4 chars (the length where SequenceMatcher
    scores stay above the fuzzy gate for distinct names)."""

    compact_a = compact_entity_text(a)
    compact_b = compact_entity_text(b)
    if compact_a == compact_b:
        return False
    if min(len(compact_a), len(compact_b)) <= 4:
        return True
    tokens_a = canonical_entity_text(a).split()
    tokens_b = canonical_entity_text(b).split()
    if len(tokens_a) == len(tokens_b):
        for ta, tb in zip(tokens_a, tokens_b, strict=True):
            if ta != tb and min(len(ta), len(tb)) <= 4:
                return True
    return False


def normalized_entropy(scores: list[float]) -> float:
    """Return Shannon entropy in [0, 1] for candidate scores."""

    positive = [max(0.0, s) for s in scores if s > 0.0]
    if len(positive) <= 1:
        return 0.0
    total = sum(positive)
    if total <= 0.0:
        return 1.0
    entropy = -sum((s / total) * math.log(s / total) for s in positive)
    return float(entropy / math.log(len(positive)))


# `(canonical, compact, len(canonical), len(compact))` — see _prepare_candidates.
# Character multisets for the overlap bound live on PreparedCandidates, built
# lazily for the few candidates the length index admits.
PreparedCandidate = tuple[str, str, int, int]


# --- candidate prefilter -------------------------------------------------------
# Scoring every mention against every candidate in the namespace costs up to
# 100,000 `entity_similarity` calls per write (~20 mentions x 5,000 capped
# canonical-map rows), each running two `SequenceMatcher` passes: ~5.7 s for a
# cold write on a 5,000-row namespace, against ~85 ms on a small one. Only
# mentions NOT already in the canonical map pay it (a known mention is answered
# from `by_mention`), so the slow path is a write that introduces new entities.
# With the prefilter the same cold write takes ~1.2 s.
# The prefilter is EXACT, not heuristic. `SequenceMatcher.ratio()` is 2*M/T where
# M is matched characters and T the combined length, so it is bounded above by
# 2*min(la, lb) / (la + lb). If that bound is below `min_score` the pair cannot
# clear the gate, so skipping it cannot change a decision. At min_score=0.95 the
# admissible length window is roughly +/-10%.
# Decision-preservation also holds for the two gates that look at OTHER
# candidates, which is the part worth being careful about:
#   * `min_gap`: removing candidates can only LOWER the runner-up score, which
#     widens the gap. A runner-up that closes the gap scores above
#     best - min_gap, which for a best of at least min_score + min_gap is above
#     min_score, inside the bounds. Under that, the runner-up can score below
#     min_score (ten characters score 0.952 against one more and 0.947 against
#     one fewer), so a best in [min_score, min_score + min_gap) takes a second
#     pass over what the bounds admit down to best - min_gap. A mention whose
#     best is outside that band skips it.
#   * `normalized_entropy`: computed only over scores >= min_score, every one of
#     which the filter provably keeps.
# Blocking: two more steps, both exact, on top of the length bound above:
#   1. The length bound is applied as an INDEX, not a scan. Solving
#      2*min(m, c) / (m + c) >= s for c gives the admissible window
#      [ceil(s*m / (2-s)), floor(m*(2-s) / s)] — at 0.95 that is ±~5% of the
#      mention's length. Candidates are bucketed by canonical length and by
#      compact length once (`_prepare_candidates`), and a mention visits only
#      the buckets inside its two windows instead of every candidate. 5,000
#      candidates become a few hundred before any per-pair work.
#   2. A character-overlap bound on what the windows admit. M — the matched
#      characters — is a common sub-multiset of both strings (matching blocks
#      are equal substrings at disjoint positions), so
#          M <= sum_c min(count_a[c], count_b[c])
#      and ratio <= 2 * that / (la + lb). At 0.95 a candidate must share 95% of
#      the mention's characters as a multiset; one that differs by a word
#      cannot. Exact for the same reason as the length bound (it IS the length
#      bound with the intersection in place of min(la, lb), and the
#      intersection never exceeds min(la, lb)).
# On a 20 x 5,000 cold write (every mention new, names 1-3 tokens from a
# 60-word vocabulary), decisions are identical on all 40 probes (20 new, 20
# near-duplicates of which 9 merge either way):
#     length scan                     725 ms   15,043 pairs reach SequenceMatcher
#     + overlap bound, still a scan   216 ms        0 pairs reach it
#     + length index (this file)       73 ms
# Preparing the candidates costs ~36 ms either way: the indexes
# are two dicts of positions and the multisets are built lazily, only for
# candidates a mention's window admits.


class PreparedCandidates(list[PreparedCandidate]):
    """The prepared list plus two length indexes (positions bucketed by
    canonical length and by compact length) so a mention can visit only the
    buckets its admissible window covers, a lazy cache of character
    multisets for the overlap bound, and a lazy index of identifiers by
    kind and identity key. Behaves as a plain list."""

    by_len: dict[int, list[int]]
    by_clen: dict[int, list[int]]
    _chars: dict[int, tuple[Counter[str], Counter[str]]]
    _identities: dict[tuple[str, str], str] | None

    def __init__(self, items: Iterable[PreparedCandidate] = ()) -> None:
        super().__init__(items)
        self.by_len = {}
        self.by_clen = {}
        self._chars = {}
        self._identities = None
        for pos, (_canon, _compact, c_len, c_clen) in enumerate(self):
            self.by_len.setdefault(c_len, []).append(pos)
            self.by_clen.setdefault(c_clen, []).append(pos)

    def chars(self, pos: int) -> tuple[Counter[str], Counter[str]]:
        """Character multisets of the candidate at `pos` (canonical, compact),
        computed on first use — building them for a whole namespace up front
        costs more than the scan they save."""
        got = self._chars.get(pos)
        if got is None:
            canon, compact, _l, _cl = self[pos]
            got = (Counter(canon), Counter(compact))
            self._chars[pos] = got
        return got

    def candidate_with_key(self, kind: str, key: str) -> str | None:
        """The candidate of this kind with this identity key, the shortest (the
        plain `src/x.py` over `/src/x.py`, `a/src/x.py` or `src/x.py:9`), the first in
        sort order on a tie; the index is built on the first identifier-shaped mention."""
        if self._identities is None:
            self._identities = {}
            for canon, _compact, _l, _cl in self:
                if found := identifier_kind(canon):
                    identity = (found, identifier_key(canon))
                    held = self._identities.get(identity)
                    if held is None or len(canon) < len(held):
                        self._identities[identity] = canon
        return self._identities.get((kind, key))


def _prepare_candidates(candidates: Iterable[str]) -> PreparedCandidates:
    """(canonical, compact, len(canonical), len(compact), chars, compact chars)
    once per resolution, sorted, with the length indexes built.

    Hoisted out of the per-mention loop so `choose_canonical_candidate` does
    not re-canonicalize, de-duplicate and sort the whole candidate list on
    every call (a further ~6% of the cost).
    """
    return _prepare_canonical_candidates(
        canonical_entity_text(raw) if raw else "" for raw in candidates
    )


def _prepare_canonical_candidates(candidates: Iterable[str]) -> PreparedCandidates:
    """Index normalized names without repeating their idempotent normalization."""
    prepared: dict[str, PreparedCandidate] = {}
    for canon in candidates:
        if not canon or canon in prepared:
            continue
        compact = _compact_canonical(canon)
        prepared[canon] = (canon, compact, len(canon), len(compact))
    return PreparedCandidates(prepared[k] for k in sorted(prepared))


def _length_window(m_len: int, min_score: float) -> tuple[int, int]:
    """Inclusive candidate-length window inside which `_ratio_upper_bound`
    can still reach `min_score`; empty (hi < lo) for a zero-length mention."""
    if m_len <= 0 or min_score <= 0.0:
        return (1, 0) if m_len <= 0 else (1, 10**9)
    lo = math.ceil(min_score * m_len / (2.0 - min_score) - 1e-9)
    hi = math.floor(m_len * (2.0 - min_score) / min_score + 1e-9)
    return max(1, lo), hi


def _overlap_admits(
    prepared: PreparedCandidates,
    pos: int,
    m_len: int,
    m_clen: int,
    m_chars: Counter[str],
    m_cchars: Counter[str],
    min_score: float,
) -> bool:
    """Keep the candidate if EITHER surface (canonical or compact) can still
    reach `min_score` under both the length and the character-overlap bound.
    Length first (integer arithmetic), multisets only when it passes."""
    _canon, _compact, c_len, c_clen = prepared[pos]
    if _ratio_upper_bound(m_len, c_len) >= min_score:
        c_chars, _ = prepared.chars(pos)
        if _overlap_upper_bound(m_chars, m_len, c_chars, c_len) >= min_score:
            return True
    if _ratio_upper_bound(m_clen, c_clen) >= min_score:
        _, c_cchars = prepared.chars(pos)
        if _overlap_upper_bound(m_cchars, m_clen, c_cchars, c_clen) >= min_score:
            return True
    return False


def _blocked_positions(
    prepared: PreparedCandidates, m_len: int, m_clen: int, min_score: float
) -> list[int]:
    """Positions of every candidate whose canonical OR compact length falls in
    the mention's admissible window — exactly the set the length scan kept,
    found by bucket instead of by visiting all candidates. Ascending, so the
    downstream stable sort breaks score ties alphabetically."""
    lo, hi = _length_window(m_len, min_score)
    clo, chi = _length_window(m_clen, min_score)
    # A gate at or under zero admits every length: stop at the longest name held.
    hi = min(hi, max(prepared.by_len, default=0))
    chi = min(chi, max(prepared.by_clen, default=0))
    positions: set[int] = set()
    for length in range(lo, hi + 1):
        positions.update(prepared.by_len.get(length, ()))
    for length in range(clo, chi + 1):
        positions.update(prepared.by_clen.get(length, ()))
    return sorted(positions)


def _ratio_upper_bound(la: int, lb: int) -> float:
    """Largest `SequenceMatcher.ratio()` two strings of these lengths can reach."""
    if la <= 0 or lb <= 0:
        return 0.0
    return 2.0 * min(la, lb) / (la + lb)


def _overlap_upper_bound(chars_a: Counter[str], la: int, chars_b: Counter[str], lb: int) -> float:
    """Largest `SequenceMatcher.ratio()` two strings with these character
    multisets can reach: matched blocks are a common sub-multiset, so
    2 * |a ∩ b| / (la + lb) bounds 2 * M / T from above."""
    if la <= 0 or lb <= 0:
        return 0.0
    shared = 0
    for char, count in chars_a.items():
        if char in chars_b:
            other = chars_b[char]
            shared += count if count <= other else other
    return 2.0 * shared / (la + lb)


def choose_canonical_candidate(
    mention_text: str,
    candidates: Sequence[str] | Sequence[PreparedCandidate],
    *,
    min_score: float = _MIN_FUZZY_SCORE,
    max_entropy: float = _MAX_NORMALIZED_ENTROPY,
    min_gap: float = _MIN_TOP_GAP,
) -> EntityResolutionDecision:
    """Resolve one mention against namespace-local candidates.

    The gate is intentionally conservative: a candidate must be very similar,
    the top score must dominate the runner-up, and the score distribution must
    be low-entropy. Ambiguous short names therefore become self-canonical.
    An identifier joins a candidate of its kind with an equal identity key at any
    score; otherwise the score gates decide, and `identifier_mismatch` can only
    refuse their winner.
    """

    mention = canonical_entity_text(mention_text)
    if not mention:
        return EntityResolutionDecision("", "", 0.0, "empty")
    prepared: PreparedCandidates
    if isinstance(candidates, PreparedCandidates):
        prepared = candidates
    elif candidates and isinstance(candidates[0], tuple):
        prepared = PreparedCandidates(cast("Sequence[PreparedCandidate]", candidates))
    else:
        prepared = _prepare_candidates(cast("Sequence[str]", candidates))
    if any(c[0] == mention for c in prepared):
        return EntityResolutionDecision(mention, mention, 1.0, "exact")
    kind = identifier_kind(mention)
    if kind and (same := prepared.candidate_with_key(kind, identifier_key(mention))) is not None:
        return EntityResolutionDecision(mention, same, 1.0, "fuzzy")
    m_compact = compact_entity_text(mention)
    m_len, m_clen = len(mention), len(m_compact)
    m_chars, m_cchars = Counter(mention), Counter(m_compact)
    # Block by length (index), then bound by character overlap, then — only
    # for what survives both — run the real similarity. Both bounds are exact
    # (see the note above), so this decides exactly what the full scan would.
    scored: list[tuple[str, float]] = []
    gap_blockers = 0
    entropy_blockers = 0
    # Qualifying probabilities contain at least min_score uniform mass.
    # Reserve 64 ulps per candidate for normalization and entropy summation.
    entropy_floor = min_score - 64.0 * math.ulp(1.0) * len(prepared)
    two_scores_refuse = 0.0 < min_score <= 1.0 and 0.0 <= max_entropy < entropy_floor
    for i in _blocked_positions(prepared, m_len, m_clen, min_score):
        if prepared[i][0] == mention or not _overlap_admits(
            prepared, i, m_len, m_clen, m_chars, m_cchars, min_score
        ):
            continue
        score = _prepared_similarity(mention, prepared[i][0], m_compact, prepared[i][1])
        scored.append((prepared[i][0], score))
        if two_scores_refuse and score >= min_score:
            entropy_blockers += 1
            if entropy_blockers == 2:
                return EntityResolutionDecision(mention, mention, 1.0, "self")
        if 1.0 - score < min_gap:
            gap_blockers += 1
            # Two scores this close to one leave no room for the required winner gap.
            if gap_blockers == 2:
                return EntityResolutionDecision(mention, mention, 1.0, "self")
    scored.sort(key=lambda item: item[1], reverse=True)
    if not scored:
        return EntityResolutionDecision(mention, mention, 1.0, "self")
    best, best_score = scored[0]
    second = scored[1][1] if len(scored) > 1 else 0.0
    # A runner-up within min_gap of a best under min_score + min_gap can itself score
    # under min_score, where the bounds dropped it: score what they admit down to
    # best - min_gap, less a rounding margin.
    floor = best_score - min_gap - 1e-9
    if min_score <= best_score and floor < min_score and best_score - second >= min_gap:
        kept = {name for name, _ in scored}
        for i in _blocked_positions(prepared, m_len, m_clen, floor):
            if prepared[i][0] not in kept and _overlap_admits(
                prepared, i, m_len, m_clen, m_chars, m_cchars, floor
            ):
                score = _prepared_similarity(mention, prepared[i][0], m_compact, prepared[i][1])
                if best_score - score < min_gap:
                    return EntityResolutionDecision(mention, mention, 1.0, "self")
    entropy = normalized_entropy([score for _, score in scored if score >= min_score])
    if (
        best_score >= min_score
        and (best_score - second) >= min_gap
        and entropy <= max_entropy
        and not _short_name_mismatch(mention, best)
        and not identifier_mismatch(mention, best)
    ):
        return EntityResolutionDecision(mention, best, best_score, "fuzzy")
    return EntityResolutionDecision(mention, mention, 1.0, "self")


def _redirected(
    decision: EntityResolutionDecision, redirects: dict[str, str]
) -> EntityResolutionDecision:
    """Follow a flipped canonical, unless the gate keeps this mention apart from its new one."""
    new_canonical = redirects.get(decision.canonical_text)
    if new_canonical is None:
        return decision
    if identifier_mismatch(decision.mention_text, new_canonical):
        return EntityResolutionDecision(decision.mention_text, decision.mention_text, 1.0, "self")
    return replace(decision, canonical_text=new_canonical)


def _decoration(text: str) -> int:
    """How many characters a spelling has beyond its identifier key, a URL's scheme
    aside: 2 for `a/src/x.py` and `src/x.py:9`, 1 for `/src/x.py` and `src/`, 0 for
    `src/x.py` and for either scheme of a URL."""
    plain = identifier_key(text).removeprefix("http://")
    return len(text.removeprefix("https://").removeprefix("http://")) - len(plain)


def _decorates(mention: str, canonical: str) -> bool:
    """Whether the mention spells the canonical's identifier with some decoration, and
    no less than the canonical's (`src/x.py:469` or `a/src/x.py` for `src/x.py`,
    `src/x.py:9` for `a/src/x.py`, `src/` for `src`): evidence never renames a node onto
    it. Between a URL's two schemes the evidence decides."""
    if identifier_key(mention) != identifier_key(canonical):
        return False
    extra = _decoration(mention)
    return extra > 0 and extra >= _decoration(canonical)


async def resolve_entities_for_write(
    ch: Any,
    *,
    org: str,
    namespace: str,
    entity_texts: list[str],
) -> dict[str, str]:
    """Resolve and persist namespace-local mention→canonical mappings."""

    mentions = sorted({canonical_entity_text(e) for e in entity_texts if canonical_entity_text(e)})
    if not mentions:
        return {}
    try:
        rows = await ch.query_all(
            """
            SELECT mention_text, canonical_text, confidence, evidence_count,
                   created_at
            FROM loom.entity_canonical_map FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND tombstoned_at IS NULL
            LIMIT {lim:UInt32}
            """,
            params={
                "org": org,
                "ns": namespace,
                "lim": _MAX_NAMESPACE_CANDIDATES,
            },
        )
    except Exception:  # noqa: BLE001 — a failed candidate read keeps mentions as written
        return {mention: mention for mention in mentions}

    by_mention: dict[str, Any] = {}
    candidates: set[str] = set()
    # Direct attestation is the maximum self-row evidence, even if a later
    # duplicate row is the one the mention lookup retains.
    self_evidence: dict[str, int] = {}
    for row in rows:
        raw_mention = row.get("mention_text")
        raw_canonical = row.get("canonical_text")
        mention_raw = str(raw_mention or "")
        canonical_raw = str(raw_canonical or "")
        m_text = canonical_entity_text(mention_raw)
        c_text = m_text if canonical_raw == mention_raw else canonical_entity_text(canonical_raw)
        if raw_mention:
            by_mention[m_text] = row
        if raw_canonical:
            candidates.add(c_text)
        if m_text and m_text == c_text:
            self_evidence[m_text] = max(
                self_evidence.get(m_text, 0), int(row.get("evidence_count") or 0)
            )
    # Existing mappings need no candidate indexes. Prepare once for the first unseen mention.
    prepared_candidates: PreparedCandidates | None = None

    decisions: list[EntityResolutionDecision] = []
    redirects: dict[str, str] = {}  # flipped canonical -> new canonical
    for mention in mentions:
        existing = by_mention.get(mention)
        if existing is not None:
            mapped = (
                canonical_entity_text(str(existing.get("canonical_text") or mention)) or mention
            )
            if mapped != mention and identifier_mismatch(mention, mapped):
                # A stored merge the gate refuses heals here, before its evidence
                # could flip the wrong canonical's whole cluster onto this mention.
                decisions.append(EntityResolutionDecision(mention, mention, 1.0, "self"))
                continue
            mention_evidence = int(existing.get("evidence_count") or 0) + 1
            if (
                mapped != mention
                and mention_evidence > self_evidence.get(mapped, 0)
                and not _decorates(mention, mapped)
            ):
                # This observation tips the mention's direct attestation
                # past its current canonical's: flip direction and re-point
                # the old canonical's cluster below.
                redirects[mapped] = mention
                decisions.append(EntityResolutionDecision(mention, mention, 1.0, "self"))
                continue
            decisions.append(
                EntityResolutionDecision(
                    mention,
                    mapped,
                    float(existing.get("confidence") or 1.0),
                    "existing",
                )
            )
            continue
        if prepared_candidates is None:
            prepared_candidates = _prepare_canonical_candidates(candidates)
        decision = choose_canonical_candidate(mention, prepared_candidates)
        if (
            decision.strategy == "fuzzy"
            and self_evidence.get(decision.canonical_text, 0) < 1
            and not _decorates(mention, decision.canonical_text)
        ):
            # The matched canonical was never directly observed as a
            # mention itself — the observed surface is the better-attested
            # variant, so it becomes the canonical.
            redirects[decision.canonical_text] = mention
            decisions.append(
                EntityResolutionDecision(mention, mention, decision.confidence, "self")
            )
            continue
        decisions.append(decision)
    if redirects:
        decisions = [_redirected(d, redirects) for d in decisions]

    now = naive_utc_now()
    insert_rows: list[dict[str, Any]] = []
    for decision in decisions:
        if not decision.mention_text:
            continue
        existing = by_mention.get(decision.mention_text) or {}
        insert_rows.append(
            {
                "org": org,
                "namespace": namespace,
                "mention_text": decision.mention_text,
                "canonical_text": decision.canonical_text,
                "confidence": float(decision.confidence),
                "strategy": decision.strategy,
                "evidence_count": int(existing.get("evidence_count") or 0) + 1,
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
                "tombstoned_at": None,
            }
        )
    # Re-point every row in a flipped canonical's cluster (including the old
    # canonical's own self-row) so later lookups — and later sessions of the
    # SAME ingest — resolve through the new canonical; a member the gate keeps
    # apart from it becomes its own canonical instead. The map is
    # ReplacingMergeTree(version): every persisted column is mirrored from the
    # fetched row but canonical_text, confidence, strategy and updated_at.
    if redirects:
        decided = {d.mention_text for d in decisions if d.mention_text}
        for row in rows:
            m_text = canonical_entity_text(str(row.get("mention_text") or ""))
            c_text = canonical_entity_text(str(row.get("canonical_text") or ""))
            new_canonical = redirects.get(c_text)
            if not m_text or new_canonical is None or m_text in decided:
                continue
            refused = identifier_mismatch(m_text, new_canonical)
            insert_rows.append(
                {
                    "org": org,
                    "namespace": namespace,
                    "mention_text": m_text,
                    "canonical_text": m_text if refused else new_canonical,
                    "confidence": 1.0 if refused else entity_similarity(m_text, new_canonical),
                    "strategy": "self" if refused else "fuzzy",
                    "evidence_count": int(row.get("evidence_count") or 0),
                    "created_at": row.get("created_at") or now,
                    "updated_at": now,
                    "tombstoned_at": None,
                }
            )
    if insert_rows:
        try:
            # Committed: partitioned by org, so a shared flush that spans more than
            # max_partitions_per_insert_block orgs would fail every insert waiting on it.
            await ch.insert(
                "loom.entity_canonical_map",
                insert_rows,
                settings=committed_insert_settings(),
            )
        except Exception:  # noqa: BLE001 — a failed map write must not fail the ingest
            pass
    return {d.mention_text: d.canonical_text for d in decisions if d.mention_text}


async def lookup_canonical_entities(
    ch: Any,
    *,
    org: str,
    namespaces: list[str],
    entity_texts: list[str],
) -> list[str]:
    """Return raw canonical texts plus namespace-local resolved aliases, and the other
    spellings of those texts that the namespace holds."""

    if len(entity_texts) > SEARCH_ENTITY_FILTER_MAX:
        raise VectorInputTooLargeError("entity_filter accepts at most 64 raw names")
    # Input order is kept (a cited entity precedes a mentioned
    # one, and the bodies="unit" budget reads the list in order); resolved aliases
    # that were not mentioned follow, sorted.
    ordered: list[str] = []
    others: list[str] = []
    for e in entity_texts:
        spellings = entity_spellings(e)
        if spellings and spellings[0] not in ordered:
            ordered.append(spellings[0])
        others += spellings[1:]
    if not ordered:
        return []
    # The other spellings a stored node can have for a name (`entity_spellings`: "repo"
    # for "repos", a stored "toma" for "Tomas") are looked up as mentions in the same
    # read: a write that resolves its entities maps each one, so a spelling the namespace
    # holds comes back as its own canonical text (or its alias) and joins the filter
    # right after the given names. One that no row holds stays out, so it does not
    # dilute the entity boost.
    mentions = sorted({*ordered, *others})
    out = set(ordered)
    try:
        rows = await ch.query_all(
            """
            SELECT DISTINCT canonical_text
            FROM loom.entity_canonical_map FINAL
            WHERE org = {org:String}
              AND namespace IN {namespaces:Array(String)}
              AND mention_text IN {mentions:Array(String)}
              AND tombstoned_at IS NULL
            LIMIT 257
            """,
            params={
                "org": org,
                "namespaces": sorted(set(namespaces)),
                "mentions": mentions,
            },
        )
    except VectorInputTooLargeError:
        raise
    except Exception as err:  # noqa: BLE001 — a failed alias read keeps the given entities
        degradations.partial("memory.search", "entity_aliases_dropped", err)
        return ordered
    # A full sentinel page cannot prove that omitted aliases fit the bound.
    if len(rows) > _MAX_EFFECTIVE_ENTITY_FILTER:
        raise VectorInputTooLargeError("entity alias expansion exceeds 256 names")
    for row in rows:
        canon = canonical_entity_text(str(row.get("canonical_text") or ""))
        if canon:
            out.add(canon)
    # The extraction worker sets a row's entities without mapping them, so a spelling
    # that is no canonical text of the map is looked for on the searchable rows: one
    # more read, skipped when the map alone already exceeds the bound.
    unmapped = [s for s in dict.fromkeys(others) if s not in out]
    if unmapped and len(out) <= _MAX_EFFECTIVE_ENTITY_FILTER:
        try:
            out |= await held_entity_spellings(
                ch, org=org, namespaces=namespaces, spellings=unmapped
            )
        except Exception as err:  # noqa: BLE001 — a failed spelling read keeps the mapped entities
            degradations.partial("memory.search", "entity_spellings_dropped", err)
    if len(out) > _MAX_EFFECTIVE_ENTITY_FILTER:
        raise VectorInputTooLargeError("entity alias expansion exceeds 256 names")
    held = [s for s in dict.fromkeys(others) if s in out and s not in ordered]
    return ordered + held + sorted(out - set(ordered) - set(held))


def apply_entity_resolution(raw: str, resolved: dict[str, str] | None) -> str:
    """Apply a precomputed resolution map to one entity surface."""

    canon = canonical_entity_text(raw)
    if not canon:
        return ""
    return (resolved or {}).get(canon, canon)
