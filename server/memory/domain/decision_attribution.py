"""Whether a quoted statement says who made a decision, who committed to carry it out, and
which date it is due: the checks a mined decision's people fields pass before they are
stored. The model proposes a person and a quote; these read the quote's own words and
decide. A statement in the first person names its speaker. Pure: no I/O.

A decision maker is the subject of an attribution: "<P> decided", "<P> made the call",
"<P> signed off", "<P> approved", "we agreed with <P>'s call", or "I decided" said by P.
An owner is the subject of a commitment: "I will", "I'll", "<P> will", "<P> owns",
"assigned to <P>". A person is named by one to NAME_WORDS capitalised words; a pronoun,
a group word ("we", "someone") or a hedged, conditional or questioned clause names no
one, nor does a clause negated before its verb ("did not agree with <P>'s call") or, for
a commitment, anywhere in it ("is not assigned to <P>", "will no longer own").
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import pairwise
from typing import Final

# not a setting: the most words a quoted name runs to ("Ana María López")
NAME_WORDS: Final = 3
# A word, apostrophes, dots and hyphens inside it ("O'Neil", "J.R.", "I'll"), or one mark.
_TOKEN: Final = re.compile(r"[^\W_](?:[\w'’.-]*[^\W_])?|[^\w\s]")
# What ends a clause: a person is never read across one.
_CLAUSE_END: Final = frozenset(',.;:!?()[]"“”—–')
_SENTENCE_END: Final = frozenset(".!?")
# The first person, alone or contracted with "have". "I'd" is a hedge: it reads "I would"
# as often as "I had".
_FIRST_PERSON: Final = frozenset({"i", "i've", "i’ve"})
_FIRST_PERSON_WILL: Final = frozenset({"i'll", "i’ll"})
# Words between a subject and its verb that leave the statement as it is.
_AUXILIARY: Final = frozenset(
    {"has", "have", "had", "just", "already", "finally", "officially", "also", "then", "now"}
)
# Capitalised words that open a sentence and name no person, and words that name no one
# person: a subject made only of them names no one.
_NOT_A_NAME: Final = frozenset(
    {
        *("so", "and", "but", "then", "also", "yes", "ok", "okay", "well", "now", "after"),
        *("since", "because", "when", "once", "today", "yesterday", "finally", "actually"),
        *("basically", "the", "a", "an", "this", "that", "our", "their", "my", "your"),
        *("his", "her", "its", "we", "they", "you", "he", "she", "it", "everyone"),
        *("everybody", "someone", "somebody", "nobody", "anyone", "anybody", "team"),
    }
)
# Words that make a clause no statement of what was decided or committed to.
_HEDGES: Final = frozenset(
    {
        *("if", "unless", "whether", "maybe", "perhaps", "probably", "possibly", "might"),
        *("should", "could", "would", "someone", "somebody", "anyone", "try", "trying"),
        *("hopefully", "hope", "likely", "i'd", "i’d"),
    }
)
# Words that negate a clause, beside "no longer" and any "n't" contraction (`_negated`).
_NEGATIONS: Final = frozenset({"not", "never", "cannot"})
# The verbs that take up another person's call: "we agreed with <P>'s call".
_AGREEING: Final = frozenset({"agreed", "agree", "went", "go", "going"})
# The attribution verbs, each a run of words.
_MAKER_VERBS: Final = (
    ("decided",),
    ("made", "the", "call"),
    ("made", "the", "final", "call"),
    ("signed", "off"),
    ("approved",),
)


# The head line of an issue thread's document that names who the issue is assigned to.
ASSIGNEE_LINE: Final = "Assignee: "


@dataclass(frozen=True, slots=True)
class Commitment:
    """A person a quote commits to carry a decision out: the name as quoted, or the
    speaker's label for a commitment in the first person."""

    owner: str
    first_person: bool


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _capitalised(word: str) -> bool:
    return word[:1].isupper()


def _clause(words: Sequence[str], at: int) -> tuple[int, int]:
    """[start, end) of the clause holding word `at`."""
    start = at
    while start > 0 and words[start - 1] not in _CLAUSE_END:
        start -= 1
    end = at
    while end < len(words) and words[end] not in _CLAUSE_END:
        end += 1
    return start, end


