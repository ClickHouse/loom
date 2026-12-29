"""The glossary leg of a content search, its parts that touch no store: the names a matched
governed definition adds to the lexical leg, scored as the words of the definition's term
(docs/architecture/content-shards.md#the-glossary-leg).

A query that names a definition by one of its names is scored as though it named the term:
the term's words take the place of the name the query holds, each occurrence of another name
in a passage counts as one occurrence of each of the term's words, and a word's document
frequency counts the passages that hold the word or another name. A passage that says only
another name then scores as it would had it said the term. A passage that holds none of the
query's own words was found by the names alone: it is glossary-only.

Pure: no I/O."""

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
    """A search's names from one governed definition, each name as its words' term ids.

    `words`: the words every other name scores as, the term's. `names`: every name but the
    term, the query's own among them: one occurrence of each is one of each of `words`.
    `found`: the names the query does not hold, a whole one of which a glossary-only passage
    must hold, as written in `labels`. `plain`: the query's own terms. `scored`: the terms
    the lexical leg scores, the query's with the words of the names it holds replaced by
    `words`."""

    words: tuple[int, ...]
    names: tuple[tuple[int, ...], ...]
    found: tuple[tuple[int, ...], ...]
    labels: tuple[str, ...]
    plain: tuple[int, ...]
    scored: tuple[int, ...]

    def terms(self) -> list[int]:
        """Every term the leg reads: the scored ones, then the names' words."""
        named = (t for name in (*self.names, *self.found) for t in name)
        return list(dict.fromkeys([*self.scored, *named]))

    def occurrences(self, tf: Callable[[int], int]) -> int:
        """The names' occurrences in a passage whose count of each term is `tf`: a name of
        several words counts as often as its rarest word, as postings hold no positions."""
        return sum(min(tf(t) for t in name) for name in self.names)

    def only(self, tf: Callable[[int], int]) -> bool:
        """Whether a passage whose count of each term is `tf` holds none of the query's own
        terms: the names alone found it."""
        return not any(tf(t) for t in self.plain)

    def holds_found(self, tf: Callable[[int], int]) -> bool:
        """Whether a passage whose count of each term is `tf` holds every word of a name the
        query does not hold."""
        return any(all(tf(t) for t in name) for name in self.found)


def synonyms(
    query: str, kept: Sequence[str], held: Sequence[str], found: Sequence[str]
) -> Synonyms | None:
    """The leg's names for `query` from a definition whose names every compared namespace
    keeps are `kept`, in its order: `held`, those of them the query holds, and `found`, the
    others the search looks for. The name the others score as is the first of `kept` a
    posting can hold, the term unless it is too short to index or a later definition took
    it. None when no name of `found` has a word a posting can hold, as no passage can then
    be found through the names."""
    plain = name_terms(query)
    looked = [(n, terms) for n in found if (terms := name_terms(n))]
    scored_as = next((n for n in kept if name_terms(n)), None)
    if not looked or scored_as is None:
        return None
    words = name_terms(scored_as)
    names = [t for n in [*held, *found] if (t := name_terms(n)) and t != words]
    held_words = {t for n in held for t in name_terms(n)}
    scored = [t for t in plain if t not in held_words] + list(words)
    return Synonyms(
        words,
        tuple(dict.fromkeys(names)),
        tuple(t for _, t in looked),
        tuple(n for n, _ in looked),
        plain,
        tuple(dict.fromkeys(scored)),
    )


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
