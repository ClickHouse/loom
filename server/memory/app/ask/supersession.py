"""Which pool rows are current: superseded and templated-conflict rows leave
the synthesis pool, the chunk and summary sentences that restate them are
masked."""

from __future__ import annotations

import functools
import logging
import re
import unicodedata
from collections import defaultdict
from dataclasses import replace
from itertools import groupby, pairwise
from typing import Any, NamedTuple

from server.memory.app.ask.identity import memory_identity_where
from server.memory.domain.definitions import fold_name, joined_chars, unspaced
from server.memory.domain.excerpt import EXCERPT_LIMIT, JSON_ESCAPE, readable_json
from server.memory.domain.passage_trim import SPEAKER_TAG
from server.memory.domain.search_types import hit_row_key, named_row, names_row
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
    two values look alike (`(#capital_france)` / `(#capital_france_harare)`). The
    statement is JSON unless it is a procedure's text, and an escape that
    `readable_json` leaves in it, such as a line break, is no part of a word."""
    if text.startswith(('"', "{", "[")):
        text = JSON_ESCAPE.sub(" ", text)
    return _KEY_TAG_RE.sub("", text).strip().strip('"').strip()


def _is_content(word: str, length: int) -> bool:
    return word not in _STALE_STOP and (length >= 3 or word.isdigit())


_WORD_RE = re.compile(r"[^\W_]+")


def _word_kind(c: str) -> str:
    """The kind of word the character `c` is part of, "" for none."""
    if not c[0].isalnum():
        return ""
    return "unspaced" if unspaced(c[0]) else "spaced"


def _stale_words(text: str) -> list[str]:
    """The words a text is compared by, in order and in any script. A script
    written without spaces shows no words, so its text reads as its pairs of
    neighbouring characters. A vowel sign is part of its letter and adds
    nothing to the length of a word."""
    folded = text.lower() if text.isascii() else fold_name(text)  # the same, but faster
    if not any(unspaced(c) or unicodedata.category(c)[0] == "M" for c in set(folded)):
        # With no such script or sign, a word is a run of letters and digits: one
        # pattern finds them all, faster than a walk over the characters.
        return [w for w in _WORD_RE.findall(folded) if _is_content(w, len(w))]
    words: list[str] = []
    for kind, run in groupby(joined_chars(folded), key=_word_kind):
        if kind == "unspaced":
            words += [a + b for a, b in pairwise(run)]
        elif kind:
            chars = list(run)
            word = "".join(chars)
            if _is_content(word, len(chars)):
                words.append(word)
    return words


def _stale_tokens(text: str) -> set[str]:
    """The words of `text` (`_stale_words`), each once."""
    return set(_stale_words(text))


def _excerpt(h: Any) -> str:
    return str(getattr(h, "content_excerpt", "") or "")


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


def _fact_key(h: Any, namespace: str) -> tuple[str, str, str]:
    """The namespace, user and key of a fact, which its versions share whichever
    session wrote them. The key alone can be another user's fact too."""
    ns, key = named_row(h, namespace)
    return ns, hit_row_key(h).user_id, key


# How much of a stored value's JSON is compared. More than an excerpt holds: text that
# a successor only moved past the cut would read as retired.
_COMPARED_CHARS = 10 * EXCERPT_LIMIT


