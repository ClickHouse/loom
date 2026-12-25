"""The one-time step `heads_copied:working_memory` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`): it copies the live blocks of
ClickHouse's loom.working_memory into Postgres (`server/memory/store/pg_working_memory.py`),
each with its version and its label, and keeps the ClickHouse rows. Why it keeps them and
which erasures' blocks it leaves out: docs/architecture/storage-layout.md, "How a table
moves". A block stored in a namespace's derived shadow is left out with the namespace's.

A tombstone is not copied: no Postgres reader needs the text it keeps. A block whose key
Postgres cannot store is left out, since no request under the Postgres authority can
address it. So is a block whose label entries or removal entries Postgres cannot store,
which the copy's statement refuses: the block cannot be copied with the label ClickHouse
holds, and a block copied without its removal entries would reach the readers those entries
exclude. A text Postgres cannot store is copied with U+FFFD in its place: the block's, and
the name of the run it was derived in, which decides no read.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from server.core import boot_copies, label_scope, mode_steps, naming, pg
from server.erasure.domain.scopes import Unfinished
from server.memory.api.models_working_memory import DEFAULT_CHAR_LIMIT, MAX_CHAR_LIMIT
from server.memory.store import pg_working_memory

log = logging.getLogger("loom.memory.working_memory_boot")

# The texts copied with U+FFFD for what Postgres cannot store: none decides a read.
_MENDED: Final = ("content", "derived_from_run")


def _copied(row: dict[str, Any]) -> dict[str, Any]:
    # 0 reads as the default, as get does; above MAX_CHAR_LIMIT is capped.
    limit = int(row["char_limit"]) or DEFAULT_CHAR_LIMIT
    return {
        **row,
        **{c: boot_copies.storable_text(str(row[c])) for c in _MENDED},
        "char_limit": min(limit, MAX_CHAR_LIMIT),
        # A block copied at version 0, the placeholder's (`pg_working_memory`), would read
        # as missing.
        "version": max(int(row["version"]), 1),
    }


def _erased(unfinished: Unfinished, row: dict[str, Any]) -> bool:
    """Whether an unfinished erasure reaches the block: a shadow's block is in the scope of
    its namespace's erasure, which deletes the shadow's rows too."""
    org, namespace, user_id = row["org"], row["namespace"], row["user_id"]
    return unfinished.covers(org, namespace, user_id) or unfinished.covers(
        org, naming.target_of(namespace), user_id
    )


def _label_storable(row: dict[str, Any]) -> bool:
    """Whether Postgres can store the entries of the block's label that decide who reads it."""
    label = label_scope.carried(row)
    return not pg.unstorable([label["input_namespaces"], label["reach_removed"]])


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step, refused while the erasure ledger holds a namespace list it cannot read or a
    scope type it does not know: left out, that org's blocks would be hidden for good. The
    boot makes every open step before it runs one, so no step has acted yet. A session scope
    it cannot read reaches no block, nor does any speaker scope (`Unfinished`)."""
    unfinished.refuse_unread()

    async def page(after: Any) -> mode_steps.Page:
        rows, last = await boot_copies.walk(
            ch,
            "loom.working_memory",
            pg_working_memory.KEY,
            pg_working_memory.COLUMNS,
            after,
            partition=("org", "namespace"),
            live="tombstoned_at IS NULL",
        )
        kept = [r for r in rows if not _erased(unfinished, r)]
        storable = [
            r
            for r in kept
            if not pg_working_memory.unstorable_key(r, r["block_key"]) and _label_storable(r)
        ]
        if len(storable) < len(kept):
            log.warning(
                "working-memory copy: %d block(s) whose key, label entries or removal entries "
                "Postgres cannot store left out",
                len(kept) - len(storable),
            )
        if replaced := sum(1 for r in storable if pg.unstorable([str(r[c]) for c in _MENDED])):
            log.warning(
                "working-memory copy: %d block(s) copied with U+FFFD for text Postgres "
                "cannot store",
                replaced,
            )
        copied = [_copied(r) for r in storable]

        async def insert(conn: Any) -> int:
            return await pg_working_memory.copy(conn, copied)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)
