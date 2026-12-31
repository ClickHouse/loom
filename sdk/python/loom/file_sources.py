"""Supplement a declaration catalog with word positions from the caller's checkout."""

from __future__ import annotations

import asyncio
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from itertools import chain, pairwise
from math import log
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import (
    file_action_details,
    file_aggregate_errors,
    file_cached_filters,
    file_call_values,
    file_checked_arguments,
    file_claims,
    file_class_choices,
    file_class_handlers,
    file_class_operands,
    file_collection_errors,
    file_composition,
    file_converters,
    file_decoder_pairs,
    file_dispatch,
    file_encoders,
    file_factory_defaults,
    file_field_writes,
    file_forwarded_defaults,
    file_generators,
    file_go_settings,
    file_java_conditions,
    file_local_calls,
    file_optional_components,
    file_paired_columns,
    file_paired_inputs,
    file_passage_links,
    file_passage_pairs,
    file_passage_terms,
    file_passages,
    file_path_builders,
    file_raised_types,
    file_report_lead,
    file_result_uses,
    file_rust_conditions,
    file_rust_reports,
    file_scoped_pairs,
    file_sequence_order,
    file_spelling_pairs,
    file_subjects,
    file_writer_flags,
)
from loom.file_absence import absence_request
from loom.file_annotations import bound_request, field_bounds
from loom.file_behaviors import (
    Behavior,
    BranchIndex,
    _available,
    _methods,
    behavior_paths,
    behavior_request,
    branches,
)
from loom.file_bindings import binding_paths, binding_request, binding_sites
from loom.file_branches import copy_setting, returned_copies
from loom.file_callback_recovery import Recovery, needs_recovery, recovery_call, recovery_sites
from loom.file_class_questions import request as class_question
from loom.file_construction import (
    Construction,
    can_construct,
    construction_paths,
    construction_sites,
)
from loom.file_defaults import Interface, default_paths, default_request, read_interfaces
from loom.file_delegation import Evidence, delegated_error, error_operations
from loom.file_diagnostics import can_diagnose, diagnostic_paths, diagnostic_sites
from loom.file_endpoints import Route, can_trace, java_routes, trace_request
from loom.file_escapes import EscapeSite, escape_request, escape_sites
from loom.file_fallbacks import Fallback, can_retry, fallback_paths, java_fallbacks
from loom.file_filters import filter_request
from loom.file_handoffs import Calls, can_pair, handoffs, pair_paths, result_link
from loom.file_headers import HeaderSite, can_emit, header_paths, header_sites, response_header
from loom.file_hooks import hook_request, hook_sites
from loom.file_intent import (
    _COMMAND,
    _SEPARATOR,
    _TEMPORAL,
    IDENTIFIER_PART,
    Sentence,
    coordinated_actions,
    paired_locations,
    sentences,
    simple_report,
)
from loom.file_intervals import interval_request, interval_sites, names_boundary
from loom.file_limits import limit_checks
from loom.file_links import Link
from loom.file_lookups import Lookup, lookup_request, lookup_sites
from loom.file_omissions import can_omit, omission_paths, omission_sites
from loom.file_operations import Operation, can_pair_operations, operation_paths, operation_sites
from loom.file_operators import OperatorSite, can_trace_operator, operator_paths, operator_sites
from loom.file_options import OptionProof, can_follow, go_loader, option_paths, option_routes
from loom.file_ordering import OrderSite, observed_tie, order_operands, order_request, reports_tie
from loom.file_overloads import overload_request
from loom.file_ownership import CopySite, can_copy, copy_paths, copy_site, needs_copy
from loom.file_predicates import can_check_predicate, predicate_paths, predicate_sites
from loom.file_preview_owners import (
    Members,
    Observations,
    comparing_runs,
    method_roles,
    observed_methods,
    requested_members,
)
from loom.file_query_values import query_request, query_sites
from loom.file_reported_owner import request as reported_owner
from loom.file_rust import can_check_integer, overflow_paths, overflow_sites
from loom.file_scopes import LocalFunction, error_message, leading_error
from loom.file_script_errors import ScriptError, can_trace_error, script_error_paths, script_errors
from loom.file_selection import (
    _DEFINITION_REQUEST,
    _EXCLUSION,
    _QUESTION_START,
    _checked_files,
    _function_names,
    _locations,
    _ordered_anchors,
    _root,
    repository_path,
    source_command,
)
from loom.file_sequences import sequence_paths, sequence_sites
from loom.file_slices import SliceSite, conflicting_slice, slice_request, slice_sites
from loom.file_stage_links import Stage, can_stage, rust_loader, stage_links, stage_paths
from loom.file_string_parts import string_request, string_sites
from loom.file_topics import Topic
from loom.file_traversals import walk_request, walks
from loom.file_validators import Validation, validation_paths, validator_checks
from loom.pointers import (
    _DEFINITION_SOURCE,
    _LANE_SOURCE,
    DOC_WORDS,
    TEST_WORDS,
    implementation_path,
)

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_declaration_evidence import DeclarationEvidence, Site

_FILE_BYTES = 256 * 1024
_TOTAL_BYTES = 4 * 1024 * 1024
_FILE_TERMS = 65_536
_TOTAL_TERMS = 524_288
_VOCABULARY = 65_536
_MEMO_WORDS = 2048
_MEMO_CHARACTERS = 32
_MEMO_TERMS = 4
_Spelling = tuple[tuple[bytes, ...], bytes | None]
_WINDOW = 48
_LEAD = 4 / 3
_MAX_PARTS = 4  # Each part can require a pass over the matching positions.
_MIN_SOURCE_TERMS = 3
_IDENTIFIER = re.compile(r"\w+")
_SPELLED = re.compile(r"_|[a-z0-9][A-Z]|[A-Z][A-Z][a-z]|[a-zA-Z][0-9]|^[A-Z]+$")
_COMMON = frozenset(
    """about above after again all already am an any are as at back be because been before
    being below but by can could did do does doing down during each else even ever every
    file find first for from function get gets getting go had has have having he her here
    him his how if in into is it its itself just last like locate make makes may me method
    might module more most must my no now of off on once one only other our out over own
    same say see she should so some such than that the their them then there these they
    this those through to too under until up use used using very want was we were what
    when where which while who why will with within would you your implementation code
    place and or methods functions modules both between""".split()
)
_SKIP = (
    TEST_WORDS
    | DOC_WORDS
    | frozenset(
        """across also although barring between call called caller callers calls dependencies
        despite examples except excepting exclude excluding files follow handoff implementations
        instead lest locations modules neither never no nor not otherwise paths separate specs
        then unless versus whether without""".split()
    )
)
_REQUEST = re.compile(r"\b(?:find|how|identify|locate|show|what|where|which|who|why)\b", re.I)
_AUXILIARY = file_passages.AUXILIARY
_YES_NO = re.compile(rf"(?:{_AUXILIARY}|is|are|was|were|has|have|had)\b", re.I)
_SUBJECT = file_passages.SUBJECT
_RECIPIENT = re.compile(
    rf"(?:when|where|how) {_AUXILIARY} (?:an? |the )?(\w+(?: \w+){{0,3}}) "
    r"(receive|get|take|accept) .+",
    re.I,
)
_RECORD_SUBJECT = re.compile(rf"({_AUXILIARY})\s+(?:an?|the)(?=\s+\w+\s+record\b)", re.I)
_PRONOUN = re.compile(rf"(?i:{_AUXILIARY})\s+I(?=\s+[a-z])")
_ARTICLE = re.compile(r"^A(?=\s+(?!(?:is|was|has)\b)[a-z])")
# A noun can name a target anywhere in a request. A matching reference is not a declaration.
_DECLARATION_NOUN = re.compile(
    r"\b(?:class(?:es)?|propert(?:y|ies)|alias(?:es)?"
    rf"|(?:a|an|the)\s+(?:(?!{_AUXILIARY}\b)\w+\s+)*records?"
    r"|records?(?=\s+(?:on|in|for|of|named)\b|[.?]?$)"
    r"|(?:function|func|fn|def|method|procedure|routine|subroutine|helper|callable|callback|handler"
    r"|constructor|destructor|accessor|getter|setter|struct|structure|interface|protocol|enum"
    r"|enumeration|type|typedef|trait|union|fixture|module|namespace|member|attribute|field"
    r"|variable|var|constant|const|macro|symbol|identifier)s?)\b",
    re.I,
)
_DEFINITION = re.compile(
    r"\b(?:defin(?:e[ds]?|ing|itions?)|declar(?:e[ds]?|ing|ations?)|implement(?:s|ed|ing|ations?)?)\b",
    re.I,
)
_DEFINITION_TARGET = re.compile(
    _DEFINITION_REQUEST.format(name=r"[a-z_]\w*") + r"(?=\s+(?:for|in|with|when)\b|[.?]?$)",
    re.I,
)
_MULTIPLE = re.compile(
    r"(?:^|[.!]\s+|\b(?:please|you)\s+)trace\b"
    r"|\bboth\b.*\band\b"
    r"|\b(?:and|or)\s+(?:the\s+)?(?:code|definition|implementation|trace)\b"
    r"|\b(?:find|locate|identify|show|include|give)\b.*\b(?:and|or)\b",
    re.I,
)


def _digest(term: str) -> bytes:
    # The index outlives the supplied text. Keep neither source words nor the query.
    return sha256(term.encode()).digest()


def _roots(text: str, *, keep_common: bool = False) -> Iterator[str]:
    for match in IDENTIFIER_PART.finditer(text):
        word = match[0].lower()
        if not keep_common and (len(word) < 2 or word in _COMMON):
            continue
        # Match prose such as "entries skipped" to entry and skip in code.
        if len(word) > 4 and word.endswith("ies"):
            root = word[:-3] + "y"
        elif len(word) > 5 and word.endswith(("ed", "ing")):
            root = word[:-2] if word.endswith("ed") else word[:-3]
            if root[-1] == root[-2] and root[-1] in "bdgmnprt":
                root = root[:-1]
        else:
            root = _root(word)
        yield root


def _terms(text: str, *, keep_common: bool = False) -> Iterator[bytes]:
    return map(_digest, _roots(text, keep_common=keep_common))


def _subject_terms(text: str) -> Iterator[bytes]:
    # A leading predicate such as "is" must still precede "delete".
    # Object nouns such as "file" also matter for an exact action.
    return _terms(text, keep_common=True)


def _stages(query: str, *, include_context: bool = True) -> tuple[str, str] | None:
    """Two location requests, or a trace from one operation to another."""
    if (
        len(query) > 256
        # A call or quoted literal can name a target absent from both files.
        # Accept ordinary prose and apostrophes within words.
        or not re.fullmatch(r"(?:[a-zA-Z0-9_ ,.?-]|(?<=[A-Za-z])['’](?=[A-Za-z]))+", query)
        or "?" in query[:-1]
        or _EXCLUSION.search(query)
        or _DEFINITION.search(query)
        or re.search(
            r"\b(?:not|cannot|never|no|neither|nor|unless|instead|except|excluding)\b|n['’]t\b"
            r"|\b(?:and|or)\s+(?:which|why|who|how|what)\b",
            query,
            re.I,
        )
        or (TEST_WORDS | DOC_WORDS).intersection(re.findall("[a-z]+", query.lower()))
    ):
        return None
    locations = list(re.finditer(r"(?<!\.)(?<!::)\bwhere\s+", query, re.I))
    # A preceding sentence may describe the problem. A follow-up asks for
    # another answer even if only the last sentence ends in a question mark.
    steps = query[locations[0].start() :] if locations else query
    if any(_QUESTION_START.match(s.strip()) for s in re.split(r"[.!;]\s+", steps)[1:]):
        return None
    if locations:
        if len(locations) != 2 or not re.search(r"\band\s+$", query[: locations[1].start()], re.I):
            return None
        start = 0 if include_context else locations[0].start()
        return query[start : locations[1].start()], query[locations[1].end() :]
    trace = re.fullmatch(
        r"(?:please\s+)?(?:trace|follow)\s+(.+?)\s+from\s+(.+?)\s+(?:to|through)\s+(.+)",
        query,
        re.I,
    )
    if trace:
        return trace[1] + " " + trace[2], trace[3]
    return None


def _question(query: str) -> bool:
    """Only a single prose request, with at most one explicit identifier."""
    return (
        re.fullmatch(r"[a-zA-Z0-9_ ,.'-]+\??", query) is not None
        and not _MULTIPLE.search(query)
        # "Does the checkout record" has a verb. "The refund record" names a type.
        and not _DECLARATION_NOUN.search(_RECORD_SUBJECT.sub(r"\1", query))
        and not re.search(r"'\w+'|n't\b|\b(?:test\w*|document\w*|docstring\w*)\b", query, re.I)
        and len(_REQUEST.findall(query)) <= 1
        and _SKIP.isdisjoint(re.findall("[a-z]+", query.lower()))
    )


def _yes_no(part: Sentence) -> bool:
    return bool(_YES_NO.match(part.text) or _YES_NO.match(part.action))


def _request_terms(part: Sentence) -> set[bytes]:
    action = part.action
    if command := _COMMAND.match(action):
        # The file need not say "show" to support a declaration request.
        return set(_terms(action[command.end() :]))
    if part.asked or _REQUEST.search(action) or _yes_no(part):
        return set(_terms(action))
    return set()


def _clauses(query: str) -> tuple[list[str], set[bytes]]:
    """Split independent requests and collect terms a repeated object can hide."""
    parts = sentences(query)
    # A named check of "that condition" refers to the reported failure.
    # A different request must have evidence of its own.
    if len(parts) == 2 and _FAILURE.search(parts[0].text):
        question = parts[1].text
        name = ""
        if site := _FAILURE_SITE.fullmatch(question):
            name = site[1] if _REFERENCE.fullmatch(site[3].strip()) else ""
        elif ask := _WHERE_CHECK.fullmatch(question):
            name = _referenced_check(ask)
        if _SPELLED.search(name):
            return _SEPARATOR.split(query), set()
    clauses = []
    required: set[bytes] = set()
    for part in parts:
        clauses.extend(_SEPARATOR.split(part.text))
        if len(parts) > 1 and (terms := _request_terms(part)):
            # Two words from the report can meet the clause minimum on their own.
            other = {w for s in parts if s is not part for w in _terms(s.text)}
            if len(terms & other) >= 2:
                # In "Does it get the lease clock?" only the object is indexed.
                # A report cannot supply the missing term for that question.
                if len(terms) < _MIN_SOURCE_TERMS and _yes_no(part):
                    return [], set()
                required.update(terms)
    return clauses, required


