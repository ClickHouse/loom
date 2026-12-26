"""Lessons for an edit and the forwarding callers whose source it includes."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from server.code.app import enrich
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.edit_reads_gate import gather_edit_reads
from server.code.domain.lesson import code_lessons
from server.identity.app.request_scope import request_narrowed
from server.memory.app.code_plane_reads import fit_symbol_lessons
from server.settings import settings

if TYPE_CHECKING:
    from server.code.api.models_symbol import CodeEditContextInput, CodeSymbolInput
    from server.code.domain.units import CodeUnit


def _verified_callers(definitions: list[CodeUnit]) -> dict[tuple[str, str, str], CodeUnit]:
    callers: dict[tuple[str, str, str], CodeUnit] = {}
    for unit in definitions:
        for example in unit.examples:
            if example.get("evidence") != "indirect_call":
                continue
            via = example.get("via") or {}
            context = via.get("context")
            if context and context.get("text") and context.get("commit"):
                callers.setdefault((via["path"], via["symbol"], context["commit"]), unit)
    return callers


def _key(note: Mapping[str, Any]) -> tuple[str, str, str]:
    return note["namespace"], note["memory_key"], note["excerpt"]


def _attach(
    unit: CodeUnit,
    caller: str,
    notes: list[dict[str, Any]],
    seen: set[tuple[str, str, str]],
) -> int:
    proposals = {
        _key(note): {**note, "linked_symbols": [caller]}
        for note in notes
        if note.get("code_state") == "fresh" and _key(note) not in seen
    }
    # Budget the wire form so typed guidance and the retrieved rows use the same encoding.
    primary_rows: list[dict[str, Any]] = code_lessons.dump_python(unit.lessons, mode="json")
    fitted = fit_symbol_lessons([*primary_rows, *proposals.values()])
    primary = len(primary_rows)
    if [*map(_key, fitted[:primary])] != [*map(_key, primary_rows)]:
        return 0
    unit.lessons = code_lessons.validate_python(fitted)
    kept = unit.lessons[primary:]
    seen.update(map(_key, kept))
    return len(kept)


async def attach_verified_caller_lessons(
    input: CodeEditContextInput | CodeSymbolInput,
    org: str,
    ns: str,
    definitions: list[CodeUnit],
    *,
    started: float,
    current_only: bool = False,
) -> None:
    """Use the remaining enrichment time and add lessons beside the verified caller."""
    if not input.include_lessons or request_narrowed():
        return
    callers = _verified_callers(definitions)
    deadline = started + settings.code_enrich_timeout_s
    if not callers:
        return
    if deadline <= time.monotonic():
        if current_only:
            for unit in callers.values():
                unit.lessons_unread = True
        return
    seen = {_key(note) for unit in definitions for note in unit.lessons}

    async def lessons(key: tuple[str, str, str]) -> list[dict[str, Any]] | None:
        path, caller, revision = key
        left = deadline - time.monotonic()  # a queued read gets what time is left
        if left <= 0:
            return None  # as `lessons_for_symbol` answers a read its bound cut
        return await enrich.lessons_for_symbol(
            org,
            ns,
            symbol_name=caller,
            paths=[path],
            extra_namespaces=input.lesson_namespaces,
            fresh_at_commit=revision,
            seconds=left,
        )

    with code_span("enrich.indirect_caller_lessons", seeds=len(callers)) as sp:
        results = await gather_edit_reads(list(callers), lessons)  # many in a diff's batch
        attached = 0
        for ((_, caller, _), unit), notes in zip(callers.items(), results, strict=True):
            if current_only:
                if notes is None:
                    unit.lessons_unread = True
                    continue
                notes = _current(notes)
            if notes:
                attached += _attach(unit, caller, notes, seen)
        span_attrs(sp, results=attached)


def _current(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Link freshness alone cannot establish that the memory still applies."""
    from server.memory.domain.definitions import DEFINITION_KEY_PREFIX

    kept = []
    for note in notes:
        guidance = note.get("use_guidance") or {}
        if (
            note.get("code_state") == "fresh"
            and guidance.get("next_step") == "follow_if_applicable"
            and guidance.get("freshness", {}).get("code") == "fresh"
            and guidance["freshness"].get("upstream") != "unknown"
            and not note.get("dependencies_changed")
            and not note.get("dependencies_changed_more")
            and not {
                "stage_undecided",
                "check_flags_open",
                "discussion_unconfirmed",
                "source_removed",
            }.intersection(guidance.get("reasons", ()))
            and (
                not note["memory_key"].startswith(DEFINITION_KEY_PREFIX)
                or guidance.get("dispute") == "none"
            )
        ):
            kept.append(note)
    return kept


async def attach_current_lessons(
    input: CodeEditContextInput, org: str, ns: str, unit: CodeUnit, revision: str, *, started: float
) -> None:
    """Spend the remaining enrichment time only on the verified edit and its callers."""
    if not input.include_lessons or request_narrowed() or not revision or not unit.symbol:
        return
    left = started + settings.code_enrich_timeout_s - time.monotonic()
    if left <= 0:
        unit.lessons_unread = True
        return
    with code_span("enrich.lessons") as sp:
        notes = await enrich.lessons_for_symbol(
            org,
            ns,
            symbol_name=unit.symbol,
            paths=[unit.path],
            extra_namespaces=input.lesson_namespaces,
            fresh_at_commit=revision,
            seconds=left,
        )
        if notes is None:
            unit.lessons_unread = True
        else:
            unit.lessons = code_lessons.validate_python(fit_symbol_lessons(_current(notes)))
        span_attrs(sp, results=len(unit.lessons))
    await attach_verified_caller_lessons(input, org, ns, [unit], started=started, current_only=True)
