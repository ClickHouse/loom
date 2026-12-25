"""Whether a quoted statement says who made a decision, who committed to carry it out, and
which date it is due: the checks a mined decision's people fields pass before they are
stored. The model proposes a person and a quote; these read the verb the quote holds in
the whole sentence that holds it, so a condition or a question the quote leaves out still
counts. A statement in the first person names its speaker. Pure: no I/O.

A decision maker is the subject of an attribution: "<P> decided", "<P> made the call",
"<P> signed off", "<P> approved", "we agreed with <P>'s call", or "I decided" said by P.
An owner is the subject of a commitment: "I will", "I'll", "<P> will", "<P> owns",
"assigned to <P>". A person is named by one to NAME_WORDS capitalised words; a pronoun,
a group word ("we", "someone"), people joined as a group ("Dana and Sam", "Dana, Sam and
Lee") or a questioned sentence names no one, nor does a sentence hedged, conditional or
negated before its verb ("Maybe Dana decided", "I think Dana approved it", "did not agree
with <P>'s call"), or for a commitment anywhere in it, in any of its clauses ("If the test
passes, I'll ship it", "is not assigned to <P>", "will, however, not take it"). What was
decided may itself be hedged or negated: "Dana decided we should wait" names Dana.
"""

from __future__ import annotations

import calendar
import re
from bisect import bisect_left
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import pairwise
from typing import Final

