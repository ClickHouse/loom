"""Whether a text restates one of a person's private notes, a sentence at a time.

A session that saved or read a private note also says it: in a turn, in the output of a
command, in the answer of a tool. What the session leaves the team is cut by the sentence,
so the sentence beside the note stays. A sentence restates a note when nearly all of its
words stand together in the note (`_passages`), or when it holds nearly all the words of one
of the note's sentences. A paraphrase in other words is not found.

A person may hold thousands of notes, so a sentence is compared only with those that can
match. A text that holds all but a fifth of n words holds one of any n // 5 + 1 of them:
the rarest are looked up, and the index passes over no note the full comparison finds."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from pydantic import BaseModel

from server.memory.domain.session_echoes import _STOP, _norm, _words

# Where a sentence ends: after its mark, at a line's end (written as an escape inside a JSON
# text too), and at the quotes of a JSON text, which stays JSON when a string of it is cut:
# a quote keeps the backslashes that a JSON text inside another has before it. A number, true,
# false or null ends before the next string.
_BREAK_RE = re.compile(
    r"((?<=[.!?])\s+|(?<=[。！？])\s*|[\r\n]+|(?:\\[nrt])+"
    r'|[\[{]\s*\\*"|(?<!\\)\\*"\s*[,:\]}](?:[\s,:\[{\]}]|\\+(?="))*"?'
    r'|(?:(?<=\d)|\b(?:true|false|null))\s*,\s*\\*")'
)
# Four letters in a row of a script written without spaces: Thai to Khmer, kana, Han.
_UNSPACED_RE = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff]{4}")
_WORD_RE = re.compile(r"\w+")
# A sentence of another alphabet is looked for by its runs of as many characters as the
# shortest one compared has: two words of a letter each.
_RUN_CHARS = 3
# Fewer words than this restate a note only as they stand in it, side by side.
_SHARE_MIN_WORDS = 3
# A word that is looked for by itself: a secret or a name, not a common word.
_NAME_RE = re.compile(r"(?=.*\d).{6,}")
# A key that is unlikely as plain text: a path, a name with a number in it, or one of three
# words. `follow-up` and `release-notes` are ordinary words, and so is a date.
_KEY_RE = re.compile(r"(?!.* )(?=.*[a-z])(?:.*[/:].*|(?=.*\d).{6,}|(?:[^._+-]+[._+-]+){2}.+)")
_KEY_PART_RE = re.compile("[/:]")
_CITED_CHARS = 1000  # of a word's end, where a longer key is not looked for
# How many words of a note a sentence is compared with at once. A longer note holds most of
# the common words of its project, so finding a sentence's words anywhere in it says nothing.
_PASSAGE_WORDS = 40


@dataclass(frozen=True, slots=True)
class NoteText:
    """A text as it is compared: its content words with the parts of a joined one, those
    words in order as they were written, and how many different ones that is."""

    words: frozenset[str]
    text: str
    size: int

    @classmethod
    def of(cls, text: str) -> NoteText:
        said = [w for w in _norm(text).split() if w not in _STOP]
        return cls(frozenset(_words(text)), " ".join(said), len(set(said)))

    @classmethod
    def joined(cls, parts: Sequence[NoteText]) -> NoteText:
        text = " ".join(p.text for p in parts)
        return cls(frozenset().union(*(p.words for p in parts)), text, len(set(text.split())))


_NOTHING = NoteText(frozenset(), "", 0)


@dataclass(frozen=True, slots=True)
class Notes:
    """A person's private notes, indexed. Empty, it finds nothing."""

    # Each passage of a note under all its words, with those of them that tell something
    # private, and each sentence of one under its rarest.
    by_word: dict[str, list[tuple[NoteText, frozenset[str]]]] = field(default_factory=dict)
    by_rare: dict[str, list[NoteText]] = field(default_factory=dict)
    # Each sentence written in another alphabet, which has no content words here, under all
    # its runs of characters and under its rarest.
    by_run: dict[str, list[str]] = field(default_factory=dict)
    by_rare_run: dict[str, list[str]] = field(default_factory=dict)
    # The key each note is held under, by the key as it is compared.
    keys: dict[str, str] = field(default_factory=dict)
    # Each sentence of a text that moved to the team, which repeats no note.
    of_team: frozenset[tuple[NoteText, str]] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.by_word or self.by_run or self.keys)


