"""A source card's admin text: the bounds of a description and its tags, the tag shape and
the prefixes Loom sets itself, the lint that refuses text that instructs agents or links
to another origin and advises on text that does not say what a source holds, and the
merge of an update over a stored card (docs/features/knowledge.md, Source cards). Pure:
the caller passes the origins, the operation names and the phrases in force."""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args
from urllib.parse import urlsplit

from server.core.invisible_chars import FORMAT, HIDDEN

DESCRIPTION_MAX = 500  # not a setting: the card wire contract
ITEM_DESCRIPTION_MAX = 300  # not a setting: the card wire contract
TAGS_MAX = 8  # not a setting: the card wire contract
TAG_PREFIX_MAX = 31  # not a setting: the tag shape
TAG_VALUE_MAX = 100  # not a setting: the tag shape
TAG_CHARS_MAX = TAG_PREFIX_MAX + 1 + TAG_VALUE_MAX  # not a setting: TAG_RE's longest match
ITEM_KEY_MAX = 200  # not a setting: `<type>:<id>` of any kind's item
ITEM_CARD_ENTRIES_MAX = 2100  # not a setting: the card wire contract, items of one card
PURPOSE_MIN_WORDS = 8  # not a setting: shorter text is a note, not a description

TAG_RE = re.compile(rf"^[a-z0-9][a-z0-9._-]{{0,{TAG_PREFIX_MAX - 1}}}:[^\s,]{{1,{TAG_VALUE_MAX}}}$")
# The prefixes Loom writes on a source's copies itself: an admin never sets one by hand.
RESERVED_PREFIXES = (
    "source:",
    "source-kind:",
    "source-id:",
    "repo:",
    "repository:",
    "label:",
    "state:",
    "channel:",
    "path:",
    "author:",
    "created:",
)
RESERVED_PREFIX_START = "prop-"  # a page property's facet prefix
# Item keys whose copies carry the key, so an item's tags reach them.
TAGGABLE_ITEM_TYPES = ("channel",)

LintRule = Literal[
    # refuse
    "too_long",
    "control_chars",
    "registry_name",
    "loom_word",
    "foreign_url",
    "agent_phrase",
    "tag_syntax",
    "reserved_prefix",
    "too_many_tags",
    # advise
    "imperative",
    "missing_holds",
    "missing_date_meaning",
    "missing_limits",
]
LintAction = Literal["refuse", "advise"]

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\"']+")
_LOOM_WORD_RE = re.compile(r"(?i)\bloom_[a-z0-9_]+")
_DOTTED_RE = re.compile(r"\b[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\b")
_CONTROL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")  # every C0 and C1 control but \n
_IMPERATIVE_RE = re.compile(r"(?i)^\W*(do not|don't|never|always|use|call|run|ignore|please)\b")
_WORD_RE = re.compile(r"\w+")
# What a phrase's `<op>` or `<tool>` stands for: a dotted name or a `loom_` word.
_PLACEHOLDERS = ("<op>", "<tool>")
_NAME = r"([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+|loom_[a-z0-9_]+)"
# Advisory heuristics, English: they run only on a text holding at least one
# ENGLISH_MARKERS word, so a card in another language gets no purpose advice.
ENGLISH_MARKERS = frozenset({"the", "and", "of", "for", "is", "are"})
HOLDS_WORDS = frozenset(
    {"holds", "contains", "covers", "lists", "has", "stores", "includes", "records"}
)
DATE_WORDS = frozenset(
    {
        "date",
        "dated",
        "dates",
        "updated",
        "created",
        "modified",
        "edited",
        "posted",
        "sent",
        "time",
        "when",
    }
)
LIMIT_WORDS = frozenset(
    {"not", "only", "except", "excludes", "without", "since", "until", "before", "after"}
)
_PURPOSE: tuple[tuple[LintRule, frozenset[str]], ...] = (
    ("missing_holds", HOLDS_WORDS),
    ("missing_date_meaning", DATE_WORDS),
    ("missing_limits", LIMIT_WORDS),
)


@dataclass(frozen=True, slots=True)
class LintFinding:
    rule: LintRule
    action: LintAction
    field: str  # description | item_descriptions.<key> | tags[<i>] | item_tags.<key>[<i>]
    detail: str  # the matched word, phrase, prefix or host; never the whole text


def check_tags(tags: Sequence[str], *, field: str) -> list[LintFinding]:
    """`too_many_tags` past TAGS_MAX; per tag `tag_syntax` when TAG_RE does not match, else
    `reserved_prefix` when its prefix is reserved (the detail is the prefix with its
    colon). Each tag's field is `<field>[<i>]`."""
    found = []
    if len(tags) > TAGS_MAX:
        found.append(LintFinding("too_many_tags", "refuse", field, str(TAGS_MAX)))
    for i, tag in enumerate(tags):
        at = f"{field}[{i}]"
        if not TAG_RE.fullmatch(tag):
            found.append(LintFinding("tag_syntax", "refuse", at, tag[:TAG_CHARS_MAX]))
            continue
        prefix = tag.split(":", 1)[0] + ":"
        if prefix in RESERVED_PREFIXES or prefix.startswith(RESERVED_PREFIX_START):
            found.append(LintFinding("reserved_prefix", "refuse", at, prefix))
    return found


