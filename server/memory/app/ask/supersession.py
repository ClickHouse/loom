"""Which pool rows are current: superseded and templated-conflict rows leave
the synthesis pool, the chunk and summary sentences that restate them are
masked."""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import replace
from itertools import groupby, pairwise
from typing import Any, NamedTuple

from server.memory.app.ask.identity import memory_identity_where
from server.memory.domain.definitions import joined_chars, unspaced
from server.memory.domain.excerpt import readable_json
from server.memory.domain.passage_trim import SPEAKER_TAG
from server.observability import degradations

logger = logging.getLogger(__name__)


# A superseded fact row is not current, and neither is the sentence in a
# verbatim chunk or a session summary that restated it. The search checks a
# summary against its source rows at read time and a chunk against the one
# row it names as its parent, so a chunk still restates the other rows of its
# session, and either restates the older of two active rows that disagree. The
# reader line carries no state, and on questions over updated facts every one
# of twelve single-hop misses answered the retired value from one of the three.
_STALE_STOP = frozenset(
    "the a an of in on at to for with by as is are was were be been and or it its this "
    "that these those his her their he she they user users has have had from into".split()
)


_KEY_TAG_RE = re.compile(r"\s*\(#[^)]*\)\s*$")


def _statement_text(text: str) -> str:
    """A fact excerpt on the ask path reads `"<statement>" (#<key>)`; the key
    tag is a citation, not part of the statement, and its tokens would make
    two values look alike (`(#capital_france)` / `(#capital_france_harare)`)."""
    return _KEY_TAG_RE.sub("", text or "").strip().strip('"').strip()


