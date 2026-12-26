"""The premise verdict rides the synthesis call.

When a question presupposes a person, event or attribute no memory records, the
refusal has to come first: on conversation QA the judge accepted every answer that opened
with a refusal (even when it went on to state a related fact) and failed most of
those that opened with an assertion. A prose rule asking for that order moved the
correction first only 41 percent of the time.

This module makes the verdict a structured line the model must write before
the answer, the same way the model declares its evidence:
``Premise: supported`` or ``Premise: unsupported — <one sentence saying what
no memory records>``. The line is stripped from the answer, except for words that
say more than the verdict, which open it without the label; when it says
unsupported and the answer does not already open with a refusal, the
model's own sentence is moved to the front. The model still writes the
whole answer; code only guarantees the order the reader relies on.
"""

from __future__ import annotations

import contextvars
import re

# The verdict of the most recent synthesis call: "supported", "unsupported",
# or None when the call did not run with the line on or the line gave
# neither plainly. Read by ask() right after each _synthesize call.
LAST_PREMISE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "loom_ask_last_premise", default=None
)

_PREMISE_LINE_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:\s*\**\s*(supported|unsupported)\s*\**\s*(?:[—:\-–]+\s*(.*))?$",
    re.IGNORECASE,
)
# The explicit form (models find a presupposition far more reliably than they
# judge it implicitly): the model first writes what
# the question takes as given, then the verdict, then the refusal sentence.
# `Premise: Priya got new shoes — unsupported — The memories do not record …`
# A hyphen inside a word is no separator: `not-supported` is not `supported`.
_PREMISE_EXPLICIT_RE = re.compile(
    r"^\s*\**\s*premise\s*\**\s*:\s*.+?\s*[—:\-–]+(?:\s|(?<!\w-))\s*\**\s*"
    r"(supported|unsupported)\s*\**\s*(?:[—:\-–]+\s*(.*))?$",
    re.IGNORECASE,
)
# Every other verdict, read without asterisks: words that limit it (`partly supported`), or a
# note, a citation, a stop or more words after it (`supported (as of March), but it no longer
# holds`). The words are a closed list, so an answer that itself opens with `Premise:` stays
# as it is.
_PREMISE_QUALIFIED_RE = re.compile(
    r"^premise\s*:\s*(?:(.+?)\s*(?:[—:–]|\s-+)\s*)?"
    r"((?:(?:not|no longer|only|partly|partially|mostly|largely|fully|well|still"
    r"|directly|explicitly|clearly)[\s-]+){0,2}(?:un)?supported)\b\s*(.*)$",
    re.IGNORECASE,
)
# What may follow a verdict and limits nothing: `by the memories`, notes and citations, and
# the punctuation that ends them.
_NOTES_RE = re.compile(
    r"^(?:by\b(?:\s+(?:the\s+)?(?:memories|memory|records?)\b)?)?"
    r"(?:\s*(?:\([^()]*\)|\[[^\[\]]*\]))*[\s.,;—:\-–]*",
    re.IGNORECASE,
)
_SEPARATOR_RE = re.compile(r"(?:[.;,:—–]|\s-)[\s.;,:—–\-]*")
_CITATION_RE = re.compile(r"\[[^\[\]\s]+\]")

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


def _capitalised(s: str) -> str:
    return s[:1].upper() + s[1:]


def split_premise(text: str) -> tuple[str, str | None, str]:
    """Strip a leading ``Premise:`` line. Returns (answer, verdict, sentence):
    verdict is "supported" / "unsupported" or None when no line is present;
    sentence is the text after the verdict on an unsupported line, or only its refusal
    when a note or other words come first, or "". A line that says more than its verdict
    (``partly supported``, words after the note of a ``supported``, or a note with no
    answer below) opens the answer as a plain sentence, with no verdict."""
    first, _, below = text.partition("\n")
    # With single spaces, as a long run of them would make the patterns backtrack for seconds.
    first, rest = " ".join(first.split()), below.strip()
    m = _PREMISE_LINE_RE.match(first) or _PREMISE_EXPLICIT_RE.match(first)
    if m:
        return rest, m[1].lower(), (m[2] or "").strip().strip("*").strip()
    # Without asterisks, as the cut at the label would leave one of a bold pair behind.
    m = _PREMISE_QUALIFIED_RE.match(" ".join(first.replace("*", "").split()))
    if not m:
        return text, None, ""
    clause, verdict, more = (m[1] or "").strip(), m[2].lower(), m[3]
    after_notes = _NOTES_RE.sub("", more)
    sentence = ""
    if verdict == "unsupported":
        # A few words may stand before the refusal: `as stated — The memories do not record …`.
        starts = (0, *(sep.end() for sep in _SEPARATOR_RE.finditer(after_notes)))
        tails = (after_notes[i:] for i in starts)
        sentence = next(filter(REFUSAL_OPEN_RE.search, tails), "")
    elif verdict != "supported" or after_notes or not rest:
        # Code cannot tell whether the answer below repeats these words, so the reader gets them.
        said = f"{clause}: {verdict}" if clause else verdict
        source = "" if more.lower().startswith("by ") else " by the memories"
        gap = " " if more and more[0] not in ".,;:" else ""
        return _capitalised(f"{said}{source}{gap}{more}\n\n{rest}").strip(), None, ""
    # An answer that cites nothing is asked again on a stronger model, so it takes the
    # citations of its line.
    cites = [] if "[" in rest else [c for c in _CITATION_RE.findall(more) if c not in sentence]
    return " ".join([rest, *cites]).strip(), verdict, sentence


def _as_refusal(sentence: str) -> str:
    s = (sentence or "").strip()
    if not s:
        return GENERIC_REFUSAL
    if not REFUSAL_OPEN_RE.search(s):
        return GENERIC_REFUSAL
    if s[-1] not in ".!?":
        s += "."
    return _capitalised(s)


def apply(answer: str, verdict: str | None, sentence: str) -> tuple[str, str]:
    """Reorder so the refusal comes first when the model declared the premise
    unsupported. Returns (answer, reason): reason is "" when nothing moved,
    "premise_unsupported" when the refusal sentence was put in front, and
    "premise_unsupported:already_first" when the answer already opened with
    one. A supported or missing verdict leaves the answer alone."""
    text = (answer or "").strip()
    if verdict != "unsupported":
        return answer, ""
    if not text:
        return _as_refusal(sentence), "premise_unsupported"
    if REFUSAL_OPEN_RE.search(text):
        return answer, "premise_unsupported:already_first"
    return f"{_as_refusal(sentence)} {text}", "premise_unsupported"
