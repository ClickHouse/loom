"""The rows a person erasure's requester adds from the identifier search
(docs/architecture/speaker-erasure.md#rows-added-from-the-identifier-search): the documents
and memories a `knowledge.grep` or `memory.list` over the person's forms found, which the
preview cannot find through recorded speakers or provenance. Pure: no I/O.

A row is never taken from the search's file as it reads: the preview re-reads its current
text and keeps the lines that write one of the person's forms, as the keep-out content
test reads them (`keep_out.form_hashes`), so a forged or stale line in the file changes
nothing. Each kept row gets one label, the first rule of `label_for` that holds, and the
same fixed words on the dashboard, the CLI and `loom call`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from server.erasure.domain.keep_out import FormKind, form_hashes
from server.erasure.domain.person_hash import key_prefix
from server.knowledge.domain.doc_lines import split_lines

ADDED_PAGE_KEYS: Final = 500  # not a setting: the keys of one kind one page of a call names
MAX_ADDED_PAGES: Final = 20  # not a setting: the pages one preview call carries
ADDED_LISTED: Final = 500  # not a setting: recorded rows one answer lists
MAX_LINES: Final = 50  # not a setting: matched lines one row lists and records
LINE_CHARS: Final = 500  # not a setting: the characters of a listed line, as a grep cuts it
# The part of `preview_sha256` that covers the added rows; no namespace name holds a `+`.
ADDED_PART: Final = "+added"

AddedKind = Literal["document", "memory"]
# The labels a preview gives an added row (`label_for`).
Label = Literal[
    "covered_by_selection",
    "matched_item",
    "matched_name_only",
    "not_erased_outside",
    "head_kept",
    "erased_whole",
]
# A receipt's label: a preview's, or `head_clear`, which the step gives a repository's
# document once it purged below a head that no longer names the person.
ReceiptLabel = Label | Literal["head_clear"]
# What the erasure did with a kept row: erased with every version, the person's units
# removed, a repository's head kept with the versions below it purged, left to a legal
# hold until its release, or found removed already.
Outcome = Literal["erased", "units_removed", "head_kept", "held", "already_removed"]
# What a key the preview did not record answers: one it cannot read or that does not
# exist (one answer for both), or one whose current text holds none of the forms.
Unrecorded = Literal["missing", "no_match"]
# The labels whose rows `speaker.added` changes.
ERASING: Final[frozenset[Label]] = frozenset({"matched_item", "erased_whole", "head_kept"})

LABEL_WORDS: Final[Mapping[ReceiptLabel, str]] = {
    "covered_by_selection": "covered by this preview's selection",
    "matched_item": "the person's item: only their units removed",
    "matched_name_only": "matched by name only: left; a fresh preview reaches it",
    "not_erased_outside": (
        "not erased by this request: outside the namespaces where it erases added rows"
    ),
    "head_kept": "current text not erased: its repository writes it; edit the file",
    "head_clear": (
        "current text no longer holds the person's identifiers or names: versions below it purged"
    ),
    "erased_whole": "erased whole, every author's text",
}
ROW_ERASED_WORDS: Final = "erased with every version"
SYNCED_CLAUSE: Final = (
    "and kept out of later syncs while it holds the person's identifiers or names"
)
# Beside a listed row whose lines that matched are gone from its current text since it
# was added: some of them, counted before LINE_GONE (`gone_line`), or every one.
LINE_GONE: Final = "no longer in its current text"
NO_LINE_LEFT: Final = "no line that matched is still in its current text"
NOT_SEARCHED_LINE: Final = (
    "this namespace is not searched by this preview: the person's other items there are not erased"
)
FOLLOW_UP_LINE: Final = (
    "Follow up from this erasure's Preview again within 89 days of its request, or later "
    "with `loom erasure speaker preview --from-preview` from a preview file kept with "
    "`loom erasure speaker erase --keep-preview` (a confirmation on the tab keeps none); "
    "without a follow-up, the revision the edit replaces leaves by the retired-version "
    "purge (`knowledge_retired_version_purge_seconds`), never while it is 0."
)
OUTCOME_WORDS: Final[Mapping[Outcome, str]] = {
    "erased": ROW_ERASED_WORDS,
    "units_removed": "the person's units removed",
    "head_kept": "current text kept, versions below it purged",
    "held": "on legal hold: left until the hold is released",
    "already_removed": "already removed",
}
UNRECORDED_WORDS: Final[Mapping[Unrecorded, str]] = {
    "missing": "not found, or not readable by you",
    "no_match": "no line of its current text holds the person's identifiers or names",
}


def words_of(label: Label, kind: AddedKind, *, synced: bool) -> str:
    """The fixed words of a row's label: an erased memory is erased with every version,
    and a synced document so erased is also kept out of later syncs."""
    if label != "erased_whole":
        return LABEL_WORDS[label]
    if kind != "document":
        return ROW_ERASED_WORDS
    return f"{LABEL_WORDS[label]}, {SYNCED_CLAUSE}" if synced else LABEL_WORDS[label]


def gone_line(gone: int, recorded: int) -> str:
    """What a listed row says of its `recorded` matched lines, `gone` of which its current
    text no longer holds: nothing, how many (LINE_GONE), or that none is left
    (NO_LINE_LEFT)."""
    if not gone:
        return ""
    if gone >= recorded:
        return NO_LINE_LEFT
    return f"{gone:,} {'line' if gone == 1 else 'lines'} {LINE_GONE}"


def outcome_words(outcome: Outcome, label: str) -> str:
    """The fixed words of a receipt's row, the same on the dashboard and the CLI: by its
    outcome, except a repository's document whose head the step found clear of the person
    (`head_clear`), recorded `erased` while its current text stays, by its label."""
    if outcome == "erased" and label == "head_clear":
        return LABEL_WORDS["head_clear"]
    return OUTCOME_WORDS[outcome]


@dataclass(frozen=True, slots=True)
class MatchedLine:
    number: int  # from 1, as knowledge.get `lines` counts it
    text: str  # the whole line, which `line_sha256` hashes; a listing cuts it (`shown`)
    kind: FormKind  # how the line writes the person: the first form found

    @property
    def shown(self) -> str:
        """The line as an answer lists it: cut to LINE_CHARS, marked with "…"."""
        return self.text if len(self.text) <= LINE_CHARS else f"{self.text[:LINE_CHARS]}…"


def matched_lines(org: str, text: str, forms: Mapping[str, FormKind]) -> tuple[MatchedLine, ...]:
    """Each line of `text` that writes one of the person's forms (`forms`: their hashes,
    as `keep_out.form_kinds` keys them, each with how it writes the person), with its
    number as knowledge.get numbers it (`split_lines`) and the kind of the first form found
    on it, at most MAX_LINES. Case follows the keep-out content test: an email or a mention
    in any case, a login as written."""
    if not forms:
        return ()
    out: list[MatchedLine] = []
    for number, line in enumerate(split_lines(text), start=1):
        kind = next((forms[h] for h in form_hashes(org, line) if h in forms), None)
        if kind is not None:
            out.append(MatchedLine(number, line, kind))
            if len(out) == MAX_LINES:
                break
    return tuple(out)


def line_sha256(org: str, line: str) -> str:
    """A matched line as the preview record keeps it: keyed by the org as `person_hash`
    is, never the text. A confirmation finds it again by hashing the current lines."""
    return hashlib.sha256(f"{key_prefix(org)}line:{line.strip()}".encode()).hexdigest()


def line_hashes(org: str, text: str) -> frozenset[str]:
    """The hash of every line of `text` (`line_sha256`)."""
    return frozenset(line_sha256(org, line) for line in split_lines(text))


@dataclass(frozen=True, slots=True)
class AddedFacts:
    """What decides an added row's label."""

    # The preview listed or found it (a document matched past its cap, a derived row it
    # recorded), or the requester left it out of the preview.
    covered: bool
    # This request may erase rows of its namespace: one the preview searched, or for an
    # org-wide requester one it administers.
    erasable: bool
    # How the person's matching takes a discussion document: their item by a strong key,
    # by a name alone, or not at all.
    match: Literal["item", "name_only", ""]
    repo_file: bool  # a repository's document, which its repository writes again


