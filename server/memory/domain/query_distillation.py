"""Bound long coding-task retrieval inputs without changing the caller's question."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from server.core import bm25
from server.memory.domain.lemmatize import lemma_tokens

# A compact input leaves room for a local embedder's query prefix and date suffix.
# The provider's own token counter/fitting remains the final authority.
MAX_TERMS = 32
_MAX_EMBED_BYTES = 384
_MAX_CANDIDATES = 64
_MIN_CHARS = 120
_MIN_WORDS = 25
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_ITEM = re.compile(
    r"`[^`\n]{1,100}`|\"[^\"\n]{1,80}\"|(?<!\w)'[^'\n]{1,80}'(?!\w)|--[\w-]+|[\w./\\:-]+"
)
_STOPWORDS = frozenset(
    """a an the and or of to in for on at by with as is are was were be been being
    it its this that these those you your we our i me my they their them all some
    any each which who what where when how please make sure follow instruction
    instructions before begin review requirement requirements existing work ensure
    result results correct provide explanation explain check checks pass want need
    should would could can also then after first next task tasks do does done
    complete completed project fix change changes implementation implement""".split()
)


@dataclass(frozen=True)
class DistilledQuery:
    original: str
    terms: tuple[str, ...] = ()
    anchors: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return bool(self.terms)

    @property
    def lexical_text(self) -> str:
        return " ".join(self.terms) if self.active else self.original

    @property
    def embed_text(self) -> str:
        if not self.active:
            return self.original
        indices = list(range(len(self.terms)))
        if len(" ".join(self.anchors).encode("utf-8")) > _MAX_EMBED_BYTES:
            # Earlier paths can fill the byte budget before the concrete
            # failure at the tail. Allocate space to both ends first, then
            # emit the retained terms in their original order.
            head, tail = 0, len(self.anchors) - 1
            anchor_order: list[int] = []
            while head <= tail:
                anchor_order.append(tail)
                tail -= 1
                if head <= tail:
                    anchor_order.append(head)
                    head += 1
            indices = anchor_order + indices[len(self.anchors) :]
        selected: list[int] = []
        used = 0
        for i in indices:
            size = len(self.terms[i].encode("utf-8")) + bool(selected)
            if used + size <= _MAX_EMBED_BYTES:
                selected.append(i)
                used += size
        return " ".join(self.terms[i] for i in sorted(selected)) or self.original

    def score_tokens(self) -> list[str]:
        """Token overlap keeps exact code anchors as well as ordinary lemmas."""
        if not self.active:
            return lemma_tokens(self.original)
        exact = [a.casefold() for a in self.anchors]
        tokens = lemma_tokens(self.lexical_text) or bm25.query_tokens(
            self.lexical_text, min_len=bm25.MIN_TERM_LEN
        )
        return list(dict.fromkeys([*exact, *tokens]))[:MAX_TERMS]

    def anchor_tokens(self) -> frozenset[str]:
        """The forms the term-frequency roll-up can actually index."""
        text = " ".join(self.anchors)
        return frozenset(
            [
                *bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN),
                *bm25.floor_tokens(lemma_tokens(text)),
            ]
        )


def _anchor(item: str) -> str | None:
    if item.startswith(("`", '"', "'")) and len(item) >= 3:
        return item[1:-1].strip()
    text = item.strip(".:/-")
    if not text:
        return None
    if item.startswith("--"):
        return item.rstrip(".")
    if (
        "/" in text
        or "\\" in text
        or "::" in text
        or "." in text
        or "_" in text
        or (any(c.islower() for c in text) and any(c.isupper() for c in text[1:]))
        or text.endswith(("Error", "Exception"))
    ):
        return item.rstrip(".:")
    return None


def distill_query(text: str, *, min_words: int = _MIN_WORDS) -> DistilledQuery:
    if min_words <= 0 or len(text) <= _MIN_CHARS:
        return DistilledQuery(text)
    words = _WORD.findall(text)
    if len(words) <= min_words:
        return DistilledQuery(text)

    anchors: dict[str, str] = {}
    for match in _ITEM.finditer(text):
        if (value := _anchor(match.group())) and len(value.encode("utf-8")) <= 120:
            anchors.setdefault(value.casefold(), value)

    # Both ends matter: instructions often put the concrete failure last.
    values = list(anchors.values())
    if len(values) > MAX_TERMS:
        values = values[: MAX_TERMS // 2] + values[-(MAX_TERMS // 2) :]
    in_anchors = {w.casefold() for anchor in values for w in _WORD.findall(anchor)}
    content: dict[str, str] = {}
    counts = Counter(w.casefold() for w in words)
    for word in words:
        folded = word.casefold()
        if (
            len(word) >= 2
            and len(word.encode("utf-8")) <= 120
            and folded not in _STOPWORDS
            and folded not in in_anchors
        ):
            content.setdefault(folded, word)
    # Prefer distinctive terms within the prompt, then preserve first-seen
    # order among ties; BM25 later uses real corpus IDFs for the final cap.
    ranked = sorted(content, key=lambda w: counts[w])
    terms = [*values, *(content[w] for w in ranked)][:_MAX_CANDIDATES]
    if not terms:
        # A prompt of boilerplate only still needs a nonempty search input.
        terms = list(dict.fromkeys(w for w in words if len(w.encode("utf-8")) <= 120))[:MAX_TERMS]
    return DistilledQuery(text, tuple(terms), tuple(values))


def cap_bm25_terms(
    query: DistilledQuery, tokens: list[str], idfs: list[float]
) -> tuple[list[str], list[float]]:
    """Keep the indexed anchor forms, then the highest-IDF remaining terms."""
    if not query.active or len(tokens) <= MAX_TERMS or (idfs and len(tokens) != len(idfs)):
        return tokens, idfs
    anchors = query.anchor_tokens()
    rank = sorted(
        range(len(tokens)), key=lambda i: (tokens[i] not in anchors, -idfs[i] if idfs else 0.0, i)
    )
    keep = set(rank[:MAX_TERMS])
    return (
        [t for i, t in enumerate(tokens) if i in keep],
        [v for i, v in enumerate(idfs) if i in keep],
    )
