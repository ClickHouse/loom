"""Which erasure rows of `loom.audit_log` filed under `-` a reader with hidden namespaces
may see: an erasure that spans namespaces files its rows there, with its namespaces in
the subject, so the column filter every reader applies never reaches them."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.ch_params import has_one_of

# The rows a saga writes, each under its erasure id as `request_id`. `erasure.started`
# comes first, and its subject's `scope_value` names the saga's namespaces.
SAGA_EVENTS = (
    "erasure.started",
    "erasure.completed",
    "erasure.failed",
    "erasure.recovered",
    "erasure.abandoned",
)
_STARTED_NAMES = (
    "JSONExtract(JSONExtractString(subject, 'scope_value'), 'namespaces', 'Array(String)')"
)
# A speaker request's own row keeps its scope's summary under `scope`; a speaker preview's
# row names its namespaces at the top.
_REQUEST_NAMES = "JSONExtract(JSONExtractString(subject, 'scope'), 'namespaces', 'Array(String)')"
_PREVIEW_NAMES = "JSONExtract(subject, 'namespaces', 'Array(String)')"


def erasure_rows_shown(org: str, hidden: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """An AND term over `loom.audit_log`, and its parameters, that leaves out each erasure
    row under `-` that would name a namespace in `hidden` to its reader, as `erasure.list`
    leaves out the saga: a saga's row unless the `erasure.started` row of its erasure id
    names none of them, a speaker request's or a speaker preview's row by the namespaces
    its own subject names, and every other erasure row under `-`, which names nothing the
    term can decide on. Empty when nothing is hidden; `["*"]`, a hidden set that could not
    be read, leaves out every erasure row under `-`."""
    if not hidden:
        return "", {}
    under_dash = "namespace = '-' AND startsWith(event_type, 'erasure.')"
    if "*" in hidden:
        return f" AND NOT ({under_dash})", {}
    # The three terms read the one set of parameters.
    started, params = has_one_of(_STARTED_NAMES, hidden, "erasure_hidden")
    request, _ = has_one_of(_REQUEST_NAMES, hidden, "erasure_hidden")
    preview, _ = has_one_of(_PREVIEW_NAMES, hidden, "erasure_hidden")
    shown = (
        "(event_type IN {erasure_saga_events:Array(String)} AND request_id IN ("
        "SELECT request_id FROM loom.audit_log WHERE org = {erasure_org:String}"
        f" AND namespace = '-' AND event_type = 'erasure.started' AND NOT {started}))"
        " OR (event_type = 'erasure.request'"
        f" AND JSONExtractString(subject, 'scope_type') = 'speaker' AND NOT {request})"
        f" OR (event_type = 'erasure.speaker_preview' AND NOT {preview})"
    )
    bound: dict[str, Any] = {**params, "erasure_org": org, "erasure_saga_events": list(SAGA_EVENTS)}
    return f" AND NOT ({under_dash} AND NOT ({shown}))", bound


__all__ = ["SAGA_EVENTS", "erasure_rows_shown"]
