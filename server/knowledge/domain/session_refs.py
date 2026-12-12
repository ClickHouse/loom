"""Past-session turns as session search serves them: the turn reference an agent copies to
read around a hit, the excerpt centred on the match, who said it, and the fusion of the
words and meaning legs. Pure: `server.knowledge.app.session_search` reads the rows.

A ref is `session:<id>#<n>`: the session id, label-escaped, and the turn's 1-based place in
the session. The id is a conversation's `thread_id`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import unquote

from server.core.naming import named
from server.memory.domain.context_layout import label_part
from server.memory.domain.trust import subject_of

REF_PREFIX = "session:"
MAX_SESSION_ID = 256  # not a setting: a ref longer than any stored session id is malformed
# Reciprocal-rank fusion constant: score = weight / (rank + RRF_K), ranks from 1.
RRF_K = 60.0
NO_SESSION = '"-" means no session; there is no session to read or delete'

Source = Literal["conversation", "evidence"]
Match = Literal["lexical", "semantic", "both"]
Said = Literal["user", "assistant"]
# A word character at a phrase's end gets a word boundary there; RE2's \b is ASCII only.
_WORD_CHAR = re.compile(r"[0-9A-Za-z_]")


@dataclass(frozen=True, slots=True)
class SessionRef:
    session_id: str
    turn: int


def format_ref(session_id: str, turn: int) -> str:
    return f"{REF_PREFIX}{label_part(session_id)}#{turn}"


def parse_ref(ref: str) -> SessionRef:
    """The session and turn `ref` names. Raises ValueError for anything `format_ref` cannot
    produce, and for a session id that names no session ('' or '-')."""
    text = ref.strip()
    if not text.startswith(REF_PREFIX):
        raise ValueError("ref must start with session:")
    # The last '#': a session id may hold one, the turn number never does.
    body, sep, turn = text[len(REF_PREFIX) :].rpartition("#")
    if not sep or not body or not turn.isdigit() or int(turn) < 1:
        raise ValueError("ref must end with #<turn>, a number from 1")
    # label_part escapes every '%', so unquote is its exact inverse.
    session_id = unquote(body)
    if len(session_id) > MAX_SESSION_ID:
        raise ValueError("session id too long")
    if named(session_id) is None:
        raise ValueError(NO_SESSION)
    return SessionRef(session_id, int(turn))


@dataclass(frozen=True, slots=True)
class SessionHit:
    """One turn a session search found. The ranking statements fill the keys, the score and
    the writer; the turn number, the text and the excerpt come with the page's own read, and
    the title and `by` label last."""

    namespace: str
    session_id: str
    # A conversation row's msg_id; '' for evidence.
    msg_id: str
    # cityHash64 of a conversation turn's text: two agents may number different turns
    # alike. None for a meaning hit, which the embeddings key by (thread_id, msg_id) alone.
    content_hash: int | None
    said: Said
    ts: datetime
    writer: str
    source: Source
    match: Match
    score: float = 0.0
    turn: int = 0
    content: str = ""
    excerpt: str = ""
    title: str = ""
    by: str = ""

    @property
    def turn_id(self) -> tuple[str, str, str, str]:
        """The turn as both legs name it: (source, namespace, session, msg_id)."""
        return (self.source, self.namespace, self.session_id, self.msg_id)

    @property
    def key(self) -> tuple[str, str, str, str, int | None]:
        """The turn as the words leg names it, its text's hash included."""
        return (*self.turn_id, self.content_hash)

    @property
    def ref(self) -> str:
        return format_ref(self.session_id, self.turn)


def phrase_pattern(phrase: str) -> str:
    """The RE2 pattern a turn's lower-cased text matches when it holds `phrase`: its words
    in order with any whitespace between them, and a word boundary at an end that is a
    word character, so `reset` is not found inside `preset`. '' for a blank phrase."""
    words = phrase.lower().split()
    if not words:
        return ""
    body = r"\s+".join(re.escape(w) for w in words)
    head = r"\b" if _WORD_CHAR.match(words[0][0]) else ""
    tail = r"\b" if _WORD_CHAR.match(words[-1][-1]) else ""
    return head + body + tail


def rrf[K: Hashable](ranked: Sequence[tuple[Sequence[K], float]]) -> dict[K, float]:
    """Weighted reciprocal-rank fusion of ranked key lists: each key scores the sum over
    the lists that hold it of weight / (rank + RRF_K), rank from 1."""
    scores: dict[K, float] = {}
    for keys, weight in ranked:
        for rank, key in enumerate(keys, start=1):
            scores[key] = scores.get(key, 0.0) + weight / (rank + RRF_K)
    return scores


def excerpt(content: str, needles: Sequence[str], chars: int) -> str:
    """`chars` characters of `content` centred on the first case-insensitive match of a
    needle (the phrase first, then the query's words in query order), or its head when none
    matches (a meaning hit). Whitespace runs print as one space; a cut end gets '…'."""
    text = " ".join(content.split())
    if len(text) <= chars:
        return text
    start = 0
    for needle in needles:
        words = " ".join(needle.split())
        found = re.search(re.escape(words), text, re.IGNORECASE) if words else None
        if found:
            centre = (found.start() + found.end()) // 2
            start = max(0, min(centre - chars // 2, len(text) - chars))
            break
    end = start + chars
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def by_label(writer: str, mine: Collection[str], *, own: bool, creators: Mapping[str, str]) -> str:
    """Who said a turn, as a hit shows it. '' when the writer is in the caller's writer list
    `mine`, and for a turn with no writer in an own namespace (written before writers were
    recorded, so the owner's). 'unknown' for a turn with no writer elsewhere.
    '<creator>(token)' for another person's token that reads as its creator (`creators`,
    from `token_creators`), so a teammate's token reads as that teammate. Otherwise the
    writer's subject. Label-escaped."""
    if writer in mine or (not writer and own):
        return ""
    if not writer:
        return "unknown"
    if creator := creators.get(writer):
        return label_part(f"{creator}(token)")
    return label_part(subject_of(writer) or writer)
