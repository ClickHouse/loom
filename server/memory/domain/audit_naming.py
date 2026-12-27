"""The namespaces an audit row names besides its own, and the row as a reader gets it.

An audit row is filed under one namespace and listed to that namespace's readers, and
the subject of some events names another one: a document move's rows name the namespace
at the move's other end, and a declassification's row the label namespaces it dropped. A
reader is told a name only when it reads that namespace. A field that holds one name is
blank for any other reader, as a copy's source is (`copy_rules.unnamed_source`); a list
keeps the names the reader reads, in stored order, with the count of the others beside
it, as a label settings change's does (`label_settings_audit.scoped_label_subject`).
Pure; the readers gather the names and make the viewer check
(`server/memory/app/copy_rule_audit.py`)."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

# A document move writes two rows: the op's own under the namespace the documents left,
# which names where they went, and one under the namespace they went to, which names
# where they came from.
MOVE_EVENT: Final = "knowledge.move"
# The row a confirmed declassification leaves under its target.
DECLASSIFIED_EVENT: Final = "governance.declassified"


@dataclass(frozen=True, slots=True)
class Naming:
    """Where one event's audit subject names namespaces other than the row's own."""

    # The fields that each hold one name.
    single: tuple[str, ...] = ()
    # The fields that each hold a list of names, each with the field that counts the
    # entries a reader is not told.
    lists: tuple[tuple[str, str], ...] = ()
    # The fields that hold a SHA-256 over the listed names, which a reader who guesses a
    # name computes too.
    hashes: tuple[str, ...] = ()


# The events whose subject names other namespaces, each with where it names them. An
# event joins with one entry; a subject of any other event is answered as stored.
NAMING_EVENTS: Final[Mapping[str, Naming]] = {
    MOVE_EVENT: Naming(single=("from_namespace", "to_namespace")),
    # The value that confirmed the declassification covers the entries it dropped
    # (`declassify.preview_hash`).
    DECLASSIFIED_EVENT: Naming(lists=(("dropped", "dropped_hidden"),), hashes=("preview_sha256",)),
}


def _audit_object(subject: str) -> dict[str, Any] | None:
    """The subject as its writer stores it, a JSON object; None for any other."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _entries(parsed: Mapping[str, Any], field: str) -> list[Any]:
    """The entries of the list `field` holds, none for a subject without the field. A
    value that is not a list is read as its one entry."""
    if field not in parsed:
        return []
    held = parsed[field]
    return held if isinstance(held, list) else [held]


def other_namespaces(event: str, subject: str) -> set[str]:
    """Every namespace the audit subject of `event` names in the fields `NAMING_EVENTS`
    gives it; none for another event."""
    naming = NAMING_EVENTS.get(event)
    if naming is None:
        return set()
    parsed = _audit_object(subject) or {}
    named = [parsed.get(field) for field in naming.single]
    named += [entry for field, _ in naming.lists for entry in _entries(parsed, field)]
    return {name for name in named if isinstance(name, str) and name}


def scoped_naming_subject(event: str, subject: str, readable: Collection[str]) -> str:
    """The audit subject of `event`, one of `NAMING_EVENTS`, for a reader who reads
    `readable`: as stored, byte for byte, when it names no other namespace. Otherwise a
    field that holds one name is blank, and a list keeps the names in `readable`, in
    stored order, with the count of the entries left out in the field beside it. A hash
    over the names is then answered as its length alone, the form an op's audit subject
    keeps a field named for a SHA-256 in (`audit.names_a_hash`). Every other field is as
    stored. An entry that is not a name is left out and counted, and a subject that is
    not a JSON object is withheld whole."""
    naming = NAMING_EVENTS[event]
    parsed = _audit_object(subject)
    if parsed is None:
        return "{}"
    cut: dict[str, Any] = {}
    for field in naming.single:
        name = parsed.get(field)
        if name not in ("", None) and not (isinstance(name, str) and name in readable):
            cut[field] = ""
    for field, count in naming.lists:
        entries = _entries(parsed, field)
        kept = [name for name in entries if isinstance(name, str) and name in readable]
        if len(kept) != len(entries):
            cut |= {field: kept, count: len(entries) - len(kept)}
    if not cut:
        return subject
    for field in naming.hashes:
        if covered := parsed.get(field):
            # A value that is not text is no hash the writer stores: it keeps no length.
            cut[field] = {"chars": len(covered) if isinstance(covered, str) else 0}
    return json.dumps(parsed | cut, sort_keys=True)