def _negated(words: Sequence[str]) -> bool:
    """Whether `words` hold a negation: "not", "never", "cannot", "no longer" or an "n't"
    contraction."""
    folded = [w.casefold().replace("’", "'") for w in words]
    if any(w in _NEGATIONS or w.endswith("n't") for w in folded):
        return True
    return ("no", "longer") in pairwise(folded)


def _plain(words: Sequence[str], at: int, *, whole: bool = False) -> bool:
    """Whether the clause holding word `at` states what it says: no hedge or condition in
    it, no negation before word `at` (anywhere in it, when `whole`), and its sentence is
    no question."""
    start, end = _clause(words, at)
    if any(w.casefold() in _HEDGES for w in words[start:end]):
        return False
    if _negated(words[start : end if whole else at]):
        return False
    stop = next((w for w in words[end:] if w in _SENTENCE_END), "")
    return stop != "?"


def _name(words: Sequence[str]) -> str:
    """The person a run of capitalised words names: the run less the sentence openers
    and group words before it; '' when nothing is left or a group word ends it."""
    run = list(words)
    while run and run[0].casefold() in _NOT_A_NAME:
        run.pop(0)
    if not run or any(w.casefold() in _NOT_A_NAME for w in run):
        return ""
    return " ".join(run)


def _subject_before(words: Sequence[str], verb: int, speaker: str) -> tuple[str, bool]:
    """The person the words just before word `verb` name, auxiliaries aside, and whether
    in the first person: the speaker for `I`, else up to NAME_WORDS capitalised words; ''
    for none."""
    i = verb - 1
    while i >= 0 and words[i].casefold() in _AUXILIARY:
        i -= 1
    if i >= 0 and words[i].casefold() in _FIRST_PERSON:
        return speaker, True
    end = i + 1
    while i >= 0 and end - i <= NAME_WORDS and _capitalised(words[i]):
        i -= 1
    return _name(words[i + 1 : end]), False


def _subject_after(words: Sequence[str], at: int, speaker: str) -> str:
    """The person the words from word `at` on name: the speaker for `me`, else up to
    NAME_WORDS capitalised words; '' for none."""
    if at < len(words) and words[at].casefold() == "me":
        return speaker
    end = at
    while end < len(words) and end - at < NAME_WORDS and _capitalised(words[end]):
        end += 1
    return _name(words[at:end])


def _runs(words: Sequence[str], run: Sequence[str]) -> list[int]:
    """The indices where `run` starts in `words`, letter case aside."""
    folded = [w.casefold() for w in words]
    n = len(run)
    return [i for i in range(len(folded) - n + 1) if tuple(folded[i : i + n]) == tuple(run)]


def _possessor(word: str) -> str:
    """`Dana` of `Dana's`; '' for a word that is no possessive."""
    for mark in ("'s", "’s"):
        if word.endswith(mark) and len(word) > len(mark):
            return word[: -len(mark)]
    return ""


def _call_of(words: Sequence[str]) -> str:
    """The person of "<agreed|went|go> with <P>'s call" or "... with <P>'s final call";
    '' for none."""
    for at in _runs(words, ("call",)):
        p = at - 2 if at >= 2 and words[at - 1].casefold() == "final" else at - 1
        owner = _possessor(words[p]) if p >= 0 else ""
        if not owner or not _plain(words, at):
            continue
        i = p - 1
        while i >= 0 and p - i < NAME_WORDS and _capitalised(words[i]):
            i -= 1
        agreed = i >= 1 and words[i - 1].casefold() in _AGREEING
        if agreed and words[i].casefold() == "with":
            name = _name([*words[i + 1 : p], owner])
            if name:
                return name
    return ""


def explicit_maker(quote: str, speaker: str) -> str | None:
    """Who `quote` says made the decision: the subject of an attribution verb, the
    speaker for one in the first person, or the person whose call was agreed with; None
    when it names no one person, or says so only in a hedged, conditional or questioned
    clause or one negated before its verb. A negation after the verb leaves the
    attribution ("Dana decided not to ship")."""
    words = _tokens(quote)
    for verb in _MAKER_VERBS:
        for at in _runs(words, verb):
            who, _first = _subject_before(words, at, speaker)
            if who and _plain(words, at):
                return who
    return _call_of(words) or None


