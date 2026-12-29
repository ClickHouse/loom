"""Separate a reported condition from a single request for a source location."""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import NamedTuple

IDENTIFIER_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")

_REQUEST = re.compile(r"\b(?:where|which|what|why|how|who)\b", re.I)
_LOCATION = re.compile(
    r"(?:where|(?:which|what) (?:function|method|check|rule|code|line|(?:java )?(?:file|class))) ",
    re.I,
)


class LocationRequest(NamedTuple):
    report: str
    action: str


def location_request(query: str) -> LocationRequest | None:
    """Leave all modifiers and literals for the operation that can check them."""
    if len(query) > 256 or not query.isascii() or not query.isprintable():
        return None
    text = query[:-1] if query.endswith(("?", ".")) else query
    if "?" in text:
        return None
    starts = [m.start() for m in _REQUEST.finditer(text)]
    if len(starts) != 1:
        return None
    offset = starts[0]
    if offset and text[offset - 1] != " ":
        return None
    action = text[offset:]
    if not _LOCATION.match(action):
        return None
    report = text[:offset].rstrip()
    if report.endswith((",", ".")):
        report = report[:-1]
    return LocationRequest(report, action)


_SEPARATOR = re.compile(
    r"(?:,\s*)?\b(?:and|or|plus|while|when|whenever|once|until|if|since|because|as\s+soon\s+as"
    r"|assuming|provided|given|in\s+(?:the\s+)?(?:case|event)|on\s+condition|as\s+long\s+as"
    r"|as\s+well\s+as|as|alongside|(?:along|together)\s+with|in\s+addition\s+to|for"
    # "to retry" introduces another action. "to the balance" names its object.
    r"|to(?!\s+(?:a|an|the)\b))\b|,",
    re.I,
)
_TEMPORAL = re.compile(r"\b(?:before|after|during|on|upon)\b", re.I)


_PREFACE = re.compile(
    r"^(?:(?:can|could|would|will) you (?:please )?|please |"
    r"i(?:'m| am) (?:trying|looking) to |i(?:'d| would) like to )",
    re.I,
)


_COMMAND = re.compile(
    r"\b(?:find|locate|identify|show|point|trace|follow|walk|tell|explain|describe|give) ",
    re.ASCII | re.I,
)


_REPORT_REQUEST = re.compile(
    r"\b(?:please|where|which|what|why|how|who|search|list|inspect|check|identify|review|"
    r"compare|include|look (?:up|for|into|at)|need|want|read|open|name|display|highlight|"
    r"summarize|print|get|fetch|pinpoint|track|seek|reveal|provide|browse|determine|return|extract|map|"
    r"(?:looking|searching|asking|hunting) for|would like|(?:i|we)'d like|"
    r"report (?:each|every|all)|asking|trying to|help|asked for|requesting|me|us|"
    r"(?:am|are|i'm|we're) after|interested in)\b",
    re.I,
)
_DETERMINER = r"an?|the|this|that|these|those|my|our|its"
_REPORT_START = re.compile(
    rf"^(?:{_DETERMINER}|it(?:'s)?|"
    r"i(?:'m|'ve)?|(?:we|they)(?:'re|'ve)?) ",
    re.I,
)


_PREDICATE = re.compile(
    rf"([a-z]+s) +(?:{_DETERMINER}|their|your|her|his) +([a-z0-9][a-z0-9' -]*)", re.I
)
_QUALIFIER = re.compile(
    r" +(?:on|from|by|of|in|at|for|to|into|with|without|during|after|before|when|if|as|while) +",
    re.I,
)


