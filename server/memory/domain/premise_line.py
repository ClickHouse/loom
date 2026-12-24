"""The premise verdict rides the synthesis call.

When a question presupposes a person, event or attribute no memory records, the
refusal has to come first: on conversation QA the judge accepted every answer that opened
with a refusal (even when it went on to state a related fact) and failed most of
those that opened with an assertion. A prose rule asking for that order moved the
correction first only 41 percent of the time.

This module makes the verdict a structured line the model must write before
the answer, the same way the model declares its evidence:
``Premise: supported`` or ``Premise: unsupported — <one sentence saying what
no memory records>``. The line is stripped from the answer; when it says
unsupported and the answer does not already open with a refusal, the
model's own sentence is moved to the front. The model still writes the
whole answer; code only guarantees the order the reader relies on.

A request that says what it takes as given (`assumption`) has a third verdict:
``outdated — <one sentence naming the later memory>``, whose sentence opens the
answer.
"""

from __future__ import annotations

import contextvars
import re
from collections.abc import Collection
from dataclasses import dataclass


@dataclass(frozen=True)
class PremiseLine:
    """What one synthesis call declared: "supported", "unsupported" or "outdated", with the
    sentence after it and the later memory an `outdated` one cites. All "" when the line was
    off or did not parse."""

    verdict: str = ""
    sentence: str = ""
    key: str = ""


NO_LINE = PremiseLine()
# The line of the most recent synthesis call, which sets it whether or not the line was on.
LAST_PREMISE: contextvars.ContextVar[PremiseLine] = contextvars.ContextVar(
    "loom_ask_last_premise", default=NO_LINE
)

_PREMISE_LINE_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:\s*\**\s*(supported|unsupported)\s*\**\s*(?:[—:\-–]+\s*(.*))?$",
    re.IGNORECASE,
)
# The explicit form (models find a presupposition far more reliably than they
# judge it implicitly): the model first writes what
# the question takes as given, then the verdict, then the refusal sentence.
# `Premise: Priya got new shoes — unsupported — The memories do not record …`
_PREMISE_EXPLICIT_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:\s*.+?\s*[—:\-–]+\s*\**\s*(supported|unsupported)\s*\**\s*(?:[—:\-–]+\s*(.*))?$",
    re.IGNORECASE,
)
# The verdict with a note in parentheses, and what follows it: `… — supported (as of March)`.
# A hyphen separates only after a space: `not-supported (…)` is neither verdict.
_PREMISE_NOTED_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:(?:.*?(?:[—:–]|\s-+))?\s*\**\s*(supported|unsupported)\s*\**\s*"
    r"\([^()]*\)[\s*.,;—:\-–]*(.*)$",
    re.IGNORECASE,
)
# `… — outdated — On 2025-10-03 you began a night rota [user_rota], so …`. A clause that
# holds the word ("the outdated docs are used") has no separator before it.
_PREMISE_OUTDATED_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:(?:.*?(?:[—:–]|\s-+))?\s*\**\s*"
    r"(?:(?:now|partly|partially|likely|possibly)\s+)?(outdated)\s*\**\s*"
    r"(?:\([^()]*\))?\s*\**\s*(?:[.,;—:\-–]+\s*(.*))?$",
    re.IGNORECASE,
)
# A plain first word, which takes a capital letter. Names such as `user_events` and `main.py`
# do not match.
_PLAIN_WORD_RE = re.compile(r"[a-z]+(?:['’][a-z]+)?(?=[\s,])")
_CITED_RE = re.compile(r"\[([^\[\]]+)\]")
# Where an answer can stop: after a sentence and the keys cited behind it, or at a line's
# end. The number of a list's item ends no sentence.
_STOP_RE = re.compile(
    r"(?<!^\d)(?<!^\d\d)[.!?][\"'”’)*]*(?:\s*\[[^\[\]]+\])*(?=\s|$)|(?=\n)", re.MULTILINE
)

# An answer that already opens with a refusal needs no reordering.
REFUSAL_OPEN_RE = re.compile(
    r"^\W*(?:the\s+)?(?:memories|memory|records?|store)\s+(?:do|does)\s+not\s+"
    r"(?:record|mention|say|contain|show|include|have)"
    r"|^\W*(?:there\s+is\s+)?no\s+(?:memory|record)"
    r"|^\W*i\s+(?:do\s+not|don't)\s+have\s+(?:enough\s+)?(?:information|memories)"
    r"|^\W*(?:it\s+is\s+)?not\s+recorded",
    re.IGNORECASE,
)

GENERIC_REFUSAL = "The memories do not record what the question takes as given."


