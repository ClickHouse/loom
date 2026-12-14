"""Rewrites the router's email-to-org index daily for each org this cell holds
(`server/identity/app/identity_reindex.py`). Runs only on a cell with a router
(LOOM_CELL, LOOM_CELL_ROUTER_URL). Each org's pass is idempotent, so two
overlapping passes write nothing wrong; an org whose pass fails is left to the next day's
and the others go on."""

from __future__ import annotations

import logging

from server.auth import identity_index
from server.core import org_registry
from server.core.ch import set_query_tag
from server.core.errors import LoomServerError
from server.identity.app import identity_reindex
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "identity_index_reconcile"


async def run_pass() -> int:
    """The orgs reconciled."""
    if not identity_index.on():
        return 0
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        refused = await org_registry.work_refused()
        done = failed = 0
        if refused is not None:
            for org in await identity_reindex.cell_orgs():
                if not org_registry.takes_work(org, refused):
                    continue
                try:
                    await identity_reindex.reconcile_org(org)
                    done += 1
                except LoomServerError as e:
                    failed += 1
                    log.warning("identity index: org %s not reconciled: %s", org, e.code)
        rec.outcome = {"reconciled": done, "failed": failed}
    return done
