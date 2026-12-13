"""The document anchor follow pass checks each trunk whose head moved or whose anchors a
write changed, and marks the sections whose code changed
(`server.knowledge.app.anchor_pass`).

The same module runs the second registry row, the reconcile pass (`run_reconcile_pass`,
`server.knowledge.app.anchor_reconcile`), so a reconcile backlog never delays the
follow."""

from __future__ import annotations

import logging
import time
from typing import Any

from server.settings import settings
from server.workers.status import log_pass_errors, record_pass

log = logging.getLogger(__name__)

RECONCILE_PASS_S = 300.0  # not a setting: the reconcile pass's budget


async def run_pass() -> dict[str, Any]:
    """The follow pass: every repository with work, oldest lag first, until 0.9 of
    code_doc_anchors_max_pass_seconds, so it ends before the supervisor's cut."""
    from server.code.app import memory_links as code
    from server.code.domain.index.repos import derived_once
    from server.knowledge.app import anchor_pass

    until = time.monotonic() + 0.9 * float(settings.code_doc_anchors_max_pass_seconds)
    result = anchor_pass.AnchorPassResult()
    with record_pass("code_doc_anchors") as rec, derived_once():
        await code.refresh_repos()
        await anchor_pass.follow_all(result, until=until)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "code_doc_anchors", result.errors)
    return result.as_dict()


async def run_reconcile_pass() -> dict[str, Any]:
    """The document anchor reconcile pass re-parses the documents whose parse record is
    behind them, a page of each org with documents a turn, until each org's cycle ends or
    0.9 of its budget."""
    from server.knowledge.app import anchor_pass, anchor_reconcile

    until = time.monotonic() + 0.9 * RECONCILE_PASS_S
    result = anchor_pass.AnchorPassResult()
    with record_pass("code_doc_anchors_reconcile") as rec:
        await anchor_reconcile.reconcile(result, until=until)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "code_doc_anchors_reconcile", result.errors)
    return result.as_dict()
