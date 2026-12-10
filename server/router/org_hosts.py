"""The router's placement set for org hosts (docs/architecture/cells.md, "Org hosts"): every
routable org and the cell it is placed on, held in memory so a request for `<org>.<suffix>`
reads no directory, whatever label it names.

The set is loaded from the org feed (router migration 006) at seq 0 and then follows the
feed past its cursor with the routing table's refresh. An org is routable while it has a
directory row that is neither deleted nor legacy; any other feed entry drops it. A failed
read keeps the last set, so a stale set costs one org's availability for a refresh window,
never isolation: the cell admits an org host only for an org it serves.
"""

from __future__ import annotations

import sys

from server.router import directory

PAGE = 10_000  # not a setting: feed entries per read
DELETED = "deleted"


class Placements:
    def __init__(self) -> None:
        self.cells: dict[str, str] = {}  # org -> cell, routable orgs only
        self.cursor = 0  # the feed's seq this set has read up to
        self.loaded_at: float | None = None  # the last refresh that read the feed's end

    async def refresh(self, now: float) -> None:
        """Read the feed past the cursor, or from seq 0 into a new set before the first
        load and when the feed's top is below the cursor (a directory restored from an
        earlier backup). Raises DirectoryUnavailable, keeping what it has read."""
        # After a load, pages apply to the live set and each one read counts; a load
        # from seq 0 builds a new set and replaces the old one only once it is whole.
        in_place = self.loaded_at is not None
        cells, cursor = (self.cells, self.cursor) if in_place else ({}, 0)
        top, rows = await directory.org_feed(cursor, PAGE)
        if top < cursor:
            in_place, cells, cursor = False, {}, 0
            top, rows = await directory.org_feed(0, PAGE, top)
        while True:
            for row in rows:
                if row["state"] is None or row["state"] == DELETED or row["legacy_name"]:
                    cells.pop(row["org"], None)
                else:
                    # One string per cell name, however many orgs it holds.
                    cells[row["org"]] = sys.intern(row["cell"])
            if rows:
                cursor = rows[-1]["seq"]
            if in_place:
                self.cursor = cursor
            if len(rows) < PAGE:
                break
            _, rows = await directory.org_feed(cursor, PAGE, top)
        self.cells, self.cursor, self.loaded_at = cells, max(cursor, top), now