def instruction(infer_ok: bool = False) -> str:
    return (
        " FIRST LINE OF YOUR REPLY: `Premise: <what the question takes as given — WHO did, "
        "has or said WHAT> — supported` when the memories record exactly that person with "
        "that event or attribute; otherwise `Premise: <the same clause> — "
        "unsupported — ` followed by ONE sentence that starts with 'The memories do "
        "not record' and names what is missing. Write the clause before you judge "
        "it. "
        + (
            "A question that asks what someone would LIKELY do, be or prefer, or "
            "that asks for a judgement from what is recorded, presupposes only that "
            "the memories bear on it: mark it `supported` when they do and answer "
            "with the inference. "
            if infer_ok
            else ""
        )
        + "Then a blank line, then the answer. Under `unsupported`, the answer "
        "may state a related memory about someone or something else only if it "
        "names the difference. Do not repeat the Premise line anywhere else."
    )


def split_premise(text: str, later: Collection[str] = ()) -> tuple[str, str | None, str]:
    """Strip a leading ``Premise:`` line. Returns (answer, verdict, sentence):
    verdict is "supported" / "unsupported", or "outdated" when the prompt held
    `later` memories to compare, or None when no line is present; sentence is the
    text after the verdict, or after its note, on an unsupported or outdated
    line, or "". A ``supported`` with a note in parentheses stays in the answer,
    with no verdict, when more words follow the note or no answer is below."""
    first, _, below = text.partition("\n")
    rest = below.strip()
    m = _PREMISE_LINE_RE.match(first) or _PREMISE_EXPLICIT_RE.match(first)
    if not m:
        m = _PREMISE_NOTED_RE.match(first)
        # Words after the note may say what the answer below does not; without an answer
        # below, the note is all there is to read.
        if m and m[1].lower() == "supported" and (m[2] or not rest):
            return text, None, ""
    if not m and later:
        m = _PREMISE_OUTDATED_RE.match(first)
    if not m:
        return text, None, ""
    return rest, m[1].lower(), (m[2] or "").strip().strip("*").strip()


def _cited(text: str, keys: Collection[str]) -> str:
    """The first of `keys` that `text` cites, alone in its brackets or in a comma list."""
    named = (key.strip(" `#") for m in _CITED_RE.finditer(text) for key in m[1].split(","))
    return next((key for key in named if key in keys), "")


def _as_refusal(sentence: str) -> str:
    s = (sentence or "").strip()
    if not s:
        return GENERIC_REFUSAL
    if not REFUSAL_OPEN_RE.search(s):
        return GENERIC_REFUSAL
    if s[-1] not in ".!?":
        s += "."
    return s


def _within(text: str, room: int) -> str:
    """`text` in at most `room` characters: up to the last sentence or line that ends there,
    or the last word when none does."""
    if len(text) <= room:
        return text
    end = max((m.end() for m in _STOP_RE.finditer(text) if m.end() <= room), default=0)
    return text[: end or max(text.rfind(" ", 0, max(room + 1, 0)), 0)].rstrip()


def apply(
    answer: str, verdict: str | None, sentence: str, key: str = "", cap: int = 0
) -> tuple[str, str]:
    """Reorder so the refusal comes first when the model declared the premise
    unsupported, and what changed when it declared it outdated. Returns
    (answer, reason): reason is "" when nothing moved, "premise_<verdict>" when
    the sentence was put in front, and "premise_<verdict>:already_first" when
    the answer already opened with one; for an outdated premise, with that
    sentence or a paragraph that cites its `key`. A supported or missing verdict
    leaves the answer alone, as an outdated one without a sentence does. Behind an
    outdated premise's sentence the answer gets what `cap` characters leave (0 = all)
    and stops at the end of a sentence."""
    text = (answer or "").strip()
    if verdict == "outdated" and sentence:
        if text.casefold().startswith(sentence.casefold()) or (
            key and _cited(text.partition("\n\n")[0], {key})
        ):
            return answer, "premise_outdated:already_first"
        if cap:
            text = _within(text, cap - len(sentence) - 2)
        # The model was told that its sentence goes first, so the answer does not say it.
        return f"{sentence}\n\n{text}".strip(), "premise_outdated"
    if verdict != "unsupported":
        return answer, ""
    if not text:
        return _as_refusal(sentence), "premise_unsupported"
    if REFUSAL_OPEN_RE.search(text):
        return answer, "premise_unsupported:already_first"
    return f"{_as_refusal(sentence)} {text}", "premise_unsupported"


def read_reply(
    text: str, later: Collection[str] = (), *, refusable: bool = True
) -> tuple[str, PremiseLine]:
    """A reply's answer in the order the reader relies on, and the premise line it opened
    with. `later` holds the keys of the memories printed as later than the assumption. An
    advice request is not `refusable`: an `unsupported` it was not offered is no verdict.
    An `outdated` sentence is not in the answer: `apply` puts it in front once the answer
    has its final form."""
    answer, verdict, sentence = split_premise(text, later)
    if verdict is None or (verdict == "unsupported" and not refusable):
        return answer or sentence, NO_LINE
    if verdict == "outdated":
        # It follows a dash on the model's line and opens the answer here.
        opening = sentence
        if _PLAIN_WORD_RE.match(sentence):
            opening = sentence[:1].upper() + sentence[1:]
        return answer, PremiseLine(verdict, opening, _cited(sentence, later))
    answer, _ = apply(answer, verdict, sentence)
    return answer, PremiseLine(verdict, sentence)
