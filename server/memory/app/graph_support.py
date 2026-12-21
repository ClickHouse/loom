"""Whether a namespace's graph facts are all linked to the rows that hold them, by
links that name their row's sort key.

The relink worker (`memory.app.graph_relink`) links the facts of values written before
rows were linked, and gives the links written without their row's key that key. Until
a sweep that keys links has gone past a namespace, a read of that namespace cannot
decide what a row holds from row links alone, unless every link of the namespace was
written keyed from its first one: the write path records that before the namespace's
first row link (`claim`), as its link format (`store.graph_projections`)."""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.error_summary import error_summary
from server.memory.domain.graph_relink import WORKER, Cursor, furthest
from server.memory.store import graph_projections
from server.memory.store import graph_relink as relink_store
from server.workers import status_store

log = logging.getLogger(__name__)

# Seconds one read of the worker's cursor, or of a namespace with no link format
# recorded, is trusted for.
_REFRESH_SECONDS = 30.0  # not a setting: bounds how late a namespace's switch is seen

# The furthest place a read of the worker's cursor has shown, and when it was read. Kept
# per process: it only delays a namespace's switch, and never moves back.
_seen = Cursor()
_read_at = float("-inf")
# The namespaces whose link format this process has read, and of them those recorded at
# `LINK_FORMAT`: a recorded format never changes. When a namespace with none was read.
_recorded: set[tuple[str, str]] = set()
_born_keyed: set[tuple[str, str]] = set()
_unrecorded_at: dict[tuple[str, str], float] = {}


async def applies(org: str, namespace: str) -> bool:
    """Whether a graph read of the namespace serves a fact only while a row stands
    behind it: a relink sweep that keys links has gone past it, or its links are keyed
    from its first one."""
    return await swept(org, namespace) or await born_keyed(org, namespace)


async def swept(org: str, namespace: str) -> bool:
    """Whether a relink sweep that keys links has gone past the namespace. Read from
    the worker's newest `loom.worker_status` rows, of which the furthest place counts
    (`furthest`); once true for a namespace it stays true in this process. A read that
    fails raises, and the next call reads again: a row that could not be read never
    answers as before the sweep."""
    global _seen, _read_at
    if not _seen.passed(org, namespace) and time.monotonic() - _read_at >= _REFRESH_SECONDS:
        cursor = Cursor.parse(furthest(await status_store.read_resume_cursors(WORKER)))
        _read_at = time.monotonic()
        if cursor.place() > _seen.place():
            _seen = cursor
    return _seen.passed(org, namespace)


async def born_keyed(org: str, namespace: str) -> bool:
    """Whether the namespace's recorded link format is `LINK_FORMAT`. One point read,
    whose answer is kept for good once a format is recorded and for `_REFRESH_SECONDS`
    while none is. A read that fails raises, as `swept`'s does."""
    at = (org, namespace)
    if at in _recorded:
        return at in _born_keyed
    if time.monotonic() - _unrecorded_at.get(at, float("-inf")) < _REFRESH_SECONDS:
        return False
    _note(at, await graph_projections.link_format(org, namespace))
    return at in _born_keyed


async def claim(org: str, namespace: str, *, ch: Any) -> None:
    """Record the namespace's link format before this process writes its first row link
    there: `LINK_FORMAT` when the namespace holds no link yet, `LEGACY` when it does.
    Every link this build writes carries its row's key, and no build that writes one
    without it serves beside this one, so a namespace with no link has keyed links only
    from then on. Of two first writes the first claim wins and both read its value. A
    failure records nothing: the namespace reads as before the sweep, and the next write
    claims again."""
    at = (org, namespace)
    if at in _recorded:
        return
    try:
        found = await graph_projections.link_format(org, namespace, ch=ch)
        if found is None:
            held = await relink_store.holds_links(ch, org=org, namespace=namespace)
            value = graph_projections.LEGACY if held else graph_projections.LINK_FORMAT
            found = await graph_projections.claim_link_format(org, namespace, value, ch=ch)
    except Exception as e:  # noqa: BLE001 — a projection; an unrecorded namespace reads as before the sweep
        log.warning("graph link format of %s/%s not recorded: %s", org, namespace, error_summary(e))
        return
    _note(at, found)


def _note(at: tuple[str, str], found: int | None) -> None:
    if found is None:
        _unrecorded_at[at] = time.monotonic()
        return
    _recorded.add(at)
    if found == graph_projections.LINK_FORMAT:
        _born_keyed.add(at)


def forget() -> None:
    """Drop what this process has seen (tests)."""
    global _seen, _read_at
    _seen, _read_at = Cursor(), float("-inf")
    _recorded.clear()
    _born_keyed.clear()
    _unrecorded_at.clear()