def _parts(query: str, repeated: _Repeated | None) -> tuple[list[tuple[bytes, ...]], set[bytes]]:
    parts = []
    # "Does the queue store ..." requires the queue, even when only the
    # action and the object occur in this checkout.
    modifiers = {w for subject in _SUBJECT.findall(query) for w in _terms(subject)}
    if repeated:
        # Compare implementations on the reported behavior and exact name.
        # Words in the request for a check can occur in an interface comment.
        if repeated.outcome:
            # Include the reported exception when comparing a guard to its declaration.
            return [
                (
                    *repeated.action,
                    *repeated.success,
                    *repeated.outcome,
                    *repeated.failure,
                    *_terms(repeated.name),
                )
            ], modifiers
        report, _, _ = query.partition(". ")
        report = report.replace("doing the same thing ", "doing that ")
        return [(*_terms(report), *_terms(repeated.name))], modifiers
    # The target of a definition request must stand on its own. The verb is
    # verified against declaration metadata, not words in a source passage.
    if _DEFINITION_TARGET.match(query):
        query = _DEFINITION.sub(" ", query)
    clauses, required = _clauses(query)
    modifiers.update(required)
    for item in clauses:
        head, *tail = _TEMPORAL.split(item)
        parts.append(tuple(_terms(head)))
        for text in tail:
            words = tuple(_terms(text))
            # A single event like "after rollback" qualifies the preceding action.
            # It must occur in the source but need not distinguish the file alone.
            if parts[-1] and len(text.split()) == len(words) == 1:
                modifiers.update(words)
                parts[-1] += words
            else:
                parts.append(words)
    return parts, modifiers


class _Repeated(NamedTuple):
    name: str
    action: tuple[bytes, ...]
    success: set[bytes]
    failure: set[bytes]
    prohibition: bytes
    outcome: tuple[bytes, ...] = ()
    actor: bytes = b""


def _prohibition(verb: str, obj: str, context: str) -> bytes:
    # Stems help rank a passage but can conflate state with stats.
    # All three parts come from the same restricted clause grammar.
    return _digest(f"{verb} {obj} {context}")


# The success and failure share an action. Bind the two contexts before
# splitting the question into passages so neither becomes a separate task.
_WHERE_CHECK = re.compile(
    r"[Ww]here (?:in (\w+) is (.+) (?:checked|enforced)"
    r"|is (.+) in (\w+)|does (\w+) (?:check|enforce|guard) (.+))"
)
_CONTEXT = r"(?:in|during|while) (?:an? |the )?([a-z]+)"


_DIRECT_ACTION = r"([a-z]+) (?:an? |the )?([a-z]+(?: [a-z]+){0,3}?)"


def _verb_object(verb: str, obj: str) -> tuple[bytes, ...]:
    # Intervening prepositions can reverse which object is acted on.
    words = [verb, *obj.split()]
    action = tuple(_terms(" ".join(words)))
    return action if _COMMON.isdisjoint(words) and len(action) == len(words) else ()


def _referenced_check(ask: re.Match[str]) -> str:
    if _REFERENCE.fullmatch(ask[2] or ask[3] or ask[6]):
        return ask[1] or ask[4] or ask[5]
    return ""


def _contrast_check(check: str, verb: str, failed: str) -> str:
    if ask := _WHERE_CHECK.fullmatch(check):
        return _referenced_check(ask)
    # An explicit prohibition must name the failing actor and the action,
    # not the successful actor from the first half of the report.
    target = re.fullmatch(
        r"(?:[Pp]oint me to|[Ss]how me|[Ff]ind|[Ll]ocate) the (?:check|guard) in (\w+) "
        r"that (?:disallows|blocks|prevents) the ([a-z]+)'s ([a-z]+)",
        check,
    )
    return target[1] if target and target[2] == failed and target[3] == verb else ""


_INLINE_GUARD = re.compile(
    r"(?:[Pp]oint me to|[Ss]how me|[Ff]ind|[Ll]ocate) the (?:check|guard) in (\w+) "
    rf"that lets (?:an?|the) ([a-z]+) {_DIRECT_ACTION} "
    r"but (throws|raises an error) (?:if|when) (?:an?|the) ([a-z]+) "
    r"(?:attempts|tries) the same (direct )?([a-z]+)"
)


def _repeated_action(query: str) -> _Repeated | None:
    report, sep, check = query.rstrip("?.").partition(". ")
    if not sep:
        if inline := _INLINE_GUARD.fullmatch(report):
            name, permitted, verb, obj, error, denied, qualifier, attempt = inline.groups()
            if verb == attempt and (repeat := _repetition(name, verb, obj, permitted, denied)):
                return repeat._replace(
                    outcome=tuple(_terms((qualifier or "") + error)), actor=_digest(permitted)
                )
        return None
    sides = _CONTRAST.split(report)
    if len(sides) != 2:
        return None
    good = re.fullmatch(
        rf"(?:I|[Ww]e) can {_DIRECT_ACTION}(?: directly)? {_CONTEXT},?",
        sides[0].rstrip(),
    )
    bad = re.fullmatch(
        rf"doing (?:that|so|the same(?: thing)?) {_CONTEXT} (?:throws|raises an error)",
        sides[1].lstrip(),
    )
    if not good or not bad or not (name := _contrast_check(check, good[1], bad[1])):
        return None
    return _repetition(name, good[1], good[2], good[3], bad[1])


def _repetition(name: str, verb: str, obj: str, permitted: str, denied: str) -> _Repeated | None:
    action = _verb_object(verb, obj)
    success, failure = set(_terms(permitted)), set(_terms(denied))
    if (
        len(action) < 2
        or not success
        or not failure
        or success == failure
        or not (success | failure).isdisjoint(action)
    ):
        return None
    return _Repeated(name, action, success, failure, _prohibition(verb, obj, denied))


class _SourceQuery(NamedTuple):
    parts: list[tuple[bytes, ...]]
    modifiers: set[bytes]
    terms: list[bytes]
    anchor: str
    prose: str
    repeated: _Repeated | None


def _source_query(query: str, catalog: FileCatalog) -> _SourceQuery | None:
    """Check the single-file question before reading any source."""
    if len(query) > 256 or not query.isprintable() or not _question(query):
        return None
    if reports_tie(query, catalog._owners) or names_boundary(query):
        return None
    repeated = _repeated_action(query) if catalog._locals and catalog._contracts else None
    if repeated and not (
        any(d.name == repeated.name for d in catalog._contracts)
        and any(item.qualified.endswith("::" + repeated.name) for item in catalog._locals or ())
    ):
        repeated = None
    parts, modifiers = _parts(query, repeated)
    terms = sorted({term for part in parts for term in part})
    anchors = set(_ordered_anchors(query))
    # Exempt only the grammatical occurrence. A later "when I is set" still counts.
    prose = _PRONOUN.sub(lambda m: m[0][:-1] + "i", _ARTICLE.sub("a", query))
    if repeated:
        # Each sentence has a verified grammatical opening. Preserve
        # the spelling of the named check and every other identifier.
        report, sep, check = prose.partition(". ")
        prose = report[:1].lower() + report[1:] + sep + check[:1].lower() + check[1:]
    anchors.update(word for word in _IDENTIFIER.findall(prose) if _SPELLED.search(word))
    if (
        len(terms) < _MIN_SOURCE_TERMS
        or not all(parts)
        or len(parts) > _MAX_PARTS
        or len(anchors) > 1
    ):
        return None
    anchor = next(iter(anchors), "")
    if anchor and len(set(terms).difference(_terms(anchor))) < 2:
        return None
    return _SourceQuery(parts, modifiers, terms, anchor, prose, repeated)


def _stage_terms(query: str, *, allow_report: bool = False) -> tuple[set[bytes], set[bytes]] | None:
    stages = _stages(query)
    if not stages:
        return None
    # A report may repeat either operation. Count the words that
    # distinguish the requests before using the report for ranking.
    if allow_report and not _ordered_anchors(query) and (actions := _plain_actions(query)):
        stages = actions
    left, right = (set(_terms(stage)) for stage in stages)
    # Each file must support two terms and add something to the other stage.
    if len(left) < 2 or len(right) < 2 or left <= right or right <= left:
        return None
    return left, right


_LIMIT_ACTION = r"(?:hit|reach|exceed|trigger|trip|throw)"
_LIMIT_NAME = r"(?P<name>[a-z][a-zA-Z]+)"
_BOUND = r"(?P<limit>[a-z ]+?)"
_LIMIT = re.compile(
    rf"(?:[Ww]hy|[Ww]here|[Hh]ow) (?:can|does|would) {_LIMIT_NAME} (?:still )?"
    rf"{_LIMIT_ACTION} {_BOUND} (?P<detail>(?:in|on|for|when|while) [a-z ]+)"
)
_TRIGGER = re.compile(
    rf"(?:[Hh]ow|[Ww]hy) (?:can|does|would) (?P<detail>[a-z ]+?) (?:still )?"
    rf"{_LIMIT_ACTION} {_BOUND} (?:in|inside|during) {_LIMIT_NAME}"
)
_TRIGGERED = re.compile(
    rf"(?:[Hh]ow|[Ww]hy) (?:is|was) {_BOUND} (?:triggered|reached|exceeded) by "
    rf"(?P<detail>[a-z ]+?) (?:in|inside|during) {_LIMIT_NAME}"
)
_LIMIT_TRACE = re.compile(r"(?:[Tt]race|[Ff]ollow) (?:what happens )?([a-z ,]+) (?:throws|fails)")
# Keep the object of a step and every qualifier. Only the temporal
# introduction and the act of receiving the input are incidental.
_OBSERVES = re.compile(
    r"\b(?:from the (?:point|moment)(?: that)?|when) it (?:encounters|receives|sees) "
)


_INPUT_REPORT = re.compile(
    r"(?:I(?:'m| am)|We(?:'re| are)) ([a-z]+ing) ((?:an?|the) [a-z ]+) "
    rf"(?:using|with) {_LIMIT_NAME}"
)
_EVENT_TRACE = re.compile(
    r"(?:Starting )?(?:when|When) (the [a-z ]+? (?:encounters|sees|receives) "
    r"(?:an?|the) (?P<received>[a-z ]+?)) "
    r"(?:during the ([a-z]+)|while ([a-z]+ing)), "
    r"(?:walk me through|take me|follow it|trace it) to "
    r"(the (?:[a-z]+ )?check that) (?:throws|fails)"
)
_APPLIES = re.compile(rf"(?:Why|How) does {_BOUND} (?:still )?(?:apply|trigger)")


class _LimitRoles(NamedTuple):
    name: str
    limit: str
    detail: str
    trace: str
    received: str = ""


def _reported_limit(parts: tuple[Sentence, ...]) -> _LimitRoles | None:
    """Keep the operation, event and limit together when each has its own sentence."""
    report, event, question = parts
    source = _INPUT_REPORT.fullmatch(report.text)
    trace = _EVENT_TRACE.fullmatch(event.action)
    limit = _APPLIES.fullmatch(question.text)
    if report.asked or not source or not trace or not limit:
        return None
    name = source["name"]
    action = tuple(_terms(source[1], keep_common=True))
    step = trace[3] or trace[4]
    if (
        not action
        or action != tuple(_terms(step, keep_common=True))
        or action != tuple(_terms(name, keep_common=True))[:1]
    ):
        return None
    return _LimitRoles(
        name,
        limit["limit"],
        "on " + source[2],
        f"{trace[1]} during the {step} to {trace[5]}",
        trace["received"],
    )


def _limit_roles(query: str) -> _LimitRoles | None:
    parts = sentences(query)
    if len(parts) == 3:
        result = _reported_limit(parts)
        return (
            result
            if result and not _SKIP.intersection(re.findall("[a-z]+", " ".join(result).lower()))
            else None
        )
    if len(parts) not in (1, 2):
        return None
    request, trace = parts[0].text, ""
    if len(parts) == 2:
        for step, cause_part in (parts, parts[::-1]):
            if direction := _LIMIT_TRACE.fullmatch(step.action):
                request = cause_part.text
                trace = _OBSERVES.sub("from ", direction[1], count=1)
                break
        else:
            return None
    # "Follow" introduces the trace only at a sentence boundary. The same
    # word in an operand still signals a second request.
    if _SKIP.intersection(re.findall("[a-z]+", (request + " " + trace).lower())):
        return None
    if single := _LIMIT.fullmatch(request):
        return _LimitRoles(single["name"], single["limit"], single["detail"], trace)
    # With the input first, we need a separate trace to identify the owner.
    if trace and (cause := _TRIGGER.fullmatch(request) or _TRIGGERED.fullmatch(request)):
        return _LimitRoles(cause["name"], cause["limit"], "on " + cause["detail"], trace)
    return None


class _Limit(NamedTuple):
    name: str
    path: str
    bound: tuple[bytes, ...]
    argument: tuple[bytes, ...]
    context: set[bytes]


def _trace_agrees(trace: str, argument: tuple[bytes, ...]) -> bool:
    # A later mention can repeat or shorten the argument. It cannot add
    # qualifiers that occur only in a comment or a different call.
    phrase: list[bytes] = []
    # A trace can say "from receiving items" without an article. Only
    # consume a step verb here. Adjectives such as "outgoing" also end in -ing.
    trace = re.sub(
        r"\b(from|while|when) (?:receiving|reading|writing|processing|checking|parsing|skipping) ",
        r"\1 ",
        trace,
    )
    for word in IDENTIFIER_PART.findall(trace):
        if word in ("a", "an", "the", "from", "when", "while", "to"):
            phrase.clear()
            continue
        phrase.extend(_terms(word, keep_common=True))
        if phrase[-1] == argument[-1]:
            if tuple(phrase) != argument[-len(phrase) :]:
                return False
            phrase.clear()
    return True


def _limit_argument(detail: str, trace: str, bound: tuple[bytes, ...]) -> tuple[bytes, ...]:
    value = re.sub(r"^\w+ (?:an? |the )?", "", detail)
    tokens = tuple(_terms(value, keep_common=True))
    # A participle describing the bound may precede the actual argument.
    if len(tokens) > 2 and tokens[1] == bound[0] and re.match(r"\w+ly \w+ed ", value):
        tokens = tokens[2:]
    elif len(tokens) > 1 and tokens[0] == bound[0] and re.match(r"\w+ed ", value):
        tokens = tokens[1:]
    return tokens if tokens and _trace_agrees(trace, tokens) else ()


_OPENING = {
    "opening parenthesis": "(",
    "opening brace": "{",
    "opening bracket": "[",
    "opening square bracket": "[",
}


def _observed_input(argument: tuple[bytes, ...], received: str) -> tuple[bytes, ...]:
    words = tuple(_terms(received, keep_common=True))
    if words and words == argument[-len(words) :]:
        return argument
    # A different input needs a proved conversion in the same dispatch.
    if argument and (symbol := _OPENING.get(received)):
        return (*argument, _digest("case " + symbol))
    return ()


