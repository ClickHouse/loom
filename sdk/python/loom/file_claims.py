"""Recognize a request that one of the strict checks owns, even when that check declines it.

A strict check binds the operands of a question to code. Ranking the same words cannot tell
an unsupported or contradictory operand from a supported one, so a claimed request gets the
answer of its check or none.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from loom import (
    file_absence,
    file_action_details,
    file_aggregate_errors,
    file_bindings,
    file_branches,
    file_cached_filters,
    file_call_defaults,
    file_call_values,
    file_checked_arguments,
    file_class_handlers,
    file_class_operands,
    file_conflicts,
    file_construction,
    file_converters,
    file_defaults,
    file_delegation,
    file_diagnostics,
    file_encoded_fields,
    file_encoders,
    file_endpoints,
    file_escapes,
    file_fallbacks,
    file_filters,
    file_flow_roles,
    file_generators,
    file_hooks,
    file_intervals,
    file_java_conditions,
    file_keyed_records,
    file_lookups,
    file_omissions,
    file_operations,
    file_operators,
    file_optional_components,
    file_options,
    file_ordering,
    file_overloads,
    file_ownership,
    file_paired_columns,
    file_paired_inputs,
    file_passages,
    file_path_builders,
    file_predicates,
    file_query_values,
    file_result_uses,
    file_rust,
    file_rust_conditions,
    file_rust_reports,
    file_scoped_pairs,
    file_script_errors,
    file_sequence_order,
    file_sequences,
    file_slices,
    file_stage_links,
    file_stream_sizes,
    file_string_parts,
    file_subjects,
    file_tail,
    file_traversals,
    file_validators,
    file_version_aliases,
)
from loom.file_intent import class_subject, paired_locations

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_Terms = Callable[[str], Iterator[bytes]]
_WORD = re.compile(r"[A-Za-z_$][\w$]*", re.ASCII)
_MARK = re.compile(
    r"(?<!\S)(?:((?:marked|annotated|decorated) (?:with|by)|decorator|annotation) )?"
    r"@([A-Za-z_]\w*)( (?:decorator|annotation)\b)?",
    re.ASCII | re.I,
)
_SENTENCE = re.compile(r"(?:^|[.?!:] +)$")

# A parser recognizes the wording. Whether its check can run (the grammar, the links and
# the file types it needs) does not change who owns the request. The one exception is
# file_operations: sharing and copying are ordinary words unless the catalog has Go files.
_BY_QUERY: tuple[Callable[[str], object], ...] = (
    file_aggregate_errors._request,
    file_branches.copy_setting,
    file_call_defaults.request,
    file_call_values.request,
    file_class_operands._questions,
    file_cached_filters.requested,
    file_converters.requested,
    file_conflicts.request,
    file_defaults._request,
    file_diagnostics._request,
    file_escapes.escape_request,
    file_intervals.names_boundary,
    file_omissions._request,
    file_operators._request,
    file_options._request,
    file_path_builders.requested,
    file_predicates._request,
    file_rust._number,
    file_sequences._request,
    file_slices.slice_request,
    file_stage_links._request,
    file_tail.tail_request,
    file_traversals.walk_request,
)
# These read the two questions alone, so a report of any length leaves them as they are.
_BY_QUESTIONS: tuple[Callable[[str], bool], ...] = (
    file_checked_arguments.requested,
    file_encoded_fields.requested,
    file_flow_roles.requested,
    file_keyed_records.requested,
    file_stream_sizes.requested,
    file_version_aliases.requested,
)
_BY_TERMS: tuple[Callable[[str, _Terms], object], ...] = (
    file_generators.request,
    file_result_uses.request,
    file_result_uses.asks_about_result,
    file_script_errors._request,
    file_sequence_order._request,
    file_subjects._actions,
)
# None means a different request. An empty tuple or string is a recognized one with no answer.
_BY_CATALOG: tuple[Callable[[FileCatalog, str], object], ...] = (
    file_absence.absence_request,
    file_bindings.binding_request,
    file_class_handlers.request,
    file_delegation.delegated_error,
    file_construction._request,
    file_encoders.paths,
    file_endpoints.trace_request,
    file_fallbacks._request,
    file_filters.filter_request,
    file_java_conditions.needs_condition,
    file_lookups.lookup_request,
    file_operations.requested,
    file_optional_components.paths,
    file_overloads.overload_request,
    file_paired_columns.paths,
    file_paired_inputs.request,
    file_rust_conditions.request,
    file_string_parts.string_request,
)

_BY_CATALOG_TERMS: tuple[Callable[[FileCatalog, str, _Terms], object], ...] = (
    file_action_details.request,
    file_rust_reports.request,
    file_scoped_pairs.request,
    file_scoped_pairs.reported_classes,
)
# These return an empty value for a different request too.
_BY_VALUE: tuple[Callable[[FileCatalog, str], object], ...] = (
    file_hooks.hook_request,
    file_validators.validation_paths,
)
_BY_QUERY_FIRST: tuple[Callable[[str, FileCatalog], object], ...] = (
    file_ordering.requested,
    file_ownership.needs_copy,
    file_query_values.query_request,
)

# SourceCatalog returns the answer of these, even an empty one, once they recognize the
# request. It never goes on to the ranking, so there is nothing to claim.
ENDS_SEARCH = frozenset(
    {
        "file_annotations",
        "file_callback_recovery",
        "file_class_questions",
        "file_collection_errors",
        "file_composition",
        "file_decoder_pairs",
        "file_dispatch",
        "file_factory_defaults",
        "file_field_writes",
        "file_forwarded_defaults",
        "file_go_settings",
        "file_headers",
        "file_raised_types",
        "file_reported_owner",
        "file_spelling_pairs",
        "file_writer_flags",
    }
)


def _questions(query: str) -> str:
    """The two questions without their report, which `paired_locations` takes only when it is
    one sentence."""
    if found := file_passages.actions(query):
        return f"{found[1]}, and {found[2]}?"
    return query


def _is_prose(name: str, *, opening: bool) -> bool:
    """A, I, JSON and the first word of a sentence are capitals without naming a class."""
    return (name.isupper() and "_" not in name) or (opening and name[1:].islower())


def _names_target(catalog: FileCatalog, query: str) -> bool:
    """A named target asks about its own declaration, which a word match cannot check."""
    for mark in _MARK.finditer(query):
        # A lowercase word after "@" can be the handle of a person or a team.
        named = mark[1] or mark[3] or "_" in mark[2] or not mark[2].islower()
        if named or mark[2] in catalog._owners:
            return True
    if pair := paired_locations(_questions(query)):
        # A class missing from the index cannot hand its question to another file.
        for role in map(class_subject, (pair.first, pair.second)):
            if role and not _is_prose(role.name, opening=False):
                return True
    for word in _WORD.finditer(query):
        name = word[0]
        if name.islower() and "_" not in name.strip("_"):
            continue  # A plain word can share its spelling with a function.
        opening = _SENTENCE.search(query[: word.start()]) is not None
        if name in catalog._owners and not _is_prose(name, opening=opening):
            return True
    return False


def _recognized(result: object) -> bool:
    return result is not None and result is not False


def recognized(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    """Whether the parser of a strict check accepts the wording."""
    questions = _questions(query)
    return (
        any(_recognized(parse(query)) for parse in _BY_QUERY)
        or any(parse(questions) for parse in _BY_QUESTIONS)
        or any(_recognized(parse(query, terms)) for parse in _BY_TERMS)
        or any(_recognized(parse(catalog, query)) for parse in _BY_CATALOG)
        or any(_recognized(parse(catalog, query, terms)) for parse in _BY_CATALOG_TERMS)
        or any(bool(parse(catalog, query)) for parse in _BY_VALUE)
        or any(_recognized(parse(query, catalog)) for parse in _BY_QUERY_FIRST)
    )


def claimed(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    """Whether a strict check or a named declaration owns this request, supported or not."""
    return _names_target(catalog, query) or recognized(catalog, query, terms)