def commitment(quote: str, speaker: str) -> Commitment | None:
    """Who `quote` commits to carry the decision out: "I will", "I'll" and "I own" name
    the speaker, "<P> will" and "<P> owns" name P, "assigned to <P>" (or "to me") names
    P; None for a hedged, conditional or questioned commitment, one with a negation
    anywhere in its clause, a group word or no one."""
    words = _tokens(quote)
    for at, word in enumerate(words):
        folded = word.casefold()
        who, first = "", False
        if folded in _FIRST_PERSON_WILL:
            who, first = speaker, True
        elif folded in ("will", "owns", "own"):
            who, first = _subject_before(words, at, speaker)
            if folded == "own" and not first:
                continue
        elif folded == "assigned" and at + 1 < len(words) and words[at + 1].casefold() == "to":
            who = _subject_after(words, at + 2, speaker)
            first = at + 2 < len(words) and words[at + 2].casefold() == "me"
        if who and _plain(words, at, whole=True):
            return Commitment(who, first)
    return None


_WEEKDAYS: Final = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_FRIDAY: Final = 4


def _end_of_week(today: date) -> date:
    return today + timedelta(days=(_FRIDAY - today.weekday()) % 7)


def _next_week(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def _end_of_month(today: date) -> date:
    return today.replace(day=calendar.monthrange(today.year, today.month)[1])


def _weekday(day: int) -> Callable[[date], date]:
    """The next such day after `today`, never `today` itself."""
    return lambda today: today + timedelta(days=(day - today.weekday()) % 7 or 7)


# Each relative phrase a due date may be quoted as, and the day it names from the day it
# was said on.
_RELATIVE: Final[dict[str, Callable[[date], date]]] = {
    "today": lambda today: today,
    "tomorrow": lambda today: today + timedelta(days=1),
    "end of week": _end_of_week,
    "end of the week": _end_of_week,
    "end of this week": _end_of_week,
    "next week": _next_week,
    "end of month": _end_of_month,
    "end of the month": _end_of_month,
    "end of this month": _end_of_month,
    **{name: _weekday(i) for i, name in enumerate(_WEEKDAYS)},
}
_DUE: Final = re.compile(
    r"\b(?:(?P<iso>\d{4}-\d{2}-\d{2})|(?P<rel>"
    + "|".join(
        sorted((re.escape(p).replace(r"\ ", r"\s+") for p in _RELATIVE), key=len, reverse=True)
    )
    + r"))\b",
    re.IGNORECASE,
)


def resolve_due(text: str, said_at: datetime | None, tz: tzinfo) -> date | None:
    """The date `text` names, read from its first date phrase: an ISO date as written; a
    day name as the next such day after the day `said_at` falls on in `tz`; `today`,
    `tomorrow`, `end of week` (its Friday), `next week` (its Monday) and `end of month`
    from that day; a said time with no zone is UTC's. None for any other wording, and for
    a relative one with no said time."""
    m = _DUE.search(text)
    if m is None:
        return None
    if m.group("iso"):
        try:
            return date.fromisoformat(m.group("iso"))
        except ValueError:
            return None
    if said_at is None:
        return None
    phrase = " ".join(m.group("rel").split()).casefold()
    said = said_at if said_at.tzinfo is not None else said_at.replace(tzinfo=UTC)
    return _RELATIVE[phrase](said.astimezone(tz).date())


def issue_assignee(text: str) -> str | None:
    """The one person an issue thread's document names as its assignee: the head lines
    (those before the first blank line) hold exactly one `Assignee: <name>` line. None
    when they name none, or two or more."""
    head = text.split("\n\n", 1)[0].splitlines()
    named = {
        line.removeprefix(ASSIGNEE_LINE).strip() for line in head if line.startswith(ASSIGNEE_LINE)
    }
    named.discard("")
    return named.pop() if len(named) == 1 else None