def _limit_request(catalog: FileCatalog, query: str) -> _Limit | None:
    """One named operation, a specific limit and a qualified choice of owner."""
    if not (roles := _limit_roles(query)):
        return None
    name, limit, detail, trace, received = roles
    rows = catalog._owners.get(name, ())
    paths = {d.path for d in rows}
    if (
        not _SPELLED.search(name)
        or len(paths) < 2
        or len(paths) != len(rows)
        or any(not p.endswith(".java") for p in paths)
        or any(d.kind != "function" or d.tier != "treesitter" for d in rows)
        or re.search(
            r"\b(?:and|or|not|no|never|other|before|after|prior|later|earlier|both|either"
            r"|override\w*|compare\w*|test\w*|doc\w*|except|instead|without)\b",
            query,
        )
    ):
        return None
    bound = tuple(_terms(re.sub(r"^(?:an?|the) ", "", limit), keep_common=True))
    if len(set(bound)) < 2:
        return None
    context = {
        t
        for w in IDENTIFIER_PART.findall(detail + " " + trace)
        if _root(w) not in _COMMON
        for t in _terms(w)
    }
    words = tuple(_terms(trace or detail))
    terms = set(words).difference(_terms(name)).difference(bound)
    owners = {p: terms.intersection(_terms(p[:-5])) for p in paths}
    path = max(paths, key=lambda p: len(owners[p]))
    scope = owners[path]
    stem = scope.intersection(_terms(path.rsplit("/", 1)[-1][:-5]))
    if (
        not any(a in scope and b in stem and a != b for a, b in pairwise(words))
        or any(not scope > other for p, other in owners.items() if p != path)
        or (not trace and set(words) != scope)
    ):
        return None
    argument = _limit_argument(detail, trace, bound) if trace else ()
    if received:
        argument = _observed_input(argument, received)
    if trace and not argument:
        return None
    if event := _OBSERVES.search(query):
        if not argument or _OBSERVES.search(query, event.end()):
            return None
        obj = re.match(r"(?:an? |the )?([a-z ]+?) (?:while|to) ", query[event.end() :])
        if not obj:
            return None
        words = tuple(_terms(obj[1], keep_common=True))
        # A trace can abbreviate the checked input. Other descriptions
        # may depend on a conversion that the local catalog cannot prove.
        if not words or words != argument[-len(words) :]:
            return None
    return _Limit(name, path, bound, argument, context)


def _order_keys(operands: tuple[str, ...] | set[str]) -> Iterator[bytes]:
    """Directions need exact keys. An unqualified operand can name a word in a field."""
    for name in operands:
        if ":" in name:
            yield _digest(name)
        else:
            yield from _terms(name, keep_common=True)


def _ordering(query: str, catalog: FileCatalog) -> tuple[OrderSite, tuple[str, ...]] | None:
    if not catalog._orders or len(query) > 256:
        return None
    # A checked list of values can contain words that identify tests in ordinary prose.
    if reports_tie(query, catalog._owners):
        return observed_tie(query, catalog._orders)
    if request := order_request(query, catalog._orders):
        # The verified comparison is the method being requested.
        prose = re.sub(r"\b(which|what) (?:method|function)\b", r"\1", query, flags=re.I)
        return request if _question(prose.replace("? ", ". ")) else None
    return None


def _slice_query(query: str) -> tuple[bytes, set[bytes], set[bytes], bytes | None] | None:
    if (
        len(query) > 256
        or "before " not in query.lower()
        or not (request := slice_request(query))
        or _ordered_anchors(query)
    ):
        return None
    value, part, prefix, carrier = request
    if _REQUEST.search(prefix) or not _question(" ".join((value, part, prefix))):
        return None
    primary, *contrast = _CONTRAST.split(prefix)
    if len(contrast) > 1:
        return None
    return (
        _digest(value + "." + part),
        set(_terms(primary)),
        set(_terms(" ".join(contrast))),
        _digest(carrier) if carrier else None,
    )


def _can_use_single(query: str, paths: tuple[str, ...], catalog: FileCatalog) -> bool:
    if file_converters.request(catalog, query, _terms):
        return all(p.endswith(".py") for p in paths) and bool(_locations(query, paths[:1]))
    if (factory := file_factory_defaults.paths(catalog, query)) is not None:
        return bool(
            factory and all(p.endswith(".py") for p in paths) and _locations(query, factory)
        )
    if (forward := file_generators.request(query, _terms)) and all(
        p.endswith(".py") for p in paths
    ):
        if any(
            forward.candidate(link)
            for link in catalog._links
            or file_local_calls.probes(catalog, scope="method", target_name=forward.helper)
        ):
            return True
    if file_cached_filters.request(query, _terms):
        return all(p.endswith(".py") for p in paths) and bool(_locations(query, paths[:1]))
    if (part := string_request(catalog, query)) is not None:
        return bool(part and _locations(query, paths[:1]))
    if response_header(query, catalog):
        return bool(_locations(query, paths[:1])) and can_emit(query)
    if needs_copy(query, catalog):
        return bool(_locations(query, paths[:1])) and can_copy(query, catalog)
    if (encoding := file_encoders.paths(catalog, query)) is not None:
        return bool(encoding)
    if (building := file_path_builders.paths(catalog, query)) is not None:
        return bool(building)
    if (column := file_paired_columns.paths(catalog, query)) is not None:
        return bool(column)
    if (sequence := sequence_paths(catalog, query)) is not None:
        return bool(sequence)
    return bool(_locations(query, paths[:1])) and (
        _source_query(query, catalog) is not None
        or absence_request(catalog, query) is not None
        or (
            (
                overload_request(catalog, query) is not None
                or filter_request(catalog, query) is not None
            )
            and _available(catalog) is not None
        )
        or _limit_request(catalog, query) is not None
        or _ordering(query, catalog) is not None
        or (all(p.endswith(".py") for p in paths) and interval_request(catalog, query) is not None)
        or (walk_request(query) is not None and any(p.endswith(".go") for p in paths))
        or can_check_predicate(query, catalog)
        or (copy_setting(query) is not None and all(p.endswith(".py") for p in paths))
        or (_slice_query(query) is not None and all(p.endswith(".go") for p in paths))
        or (escape_request(query) is not None and any(p.endswith(".java") for p in paths))
        or bound_request(query, catalog) is not None
        or (all(p.endswith(".py") for p in paths) and lookup_request(catalog, query) is not None)
    )


def _rust_report(catalog: FileCatalog, query: str) -> file_rust_reports.Report | None:
    if _MULTIPLE.search(query) or _DEFINITION.search(query) or len(_REQUEST.findall(query)) != 1:
        return None
    return file_rust_reports.request(catalog, query, _terms)


def _report_question(query: str) -> str:
    question = file_passages.question(query)
    if _DECLARATION_NOUN.search(question) or any(
        _SPELLED.search(word) for word in _IDENTIFIER.findall(question) if word not in ("A", "I")
    ):
        return ""
    return question


_HANDOFF_REPORT = re.compile(
    r"\b(?:leads? to|feeds? into|pass(?:ed|es)? (?:on )?to|hands? (?:it )?off|through to|"
    r"ends? up in|calls? into|delegates? to|forwards? to|first and last|between)\b",
    re.I,
)
_CHOOSE_TARGET = re.compile(
    r"\b(?:pick|choose|select|resolve|match) (?:a |the )?(?:(?:more|most) [a-z]+ )?"
    r"(?:class|type)(?= (?:and|for|when|if)\b)",
    re.I,
)


def _aligned_question(query: str) -> str:
    question = file_passages.question(query, behavior=True)
    if (
        not question
        or _HANDOFF_REPORT.search(query)
        or not file_passages.aligned_report(query, question)
    ):
        return ""
    # A type chosen at runtime is an operand. All other declaration nouns
    # still need an owner check, including a second noun in the same ask.
    if _DECLARATION_NOUN.search(_CHOOSE_TARGET.sub("", question)) or any(
        _SPELLED.search(w) for w in _IDENTIFIER.findall(question) if w not in ("A", "I")
    ):
        return ""
    return question


def _can_use_local(query: str, paths: tuple[str, ...], catalog: FileCatalog) -> bool:
    if file_passages.restricted_report(query):
        return False
    if query_request(query, catalog) is not None:
        return bool(_locations(query, paths[:1]) and query_request(query, catalog, cold=True))
    if file_composition.requested(catalog, query):
        return bool(
            file_composition.request(query, _digest)
            and file_composition.calls(catalog)
            and _available(catalog)
        )
    if file_dispatch.needs_order(query):
        return file_dispatch.request(catalog, query) is not None
    if (decode := file_decoder_pairs.paths(catalog, query)) is not None:
        return bool(decode)
    if values := file_call_values.request(query):
        return all(p.endswith(".py") for p in paths) and any(
            values.candidate(link) for link in catalog._links
        )
    if (checked := file_checked_arguments.paths(catalog, query)) is not None:
        return bool(checked)
    if (component := file_optional_components.paths(catalog, query)) is not None:
        return bool(component)
    if file_java_conditions.needs_condition(catalog, query):
        return bool(file_java_conditions.request(query, cold=True) and _locations(query, paths[:1]))
    if (order := file_sequence_order.paths(catalog, query, _terms)) is not None:
        return bool(order)
    if needs_recovery(query, catalog):
        return recovery_call(query, catalog, cold=True) is not None
    if file_field_writes.requested(catalog, query):
        return file_field_writes.can_locate(catalog, query)
    if writer := file_writer_flags.request(catalog, query):
        return file_writer_flags.can_read(catalog, query, writer[0])
    if len(paths) >= 2 and default_request(query, catalog) and _locations(query, paths[:2]):
        return True
    return (
        _can_use_single(query, paths, catalog)
        or delegated_error(catalog, query) is not None
        or bool(validation_paths(catalog, query))
        or (
            len(paths) >= 2
            and bool(hook_request(catalog, query))
            and all(p.endswith(".py") for p in paths)
        )
        or (
            all(p.endswith(".py") for p in paths)
            and (
                file_subjects.can_locate(catalog, query, _subject_terms)
                or file_aggregate_errors.can_locate(catalog, query)
                or file_class_operands.request(catalog, query) is not None
            )
        )
        or (
            (
                file_scoped_pairs.request(catalog, query, _terms) is not None
                or file_scoped_pairs.reported_classes(catalog, query, _terms) is not None
                or file_action_details.request(catalog, query, _terms) is not None
                or file_class_handlers.request(catalog, query) is not None
                or file_paired_inputs.request(catalog, query) is not None
                or reported_owner(catalog, query) is not None
            )
            and all(p.endswith(".py") for p in paths)
            and _available(catalog) is not None
        )
        or (
            (question := class_question(catalog, query)) is not None
            and all(p.endswith(".py") for p in paths)
            and (question.choice is not None or _available(catalog) is not None)
        )
        or can_pair_operations(catalog, query)
        or can_follow(catalog, query)
        or can_trace(catalog, query, paths)
        or can_retry(catalog, query, paths)
        or can_construct(catalog, query, paths)
        or can_stage(catalog, query, paths)
        or can_trace_error(catalog, query, _terms)
        or can_diagnose(catalog, query)
        or can_trace_operator(catalog, query)
        or can_check_integer(catalog, query)
        or file_rust_conditions.can_check(catalog, query)
        or _rust_report(catalog, query) is not None
        or can_omit(catalog, query)
        or (
            all(p.endswith(".py") for p in paths)
            and binding_request(catalog, query) is not None
            and bool(_locations(query, paths[:2]))
        )
        or (all(p.endswith(".py") for p in paths) and can_pair(catalog, query, _terms))
        or _can_rank_report(query, paths, catalog)
    )


def _claimed(query: str, catalog: FileCatalog) -> bool:
    return _limit_request(catalog, query) is not None or file_claims.claimed(catalog, query, _terms)


def _can_rank_report(query: str, paths: tuple[str, ...], catalog: FileCatalog) -> bool:
    """Word ranking reads the checkout only for a request that no strict check claims. The
    spelling check needs the same read and runs before a claim."""
    pair = file_passages.actions(query)
    covered = (
        pair is not None or bool(_aligned_question(query)) or bool(file_passages.questions(query))
    ) and file_passage_links.covers(paths)
    if pair and covered and file_spelling_pairs.reported(pair[0]):
        return True
    ranks = covered or (len(paths) >= 2 and bool(_report_question(query)))
    return ranks and not _claimed(query, catalog)


def can_use_sources(query: str, paths: tuple[str, ...], catalog: FileCatalog) -> bool:
    if (
        query_request(query, catalog) is not None
        or needs_recovery(query, catalog)
        or file_dispatch.needs_order(query)
        or file_field_writes.requested(catalog, query)
    ):
        return _can_use_local(query, paths, catalog)
    # A live pair can use source even when a single-file hint cannot.
    if (
        len(paths) >= 2
        and not file_composition.requested(catalog, query)
        and _stage_terms(query, allow_report=True)
        and _locations(query, paths[:2])
    ):
        return not file_passages.restricted_report(query)
    return _can_use_local(query, paths, catalog)


def source_paths(modules: tuple[Topic, ...]) -> tuple[str, ...]:
    """Check metadata before the caller supplies any file content."""
    total = 0
    for module in modules:
        size = module.size_bytes
        if (
            size is None
            or not 0 <= size <= _FILE_BYTES
            or not 1 <= module.loc <= size + 1
            or not repository_path(module.path.casefold())
            or not implementation_path(module.path.casefold())
            or not (_DEFINITION_SOURCE.search(module.path) or _LANE_SOURCE.search(module.path))
        ):
            return ()
        total += size
    return tuple(m.path for m in modules) if total <= _TOTAL_BYTES else ()


@dataclass(frozen=True, slots=True, repr=False)
class _Document:
    path: str
    length: int
    positions: Mapping[bytes, tuple[int, ...]]
    names: frozenset[bytes]
    layout: file_passages.Layout


def _cached_terms(text: str, memo: dict[str, _Spelling]) -> Iterator[bytes]:
    """Reuse the document's hashes for overlapping declaration spans."""
    for token in _IDENTIFIER.finditer(text):
        if entry := memo.get(token[0]):
            yield from entry[0]
        else:
            yield from _terms(token[0])


def _literal(word: str) -> bytes | None:
    return _digest("@" + word) if _SPELLED.search(word) else None


