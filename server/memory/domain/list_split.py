"""An explicit list in a query, split into one short retrieval query per item.

The detector stays narrow. It fires for a list introduced by including, include,
namely or specifically, and for a comma list whose items each start with the, a
or an. A plain question, a pair joined only by and, or a clause that still
contains a verb stays one query.
"""

from __future__ import annotations

import re
from typing import Any

MAX_ITEMS = 6
LEG_TOP_K = 4
_MAX_WORDS = 5
_SUBJECT_WORDS = 6

_INTRO = re.compile(
    r"\b(?:including|include|namely|specifically)\b\s+(.+)$",
    re.IGNORECASE,
)
_ARTICLE = re.compile(
    r"\b((?:the|a|an)\s+\w[^,?;]*?"
    r"(?:,\s*(?:the|a|an)\s+\w[^,?;]*?){1,5}"
    r"(?:,)?\s+(?:and|or)\s+(?:the|a|an)\s+\w[^,?;.]*)",
    re.IGNORECASE,
)
_LEADING_AND = re.compile(r"^(?:and|or)\s+(.+)$", re.IGNORECASE)
_CONJUNCTION = re.compile(r"\s+(?:and|or)\s+", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'-]*")
_VERBS = frozenset(
    {
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
        "sat",
        "went",
        "said",
        "told",
        "made",
        "came",
        "got",
    }
)
_STOP = frozenset(
    {
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "is",
        "are",
        "was",
        "were",
        "be",
        "the",
        "a",
        "an",
        "of",
        "for",
        "to",
        "about",
        "please",
        "tell",
        "me",
        "my",
        "our",
        "your",
        "and",
        "or",
        "do",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
        "in",
        "on",
        "at",
        "with",
        "from",
        "by",
        "that",
        "this",
        "these",
        "those",
        "it",
        "its",
    }
)
_ARTICLES = frozenset({"the", "a", "an"})


def list_queries(question: str) -> list[tuple[str, str]]:
    """`(item, retrieval query)` for an explicit list, else `[]`.

    The query is the question's subject plus the item, so "the current pickup
    plan, including the handoff point" searches "current pickup plan handoff point".
    At most six items. Fewer than two leaves the question as one query.
    """
    text = " ".join((question or "").split())
    if not text:
        return []
    intro = _INTRO.search(text)
    if intro:
        items = _pieces(intro.group(1))
        if len(items) >= 2 and all(_ok(item) for item in items):
            return _queries(text[: intro.start()], items)
    found = _ARTICLE.search(text)
    if found:
        items = _pieces(found.group(1))
        if len(items) >= 3 and all(_ok(item) for item in items):
            return _queries(text[: found.start()], items)
    return []


def wants_list_split(search_input: Any) -> bool:
    """Whether this search should run the item legs.

    The flag is off by default. A fast recipe, a fast retrieval budget and a
    retry pass skip it: the retry is one follow-up query, and a fast read spends
    no extra vector legs.
    """
    if not getattr(search_input, "split_list", False):
        return False
    if getattr(search_input, "recipe", "") == "fast":
        return False
    if getattr(search_input, "retrieval_budget", "") == "fast":
        return False
    if int(getattr(search_input, "_pass_depth", 0) or 0) > 0:
        return False
    return len(list_queries(str(getattr(search_input, "query", "") or ""))) >= 2


def item_covered(hit: Any, item: str) -> bool:
    """Whether `hit` already states `item`, so the item needs no extra leg."""
    phrase = _item_phrase(item).casefold()
    if not phrase:
        return False
    hay = f"{getattr(hit, 'memory_key', '')} {getattr(hit, 'content_excerpt', '')}"
    return phrase in hay.casefold()


def mark_covered(hits: list[Any], pairs: list[tuple[str, str]]) -> list[tuple[int, str]]:
    """Mark a pool hit that already states an item, and return the items that need a leg.

    The first item to claim a hit keeps it. A later item still gets its own leg.
    """
    missed: list[tuple[int, str]] = []
    for ordinal, (item, query) in enumerate(pairs):
        found = next((hit for hit in hits if item_covered(hit, item)), None)
        if found is None:
            missed.append((ordinal, query))
            continue
        if not getattr(found, "_list_item", False):
            found._list_item = True
            found._list_ord = ordinal
    return missed


def take_list_hit(
    hits: list[Any], pool: list[Any], ordinal: int, used: set[tuple[str, str, str]]
) -> Any | None:
    """The first leg hit not already chosen, scored just under the pool, marked unmeasured.

    Its similarity is the cosine to the item query. The ask's similarity cut does
    not measure it, and seating, not this score, is what keeps it in the results.
    """
    for hit in hits:
        key = (
            str(getattr(hit, "namespace", "") or ""),
            str(getattr(hit, "memory_key", "") or ""),
            str(getattr(hit, "content_excerpt", "") or ""),
        )
        if key in used:
            continue
        hit._list_item = True
        hit._list_ord = ordinal
        hit._list_added = True
        hit._unmeasured = True
        _cap_below(hit, pool, ordinal)
        return hit
    return None


def sink_added_list_hits(hits: list[Any]) -> list[Any]:
    """Park item-leg hits under the main pool, in item order.

    Global fusion and a mention boost can lift a hit whose text repeats the
    question. An identifier pin stays where that pin put it. Every other item
    leg hit takes a score strictly below the lowest main hit so the main order
    stands, and seating pulls it back into the served tail.
    """
    added = [hit for hit in hits if getattr(hit, "_list_added", False) and not _pinned(hit)]
    if not added:
        return list(hits)
    added_ids = {id(hit) for hit in added}
    rest = [hit for hit in hits if id(hit) not in added_ids]
    floor = min((float(getattr(hit, "rank_score", 0.0) or 0.0) for hit in rest), default=0.0)
    ordered = sorted(added, key=_ord)
    for step, hit in enumerate(ordered):
        _set_score(hit, floor - 0.001 * (step + 1))
    return rest + ordered


def seat_list_hits(
    served: list[Any], pool: list[Any], tail: list[Any], top_k: int
) -> tuple[list[Any], list[Any]]:
    """One list hit per item in the served tail, and the hits that left to make room.

    A list hit already in `served` stays where the main search ranked it. The
    others fill the end. When the page is full, the lowest non-list hits leave
    it and lead the parked tail. The result is never longer than `top_k`.
    """
    served = list(served)
    tail = list(tail)
    if top_k <= 0:
        return served, tail
    served_ids = {id(hit) for hit in served}
    extra = [hit for hit in _unique_list_hits(pool) if id(hit) not in served_ids]
    if not extra:
        return served, tail
    need = len(served) + len(extra) - top_k
    drop: set[int] = set()
    if need > 0:
        for hit in reversed(served):
            if need <= 0:
                break
            if not _is_list(hit):
                drop.add(id(hit))
                need -= 1
    kept = [hit for hit in served if id(hit) not in drop]
    dropped = [hit for hit in served if id(hit) in drop]
    out = (kept + extra)[:top_k]
    out_ids = {id(hit) for hit in out}
    parked = [hit for hit in dropped if id(hit) not in out_ids]
    new_tail = [hit for hit in tail if id(hit) not in out_ids]
    return out, parked + new_tail


def place_list_hits(ranked: list[Any], window: int) -> tuple[list[Any], int]:
    """Move list hits that sit past `window` to its edge, and widen the window by them.

    The head stays as it is, a list hit already inside it included. A hit pulled
    in is unmeasured: the similarity cut must not drop the row seating just added,
    and must not treat an item cosine as the best cosine to the question.
    """
    if window < 0:
        window = 0
    head, tail = list(ranked[:window]), list(ranked[window:])
    pull = [hit for hit in tail if _is_list(hit)]
    if not pull:
        return list(ranked), window
    pull.sort(key=_ord)
    rest = [hit for hit in tail if not _is_list(hit)]
    for hit in pull:
        hit._unmeasured = True
    return head + pull + rest, window + len(pull)


def _pieces(tail: str) -> list[str]:
    raw = [part.strip(" .") for part in tail.strip().rstrip("?.!").split(",")]
    raw = [part for part in raw if part]
    if not raw:
        return []
    lead = _LEADING_AND.match(raw[-1])
    if lead:
        raw[-1] = lead.group(1).strip(" .")
    else:
        cut = _split_last(raw[-1])
        if len(cut) == 2:
            raw = raw[:-1] + cut
    return [part.strip(" .") for part in raw if part.strip(" .")]


def _split_last(piece: str) -> list[str]:
    found = list(_CONJUNCTION.finditer(piece))
    if not found:
        return [piece]
    cut = found[-1]
    return [piece[: cut.start()].strip(" ."), piece[cut.end() :].strip(" .")]


def _ok(item: str) -> bool:
    words = _WORD.findall(item)
    if not words or len(words) > _MAX_WORDS:
        return False
    if any(word.casefold() in _VERBS for word in words):
        return False
    return bool(_item_phrase(item))


def _queries(subject: str, items: list[str]) -> list[tuple[str, str]]:
    stem = " ".join(word for word in _WORD.findall(subject) if word.casefold() not in _STOP)
    stem = " ".join(stem.split()[-_SUBJECT_WORDS:])
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in items[:MAX_ITEMS]:
        phrase = _item_phrase(item)
        query = f"{stem} {phrase}".strip()
        key = query.casefold()
        if not query or key in seen:
            continue
        seen.add(key)
        out.append((item, query))
    return out if len(out) >= 2 else []


def _item_phrase(item: str) -> str:
    return " ".join(word for word in _WORD.findall(item) if word.casefold() not in _ARTICLES)


def _is_list(hit: Any) -> bool:
    return bool(getattr(hit, "_list_item", False))


def _ord(hit: Any) -> int:
    return int(getattr(hit, "_list_ord", 0) or 0)


def _pinned(hit: Any) -> bool:
    comps = getattr(hit, "score_components", None) or {}
    return bool(comps.get("identifier_match") or comps.get("named_match"))


def _unique_list_hits(pool: list[Any]) -> list[Any]:
    seen: set[int] = set()
    ordered: list[Any] = []
    for hit in sorted((hit for hit in pool if _is_list(hit)), key=_ord):
        if id(hit) in seen:
            continue
        seen.add(id(hit))
        ordered.append(hit)
    return ordered


def _cap_below(hit: Any, pool: list[Any], ordinal: int) -> None:
    floor = min((float(getattr(row, "rank_score", 0.0) or 0.0) for row in pool), default=0.0)
    _set_score(hit, floor - 0.001 * (ordinal + 1))


def _set_score(hit: Any, score: float) -> None:
    hit.rank_score = score
    comps = dict(getattr(hit, "score_components", None) or {})
    comps["rank_score"] = score
    comps["rank_score_raw"] = score
    hit.score_components = comps
