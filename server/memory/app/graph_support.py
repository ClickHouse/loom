"""Whether a namespace's graph facts are all linked to the rows that hold them, by
links that name their row's sort key, and whether the current request reads a
namespace's graph at all.

The relink worker (`memory.app.graph_relink`) links the facts of values written before
rows were linked, and gives the links written without their row's key that key. Until
a sweep that keys links has gone past a namespace, a read of that namespace cannot
decide what a row holds from row links alone.

No graph read tests a row's removals, and the graph keeps the entities, names and edges
a build that does not run migration 420 projected from rows that carry them, so a request
whose label scope leaves out rows of a namespace reads none of its graph (`withheld`)."""

from __future__ import annotations

import time
from collections.abc import Iterable

from server.core import label_scope
from server.core.ch import uncounted_in_request
from server.memory.domain.graph_relink import WORKER, Cursor, furthest
from server.workers import status_store

# Seconds one read of the worker's cursor is trusted for.
_REFRESH_SECONDS = 30.0  # not a setting: bounds how late a namespace's switch is seen

# The furthest place a read of the worker's cursor has shown, and when it was read. Kept
# per process: it only delays a namespace's switch, and never moves back.
_seen = Cursor()
_read_at = float("-inf")


async def applies(org: str, namespace: str) -> bool:
    """Whether a relink sweep that keys links has gone past the namespace. Read from
    the worker's newest `loom.worker_status` rows, of which the furthest place counts
    (`furthest`); once true for a namespace it stays true in this process. A read that
    fails raises, and the next call reads again: a row that could not be read never
    answers as before the sweep. The worker's rows are the deployment's, so their read is
    the request's private work (`ch.uncounted_in_request`)."""
    global _seen, _read_at
    if not _seen.passed(org, namespace) and time.monotonic() - _read_at >= _REFRESH_SECONDS:
        with uncounted_in_request():
            cursors = await status_store.read_resume_cursors(WORKER)
        cursor = Cursor.parse(furthest(cursors))
        _read_at = time.monotonic()
        if cursor.place() > _seen.place():
            _seen = cursor
    return _seen.passed(org, namespace)


async def withheld(org: str, namespaces: Iterable[str]) -> frozenset[str]:
    """Those of `namespaces` whose entity graph the current request reads none of: the ones
    whose rows its label scope leaves out (`LabelScope.leaves_out`: a removal of the
    namespace lapsed for it, or the removals could not be read). Such a request is served
    no fact, edge, entity, name, alias or community of them, whatever rows back it
    (docs/architecture/labels.md, "Derived rows"). None for a worker or with auth off,
    which hide no row."""
    names = sorted(set(namespaces))
    if not names:
        return frozenset()
    scope = await label_scope.scope(org, names)
    return frozenset(ns for ns in names if scope.leaves_out(ns))


def forget() -> None:
    """Drop what this process has seen (tests)."""
    global _seen, _read_at
    _seen, _read_at = Cursor(), float("-inf")