def _document(
    module: Topic,
    text: str,
    names: set[str],
    remaining: int,
    memo: dict[str, _Spelling],
    digest: Callable[[str], bytes],
) -> _Document | None:
    if type(text) is not str or len(text) > _FILE_BYTES or "\x00" in text:
        return None
    try:
        if len(text.encode()) != module.size_bytes or text.count("\n") + 1 != module.loc:
            return None
    except UnicodeEncodeError:
        return None
    positions: dict[bytes, list[int]] = defaultdict(list)
    length = 0
    code = bytearray()
    ends = []
    for i, (line, body_end) in enumerate(file_passages.sections(text, module.path), 1):
        for token in _IDENTIFIER.finditer(line):
            start = length
            word = token[0]
            entry = memo.get(word)
            # Stream long identifiers so they still stop at the term budget.
            if entry is None and _MEMO_WORDS and len(word) <= _MEMO_CHARACTERS:
                terms = tuple(map(digest, _roots(word)))
                entry = terms, _literal(word) if terms else None
                if len(terms) <= _MEMO_TERMS:
                    # Later files have their own repeated names.
                    if len(memo) >= _MEMO_WORDS:
                        memo.clear()
                    memo[word] = entry
            for term in entry[0] if entry is not None else _terms(word):
                if length >= remaining or length >= _FILE_TERMS:
                    return None
                positions[term].append(length)
                code.append(token.start() < body_end)
                length += 1
            # Keep exact spellings out of the word counts. They can veto a match.
            if start < length:
                literal = entry[1] if entry is not None else _literal(word)
                if literal is not None:
                    positions[literal].append(start)
        if i % file_passages.SECTION_LINES == 0:
            ends.append(length)
    if not ends or ends[-1] != length:
        ends.append(length)
    title = module.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return _Document(
        module.path,
        length,
        MappingProxyType({key: tuple(indices) for key, indices in positions.items()}),
        frozenset(term for name in names for term in _terms(name) if term in positions),
        file_passages.Layout(tuple(ends), bytes(code), frozenset(_terms(title))),
    )


def _guard_candidates(catalog: FileCatalog) -> dict[str, list[tuple[str, LocalFunction]]]:
    """Find unique local helpers whose only rival is an interface member."""
    if not catalog._locals or not catalog._contracts:
        return {}
    named: dict[str, list[LocalFunction]] = defaultdict(list)
    for item in catalog._locals:
        named[item.qualified.rsplit("::", 1)[-1]].append(item)
    pending: dict[str, list[tuple[str, LocalFunction]]] = defaultdict(list)
    for name, group in named.items():
        ordinary = catalog._owners.get(name, ())
        if len(group) != 1 or len(ordinary) != 1:
            continue
        local, member = group[0], ordinary[0]
        if (
            member.kind not in ("method", "function")
            or member not in catalog._contracts
            or member.path == local.path
            or local.qualified.partition("::")[0] != local.path.rsplit(".", 1)[0].replace("/", ".")
        ):
            continue
        pending[local.path].append((name, local))
    return pending


class _ErrorEvidence(NamedTuple):
    path: str
    terms: frozenset[bytes]
    prohibition: bytes
    receiver: bytes
    owner: bytes
    guard: bytes

    def supports(self, repeat: _Repeated, branches: BranchIndex) -> bool:
        # A named caller must be the enclosing contract or a callback invoked
        # after clearing this guard in the same enclosing function.
        return self.prohibition == repeat.prohibition and (
            not repeat.actor
            or repeat.actor == self.receiver
            or (self.path, self.owner, self.guard, repeat.actor) in branches.after_reset
        )


def _error_terms(
    item: LocalFunction, contract: str, name: str, guard: str, message: str
) -> _ErrorEvidence:
    # Advice in later sentences may mention a permitted alternative.
    first = re.split(r"\.(?:\s|$)", error_message(message), maxsplit=1)[0].strip()
    clause = re.fullmatch(
        r"(?i:(?:you )?(?:cannot|may not|must not|can not)) (.+?) "
        r"(?:while|when|in|during) (?:the |an? )?([a-z]+)(?: is (?:executing|running|active))?",
        first,
    )
    prohibition = b""
    if clause:
        if direct := re.fullmatch(_DIRECT_ACTION, clause[1]):
            prohibition = _prohibition(direct[1], direct[2], clause[2])
        elif call := re.fullmatch(r"call ([a-z]+)\.((?:read|get)[A-Z]\w*)\(\)", clause[1]):
            # A prohibited call names a read only for the named accessor
            # on this receiver. Other calls must not imply that operation.
            if call[2] == name:
                prohibition = _prohibition("read", call[1], clause[2])
    owner = item.qualified.split("::")[-2]
    receiver = contract.replace("::", ".").rpartition(".")[0].rpartition(".")[2]
    return _ErrorEvidence(
        item.path,
        frozenset(_terms(guard + " " + message)),
        prohibition,
        _digest(receiver.lower()) if receiver and owner.endswith(receiver) else b"",
        _digest(owner),
        _digest(guard),
    )


_FAILURE_SITE = re.compile(
    r"(?:^|[.] +)where +does +(\w+) +"
    r"(throw|raise|check|enforce|guard)\b([^?]*)\??$",
    re.I,
)
_FAILURE = re.compile(r"\b(?:throws?|thrown|threw|exceptions?|errors?)\b", re.I)
_REFERENCE = re.compile(
    r"(?:this|that) (?:check|condition|constraint|restriction|rule|guard|error|exception)\.?", re.I
)
_CONTRAST = re.compile(r"\b(?:even +though|though|whereas|but|yet)\b", re.I)


_LimitIndex = Mapping[tuple[str, str, tuple[bytes, ...]], frozenset[tuple[bytes, ...]]]


def _limit_terms(catalog: FileCatalog, sources: Mapping[str, str]) -> _LimitIndex:
    limits: dict[tuple[str, str, tuple[bytes, ...]], set[tuple[bytes, ...]]] = defaultdict(set)
    for name, path, bound, argument, symbol in limit_checks(catalog, sources):
        args = limits[name, path, tuple(_terms(bound, keep_common=True))]
        if tokens := tuple(_terms(argument.rsplit(".", 1)[-1], keep_common=True)):
            for value in (tokens, tokens[-1:]):
                args.add(value)
                if symbol:
                    args.add((*value, _digest("case " + symbol)))
    return MappingProxyType({k: frozenset(v) for k, v in limits.items()})


def _slice_terms(
    catalog: FileCatalog, sources: Mapping[str, str], unique: frozenset[bytes]
) -> Mapping[bytes, SliceSite | None]:
    slices: dict[bytes, SliceSite | None] = {}
    for value, part, site in slice_sites(catalog, sources, _digest):
        marker = _digest(value + "." + part)
        # Distinguish an ambiguous slice from an unrelated source question.
        slices[marker] = None if marker in slices or unique.isdisjoint(_terms(part)) else site
    return MappingProxyType(slices)


def _source_names(
    catalog: FileCatalog,
) -> tuple[dict[str, set[str]], dict[tuple[bytes, ...], set[str]]]:
    # Stem original spellings like source and prose. Topic names are already shortened.
    names: dict[str, set[str]] = defaultdict(set)
    declarations: dict[tuple[bytes, ...], set[str]] = defaultdict(set)
    for name, rows in catalog._owners.items():
        key = tuple(_terms(name))
        for row in rows:
            names[row.path].add(name)
            names[row.path].update(row.qualified.split("::")[1:-1])
            if 1 <= len(key) <= 4:
                declarations[key].add(row.path)
    return names, declarations


def _guard_evidence(
    catalog: FileCatalog, pending: list[tuple[str, LocalFunction]], source: str
) -> dict[str, _ErrorEvidence]:
    lines = source.split("\n")
    return {
        name: _error_terms(item, catalog._owners[name][0].qualified, name, *cause)
        for name, item in pending
        if (cause := leading_error(lines, item, name))
    }


def source_catalog(
    catalog: FileCatalog, sources: Mapping[str, str], expected_commit: str
) -> SourceCatalog | None:
    from loom.file_declaration_evidence import can_verify
    from loom.file_declaration_evidence import sites as declaration_sites

    if expected_commit != catalog.commit or not isinstance(sources, Mapping):
        return None
    paths = catalog.source_paths
    if not paths or len(sources) != len(paths) or set(sources) != set(paths):
        return None
    names, declarations = _source_names(catalog)
    total = 0
    documents = []
    frequency: Counter[bytes] = Counter()
    # Reuse hashes across files in this checkout. Never retain source words in the catalog.
    memo: dict[str, _Spelling] = {}
    digest = lru_cache(maxsize=_MEMO_WORDS * _MEMO_TERMS)(_digest)
    # Reuse the exact strings checked by _document. A reader may supply a lazy mapping.
    verified: dict[str, str] = {}
    pending = _guard_candidates(catalog)
    interfaces: dict[str, Interface] = {}
    errors: dict[str, _ErrorEvidence] = {}
    sites: dict[str, list[OrderSite]] = defaultdict(list)
    for site in catalog._orders:
        sites[site.path].append(site)
    orders: dict[OrderSite, frozenset[bytes]] = {}
    scripts: dict[str, str] = {}
    java: dict[str, str] = {}
    for module in catalog._modules:
        source = sources[module.path]
        doc = _document(module, source, names[module.path], _TOTAL_TERMS - total, memo, digest)
        if doc is None:
            return None
        interfaces.update(read_interfaces(catalog, module.path, source, names[module.path]))
        if module.path in sites:
            for site, operands in order_operands(source, sites[module.path]):
                orders[site] = frozenset(_order_keys(operands))
        verified[module.path] = source
        if module.path.endswith(".go"):
            scripts[module.path] = source
        if module.path.endswith(".java"):
            java[module.path] = source
        if module.path in pending:
            errors.update(_guard_evidence(catalog, pending[module.path], source))
        total += doc.length
        frequency.update(doc.positions.keys())
        if len(frequency) > _VOCABULARY:
            return None
        documents.append(doc)
    count = len(documents)
    weights = {w: log((count + 1) / (n + 0.5)) for w, n in frequency.items()}
    unique = frozenset(w for w, n in frequency.items() if n == 1)
    owners = MappingProxyType({k: frozenset(paths) for k, paths in declarations.items()})
    python_files = verified if all(p.endswith(".py") for p in verified) else {}
    validators, trees = validator_checks(catalog, python_files)
    local_calls, method_scope = file_local_calls.candidates(catalog, python_files, trees)
    hooks = hook_sites(catalog, python_files, trees)
    go = go_loader(catalog, scripts)
    library = file_rust_reports.library_root(catalog, verified)
    rust = rust_loader(catalog, verified, library)
    branch_index = branches(catalog, verified, lambda s: _cached_terms(s, memo), _digest)
    passage_docs, passage_links = file_passage_terms.build(
        catalog, verified, digest, trees=trees if can_verify(catalog) else None
    )
    return SourceCatalog(
        catalog=catalog,
        _documents=tuple(documents),
        _weights=MappingProxyType(weights),
        _unique=unique,
        _average=max(1, total / count),
        _owners=owners,
        _errors=MappingProxyType(errors),
        _interfaces=MappingProxyType(interfaces),
        _orders=MappingProxyType(orders),
        _copies=MappingProxyType(
            returned_copies(
                python_files, names, trees, share=bool(passage_docs) and can_verify(catalog)
            )
        ),
        _delegated=MappingProxyType(error_operations(catalog, scripts, _digest)),
        _queries=MappingProxyType(query_sites(catalog, scripts, go, _digest)),
        _intervals=MappingProxyType(interval_sites(catalog, python_files, trees)),
        _strings=MappingProxyType(string_sites(catalog, python_files, trees, _digest)),
        _limits=_limit_terms(catalog, verified),
        _escapes=MappingProxyType(escape_sites(catalog, verified)),
        _branches=branch_index,
        _handlers=file_class_handlers.sites(python_files, trees, branch_index.direct),
        _bounds=MappingProxyType(field_bounds(catalog, verified)),
        _sequences=MappingProxyType(sequence_sites(catalog, python_files, trees)),
        _dispatch=file_dispatch.sites(catalog, verified, trees),
        _decoders=file_decoder_pairs.sites(catalog, python_files, trees),
        _encoders=file_encoders.sites(catalog, python_files, trees),
        _cached_filters=file_cached_filters.sites(catalog, python_files, trees),
        _class_choices=file_class_choices.sites(catalog, python_files, trees),
        _converters=file_converters.entries(catalog, python_files, trees, _terms),
        _forwarded_defaults=file_forwarded_defaults.sites(
            catalog, python_files, trees, _subject_terms, method_scope
        ),
        _factory_defaults=file_factory_defaults.defaults(catalog, python_files, trees),
        _generators=file_generators.sites(catalog, python_files, trees, _terms, local_calls),
        _hooks=MappingProxyType(hooks),
        _class_operands=file_class_operands.sites(catalog, python_files, trees, hooks),
        _lookups=MappingProxyType(lookup_sites(catalog, python_files, trees)),
        _bindings=MappingProxyType(binding_sites(catalog, python_files, trees)),
        _checked_arguments=file_checked_arguments.sites(catalog, python_files, trees, local_calls),
        _optional_components=file_optional_components.sites(
            catalog, python_files, trees, local_calls
        ),
        _path_builders=MappingProxyType(file_path_builders.sites(catalog, python_files, trees)),
        _validators=MappingProxyType(validators),
        _script_errors=script_errors(catalog, verified, _terms),
        _sequence_orders=file_sequence_order.sites(catalog, python_files, trees, _terms),
        _subjects=file_subjects.sites(catalog, python_files, trees, _subject_terms),
        _aggregates=file_aggregate_errors.sites(catalog, python_files, trees),
        _raised_types=file_raised_types.sites(catalog, python_files, trees, passage_docs, digest),
        _handoffs=handoffs(
            catalog, python_files, trees, lambda s: _cached_terms(s, memo), local_calls
        ),
        _slices=_slice_terms(catalog, verified, unique),
        _traces=MappingProxyType(java_routes(catalog, java, _digest)),
        _fallbacks=java_fallbacks(catalog, java, _digest),
        _constructions=MappingProxyType(construction_sites(catalog, java, _digest)),
        _java_conditions=MappingProxyType(
            file_java_conditions.sites(catalog, java, _digest) if len(java) == len(paths) else {}
        ),
        _writer_flags=MappingProxyType(file_writer_flags.sites(catalog, java, _digest)),
        _walks=MappingProxyType(walks(catalog, scripts)),
        _recoveries=recovery_sites(catalog, scripts),
        _operations=operation_sites(catalog, go, _terms),
        _field_writes=MappingProxyType(file_field_writes.sites(catalog, scripts, _digest)),
        _options=MappingProxyType(option_routes(catalog, go, _digest)),
        _go_settings=file_go_settings.sites(catalog, scripts, passage_docs, digest),
        _headers=MappingProxyType(header_sites(catalog, scripts, go, _digest)),
        _stages=MappingProxyType(stage_links(catalog, rust, _digest)),
        _diagnostics=MappingProxyType(diagnostic_sites(catalog, rust, _digest)),
        _collection_errors=MappingProxyType(
            file_collection_errors.sites(catalog, scripts) if len(passage_docs) == count else {}
        ),
        _operators=MappingProxyType(operator_sites(catalog, rust, _digest)),
        _omitted=MappingProxyType(omission_sites(catalog, rust, verified, _digest)),
        _predicates=MappingProxyType(predicate_sites(catalog, verified, _digest)),
        _overflows=MappingProxyType(overflow_sites(rust, verified, _digest)),
        _conditions=MappingProxyType(
            file_rust_conditions.sites(catalog, library, verified, _digest)
        ),
        _report_sites=file_rust_reports.sites(catalog, library, lambda s: _cached_terms(s, memo)),
        _copy=copy_site(catalog, rust),
        _passage_docs=passage_docs,
        _passage_links=passage_links,
        _spellings=file_spelling_pairs.sites(
            catalog, python_files, trees, passage_docs, passage_links, digest
        ),
        _declaration_sites=MappingProxyType(
            declaration_sites(catalog, python_files, trees, passage_links)
        ),
    )