async def superseded_rows_for_pool(
    search_input: Any, hits: list[Any], *, limit: int = 200
) -> list[Any]:
    """The retired rows behind the pool's fact rows: the
    successor is what ranks and the retired row rarely reaches the top ten,
    so the mask cannot wait for it. A retired row is found by the successor's
    key (same-key supersession) or by its `superseded_by` link to a pool row
    (the judge's cross-key supersession). Each names the facts (`_fact_key`) whose
    current rows state today's value: its own, and its successor's, which can be
    replaced in turn. One FINAL read; fails open."""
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
            SELECT m.user_id AS user_id, m.memory_key AS memory_key,
                   substringUTF8(m.value, 1, {{chars:UInt32}}) AS value,
                   s.user_id AS successor_user, s.memory_key AS successor_key,
                   substringUTF8(s.value, 1, {{chars:UInt32}}) AS successor_value
            FROM loom.memory AS m FINAL
            LEFT JOIN (
                SELECT toString(memory_id) AS mid, user_id, memory_key, value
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
            params={**params, "keys": keys, "chars": _COMPARED_CHARS, "lim": int(limit)},
        )
    except Exception as e:  # noqa: BLE001 — a mask read never blocks an answer
        degradations.partial("memory.ask", "supersession_unchecked", e)
        logger.warning("memory.ask superseded-row read failed (open): %s", e)
        return []
    from types import SimpleNamespace

    namespace = str(search_input.namespace)
    return [
        SimpleNamespace(
            memory_key=str(r.get("memory_key") or ""),
            content_excerpt=readable_json(str(r.get("value") or "")),
            source="fact",
            status="superseded",
            fact_keys=(
                (namespace, str(r.get("user_id") or ""), str(r.get("memory_key") or "")),
                (namespace, str(r.get("successor_user") or ""), str(r.get("successor_key") or "")),
            ),
            successor_text=readable_json(str(r.get("successor_value") or "")),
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
    words = re.findall(r"[a-z0-9]+", _statement_text(text).lower())
    return [w for w in words if _is_content(w, len(w))]


_TEMPLATED_VALUE_MAX = 6


def _write_order(h: Any) -> tuple[str, int]:
    """Write order of a fact row: `created_at` (a date on the wire, so rows
    from one extraction batch tie) then `version`, the row's nanosecond write
    stamp from the ReplacingMergeTree — the store's own newest-wins clock."""
    return (str(getattr(h, "created_at", "") or ""), int(getattr(h, "version", 0) or 0))


def templated_conflict(ta: list[str], tb: list[str]) -> bool:
    """True when two statements, each read by `_ordered_tokens`, are one single-valued
    attribute of one subject with two values: the tokens agree up to a common
    prefix that names both the attribute (a noun from `_ATTRIBUTE_NOUNS`) and
    the subject (a token that is not such a noun), and the remainders are two
    short, disjoint values. "Rosa Lindqvist is a citizen of the USA" and "Tomas
    Brandt is a citizen of the USA" share no prefix; "The CEO of Fabrikam is
    Odile Varga" and "The CEO of Northwind is Pell Okafor" share only the
    attribute; neither is a conflict. Pure."""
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
        # update (the Brandt row filed under Lindqvist); it competes like an
        # active one and, written later, wins.
        and str(getattr(h, "status", "") or "active") in ("active", "duplicate")
    ]
    # Newest first. Reversed, not `reverse=True`: of two rows with one write order the
    # later in the pool wins.
    facts = sorted(facts, key=_write_order)[::-1]
    said = [_ordered_tokens(_excerpt(h)) for h in facts]
    retired: dict[int, str] = {}
    for i, older in enumerate(facts):
        for j, newer in enumerate(facts[:i]):
            if templated_conflict(said[j], said[i]):
                # A retired row retires too; the row that stands succeeds both.
                retired[id(older)] = retired.get(id(newer), _excerpt(newer))
                break
    if not retired:
        return hits, []
    from types import SimpleNamespace

    gone = [
        SimpleNamespace(
            memory_key=str(getattr(h, "memory_key", "") or ""),
            content_excerpt=_excerpt(h),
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
# What closes a quote, a bracket or the emphasis of Markdown after an end mark.
_CLOSING = "\"'`)\\]*_»」』｣）】》”’"
# A sentence within its line. It ends past what closes it and the space after that; at
# the mark of Chinese or Japanese, which no space follows, with the marks and what
# closes it. Before a space “ ‘ and « close too, as in German and Danish.
_SENTENCE_RE = re.compile(
    rf".*?(?:[.!?{_END_MARKS}][{_CLOSING}“‘«]*\s|[。！？｡][。！？｡{_CLOSING}]*|$)"
)
# Thai and Lao write no mark: a space between two of their characters ends a sentence,
# or only a phrase of one.
_PHRASE_RE = re.compile(r"(?<=[\u0e00-\u0eff]\s)(?=[\u0e00-\u0eff])")
# What a chunk writes before each turn: `[user] ` or `[user @ 2026-02-10 08:10] `.
# Only the time tells a role of any other name from a bracket in what is said.
_TIMED_TAG = r"\[[^\[\]\n]+ @ \d{4}-\d{2}-\d{2} \d{2}:\d{2}\]"
_TURN_TAG_RE = re.compile(rf"(?:{SPEAKER_TAG}|{_TIMED_TAG}) ", re.IGNORECASE)
# The trim of a search excerpt can put turns with a time on one line.
_BEFORE_TIMED_TURN_RE = re.compile(rf"\s(?={_TIMED_TAG} )")


def _most(n: int) -> int:
    """Four of five, rounded up."""
    return -(-n * 4 // 5)


class StaleMask(NamedTuple):
    """A retired row as a sentence is compared with it."""

    words: set[str]
    old: set[str]  # those no later row has: the retired value
    new: set[str]  # those only a later row has: the current value
    need: int  # how many of `words` a sentence that restates the row holds
    need_old: int  # and how many of `old`
    places: dict[str, int]  # the place of each of `words` in the row

    def hides(self, sentence: set[str]) -> bool:
        """Whether a sentence of these words states the retired value and not
        the current one: "moved from 7777 to 8123" is not out of date."""
        return (
            len(sentence & self.words) >= self.need
            and len(sentence & self.old) >= self.need_old
            and sentence.isdisjoint(self.new)
        )

    def restated_across(self, phrases: list[set[str]]) -> list[int]:
        """The phrases, by index, that restate the row together: the fewest neighbours
        that do, in the order of the row, each of which says little but what the row
        says. "He lives with his mother" and "she works in Bangkok" hold the words of
        "he lives in Bangkok", as "it is in Bangkok" and "he lives in Chiang Mai" do,
        and both can be true."""
        found: list[int] = []
        start = 0  # the first neighbour a phrase can join
        run: set[str] = set()  # the words from there on
        before = 0.0  # the place in the row of the phrase before
        for i, phrase in enumerate(phrases):
            shared = phrase & self.words
            if len(shared) < _most(len(phrase)) or not phrase.isdisjoint(self.new):
                start, run = i + 1, set()
                continue
            if shared:
                # The mean, because a row can say a word of its end at its start too.
                place = sum(self.places[w] for w in shared) / len(shared)
                if place <= before:
                    start, run = i, set()
                before = place
            run |= phrase
            if not self.hides(run):
                continue
            said: set[str] = set()
            for j in range(i, start - 1, -1):
                said |= phrases[j]
                if self.hides(said):
                    found += range(j, i + 1)
                    break
            start, run = i + 1, set()
        return found


def stale_masks(pool: list[Any], retired: list[Any], namespace: str) -> list[StaleMask]:
    """The masks of the `retired` rows, read beside the current facts of `pool`;
    `namespace` is that of a hit that names none. Pure."""
    if not retired:
        return []
    # A successor is often a retired row too, and one current row serves many. A
    # statement is read in order no further than the pool holds it.
    read = functools.cache(lambda text: _stale_words(_statement_text(text)))
    in_order = functools.cache(lambda text: _ordered_tokens(text[:EXCERPT_LIMIT]))
    current: defaultdict[tuple[str, str, str], list[str]] = defaultdict(list)
    # By the two words that all statements of one attribute of one subject open with.
    stated: defaultdict[tuple[str, ...], set[str]] = defaultdict(set)
    for h in pool:
        if (
            str(getattr(h, "source", "fact") or "fact") == "fact"
            and str(getattr(h, "status", "") or "") != "superseded"
        ):
            text = _excerpt(h)
            stated[tuple(in_order(text)[:2])].add(text)
            if names_row(h):
                current[_fact_key(h, namespace)].append(text)
    masks: list[StaleMask] = []
    for o in retired:
        said = read(_excerpt(o))
        words = set(said)
        later = [str(getattr(o, "successor_text", "") or "")]
        # A statement under another key can have retired the row or its successor.
        for was in map(in_order, (_excerpt(o), later[0])):
            alike = stated.get(tuple(was[:2]), ())
            later += [text for text in alike if templated_conflict(in_order(text), was)]
        if keys := getattr(o, "fact_keys", None) or (names_row(o) and [_fact_key(o, namespace)]):
            for key in keys:
                later += current.get(key, ())
        else:  # a statement that others retired can be made again
            alike = stated.get(tuple(in_order(_excerpt(o))[:2]), ())
            later += [text for text in alike if read(text) == said]
        succ = set[str]().union(*map(read, later))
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
        need = max(3, _most(len(words))) if whole else 3
        need_old = len(old) // 2 + 1 if whole else 1
        places = {w: i for i, w in enumerate(dict.fromkeys(said))}
        masks.append(StaleMask(words, old, succ - words, need, need_old, places))
    return masks


def _without_stale(text: str, masks: list[StaleMask]) -> tuple[str, list[str]]:
    """`text` without the sentences a mask hides, and those sentences. A
    sentence ends with its line too: the turns of a chunk and the facts of a
    summary each stand on their own, often with no mark at the end."""
    # Most excerpts hold no retired value, and need no reading by sentence.
    words = _stale_tokens(text)
    masks = [m for m in masks if not words.isdisjoint(m.old)]
    if not masks:
        return text, []
    lines: list[str] = []
    dropped: list[str] = []
    tag = ""  # of a turn no line of which is kept yet, so the rest keeps its speaker
    for line in _BEFORE_TIMED_TURN_RE.sub("\n", text).splitlines():
        if m := _TURN_TAG_RE.match(line):
            tag, line = m[0], line[m.end() :]
        kept: list[str] = []
        for sentence in _SENTENCE_RE.findall(line):
            phrases = _PHRASE_RE.split(sentence)
            said = [_stale_tokens(phrase) for phrase in phrases]
            stale = {i for i, words in enumerate(said) if any(m.hides(words) for m in masks)}
            if len(said) > 1:
                stale.update(i for m in masks for i in m.restated_across(said))
            for i, phrase in enumerate(phrases):
                (dropped if i in stale else kept).append(phrase)
        rest = "".join(kept)
        # What a cut leaves says something only in letters; an empty line takes no tag.
        if any(c.isalpha() for c in rest) or (rest == line and (line.strip() or not tag)):
            lines.append(tag + rest)
            tag = ""
    return "\n".join(lines).strip(), dropped


def mask_stale_sentences(hits: list[Any], masks: list[StaleMask]) -> tuple[list[Any], int]:
    """Drop from chunk and summary excerpts the sentences that restate a
    superseded row. A sentence restates one when it shares at least three of
    the row's content words and at least one word that neither the row's
    successor nor the current row in the pool carries — the distinguishing
    value — and holds no word that only those two carry; `stale_masks` says when
    it must share more.
    Fact rows are left alone (they carry state). Returns the hits (wire
    objects copied, not mutated) and the mask count. Pure."""
    if not masks:
        return hits, 0
    out: list[Any] = []
    masked = 0
    for h in hits:
        text = _excerpt(h)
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