def coordinated_actions(query: str, *, report: bool = False) -> tuple[str, str] | None:
    """Keep the verb and object of each predicate with a shared subject."""
    if len(query) > 256 or " and " not in query.lower():
        return None
    text = _PREFACE.sub("", query.replace("’", "'").strip().removesuffix("?"), count=1)
    asks = list(_REQUEST.finditer(text))
    if len(asks) != 1 or asks[0][0].lower() not in ("who", "what"):
        return None
    if report and not text[: asks[0].start()].strip(" .!,;"):
        return None
    rest = text[asks[0].end() :].lstrip()
    predicates = re.split(r",? +and +(?:then +)?", rest, flags=re.I)
    if len(predicates) != 2:
        return None
    actions = []
    for predicate in predicates:
        match = _PREDICATE.fullmatch(predicate)
        if not match:
            return None
        # Neither the owner nor a trailing qualifier identifies the object.
        obj = _QUALIFIER.split(match[2], maxsplit=1)[0]
        obj = re.split(r"'s +", obj, flags=re.I)[-1]
        actions.append(f"{match[1]} {obj}")
    return actions[0], actions[1]


def simple_report(text: str) -> bool:
    """A report must not silently absorb another request for a location."""
    if (
        not re.fullmatch(r"[a-zA-Z ,'-]+", text)
        or _COMMAND.search(text)
        or _REPORT_REQUEST.search(text)
    ):
        return False
    # A time reference can introduce a statement or a request. Require
    # an explicit subject after it and at the start of each further clause.
    text = re.sub(r"^(?:after|before|during|since) (?:a|an|the) [a-z]+, ", "", text, flags=re.I)
    return all(
        _REPORT_START.match(part.strip())
        for part in re.split(
            r", *(?:and |then )?| (?:and|or|then|but|so|thus|now|also|next|"
            r"plus|yet|hence|therefore) ",
            text,
            flags=re.I,
        )
    )


def command_text(query: str) -> str:
    """Drop one request preface before an explicit command, keeping its arguments intact."""
    if len(query) > 256 or not query.isprintable():
        return query
    # The apostrophe in a contraction can be typographic. Never fold an identifier.
    normalized = query.replace("’", "'")
    if not normalized.isascii():
        return query
    opening = _PREFACE.match(normalized)
    if opening and _COMMAND.match(query, opening.end()):
        return query[opening.end() :]
    return query


_INLINE = re.compile(r"(?<!\S)`([a-zA-Z_]\w*)`(?=[.,?]?(?: |$))", re.ASCII)


def inline_names(query: str, owners: Collection[str]) -> str:
    """Read standalone inline code names only when every span names a declaration."""
    if "`" not in query or len(query) > 256:
        return query
    # Quoted strings, operators and code fragments can carry literal backticks.
    prose = query.replace("’", "'")
    if not re.fullmatch(r"[a-zA-Z0-9_ ,.?'`-]+", prose) or re.search(
        r"(?<!\w)['-]|['-](?!\w)", prose
    ):
        return query
    names = _INLINE.findall(query)
    if len(names) * 2 != query.count("`"):
        return query
    # A capital at the start of a word or sentence is not enough evidence.
    if any(
        name not in owners
        or not name.strip("_")
        or not ("_" in name or re.search("[A-Z]", name[1:]))
        for name in names
    ):
        return query
    return query.replace("`", "")


class Sentence(NamedTuple):
    """Retain spelling and word order, including the object of a negation."""

    text: str
    asked: bool
    words: tuple[str, ...]

    @property
    def lower(self) -> str:
        return self.text.lower()

    @property
    def action(self) -> str:
        """Remove an optional request preface. Keep exclusions and modifiers."""
        return _PREFACE.sub("", self.text, count=1)

    def has(self, *alternatives: str) -> bool:
        """Test for a whole word, without changing the spelling used for binding."""
        return any(word.lower() in alternatives for word in self.words)


