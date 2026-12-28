"""Which source namespaces a reader of a copy's audit and ledger rows may be told, and
which of the other namespaces a label settings change's, a document move's or a
declassification's audit row names.

The audit row of `memory.copy_rule.run` is written in the destination namespace and
counts memories of the rule's source namespace, and it, the rows of
`memory.copy_rule.set`, `memory.copy_to` and `memory.cross_promote`, and the ledger
rows of those calls (`loom.agent_events.args`, which keeps a run's answer as
`out_from_namespace`) name that source, as a `skill.fork` ledger row names the
original's namespace. A reader gets the counts and the name only with the viewer role
on the source (`caller_audit_subject`, `scoped_ledger_row`, which take this module's
answer). The audit row of a label settings change names the namespaces of the default
label it changed, and a reader gets each name by the same check
(`server/identity/domain/label_settings_audit.py`), as it gets the namespace at the
other end of a document move and the label namespaces a declassification dropped
(`server/memory/domain/audit_naming.py`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from server.identity.app.restricted_access import named_namespaces
from server.identity.domain.label_settings_audit import label_namespaces
from server.memory.domain.audit_naming import other_namespaces
from server.memory.domain.copy_rules import (
    LEDGER_SOURCE_EVENTS,
    LEDGER_SOURCE_FIELDS,
    SOURCE_NAMING_EVENTS,
    unnamed_source,
)
from server.observability.event_args import DIGEST_KEY


def _audit_source(event_type: str, subject: str) -> str:
    """The source namespace a copy's audit row names, "" for any other row."""
    if event_type not in SOURCE_NAMING_EVENTS:
        return ""
    try:
        parsed = json.loads(subject)
    except ValueError:
        return ""
    source = parsed.get("from_namespace") if isinstance(parsed, dict) else None
    return source if isinstance(source, str) else ""


def audit_names(event_type: str, subject: str) -> set[str]:
    """The namespaces an audit row names that its reader is told only when it reads
    them: a copy's source, the namespaces of the default label a label settings change
    holds before and after (`label_namespaces`), and the namespace at the other end of a
    document move or the label namespaces a declassification dropped
    (`other_namespaces`); none for any other row."""
    return {
        _audit_source(event_type, subject),
        *label_namespaces(event_type, subject),
        *other_namespaces(event_type, subject),
    } - {""}


def _ledger_sources(row: Mapping[str, Any]) -> list[str]:
    args = row.get("args")
    if row.get("operation") not in LEDGER_SOURCE_EVENTS or not isinstance(args, Mapping):
        return []
    named = (args.get(name) for name in LEDGER_SOURCE_FIELDS)
    return [source for source in named if isinstance(source, str) and source]


async def readable_names(
    org: str,
    rows: Iterable[tuple[str, str]],
    *,
    op: str,
    ledger_rows: Iterable[Mapping[str, Any]] = (),
) -> frozenset[str]:
    """The namespaces the caller reads among those the audit rows of `rows` name
    (`audit_names`: a copy's source, a label settings change's label namespaces, a
    document move's other end, a declassification's dropped namespaces) and the sources
    the copy ledger rows of `ledger_rows` name. `rows` are `(event_type, subject)` pairs
    and `ledger_rows` agent_events rows of one read that `op` answers from.

    Each distinct name takes one viewer check (`named_namespaces`), and a namespace the
    caller reads leaves the restricted-access audit row such a read leaves. A check
    that cannot be made leaves its namespace out, so its name and counts are withheld.
    Rows of other events cost no check."""
    named = [
        *(name for event_type, subject in rows for name in audit_names(event_type, subject)),
        *(source for row in ledger_rows for source in _ledger_sources(row)),
    ]
    return await named_namespaces(org, named, op=op, transport="op")


def scoped_ledger_row(row: dict[str, Any], readable: frozenset[str]) -> dict[str, Any]:
    """An agent_events row as a caller reads it: a copy's names its source in its
    arguments and its answer only when the source is in `readable` (`readable_names`).
    The digest of the call's arguments (`DIGEST_KEY`) covers the source the call named,
    so it is blank beside a blank `from_namespace`, as `audit.list` blanks a row's hash
    beside a subject it cut; an answer's `out_from_namespace` is in no digest."""
    if set(_ledger_sources(row)) <= readable:
        return row
    args = unnamed_source(row["args"], LEDGER_SOURCE_FIELDS)
    if row["args"].get("from_namespace") and DIGEST_KEY in args:
        args[DIGEST_KEY] = ""
    return {**row, "args": args}