def _passage(
    positions: dict[bytes, tuple[int, ...]],
    weights: Mapping[bytes, float],
    adjacent: set[tuple[bytes, bytes]],
    exact: tuple[int, ...],
    span: int,
) -> tuple[float, int, float, bool]:
    """Count each distinct term once per window and each ordered pair once per file."""
    hits = sorted((index, w) for w, indices in positions.items() for index in indices)
    counts: Counter[bytes] = Counter()
    pairs = set()
    left = width = 0
    supported = not span
    current = best = 0.0
    for j, (index, term) in enumerate(hits):
        while index - hits[left][0] >= _WINDOW:
            old = hits[left][1]
            counts[old] -= 1
            if not counts[old]:
                del counts[old]
                current -= weights[old]
            left += 1
        if not counts[term]:
            current += weights[term]
        counts[term] += 1
        if current > best + 1e-9:
            best, width, supported = current, len(counts), not span
        # An explicit name must fit in full within a strongest window.
        if not supported and current >= best - 1e-9:
            stop = bisect_right(exact, index - span + 1)
            supported = stop > 0 and exact[stop - 1] > index - _WINDOW
        if j and hits[j - 1][0] == index - 1 and (pair := (hits[j - 1][1], term)) in adjacent:
            pairs.add(pair)
    phrase = sum(
        (weights[left_word] + weights[right_word]) / 2 for left_word, right_word in sorted(pairs)
    )
    return round(best, 8), width, phrase, supported


@dataclass(frozen=True, slots=True)
class _Match:
    doc: _Document
    document: float
    passage: float
    score: float
    lead: float
    supported: bool


class _ResultPreview(NamedTuple):
    request: file_result_uses.Request
    endpoints: tuple[tuple[str, str, int, int], ...]


class _Pair(NamedTuple):
    paths: tuple[str, ...]
    stages: tuple[set[bytes], set[bytes]]
    anchors: set[str]
    actions: tuple[str, str] | None = None


_FILENAME = re.compile(
    r"(?<!\S)file ?name (?:ending (?:in|with)|like|such as) "
    r"(?P<value>[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z][a-z0-9]*)(?= |,|[.?]?$)"
)


def _filename_context(
    catalog: FileCatalog, query: str, paths: tuple[str, ...]
) -> tuple[str, tuple[set[bytes], set[bytes]]] | None:
    """Set aside a data example only when a call independently identifies the pair."""
    sample = _FILENAME.search(query)
    if not sample or "-" not in sample["value"] or _FILENAME.search(query, sample.end()):
        return None
    # The input describes the caller. A filename mentioned only in the
    # target operation cannot corroborate the first declaration.
    if not (stages := _stages(query)) or sample[0] not in stages[0]:
        return None
    value = sample["value"]
    names = _ordered_anchors(value)
    if (
        not names
        or catalog._locals is None
        or any(m.path.endswith(value) for m in catalog._modules)
    ):
        return None
    # Include the whole name. A file stem can itself contain a hyphen.
    suffixes = tuple("." + name for name in (value, *names))
    declarations = (d.qualified for group in catalog._owners.values() for d in group)
    scoped = (d.qualified for d in catalog._locals)
    if any(
        ("." + name.replace("::", ".")).endswith(suffixes) for name in chain(declarations, scoped)
    ):
        return None
    # Keep the subject of "trace ... from" even when it is just the
    # example. The pronoun carries no terms. Other mentions stay intact.
    prose = query[: sample.start()] + "it" + query[sample.end() :]
    if not (parts := _stage_terms(prose)):
        return None
    left, right = parts
    callers, targets = left - right, right - left
    # A single matching word needs a caller that explicitly handles the named input.
    subject = set(_terms("filename")) - right
    pairs = {
        frozenset((link.caller.path, link.target.path))
        for link in catalog._links
        if link.kind == "calls"
        and not callers.isdisjoint(caller := set(_terms(link.caller.name)))
        and len((callers | subject) & caller) >= 2
        and not targets.isdisjoint(_terms(link.target.name))
    }
    return (prose, parts) if pairs == {frozenset(paths)} else None


_ACTOR = re.compile(
    rf"where ({_AUXILIARY}) "
    r"(?:(?P<article>the|an?|our|my|their|this|that|your) )?(?P<actor>[a-z]+) (?P<action>.+)",
    re.I,
)
_GENERIC_SUBJECTS = frozenset("it service app server client system program".split())


def _plain_actions(query: str) -> tuple[str, str] | None:
    """Strip generic subjects before comparing exact names and ranking files."""
    if not (pair := paired_locations(query)) or not simple_report(pair.report):
        return None
    actions: list[str] = []
    for clause in (pair.first, pair.second):
        match = _ACTOR.fullmatch(clause)
        if (
            not match
            or match[1].lower() != "does"
            or match["actor"] not in _GENERIC_SUBJECTS
            or not re.fullmatch("[a-z ]+", match["action"])
        ):
            return None
        action = re.sub(r"\b(?:an?|the) ", "", match["action"])
        if len(set(_subject_terms(action))) < 2:
            return None
        actions.append(action)
    return actions[0], actions[1]


class _ActionEvidence(NamedTuple):
    words: tuple[bytes, ...] = ()
    object_name: bytes | None = None


def _action_words(clause: str, catalog: FileCatalog) -> _ActionEvidence:
    # The ordinary pair check also handles short or hyphenated actions.
    # Keep a bound name, including a subject like "the Client".
    if not (match := _ACTOR.fullmatch(" ".join(clause.split()))):
        return _ActionEvidence()
    if match["actor"][0].isupper() and match["actor"] in catalog._owners:
        return _ActionEvidence()
    # A specific subject such as "finalization" can be evidence itself.
    # Only demand a literal verb from a generic actor.
    if not match["article"] and match["actor"].lower() not in _GENERIC_SUBJECTS:
        return _ActionEvidence()
    action = match["action"]
    # "The checkout service" can take a generic head noun, too.
    word, _, rest = action.partition(" ")
    if match["article"] and word.lower() in _GENERIC_SUBJECTS and rest:
        action = rest
    words = tuple(_subject_terms(re.sub(r"\b(?:an?|the) ", "", action)))
    # A trailing clause can name a condition instead of the object.
    complex_action = re.search(
        r"\b(?:across|after|and|as|at|before|between|by|during|for|from|if|in|into|of|"
        r"on|over|through|to|under|until|when|where|which|while|with)\b",
        action,
        re.I,
    )
    return _ActionEvidence(words, words[-1] if words and not complex_action else None)


_PLACEHOLDER = re.compile(
    rb"(?:not[ _-]*(?:yet[ _-]*)?implemented|unimplemented|\btodo\b|\bfixme\b)", re.I
)


def _substantive(node: Node, *, guarded: bool = False) -> bool:
    """Look for executable statements, including inside a conditional block."""
    if node.type in ("block", "statement_block", "statement_list", "else_clause"):
        return any(_substantive(child, guarded=guarded) for child in node.named_children)
    if node.type == "if_statement":
        return any(
            _substantive(child, guarded=True)
            for branch in ("consequence", "alternative")
            if (child := node.child_by_field_name(branch))
        )
    if node.type in ("throw_statement", "raise_statement"):
        return guarded
    value = next((n for n in node.named_children if not n.is_extra), None)
    if not value or node.type not in ("return_statement", "expression_statement"):
        return False
    # Go wraps even a single return value in an expression list.
    if value.type == "expression_list":
        value = value.named_child(0) if value.named_child_count == 1 else None
    if not value:
        return False
    # Local assignments and returning an argument unchanged are common
    # ways to silence unused-parameter warnings in an unfinished function.
    if node.type == "return_statement" and value.type in (
        "attribute",
        "member_expression",
        "subscript",
    ):
        return True
    if value.type in ("await", "await_expression"):
        value = next((n for n in value.named_children if not n.is_extra), None)
    if not value or value.type not in ("call", "call_expression"):
        return False
    callee = value.child_by_field_name("function")
    return bool(callee and callee.text != b"panic")


def _implemented(parser: Parser, row: Mapping[str, Any], name: str) -> bool:
    # A preview can include a signature while omitting or clipping its body.
    lines = row["body"].removesuffix("\n").split("\n")
    if len(lines) != row["end_line"] - row["start_line"] + 1:
        return False
    source = "\n".join(line.partition("\t")[2] for line in lines)
    try:
        root = parser.parse(source.encode()).root_node
    except UnicodeEncodeError:
        return False
    if root.has_error:
        return False
    declarations = [n for n in root.named_children if not n.is_extra]
    if len(declarations) != 1:
        return False
    declaration = declarations[0]
    if declaration.start_point.row != 0 or declaration.end_point.row + 1 != len(lines):
        return False
    functions = list(_methods(declaration))
    if (
        len(functions) != 1
        or not (label := functions[0].child_by_field_name("name"))
        or label.text != name.encode()
        or functions[0].end_point.row != declaration.end_point.row
    ):
        return False
    body = functions[0].child_by_field_name("body")
    # A statement before a stub, for example logging before an explicit
    # "not implemented" error, cannot turn it into an implementation.
    return bool(body and not _PLACEHOLDER.search(body.text or b"") and _substantive(body))


def _reported_pair(
    catalog: FileCatalog, actions: tuple[str, str], rows: list[Any]
) -> tuple[str, str] | None:
    """A report can displace an implementation from the first two hits."""
    left, right = (tuple(_subject_terms(action)) for action in actions)
    if left == right or not (parser := _available(catalog)):
        return None
    by_action: dict[tuple[bytes, ...], str] = {}
    for row in rows:
        if not (names := _function_names(row)) or names[0]:
            continue
        name = names[1]
        if not re.fullmatch("[a-zA-Z_]+", name):
            continue  # Word splitting would silently erase numeric qualifiers.
        words = tuple(_subject_terms(name))
        if words not in (left, right):
            continue
        matches = catalog._owners.get(name, ())
        if (
            words in by_action
            or row.get("kind") != "function"
            or row.get("via") != "both"
            or len(matches) != 1
            or matches[0].path != row["path"]
            or matches[0].qualified != row["symbol"]
            or matches[0].kind != "function"
            or matches[0].start != row["start_line"]
            or matches[0].end != row["end_line"]
            or not _implemented(parser, row, name)
        ):
            return None
        by_action[words] = row["path"]
    if len(by_action) != 2:
        return None
    return by_action[left], by_action[right]


def _pair_request(
    catalog: FileCatalog, query: str, files: Mapping[str, str], preview: Mapping[str, Any]
) -> _Pair | None:
    """Reject a pair using only the declarations and the existing live reply."""
    if not (stages := _stage_terms(query, allow_report=True)):
        return None
    paths = _locations(query, tuple(files)[:2])
    if not paths:
        return None
    if any(row.get("via") != "both" for row in preview["results"] if row["path"] in paths):
        return None
    if files.keys() - {module.path for module in catalog._modules}:
        return None
    if context := _filename_context(catalog, query, paths):
        query, stages = context
    anchors = set(_ordered_anchors(query))
    # "Trace how" is a command even in a project with a function named Trace.
    # Keep any later occurrence and every explicit identifier in the request.
    anchor_text = query
    first, _, rest = query.partition(" ")
    if (first in {"For", "In", "With"} and rest.startswith(("a ", "an ", "the "))) or (
        first.istitle()
        and _COMMAND.match(query)
        and rest.startswith(("how ", "why ", "what ", "which ", "where "))
    ):
        anchor_text = rest
    anchors.update(
        name for name in re.findall(r"\b[A-Z]\w*\b", anchor_text) if name in catalog._owners
    )
    for name in anchors:
        # A declaration outside the pair can own a named operation.
        owners = catalog._matches(name)
        if ("." in name and not owners) or any(d.path not in paths for d in owners):
            return None
    if not anchors and (actions := _plain_actions(query)):
        rows = [r for r in preview["results"] if r["path"] in files]
        if ordered := _reported_pair(catalog, actions, rows):
            live = tuple(p for p in files if p in ordered)
            return _Pair(
                live, stages, anchors, actions if ordered == live else (actions[1], actions[0])
            )
        # Without a verified pair keep the original overlap veto. The report
        # could have supplied every term in the second request.
        if not (ordinary := _stage_terms(query)):
            return None
        stages = ordinary
    return _Pair(paths, stages, anchors)


class _Reported(NamedTuple):
    owners: Observations
    prior: _Pair | Behavior | None


def _preview_request(
    catalog: FileCatalog, query: str, org: str, namespace: str, preview: Mapping[str, Any]
) -> _Pair | Behavior | Members | _Reported | _ResultPreview | file_report_lead.Lead | None:
    if (
        len(query) > 256
        or org != catalog.org
        or namespace != catalog.namespace
        or file_passages.restricted_report(query)
        or comparing_runs(query)
        or needs_recovery(query, catalog)
        or file_composition.requested(catalog, query)
        or file_field_writes.requested(catalog, query)
    ):
        return None
    files = _checked_files(namespace, preview)
    if (
        not files
        or preview["as_of"]["commit"] != catalog.commit
        or file_dispatch.needs_order(query)
    ):
        return None
    if file_result_uses.asks_about_result(query, _terms):
        request = file_result_uses.request(query, _terms)
        rows = preview["results"][:2]
        if (
            not isinstance(request, file_result_uses.Request)
            or len(rows) != 2
            or not can_pair(catalog, query, _terms)
        ):
            return None
        if any(
            row.get("via") != "both"
            or row.get("kind") not in ("method", "function")
            or row["path"] not in files
            for row in rows
        ):
            return None
        return _ResultPreview(
            request,
            tuple(
                (row["path"], files[row["path"]], row["start_line"], row["end_line"])
                for row in rows
            ),
        )
    prior: _Pair | Behavior | None = None
    if roles := method_roles(query, preview):
        members = requested_members(catalog, query, roles, files, preview, _subject_terms)
        if members and (members.paths() or _available(catalog) is not None):
            return members
    elif len(files) >= 2:
        prior = _pair_request(catalog, query, files, preview) or behavior_request(
            catalog, query, files, preview, _terms
        )
    observed = observed_methods(catalog, query, files, preview, _terms)
    if observed and _available(catalog) is not None:
        return _Reported(observed, prior)
    if not roles and not prior and len(files) >= 2 and (parts := file_passages.questions(query)):
        if not _claimed(query, catalog):
            return file_report_lead.candidate(catalog, parts, preview, _digest)
    return prior


