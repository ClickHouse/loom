"""Query-aware passage trimming for verbatim chunks.

A chunk that fits the context budget is returned unchanged. A longer chunk
is cut on speaker-turn or blank-line boundaries, and a label line stays on
the record it names. A record with no boundary inside it stays whole: the
cut is a record or a blank line.

Pure string ops, no LLM or embedding (hot read path). Speaker markers stay
on their text.
"""

from __future__ import annotations

import re

_CHARS_PER_TOKEN = 4

# The marker of a turn's speaker, matched in any case. A timestamped turn
# (`[role @ stamp]`) is a record too. The untimed form is what other readers
# match, so this pattern stays the role alone.
SPEAKER_TAG = r"\[(?:user|assistant|system|tool|function)\]"
_TIMED_TAG = r"\[[^\[\]\n]+ @ \d{4}-\d{2}-\d{2} \d{2}:\d{2}\]"
_TURN_TAG = rf"(?:{SPEAKER_TAG}|{_TIMED_TAG})"
# Splits before each speaker marker; lookahead keeps the tag with its turn.
_TURN_EDGE = re.compile(rf"(?={_TURN_TAG})", re.IGNORECASE)
_TURN_HEAD = re.compile(rf"\s*({_TURN_TAG})", re.IGNORECASE)

# A blank line separates records in a passage that has no speaker tags.
_PARA_SPLIT = re.compile(r"\n[^\S\n]*\n")
# A paragraph that is only a label stays with the record above it.
_LABEL_LINE = re.compile(r"(?i)^(?:label|labels|class|category|tag|rating|sentiment)\s*:\s*\S")

# Tokens shorter than this are dropped from overlap scoring (stopword-grade).
_MIN_TOKEN_LEN = 3


def _tokens(s: str) -> set[str]:
    """Lowercased alpha-only tokens, min length 3 — matches the chunk plane's
    density-scoring tokenizer so trim and rank agree on what a query term is."""
    out: set[str] = set()
    cur: list[str] = []
    for c in s.lower():
        if c.isalpha():
            cur.append(c)
        else:
            if len(cur) >= _MIN_TOKEN_LEN:
                out.add("".join(cur))
            cur = []
    if len(cur) >= _MIN_TOKEN_LEN:
        out.add("".join(cur))
    return out