def sentences(query: str) -> tuple[Sentence, ...]:
    """Split a bounded report and its requests without breaking code or decimals."""
    if len(query) > 256:
        return ()
    text = query.replace("’", "'").strip(" ")
    if not text or not text.isascii() or not text.isprintable():
        return ()
    pieces = re.split(r"(?<=[?.]) +", text)
    if len(pieces) > 3:
        return ()
    result = []
    for part in pieces:
        asked = part.endswith("?")
        prose = part[:-1] if part.endswith(("?", ".")) else part
        if not prose or "?" in prose or prose.endswith("."):
            return ()
        words = tuple(re.findall(r"\w+(?:['-]\w+)*", prose))
        if not words:
            return ()
        result.append(Sentence(prose, asked, words))
    return tuple(result)


class LocationPair(NamedTuple):
    report: str
    first: str
    second: str


_PAIR_OPEN = re.compile(
    r"^(?:(?:show|tell|find|identify|locate|point) (?:me )?(?:to )?)?(?:both )?",
    re.I,
)
_PAIR_JOIN = re.compile(r",? and (?=(?:where|which|what|how) )", re.I)
_PAIR_HEAD = re.compile(r"(?:where|which|what|how) ", re.I)
_FILE_ROLE = re.compile(r"which (file|module|function|method|helper) ", re.I)
_REFERENCE = re.compile(r"which one ", re.I)
# One character of a question that neither ends it nor starts the next one.
WITHIN_QUESTION = r"(?:(?! (?:where|which|what|how)\b)[^.?!])"


def paired_locations(query: str) -> LocationPair | None:
    """Keep a shared report separate. Resolve 'which one' only after a named role."""
    if len(query) > 256 or " and " not in query.lower():
        return None
    parts = sentences(query)
    if not 1 <= len(parts) <= 2:
        return None
    report = ""
    if len(parts) == 2:
        lead = parts[0]
        if (
            lead.asked
            or _COMMAND.match(lead.action)
            or _PAIR_HEAD.match(lead.action)
            or lead.action.partition(" ")[0].lower()
            in {"inspect", "review", "compare", "check", "list"}
        ):
            return None
        report = lead.text
    steps = _PAIR_JOIN.split(_PAIR_OPEN.sub("", parts[-1].action, count=1))
    if len(steps) != 2 or not _PAIR_HEAD.match(steps[0]) or _REFERENCE.match(steps[0]):
        return None
    first, second = steps
    if reference := _REFERENCE.match(second):
        if not (role := _FILE_ROLE.match(first)):
            return None
        second = role[0] + second[reference.end() :]
    return LocationPair(report, first, second)


_BOUNDARY = re.compile(r"(?:\? +(?:and +)?|; +|,? +and +)(where|which|how|what) +", re.ASCII | re.I)


def pair_text(query: str) -> str:
    """Read two location questions under one report without changing either argument."""
    if len(query) > 256 or not ("?" in query[:-1] or ";" in query or "  " in query):
        return query
    joins = list(_BOUNDARY.finditer(query))
    # An infinitive such as "determine how to display it" belongs to its verb.
    if len(joins) != 1 or len(_REQUEST.findall(re.sub(r"\bhow to ", "", query))) != 2:
        return query
    join = joins[0]
    before, after = query[: join.start()], query[join.end() :]
    # Do not interpret punctuation in a string, code sample or URL as a connective.
    actions = before.rpartition(". ")[2] + " " + after
    if not re.fullmatch(r"[\w ,.?'’-]+", actions, re.ASCII) or re.search(
        r"(?<!\w)['’]|['’](?!\w)", actions, re.ASCII
    ):
        return query
    candidate = before + " and " + join[1].lower() + " " + after
    # Two standalone questions can ask for an explanation of a single location.
    pair = paired_locations(candidate)
    return candidate if pair and pair.report else query


class ClassRole(NamedTuple):
    name: str
    action: str


_CLASS_JOIN = re.compile(r",? and (?=(?:where|how|which|what|the) )", re.I)
_CLASS_SUBJECT = re.compile(
    r"(?i:(?:where|how) (?:does )?|(?:which|what|the) (?:part|method|function|code|branch) "
    r"(?:of|in|inside|within|on) (?:the )?(?:class )?)"
    r"([A-Z][A-Za-z0-9_]*) (?:that |which )?"
)


