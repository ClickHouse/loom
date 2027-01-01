"""What a read of the run ledger shows of a row to its caller.

A coding plugin's close sends `metadata.store_writes`: how many times the agent saved
to Loom (`loom`), how many native memory files it edited (`native`), and how many
native files the client wrote itself (`harness`), each a count or null when the
plugin could not know it. The close keeps them in that shape and stamps the caller
as their `owner`; a read shows them to that person and to the namespace's admins
only, as one person's habits are theirs and their admins' to see.

A curator pass's row records what the worker did over every row of the namespace, so
`run.get` and `run.list` show its figures only to a caller whose label scope keeps
every row there (`curator.pass_figures_served`), as `curator.status` does.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.auth.authz import check_authorized
from server.auth.context import current_auth
from server.auth.fail_closed import note_answered_unverified
from server.code.domain.clients import PLUGIN_HOOK_CLIENTS
from server.core import label_scope, request_work
from server.memory.app.provenance import session_owner
from server.memory.domain import curator as codes
from server.memory.domain.fact_scope import person_tag
from server.operations.base import Role
from server.tasks.api.models_run import RunRow
from server.tasks.domain.session_runs import is_pass_run_id

log = logging.getLogger(__name__)

STORE_WRITES: Final = "store_writes"
_COUNTS: Final = ("loom", "native", "harness")
_COUNT_MAX: Final = 10_000  # not a setting: the plugins clamp each count to it


def _count(value: Any) -> int | None:
    """`value` when it is a count in bounds; null (not known) otherwise."""
    return value if type(value) is int and 0 <= value <= _COUNT_MAX else None


def stamp_store_writes(meta: dict[str, Any], incoming: Mapping[str, Any], org: str) -> None:
    """Set `meta`'s store-write counts from the close's metadata `incoming`: its client
    and three counts, each out-of-shape count as null, owned by the caller. Counts of
    another client, or no object, are dropped; a close that sends none keeps the stored
    ones."""
    if STORE_WRITES not in incoming:
        return
    sent = incoming[STORE_WRITES]
    # A client that is not a string is no client: a list or an object cannot be hashed.
    client = sent.get("client") if isinstance(sent, Mapping) else None
    if not isinstance(client, str) or client not in PLUGIN_HOOK_CLIENTS:
        meta.pop(STORE_WRITES, None)
        return
    meta[STORE_WRITES] = {
        "client": client,
        **{name: _count(sent.get(name)) for name in _COUNTS},
        "owner": person_tag(org, session_owner()),
    }


def _owned(run: RunRow, owner: str) -> bool:
    stored = run.metadata[STORE_WRITES]
    return isinstance(stored, Mapping) and stored.get("owner") == owner


async def _namespace_admin(org: str, namespace: str) -> bool:
    try:
        await check_authorized(current_auth(), Role.ADMIN, org=org, namespace=namespace)
    except Exception:  # noqa: BLE001 — a failed admin check hides the counts
        return False
    return True


async def hide_store_writes(runs: list[RunRow], org: str, namespace: str) -> None:
    """Drop the store-write counts of `runs`, read from `(org, namespace)`, that the
    caller neither owns nor administers. Counts with no owner (stored by a build that
    did not stamp them) are an admin's to see."""
    mine = person_tag(org, session_owner())
    foreign = [run for run in runs if STORE_WRITES in run.metadata and not _owned(run, mine)]
    if not foreign or await _namespace_admin(org, namespace):
        return
    for run in foreign:
        run.metadata.pop(STORE_WRITES, None)


async def decide_pass_figures(org: str, namespace: str) -> bool:
    """Whether the caller is served the figures of a curator pass's row of `(org,
    namespace)` (`curator.pass_figures_served`), decided by its label state alone, before
    the ledger is read, with the request's store figures held back by the same decision.
    A label scope that cannot be loaded serves none, and marks the answer the server's.
    A caller served none has them held back (`request_work.withhold_store_parts`): the
    bytes the ledger read takes grow with the pass row's metadata, its questions and its
    opinions' proposal ids. A caller served them has them held back where the org may
    hold a labelled row (`request_work.withhold_store_parts_in`): a request row sorts
    beside the passes, and the read takes its metadata, the proposals its filer chose,
    before it drops the row."""
    try:
        scope = await label_scope.scope(org, [namespace])
    except Exception as e:  # noqa: BLE001 — an unread label state withholds the figures
        log.warning("run ledger: label scope of %s unread: %s", namespace, e)
        note_answered_unverified()
        served = False
    else:
        served = codes.pass_figures_served(scope, namespace)
    if served:
        await request_work.withhold_store_parts_in(org)
    else:
        request_work.withhold_store_parts()
    return served


def withhold_pass_figures(runs: Sequence[RunRow]) -> None:
    """Withhold the figures of each curator pass among `runs`, by its id's shape, for a
    caller `decide_pass_figures` answers False for: when the pass closed and how long it
    ran, and every key of its metadata but those `curator.PASS_KEPT_METADATA` names, the
    row then marked `counts_withheld`. Its agent and goal, the same on every pass, stay,
    and its id, start, status and mode, as `curator.status` serves them. A pass starts
    once the tick's earlier requests and passes finish, and its status turns from
    `active` when it closes, so a caller reads from the start how long that earlier work
    took, and by polling the status when the pass closed, to within the poll's
    interval."""
    for run in runs:
        if not is_pass_run_id(run.run_id):
            continue
        run.completed_at, run.duration_ms = "", 0
        kept = codes.PASS_KEPT_METADATA
        run.metadata = {k: v for k, v in run.metadata.items() if k in kept}
        run.counts_withheld = True
