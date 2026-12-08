"""Recall echoes: an extracted fact that only repeats a memory key the session was served."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any

# A fact that names a memory key of the namespace is the
# assistant recalling that memory, not something the session learned. A recall
# turn's answer ("You live in Ujjain, saved in Loom as `where_i_live`") extracted
# as `user_home_location` would outrank the key it restated and keep answering
# the old value after the key was edited.
_KEY_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]*(?:[_:][A-Za-z0-9]+)+)(?![A-Za-z0-9_])"
)


def key_tokens(text: str) -> list[str]:
    """Identifier-shaped tokens of `text` — a word with an underscore or colon
    joint, six or more characters — the shape a memory key has in prose."""
    out: list[str] = []
    for m in _KEY_TOKEN_RE.finditer(str(text or "")):
        tok = m.group(1)
        if len(tok) >= 6 and tok not in out:
            out.append(tok)
    return out[:32]


# Words a key carries that say nothing about its subject: `user_coffee_type`
# and `coffee_type` are the same key to a reader.
_GENERIC_KEY_WORDS = frozenset({"user", "users", "my", "the", "a", "an", "of", "is", "s", "info"})


def key_words(key: str) -> set[str]:
    """The subject words of a memory key: split on the joints, generic words
    dropped — `user_coffee_type` → {coffee, type}."""
    words = re.split(r"[_:./\-]+", str(key or "").lower())
    return {w for w in words if w and w not in _GENERIC_KEY_WORDS}


def _words(text: str) -> list[str]:
    """The words of `text`, in any script, lowercased."""
    return re.findall(r"[^\W_]+", text.lower())


def same_subject(facts: list[dict[str, Any]], keys: Collection[str]) -> list[str]:
    """Those of `keys` whose subject words are exactly those of some fact's key, the
    fact's own key aside: the keys whose served value `recall_echoes` compares."""
    subjects = [(own, key_words(own)) for f in facts if (own := str(f.get("key") or ""))]
    return [
        k
        for k in keys
        if (words := key_words(k)) and any(own != k and w == words for own, w in subjects)
    ]


def _restates(value: str, stored: str, key: str) -> bool:
    """Whether `value` says `stored` and nothing more: the stored value's words as one
    run, with only the words of `key` and words that say nothing of a subject around it."""
    said, was = _words(value), _words(stored)
    filler = _GENERIC_KEY_WORDS | set(_words(key))
    n = len(was)
    return n > 0 and any(
        said[i : i + n] == was and all(w in filler for w in said[:i] + said[i + n :])
        for i in range(len(said) - n + 1)
    )


# A fact with a validity window says when its claim holds, which a value comparison
# does not see.
_DATED = ("valid_at", "valid_to", "foresight")


def recall_echoes(
    facts: list[dict[str, Any]],
    existing: Collection[str],
    *,
    served: Mapping[str, str] | None = None,
) -> list[int]:
    """Indices of `facts` that echo a recall. `existing` are the live keys the session
    named or was served. A fact is an echo when its value names one of them, or when
    its key has the subject words of a key in `served` and no other and its value is
    that key's served value and nothing more: `user_coffee_type` = "User's coffee type
    is espresso." after `coffee_type` = "espresso" was served. Anything the value adds
    or changes ("User drinks espresso with oat milk", "switched to filter coffee") is
    a claim of its own and is kept; so are a key that adds a word
    (`user_mom_coffee_type`) and a fact with a validity window. A fact that IS the key
    is a rewrite, not an echo, and is kept."""
    hits: list[int] = []
    for i, fact in enumerate(facts):
        own = str(fact.get("key") or "")
        value = str(fact.get("value") or "")
        if any(t in existing and t != own for t in key_tokens(value)):
            hits.append(i)
            continue
        words = key_words(own)
        if not words or any(fact.get(k) for k in _DATED):
            continue
        if any(
            k != own and key_words(k) == words and _restates(value, stored, own)
            for k, stored in (served or {}).items()
        ):
            hits.append(i)
    return hits
