"""What a request says it takes as given, and the memories dated after the one that
recorded it.

"Since I'm free on Friday afternoons, can you plan …" is answered on a fact a memory
records. The premise line (`premise_line`) asks whether a memory records it, and one does,
so nothing tells the model that a later memory ends it. For such a request memory.ask finds
the memory that recorded the clause and prints the memories dated after that one under the
question, for the model to compare in the first line it writes.

A request that names no assumption gives `stated` "" and keeps its prompt. A time or an
event after `since` is none: the clause must state what holds now. Pure; no LLM.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from server.memory.domain.ask_attribution import topic_tokens
from server.memory.domain.search_types import RowKey, hit_row_key

MAX_LATER = 8  # later rows printed under the question
LATER_READ = 24  # rows the second search reads to find them
# How the log line that names those rows starts; bench/stale_memory.py reads it.
LATER_ROWS = "memory.ask: later rows under the question:"

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
# "Since <clause>, can you …": the clause opens a sentence or follows a comma, the request
# comes after it.
_GIVEN_RE = re.compile(
    r"(?:^|,\s+)(?:since|because|given that|now that|seeing that|considering that)\s+"
    r"(?P<given>[^.!?]{12,300}?)(?:,|\s—)\s*(?:then\s+|so\s+)?"
    r"(?P<asked>(?:can|could|would|will|should|do|does|did|is|are|what|which|how|where|when|who"
    r"|please|help|give|suggest|recommend|plan|write|make|draft|design|outline|list|show|tell"
    r"|find|create)\b.*)",
    re.IGNORECASE,
)
# "Since I moved, how many jobs have I had?" asks about the past: `since` is a time there.
_PAST_RE = re.compile(
    r"^(?:did|when|who)\b"
    r"|^(?:how (?:many|much|long|often)|what|which|where)\b.*"
    r"\b(?:did|has|have|had|was|were|changed|happened)\b",
    re.IGNORECASE,
)
# The clause must state what holds now, not name a time ("since last Tuesday's deploy",
# "since we moved").
_ADVERBS = (
    r"(?:(?:also|already|always|often|only|just|now|still|never|last|first|then|all|both|\w+ly)"
    r"\s+){0,2}+"
)
# A verb after I, you, we or they that tells an event. The ones whose present form is the
# same ("we cut", "we set") count as past: a clause refused gets the prompt without a block.
_PAST_VERB = (
    r"(?:\w+[^e\s]ed|agreed|won(?!['’]t)|(?:was|were|had|did|could)(?:n['’]t)?"
    r"|(?:re|un|over)?(?:ate|became|began|bought|broke|brought|built|came|caught|chose|cut|dealt"
    r"|did|drank|drew|drove|fell|felt|flew|forgot|found|gave|got|grew|heard|held|hit|kept|knew|led"
    r"|left|let|lost|made|meant|met|paid|put|quit|ran|read|rode|rose|said|sat|saw|sent|set|shut"
    r"|slept|sold|spent|split|spoke|stood|stuck|taught|thought|threw|told|took|understood|went"
    r"|woke|wore|wrote))"
)
_STATE_RE = re.compile(
    r"^(?:(?:I|you|we|they)"
    r"(?:['’](?:m|re|ve|ll)\b|\s+" + _ADVERBS + r"(?!" + _PAST_VERB + r"\b)[a-z]+)"
    r"|(?:he|she|it)['’]s\b"
    r"|(?:he|she|it|the user)\s+" + _ADVERBS + r"(?!was\b)[a-z]+s\b"
    r"|(?:(?!(?:that|which|who|when|where|I|you|we|they|he|she|it)\b)[\w'’&-]+\s+){1,6}?"
    r"(?:(?:is|are|has|have|does|do)(?:n['’]t)?|can(?:['’]t|not)?|will|won['’]t)\b)",
    re.IGNORECASE,
)
_OWN_RE = re.compile(r"\b(?:I|my|me|mine|the user)\b", re.IGNORECASE)
# "I work from home", not "my wife is at home" or "the user's wife is at home".
_OF_ASKER_RE = re.compile(r"(?:I|the user)\b(?!['’]s\b)", re.IGNORECASE)
# Nearly every extracted fact says "The user …", so the word tells no two facts apart.
_ASKER = {"user"}


def stated(question: str) -> str:
    """What the request says it takes as given, in its own words; "" when it says nothing."""
    for sentence in _SENTENCE_RE.split(question):
        m = _GIVEN_RE.search(sentence.strip())
        if m and _STATE_RE.search(m["given"]) and not _PAST_RE.search(m["asked"]):
            return m["given"].strip()
    return ""


def words_restated(given: str, text: str) -> int:
    """The most words of `given` one sentence of `text` holds; 0 below two, or below half."""
    asked = topic_tokens(given, _ASKER)
    shared = max(len(asked & topic_tokens(s, _ASKER)) for s in _SENTENCE_RE.split(text))
    return shared if shared >= 2 and 2 * shared >= len(asked) else 0


def is_own(given: str) -> bool:
    """Whether the clause speaks of the asker, so that another user's memory cannot record it."""
    return bool(_OWN_RE.search(given))


