"""A field profile: which fields of an upstream record may leave the worker, and how the
kept ones are redacted first.

A profile is `{"keep": [<path>, ...], "redact": {<path>: "domain" | "mask" | "drop"}}`.
A path names object keys joined by `.`; a key followed by `[]` steps into each element
of the array it holds (`items[].sku`). `apply` copies only what a keep path reaches,
then redacts the copy: `drop` deletes the value, `mask` replaces it with `"masked"`, and
`domain` replaces an email address with its lower-cased domain and any other value with
`"masked"`. A record the profile cannot be applied to raises `Unappliable`, and nothing
of it may leave.

These paths are not a mapping's JSON paths (`jsonpath`): they hold no `$`, index or
`[*]`, and a profile is checked against the paths a reader reads by `keeps`. An error
names a path by its entry, `keep[<n>]` or `redact[<n>]` counted from 0 in the order
written, never by its text: a spec is operator input and may hold a token pasted by
mistake.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    model_validator,
)

from ._syntax import canonical, folded_revision

# not settings: the profile format's own bounds
MAX_ENTRIES: Final = 500  # keep paths, and redactions, each
MAX_DEPTH: Final = 8  # keys in a path
MAX_SEGMENT_CHARS: Final = 128
MASKED: Final = "masked"
# The longest address a mail path carries (RFC 5321); `domain` masks a longer value
# unread, which also bounds the email pattern's backtracking.
MAX_EMAIL_CHARS: Final = 254
RedactForm = Literal["domain", "mask", "drop"]
# A path's step into each element of an array; every other step is a key.
ELEMENT: Final = None
Step = str | None

_SEGMENT = re.compile(rf"[^.\[\]\s\x00-\x1f]{{1,{MAX_SEGMENT_CHARS}}}")
_EMAIL = re.compile(r"[^@\s]+@([^@\s]+\.[^@\s]+)")
# A path as text: keys, each with its `[]`, joined by dots.
_PathText = Annotated[str, StringConstraints(min_length=1, max_length=1100)]


def parse_path(text: str, entry: str) -> tuple[Step, ...]:
    """The steps of a path: `a.b[].c` is ("a", "b", ELEMENT, "c"). ValueError naming
    the path's `entry` and the rule for an empty key, a key over MAX_SEGMENT_CHARS
    characters or holding a space, a dot or a bracket, more than MAX_DEPTH keys, or `[]`
    not at a key's end."""
    keys = text.split(".")
    if len(keys) > MAX_DEPTH:
        raise ValueError(f"fields: {entry} is deeper than {MAX_DEPTH} keys")
    steps: list[Step] = []
    for key in keys:
        name = key.removesuffix("[]")
        if not _SEGMENT.fullmatch(name):
            raise ValueError(
                f"fields: {entry} has a key that is empty, over {MAX_SEGMENT_CHARS} "
                "characters, or holds a space, a dot or a bracket"
            )
        steps.append(name)
        if name != key:
            steps.append(ELEMENT)
    return tuple(steps)


@dataclass
class _Node:
    """A keep path's step: the whole value is kept at a leaf; below other steps, the
    keys `names` reaches and, for an array, each element through `element`."""

    leaf: bool = False
    names: dict[str, _Node] = field(default_factory=dict)
    element: _Node | None = None


@dataclass
class FieldCounts:
    """What a reader's profile did over a turn: the fields it left out and the values it
    redacted, by form."""

    fields_dropped: int = 0
    redactions: Counter[str] = field(default_factory=Counter)

    def add(self, other: FieldCounts) -> None:
        self.fields_dropped += other.fields_dropped
        self.redactions.update(other.redactions)


class Unappliable(Exception):
    """The record does not have the shape the profile needs; nothing of it may leave."""


class _Dropped:
    """A value the walk leaves out."""


_DROPPED: Final = _Dropped()


