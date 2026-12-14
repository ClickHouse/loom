"""Which run a call acts on: the `run_id` it names, else the run its `X-Loom-Run-Id` header
claims.

A named run is an address: absent, outside the caller's read scope, or one of the
server's own (an MCP session's, a curator's) answers as missing. A claim is not an
address: it holds only for a run active in the caller's namespace, and anything else
answers `RUN_REQUIRED`, so a header can neither probe for a run nor reach a closed one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NoReturn

from server.core.ch import get_client, sequential_reads
from server.core.errors import NotFoundError, RunRequiredError
from server.observability.run_context import claimed_run, clean_run_id
from server.tasks.app.run import _run_in_scope
from server.tasks.domain.session_runs import is_curator_run_id, is_session_run_id
from server.tasks.store import runs as runs_store
from server.tasks.store.rows import RunLedgerRow

# The answer for a named run the caller cannot reach, whatever the reason.
NO_RUN = "No run you can read has this id"


@dataclass(frozen=True, slots=True)
class ResolvedRun:
    namespace: str
    run_id: str
    row: RunLedgerRow  # the agent_runs row, read with sequential consistency
    claimed: bool  # True when it came from X-Loom-Run-Id


def requested_run_id(explicit: str) -> str:
    """The run a call names: its cleaned run_id, else the X-Loom-Run-Id claim ('' for
    none)."""
    return clean_run_id(explicit) or claimed_run()


async def resolve_run(org: str, namespace: str, explicit: str) -> ResolvedRun:
    """The run a call acts on, in `namespace` (which the transport gated). NotFoundError
    for a named run the caller cannot reach; RunRequiredError when no run is named and
    the claim names no active run here."""
    claimed = not clean_run_id(explicit)
    run_id = requested_run_id(explicit)
    if not run_id:
        raise RunRequiredError("pass run_id")
    if is_session_run_id(run_id) or is_curator_run_id(run_id):
        _missing_or_required(claimed, run_id)
    # Sequential: a run begun a moment ago, on another replica, is found.
    with sequential_reads():
        row = await runs_store.fetch_run(get_client(), org, namespace, run_id)
    if row is None or not _run_in_scope(row):
        _missing_or_required(claimed, run_id)
    if claimed and row.get("status") != "active":
        raise RunRequiredError("pass run_id")
    return ResolvedRun(namespace, run_id, row, claimed)


def _missing_or_required(claimed: bool, run_id: str) -> NoReturn:
    if claimed:
        raise RunRequiredError("pass run_id")
    raise NotFoundError(NO_RUN, run_id=run_id)
