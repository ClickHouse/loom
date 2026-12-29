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
    file_aggregate_errors,
    file_bindings,
    file_branches,
    file_cached_filters,
    file_call_defaults,
    file_call_values,
    file_checked_arguments,
    file_class_handlers,
    file_class_operands,
    file_construction,
    file_converters,
    file_defaults,
    file_diagnostics,
    file_encoders,
    file_endpoints,
    file_escapes,
    file_fallbacks,
    file_filters,
    file_flow_roles,
    file_generators,
    file_intervals,
    file_java_conditions,
    file_lookups,
    file_omissions,
    file_operations,
    file_operators,
    file_optional_components,
    file_options,
    file_overloads,
    file_ownership,
    file_paired_columns,
    file_path_builders,
    file_predicates,
    file_result_uses,
    file_rust_conditions,
    file_script_errors,
    file_sequence_order,
    file_sequences,
    file_slices,
    file_stage_links,
    file_string_parts,
    file_tail,
    file_traversals,
)
from loom.file_intent import class_subject, paired_locations

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_Terms = Callable[[str], Iterator[bytes]]
_WORD = re.compile(r"[A-Za-z_$][\w$]*", re.ASCII)
_SENTENCE = re.compile(r"(?:^|[.?!:] +)$")

# A parser recognizes the wording. Whether its check can run (the grammar, the links and
# the file types it needs) does not change who owns the request.
_BY_QUERY: tuple[Callable[[str], object], ...] = (
    file_aggregate_errors._request,
    file_branches.copy_setting,
    file_call_defaults.request,
    file_call_values.request,
    file_checked_arguments.requested,
    file_class_operands._questions,
    file_cached_filters.requested,
    file_converters.requested,
    file_defaults._request,
    file_diagnostics._request,
    file_escapes.escape_request,
    file_flow_roles.requested,
    file_intervals.names_boundary,
    file_omissions._request,
    file_operations.requested,
    file_operators._request,
    file_options._request,
    file_path_builders.requested,
    file_predicates._request,
    file_sequences._request,
    file_slices.slice_request,
    file_stage_links._request,
    file_tail.tail_request,
    file_traversals.walk_request,
)
_BY_TERMS: tuple[Callable[[str, _Terms], object], ...] = (
    file_generators.request,
    file_result_uses.request,
    file_result_uses.asks_about_result,
    file_script_errors._request,
    file_sequence_order._request,
)
# None means a different request. An empty tuple or string is a recognized one with no answer.
_BY_CATALOG: tuple[Callable[[FileCatalog, str], object], ...] = (
    file_absence.absence_request,
    file_bindings.binding_request,
    file_class_handlers.request,
    file_construction._request,
    file_encoders.paths,
    file_endpoints.trace_request,
    file_fallbacks._request,
    file_filters.filter_request,
    file_lookups.lookup_request,
    file_optional_components.paths,
    file_overloads.overload_request,
    file_paired_columns.paths,
    file_rust_conditions.request,
    file_string_parts.string_request,
)


def _names_target(catalog: FileCatalog, query: str) -> bool:
    """A named target asks about its own declaration, which a word match cannot check."""
    if re.search(r"(?<!\S)@[A-Za-z_]", query):
        return True
    if pair := paired_locations(query):
        # A class missing from the index cannot hand its question to another file.
        for role in map(class_subject, (pair.first, pair.second)):
            if role and not role.name.isupper():
                return True
    for word in _WORD.finditer(query):
        name = word[0]
        if name.islower() and "_" not in name.strip("_"):
            continue  # A plain word can share its spelling with a function.
        if name[1:].islower() and _SENTENCE.search(query[: word.start()]):
            continue  # Every sentence starts with a capital.
        if name in catalog._owners:
            return True
    return False


def _recognized(result: object) -> bool:
    return result is not None and result is not False


def claimed(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    """Whether a strict check recognizes this request, supported or not."""
    return (
        _names_target(catalog, query)
        or any(_recognized(parse(query)) for parse in _BY_QUERY)
        or any(_recognized(parse(query, terms)) for parse in _BY_TERMS)
        or any(_recognized(parse(catalog, query)) for parse in _BY_CATALOG)
        or file_ownership.needs_copy(query, catalog)
        or file_java_conditions.needs_condition(catalog, query)
    )