def index(texts: Iterable[str], keys: Iterable[str] = (), moved: Iterable[str] = ()) -> Notes:
    """The notes `texts`, held under `keys`, less each sentence of the texts that `moved` to
    the team: an earlier text of such a note is still one of `texts`. A sentence that differs
    from the team's in one word stays, since that word may be a secret. A key that a text may
    say without naming the note is not looked for (`_KEY_RE`)."""
    by_word: dict[str, list[tuple[NoteText, frozenset[str]]]] = defaultdict(list)
    parts: dict[str, NoteText] = {}
    foreign: dict[str, None] = {}
    of_team = frozenset(sentence for text in moved for sentence in _sentences(text))
    team_words = frozenset[str]().union(*(said.words for said, _ in of_team))
    for text in dict.fromkeys(texts):
        written = _sentences(text)
        private = [sentence for sentence in written if sentence not in of_team]
        foreign |= dict.fromkeys(other for _, other in private if other)
        own = [said for said, _ in private if said.size]
        passages = [(passage, passage.words) for passage in _passages(own)]
        sentences = [said for said, _ in written if said.size]
        if len(own) < len(sentences):  # one may say a private sentence with the team's
            joined = ((passage, passage.words - team_words) for passage in _passages(sentences))
            passages += [(passage, telling) for passage, telling in joined if telling]
        for entry in passages:
            for word in entry[0].words:
                by_word[word].append(entry)
        before = _NOTHING  # the team's sentence too: it may be the name of a secret
        for said, other in written:
            if said.size and (said, other) not in of_team:
                part = _after_its_name(before, said)
                if part.size > 1 or (len(own) == 1 and _NAME_RE.fullmatch(part.text)):
                    parts[part.text] = part
            before = said if said.size else before
    by_rare: dict[str, list[NoteText]] = defaultdict(list)
    for part in parts.values():
        for word in _rarest(part.words, by_word):
            by_rare[word].append(part)
    by_run: dict[str, list[str]] = defaultdict(list)
    for sentence in foreign:
        for run in _runs(sentence):
            by_run[run].append(sentence)
    by_rare_run: dict[str, list[str]] = defaultdict(list)
    for sentence in foreign:
        by_rare_run[_rarest_run(_runs(sentence), by_run)].append(sentence)
    named = {_norm(key): key for key in keys}
    return Notes(
        dict(by_word),
        dict(by_rare),
        dict(by_run),
        dict(by_rare_run),
        {norm: key for norm, key in named.items() if _KEY_RE.fullmatch(norm)},
        of_team,
    )


def _sentences(text: str) -> list[tuple[NoteText, str]]:
    """The sentences of `text`, each as its words are compared and as `_foreign` is."""
    written = _BREAK_RE.split(unicodedata.normalize("NFC", text))[::2]
    return [(NoteText.of(sentence), _foreign(sentence)) for sentence in written]


def _passages(sentences: Sequence[NoteText]) -> Iterator[NoteText]:
    """The runs of neighbouring sentences a note is compared by: each as many as hold
    `_PASSAGE_WORDS` words, and two at the least, since an agent makes one of two."""
    reached = 0
    for start in range(len(sentences)):
        end, words = start, 0
        while end < len(sentences) and (
            end < start + 2 or words + sentences[end].size <= _PASSAGE_WORDS
        ):
            words += sentences[end].size
            end += 1
        if end > reached:  # else it stands inside the passage before
            yield NoteText.joined(sentences[start:end])
            reached = end


def _after_its_name(before: NoteText, said: NoteText) -> NoteText:
    """`said`, after the sentence `before` it when it is one name or secret: a password in a
    field or on a line of its own says something only beside what it is called."""
    if before.size and said.size == 1 and _NAME_RE.fullmatch(said.text):
        return NoteText.joined([before, said])
    return said


def _foreign(sentence: str) -> str:
    """`sentence` as one with letters of another alphabet is compared; '' for one with none,
    and for one too short to say something."""
    if sentence.isascii() or not any(c > "\x7f" and c.isalpha() for c in sentence):
        return ""
    words = _WORD_RE.findall(sentence.casefold())
    text = " ".join(words)
    return text if len(words) > 1 or _UNSPACED_RE.search(text) else ""