# not a setting: the most words a quoted name runs to ("Ana María López")
NAME_WORDS: Final = 3
# An abbreviation of single letters each with its dot ("J.R.", "e.g."), whose dots end no
# sentence; a word, with apostrophes, dots and hyphens inside it ("O'Neil", "I'll"); or
# one mark.
_TOKEN: Final = re.compile(r"\b(?:[^\W\d_]\.)+(?!\w)|[^\W_](?:[\w'’.-]*[^\W_])?|[^\w\s]")
# What ends a sentence: a hedge, a negation or a question is read across its commas.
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
# Words that join people into a group, which names no one person: "Dana and Sam decided".
_JOINERS: Final = frozenset({"and", "&", "or", "nor", "plus"})
# Words that name a person on the other side of a joiner ("Dana and I", "me or Sam"), beside
# a capitalised name.
_PERSON_WORDS: Final = frozenset(
    {"i", "me", "you", "he", "him", "she", "her", "we", "us", "they", "them"}
)
# Words that make a sentence no statement of what was decided or committed to.
_HEDGES: Final = frozenset(
    {
        *("if", "unless", "whether", "maybe", "perhaps", "probably", "possibly", "might"),
        *("should", "could", "would", "someone", "somebody", "anyone", "try", "trying"),
        *("hopefully", "hope", "likely", "i'd", "i’d"),
        # A belief or a guess about what happened or will: "I think Dana approved it".
        *("think", "thinks", "thought", "guess", "guessed", "suppose", "supposed"),
        *("believe", "believes", "believed", "assume", "assumed", "expect", "expected"),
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


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _quoted_words(text: str, quoted: tuple[int, int] | None) -> tuple[list[str], range]:
    """The words of `text`, and the indices of those that start inside its character range
    `quoted` (every one for None)."""
    found = list(_TOKEN.finditer(text))
    words = [m.group() for m in found]
    if quoted is None:
        return words, range(len(words))
    starts = [m.start() for m in found]
    return words, range(bisect_left(starts, quoted[0]), bisect_left(starts, quoted[1]))


def _capitalised(word: str) -> bool:
    return word[:1].isupper()


def _sentence(words: Sequence[str], at: int) -> tuple[int, int]:
    """[start, end) of the sentence holding word `at`, its closing mark at `end`."""
    start = at
    while start > 0 and words[start - 1] not in _SENTENCE_END:
        start -= 1
    end = at
    while end < len(words) and words[end] not in _SENTENCE_END:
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
    """Whether the sentence holding word `at` states what it says: no hedge, condition or
    negation before word `at` (in any of its clauses, when `whole`), and no question."""
    start, end = _sentence(words, at)
    read = words[start : end if whole else at]
    if any(w.casefold() in _HEDGES for w in read) or _negated(read):
        return False
    return end == len(words) or words[end] != "?"


def plain_statement(text: str, at: int = 0) -> bool:
    """Whether the sentence of `text` holding character `at` states what it says: no hedge,
    condition or negation in any of its clauses, and no question ("If the test passes, we
    ship it Friday", "Can we have it by Friday?", "I won't have it by Friday")."""
    words = _tokens(text)
    if not words:
        return False
    return _plain(words, min(len(_tokens(text[:at])), len(words) - 1), whole=True)


def _name(words: Sequence[str]) -> str:
    """The person a run of capitalised words names: the run less the sentence openers
    and group words before it; '' when nothing is left or a group word ends it."""
    run = list(words)
    while run and run[0].casefold() in _NOT_A_NAME:
        run.pop(0)
    if not run or any(w.casefold() in _NOT_A_NAME for w in run):
        return ""
    return " ".join(run)


def _joined(words: Sequence[str], at: int, step: int) -> bool:
    """Whether word `at` joins a subject to another person, the word `step` from it: "Dana
    and Sam", "me or Lee". "We reviewed it and Dana decided" joins two clauses, not two
    people."""
    other = at + step
    if not (0 <= at < len(words) and 0 <= other < len(words)):
        return False
    if words[at].casefold() not in _JOINERS:
        return False
    return _capitalised(words[other]) or words[other].casefold() in _PERSON_WORDS


def _subject_before(words: Sequence[str], verb: int, speaker: str) -> tuple[str, bool]:
    """The person the words just before word `verb` name, auxiliaries aside, and whether
    in the first person: the speaker for `I`, else up to NAME_WORDS capitalised words; ''
    for none, or for people joined as a group."""
    i = verb - 1
    while i >= 0 and words[i].casefold() in _AUXILIARY:
        i -= 1
    if i >= 0 and words[i].casefold() in _FIRST_PERSON:
        return ("", False) if _joined(words, i - 1, -1) else (speaker, True)
    end = i + 1
    while i >= 0 and end - i <= NAME_WORDS and _capitalised(words[i]):
        i -= 1
    return ("", False) if _joined(words, i, -1) else (_name(words[i + 1 : end]), False)


def _listed_after(words: Sequence[str], at: int) -> bool:
    """Whether word `at`, just after a subject, joins it to another person: a joiner
    (`_joined`), or a list's comma before a capitalised word or a joiner ("Dana, Sam and
    Lee", "me, and Lee")."""
    if at < len(words) and words[at] == ",":
        following = words[at + 1] if at + 1 < len(words) else ""
        return _capitalised(following) or following.casefold() in _JOINERS
    return _joined(words, at, 1)


def _subject_after(words: Sequence[str], at: int, speaker: str) -> str:
    """The person the words from word `at` on name: the speaker for `me`, else up to
    NAME_WORDS capitalised words; '' for none, or for people joined as a group."""
    if at < len(words) and words[at].casefold() == "me":
        return "" if _listed_after(words, at + 1) else speaker
    end = at
    while end < len(words) and end - at < NAME_WORDS and _capitalised(words[end]):
        end += 1
    return "" if _listed_after(words, end) else _name(words[at:end])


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


def _call_of(words: Sequence[str], quoted: range) -> str:
    """The person of "<agreed|went|go> with <P>'s call" or "... with <P>'s final call",
    its "call" among the `quoted` words; '' for none."""
    for at in _runs(words, ("call",)):
        p = at - 2 if at >= 2 and words[at - 1].casefold() == "final" else at - 1
        owner = _possessor(words[p]) if p >= 0 else ""
        if at not in quoted or not owner or not _plain(words, at):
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


def explicit_maker(text: str, speaker: str, quoted: tuple[int, int] | None = None) -> str | None:
    """Who `text` says made the decision, at an attribution verb inside its character
    range `quoted` (anywhere for None): the verb's subject, the speaker for one in the
    first person, or the person whose call was agreed with; None when it names no one
    person, or says so only in a questioned sentence or one hedged, conditional or negated
    before its verb, the words outside `quoted` included. A hedge or a negation after the
    verb is what was decided, and leaves the attribution ("Dana decided we should not
    ship")."""
    words, inside = _quoted_words(text, quoted)
    for verb in _MAKER_VERBS:
        for at in _runs(words, verb):
            if at not in inside:
                continue
            who, _first = _subject_before(words, at, speaker)
            if who and _plain(words, at):
                return who
    return _call_of(words, inside) or None


def commitment(text: str, speaker: str, quoted: tuple[int, int] | None = None) -> str | None:
    """Who `text` commits to carry the decision out, at a commitment inside its character
    range `quoted` (anywhere for None): "I will", "I'll" and "I own" name the speaker,
    "<P> will" and "<P> owns" name P, "assigned to <P>" (or "to me") names P; None for a
    hedged, conditional or questioned commitment, one with a negation anywhere in its
    sentence, the words outside `quoted` included, a group word or no one."""
    words, inside = _quoted_words(text, quoted)
    for at in inside:
        folded = words[at].casefold()
        who = ""
        if folded in _FIRST_PERSON_WILL:
            who = "" if _joined(words, at - 1, -1) else speaker
        elif folded in ("will", "owns", "own"):
            who, first = _subject_before(words, at, speaker)
            if folded == "own" and not first:
                continue
        elif folded == "assigned" and at + 1 < len(words) and words[at + 1].casefold() == "to":
            who = _subject_after(words, at + 2, speaker)
        if who and _plain(words, at, whole=True):
            return who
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
# A due date's whole wording: a date or a phrase, after a "by" or an "on" and a "the" or a
# "this". A phrase inside a longer one ("the end of next week", "Friday after next") is
# other wording, never the shorter phrase's date.
_DUE: Final = re.compile(
    r"(?:(?:by|on)\s+)?(?:(?:the|this)\s+)?(?:(?P<iso>\d{4}-\d{2}-\d{2})|(?P<rel>"
    + "|".join(re.escape(p).replace(r"\ ", r"\s+") for p in _RELATIVE)
    + r"))",
    re.IGNORECASE,
)


def resolve_due(text: str, said_at: datetime | None, tz: tzinfo) -> date | None:
    """The date `text` names as a whole, less a leading "by" or "on", a "the" or "this"
    and closing marks: an ISO date as written; a day name as the next such day after the
    day `said_at` falls on in `tz`; `today`, `tomorrow`, `end of week` (its Friday), `next
    week` (its Monday) and `end of month` from that day; a said time with no zone is
    UTC's. None for any other wording ("by the end of next week", "Friday after next"),
    and for a relative one with no said time."""
    m = _DUE.fullmatch(text.strip().rstrip(".,;:!").rstrip())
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
    end = text.find("\n\n")
    head = (text if end < 0 else text[:end]).splitlines()
    named = {
        line.removeprefix(ASSIGNEE_LINE).strip() for line in head if line.startswith(ASSIGNEE_LINE)
    }
    named.discard("")
    return named.pop() if len(named) == 1 else None