def _est_tokens(s: str) -> int:
    return max(1, len(s) // _CHARS_PER_TOKEN)


def _context_budget() -> int:
    """The context block's token budget. A chunk that fits it stays whole."""
    from server.memory.domain.context_block import DEFAULT_BLOCK_TOKEN_BUDGET

    return DEFAULT_BLOCK_TOKEN_BUDGET


def _split_turns(text: str) -> list[str]:
    """Split a chunk into speaker-prefixed turns, each keeping its marker.

    Leading text before the first marker (a chunk can start mid-turn) is kept
    as its own unit so its content isn't lost.
    """
    parts = [p for p in _TURN_EDGE.split(text) if p.strip()]
    return parts if parts else ([text] if text.strip() else [])


def _marker_prefix(turn: str) -> str:
    """The leading speaker marker of a turn, or "" if none."""
    m = _TURN_HEAD.match(turn)
    return m.group(1) if m else ""


def _score_unit(unit: str, q_tokens: set[str]) -> int:
    """Lexical overlap count between a unit's tokens and the query tokens."""
    if not q_tokens:
        return 0
    return len(_tokens(unit) & q_tokens)


# An enumeration is one unit while it fits the budget. A question about the
# list asks for its items, so a list over the budget is cut between items
# and each item stays whole.
# A line's own leading blanks only: `^\s*` would rescan every blank line below.
_ENUM_LINE_RE = re.compile(r"(?m)^[^\S\n]*(?:\d{1,3}[.)]|[-*\u2022])\s+\S")
_ENUM_MIN_LINES = 3


def is_enumeration(text: str) -> bool:
    """At least `_ENUM_MIN_LINES` lines that start with a list marker."""
    return len(_ENUM_LINE_RE.findall(text or "")) >= _ENUM_MIN_LINES


def _glue_labels(parts: list[str]) -> list[str]:
    """A paragraph that is only a label stays on the record above it."""
    glued: list[str] = []
    for part in parts:
        body = part.strip()
        if not body:
            continue
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        if glued and lines and all(_LABEL_LINE.match(ln) for ln in lines):
            glued[-1] = f"{glued[-1].rstrip()}\n{body}"
        else:
            glued.append(body)
    return glued


def _with_marker(text: str, marker: str) -> str:
    if marker and not _marker_prefix(text):
        return f"{marker} {text}"
    return text


def _paragraphs(text: str) -> list[str]:
    """Blank-line records. A label paragraph is glued to the record above it,
    and a speaker marker on the text is repeated on each record."""
    marker = _marker_prefix(text)
    parts = _glue_labels(_PARA_SPLIT.split(text))
    return [_with_marker(part, marker) for part in parts] or [text]


def _records(text: str, budget: int) -> tuple[list[str], str]:
    """The cut units of a chunk, and the separator that joins a window of them.

    Speaker turns are the records. A turn over the budget that holds blank
    lines is cut there. A passage with no speaker tag is cut on blank lines.
    """
    if _TURN_EDGE.search(text):
        units: list[str] = []
        for turn in _split_turns(text):
            if _est_tokens(turn) > budget and _PARA_SPLIT.search(turn):
                units.extend(_paragraphs(turn))
            else:
                units.append(turn)
        return units, "\n"
    if _PARA_SPLIT.search(text):
        return _paragraphs(text), "\n\n"
    return [text], "\n"


def _enum_items(text: str) -> list[str]:
    """One record per list item. The speaker marker stays on every item."""
    marker = _marker_prefix(text)
    items: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if _ENUM_LINE_RE.match(line) and current:
            items.append("\n".join(current).strip())
            current = [line]
        else:
            current.append(line)
    if current:
        items.append("\n".join(current).strip())
    return [_with_marker(item, marker) for item in items if item]


def _split_oversize_lists(records: list[str], budget: int) -> list[str]:
    """An enumeration over the budget is cut between items, each item whole."""
    out: list[str] = []
    for record in records:
        if _est_tokens(record) > budget and is_enumeration(record):
            items = _enum_items(record)
            out.extend(items if len(items) > 1 else [record])
        else:
            out.append(record)
    return out


def _fit_records(records: list[str], q_tokens: set[str], budget: int, sep: str) -> str:
    """The contiguous records around the best match that fit the budget.

    The best record is kept whole when it alone is over the budget. There is
    no smaller cut inside a record.
    """
    scores = [_score_unit(record, q_tokens) for record in records]
    best = max(range(len(records)), key=lambda i: (scores[i], -i))
    if _est_tokens(records[best]) > budget:
        return records[best].strip()
    lo = hi = best

    def joined(start: int, end: int) -> str:
        return sep.join(records[i].strip() for i in range(start, end))

    while True:
        grew = False
        if lo > 0 and _est_tokens(joined(lo - 1, hi + 1)) <= budget:
            lo -= 1
            grew = True
        if hi + 1 < len(records) and _est_tokens(joined(lo, hi + 2)) <= budget:
            hi += 1
            grew = True
        if not grew:
            break
    return joined(lo, hi + 1)


def trim_chunk_excerpt(
    excerpt: str,
    query_text: str,
    *,
    budget_tokens: int | None = None,
) -> str:
    """Keep a chunk that fits the budget, and otherwise cut it on record boundaries.

    `budget_tokens` defaults to the context budget. Returned unchanged when
    the chunk fits, or when there is no query signal to score against
    (trimming blind risks the answer). A record with no blank line inside it
    stays whole.
    """
    if not excerpt:
        return excerpt
    budget = _context_budget() if budget_tokens is None else max(1, int(budget_tokens))
    if _est_tokens(excerpt) <= budget:
        return excerpt
    q_tokens = _tokens(query_text or "")
    if not q_tokens:
        return excerpt

    records, sep = _records(excerpt, budget)
    records = _split_oversize_lists(records, budget)
    if len(records) <= 1:
        return excerpt
    if max(_score_unit(record, q_tokens) for record in records) == 0:
        return excerpt
    return _fit_records(records, q_tokens, budget, sep)


# --- chunk<->fact / chunk<->chunk near-duplicate detection ------------------


def _content_token_set(s: str) -> set[str]:
    """Token set for containment / Jaccard — set grain ignores word order."""
    return _tokens(s)


def token_set_is_near_duplicate(
    c: set[str],
    k: set[str],
    *,
    containment_threshold: float = 0.9,
    jaccard_threshold: float = 0.8,
) -> bool:
    """`is_near_duplicate` over already-tokenized passages — lets an O(n²)
    dedup pool tokenize each passage once and reuse the set per pairwise call.
    """
    if len(c) < 4 or not k:
        return False
    inter = len(c & k)
    containment = inter / len(c)
    if containment >= containment_threshold:
        return True
    union = len(c) + len(k) - inter
    jaccard = inter / union if union else 0.0
    return jaccard >= jaccard_threshold


def is_near_duplicate(
    candidate: str,
    kept: str,
    *,
    containment_threshold: float = 0.9,
    jaccard_threshold: float = 0.8,
) -> bool:
    """True when `candidate` is substantially the same text as a kept item.

    Conservative — collapses only on containment (candidate's tokens almost a
    subset of kept's) or near-identical Jaccard, so a chunk is never dropped
    when it carries an entity the kept item lacks. Tiny passages (< 4 tokens)
    never dedup: too little signal to distinguish same-evidence from coincidence.
    """
    return token_set_is_near_duplicate(
        _content_token_set(candidate),
        _content_token_set(kept),
        containment_threshold=containment_threshold,
        jaccard_threshold=jaccard_threshold,
    )
