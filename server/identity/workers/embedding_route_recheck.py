"""Re-verifies every org's embedding route against the deployment's vectors
(docs/architecture/embedding-routes.md#rechecks).

A route is due every `embedding_route_recheck_interval_s` and at once when the spaces its
role serves change (a queued model change's target, a content model switch's previous
model). A route whose last check failed is due a pass later, then twice as long after
each failure in a row, up to the interval: a route back up serves again soon, and one
that stays down is not sent the canaries every pass on its org's key. The check is the
save's (`embedding_route_verify.verify_spaces`), sent with the route's stored key, with no
full batch of long canaries for a space the route serves already unless a call's failure is
stored, since a call may fail on a request the size of the batch's. A check the endpoint
asks to wait, or that this process had no room to send, decides nothing: the row stays as
it is, and the route is due again a pass later, then twice as long after each such check
in a row, up to the interval, so an endpoint kept full by its org's own calls is not sent
the canaries every pass either.

A pass that serves the same spaces writes nothing, or only clears a check's last failure:
the generation stays, so the org's cached vectors stay read. A call's failure stays until a
call is answered or the route is saved, so the route reads failing while its calls fail. A
failure leaves the spaces the route still passes, stores the failure as the last error in
Loom's own words and moves the generation; the route then serves nothing in a space it
failed, which Health names (`embedding_route_failing`). The same failure again writes
nothing. A route that passes a space it did not serve gets it, the generation moving. A row
changed since it was read (a save, a clear) is left to the next pass. A held route, a key
no sealing root opens, and an org the cell takes no work from are passed over.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Final

from server.clients.embedding_route import RouteFailure
from server.core import embedding_routes, org_registry
from server.identity.app import embedding_route_verify
from server.llm import embedding_route
from server.settings import settings
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "embedding_route_recheck"

# not a setting: the worker's pass, the least wait to check a failed or busy route again
_FIRST_RETRY_S: Final = 60.0
# not a setting: past this many doublings the wait is longer than any interval
_MOST_DOUBLINGS: Final = 16
# How a check's failure begins as the route's last error, which tells it from a call's.
_CHECK_FAILED: Final = "verification failed for "

# (org, role) -> (monotonic time of its last check, the spaces it was checked for, the
# checks in a row it failed, the busy checks since its last decided one), for each route
# stored with an endpoint.
_checked: dict[tuple[str, str], tuple[float, frozenset[str], int, int]] = {}


def _due(key: tuple[str, str], wanted: frozenset[str], now: float) -> bool:
    found = _checked.get(key)
    if found is None:
        return True
    at, spaces, failures, busy = found
    wait = settings.embedding_route_recheck_interval_s
    if failures or busy:
        wait = min(wait, _FIRST_RETRY_S * 2 ** min(failures + busy - 1, _MOST_DOUBLINGS))
    return spaces != wanted or now - at >= wait


async def _wanted(role: str) -> list[embedding_route_verify.Space] | None:
    """The spaces a route of `role` serves now; None when they cannot be built (a content
    route while no content endpoint is configured), so its routes wait."""
    if role == "content" and not embedding_route_verify.content_endpoint():
        return None
    try:
        return await embedding_route_verify.spaces_to_verify(role)
    except Exception as e:  # noqa: BLE001 — one role's settings hold back its own routes alone
        log.warning("%s: the %s spaces could not be built (%s)", WORKER, role, type(e).__name__)
        return None


async def run_pass() -> int:
    """Re-verify the routes that are due; returns how many were checked."""
    with record_pass(WORKER):
        refused = await org_registry.work_refused()
        if refused is None:
            return 0
        wants: dict[str, list[embedding_route_verify.Space] | None] = {}
        checked = 0
        stored: set[tuple[str, str]] = set()
        for row in await embedding_routes.all_rows():
            role, org = str(row["role"]), str(row["org"])
            if not row["base_url"]:
                continue
            stored.add((org, role))
            if row["held"] or role not in embedding_route.ROLES:
                continue
            if not org_registry.takes_work(org, refused):
                continue
            if role not in wants:
                wants[role] = await _wanted(role)
            want = wants[role]
            if want is None:
                continue
            wanted = frozenset(s.space for s in want)
            if not _due((org, role), wanted, time.monotonic()):
                continue
            route = embedding_route.route_of_row(row)
            if route.key_lost:
                continue
            _, _, failures, busy = _checked.get((org, role), (0.0, wanted, 0, 0))
            # While a call's failure is stored, every space takes the full batch, as a save
            # does: what failed may be a request the size of a routed call's, such as one
            # an endpoint whose batch limit dropped refuses.
            light = not _call_failed(str(row["last_error"]))
            try:
                spaces, why = await embedding_route_verify.verify_spaces(route, want, recheck=light)
            except RouteFailure as failure:
                # Busy: the endpoint asked to wait, or this process had no room to send.
                log.info("%s: org %s (%s) waits: %s", WORKER, org, role, failure.why)
                _checked[org, role] = (time.monotonic(), wanted, failures, busy + 1)
                continue
            failures = failures + 1 if why else 0
            _checked[org, role] = (time.monotonic(), wanted, failures, 0)
            await _keep(row, spaces, why)
            checked += 1
        for gone in _checked.keys() - stored:
            del _checked[gone]
        return checked


def _call_failed(last_error: str) -> bool:
    """Whether `last_error` is a call's failure, not a check's: an answered call clears it
    (`embedding_route.answered`), and a save does, never a check that passes."""
    return bool(last_error) and not last_error.startswith(_CHECK_FAILED)


async def _keep(read: dict[str, Any], spaces: list[dict[str, Any]], why: str) -> None:
    """Store what a check found on the route's row, unless the row changed since `read`."""
    from server.auth.grant_claims import embedding_route_change

    org, role = str(read["org"]), str(read["role"])
    async with embedding_route_change(org):
        row = await embedding_routes.get(org, role)
        if row is None or (row["base_url"], row["generation"]) != (
            read["base_url"],
            read["generation"],
        ):
            return
        old = {s.get("space") for s in embedding_route.spaces_of(str(row["spaces"]))}
        kept = {str(s["space"]) for s in spaces}
        if why:
            error = _CHECK_FAILED + why
        else:
            # A pass clears the last check's failure and keeps a call's.
            error = str(row["last_error"]) if _call_failed(str(row["last_error"])) else ""
        if kept == old and row["last_error"] == error:
            return  # as the last check left it
        if kept == old and not why:
            # Passed again: the generation stays, so the org's cached vectors stay read.
            await embedding_routes.write({**row, "last_error": error})
        else:
            if why:
                log.warning("%s: the route of org %s (%s) failed: %s", WORKER, org, role, why)
            # A failure moves the generation whatever passed: the endpoint may have changed
            # since the vectors cached under the old one were made.
            await embedding_routes.write(
                {
                    **row,
                    "spaces": embedding_route.spaces_json(spaces),
                    "generation": int(row["generation"]) + 1,
                    "last_error": error,
                }
            )
    embedding_route.note_change()