def check_classes(
    sources: SourceCatalog | DeferredSources,
    query: str,
    org: str,
    namespace: str,
    preview: Mapping[str, Any],
    paths: tuple[str, ...],
) -> bool:
    """Check whether a successful live suggestion needs class evidence."""
    catalog = sources._catalog if isinstance(sources, DeferredSources) else sources.catalog
    if (
        org != catalog.org
        or namespace != catalog.namespace
        or preview["as_of"]["commit"] != catalog.commit
    ):
        return False
    return (
        file_result_uses.asks_about_result(query, _terms)
        or catalog._missing_class(query, paths)
        or (method_roles(source_command(query, catalog._owners), preview) is not None)
    )


class _SourceRead(NamedTuple):
    # Async futures cannot carry StopIteration. Deliver errors to callers directly
    # so a cancelled waiter also leaves no unobserved exception on its loop.
    local: SourceCatalog | None = None
    error: BaseException | None = None

    def unwrap(self) -> SourceCatalog | None:
        if self.error is not None:
            raise self.error
        return self.local


class DeferredSources:
    """Build one complete source catalog when the first eligible lookup needs it."""

    def __init__(
        self,
        catalog: FileCatalog,
        paths: tuple[str, ...],
        read: Callable[[str, tuple[str, ...]], Mapping[str, str]],
    ) -> None:
        self._catalog = catalog
        self._paths = paths
        self._read = read
        self._lock = Lock()
        self._local: SourceCatalog | None = None
        self._pending: Future[_SourceRead] | None = None

    def _load(self, loop: asyncio.AbstractEventLoop | None = None) -> Future[_SourceRead]:
        # Synchronous callers and different event loops can share one read.
        with self._lock:
            if self._pending is not None:
                return self._pending
            pending: Future[_SourceRead] = Future()
            if self._local is not None:
                pending.set_result(_SourceRead(self._local))
                return pending
            self._pending = pending
        if loop is None:
            self._build(pending)
        else:
            try:
                loop.run_in_executor(None, copy_context().run, self._build, pending)
            except BaseException as error:  # noqa: BLE001 — release waiters if submission fails
                self._finish(pending, _SourceRead(error=error))
        return pending

    def _build(self, pending: Future[_SourceRead]) -> None:
        commit = self._catalog.commit
        try:
            texts = self._read(commit, self._paths)
            local = self._catalog.with_sources(texts, expected_commit=commit)
        except BaseException as error:  # noqa: BLE001 — deliver the reader failure to every waiter
            self._finish(pending, _SourceRead(error=error))
        else:
            self._finish(pending, _SourceRead(local))

    def _finish(self, pending: Future[_SourceRead], result: _SourceRead) -> None:
        with self._lock:
            self._local = result.local
            self._pending = None
        pending.set_result(result)

    def shortlist(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Read locally for a single file or a supported handoff."""
        if self._local is not None:
            return self._local.shortlist(query, expected_commit=expected_commit)
        if type(query) is not str or expected_commit != self._catalog.commit:
            return ()
        query = query.strip()
        if not query or len(query) > 256:
            return ()
        paths = self._catalog._before_source(query)
        if paths or not _can_use_local(
            source_command(query, self._catalog._owners), self._paths, self._catalog
        ):
            return paths
        local = self._load().result().unwrap()
        return local.shortlist(query, expected_commit=expected_commit) if local else ()

    async def _check_preview(
        self, query: str, org: str, namespace: str, preview: Mapping[str, Any]
    ) -> tuple[str, ...]:
        query = source_command(query, self._catalog._owners)
        request = _preview_request(self._catalog, query, org, namespace, preview)
        if not request:
            return ()
        if isinstance(request, Members) and (paths := request.paths()):
            return paths
        local = self._local
        if local is None:
            pending = asyncio.wrap_future(self._load(asyncio.get_running_loop()))
            result = await asyncio.shield(pending)
            local = result.unwrap()
        return local._confirm_request(query, request) if local else ()


@dataclass(frozen=True, slots=True)
class SourceCatalog:
    """Caller-owned word positions for one FileCatalog. Discard both together."""

    catalog: FileCatalog
    _documents: tuple[_Document, ...] = field(repr=False)
    _weights: Mapping[bytes, float] = field(repr=False)
    _unique: frozenset[bytes] = field(repr=False)
    _average: float = field(repr=False)
    _owners: Mapping[tuple[bytes, ...], frozenset[str]] = field(repr=False)

    _errors: Mapping[str, _ErrorEvidence] = field(repr=False)
    _interfaces: Mapping[str, Interface] = field(repr=False)
    _orders: Mapping[OrderSite, frozenset[bytes]] = field(repr=False)
    _sequences: Mapping[str, str] = field(repr=False)
    _dispatch: tuple[file_dispatch.Site, ...] = field(repr=False)
    _decoders: tuple[file_decoder_pairs.Site, ...] = field(repr=False)
    _encoders: tuple[file_encoders.Site, ...] = field(repr=False)
    _cached_filters: tuple[file_cached_filters.Site, ...] = field(repr=False)
    _converters: tuple[file_converters.Entry, ...] = field(repr=False)
    _forwarded_defaults: tuple[file_forwarded_defaults.Site, ...] | None = field(repr=False)
    _factory_defaults: frozenset[file_factory_defaults.Default] = field(repr=False)
    _generators: tuple[file_generators.Site, ...] = field(repr=False)
    _hooks: Mapping[str, tuple[str, str]] = field(repr=False)
    _class_operands: frozenset[tuple[str, bytes]] = field(repr=False)
    _lookups: Mapping[Lookup, str] = field(repr=False)
    _bindings: Mapping[Link, frozenset[bytes]] = field(repr=False)
    _checked_arguments: tuple[file_checked_arguments.Site, ...] = field(repr=False)
    _optional_components: frozenset[tuple[Link, str]] = field(repr=False)
    _path_builders: Mapping[Link, bytes] = field(repr=False)
    _validators: Mapping[Link, Validation] = field(repr=False)
    _branches: BranchIndex = field(repr=False)
    _handlers: frozenset[tuple[str, bytes]] = field(repr=False)
    _class_choices: frozenset[tuple[_Declaration, file_class_choices.Choice]] = field(repr=False)
    _bounds: Mapping[bytes, str] = field(repr=False)
    _queries: Mapping[bytes, str] = field(repr=False)
    _escapes: Mapping[bytes, EscapeSite | None] = field(repr=False)

    _copies: Mapping[bytes, str] = field(repr=False)
    _slices: Mapping[bytes, SliceSite | None] = field(repr=False)
    _stages: Mapping[tuple[str, str], Stage | None] = field(repr=False)
    _diagnostics: Mapping[bytes, tuple[str, str] | None] = field(repr=False)
    _collection_errors: Mapping[str, tuple[str, str] | None] = field(repr=False)
    _go_settings: tuple[file_go_settings.Setting, ...] = field(repr=False)
    _operators: Mapping[bytes, OperatorSite | None] = field(repr=False)
    _delegated: Mapping[Link, Evidence] = field(repr=False)
    _walks: Mapping[bytes, str] = field(repr=False)
    _recoveries: frozenset[Recovery] = field(repr=False)
    _operations: tuple[Operation, ...] = field(repr=False)
    _field_writes: Mapping[bytes, file_field_writes.Site | None] = field(repr=False)
    _options: Mapping[bytes, OptionProof] = field(repr=False)
    _headers: Mapping[bytes, HeaderSite] = field(repr=False)
    _traces: Mapping[tuple[str, str, str], Route] = field(repr=False)
    _fallbacks: tuple[Fallback, ...] = field(repr=False)
    _constructions: Mapping[bytes, Construction | None] = field(repr=False)
    _java_conditions: Mapping[bytes, file_java_conditions.Site | None] = field(repr=False)
    _writer_flags: Mapping[bytes, tuple[str, ...]] = field(repr=False)
    _intervals: Mapping[bytes, str] = field(repr=False)
    _strings: Mapping[bytes, str] = field(repr=False)
    _limits: _LimitIndex = field(repr=False)
    _omitted: Mapping[bytes, str] = field(repr=False)
    _script_errors: tuple[ScriptError, ...] = field(repr=False)
    _sequence_orders: tuple[file_sequence_order.Site, ...] = field(repr=False)
    _subjects: tuple[file_subjects.Site, ...] = field(repr=False)
    _aggregates: tuple[file_aggregate_errors.Site, ...] = field(repr=False)
    _raised_types: tuple[file_raised_types.Site, ...] = field(repr=False)
    _handoffs: Calls = field(repr=False)
    _predicates: Mapping[bytes, str] = field(repr=False)
    _overflows: Mapping[bytes, str] = field(repr=False)
    _conditions: Mapping[bytes, str | None] = field(repr=False)
    _copy: CopySite | None = field(repr=False)
    _report_sites: tuple[file_rust_reports.Site, ...] = field(repr=False)
    _passage_docs: tuple[file_passage_terms.Document, ...] = field(repr=False)
    _passage_links: file_passage_links.Links = field(repr=False)
    _spellings: tuple[file_spelling_pairs.Site, ...] = field(repr=False)
    _declaration_sites: Mapping[str, Site] = field(repr=False)

    def declaration_evidence(
        self, question: str, *, expected_commit: str
    ) -> tuple[DeclarationEvidence, ...]:
        """Inspect a named Python declaration in this reader's authorized snapshot.

        Calls show the indexed caller and target spans. A key match shows the
        declaration and a section with the same spelling. Neither establishes
        runtime behavior. This local view leaves the shortlist unchanged.
        """
        if type(expected_commit) is not str or self.catalog.commit != expected_commit:
            return ()
        from loom.file_declaration_evidence import associations

        return associations(self, question)

    def _checked_limit(self, query: str, request: _Limit) -> tuple[str, ...]:
        name, path, bound, argument, context = request
        args = self._limits.get((name, path, bound))
        if args is None or (argument and argument not in args):
            return ()
        doc = self._clear_leader(query, path)
        if not doc or not context.issubset(doc.positions):
            return ()
        return _locations(query, (path,))

    def _clear_leader(self, query: str, path: str) -> _Document | None:
        """Require the same margin for passage, document and combined scores."""
        best, *others = self._ranked(query)
        if (
            best.doc.path != path
            or best.lead != _LEAD
            or any(
                best.passage <= _LEAD * m.passage
                or best.document <= _LEAD * m.document
                or best.score <= _LEAD * m.score
                for m in others
            )
        ):
            return None
        return best.doc

    def _match(
        self,
        doc: _Document,
        terms: list[bytes],
        adjacent: set[tuple[bytes, bytes]],
        literal: bytes,
        span: int,
    ) -> _Match:
        positions = {term: doc.positions[term] for term in terms if term in doc.positions}
        # BM25 discounts repeated words and normalizes for file length.
        k = 1.2 * (0.35 + 0.65 * doc.length / self._average)
        document = sum(self._weights[w] * 2.2 * len(v) / (len(v) + k) for w, v in positions.items())
        passage, width, phrase, supported = _passage(
            positions, self._weights, adjacent, doc.positions.get(literal, ()), span
        )
        names = sum(self._weights[w] for w in positions if w in doc.names)
        lead = 0.0
        if len(positions) * 2 >= len(terms):
            if len(positions) >= 5 and width >= 3:
                lead = _LEAD
            elif (
                len(positions) >= 3
                and width >= 2
                and phrase
                and not self._unique.isdisjoint(positions)
            ):
                lead = 2
        return _Match(doc, document, passage, document + passage + names + phrase, lead, supported)

    def _supports_part(self, part: tuple[bytes, ...], winner: _Document) -> bool:
        """One well-supported clause must not hide an unrelated or ambiguous request."""
        terms = set(part)
        covered = len(terms & winner.positions.keys())
        if covered < min(2, len(terms)) or covered * 2 < len(terms):
            return False
        adjacent = {(a, b) for a, b in pairwise(part) if a != b}

        def score(doc: _Document) -> float:
            positions = {w: doc.positions[w] for w in terms if w in doc.positions}
            window, _, phrase, _ = _passage(positions, self._weights, adjacent, (), 0)
            return round(window + phrase, 8)

        support = score(winner)
        return all(support > score(doc) for doc in self._documents if doc is not winner)

    def _error_location(self, request: _SourceQuery, best: _Match, rivals: list[_Match]) -> bool:
        """Require a specific failure and a decisive passage containing the name."""
        anchor = request.anchor
        evidence = self._errors.get(anchor)
        if not evidence or evidence.path != best.doc.path or best.lead != _LEAD:
            return False
        question = request.prose
        if repeat := request.repeated:
            return (
                repeat.name == anchor
                and not _DEFINITION.search(question)
                and evidence.supports(repeat, self._branches)
                and repeat.success <= best.doc.positions.keys()
                and repeat.success.isdisjoint(evidence.terms)
                and len((set(repeat.action) | repeat.failure) - set(_terms(anchor))) >= 2
                and all(best.passage > _LEAD * r.passage for r in rivals)
            )
        match = _FAILURE_SITE.search(question)
        if (
            not match
            or match[1] != anchor
            or _DEFINITION.search(question)
            # The term index drops numbers and relative event order.
            or re.search(r"\d|\b(?:before|after|prior|subsequent|earlier|later)\b", question, re.I)
            or any(best.passage <= _LEAD * other.passage for other in rivals)
        ):
            return False
        # The actor and the fact that an error exists do not identify its cause.
        context = evidence.terms
        name = set(_terms(anchor))
        if not match.start():
            terms = set(_terms(_FAILURE.sub("", match[3])))
            return (
                match[2].lower() in ("throw", "raise")
                and bool(_FAILURE.search(question))
                and len(terms - name) >= 2
                and terms <= context
            )
        report = question[: match.start()]
        if (
            "." in report
            or not _REFERENCE.fullmatch(match[3].strip())
            # “Draining the buffer throws” and “the buffer throws while draining”
            # have the same terms but can describe different operations.
            or re.match(r"\w+ing\b", report, re.I)
        ):
            return False
        cause, *contrast = _CONTRAST.split(report)
        if len(contrast) > 1 or not _FAILURE.search(cause):
            return False
        if contrast:
            # A contrasting success may describe another operation, but the
            # selected file must also explain the named context of that success.
            other = set(_terms(contrast[0]))
            if len(other & best.doc.positions.keys()) < 2 or any(
                w in self._weights and w not in best.doc.positions for w in other
            ):
                return False
        detail = _FAILURE.sub("", cause).strip()
        terms = set(_terms(detail))
        if terms <= context:
            return len(terms - name) >= 2
        # Allow a trailing adverb only after three supported terms.
        if not (adverb := re.search(r"\b[a-z]{3,}ly$", detail, re.I)):
            return False
        core = set(_terms(detail[: adverb.start()]))
        return len(core - name) >= 3 and core <= context

    def _supports_names(
        self,
        query: str,
        terms: list[bytes],
        anchor: str,
        winner: _Document,
        *,
        guarded: bool = False,
    ) -> bool:
        names = set()
        if anchor:
            # A reference can repeat every word in a missing declaration.
            context = winner.positions.keys() & set(terms)
            if len(context.difference(_terms(anchor))) < 2:
                return False
            names.add(anchor)
        for word in re.finditer(r"\b[A-Z][A-Za-z0-9]*\b", query):
            name = word[0]
            if name in self.catalog._owners:
                names.add(name)
            if not word.start() and name.istitle():
                continue
            if any(term not in winner.positions for term in _terms(name)):
                return False
            if name.lower() not in _COMMON and len(name) > 1:
                names.add(name)
        definition = _DEFINITION.findall(query)
        if definition:
            # A declaration mentioned as context cannot stand in for the requested name.
            target = _DEFINITION_TARGET.match(query)
            if len(definition) != 1 or target is None:
                return False
            name = target[1] or target[2]
            if definition[0].lower().startswith("implement") and self.catalog._contract_at(
                winner.path, name
            ):
                return False
            names.add(name)
        for name in names:
            if guarded and name == anchor:
                continue
            rows = self.catalog._matches(name)
            if (definition and not rows) or any(d.path != winner.path for d in rows):
                return False
        return True

    def _owner(
        self, best: _Match, rivals: list[_Match], parts: list[tuple[bytes, ...]], terms: list[bytes]
    ) -> bool:
        """Separate an implementation from callers with similar source passages."""
        if best.lead != _LEAD or any(best.passage * _LEAD <= r.passage for r in rivals):
            return False
        matches: dict[str, set[tuple[bytes, ...]]] = defaultdict(set)
        unique = False
        for part in parts:
            for i in range(len(part)):
                for n in range(1, min(4, len(part) - i) + 1):
                    key = part[i : i + n]
                    owners = self._owners.get(key, frozenset())
                    if len(owners) == 1 and best.doc.path in owners:
                        unique = True
                    for path in owners:
                        matches[path].add(key)
        if (
            not unique
            or len(matches[best.doc.path]) < 2
            or len(best.doc.names.intersection(terms)) < 3
        ):
            return False

        def score(doc: _Document) -> float:
            whole = {w for key in matches[doc.path] for w in key}
            return sum(
                self._weights[w] * ((w in doc.names) + (w in whole))
                for w in terms
                if w in doc.positions
            )

        support = score(best.doc)
        return all(support > _LEAD * score(r.doc) for r in rivals)

    def _corroborated(
        self, pair: tuple[_Document, _Document], stages: tuple[set[bytes], set[bytes]], query: str
    ) -> bool:
        """Both operations need support. An unrelated edge cannot establish a handoff."""
        left, right = stages

        # Keep a subject or identifier in the ranking. The first request
        # must still contribute evidence of its own, outside the report.
        operation = left
        required = left - right
        first = second = _ActionEvidence()
        if (
            (actions := _stages(query, include_context=False))
            and re.match(r"where\s+", actions[0], re.I)
            and not query.startswith(actions[0])
        ):
            # A leading command can name the requested operation.
            # Only a report is set aside for both evidence checks.
            requested = set(_terms(actions[0]))
            required &= requested
            lead = query.partition(actions[0])[0]
            if not any(_COMMAND.match(part.strip()) for part in re.split(r"[,.] +", lead)):
                operation = left & requested
            first = _action_words(
                re.sub(r",?\s+and\s+$", "", actions[0], flags=re.I), catalog=self.catalog
            )
            second = _action_words("where " + actions[1].rstrip("?."), catalog=self.catalog)

        def supports(
            doc: _Document, part: set[bytes], distinct: set[bytes], evidence: _ActionEvidence
        ) -> bool:
            words = evidence.words
            hits = part & doc.positions.keys()
            # A generic subject such as "service" adds no evidence. Two
            # objects alone cannot confirm a different verb either.
            if words:
                # Common verbs such as "get" are absent from the word
                # index. Require the whole action on a local declaration.
                if words[0] not in doc.positions and not any(
                    (key := _literal(name)) is not None
                    and key in doc.positions
                    and re.fullmatch("[a-zA-Z_]+", name)
                    and tuple(_subject_terms(name)) == words
                    and any(d.path == doc.path and d.kind in ("function", "method") for d in owners)
                    for name, owners in self.catalog._owners.items()
                ):
                    return False
                hits.intersection_update(words)
                if evidence.object_name in part and evidence.object_name not in hits:
                    return False
            return len(hits) >= 2 and not hits.isdisjoint(distinct)

        orders = (pair, pair[::-1])
        if not any(
            supports(a, operation, required, first) and supports(b, right, right - left, second)
            for a, b in orders
        ):
            return False
        terms = left | right
        if any(doc.names.isdisjoint(terms) for doc in pair):
            return False
        # Without a relevant link, require each file to add a word that
        # cannot be explained by the other file.
        if all((a.positions.keys() & terms) - b.positions.keys() for a, b in orders):
            return True
        paths = {doc.path for doc in pair}
        for link in self.catalog._links:
            if {link.caller.path, link.target.path} != paths:
                continue
            # Include the declaring type but not the file path. A shared
            # word in the module name cannot establish a call.
            caller, target = (
                set(_terms(d.qualified.split("::", 1)[-1])) for d in (link.caller, link.target)
            )
            for x, y in ((caller, target), (target, caller)):
                a, b = x & left, y & right
                if a and b and len(a | b) >= 2:
                    return True
        return False

    def _check_preview(
        self, query: str, org: str, namespace: str, preview: Mapping[str, Any]
    ) -> tuple[str, ...]:
        """Only suggest files from this live preview."""
        query = source_command(query, self.catalog._owners)
        request = _preview_request(self.catalog, query, org, namespace, preview)
        return self._confirm_request(query, request) if request else ()

    def _ranked(self, *clauses: str) -> list[_Match]:
        # The last word of one operation and the first word of the next
        # cannot support a phrase, regardless of the live result order.
        parts = [tuple(_terms(text)) for text in clauses]
        terms = sorted(set(chain.from_iterable(parts)))
        adjacent = {(a, b) for part in parts for a, b in pairwise(part) if a != b}
        return sorted(
            (self._match(doc, terms, adjacent, b"", 0) for doc in self._documents),
            key=lambda m: -m.score,
        )

    def _leads(self, path: str, action: str) -> bool:
        # Require the strongest match to be unique.
        ranked = self._ranked(action)
        return (
            len(ranked) >= 2
            and ranked[0].doc.path == path
            and round(ranked[0].score, 8) > round(ranked[1].score, 8)
        )

    def _confirm_request(
        self,
        query: str,
        request: _Pair | Behavior | Members | _Reported | _ResultPreview | file_report_lead.Lead,
    ) -> tuple[str, ...]:
        if isinstance(request, file_report_lead.Lead):
            row = request.row
            site = self._declaration_sites.get(row.qualified)
            doc = next((d for d in self._passage_docs if d.path == row.path), None)
            if (
                site
                and doc
                and site.declaration is row
                and site.body
                and file_report_lead.supports(request, doc, site.body, _digest)
            ):
                return _locations(query, (row.path,))
            return ()
        if isinstance(request, _ResultPreview):
            link = result_link(request.request, self._handoffs, _terms)
            if not link:
                return ()
            expected = {
                (row.path, row.qualified.replace("::", "."), row.start, row.end)
                for row in (link.caller, link.target)
            }
            if set(request.endpoints) != expected:
                return ()
            return _locations(query, tuple(row[0] for row in request.endpoints))
        if isinstance(request, _Reported):
            paths = request.owners.paths(self._branches.scoped)
            if paths or not request.prior:
                return paths
            # Testing the requested field can be enough for an existing
            # behavior match, but it cannot substitute a different owner.
            prior = self._confirm_request(query, request.prior)
            return prior if request.owners.agrees(prior) else ()
        if isinstance(request, Members):
            return request.paths(self._branches.scoped, self._leads)
        if isinstance(request, Behavior):
            return behavior_paths(query, request, self._branches.preview)
        paths, stages, anchors, actions = request
        ranked = self._ranked(*actions) if actions else self._ranked(query)
        if len(ranked) > 2 and round(ranked[1].score, 8) <= round(ranked[2].score, 8):
            return ()
        pair = ranked[0].doc, ranked[1].doc
        if {d.path for d in pair} != set(paths) or not self._corroborated(
            pair, stages, "" if actions else query
        ):
            return ()
        if actions:
            docs = {d.path: d for d in pair}
            for path, action in zip(paths, actions, strict=True):
                if not self._leads(path, action) or not self._supports_part(
                    tuple(_terms(action)), docs[path]
                ):
                    return ()
        for name in anchors:
            for part in name.split("."):
                if _SPELLED.search(part) and all(
                    _digest("@" + part) not in d.positions for d in pair
                ):
                    return ()
        return file_scoped_pairs.confirmed_paths(
            self.catalog, query, paths, anchors, self._branches.direct
        )

    def _class_paths(self, query: str) -> tuple[str, ...] | None:
        """An empty result stops a recognized sequence or class operand request."""
        if (
            ordered := file_sequence_order.paths(self.catalog, query, _terms, self._sequence_orders)
        ) is not None:
            return ordered
        if handlers := file_class_handlers.request(self.catalog, query):
            return handlers.paths if all(key in self._handlers for key in handlers.keys) else ()
        if request := file_class_operands.request(self.catalog, query):
            return request.paths if request.actions <= self._class_operands else ()
        if (
            column := file_paired_columns.paths(self.catalog, query, self._class_operands)
        ) is not None:
            return column
        if self._aggregates and (pair := file_aggregate_errors.paths(query, self._aggregates)):
            return pair
        if self._subjects and (pair := file_subjects.paths(query, self._subjects, _subject_terms)):
            return pair
        if self._branches.scoped and (
            pair := file_scoped_pairs.paths(self.catalog, query, self._branches.scoped, _terms)
            or file_paired_inputs.paths(self.catalog, query, self._branches.scoped)
        ):
            return pair
        if (
            self._branches.direct
            and (actions := file_action_details.request(self.catalog, query, _terms))
            and actions.supported(self._branches.direct)
        ):
            return actions.paths
        if self._branches.direct and (
            shared := file_scoped_pairs.reported_classes(self.catalog, query, _terms)
        ):
            if isinstance(shared, file_scoped_pairs.RelatedActions):
                if shared.supported(self._branches.direct):
                    return shared.paths
            elif (
                shared.supported(self._branches.scoped)
                and any(
                    doc.path == shared.path and shared.modifiers.issubset(doc.positions)
                    for doc in self._documents
                )
                and (len(self._documents) == 1 or self._leads(shared.path, query))
            ):
                return (shared.path,)
        return None

    def _specific_paths(self, query: str) -> tuple[str, ...] | None:
        """A recognized condition, writer flag or string request requires source evidence."""
        if file_composition.requested(self.catalog, query):
            return file_composition.paths(query, self._branches.composition, _digest)
        if file_dispatch.needs_order(query):
            request = file_dispatch.request(self.catalog, query)
            return request.paths(query, self._dispatch) if request else ()
        if (decode := file_decoder_pairs.paths(self.catalog, query, self._decoders)) is not None:
            return decode
        if values := file_call_values.request(query):
            return file_call_values.paths(query, values, self._handoffs.routes)
        if file_result_uses.asks_about_result(query, _terms):
            if not isinstance(file_result_uses.request(query, _terms), file_result_uses.Request):
                return ()
            return pair_paths(query, self._handoffs, _terms)
        if converter := file_converters.request(self.catalog, query, _terms):
            return _locations(query, file_converters.locate(converter, self._converters))
        if (
            factory := file_factory_defaults.paths(self.catalog, query, self._factory_defaults)
        ) is not None:
            return _locations(query, factory)
        if self._generators and (forward := file_generators.request(query, _terms)):
            if (paths := forward.paths(self._generators)) is not None:
                return _locations(query, paths)
        if (encoding := file_encoders.paths(self.catalog, query, self._encoders)) is not None:
            return encoding
        if cached := file_cached_filters.request(query, _terms):
            return _locations(query, cached.paths(self._cached_filters))
        if (
            checked := file_checked_arguments.paths(self.catalog, query, self._checked_arguments)
        ) is not None:
            return checked
        if (
            component := file_optional_components.paths(
                self.catalog, query, self._optional_components
            )
        ) is not None:
            return component
        if file_java_conditions.needs_condition(self.catalog, query):
            condition = file_java_conditions.request(query)
            return (
                _locations(query, condition.paths(self._java_conditions, _digest))
                if condition
                else ()
            )
        if subject := reported_owner(self.catalog, query):
            return (subject.owner.path,) if subject.supports(self._branches.direct, _terms) else ()
        if question := class_question(self.catalog, query):
            return (
                (question.owner.path,)
                if question.supports(self._branches.direct, _terms, self._class_choices)
                else ()
            )
        if writer := file_writer_flags.request(self.catalog, query):
            return _locations(query, self._writer_flags.get(_digest(":".join(writer)), ()))
        if (part := string_request(self.catalog, query)) is not None:
            chosen = self._strings.get(_digest(part))
            return _locations(query, (chosen,)) if chosen else ()
        if rust_key := file_rust_conditions.request(self.catalog, query):
            chosen = self._conditions.get(_digest(rust_key))
            return _locations(query, (chosen,)) if chosen else ()
        return file_path_builders.paths(self.catalog, query, self._path_builders)

    def shortlist(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Check declarations, then source evidence for one path or a linked pair."""
        if type(query) is not str or expected_commit != self.catalog.commit:
            return ()
        query = query.strip()
        paths = self.catalog._before_source(query)
        if paths:
            return paths
        query = source_command(query, self.catalog._owners)
        if file_passages.restricted_report(query):
            return ()
        if (lookup := query_request(query, self.catalog)) is not None:
            path = self._queries.get(_digest(lookup))
            return _locations(query, (path,)) if path else ()
        if (specific := self._specific_paths(query)) is not None:
            return specific
        if needs_recovery(query, self.catalog):
            recovery = recovery_call(query, self.catalog)
            return recovery.paths(query) if recovery and recovery in self._recoveries else ()
        if file_field_writes.requested(self.catalog, query):
            return file_field_writes.paths(query, self._field_writes, _digest)
        if response_header(query, self.catalog):
            return header_paths(query, self._headers, _digest)
        if needs_copy(query, self.catalog):
            return copy_paths(query, self.catalog, self._copy)
        if (
            self._overflows
            and (selection := overflow_paths(query, self._overflows, _digest)) is not None
        ):
            return selection
        if self._operators and (pair := operator_paths(query, self._operators, _digest)):
            return pair
        if self._predicates and (guard := predicate_paths(query, self._predicates, _digest)):
            return guard
        if self._omitted and (omitted := omission_paths(query, self._omitted, _digest)):
            return omitted
        if self._interfaces and (default := default_request(query, self.catalog)):
            return _locations(query, default_paths(default, self._interfaces))
        if self._intervals and (range_key := interval_request(self.catalog, query)):
            selected = self._intervals.get(range_key)
            return _locations(query, (selected,)) if selected else ()
        if self._limits and (limit := _limit_request(self.catalog, query)):
            return self._checked_limit(query, limit)
        if self._delegated and (handoff := delegated_error(self.catalog, query)):
            return handoff.paths(self._delegated, _digest)
        if (classes := self._class_paths(query)) is not None:
            return classes
        if self._operations and (pair := operation_paths(query, self._operations, _terms)):
            return pair
        if self._options and (flow := option_paths(query, self._options, _digest)):
            return flow
        if self._traces and (trace := trace_request(self.catalog, query)):
            return _locations(query, trace.paths(self._traces, _digest))
        if fallback := fallback_paths(self.catalog, query, self._fallbacks, _digest):
            return fallback
        if (
            self._branches.overloads
            and (request := overload_request(self.catalog, query))
            and request in self._branches.overloads
        ):
            return _locations(query, (request[0],))
        if matched := filter_request(self.catalog, query):
            return _locations(query, (matched[0],)) if matched in self._branches.filters else ()
        if self._branches.defaults and (absent := absence_request(self.catalog, query)):
            chosen = self._branches.defaults.get(absent)
            return _locations(query, (chosen,)) if chosen else ()
        if found := construction_paths(self.catalog, query, self._constructions, _digest):
            return found
        if self._copies and (key := copy_setting(query)) is not None:
            chosen = self._copies.get(key)
            return _locations(query, (chosen,)) if chosen else ()
        # Veto an ambiguous mapping without suppressing unrelated source matches.
        if (
            self._escapes
            and (escape := escape_request(query))
            and any(c in self._escapes for c in escape.characters)
        ):
            path = escape.locate(self._escapes)
            return _locations(query, (path,)) if path else ()
        if (sequence := sequence_paths(self.catalog, query, self._sequences)) is not None:
            return sequence
        if key := bound_request(query, self.catalog):
            return _locations(query, (self._bounds[key],)) if key in self._bounds else ()
        if self._slices and (cut := _slice_query(query)) and cut[0] in self._slices:
            marker, context, contrast, carrier = cut
            if not (slice_site := self._slices[marker]) or (
                carrier and carrier not in slice_site.carriers
            ):
                return ()
            chosen = slice_site.path
            positions = next(d.positions for d in self._documents if d.path == chosen)
            if not context.issubset(positions) or (
                contrast
                and (
                    contrast.isdisjoint(positions)
                    or any(w in self._weights and w not in positions for w in contrast)
                )
            ):
                return ()
            return _locations(query, (chosen,))
        paths = self._report_paths(query)
        if (
            not paths
            and self._raised_types
            and (parts := file_passages.questions(query))
            and not _claimed(query, self.catalog)
        ):
            paths = file_raised_types.paths(query, parts, self._raised_types, _digest)
        # A contract can win the report ranking but cannot execute the action.
        if paths and any(d.type_only and d.path in paths for d in self._passage_docs):
            return ()
        return paths

    def _spelling_paths(self, pair: tuple[str, str, str]) -> tuple[str, ...] | None:
        if not file_spelling_pairs.reported(pair[0]):
            return None
        ranked = file_passage_terms.ranked(self._passage_docs, pair, _digest)
        return file_spelling_pairs.select(pair, self._spellings, ranked)

    def _action_paths(self, query: str, actions: tuple[str, str, str]) -> tuple[str, ...]:
        context, left, right = actions

        def ranked(*text: str) -> list[file_passages.Match]:
            return file_passage_terms.ranked(self._passage_docs, text, _digest)

        first = file_passage_terms.terms(left, _digest)
        second = file_passage_terms.terms(right, _digest)
        observed = file_passage_terms.terms(context, _digest)
        recipient_action = None
        if match := _RECIPIENT.fullmatch(" ".join(right.replace("-", " ").split())):
            actor = file_passage_terms.terms(match[1], _digest)
            if actor and actor <= observed:
                recipient_action = file_passage_terms.terms(match[2], _digest)
        selected = file_passage_pairs.select(
            ranked(*actions),
            ranked(left),
            ranked(right),
            ranked(context) if context else [],
            (first, second),
            self._passage_links,
            recipient_action=recipient_action,
            evidence=file_passage_pairs.Evidence(
                self._passage_docs,
                first | second | observed,
                observed,
                file_passage_terms.role_terms(left + " " + right, _digest),
            ),
        )
        if len(selected) < 2:
            if selected and context:
                doc = next(d for d in self._passage_docs if d.path == selected[0])
                if doc.header and not all(
                    file_passage_terms.body_mentions(doc, distinct - observed)
                    for distinct in (first - second, second - first)
                ):
                    return ()
                if all(x.lower().startswith("where ") for x in (left, right)):
                    parts = file_passages.questions(query)
                    if (
                        parts
                        and file_passage_terms.agreed_owner(
                            self._passage_docs, parts, _digest, confirm_locations=True
                        )
                        == doc.path
                    ):
                        return _locations(query, selected, same_owner=True)
                    return ()
            return _locations(left + " and " + right, selected)
        docs = [d for d in self._passage_docs if d.path in selected]
        # A repeated subject may be the only reason both questions score.
        for distinct in (first - second, second - first):
            if not any(
                d.layout.code[i]
                for d in docs
                for word in distinct
                for i in d.positions.get(word, ())
            ):
                return ()
        return _locations(left + " and " + right, selected)

    def _aligned_path(self, query: str, question: str, required: str = "") -> tuple[str, ...]:
        if not self._passage_docs or not question or _HANDOFF_REPORT.search(query):
            return ()
        context = query[: -(len(question) + 1)].strip(" ,.;")
        if not file_passages.aligned_report(query, question):
            return ()
        path = file_passage_terms.colocated(self._passage_docs, context, question, _digest)
        if not path or (required and required != path):
            return ()
        doc = next(d for d in self._documents if d.path == path)
        # The only named actor may occur in a weaker file. A high
        # score for the rest of the question cannot override that name.
        for subject in _SUBJECT.finditer(question):
            if not set(_terms(subject[1])).intersection(self._unique).issubset(doc.positions):
                return ()
        if not self._supports_names(question, sorted(set(_terms(question))), "", doc):
            return ()
        return _locations(query, (path,))

    def _only_go(self) -> bool:
        return self.catalog.extension == ".go" or (
            not self.catalog.extension
            and all(m.path.endswith(".go") for m in self.catalog._modules)
        )

    def _report_paths(self, query: str) -> tuple[str, ...]:
        """Try source-specific evidence before ranking a behavior report."""
        paths = self._rank_sources(query)
        if (
            len(paths) == 1
            and coordinated_actions(query, report=True)
            and not file_passage_terms.action_in_code(
                self._passage_docs, paths[0], "", query, _digest
            )
        ):
            return ()
        if not paths:
            forwarded = file_forwarded_defaults.paths(
                query, self._forwarded_defaults, _subject_terms
            )
            if forwarded is not None:
                return () if _claimed(query, self.catalog) else forwarded
        pair = None if paths else file_passages.actions(query)
        question = "" if pair else _report_question(query)
        aligned = "" if paths or pair or question else _aligned_question(query)
        if not (pair or question or aligned):
            parts = file_passages.questions(query) if not paths else None
            if not parts or _claimed(query, self.catalog):
                return paths
            if self._only_go():
                settings = file_go_settings.paths(
                    query, parts, self._go_settings, self._passage_docs, _digest
                )
                if settings is not None:
                    return settings
            owner = file_passage_terms.agreed_owner(self._passage_docs, parts, _digest)
            return _locations(query, (owner,), same_owner=True) if owner else ()
        if pair and (spelling := self._spelling_paths(pair)) is not None:
            return spelling
        # The strict checks have all declined by now. Ranking cannot overrule the one that owns it.
        if not paths and _claimed(query, self.catalog):
            return ()
        if pair:
            if self._only_go():
                typed = file_collection_errors.paths(
                    query, pair, self._collection_errors, self.catalog
                )
                if typed is not None:
                    return typed
            return self._action_paths(query, pair)
        if aligned:
            return self._aligned_path(query, aligned)
        if paths:
            if len(paths) == 1 and _source_query(query, self.catalog):
                # A comment can repeat a report verbatim. Require a match in the body.
                doc = next(d for d in self._documents if d.path == paths[0])
                if not any(
                    doc.layout.code[i] for w in _terms(query) for i in doc.positions.get(w, ())
                ):
                    return ()
            return paths
        literal = {key for word in _IDENTIFIER.findall(query) if (key := _literal(word))}
        ranked = file_passages.ranked(self._documents, set(_terms(query)), literal)
        if not ranked:
            return ()
        overall = {m.doc.path: m.score for m in self._ranked(query)}
        selected = file_passages.single(ranked, overall)
        if not selected:
            return self._aligned_path(query, question)
        # A detailed observation can outweigh an unrelated question.
        focused = self._ranked(question)
        answer = next(m for m in focused if m.doc.path == selected[0])
        words = set(_terms(question))
        if (
            answer.score <= 0
            or focused[0].score > 1.2 * answer.score
            or not self._supports_names(question, sorted(words), "", answer.doc)
        ):
            return ()
        if not words.intersection(self._unique).issubset(answer.doc.positions):
            return self._aligned_path(query, question, selected[0])
        if not any(
            answer.doc.layout.code[i] for w in words for i in answer.doc.positions.get(w, ())
        ) or not file_passage_terms.action_in_code(
            self._passage_docs, selected[0], query[: -(len(question) + 1)], question, _digest
        ):
            return ()
        return _locations(query, selected)

    def _reported_action(self, query: str, request: file_rust_reports.Report) -> tuple[str, ...]:
        if not request.supports(self._report_sites):
            return ()
        path = request.function.path
        winner = self._clear_leader(query, path)
        words = set(_terms(query))
        if (
            not winner
            or self._unique.isdisjoint(_terms(request.question))
            or not words.intersection(self._weights).issubset(winner.positions)
            or not self._supports_names(query, sorted(words), "", winner)
        ):
            return ()
        # A long report must not drown out the actual request.
        for part in (request.observation, request.question):
            if not self._leads(path, part) or not self._supports_part(tuple(_terms(part)), winner):
                return ()
        return (path,)

    def _rank_sources(self, query: str) -> tuple[str, ...]:
        """Rank source terms, then check declaration links if no file stands out."""
        paths: tuple[str, ...] = ()
        if request := _source_query(query, self.catalog):
            paths = self._single(query, request)
        # A comment cannot break a tie between two Go walks. Keep other languages' answers.
        if (
            self._walks
            and (not paths or paths[0].endswith(".go"))
            and (walk := walk_request(query))
        ):
            target = self._walks.get(walk)
            if target is not None:
                return _locations(query, (target,)) if target else ()
        if paths:
            return paths
        if self._report_sites and (report := _rust_report(self.catalog, query)):
            if supported := self._reported_action(query, report):
                return supported
        if self._hooks and (owner := hook_request(self.catalog, query)):
            return _locations(query, self._hooks.get(owner, ()))
        if self._lookups and (access := lookup_request(self.catalog, query)):
            if path := self._lookups.get(access):
                return _locations(query, (path,))
        if order := _ordering(query, self.catalog):
            site, operands = order
            if site in self._orders and self._orders[site].issuperset(_order_keys(operands)):
                return _locations(query, (site.path,))
        if self._bindings and (pairing := binding_paths(self.catalog, query, self._bindings)):
            return pairing
        if self._validators:
            paths = validation_paths(self.catalog, query, self._validators)
        else:
            paths = stage_paths(query, self._stages, _digest) or diagnostic_paths(
                query, self._diagnostics, _digest
            )
        return (
            paths
            or script_error_paths(query, self._script_errors, _terms)
            or pair_paths(query, self._handoffs, _terms)
        )

    def _single(self, query: str, request: _SourceQuery) -> tuple[str, ...]:
        parts, modifiers, terms, anchor, prose, repeated = request
        literal = _digest("@" + anchor) if anchor else b""
        span = max(1, len(tuple(_terms(anchor)))) if anchor else 0
        adjacent = {(a, b) for part in parts for a, b in pairwise(part) if a != b}
        matches = [self._match(doc, terms, adjacent, literal, span) for doc in self._documents]
        best = max(matches, key=lambda m: m.score)
        rivals = [m for m in matches if m is not best]
        if not best.lead or any(
            best.document <= r.document or best.score <= r.score for r in rivals
        ):
            return ()
        if not best.supported or not modifiers.issubset(best.doc.positions):
            return ()
        if (
            self._slices
            and not anchor
            and (marker := conflicting_slice(query))
            and (site := self._slices.get(_digest(marker)))
            and site.exclusive
            and site.path == best.doc.path
        ):
            return ()
        guarded = self._error_location(request, best, rivals)
        if repeated and not guarded:
            return ()
        # Only direct guard evidence can explain a failure described in other words.
        if not guarded and any(w in self._weights and w not in best.doc.positions for w in terms):
            return ()
        if not self._supports_names(prose, terms, anchor, best.doc, guarded=guarded):
            return ()
        if len(parts) > 1 and any(not self._supports_part(part, best.doc) for part in parts):
            return ()
        if (
            guarded
            or all(best.passage >= r.passage and best.score > best.lead * r.score for r in rivals)
            or self._owner(best, rivals, parts, terms)
        ):
            return _locations(query, (best.doc.path,))
        return ()
