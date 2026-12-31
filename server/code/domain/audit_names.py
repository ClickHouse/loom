"""The code namespaces a code op's audit row names, and the row as a reader gets it: one
`code.repos` lists every named namespace to reads it as stored, any other reads it with
the names it cannot list left out and counted. Pure; the listing read is
`server/code/app/audit_names.py`."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.code.domain.repo_groups import DELETE_OP, SET_OP

# The audited ops whose subject names branches or members a reader may not list: a
# repository group edit names the group's members, and an access change on a trunk the
# branches it wrote with it. Each op's fields that name them, and the field that counts
# the ones left out. Other code ops' subjects are answered as stored.
_EDIT_NAMES = (("members", "added", "removed"), "hidden_members")
NAMING_OPS: Mapping[str, tuple[tuple[str, ...], str]] = {
    SET_OP: _EDIT_NAMES,
    DELETE_OP: _EDIT_NAMES,
    "code.repo.set_access": (("applied_to",), "hidden_branches"),
}


def _audit_object(subject: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(subject)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _names(subject: dict[str, Any], field: str) -> list[str]:
    value = subject.get(field)
    return [m for m in value if isinstance(m, str)] if isinstance(value, list) else []


def _named(subject: dict[str, Any], fields: Sequence[str]) -> set[str]:
    return {m for field in fields for m in _names(subject, field)}


def audit_namespaces(event: str, subject: str) -> set[str]:
    """Every code namespace the audit subject of `event` names (`NAMING_OPS`): an edit's
    members, added and removed, or the branches a trunk's access change wrote; none for
    another event."""
    naming = NAMING_OPS.get(event)
    return _named(_audit_object(subject) or {}, naming[0]) if naming else set()


def scoped_audit_subject(event: str, subject: str, listed: Collection[str]) -> str:
    """The audit subject of `event`, one of `NAMING_OPS`, for a reader to whom
    `code.repos` lists `listed`: as stored, byte for byte, when it names no other
    namespace; otherwise each field that names them keeps only `listed` and the op's count
    field counts the ones left out, as `code.repo_group.list` counts a group's hidden
    members. A subject that is not a JSON object is withheld whole."""
    fields, count = NAMING_OPS[event]
    parsed = _audit_object(subject)
    if parsed is None:
        return "{}"
    hidden = _named(parsed, fields).difference(listed)
    if not hidden:
        return subject
    cut = {f: [m for m in _names(parsed, f) if m not in hidden] for f in fields if f in parsed}
    return json.dumps(parsed | cut | {count: len(hidden)}, sort_keys=True)