def class_subject(step: str, *, shared_command: bool = False) -> ClassRole | None:
    """A class can be the sole subject even when its action cannot confirm a match."""
    clause = _PAIR_OPEN.sub("", step, count=1)
    if clause.lower().startswith("the ") and not (_COMMAND.match(step) or shared_command):
        return None
    if not (hit := _CLASS_SUBJECT.match(clause)):
        return None
    action = clause[hit.end() :]
    if not action or _REQUEST.search(action):
        return None
    return ClassRole(hit[1], action)


def class_role(step: str, *, shared_command: bool = False) -> ClassRole | None:
    role = class_subject(step, shared_command=shared_command)
    if not role or " and " in role.action.lower():
        return None
    return role if re.fullmatch("[a-z][a-zA-Z -]*", role.action) else None


def class_roles(query: str) -> tuple[ClassRole, ClassRole] | None:
    """Bind two separately requested actions. A class in a report is not a request."""
    if len(query) > 256 or (" and " not in query.lower() and "?" not in query[:-1]):
        return None
    shared_command = False
    if pair := paired_locations(query):
        steps = [pair.first, pair.second]
    else:
        parts = sentences(query)
        if len(parts) == 1:
            steps = _CLASS_JOIN.split(parts[0].action)
            shared_command = bool(_COMMAND.match(parts[0].action))
        elif len(parts) == 2 and parts[0].asked:
            steps = [item.action for item in parts]
        else:
            return None
    if len(steps) != 2:
        return None
    first = class_role(steps[0])
    second = class_role(steps[1], shared_command=shared_command)
    return (first, second) if first and second and first.name != second.name else None


_STORE = re.compile(
    r"where (?:is|are) (?:the )?(?:(?:full|complete|entire|original|unfiltered) )?"
    r"([a-z]+(?: [a-z]+){0,2}) (?:cached|stored|saved|kept|retained)(?: for (?:later )?reuse)?"
)
_FILTER = re.compile(
    r"(?:an? |the )?([a-z]+) filter (?:runs|is applied|"
    r"(?:narrows|limits|restricts|reduces) (?:the )?(?:results?|output|list|collection))"
)


def cached_filter(action: str) -> tuple[str, str] | None:
    """Identify what is saved and which filter runs afterwards."""
    first, _, second = action.lower().partition(" before ")
    store = _STORE.fullmatch(first)
    by = _FILTER.fullmatch(second) or re.fullmatch(r"filtering by ([a-z]+)", second)
    return (store[1], by[1]) if store and by else None


def registration_order(query: str) -> bool:
    """A registration statement cannot establish the invocation order."""
    if type(query) is not str or len(query) > 256:
        return False
    parts = sentences(query)
    if not parts:
        return False
    action = " ".join(
        p.action for p in parts if p.asked or _PAIR_HEAD.match(p.action) or _COMMAND.match(p.action)
    )
    return bool(
        re.search(r"\b(?:registered|stored|added|appended|registers?)\b", action, re.I)
        and re.search(
            r"\b(?:(?:invocation|execution|call|callback|handler|hook|filter|listener) order"
            r"|order of (?:the |their )?(?:(?:callback|handler|hook|filter|listener|call)s?"
            r"|execution|invocation)"
            r"|order (?:in which|decided|determined|set|controlled|configured|reversed|"
            r"defined|chosen|selected)"
            r"|(?:decide|determine|control|set)s? (?:the |their )?order"
            r"|(?:what|which) order|(?:what|where|how) is (?:the|their) order(?= of\b|[?.!]|$)"
            r"|(?:runs?|executes?|called|invoked) (?:first|last))\b",
            action,
            re.I,
        )
    )
