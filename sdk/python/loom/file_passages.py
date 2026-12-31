"""Rank the source near a reported behavior after more specific checks abstain."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from math import log1p
from typing import TYPE_CHECKING

from loom.file_intent import class_subject
from loom.file_selection import (
    _EXCLUSION,
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _context_only,
    _ordered_anchors,
    _requested_count,
)

if TYPE_CHECKING:
    from loom.file_passage_terms import Document
    from loom.file_sources import _Document

SECTION_LINES = 8  # Compare overlapping pairs of eight-line sections.
_ASK = re.compile(
    r"(?:^|[.!?,;]|\b(?:and|also|plus|then)\b)\s*(?:and\s+)?"
    r"(where|which|how|what|why|who|when\s+(?:do|does|will|is|are))\b",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"\b(?:defin(?:e[ds]?|itions?)|declar(?:e[ds]?|ations?)|implementations?|"
    r"follow|walk|functions?|methods?|tests?|fixtures?|examples?|docs?|documentation|readme|trac(?:e|ing)|"
    r"callers?|callees?|dependenc(?:y|ies)|files?|paths?|except|exclude|"
    r"ignore|avoid|not|never|omit|skip|compare|versus|"
    r"instead|unless|where\s+in|at\s+what\s+point)\b",
    re.I,
)
_NON_SOURCE = frozenset(
    "demo demos sample samples example examples tutorial tutorials docs website "
    "test tests __tests__ testutils bench benchmark benchmarks perf build vendor".split()
)


_FIELD = r"[A-Za-z0-9._%+~-]+=[A-Za-z0-9._%+~-]*"
_FORM = re.compile(rf"{_FIELD}(?:&{_FIELD})+")


def _assignment(query: str) -> bool:
    # Splitting on punctuation loses the setting and its assigned value.
    # A single question can still describe the bytes of an encoded form.
    if "=" not in query:
        return False
    values = [word for word in query.split() if "=" in word]
    return not (
        len(values) == 1
        and _FORM.fullmatch(values[0])
        and re.search(r"\b(?:encoded|submitted|sent) form(?: data| body)?\b", query, re.I)
    )


AUXILIARY = r"\b(?:can|could|did|do|does|may|might|must|should|will|would)"
SUBJECT = re.compile(rf"{AUXILIARY}\s+(?:(?:an?|the)\s+)?(\w+)", re.I)
_SKIP_ACTION = re.compile(
    r"\b(?:where|how|why) (?:does|do) (?:[a-z]+ ){1,4}(?P<action>skip) (?=[a-z]+ )", re.I
)


def question(query: str, *, behavior: bool = False) -> str:
    """Require an observation and a single question about it."""
    if not 1 <= len(query) <= 256 or len(query.split()) < 16 or not query.endswith("?"):
        return ""
    if query.count("?") != 1:
        return ""
    # A question about a program skipping an input differs from a
    # directive to omit a file. Retain the original text for scoring.
    intent = query
    if behavior and (actor := _SKIP_ACTION.search(query)):
        intent = query[: actor.start("action")] + query[actor.end("action") :]
    if (
        not query.isprintable()
        or any(mark in query for mark in ("/", "\\", "`"))
        or re.search(r"\b\w+\.[A-Za-z]\w*\b", query)
        or re.search(r"\bno\b|n['’]t\b", query, re.I)
        or _assignment(query)
        or _UNSUPPORTED.search(intent)
        or _EXCLUSION.search(query)
        or _OTHER_OWNER.search(query)
        or _OTHER_INTENT.search(query)
        or _context_only(query)
        or _requested_count(query)
    ):
        return ""
    # Identifier words alone cannot distinguish two status codes or bounds.
    if len(set(re.findall(r"\b\d+\b", query))) > 1:
        return ""
    asks = list(_ASK.finditer(query))
    if len(asks) != 1 or asks[0].start(1) > query.index("?"):
        return ""
    start = asks[0].start(1)
    ask = query[start:].partition("?")[0]
    if _LIMITED.search(ask) or _SEARCH_SCOPE.search(ask):
        return ""
    if not re.fullmatch(r"(?:[a-zA-Z0-9, -]|(?<=\w)['’](?=\w))+", ask) or _ordered_anchors(ask):
        return ""  # A named target needs a declaration check.
    if len(query[:start].split()) < 4:
        return ""
    return ask


_SCOPE = re.compile(
    r"\b(?:except|exclud(?:e[ds]?|ing)|ignore|avoid|not|never|omit|skip|compare|versus|"
    r"instead|unless|without|rather than|other than|no|only (?:use|read))\b|n['’]t\b",
    re.I,
)
_DIFFERENT_REQUEST = re.compile(
    r"\b(?:defin(?:e[ds]?|itions?)|declar(?:e[ds]?|ations?)|implementations?|"
    r"follow|walk|trac(?:e|ing)|files?|paths?|"
    r"find|show|locate|return me|tell me|please|identify|give me|also include|"
    r"tests|fixtures?|examples?|doc(?:s|umentation)?|readme|guides?|tutorials?)\b",
    re.I,
)
_DIRECTIVE = re.compile(
    r"(?:^|[,.?!;] |\b(?:and|also|then) )(?:(?:could|can|will|would) you |(?:please|kindly) )?"
    r"(?:(?:just|only|first|then|also|now) )*"
    r"(?:answer|reply|work|respond|limit|restrict|confine|narrow|stick|stay|leave out|"
    r"rule out|disregard|open|show|list|explain|search|read|inspect|check|give|include|print|"
    r"return|look|use|tell|focus|provide|name|summarize|describe|compare|point|consider)\b",
    re.I,
)


_LIMITED = re.compile(
    r"(?:^|[,.?!;] |\bthen )(?:(?:please|can you|could you|you must) )?"
    r"(?:only|just|limit|restrict|focus|confine|narrow|stick|stay|rule out|disregard|"
    r"skip|omit|ignore|avoid|never|without)\b|"
    r"\b(?:scope|exclud(?:e[ds]?|ing)|except (?:for|the)|"
    r"(?:and|also) (?:skip|omit|ignore|avoid)|(?:do|must|should)(?: not|n['’]t) read|"
    r"(?:leave|keep|rule)(?: [\w-]+){0,8} out|restrict (?:the )?search|off[ -]limits|"
    r"nothing else|but only|(?:must|should) be (?:omitted|skipped|ignored)|"
    r"(?:only|just) (?:want|need|request|interested)|only (?:in|on|the|my|our|this|that)|"
    r"(?:search|inspect|cover|use|read|check|include|want|need|request) (?:just|only)|"
    r"(?:only|alone)(?=[.?!;,]|$)|no (?:results|files|matches|code|suggestions)|"
    r"without (?:opening|using|mentioning|checking|searching|reading|inspecting)"
    r" (?:the|this|that|your|my|our|their|an?)|"
    r"\w+\.(?:py|java|go|rs|[cm]?[jt]sx?))\b|"
    r"(?:\b(?:not|never)|n['’]t) (?:open|search|check|include|want|need|show|list|"
    r"look|mention|consider|access|inspect|touch|use)\b",
    re.I,
)


# A warning can say "Please retry" and a symptom can occur strictly
# after an event. Require a directive or a location with a modifier.
_SEARCH_SCOPE = re.compile(
    r"\b(?:(?:keep|limit|restrict|narrow|confine|focus|scope) (?:\w+ ){0,3}"
    r"(?:search(?:es)?|answers?|scope|results?|reviews?|investigations?|files?|code|work)\b|"
    r"(?:stay|look|search|inspect|check|read|consider|use|stick|focus|(?:i|we) (?:want|need))"
    r" (?:within|under|inside|solely|exclusively|only|just)\b|"
    r"nowhere else\b)|"
    r"(?:^|[.,;!] +|\b(?:and|but|then) )"
    r"(?:(?:please|kindly) (?:open|inspect|read|look|search|consider|focus|keep|leave out)\b|"
    r"(?:(?:please|kindly) )?(?:keep|restrict|limit|narrow|confine|focus|stick|stay|work) "
    r"(?:[\w-]+ ){0,4}(?:to|within|in|on|inside|under|outside|solely|only|just)\b|"
    r"(?:using|considering) (?:only|just|solely|exclusively)\b|"
    r"(?:outside|limited to) |"
    r"within (?!(?:[\w-]+ ){0,2}(?:(?:nano|micro|milli)?seconds?|minutes?|hours?|days?|weeks?)\b)|"
    r"(?:only|just|strictly|exclusively|solely|entirely) "
    r"(?:within|outside|inside|under|in|on|from) )",
    re.I,
)


# "The record does not include a stamp" reports a result and limits nothing. The noun opens
# its clause, and it is neither the reply nor the search, whose content can be limited.
_NOT_A_SYMPTOM = (
    r"you|that|which|to|answers?|repl(?:y|ies)|responses?|results?|search(?:es)?|suggestions?|"
    r"previews?|lists?|shortlists?|outputs?|summar(?:y|ies)|explanations?|requests?|questions?|"
    r"scopes?|tasks?|reviews?|files?"
)
_REPORTED_LACK = re.compile(
    r"((?:^|(?<=[.!?;] )|(?<=, but ))(?:the|my|our|some|an?) "
    rf"(?:(?!(?:{_NOT_A_SYMPTOM})\b)[a-z-]+ ){{1,3}})"
    r"(?:does|did|do)(?: not|n['’]t) (?=(?:include|show|list|mention)\b)",
    re.I,
)


def _limited(context: str) -> bool:
    # The subject stays, so a word in it that sets a limit still does.
    return _LIMITED.search(_REPORTED_LACK.sub(r"\1", context)) is not None


_OMISSION = re.compile(
    # Quoted names, paths and lists can all occur before the particle.
    r"\b(?:leav(?:e[sd]?|ing)|keep(?:s|ing)?|kept|rul(?:e[sd]?|ing))\b"
    r"[^?!;]{0,256}?\s(?:out|aside)\b|\b(?:set|put)(?:s|ting)?\b[^?!;]{0,256}?\saside\b",
    re.I,
)
_REQUEST_PREFIX = re.compile(
    r"^(?:please|kindly|(?:can|could|would|will) you|(?:i|we) (?:need|want|request)|"
    r"review|inspect|search|locate|fix|explain|look (?:for|at|into))\b",
    re.I,
)
_MISSING_INPUT = re.compile(
    r"^leaving out (?:[\w-]+ ){1,6}(?:causes|changes|displays|makes|prints|produces|"
    r"raises|returns|shows|stops|triggers|yields)\b",
    re.I,
)
_MISSING_OPTION = re.compile(
    r"(?<=\w) (?:after|when) leaving out (?=an? (?!module|file|path|directory|folder)[a-z-]+\. )|"
    r"\b(?:if|when) (?:i|we) leave out (?:[\w-]+ ){0,4}"
    r"(?:flag|argument|option|parameter|field|value)\?$",
    re.I,
)


def _omits_scope(query: str) -> bool:
    # An introductory request can state the task without limiting the search.
    if _REQUEST_PREFIX.match(query.lstrip()) and _SCOPE.search(query.partition(". ")[0]):
        return True
    # A missing input can be the subject of a reported outcome.
    result = _MISSING_INPUT.match(query)
    return (
        _OMISSION.search(_MISSING_OPTION.sub(" ", query), result.end() if result else 0) is not None
    )


# A missing search result is a symptom. A restriction names the reader's
# search or qualifies a specific location.
_REPORT_TARGET = re.compile(
    r"\b(?:(?:your|this|(?:from|of) the) (?:[\w-]+ ){0,3}"
    r"(?:search(?:es)?|lookups?|reviews?|investigations?|inspections?|analysis|consideration)"
    r"(?! (?:results?|outputs?)\b)|"
    r"your (?:answers?|results?|recommendations?|suggestions?|responses?)|"
    r"out of (?:bounds|scope|consideration)|(?:anywhere|everywhere|anything) but)\b",
    re.I,
)
_SOURCE_LOCATION = re.compile(
    r"\b(?:modules?|packages?|files?|(?:sub)?folders?|(?:sub)?director(?:ies|y)|"
    r"(?:sub)?dirs?|subtrees?|sources?|paths?|repo(?:s|sitor(?:y|ies))?)\b",
    re.I,
)
_QUALIFIED_SOURCE = re.compile(
    r"\b(?:left (?:out|aside)|set aside|ruled out|omitted|ignored|removed|skipped|avoided|"
    r"disregarded|off the (?:list|table))\b|^(?:remove|drop) ",
    re.I,
)
_CIRCUMSTANCE = re.compile(
    r"^(?:after|before|if|when|whenever|while|once|during|since|as|with|"
    r"in (?:my|our|the (?:current|latest|new|previous))|"
    r"(?:the|an?|my|our) [\w-]+ (?:was|is|were|are|[\w-]+ed))\b",
    re.I,
)
_INPUT_CHANGED = re.compile(
    r"^with (?:an?|the|my|our) (?:[\w-]+ ){0,2}"
    r"(?:code|flag|input|field|value|option|parameter|argument) \w+ed$",
    re.I,
)
_JOIN = r"(?:and|but|or|yet|then|so|though|while|whereas|however)"
_CONTINUATION = re.compile(rf"^{_JOIN}\b", re.I)
_CLAUSES = re.compile(rf"(?:,\s*(?:{_JOIN} )?| {_JOIN} )", re.I)
_OBSERVATION = re.compile(
    r"^(?:an?|the|our|my|its|their|i|we|it|they|this|that|some|nothing|everything|"
    r"after|before|once|when|if|on|in|above|below|not when|[\w-]+(?:ing|ed|(?<!s)s))\b",
    re.I,
)
_PROGRESSIVE_SKIP = re.compile(
    rf"\b(?:why|where|how) (?:is|are) (?:the|my|our) (?!(?:{_NOT_A_SYMPTOM})\b)[\w-]+ skipping\b",
    re.I,
)
_SKIPPING_RESULTS = re.compile(
    rf"\b(?:the|your|this) (?:{_NOT_A_SYMPTOM}) (?:skipping|omitting|ignoring)\b",
    re.I,
)


def _limited_questions(query: str) -> bool:
    # "Why is the importer skipping a row?" describes the program's action.
    return _omits_scope(query) or bool(_QUESTION_LIMITS.search(_PROGRESSIVE_SKIP.sub("", query)))


def _continued_observation(context: str) -> bool:
    # A conjunction can introduce an instruction. Require a subject or
    # a reported action. "When I edit and retry" shares one subject.
    for join in _CLAUSES.finditer(context):
        rest = context[join.end() :]
        if _OBSERVATION.match(rest):
            continue
        if (
            join[0].lower() != " and "
            or _SOURCE_LOCATION.search(rest)
            or _QUALIFIED_SOURCE.search(rest)
            or not re.search(
                r"\b(?:after|before|when|whenever|while|once|if) (?:i|we) [^,;.!?]+$",
                context[: join.start()],
                re.I,
            )
        ):
            return False
    return True


def _qualifies_location(query: str, context: str) -> bool:
    # Ambiguous qualifications rule out introducing a new candidate.
    # They do not cancel an independently established declaration match.
    if _REPORT_TARGET.search(query) or not _continued_observation(context):
        return True
    # A passive qualification can restrict either question using just a
    # filename stem. Keep runtime symptoms such as missing search results.
    for phrase in re.findall(r"\bwith [^?.!]+", query[len(context) :], re.I):
        if _QUALIFIED_SOURCE.search(phrase):
            return True
    # A separate prefix may name a file by its stem alone. Accept a
    # circumstance or a continuation of the observation.
    prefix, comma, rest = context.partition(",")
    if _REQUEST_PREFIX.match(context) and re.search(r"\b(?:only|just)\b", context, re.I):
        return True
    if comma and (
        _REQUEST_PREFIX.match(prefix)
        or (_QUALIFIED_SOURCE.search(prefix) and not _INPUT_CHANGED.match(prefix))
        or not (_CIRCUMSTANCE.match(prefix) or _CONTINUATION.match(rest.lstrip()))
    ):
        return True
    return bool(
        _SOURCE_LOCATION.search(context)
        and (_QUALIFIED_SOURCE.search(context) or _REQUEST_PREFIX.match(context))
    )


def _location_request(question: str, observation: str) -> bool:
    # A bare name can specify a subtree. A number or noun phrase after
    # "just under" can instead describe a threshold.
    if re.search(
        r"\b(?:only|just|solely|exclusively|strictly|entirely) "
        r"(?:under|within|inside|outside|from|in|on|at|to|beneath|below) "
        r"""(?:['"‘“]|[^\W\d][\w.-]*$)""",
        question,
        re.I,
    ):
        return True
    # A named location needs a path check. An input already introduced in
    # the report ("a folder", then "the folder contents") need not name one.
    for noun in _SOURCE_LOCATION.finditer(question):
        if (
            not question[: noun.start()].endswith("the ")
            or not re.search(rf"\ban? {noun[0]}\b", observation, re.I)
            or not re.match(
                r" (?!(?:named|called|for|of|under|within|in|at|on|by|near|from|inside|"
                r"above|below|with|containing|where|that|which)\b)[a-z]+\b",
                question[noun.end() :],
            )
        ):
            return True
    return False


def restricted_report(query: str) -> bool:
    """A live preview must honor the same explicit limits as local ranking."""
    asks = list(_ASK.finditer(query))
    if not asks:
        return False
    context = query[: asks[0].start(1)].strip()
    if _SEARCH_SCOPE.search(context):
        return True
    if len(asks) != 2:
        return False
    if _SKIPPING_RESULTS.search(query, asks[0].start(1)):
        return True
    # Before an indexed handoff, require an introductory exclusion on
    # a source location. "Keeps timing out" describes a runtime failure.
    prefix, comma, _ = context.partition(",")
    return _limited(context) or bool(
        comma
        and _SOURCE_LOCATION.search(prefix)
        and (_QUESTION_LIMITS.match(prefix) or _OMISSION.match(prefix))
    )


def _observed(context: str) -> bool:
    if not context:
        return True
    if len(context.split()) < 4 or _DIRECTIVE.search(context) or _limited(context):
        return False
    # Keep first-person symptom descriptions. An arbitrary gerund may
    # instead narrow the search ("without opening the second file").
    text = re.sub(r"\bused to (?:omit|skip|ignore)\b", "", context, flags=re.I)
    if re.search(r"\b(?:we|i|my|our)\b", text, re.I):
        text = re.sub(
            r"(?<=\w) without (?=(?:[a-z]+ing (?:it|them|even)\b|"
            r"calling (?:my|our)\b|an? [a-z]+\b))",
            " ",
            text,
            flags=re.I,
        )
    text = re.sub(r"\b\w+[.]\w+ instead of \w+\b", "", text, flags=re.I)
    text = re.sub(r"\b(?:has|have|had|with|and) no (?=[a-z]+\b)", " ", text, flags=re.I)
    if re.match(r"(?:we|i)\b", text, re.I):
        text = re.sub(
            r"\band never (?!use|show|include|read|check|search|want|need|open|mention)",
            " ",
            text,
            flags=re.I,
        )
    return not _SCOPE.search(text)


_REPORT_LIMITS = (
    r"(?:limited|restricted|confined) to|apart from|"
    r"skipping|ignoring|avoiding|omitting|excluding"
)
_LIMITED_REPORT = re.compile(rf"\b(?:{_REPORT_LIMITS}|outside)\b", re.I)
_QUESTION_LIMITS = re.compile(
    rf"\b(?:{_REPORT_LIMITS}|outside(?=\s+\S)|disregarding|bypassing|excepting|barring)\b",
    re.I,
)
# A second clause can limit the search using just a filename stem.
_ASIDE = re.compile(r"[;—–]|:\s|\s-\s|[(\[{](?=[^)\]}]*\s+\w)")


_OUTPUT_SCOPE = re.compile(
    r"\b(?:hide|suppress|redact|conceal|withhold|exclude|omit|"
    r"reveal|line numbers?|snippets?|symbols?|"
    r"(?:function|method) names?|(?:just|only) (?:the )?(?:lines?|names?|locations?)|"
    r"(?:lines?|names?|locations?) only)\b",
    re.I,
)
_OUTPUT_REQUEST = re.compile(r"\b(?:please|kindly|output|display|print)\b", re.I)
_OUTPUT_COMMAND = re.compile(
    r"(?:^|[,.?!;] |\b(?:and|also|then) )(?:(?:please|kindly) )?(?:display|output|print)\b"
    r"(?! (?:is|was|has|had)\b)",
    re.I,
)


def _scope_words(part: str) -> str:
    """Keep an omission made by the subject distinct from a request to omit code."""
    if not re.search(r"\byou\b", part, re.I) and (verb := _SKIP_ACTION.search(part + " ")):
        if not re.search(r"\bskip [a-z]+ing\b", part, re.I):
            part = part[: verb.start("action")] + part[verb.end("action") :]
    # A modifier on a noun describes the input. Leave directives such
    # as "without reading ..." and named paths for the scope checks.
    return re.sub(r"\b((?:in|on|for) an? [a-z]+) without ([a-z]+s)$", r"\1 \2", part, flags=re.I)


def action_text(part: str) -> str:
    """A condition gives context but cannot supply the requested action."""
    action = part.partition(",")[2].strip() if part.lower().startswith("if ") else part
    return re.split(
        r"\s+(?:if|when|whenever|while|once|provided that|after|before|as soon as)(?=\s+\w)",
        action,
        maxsplit=1,
        flags=re.I,
    )[0]


_ACTOR_NAME = r"(?:(?:an?|the|our|my|your|its|their|this|that)\s+)?[^\w\s]*(\w+)"
_REPORT_ACTOR = re.compile(
    rf"(?:{AUXILIARY}|\b(?:by|has|have|had))\s+{_ACTOR_NAME}",
    re.I,
)
# In "is Ledger applying" the name acts. In "is the Account limit
# applied" the same position holds the object.
_ONGOING_ACTOR = re.compile(
    rf"\b(?:is|am|are|was|were)\s+{_ACTOR_NAME}"
    r"[^\w\s]*(?:\s+(?:\w+ly|still|now|not|just|even|always|never)){0,3}\s+\w+ing\b",
    re.I,
)
_DECLARATION_NAME = re.compile(
    r"(?i:\b(?:class|struct|type|interface|trait|enum|function|method|constructor|"
    r"field|property|variable|constant|parameter|attribute)\s+)"
    r"(?:(?i:named|called)\s+\S|[^\w\s]*[A-Z]\w*)|"
    r"(?i:\b(?:named|called)\s+)[^\w\s]*[A-Z]\w*"
)
_EXTRA_CLAUSE = re.compile(
    r"\b(?:and|but|also|then|or|plus|yet)\s+(?!(?:an?|the|our|my|their|its)\b)", re.I
)


def _named_actor(part: str) -> bool:
    # Active subjects and passive agents can both specify a required owner.
    if _DECLARATION_NAME.search(part):
        return True
    action = action_text(part)
    if any(
        name[0].isupper() and not name.isupper()
        for pattern in (_REPORT_ACTOR, _ONGOING_ACTOR)
        for name in pattern.findall(action)
    ):
        return True
    role = class_subject(action)
    return bool(role and not role.name.isupper())


def _ask(part: str) -> bool:
    if len(list(_ASK.finditer(part))) != 1:
        return False
    if _ASK.match(part):
        return True
    condition, comma, ask = part.partition(",")
    return bool(
        comma
        and condition.lower().startswith("if ")
        and len(condition.split()) >= 3
        and _ASK.match(ask.strip())
        and len(ask.split()) >= 3
    )


_OUTPUT_NOUN = re.compile(
    r"^which output (?!(?:names|locations|results|lines|numbers|formats|identifiers)\b)"
    r"(?=[a-z]+s [a-z])",
    re.I,
)


def inspection_intent(query: str) -> str:
    """A contrast between two observed states can describe a single symptom."""
    if len(query) > 256:
        return query
    context, stop, rest = query.partition(". ")
    if not stop or not re.search(r"\b(?:i|my|our|we)\b", context, re.I):
        return query
    condition = re.search(
        r"\bbut not (?P<when>when (?:the )?[a-z]+ (?:is|was|are|were) [a-z]+ed)$",
        context,
        re.I,
    )
    if (
        not condition
        or _DIFFERENT_REQUEST.search(condition[0])
        or re.search(
            r"\b(?:modules?|search|searched|ignored|excluded|omitted|skipped|avoided)\b",
            condition[0],
            re.I,
        )
    ):
        return query
    return context[: condition.start()] + context[condition.start("when") :] + stop + rest


def questions(query: str, *, preview_only: bool = False) -> tuple[str, str, str] | None:
    """Split a report and two questions while preserving the subject of each action."""
    if not 1 <= len(query) <= 256 or not query.isprintable():
        return None
    if not preview_only:
        # Extra spaces cannot change which parts of a request restrict the search.
        query = re.sub(" +", " ", query)
        # The source command can join two locations for a catalog lookup.
        # Preview evidence needs both question marks in the original request.
        if query.count("?") == 1 and re.search(r"\. where .+ and where ", query, re.I):
            query = re.sub(r" and (?=where )", "? ", query, count=1, flags=re.I)
    if (
        query.count("?") != 2
        or not query.endswith("?")
        or (not preview_only and any(c in query for c in ("/", "\\", "=", "\x60")))
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ONE_LOCATION.search(query)
        or _requested_count(query)
        or (not preview_only and _ASIDE.search(query))
        or _SEARCH_SCOPE.search(query)
        or _limited(query)
        # A circumstance such as "outside Europe" can describe the
        # symptom in a supplied preview. It cannot justify a new read.
        or (not preview_only and _limited_questions(query))
        or _context_only(query)
    ):
        return None
    before, after = query[:-1].split("?")
    context, _, first = before.rpartition(". ")
    first, second = first.strip(), after.strip()
    report = re.sub(r"\b(does|did)n['’]t\b", r"\1", context, flags=re.I)
    if (
        not context
        or re.search(r"[.;!](?=\s|$)", context)
        or not _observed(report)
        or (not preview_only and _qualifies_location(query, context))
        # A named operand can guide excerpts inside an existing preview.
        # It cannot choose another file without an exact declaration check.
        or _OUTPUT_SCOPE.search(query)
        or _OUTPUT_COMMAND.search(context)
        or any(
            not _ask(part)
            or len(part.split()) < 3
            or (not preview_only and part.count(",") > int(part.lower().startswith("if ")))
            or (not preview_only and _EXTRA_CLAUSE.search(part))
            or (
                not preview_only
                and (
                    _location_request(part, context) or _named_actor(part) or _ordered_anchors(part)
                )
            )
            or _OUTPUT_REQUEST.search(_OUTPUT_NOUN.sub(" ", part))
            or _DIRECTIVE.search(part)
            or _SCOPE.search(_scope_words(part))
            or _DIFFERENT_REQUEST.search(part)
            for part in (first, second)
        )
    ):
        return None
    return context, first, second


def aligned_report(query: str, question: str) -> bool:
    """Apply the same scope limits before fetching and before ranking."""
    context = query[: -(len(question) + 1)].strip(" ,.;")
    # An extra instruction before the observation can restrict the read.
    if (
        re.search(r"[.;!?](?=\s|$)(?!\s+(?:after|before|if|when|while)\b)", context, re.I)
        or _SEARCH_SCOPE.search(query)
        or not _observed(context)
    ):
        return False
    # The question parser already ruled out a directive to skip source.
    intent = _SKIP_ACTION.sub("", question)
    return not (
        _SCOPE.search(intent)
        or _DIRECTIVE.search(question)
        or _LIMITED.search(question)
        or _LIMITED_REPORT.search(query)
    )


def actor_prefix(question: str) -> str:
    """Bound the noun phrase before an operation and its object."""
    if not (m := re.match(r"(?:where|how|why) " + AUXILIARY + r"\s+(.+)", question, re.I)):
        return ""
    subject = m[1]
    # An explicit operation in a later purpose clause cannot become
    # part of the actor ("recover the value to resolve a conflict").
    clause = re.match(
        r"((?:[\w-]+ ){1,4}?)[\w-]+ (?:just )?(?:an?|the|its|their|our|my|this|that)\b",
        subject,
        re.I,
    )
    verb = re.match(
        r"((?:[\w-]+ ){1,4}?)(?:skip|pick|choose|select|resolve|match)\b", subject, re.I
    )
    return min((str(m[1]) for m in (verb, clause) if m), key=len, default="")


def actors(question: str) -> list[str]:
    """When the verb is unclear, reserve the first few words for a possible subject."""
    result = SUBJECT.findall(question)
    if prefix := actor_prefix(question):
        result.append(prefix)
    elif m := re.match(r"(?:where|how|why) " + AUXILIARY + r"\s+(.+)", question, re.I):
        result.append(" ".join(m[1].split()[:4]))
    return result


# In a report, "show" can connect a plural subject to a measured value.
# Only mask the verb during the request check. Rank the original observation.
_MEASUREMENT = re.compile(
    r"(?:(?P<article>our|my|these|the) (?:[a-z][\w-]* )?|[a-z][\w-]* )"
    r"[a-z][\w-]+s (?P<verb>show) "
    r"(?P<value>\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten) (?P<unit>[a-z][\w-]*)"
    r" (?:after|before|despite|during|for|on|per|with)(?: [a-z][\w-]*){1,4}",
    re.I,
)
_INSTRUCTION = re.compile(
    r"^(?:\w+ing|besides|beyond|except|in|at|on|by|for|to|from|about|with|as|under|"
    r"after|before|when|if|only|just|first|then)\b|"
    rf"\b(?:{_NOT_A_SYMPTOM}|please|kindly|always|could|may|should|would|must|"
    r"hide|nothing|apart|outside|within|from|lines?|symbols?|methods?|matches|modules?|"
    r"locations?|functions?|alternatives?|candidates?)\b",
    re.I,
)


def _request_context(query: str, context: str) -> str:
    m = _MEASUREMENT.fullmatch(context)
    if (
        not m
        or _INSTRUCTION.search(context)
        or _LIMITED_REPORT.search(query)
        or _SEARCH_SCOPE.search(query)
    ):
        return context
    # Without a determiner a leading phrase can modify an imperative.
    # A zero value with a singular unit cannot ask for a count of results.
    if not m["article"] and (
        m["value"].lower() not in ("0", "zero")
        or m["unit"].lower().endswith("s")
        and not m["unit"].lower().endswith("ss")
    ):
        return context
    return context[: m.start("verb")] + context[m.end("verb") :]


def actions(query: str) -> tuple[str, str, str] | None:
    """Split a report and two questions without reinterpreting owner or scope requests."""
    if not 1 <= len(query) <= 256 or len(query.split()) < 16 or not query.endswith("?"):
        return None
    if (
        query.count("?") > 2
        or not query.isprintable()
        or any(c in query for c in ("/", "\\", "`"))
        # The encoder check owns two-stage questions about form values.
        or "=" in query
        # Identifying a specific callee needs the verified handoff.
        or re.search(r"\bwhich (?:helper|lookup|method|function|module)\b", query, re.I)
        or _OTHER_OWNER.search(query)
        or _context_only(query)
        or _requested_count(query)
    ):
        return None
    asks = list(_ASK.finditer(query))
    if len(asks) != 2:
        return None
    first, second = asks
    if first.start(1) > query.index("?") or second.start(1) < first.end(1):
        return None
    context = query[: first.start(1)].strip(" ,.;")
    left = query[first.start(1) : second.start()].strip(" ,;?")
    right = query[second.start(1) : -1].strip()
    if not _observed(context):
        return None
    context_check = _request_context(query, context)
    if _DIFFERENT_REQUEST.search(context_check) or _DIFFERENT_REQUEST.search(
        query[first.start(1) :]
    ):
        return None
    if not re.search(
        r"\b(?:and|plus|also|then)\b|[?;]", query[second.start() : second.start(1)], re.I
    ):
        return None
    if re.search(
        r"\b(?:caller|callee|dependency|dependencies|list of)\b", left + " " + right, re.I
    ):
        return None
    if _SCOPE.search(left + " " + right):
        return None
    for ask in left, right:
        if len(ask.split()) < 3 or not re.fullmatch(r"(?:[a-zA-Z0-9, -]|(?<=\w)['’](?=\w))+", ask):
            return None
        # "Test" can describe the client in the observation and the question.
        nouns = ask
        if re.search(r"\bin (?:a|the) test\b", context, re.I):
            nouns = re.sub(r"\btest (?=[a-z]+ [a-z]+\b)", "", ask, flags=re.I)
        if _ordered_anchors(ask) or _OTHER_INTENT.search(nouns) or _DIRECTIVE.search(ask):
            return None
    return context, left, right


_DOC = re.compile(r"""^\s*(?:[rbftu]{0,2})['"]""", re.I)
_PYTHON_MARK = re.compile(r"""#|'{3}|"{3}""")
_BLOCK = re.compile(r"//|/\*|\*/")


def _python_sections(lines: list[str]) -> Iterator[tuple[str, int]]:
    close = ""
    for line in lines:
        cut = 0 if close or _DOC.match(line) else len(line)
        for marker in _PYTHON_MARK.finditer(line):
            if close:
                if marker[0] == close:
                    close = ""
            else:
                cut = min(cut, marker.start())
                if marker[0] == "#":
                    break
                close = marker[0]
        yield line, cut


def sections(text: str, path: str) -> Iterator[tuple[str, int]]:
    """Only the portion before a possible comment counts as body evidence."""
    lines = text.split("\n")
    if path.endswith((".py", ".pyi", ".pyw")):
        yield from _python_sections(lines)
        return
    nested = path.endswith((".rs", ".swift", ".kt", ".kts", ".scala", ".sc"))
    depth = 0
    for line in lines:
        cut = 0 if depth else len(line)
        for marker in _BLOCK.finditer(line):
            if depth:
                if marker[0] == "*/":
                    depth -= 1
                elif nested and marker[0] == "/*":
                    depth += 1
            elif marker[0] != "*/":
                cut = min(cut, marker.start())
                # A URL can precede the start of a real block on this line.
                if marker[0] == "/*":
                    depth = 1
        yield line, cut


@dataclass(frozen=True, slots=True, repr=False)
class Layout:
    ends: tuple[int, ...]
    code: bytes
    title: frozenset[bytes]
    average: int = 50
    factor: float = 1.0


@dataclass(frozen=True, slots=True)
class Match:
    path: str
    score: float
    local: int
    windows: Mapping[int, float] = field(default_factory=dict, repr=False, compare=False)

    literals: int = 0
    # Windows containing all the winning passage's code terms.
    supported: frozenset[int] = field(default_factory=frozenset, repr=False, compare=False)
    code_terms: frozenset[bytes] = field(default_factory=frozenset, repr=False, compare=False)

    def peak(self, ranges: tuple[tuple[int, int], ...]) -> float:
        return max((self.windows.get(i, 0.0) for a, b in ranges for i in range(a, b)), default=0.0)

    def near(self, ranges: tuple[tuple[int, int], ...]) -> float:
        return min(1.0, self.peak(ranges) / self.score) if self.score > 0 else 0.0


def _eligible(path: str) -> bool:
    *dirs, leaf = path.lower().split("/")
    return (
        _NON_SOURCE.isdisjoint(dirs)
        and leaf not in ("build.rs", "package-info.java", "module-info.java", "doc.go")
        and not leaf.endswith((".d.ts", ".test.ts", ".spec.ts", "_test.go"))
    )


def _score(doc: _Document | Document, weights: Mapping[bytes, float], *, code_only: bool) -> Match:
    # Visit the postings for words in the request only. A word can contribute to two windows.
    ends, code = doc.layout.ends, doc.layout.code
    counts: dict[int, Counter[bytes]] = defaultdict(Counter)
    body: dict[int, Counter[bytes]] = defaultdict(Counter)
    evidence: dict[int, set[bytes]] = defaultdict(set)
    for word in weights:
        for i in doc.positions.get(word, ()):
            if code_only and code[i] != 1:
                continue
            block = bisect_right(ends, i)
            for j in (block - 1, block):
                if j >= 0:
                    counts[j][word] += 1
                    if code[i]:
                        body[j][word] += 1
                        if code[i] == 1:
                            evidence[j].add(word)
    # Saturate repeats inside the window. Discount text outside the body.
    best, local, literals = 0.0, 0, 0
    peaks: dict[bytes, float] = {}
    windows = {}
    winner = -1
    average = doc.layout.average
    for start, words in counts.items():
        left = ends[start - 1] if start else 0
        right = ends[min(start + 1, len(ends) - 1)]
        all_norm = 0.65 + 0.35 * (right - left) / average
        code_norm = 0.65 + 0.35 * ((right - left) - code.count(0, left, right)) / average
        score = 0.0
        for k, n in words.items():
            m = body[start][k]
            value = weights[k] * (0.75 * m / (m + code_norm) + 0.25 * n / (n + all_norm))
            peaks[k] = max(value, peaks.get(k, 0.0))
            score += value
        windows[start] = score
        if score > best:
            winner = start
            best, local = score, len(evidence[start])
            literals = len(body[start]) - local
    title = 0.0 if code_only else sum(w for k, w in weights.items() if k in doc.layout.title)
    # A coherent passage carries most of the weight. Give a repeated term
    # elsewhere in the file no more credit than its strongest occurrence.
    value = 0.85 * best + 0.15 * (sum(peaks.values()) + title)
    code_terms = frozenset(evidence[winner]) if local else frozenset()
    supported = (
        frozenset(k for k, v in evidence.items() if code_terms <= v) if local else frozenset()
    )
    return Match(
        doc.path, value * doc.layout.factor, local, windows, literals, supported, code_terms
    )


def ranked(documents: tuple[_Document, ...], words: set[bytes], literal: set[bytes]) -> list[Match]:
    return rank(
        tuple(d for d in documents if _eligible(d.path)),
        {w: 1.5 if w in literal else 1.0 for w in words | literal},
    )


def rank(
    docs: tuple[_Document | Document, ...],
    boosts: Mapping[bytes, float],
    *,
    code_only: bool = False,
) -> list[Match]:
    freq = {w: sum(w in d.positions or w in d.layout.title for d in docs) for w in sorted(boosts)}
    weights = {w: log1p((len(docs) + 0.5) / (n + 0.5)) * boosts[w] for w, n in freq.items() if n}
    # Avoid materializing thousands of windows for a common word in generated code.
    if sum(len(d.positions.get(w, ())) for d in docs for w in weights) > 32768:
        return []
    return sorted(
        (_score(d, weights, code_only=code_only) for d in docs), key=lambda m: (-m.score, m.path)
    )


def single(matches: list[Match], overall: Mapping[str, float]) -> tuple[str, ...]:
    """A passage and the document must independently favor the same file."""
    if len(matches) < 2:
        return ()
    top, second = matches[:2]
    if top.local < 2 or top.score < 2.5:
        return ()
    wide = overall[top.path]
    rival = max(overall[m.path] for m in matches[1:])
    # Both scores must lead by 20% and at least one by 50%.
    # A shared vocabulary often identifies the subsystem alone.
    if wide <= 1.2 * rival or top.score <= 1.2 * second.score:
        return ()
    if wide <= 1.5 * rival and top.score <= 1.5 * second.score:
        return ()
    return (top.path,)
