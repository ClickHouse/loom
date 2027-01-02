"""The subject of a memory sentence, and wording that corrects or undoes it.

The subject is the text before the copula or the changed value: `the cache region`
in `the cache region is osaka`. A correction and an undo name that subject even
when the two sentences embed far apart, so the conflict check can match them
without a second extractor. Pure functions; the write path is `memory.app.conflicts`.
"""

from __future__ import annotations

import json
import re

from server.memory.domain.triples_follow_rows import _COPULA, _tokens

# A leading label is not part of the subject. "correction: the cache region is now
# malmo" states the same subject as "the cache region is osaka".
_LEAD = re.compile(
    r"^(?:(?:correction|update)\s*:\s*|actually\b[,:]?\s+)+",
    re.IGNORECASE,
)
# Wording that replaces the stored value of the subject.
_CORRECTION = re.compile(
    r"(?:^|\b)(?:correction|update)\s*:|\bis now\b|\bno longer\b|\bchanged to\b|\bactually\b",
    re.IGNORECASE,
)
# A writer-marked correction. `is now` is left out: inside a sentence it also
# describes a qualifier the conflict check already weighs on its own.
_EXPLICIT_CORRECTION = re.compile(
    r"(?:^|\b)(?:correction|update)\s*:|\bno longer\b|\bchanged to\b|\bactually\b",
    re.IGNORECASE,
)
# Wording that asks for the value the subject held before the latest change.
# `restore`, `roll back`, and `put ... back` only at the start: a later fact
# that merely contains the word is not an undo. `the way it was` only at the end.
_UNDO = re.compile(
    r"\b(?:undo|revert)\b"
    r"|\bgo back to\b"
    r"|\bundo the\b.+\bchange\b"
    r"|\bit is\b.+\bagain\b"
    r"|\bis\b.+\bagain\b"
    r"|^(?:please\s+)?(?:restore|roll back)\b"
    r"|^(?:please\s+)?put\b.+\bback\b"
    r"|\bthe way it was\s*[.!]?\s*$",
    re.IGNORECASE,
)
_UNDO_LEAD = re.compile(
    r"^(?:please\s+)?"
    r"(?:undo(?:\s+that)?|revert|restore|roll back|go back to)"
    r"(?:\s+what we had)?\s*[,:]?\s*",
    re.IGNORECASE,
)
# "put the cache region back" names the subject between the two words.
_PUT_BACK = re.compile(r"^(?:please\s+)?put\s+(.+?)\s+back\b", re.IGNORECASE)
# "the way it was" is the ask, not the subject.
_WAY_IT_WAS = re.compile(r"\s*\bthe way it was\b\s*", re.IGNORECASE)
# An undo says "that last primary shard change" for the stored "the primary shard".
_LEADING_DETERMINER = frozenset({"that", "the", "last", "previous", "latest"})
_TRAILING_CHANGE = frozenset({"change", "correction", "update", "edit"})
_FOR_SUBJECT = re.compile(r"\bfor\s+(.+)$", re.IGNORECASE)
_AGAIN = re.compile(r"\b(?:it\s+is|is)\s+(.+?)\s+again\b", re.IGNORECASE)
_PRONOUNS = frozenset({"it", "that", "this", "they", "them", "he", "she", "i", "we", "you"})
_ARTICLES = frozenset({"a", "an", "the"})
_SKIPPED_VALUE = frozenset({"now", "again", "longer", "currently"})


def _plain(text: str) -> str:
    """The sentence a stored value states. A JSON string is unwrapped; other JSON stays."""
    raw = text.strip()
    if raw.startswith('"'):
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(loaded, str):
            return loaded
    return raw


def _cut_at(tokens: list[str]) -> int:
    """The first token of the value: a copula, `changed to`, or `no longer`."""
    for i, word in enumerate(tokens):
        if word in _COPULA:
            return i
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if (word == "changed" and nxt == "to") or (word == "no" and nxt == "longer"):
            return i
    return len(tokens)


def subject_phrase(text: str) -> str:
    """The normalized subject of `text`, or "" when it names none.

    A pronoun on its own (`it is osaka`) is not a subject: it matches every peer.
    """
    tokens = _tokens(_LEAD.sub("", _plain(text)).strip())
    head = tokens[: _cut_at(tokens)]
    if not head or all(word in _PRONOUNS or word in _ARTICLES for word in head):
        return ""
    return " ".join(head)


def value_object(text: str) -> str:
    """The normalized value after the subject's copula, or "" when there is none."""
    tokens = _tokens(_LEAD.sub("", _plain(text)).strip())
    cut = _cut_at(tokens)
    if cut >= len(tokens):
        return ""
    # The copula, or the two words of `changed to` / `no longer`, is not the value.
    start = cut + 1
    if tokens[cut] in {"changed", "no"}:
        start = cut + 2
    rest = [word for word in tokens[start:] if word not in _SKIPPED_VALUE]
    return " ".join(rest)


def correction_wording(text: str) -> bool:
    """Whether `text` states a correction of a stored value."""
    return _CORRECTION.search(_plain(text)) is not None


def explicit_correction(text: str) -> bool:
    """Whether `text` is marked as a correction, not only `is now` in a sentence."""
    return _EXPLICIT_CORRECTION.search(_plain(text)) is not None


def undo_wording(text: str) -> bool:
    """Whether `text` asks to restore the value a subject held before."""
    return _UNDO.search(_plain(text)) is not None


def _trimmed(subject: str) -> str:
    """`subject` without a leading determiner or a trailing change-word.

    A single remaining word stays, so a subject that is itself "edit" or
    "change" is kept.
    """
    words = subject.split()
    while len(words) > 1 and words[0] in _LEADING_DETERMINER:
        del words[0]
    while len(words) > 1 and words[-1] in _TRAILING_CHANGE:
        del words[-1]
    return " ".join(words)


def named_subject(text: str) -> str:
    """The subject an undo names, or "" when it only says `that` or `it`."""
    plain = _LEAD.sub("", _plain(text)).strip()
    put = _PUT_BACK.search(plain)
    if put is not None:
        return _trimmed(subject_phrase(put.group(1)))
    rest = _WAY_IT_WAS.sub(" ", _UNDO_LEAD.sub("", plain)).strip()
    named = _FOR_SUBJECT.search(rest)
    if named is not None:
        rest = named.group(1).strip()
    return _trimmed(subject_phrase(rest))


def named_matches(named: str, stored: str) -> bool:
    """Whether `named` (from `named_subject`) is the subject `stored` states.

    Both sides drop a leading determiner and a trailing change-word, so
    "that last primary shard change" matches `the primary shard` and
    `the last primary shard`.
    """
    if not named or not stored:
        return False
    return _trimmed(stored) == _trimmed(named)


def again_value(text: str) -> str:
    """The value in `it is X again` / `is X again`, normalized, or ""."""
    match = _AGAIN.search(_plain(text))
    if match is None:
        return ""
    words = [word for word in _tokens(match.group(1)) if word not in _SKIPPED_VALUE]
    return " ".join(words)


def same_subject(left: str, right: str) -> bool:
    """Both texts state one non-empty subject."""
    subject = subject_phrase(left)
    return bool(subject) and subject == subject_phrase(right)


def value_matches(again: str, stored: str) -> bool:
    """Whether `again` (from `again_value`) is the value `stored` states.

    An empty `again` matches any stored value: the undo named no particular one.
    """
    if not again:
        return True
    if value_object(stored) == again:
        return True
    return again in _tokens(_plain(stored))
