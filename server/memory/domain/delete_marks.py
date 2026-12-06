"""The `source_trace` values only the server writes.

memory.delete_version stamps the version it removed on its tombstone. A write the
version check could not see lands above such a tombstone whether it came before or after
the delete (server/memory/app/write_fence.py), so the write fence tells this tombstone
from a plain memory.delete's by it. Every other version drops the marker when it carries
a row's trace forward.

A copy rule's run stamps the rule and the revision that proposed a copy
(`copy_rule:<rule_id>@<revision>`). The row keeps it through every version that keeps
the run's text and carries the row's trace, an accepted one included. A version that
holds another text, a copy of the row in another namespace and a restored row drop it
(`copied_trace`): only a rule's own run says a rule wrote a row's text.

No caller may write either prefix.
"""

from __future__ import annotations

DELETE_VERSION_TRACE = "memory.delete_version:"
COPY_RULE_TRACE = "copy_rule:"


def delete_version_trace(version: int) -> str:
    """The trace of the tombstone memory.delete_version writes over `version`."""
    return f"{DELETE_VERSION_TRACE}{int(version)}"


def copy_rule_trace(rule_id: str, revision: int | None = None) -> str:
    """The trace of a copy that `revision` of the rule `rule_id` proposed; without a
    revision, the prefix every revision's copies share."""
    return f"{COPY_RULE_TRACE}{rule_id}@" + ("" if revision is None else str(int(revision)))


def copy_rule_of(trace: str | None) -> str:
    """The `<rule_id>@<revision>` a copy rule's run stamped as `trace`; "" for any other
    trace."""
    trace = trace or ""
    return trace.removeprefix(COPY_RULE_TRACE) if trace.startswith(COPY_RULE_TRACE) else ""


def caller_trace(trace: str) -> str:
    """`trace` when a caller may store it as a `source_trace`; raises otherwise."""
    for reserved in (DELETE_VERSION_TRACE, COPY_RULE_TRACE):
        if trace.startswith(reserved):
            raise ValueError(f"`source_trace` may not start with {reserved!r}")
    return trace


def carried_trace(trace: str | None) -> str:
    """A row's `source_trace` as a new version of the row carries it: the marker stays on
    memory.delete_version's own tombstone."""
    trace = trace or ""
    return "" if trace.startswith(DELETE_VERSION_TRACE) else trace


def copied_trace(trace: str | None) -> str:
    """A row's `source_trace` as a row no rule's run wrote carries it: a copy of the row
    in another namespace, a revision that holds another text, a restored row. Neither
    marker, so none of them claims the rule."""
    trace = carried_trace(trace)
    return "" if trace.startswith(COPY_RULE_TRACE) else trace