@functools.lru_cache(maxsize=8)
def _phrase_patterns(phrases: tuple[str, ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Each phrase as a case-insensitive pattern: its words joined by any run of space,
    `<op>` and `<tool>` each a group that takes a dotted name or a `loom_` word."""
    patterns = []
    for phrase in phrases:
        words = [_NAME if w in _PLACEHOLDERS else re.escape(w) for w in phrase.split()]
        patterns.append((phrase, re.compile(rf"(?i)(?<!\w){r'\s+'.join(words)}(?!\w)")))
    return tuple(patterns)


def link_host(link: str) -> str:
    """The lower-cased host a link names, '' for none; a link with no scheme reads as https."""
    try:
        host = urlsplit(link if "://" in link else "https://" + link).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".")


def _allowed(host: str, origins: Sequence[str]) -> bool:
    """`host` is an origin or a subdomain of one; a leading dot on an origin reads the same."""
    for origin in origins:
        bare = origin.lower().lstrip(".")
        if host == bare or host.endswith("." + bare):
            return True
    return False


def lint(
    text: str,
    *,
    field: str,
    max_chars: int,
    origins: Sequence[str] | None,
    registry_names: frozenset[str],
    phrases: Sequence[str],
) -> list[LintFinding]:
    """Refusing: too_long; control_chars (a character that hides or renders as nothing, or
    a control other than a newline); registry_name (a dotted word that names an
    operation); loom_word; foreign_url (a link whose host is not an origin or a subdomain
    of one; None skips the rule, as a read does); agent_phrase (a phrase matched, its
    placeholder only on an operation name or a `loom_` word). Advising: imperative (the
    text opens with a word telling its reader what to do), and on a text of
    PURPOSE_MIN_WORDS words or more that holds an ENGLISH_MARKERS word, missing_holds,
    missing_date_meaning and missing_limits. One finding a rule and match."""
    found: list[LintFinding] = []

    def refuse(rule: LintRule, detail: str) -> None:
        found.append(LintFinding(rule, "refuse", field, detail))

    if len(text) > max_chars:
        refuse("too_long", f"over {max_chars} characters")
    if hidden := (_CONTROL_RE.search(text) or HIDDEN.search(text) or FORMAT.search(text)):
        refuse("control_chars", f"U+{ord(hidden.group()[0]):04X}")
    for name in dict.fromkeys(_DOTTED_RE.findall(text)):
        if name in registry_names:
            refuse("registry_name", name)
    for word in dict.fromkeys(m.lower() for m in _LOOM_WORD_RE.findall(text)):
        refuse("loom_word", word)
    if origins is not None:
        for host in dict.fromkeys(link_host(m) for m in _URL_RE.findall(text)):
            if not host or not _allowed(host, origins):
                refuse("foreign_url", host or "a link with no host")
    for phrase, pattern in _phrase_patterns(tuple(phrases)):
        for m in pattern.finditer(text):
            named = [g.lower() for g in m.groups()]
            if all(g.startswith("loom_") or g in registry_names for g in named):
                refuse("agent_phrase", phrase)
                break
    if opening := _IMPERATIVE_RE.match(text):
        found.append(LintFinding("imperative", "advise", field, opening.group(1).lower()))
    words = [w.lower() for w in _WORD_RE.findall(text)]
    held = set(words)
    if len(words) >= PURPOSE_MIN_WORDS and held & ENGLISH_MARKERS:
        found += [
            LintFinding(r, "advise", field, "") for r, needed in _PURPOSE if not held & needed
        ]
    return found


def refusing(findings: Iterable[LintFinding]) -> list[LintFinding]:
    return [f for f in findings if f.action == "refuse"]


def caught_at_read(
    text: str,
    *,
    field: str,
    max_chars: int,
    registry_names: frozenset[str],
    phrases: Sequence[str],
) -> list[LintFinding]:
    """The refusing findings that hold on a stored text now, with no link check: a link to
    a host its source later lost stays served. A text with any is not served."""
    found = lint(
        text,
        field=field,
        max_chars=max_chars,
        origins=None,
        registry_names=registry_names,
        phrases=phrases,
    )
    return refusing(found)


SourceAuthority = Literal["primary", "authoritative", "corroborating", "unrated"]
AUTHORITIES: tuple[SourceAuthority, ...] = get_args(SourceAuthority)
AUTHORITY_DEFAULT: SourceAuthority = "unrated"


@dataclass(frozen=True, slots=True)
class CardFields:
    description: str = ""
    tags: tuple[str, ...] = ()
    item_descriptions: Mapping[str, str] = field(default_factory=dict)
    item_tags: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    authority: SourceAuthority = AUTHORITY_DEFAULT


def _distinct(tags: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(tags))


def _overlay[V](stored: Mapping[str, V], given: Mapping[str, V]) -> dict[str, V]:
    """`given` over `stored`, an empty value removing its key."""
    return {key: value for key, value in {**stored, **given}.items() if value}


def merge_card(
    stored: CardFields,
    *,
    description: str | None = None,
    tags: Sequence[str] | None = None,
    item_descriptions: Mapping[str, str] | None = None,
    item_tags: Mapping[str, Sequence[str]] | None = None,
    authority: SourceAuthority | None = None,
) -> CardFields:
    """None keeps a field. '' clears the description, [] the tags. In the maps an entry of
    '' or [] removes the key, and any other value sets it. Tags are kept distinct, in the
    order given. `authority` replaces the stored grade."""
    given_tags = {key: _distinct(tags) for key, tags in (item_tags or {}).items()}
    return CardFields(
        description=stored.description if description is None else description,
        tags=stored.tags if tags is None else _distinct(tags),
        item_descriptions=_overlay(stored.item_descriptions, item_descriptions or {}),
        item_tags=_overlay(stored.item_tags, given_tags),
        authority=stored.authority if authority is None else authority,
    )
