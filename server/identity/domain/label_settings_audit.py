"""A label settings change's audit row as a reader of its namespace gets it. The row's
subject holds what each changed setting held and holds (`from` and `to`), and a changed
default label names other namespaces there. A reader is named the ones it reads and told
how many it does not, as the settings read answers the default label (`LabelSettingsOut`).
Pure; the readers gather the names and make the viewer check
(`server/memory/app/copy_rule_audit.py`)."""

from __future__ import annotations

import json
from collections.abc import Collection
from typing import Any, Final

# The audit event of a confirmed change of a namespace's label settings.
CHANGED_EVENT: Final = "namespace.label_settings"
# The two sides of the change in the row's subject, each an object of the changed settings.
_SIDES: Final = ("from", "to")
_LABEL: Final = "default_label"
# Beside a side's default label, how many of its names the reader is not told: the field
# the settings read counts them in.
_HIDDEN: Final = "default_label_hidden"
# The value that confirmed the change: a SHA-256 over what the change does, which holds
# every name of the default label, before and after (`label_settings._preview`).
_PREVIEW: Final = "preview_sha256"


def _audit_object(subject: str) -> dict[str, Any] | None:
    """The subject as the change stores it, a JSON object whose sides are objects; None
    for any other."""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed if all(isinstance(parsed.get(s, {}), dict) for s in _SIDES) else None


def _entries(parsed: dict[str, Any], side: str) -> list[Any]:
    """The entries of the default label `side` holds, none for a side without one. A
    label that is not a list is read as its one entry."""
    held = parsed.get(side, {})
    if _LABEL not in held:
        return []
    label = held[_LABEL]
    return label if isinstance(label, list) else [label]


def label_namespaces(event: str, subject: str) -> set[str]:
    """Every namespace the audit subject of a label settings change names in its default
    label, before and after; none for another event."""
    if event != CHANGED_EVENT:
        return set()
    parsed = _audit_object(subject) or {}
    return {n for side in _SIDES for n in _entries(parsed, side) if isinstance(n, str)}


def scoped_label_subject(subject: str, readable: Collection[str]) -> str:
    """The audit subject of `CHANGED_EVENT` for a reader who reads `readable`: as stored,
    byte for byte, when its default label names no other namespace, before or after;
    otherwise each side's `default_label` keeps the names in `readable`, in stored order,
    and `default_label_hidden` beside it counts the entries left out. The value that
    confirmed the change covers every name, so with a name left out it is answered as its
    length alone, the form an op's audit subject keeps a field named for a SHA-256 in
    (`audit.names_a_hash`). Every other field is as stored. An entry that is not a name
    is left out and counted, and a subject that is not a JSON object, or whose side is
    not one, is withheld whole."""
    parsed = _audit_object(subject)
    if parsed is None:
        return "{}"
    cut: dict[str, Any] = {}
    hidden = 0
    for side in _SIDES:
        if _LABEL not in parsed.get(side, {}):
            continue
        entries = _entries(parsed, side)
        kept = [n for n in entries if isinstance(n, str) and n in readable]
        hidden += len(entries) - len(kept)
        cut[side] = parsed[side] | {_LABEL: kept, _HIDDEN: len(entries) - len(kept)}
    if not hidden:
        return subject
    confirmed = parsed.get(_PREVIEW)
    if confirmed:
        # A value that is not text is no hash the change stores: it keeps no length.
        cut[_PREVIEW] = {"chars": len(confirmed) if isinstance(confirmed, str) else 0}
    return json.dumps(parsed | cut, sort_keys=True)
