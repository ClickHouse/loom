"""Which source namespaces a reader of copy audit rows may be told.

The audit row of `memory.copy_rule.run` is written in the destination namespace and
counts memories of the rule's source namespace, and it, the row of
`memory.copy_rule.set` and the row of `memory.copy_to` name that source. A reader of
the audit trail gets the counts and the name only with the viewer role on the source
(`caller_audit_subject`, which takes this module's answer).
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from server.identity.app.restricted_access import named_namespaces
from server.memory.domain.copy_rules import SOURCE_NAMING_EVENTS


async def readable_sources(org: str, rows: Iterable[tuple[str, str]], *, op: str) -> frozenset[str]:
    """The source namespaces, among those the copy audit rows of `rows` name, that the
    caller reads. `rows` are `(event_type, subject)` pairs of one answer of `op`.

    Each distinct source takes one viewer check (`named_namespaces`), and a source the
    caller reads leaves the restricted-access audit row such a read leaves. A check
    that cannot be made leaves its source out, so its name and counts are withheld.
    Rows of other events cost no check."""
    sources: set[str] = set()
    for event_type, subject in rows:
        if event_type not in SOURCE_NAMING_EVENTS:
            continue
        try:
            parsed = json.loads(subject)
        except ValueError:
            continue
        source = parsed.get("from_namespace") if isinstance(parsed, dict) else None
        if isinstance(source, str) and source:
            sources.add(source)
    return await named_namespaces(org, sources, op=op, transport="op")