def label_for(f: AddedFacts) -> Label:
    """The first rule that holds: covered by the selection; outside what this request may
    erase; the person's item (only their units go), or by a name alone (left); a
    repository's document, whose head its repository writes again; else erased whole."""
    if f.covered:
        return "covered_by_selection"
    if not f.erasable:
        return "not_erased_outside"
    if f.match == "item":
        return "matched_item"
    if f.match == "name_only":
        return "matched_name_only"
    if f.repo_file:
        return "head_kept"
    return "erased_whole"


def needs_entry(label: str, *, synced: bool) -> bool:
    """Whether a kept row needs a keep-out entry in its namespace: the person's item
    (their later units stay out) or a synced document erased whole (it stays out while a
    version holds their forms). An erased memory or upload needs none."""
    return label == "matched_item" or (label == "erased_whole" and synced)


def token(namespace: str, key: str) -> str:
    """A row as the request's leave-outs and the CLI name it: NS/address or NS/memory_id."""
    return f"{namespace}/{key}"


def parse_token(value: str) -> tuple[str, str]:
    """(namespace, key) of a `token`. ValueError for one that names no namespace or key."""
    ns, sep, key = value.partition("/")
    if not sep or not ns or not key:
        raise ValueError(f"{value!r}: give NS/ADDRESS or NS/MEMORY_ID as an added row reads")
    return ns, key


__all__ = [
    "ADDED_LISTED",
    "ADDED_PAGE_KEYS",
    "ADDED_PART",
    "ERASING",
    "FOLLOW_UP_LINE",
    "LABEL_WORDS",
    "LINE_GONE",
    "MAX_ADDED_PAGES",
    "MAX_LINES",
    "NOT_SEARCHED_LINE",
    "NO_LINE_LEFT",
    "OUTCOME_WORDS",
    "ROW_ERASED_WORDS",
    "SYNCED_CLAUSE",
    "UNRECORDED_WORDS",
    "AddedFacts",
    "AddedKind",
    "Label",
    "MatchedLine",
    "Outcome",
    "ReceiptLabel",
    "Unrecorded",
    "gone_line",
    "label_for",
    "line_hashes",
    "line_sha256",
    "matched_lines",
    "needs_entry",
    "outcome_words",
    "parse_token",
    "token",
    "words_of",
]
