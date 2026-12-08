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


def _plain(text: object) -> str:
    """The words of `text`, lowercased and single-spaced."""
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def recall_echoes(
    facts: list[dict[str, Any]],
    existing: Mapping[str, Collection[str]],
    *,
    recalled_keys: Collection[str] = (),
) -> list[int]:
    """Indices of `facts` that echo a recall. `existing` maps each live key the
    session named or was served to its stored values. A fact is an echo when
    its value names one of those keys, or when its key has the subject words
    of a key in `recalled_keys` and no other and its value states a value
    stored under that key: `user_coffee_type` = "User's coffee type is
    Espresso." after `coffee_type` = "espresso" was served. The same key words
    over another value are a change ("switched to filter coffee") and are
    kept; so is a key that adds a word (`user_mom_coffee_type`). A fact that
    IS the key is a rewrite, not an echo, and is kept."""
    hits: list[int] = []
    for i, fact in enumerate(facts):
        own = str(fact.get("key") or "")
        value = str(fact.get("value") or "")
        if any(t in existing and t != own for t in key_tokens(value)):
            hits.append(i)
            continue
        words = key_words(own)
        said = f" {_plain(value)} "
        for k in recalled_keys:
            if k == own or not words or key_words(k) != words:
                continue
            if any((v := _plain(stored)) and f" {v} " in said for stored in existing.get(k, ())):
                hits.append(i)
                break
    return hits
