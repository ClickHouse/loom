"""One person's identifiers as a speaker erasure stores and compares them.

The speaker kinds share the turn map's normalizer and key format
(`discussion.normalize_name`, `discussion.speaker_key`), so a stored speaker key hashes in
SQL as `lower(hex(SHA256(concat(key_prefix(org), speaker_key))))`. The hash is salted by
the org and a version string, never by a deployment secret: rotating a secret must not
stop a suppression that already holds hashes (docs/architecture/speaker-erasure.md).
Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from server.knowledge.domain.discussion import normalize_name, speaker_key

# A protocol constant: changing it orphans every stored hash.
PERSON_HASH_VERSION = "loom-person:v1:"
Kind = Literal["email", "slack_id", "name"]
SPEAKER_KINDS: tuple[Kind, ...] = ("email", "slack_id", "name")
MIN_NAME_CHARS = 3  # not a setting: a shorter name matches strangers' words
MAX_NGRAM = 5  # not a setting: a longer name is not looked for in a text
_WORD = re.compile(r"\w+")


def normalize_identifier(kind: Kind, value: str) -> str:
    """`value` as it is hashed: as its speaker key holds it."""
    return speaker_key(kind, value).partition(":")[2]


def key_prefix(org: str) -> str:
    """What precedes a speaker key in the hashed string."""
    return f"{PERSON_HASH_VERSION}{org}:"


def hash_prefix(org: str, kind: Kind) -> str:
    """What precedes a normalized identifier of `kind` in the hashed string."""
    return f"{key_prefix(org)}{kind}:"


def person_hash(org: str, kind: Kind, value: str) -> str:
    """The stored form of one identifier. ValueError for one that normalizes to ''."""
    normalized = normalize_identifier(kind, value)
    if not normalized:
        raise ValueError(f"a {kind} identifier is blank")
    return hashlib.sha256(f"{hash_prefix(org, kind)}{normalized}".encode()).hexdigest()


def name_tokens(value: str) -> tuple[str, ...]:
    """The words of a name: "Ana R." -> ("ana", "r")."""
    return tuple(_WORD.findall(normalize_name(value)))


def local_part_tokens(email: str) -> tuple[str, ...]:
    """The words of an email's local part: "ana.ruiz@acme.com" -> ("ana", "ruiz")."""
    return name_tokens(email.partition("@")[0])


def strong_tokens(tokens: Sequence[str]) -> bool:
    """Whether a token sequence is specific enough to look for in a text: at least
    MIN_NAME_CHARS letters in all, and a single token of at least MIN_NAME_CHARS."""
    letters = sum(sum(c.isalpha() for c in t) for t in tokens)
    if len(tokens) == 1:
        return len(tokens[0]) >= MIN_NAME_CHARS and letters >= MIN_NAME_CHARS
    return bool(tokens) and letters >= MIN_NAME_CHARS


def title_token_sequences(
    names: Iterable[str], emails: Iterable[str]
) -> frozenset[tuple[str, ...]]:
    """Every strong token sequence of the names and the emails' local parts, at most
    MAX_NGRAM tokens long: what a title, a decision or another speaker's turn is searched
    for."""
    found = {name_tokens(n) for n in names} | {local_part_tokens(e) for e in emails}
    return frozenset(t for t in found if 0 < len(t) <= MAX_NGRAM and strong_tokens(t))


def title_token_hash(org: str, tokens: Sequence[str]) -> str:
    """The stored form of one token sequence a title is searched for."""
    return hashlib.sha256(f"{key_prefix(org)}title_token:{' '.join(tokens)}".encode()).hexdigest()


def title_token_hashes(org: str, names: Iterable[str], emails: Iterable[str]) -> frozenset[str]:
    """`title_token_hash` of every sequence `title_token_sequences` answers: what a
    suppression entry stores in place of the person's names."""
    return frozenset(title_token_hash(org, t) for t in title_token_sequences(names, emails))


@dataclass(frozen=True, slots=True)
class HashedNeedles:
    """The token sequences of one person as stored (`title_token_hashes`): a text names
    the person when one of its runs hashes to one of them."""

    org: str
    hashes: frozenset[str]


type Needles = frozenset[tuple[str, ...]] | HashedNeedles


def run_hashes(org: str, text: str) -> frozenset[str]:
    """`title_token_hash` of every run of 1 to MAX_NGRAM words of `text`: what a title is
    indexed by when many people's hashed names are looked for in it at once."""
    words = [normalize_name(w) for w in _WORD.findall(text)]
    return frozenset(
        title_token_hash(org, words[i : i + n])
        for i in range(len(words))
        for n in range(1, min(MAX_NGRAM, len(words) - i) + 1)
    )


def _hashed_run(text: str, needles: HashedNeedles) -> str | None:
    words = [(m.start(), m.end(), normalize_name(m.group())) for m in _WORD.finditer(text)]
    for i, (start, _end, _w) in enumerate(words):
        for n in range(1, min(MAX_NGRAM, len(words) - i) + 1):
            run = tuple(w[2] for w in words[i : i + n])
            if title_token_hash(needles.org, run) in needles.hashes:
                return text[start : words[i + n - 1][1]]
    return None


def text_names_person(text: str, needles: Needles) -> str | None:
    """The first run of 1 to MAX_NGRAM words of `text` that `needles` holds
    (`title_token_sequences`, or their hashes), as written in `text`; None when none
    does."""
    if not text:
        return None
    if isinstance(needles, HashedNeedles):
        return _hashed_run(text, needles) if needles.hashes else None
    if not needles:
        return None
    # Only a run that starts with a needle's first word, and is no longer than the
    # longest needle, is built.
    firsts = {t[0] for t in needles}
    longest = max(map(len, needles))
    words = [(m.start(), m.end(), normalize_name(m.group())) for m in _WORD.finditer(text)]
    for i, (start, _end, first) in enumerate(words):
        if first not in firsts:
            continue
        for n in range(1, min(longest, len(words) - i) + 1):
            if tuple(w[2] for w in words[i : i + n]) in needles:
                return text[start : words[i + n - 1][1]]
    return None


__all__ = [
    "MAX_NGRAM",
    "MIN_NAME_CHARS",
    "PERSON_HASH_VERSION",
    "SPEAKER_KINDS",
    "HashedNeedles",
    "Kind",
    "Needles",
    "hash_prefix",
    "key_prefix",
    "local_part_tokens",
    "name_tokens",
    "normalize_identifier",
    "normalize_name",
    "person_hash",
    "run_hashes",
    "strong_tokens",
    "text_names_person",
    "title_token_hash",
    "title_token_hashes",
    "title_token_sequences",
]