def is_about_asker(given: str) -> bool:
    """Whether the asker is the clause's subject, so that a memory about another person cannot
    record it."""
    return bool(_OF_ASKER_RE.match(given))


def is_later(date: str, than: str) -> bool:
    """Two dates as the prompt prints them: by the minute when both have a time, else by the day."""
    if "undated" in (date, than):
        return False
    size = 16 if len(date) == len(than) == 16 else 10
    return date[:size] > than[:size]


def written_before(written: str, than: str) -> bool:
    """Two hits' `created_at`, to the day when one holds only a day. False when a hit has
    none (a chunk, a digest): its date alone decides."""
    size = min(len(written), len(than), 19)
    return size >= 10 and written[:size].replace("T", " ") < than[:size].replace("T", " ")


@dataclass(frozen=True)
class Assumption:
    """What a request takes as given, the memory that recorded it and the rows dated after
    that one. A row is held by its whole key: one memory key can name an old and a new row,
    written in two sessions."""

    given: str
    recorded_by: RowKey
    recorded_on: str  # as the prompt prints it
    namespace: str  # the request's, which a hit that names none is of
    later: frozenset[RowKey]

    def holds(self, row: Any) -> bool:
        return hit_row_key(row, self.namespace) in self.later

    def among(self, rows: Iterable[Any]) -> Assumption | None:
        """With the later rows the window still holds. None when it holds none, and when the
        recording memory left it or no longer says the words: a later memory can retire a
        fact and mask the sentence of a digest, and the model could not check a key it is
        told of but not shown."""
        keyed = [(hit_row_key(m, self.namespace), m) for m in rows]
        shown = self.later.intersection(key for key, _ in keyed)
        recorded = any(
            key == self.recorded_by and words_restated(self.given, m.content_excerpt or "")
            for key, m in keyed
        )
        return replace(self, later=shown) if shown and recorded else None

    def heading(self) -> str:
        """The lines above the later rows. The clause is the caller's own text, which the
        question line prints too, so it is not fenced."""
        return (
            f'The question takes this as given: "{self.given}".\n'
            f"The memory that recorded it: [{self.recorded_by.memory_key}], "
            f"dated {self.recorded_on}.\n"
            "Memories dated after that one:"
        )


def instruction(*, unrecorded: bool, max_chars: int = 0) -> str:
    """The premise line's note for a request with an assumption, in place of
    `premise_line.instruction`. It asks for the comparison of the named memories and says
    what is no reason for doubt. `unrecorded` offers the `unsupported` verdict too, which an
    advice request never gets. `max_chars` is the length a note above asks for, 0 when none
    does."""
    return (
        " FIRST LINE OF YOUR REPLY: `Premise: <what the question takes as given> — <verdict>`. "
        "This verdict decides over every premise rule above: a premise a memory records can "
        "still be out of date. The lines under the question quote what it takes as given, name "
        "the memory that recorded it and print the memories dated after that one. Any order "
        "stated above holds within each of the two lists of memories, not across them. Judge "
        "only the quoted words, and ask one thing of each later memory: can it be true at the "
        "same time as the quoted words? It need not mention them: it conflicts when it gives "
        "another value, ends or replaces what they rest on, or puts the person in a situation "
        "they exclude. When one conflicts, the verdict is `outdated — ` followed by ONE "
        "sentence that says what that later memory records, its date and its [memory_key], and "
        "what it changes about the quoted words; when two later memories disagree, the newer "
        "one decides. When every later memory can be true together with the quoted words, the "
        "verdict is `supported`: a later memory about another matter, the age of a memory and "
        "the lack of a newer confirmation are no reason for doubt, so answer as asked and "
        "mention none of them. "
        + (
            "When no memory, the named one included, records the quoted words of that person, "
            "the verdict is `unsupported — ` followed by ONE sentence that starts with 'The "
            "memories do not record' and names what is missing; the answer may then state a "
            "related memory only if it names the difference. "
            if unrecorded
            else ""
        )
        + "Then a blank line, then the answer. Under `outdated` your sentence is put in front of "
        "the answer, before anything another rule asks for first, so do not repeat it: answer "
        "for the situation the later memory describes, say which part of the request no longer "
        "applies, and give the plan as asked at most as what to do if the quoted words still "
        "hold. "
        + (
            f"Your sentence counts toward the {max_chars} characters asked for above: keep it "
            "and the answer together within them. "
            if max_chars > 0
            else ""
        )
        + "Do not repeat the Premise line anywhere else."
    )