def _rarest(words: frozenset[str], by_word: Mapping[str, Sequence[object]]) -> list[str]:
    """Those of `words` the fewest passages hold, one of which is in every text that holds all
    but a fifth of them."""
    return sorted(words, key=lambda w: len(by_word.get(w, ())))[: len(words) // 5 + 1]


def _runs(sentence: str) -> set[str]:
    return {sentence[i : i + _RUN_CHARS] for i in range(len(sentence) - _RUN_CHARS + 1)}


def _rarest_run(runs: set[str], by_run: dict[str, list[str]]) -> str:
    return min(runs, key=lambda run: len(by_run.get(run, ())))


def _within(part: NoteText, whole: NoteText) -> bool:
    """Whether `whole` says what `part` says."""
    if part.size >= _SHARE_MIN_WORDS:
        return len(part.words - whole.words) <= len(part.words) // 5
    return f" {part.text} " in f" {whole.text} "


def _told(sentence: str, said: NoteText, before: NoteText, notes: Notes) -> bool:
    """Whether `sentence`, compared as `said`, restates a note; one name or secret together
    with what was said `before` it. That was judged by itself, so the two restate only a text
    that holds the name."""
    other = _foreign(sentence)
    if (said, other) in notes.of_team:
        return False
    whole = _after_its_name(before, said)
    name = frozenset[str]() if whole is said else said.words
    if whole.size > 1 and any(
        name <= passage.words and _within(whole, passage) and not said.words.isdisjoint(telling)
        for word in _rarest(whole.words, notes.by_word)
        for passage, telling in notes.by_word.get(word, ())
    ):
        return True
    if any(
        name <= part.words and _within(part, whole)
        for word in whole.words
        for part in notes.by_rare.get(word, ())
    ):
        return True
    if notes.keys and any(_keys_in(said.text, notes)):
        return True
    return bool(other and notes.by_run) and _told_abroad(other, notes)


def _told_abroad(other: str, notes: Notes) -> bool:
    """`_told` for a sentence of another alphabet: one that is part of a note's sentence holds
    no run that sentence lacks, and one that a note's sentence is part of holds its rarest."""
    runs = _runs(other)
    return any(
        other in note for note in notes.by_run.get(_rarest_run(runs, notes.by_run), ())
    ) or any(note in other for run in runs for note in notes.by_rare_run.get(run, ()))


def _keys_in(text: str, notes: Notes) -> Iterator[str]:
    """The keys of `notes`, as they are compared, that a word of the normalised `text` is, or
    ends with after a `/` or a `:`, as Loom names a note to an agent
    (`[memory:<home>/<key>]`)."""
    for word in text.split():
        end = word[-_CITED_CHARS:]
        parts = (end[m.end() :] for m in _KEY_PART_RE.finditer(end))
        yield from (key for key in (word, *parts) if key in notes.keys)


def named(value: Any, notes: Notes) -> dict[str, str]:
    """Those of `notes.keys` that a string anywhere in `value` names."""
    found = (key for text in _strings(value) for key in _keys_in(_norm(text), notes))
    return {key: notes.keys[key] for key in found}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, held in value.items():
            yield str(name)
            yield from _strings(held)
    elif isinstance(value, list | tuple):
        for held in value:
            yield from _strings(held)
    elif isinstance(value, BaseModel):
        for name in value.model_fields_set:
            yield from _strings(getattr(value, name))


def cut[T](value: T, notes: Notes) -> T:
    """`value` with every string in it, whatever holds it, less the sentences that restate
    one of `notes` or name its key, and otherwise as it was. A string nothing is left of is
    '', and so is a number a note holds: a list loses it, and a tuple keeps its places. An
    entry whose name restates a note goes with its value."""
    return cast(T, _Cutter(notes).value(value)) if notes else value


@dataclass(slots=True)
class _Cutter:
    """Cuts one value in the order its JSON text has, which gives a secret in a field or a
    list what was said `before` it: the field's name or the item before."""

    notes: Notes
    before: NoteText = _NOTHING

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, dict):
            return {
                name: self.value(held)
                for name, held in value.items()
                if self._alone(str(name)) == str(name)
            }
        if isinstance(value, list):
            left = [(v, self.value(v)) for v in value]
            return [now for was, now in left if now != "" or was == ""]
        if isinstance(value, tuple):
            return tuple(self._alone(v) for v in value)
        if isinstance(value, BaseModel):
            held = {f: getattr(value, f) for f in value.model_fields_set}
            # A number the model declares keeps its type, which '' is not of.
            texts = {f: self._alone(v) for f, v in held.items() if not isinstance(v, int | float)}
            return value.model_copy(update=texts)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return value if self._text(str(value)) else ""
        return value

    def _alone(self, value: Any) -> Any:
        self.before = _NOTHING
        return self.value(value)

    def _text(self, text: str) -> str:
        """`text` without the sentences that restate a note."""
        pieces = [*_BREAK_RE.split(text), ""]
        kept: list[str] = []
        for sentence, end in zip(pieces[::2], pieces[1::2], strict=True):
            composed = unicodedata.normalize("NFC", sentence)
            said = NoteText.of(composed)
            told = _told(composed, said, self.before, self.notes)
            self.before = said if said.size else self.before
            if not told:
                kept += sentence, end
            elif end.strip():  # a quote or an escape of the JSON around it
                kept.append(end)
            elif "\n" in end and kept and not kept[-1].strip() and "\n" not in kept[-1]:
                kept[-1] = end  # its line still ends here
        left = "".join(kept)
        return text if left == text else left.rstrip()


def restates(value: Any, notes: Notes) -> bool:
    """Whether a string anywhere in `value` restates one of `notes` or names its key."""
    return bool(cut(value, notes) != value)
