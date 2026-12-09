"""org_directory_sync — a cell's copy of its orgs' rows in the router's org directory
(docs/architecture/cells.md, "The org directory"). With LOOM_CELL unset a pass does
nothing.

A pass reads the directory's feed of this cell's orgs past the seq it applied and, a page
at a time, writes each listed org's directory row into loom.orgs, with its loom.tenancy row
and the feed position the answer names (`cursor`), in one transaction (`org_replica.apply`),
so a killed pass resumes at the next entry and skips none. An entry for a placement with
no directory row writes nothing. A row lands only above the version the cell holds, so two
overlapping passes never move a row back.

Each answer names the cell's mutation generation, which a directory restore and a control
claim change. When it differs from the one stored, the pass reads again from seq 0 and
compares versions: a row this cell holds above the directory's is one the restore rewound,
and is posted back (the carry) before the page is applied. At the feed's end, while the
directory has not recorded this cell as reconciled under its generation, the pass posts
`reconciled`; until then the directory writes no row of this cell's orgs.
"""

from __future__ import annotations

import logging
from typing import Any

from server.auth import tenancy
from server.core.ch import set_query_tag
from server.core.errors import NotFoundError, PreconditionFailedError
from server.identity.store import org_replica
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "org_directory_sync"
FEED_PAGES = 20  # not a setting: feed pages one pass reads, 20,000 entries


async def ask(what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
    """One org directory route of this cell, with its router credential."""
    return await tenancy.ask_router(
        "*", what, method, f"/cells/v1/cells/{settings.cell}/orgs{path}", **kw
    )


async def sync(cell: str) -> int:
    """Apply the feed past the stored position; the rows written or carried."""
    stored_generation, seq = await org_replica.sync_state(cell)
    generation = stored_generation
    applied = 0
    for _ in range(FEED_PAGES):
        answer = await ask("org feed read", "GET", "/changes", params={"after": str(seq)})
        current = str(answer["generation"])
        if current != generation:
            # A restore or a claim since: read every entry again under the new generation.
            generation = current
            if seq:
                seq = 0
                continue
        changes = answer["changes"]
        rows = [org_replica.stored(c["row"]) for c in changes if c["row"] is not None]
        local = await org_replica.local_rows([r["org"] for r in rows])
        for row in rows:
            mine = local.get(row["org"])
            if mine is not None and mine["version"] > row["version"]:
                await _carry(mine)
        last = int(answer["cursor"])
        if last != seq or generation != stored_generation:
            await org_replica.apply(cell, current, last, rows)
            stored_generation = generation
        applied, seq = applied + len(rows), last
        if not answer["more"]:
            if not answer["reconciled"]:
                await ask("org reconciled", "POST", "/reconciled", json={"generation": current})
                log.info("org directory: cell %s reconciled", cell)
            break
    return applied


async def _carry(row: dict[str, Any]) -> None:
    """Post back a row a directory restore rewound. A refusal (no placement in the restored
    directory, which `loom doctor` names, or a directory row as new) leaves the directory's
    row; an unreachable router fails the pass before the page is applied."""
    try:
        await ask("org carry", "POST", "/carry", json=row)
    except (NotFoundError, PreconditionFailedError) as e:
        log.warning("org directory: carry of org %r refused: %s", row["org"], e)


async def run_pass() -> int:
    """Rows applied."""
    if not settings.cell:
        pass_context.mark_idle()
        return 0
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        applied = await sync(settings.cell)
        rec.outcome = {"applied": applied}
    if not applied:
        pass_context.mark_idle()
    return applied