class FieldsSpec(BaseModel):
    """The `fields` of a mapping, a live read profile or a table profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    keep: Annotated[tuple[_PathText, ...], Field(min_length=1, max_length=MAX_ENTRIES)]
    redact: Annotated[dict[_PathText, RedactForm], Field(max_length=MAX_ENTRIES)] = {}

    @field_serializer("keep")
    def _sorted(self, keep: tuple[str, ...]) -> tuple[str, ...]:
        # One spelling whatever the order: a digest over the spec is the same for both.
        # The spec holds the order written, which an error names an entry by.
        return tuple(sorted(keep))

    @model_validator(mode="after")
    def _coherent(self) -> FieldsSpec:
        self.profile  # noqa: B018 — compiling refuses what does not hold together
        return self

    @cached_property
    def profile(self) -> FieldProfile:
        return FieldProfile.compile(self)


@dataclass(frozen=True, eq=False)
class FieldProfile:
    """A compiled `FieldsSpec`. `digest` names what it keeps and redacts."""

    keep: tuple[str, ...]
    redact: tuple[tuple[str, RedactForm], ...]
    digest: str
    _trie: _Node
    _redactions: tuple[tuple[tuple[Step, ...], RedactForm], ...]

    @classmethod
    def compile(cls, spec: FieldsSpec) -> FieldProfile:
        """ValueError naming the entry for a path that does not parse, a keep path
        written twice, a redaction no keep path reaches, or one inside another's path,
        which would apply or refuse by the order the two are written in."""
        trie = _Node()
        for n, text in enumerate(spec.keep):
            node = trie
            for step in parse_path(text, f"keep[{n}]"):
                if step is ELEMENT:
                    node.element = node.element or _Node()
                    node = node.element
                else:
                    node = node.names.setdefault(step, _Node())
            if node.leaf:  # one path's steps, which only its own text parses to
                raise ValueError(f"fields: keep[{n}] repeats an earlier keep path")
            node.leaf = True
        redactions = {
            parse_path(text, f"redact[{n}]"): (n, form)
            for n, (text, form) in enumerate(spec.redact.items())
        }
        for steps, (n, _form) in redactions.items():
            if not _reaches(trie, steps):
                raise ValueError(f"fields: redact[{n}] is outside keep")
            for end in range(1, len(steps)):
                if (outer := redactions.get(steps[:end])) is not None:
                    raise ValueError(f"fields: redact[{n}] is inside redact[{outer[0]}]")
        redact = tuple(sorted(spec.redact.items()))
        digest = hashlib.sha256(canonical(spec.model_dump(mode="json"))).hexdigest()
        compiled = tuple((steps, form) for steps, (_n, form) in redactions.items())
        return cls(tuple(sorted(spec.keep)), redact, digest, trie, compiled)

    def keeps(self, steps: tuple[Step, ...]) -> bool:
        """Whether a keep path reaches the value at `steps`: it equals or lies under one."""
        return _reaches(self._trie, steps)

    def redacts(self, steps: tuple[Step, ...]) -> bool:
        """Whether a redaction changes the value at `steps`: its path equals or lies above."""
        return any(steps[: len(path)] == path for path, _ in self._redactions)

    def columns(self) -> tuple[str, ...]:
        """The top-level keys the keep paths name, each once, sorted: one profile reads
        one statement whatever the order its paths are written in."""
        return tuple(sorted(self._trie.names))

    def apply(self, record: object, counts: FieldCounts) -> dict[str, Any]:
        """A new object of what `record` holds at the keep paths, redacted, adding what
        was dropped and redacted to `counts`. `record` is never changed. Unappliable for
        a record that is not an object, and for a value kept whole that holds another
        type than a redaction's path needs inside it: the value may hold the field the
        redaction is for. A refused record adds nothing to `counts`."""
        if not isinstance(record, dict):
            raise Unappliable
        counted = FieldCounts()
        kept = _kept(record, self._trie, counted)
        for steps, form in self._redactions:
            kept = _redact(kept, steps, form, counted, self._trie)
        counts.add(counted)
        assert isinstance(kept, dict)  # a redaction's path has at least one key
        return kept

    def summary(self) -> dict[str, list[str]]:
        """{"keep": [...], "redact": ["<path>: <form>", ...]}: what the views list."""
        return {"keep": list(self.keep), "redact": [f"{p}: {f}" for p, f in self.redact]}


def _reaches(trie: _Node, steps: tuple[Step, ...]) -> bool:
    node: _Node | None = trie
    for step in steps:
        if node is None or node.leaf:
            break
        node = node.element if step is ELEMENT else node.names.get(step)
    return node is not None and node.leaf


def _kept(value: Any, node: _Node, counts: FieldCounts) -> Any:
    """What the keep trie at `node` reaches of `value`: the value at a leaf, the keys
    the trie names of an object, each element of an array. Any other value, and every
    key the trie does not name, is dropped and counted."""
    if node.leaf:
        return value
    if isinstance(value, dict) and node.names:
        out: dict[str, Any] = {}
        for key, item in value.items():
            child = node.names.get(key)
            if child is None:
                counts.fields_dropped += 1
            elif (kept := _kept(item, child, counts)) is not _DROPPED:
                out[key] = kept
        return out
    if isinstance(value, list) and node.element is not None:
        element = node.element
        return [kept for item in value if (kept := _kept(item, element, counts)) is not _DROPPED]
    counts.fields_dropped += 1
    return _DROPPED


def _replaced(value: Any, form: RedactForm) -> Any:
    if (
        form == "domain"
        and isinstance(value, str)
        and len(value) <= MAX_EMAIL_CHARS
        and (email := _EMAIL.fullmatch(value))
    ):
        return email.group(1).lower()
    return MASKED


def _redact(
    value: Any, steps: tuple[Step, ...], form: RedactForm, counts: FieldCounts, node: _Node | None
) -> Any:
    """`value` with `form` applied at `steps` below it, copied where it changes; DROPPED
    for a value dropped itself. `node` is the keep trie's node at `value`, None inside a
    value kept whole: only there can a value of another type than the path needs hold
    the field, and Unappliable is raised. A null holds nothing to redact."""
    if value is None:
        return None
    if not steps:
        counts.redactions[form] += 1
        return _DROPPED if form == "drop" else _replaced(value, form)
    if node is not None and node.leaf:
        node = None
    step, rest = steps[0], steps[1:]
    if step is ELEMENT:
        if not isinstance(value, list):
            return _mismatched(value, node)
        below = None if node is None else node.element
        return [
            done
            for item in value
            if (done := _redact(item, rest, form, counts, below)) is not _DROPPED
        ]
    if not isinstance(value, dict):
        return _mismatched(value, node)
    if step not in value:
        return value
    inner = _redact(value[step], rest, form, counts, None if node is None else node.names[step])
    out = dict(value)
    if inner is _DROPPED:
        del out[step]
    else:
        out[step] = inner
    return out


def _mismatched(value: Any, node: _Node | None) -> Any:
    """A value of another type than a redaction's path needs: one the keep walk built
    holds nothing the redaction is for, one kept whole may."""
    if node is None:
        raise Unappliable
    return value


def render(record: dict[str, Any]) -> str:
    """One `path: value` line per leaf, in the record's order: nested keys joined by
    `.`, an array's elements as `path[]: value`, a string as itself and any other value
    as JSON. The text of a record read with no text path."""
    return "\n".join(f"{path}: {value}" for path, value in _leaves(record, ""))


def _leaves(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _leaves(item, f"{path}.{key}" if path else key)
    elif isinstance(value, list) and value:
        for item in value:
            yield from _leaves(item, f"{path}[]")
    elif isinstance(value, str):
        yield path, value
    else:
        yield path, canonical(value).decode()


def revision(upstream: str, digest: str) -> str:
    """The revision a document read through the profile `digest` is put at: `upstream`
    with the profile folded in, `upstream~f<16 hex of digest>`, so a changed profile
    changes every copy's revision and the next pass that lists a document sends it
    again. `upstream` alone when either is empty; replaced by its SHA-256 when the
    result would pass the bound on a revision."""
    if not upstream or not digest:
        return upstream
    return folded_revision(upstream, f"~f{digest[:16]}")
