"""Which run a call acts on: the run its `run_id` names, in the call's namespace.

A run id is an address: a run that is absent, outside the caller's read scope, or one of
the server's own (an MCP session's, a curator's) answers as missing, with one message,
so an answer never confirms that a run the caller cannot reach exists.
"""

from __future__ import annotations

from server.core.ch import get_client, sequential_reads
from server.core.errors import NotFoundError
from server.tasks.app.run import _run_in_scope
from server.tasks.domain.session_runs import is_reserved_run_id
from server.tasks.store import run_state as state_store
from server.tasks.store import runs as runs_store
from server.tasks.store.rows import RunLedgerRow

# The answer for a named run the caller cannot reach, whatever the reason.
NO_RUN = "No run you can read has this id"


def refuse_reserved(run_id: str) -> None:
    """NotFoundError for an id the server reserves (an MCP session's run, a curator's),
    which no caller addresses: the refusal reads nothing."""
    if is_reserved_run_id(run_id):
        raise NotFoundError(NO_RUN, run_id=run_id)


async def resolve_run(org: str, namespace: str, run_id: str) -> RunLedgerRow:
    """The `agent_runs` row of the run `run_id` (cleaned) names in `namespace`, which the
    transport gated, read with sequential consistency. NotFoundError for a run the
    caller cannot reach. A reserved id is refused here too, so no caller reaches one
    through the resolver; a handler that reads beside it refuses first as well."""
    refuse_reserved(run_id)
    # Sequential: a run begun a moment ago, on another replica, is found.
    with sequential_reads():
        row = await runs_store.fetch_run(get_client(), org, namespace, run_id)
    if row is None or not _run_in_scope(row):
        raise NotFoundError(NO_RUN, run_id=run_id)
    return row


async def run_person(org: str, namespace: str, run_id: str) -> str:
    """The principal of the run `run_id` names in `namespace`: the `actor` its live-state
    row holds (folded, as `label_actor` stamps it), '' for a run with no such row, which
    vouches for no one. Read with sequential consistency, so a run begun a moment ago on
    another replica is found."""
    if is_reserved_run_id(run_id):
        return ""
    with sequential_reads():
        row = await state_store.fetch_state(get_client(), org, namespace, run_id)
    return str(row.get("actor") or "") if row else ""
