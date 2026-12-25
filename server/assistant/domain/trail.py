"""The quality trail of one assistant answer: five figures its ledger row carries once its
checks ran (docs/architecture/assistant.md, "Quality trail"). Pure."""

from __future__ import annotations

import re
from typing import Final

from server.assistant.domain.support import NONE, SUPPORTED, UNCHECKED, UNSUPPORTED

LONG_SENTENCE_WORDS: Final = 30  # not a setting: the trail's fixed readability bar
TRAIL_KEYS: Final = (
    "out_support",
    "out_abstain",
    "out_citation_refused",
    "out_words",
    "out_long_sentences",
)
_GRADES: Final = frozenset({SUPPORTED, UNSUPPORTED, UNCHECKED, NONE})
# Fenced code (an unclosed fence runs to the end) and citations are not prose. A
# citation's text stops at the next bracket, so a scan never passes the next citation.
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_CITATION = re.compile(r"\[(?:memory|doc|help|code):[^\[\]\n]*\]")
# "don't" and "end-to-end" are one word each.
_WORD = re.compile(r"\w+(?:['’-]\w+)*")
# A sentence ends at a line break, which also drops a numbered item's ordinal, and at
# ., ! or ? before a space: a heading, a table row or a list item never runs into the next.
_BREAK = re.compile(r"(?:\A|\n)\s*(?:\d+[.)]\s+)?|(?<=[.!?])[ \t]+")


def trail_args(
    answer: str, *, support: str, abstained: bool, citation_refused: bool
) -> dict[str, str]:
    """The trail of `answer`, keyed as `TRAIL_KEYS`: its support grade (`unchecked` for an
    unknown one), whether it abstained, whether a citation or a name failed its check, and
    its words and the sentences longer than `LONG_SENTENCE_WORDS` words, fenced code and
    citations left out."""
    prose = _CITATION.sub("", _FENCE.sub("\n", answer))
    counts = [len(_WORD.findall(s)) for s in _BREAK.split(prose)]
    return {
        "out_support": support if support in _GRADES else UNCHECKED,
        "out_abstain": "true" if abstained else "false",
        "out_citation_refused": "true" if citation_refused else "false",
        "out_words": str(sum(counts)),
        "out_long_sentences": str(sum(n > LONG_SENTENCE_WORDS for n in counts)),
    }
