"""The one-time step `captures_landed` of the first boot under the Postgres authority: it
refuses the boot while loom.capture_inbox holds an entry, which nothing lands or erases under
that authority (the rule "A capture answers from an inbox" in
docs/architecture/rolling-upgrades.md)."""

from __future__ import annotations

from typing import Any

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.memory.store import capture_inbox

STEP = "captures_landed"


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's one page over the ClickHouse client `ch`; `unfinished` is unused."""
    del unfinished

    async def page(_after: Any) -> mode_steps.Page:
        left = (await capture_inbox.depth(ch=ch)).entries
        if left:
            raise RuntimeError(
                f"loom.capture_inbox holds {left} captures not landed: under the Postgres "
                "authority nothing lands or erases them, so start the deployment under the "
                "ClickHouse authority until its capture sweep has landed every one "
                "(SELECT count() FROM loom.capture_inbox reads 0). An entry of an org whose "
                "work is refused lands once the org takes work again, or goes with the org's "
                "deletion"
            )
        return mode_steps.Page(None, None)

    return mode_steps.Step(page)
