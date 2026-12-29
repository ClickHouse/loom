"""The glossary leg of a content search, its parts that touch no store: a matched governed
definition's other names, scored as the words of its term
(docs/architecture/content-shards.md#the-glossary-leg). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

from server.core import bm25
from server.knowledge.domain.content_postings import ScopeStats, Summed, term_id


def name_terms(text: str) -> tuple[int, ...]:
    """The term ids of `text`'s words a posting holds, in order, each once."""
    return tuple(term_id(t) for t in bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN))


@dataclass(frozen=True)
class Synonyms:
    """A search's names from one governed definition, each as its words' term ids.

    `words`: the term's words, which the other names score as. `names`: the names whose
    occurrences add to `words`. `sought`: the names the query does not hold, each with its
    words, one of which a glossary-only passage must hold whole. `plain`: the query's own
    terms. `scored`: the terms the lexical leg scores."""

    words: tuple[int, ...]
    names: tuple[tuple[int, ...], ...]
    sought: tuple[tuple[str, tuple[int, ...]], ...]
    plain: tuple[int, ...]
    scored: tuple[int, ...]

    def terms(self) -> list[int]:
        """Every term the leg reads: the scored ones, then the names' words."""
        named = (t for name in (*self.names, *self.sought_terms()) for t in name)
        return list(dict.fromkeys([*self.scored, *named]))

    def sought_terms(self) -> list[tuple[int, ...]]:
        """The sought names' words."""
        return [terms for _, terms in self.sought]

    def occurrences(self, tf: Callable[[int], int]) -> int:
        """The names' occurrences in a passage whose count of each term is `tf`: a name of
        several words counts as often as its rarest word, as postings hold no positions."""
        return sum(min(tf(t) for t in name) for name in self.names)

    def only(self, tf: Callable[[int], int]) -> bool:
        """Whether a passage whose count of each term is `tf` holds none of the query's own
        terms: the names alone found it."""
        return not any(tf(t) for t in self.plain)

    def holds_sought(self, tf: Callable[[int], int]) -> bool:
        """Whether a passage whose count of each term is `tf` holds every word of a sought
        name."""
        return any(all(tf(t) for t in name) for name in self.sought_terms())


def synonyms(
    query: str, kept: Sequence[str], held: Sequence[str], sought: Sequence[str]
) -> Synonyms | None:
    """The leg's names for `query` from a definition whose names are `kept`, in its order:
    `held`, those the query holds, and `sought`, the others the search looks for, each with
    a word a posting can hold (`glossary_search.other_names`). The others score as the first
    of `kept` a posting can hold, the term unless it is too short to index. None when
    nothing is sought."""
    scored_as = next((n for n in kept if name_terms(n)), None)
    if not sought or scored_as is None:
        return None
    words = name_terms(scored_as)
    # A name that shares a word with the term adds nothing: that word already counts it,
    # and postings hold no positions to tell the name apart from the term.
    names = [t for n in [*held, *sought] if (t := name_terms(n)) and set(words).isdisjoint(t)]
    plain = name_terms(query)
    held_words = {t for n in held for t in name_terms(n)}
    scored = [t for t in plain if t not in held_words] + list(words)
    return Synonyms(
        words,
        tuple(_innermost(names)),
        tuple((n, name_terms(n)) for n in sought),
        plain,
        tuple(dict.fromkeys(scored)),
    )


def _innermost(names: Sequence[tuple[int, ...]]) -> list[tuple[int, ...]]:
    """`names` without one that holds every word of another, shorter ones first: a passage
    that says "annual recurring revenue" says "recurring revenue" too, and postings hold no
    positions to count the two apart."""
    kept: list[tuple[int, ...]] = []
    for name in sorted(names, key=len):
        if not any(set(k) <= set(name) for k in kept):
            kept.append(name)
    return kept


def summed(base: Summed, stats: ScopeStats, leg: Synonyms) -> Summed:
    """`base`, the scope's statistics of every term the leg reads, with the IDFs of the
    terms it scores: each of the term's words at a document frequency of the chunks that
    hold it or another name, the word's and each name's added, a name of several words
    counted as its rarest word's; every other scored term as it is."""

    def df(t: int) -> int:
        held = stats.terms.get(t)
        return max(held.chunks, 0) if held is not None else 0

    names = sum(min(df(t) for t in name) for name in leg.names)
    idfs = {
        t: bm25.idf(df(t) + names, base.n) if t in leg.words else base.idfs[t] for t in leg.scored
    }
    return Summed(base.n, base.avgdl, idfs)


def statement_names(names: Sequence[tuple[int, ...]], read: Collection[int]) -> list[list[int]]:
    """`names` as a candidate statement counts them, each by the words of it that the leg
    reads (`read`); a name none of whose words is read is left out."""
    out = [[t for t in name if t in read] for name in names]
    return [name for name in out if name]


__all__ = ["Synonyms", "name_terms", "statement_names", "summed", "synonyms"]