def _folded(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _word_kind(c: str) -> str:
    """The kind of word the character `c` is part of, "" for none."""
    if not c[0].isalnum():
        return ""
    return "unspaced" if unspaced(c[0]) else "spaced"


def _stale_tokens(text: str) -> set[str]:
    """The words a statement is compared by, in any script. A script written
    without spaces shows no words, so its text reads as its pairs of
    neighbouring characters. A vowel sign is part of its letter and adds
    nothing to the length of a word."""
    words: set[str] = set()
    for kind, run in groupby(joined_chars(_folded(_statement_text(text))), key=_word_kind):
        if kind == "unspaced":
            words.update(a + b for a, b in pairwise(run))
        elif kind:
            chars = list(run)
            word = "".join(chars)
            if word not in _STALE_STOP and (len(chars) >= 3 or word.isdigit()):
                words.add(word)
    return words


def _with_excerpt(h: Any, text: str) -> Any:
    """A copy of the hit with a new excerpt: a pydantic wire hit, a frozen
    dataclass, or any object with a __dict__ (tests)."""
    copier = getattr(h, "model_copy", None)
    if callable(copier):
        return copier(update={"content_excerpt": text})
    try:
        return replace(h, content_excerpt=text)
    except Exception:  # noqa: BLE001 — not a dataclass
        import copy as _copy

        c = _copy.copy(h)
        try:
            c.content_excerpt = text
        except Exception:  # noqa: BLE001 — immutable; leave as it was
            return h
        return c


async def superseded_rows_for_pool(
    search_input: Any, hits: list[Any], *, limit: int = 200
) -> list[Any]:
    """The retired rows behind the pool's fact rows: the
    successor is what ranks and the retired row rarely reaches the top ten,
    so the mask cannot wait for it. A retired row is found by the successor's
    key (same-key supersession) or by its `superseded_by` link to a pool row
    (the judge's cross-key supersession). One FINAL read; fails open."""
    # Only a chunk or a summary can restate a retired value; a fact-only
    # window needs no mask and costs no read.
    if not any(str(getattr(h, "source", "") or "") in ("chunk", "summary") for h in hits):
        return []
    keys = sorted(
        {
            str(getattr(h, "memory_key", "") or "")
            for h in hits
            if str(getattr(h, "source", "fact") or "fact") == "fact"
            and str(getattr(h, "memory_key", "") or "")
        }
    )
    # The successor subquery reads under the same identity as the retired row.
    if not keys:
        return []
    identity = await memory_identity_where(search_input, alias="m")
    successor = await memory_identity_where(search_input)
    if identity is None or successor is None:
        return []
    where, params = identity
    inner = successor[0]
    try:
        from server.core.ch import get_client

        ch = get_client()
        rows = await ch.query_all(
            f"""
            SELECT m.memory_key AS memory_key, m.value AS value,
                   s.memory_key AS successor_key, s.value AS successor_value
            FROM loom.memory AS m FINAL
            LEFT JOIN (
                SELECT toString(memory_id) AS mid, memory_key, value
                FROM loom.memory FINAL
                WHERE {" AND ".join(inner)}
                  AND memory_key IN {{keys:Array(String)}}
                  AND tombstoned_at IS NULL
                  AND sensitivity != 'high'
            ) AS s ON s.mid = m.superseded_by
            WHERE {" AND ".join(where)}
              AND m.status = 'superseded'
              AND m.tombstoned_at IS NULL
              AND m.sensitivity != 'high'
              AND (m.memory_key IN {{keys:Array(String)}} OR s.mid != '')
            LIMIT {{lim:UInt32}}
            """,
            params={**params, "keys": keys, "lim": int(limit)},
        )
    except Exception as e:  # noqa: BLE001 — a mask read never blocks an answer
        degradations.partial("memory.ask", "supersession_unchecked", e)
        logger.warning("memory.ask superseded-row read failed (open): %s", e)
        return []
    from types import SimpleNamespace

    return [
        SimpleNamespace(
            memory_key=str(r.get("memory_key") or ""),
            content_excerpt=readable_json(str(r.get("value") or "")).strip('"'),
            source="fact",
            status="superseded",
            successor_key=str(r.get("successor_key") or ""),
            successor_text=readable_json(str(r.get("successor_value") or "")).strip('"'),
        )
        for r in rows
    ]


# Two ACTIVE fact rows that state the same single-valued
# attribute with different values — the extractor wrote the update under
# a key the store could not match (`capital_france` beside
# `capital_france_harare`) and the judge did not fold them. The reader
# then sees both and its world-knowledge prior picks. The pool applies the
# store's own newest_wins rule: same template, an attribute noun from the
# single-valued list in the shared tokens, each side a token the other
# lacks → the later-written row stands, the earlier becomes a mask.
_ATTRIBUTE_NOUNS = frozenset(
    "capital ceo chief executive officer author language position citizen citizenship "
    "spouse married marriage president director chairperson head headquarter headquarters "
    "born birthplace religion continent currency employer employed works lives located "
    "role status prime minister chancellor governor mayor coach manager owner nationality "
    "occupation profession official founded founder founders creator created developer "
    "developed city country continent genre music sport associated famous notable known "
    "educated university school died death origin affiliated native speaks state".split()
)


def _ordered_tokens(text: str) -> list[str]:
    return [
        w
        for w in re.findall(r"[a-z0-9]+", _statement_text(text).lower())
        if w not in _STALE_STOP and (len(w) >= 3 or w.isdigit())
    ]


_TEMPLATED_VALUE_MAX = 6


def _write_order(h: Any) -> tuple[str, int]:
    """Write order of a fact row: `created_at` (a date on the wire, so rows
    from one extraction batch tie) then `version`, the row's nanosecond write
    stamp from the ReplacingMergeTree — the store's own newest-wins clock."""
    return (str(getattr(h, "created_at", "") or ""), int(getattr(h, "version", 0) or 0))


def templated_conflict(a_text: str, b_text: str) -> bool:
    """True when two statements are one single-valued attribute of one
    subject with two values: the ordered content tokens agree up to a common
    prefix that names both the attribute (a noun from `_ATTRIBUTE_NOUNS`) and
    the subject (a token that is not such a noun), and the remainders are two
    short, disjoint values. "Hal Needham is a citizen of the USA" and "Robert
    Heinlein is a citizen of the USA" share no prefix; "The CEO of Apple is
    Tim Cook" and "The CEO of Twitter is Bernard Arnault" share only the
    attribute; neither is a conflict. Pure."""
    ta, tb = _ordered_tokens(a_text), _ordered_tokens(b_text)
    if not ta or not tb or ta == tb:
        return False
    p = 0
    while p < len(ta) and p < len(tb) and ta[p] == tb[p]:
        p += 1
    if p < 2:
        return False
    prefix = set(ta[:p])
    if not (prefix & _ATTRIBUTE_NOUNS) or not (prefix - _ATTRIBUTE_NOUNS):
        return False
    s = 0
    while s < len(ta) - p and s < len(tb) - p and ta[len(ta) - 1 - s] == tb[len(tb) - 1 - s]:
        s += 1
    va, vb = ta[p : len(ta) - s], tb[p : len(tb) - s]
    if not va or not vb:
        return False
    if len(va) > _TEMPLATED_VALUE_MAX or len(vb) > _TEMPLATED_VALUE_MAX:
        return False
    return not (set(va) & set(vb))


def resolve_templated_conflicts(hits: list[Any]) -> tuple[list[Any], list[Any]]:
    """(kept, retired): among ACTIVE fact hits, a pair that `templated_conflict`
    reads as one attribute of one subject stated twice; the row written later
    stands. Each retired row carries `successor_text` (the winner's statement)
    so the mask can tell the old value from the shared template. Pure."""
    facts = [
        h
        for h in hits
        if str(getattr(h, "source", "fact") or "fact") == "fact"
        # A governed definition is the admin's text: no other row retires it.
        and not getattr(h, "governed", None)
        # A `duplicate` row whose value differs from its peer's is a mis-filed
        # update (the Darwin row filed under Dickens); it competes like an
        # active one and, written later, wins.
        and str(getattr(h, "status", "") or "active") in ("active", "duplicate")
    ]
    # Newest first: a row that is retired itself retires none, so each winner stands.
    facts = sorted(facts, key=_write_order)[::-1]
    retired: dict[int, str] = {}
    for i, newer in enumerate(facts):
        if id(newer) in retired:
            continue
        current = str(getattr(newer, "content_excerpt", "") or "")
        for older in facts[i + 1 :]:
            text = str(getattr(older, "content_excerpt", "") or "")
            if id(older) not in retired and templated_conflict(current, text):
                retired[id(older)] = current
    if not retired:
        return hits, []
    from types import SimpleNamespace

    gone = [
        SimpleNamespace(
            memory_key=str(getattr(h, "memory_key", "") or ""),
            content_excerpt=str(getattr(h, "content_excerpt", "") or ""),
            source="fact",
            status="superseded",
            successor_text=retired[id(h)],
        )
        for h in hits
        if id(h) in retired
    ]
    return [h for h in hits if id(h) not in retired], gone


def _drop_superseded(search_input: Any) -> bool:
    """Whether superseded rows leave the pool: yes, unless the call asked for
    the retired rows (`include_superseded`): then they stay in the window,
    labelled, so the answer can say what a value used to be."""
    return not bool(getattr(search_input, "include_superseded", False))


def split_pool_by_state(hits: list[Any]) -> tuple[list[Any], list[Any]]:
    """(current, superseded) — rows whose status is `superseded` leave the
    synthesis pool; they still serve as the masks below. Pure."""
    cur: list[Any] = []
    old: list[Any] = []
    for h in hits:
        (old if str(getattr(h, "status", "") or "") == "superseded" else cur).append(h)
    return cur, old


# The end marks a space follows, beside . ! and ?, in order: Arabic, Urdu, Hindi
# (single and double), Amharic, Burmese, Khmer. Escaped, because an editor
# reorders the right-to-left ones and others look alike.
_END_MARKS = "\u061f\u06d4\u0964\u0965\u1362\u104b\u17d4"
# Where a sentence ends within its line: past the space after its mark; at the
# mark of Chinese or Japanese, which no space follows, but not before a second
# mark or a closing bracket or quote; and past the space between two characters
# of Thai or Lao, which write no mark.
_SENTENCE_END_RE = re.compile(
    rf"(?<=[.!?{_END_MARKS}]\s)"
    r"|(?<=[。！？｡])(?![。！？｡」』｣）】》”’])"
    r"|(?<=[\u0e00-\u0eff]\s)(?=[\u0e00-\u0eff])"
)
# What a chunk writes before each turn: `[user] ` or `[user @ 2026-02-10 08:10] `.
# Only the time tells a role of any other name from a bracket in what is said.
_TIMED_TAG = r"\[[^\[\]\n]+ @ \d{4}-\d{2}-\d{2} \d{2}:\d{2}\]"
_TURN_TAG_RE = re.compile(rf"(?:{SPEAKER_TAG}|{_TIMED_TAG}) ", re.IGNORECASE)
# The trim of a search excerpt can put turns with a time on one line.
_BEFORE_TIMED_TURN_RE = re.compile(rf"\s(?={_TIMED_TAG} )")


class _Mask(NamedTuple):
    """A retired row as a sentence is compared with it."""

    words: set[str]
    old: set[str]  # those no later row has: the retired value
    new: set[str]  # those only a later row has: the current value
    need: int  # how many of `words` a sentence that restates the row holds
    need_old: int  # and how many of `old`

    def hides(self, sentence: set[str]) -> bool:
        """Whether a sentence of these words states the retired value and not
        the current one: "moved from 7777 to 8123" is not out of date."""
        return (
            len(sentence & self.words) >= self.need
            and len(sentence & self.old) >= self.need_old
            and sentence.isdisjoint(self.new)
        )


def _masks_of(hits: list[Any], superseded: list[Any]) -> list[_Mask]:
    current_by_key: dict[str, str] = {}
    for h in hits:
        if str(getattr(h, "source", "fact") or "fact") == "fact":
            current_by_key.setdefault(
                str(getattr(h, "memory_key", "")),
                _statement_text(str(getattr(h, "content_excerpt", "") or "")),
            )
    masks: list[_Mask] = []
    for o in superseded:
        words = _stale_tokens(str(getattr(o, "content_excerpt", "") or ""))
        # A successor can be replaced in turn: the row the pool holds under its
        # key, or under the retired row's own, states the current value too.
        keys = (str(getattr(o, name, "")) for name in ("memory_key", "successor_key"))
        later = {str(getattr(o, "successor_text", "") or "")}
        later.update(current_by_key.get(key, "") for key in keys)
        succ = set[str]().union(*map(_stale_tokens, later))
        # The old value is what the retired row says and none of these does. A
        # row restated word for word by its successor (a same-key
        # re-extraction) or by the current row (a value set back) has no old
        # value and masks nothing.
        old = words - succ
        if len(words) < 3 or not old:
            continue
        # The whole statement must be restated (four of five words) without a
        # known successor, so an update the extractor missed is not masked by
        # the row it should have replaced, and in a script read as pairs of
        # characters, where three shared pairs can be one word. There another
        # value can start with the old one's first character, so most of the old
        # value must be restated too.
        whole = not succ or any(unspaced(w[0]) for w in words)
        need = max(3, -(-len(words) * 4 // 5)) if whole else 3
        need_old = len(old) // 2 + 1 if whole else 1
        masks.append(_Mask(words, old, succ - words, need, need_old))
    return masks


def _without_stale(text: str, masks: list[_Mask]) -> tuple[str, list[str]]:
    """`text` without the sentences a mask hides, and those sentences. A
    sentence ends with its line too: the turns of a chunk and the facts of a
    summary each stand on their own, often with no mark at the end."""
    # Reading words is slow, and most excerpts hold no retired value.
    folded = _folded(text)
    masks = [m for m in masks if any(w in folded for w in m.old)]
    if not masks:
        return text, []
    lines: list[str] = []
    dropped: list[str] = []
    tag = ""  # of a turn no line of which is kept yet, so the rest keeps its speaker
    for line in _BEFORE_TIMED_TURN_RE.sub("\n", text).splitlines():
        if m := _TURN_TAG_RE.match(line):
            tag, line = m[0], line[m.end() :]
        kept: list[str] = []
        for sentence in _SENTENCE_END_RE.split(line):
            words = _stale_tokens(sentence)
            (dropped if any(m.hides(words) for m in masks) else kept).append(sentence)
        rest = "".join(kept)
        # What a cut leaves says something only in letters; an empty line takes no tag.
        if any(c.isalpha() for c in rest) or (rest == line and (line.strip() or not tag)):
            lines.append(tag + rest)
            tag = ""
    return "\n".join(lines).strip(), dropped


def mask_stale_sentences(hits: list[Any], superseded: list[Any]) -> tuple[list[Any], int]:
    """Drop from chunk and summary excerpts the sentences that restate a
    superseded row. A sentence restates one when it shares at least three of
    the row's content words and at least one word that neither the row's
    successor nor the current row in the pool carries — the distinguishing
    value — and holds no word that only those two carry; `_masks_of` says when
    it must share more.
    Fact rows are left alone (they carry state). Returns the hits (wire
    objects copied, not mutated) and the mask count. Pure."""
    masks = _masks_of(hits, superseded)
    if not masks:
        return hits, 0
    out: list[Any] = []
    masked = 0
    for h in hits:
        text = str(getattr(h, "content_excerpt", "") or "")
        if str(getattr(h, "source", "fact") or "fact") in ("chunk", "summary") and text:
            left, dropped = _without_stale(text, masks)
            if dropped:
                masked += len(dropped)
                logger.debug(
                    "stale-mask dropped from %s: %s",
                    getattr(h, "memory_key", ""),
                    [s[:160] for s in dropped],
                )
                h = _with_excerpt(h, left or "[statements superseded by later memories removed]")
        out.append(h)
    return out, masked
