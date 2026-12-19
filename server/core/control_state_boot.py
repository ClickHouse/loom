"""The one-time step `control_state_copied` (`boot.MODE_STEPS`): the first boot under the
Postgres authority copies the documents of the KeeperMap `loom.control_state` into the
Postgres table of the same name, and leaves the KeeperMap rows as they are.

A document keeps its `key`, `rev`, `by`, `gen` and `body`: a branch built from a base keeps
the seed its chunk ids are computed with, and an unfinished build goes on from its phase. A
key Postgres already holds is kept, so the copy can run again. The documents of an erasure
not completed are copied too: its step that deletes them has not run, and deletes them in
Postgres when it does.
"""

from __future__ import annotations

from typing import Any

from server.core import mode_steps
from server.core.control_state import KeeperControlState, _body_text

STEP = "control_state_copied"
_INSERT = (
    "INSERT INTO loom.control_state (key, rev, by, gen, body) "
    "VALUES ($1, $2, $3, $4, $5::text::jsonb) ON CONFLICT (key) DO NOTHING"
)


def mode_step(ch: Any) -> mode_steps.Step:
    """The step's one page over the ClickHouse client `ch`: every document, in the page's
    transaction."""

    async def page(_after: Any) -> mode_steps.Page:
        docs = await KeeperControlState(ch).read_prefix("")
        args = [(d.key, d.rev, d.by, d.gen, _body_text(d.body)) for d in docs]

        async def insert(conn: Any) -> int:
            await conn.executemany(_INSERT, args)
            return len(args)

        return mode_steps.Page(insert if args else None, None)

    return mode_steps.Step(page)
