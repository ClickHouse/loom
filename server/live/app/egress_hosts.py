"""The hosts the outbound host check lists for an org's live calls: those of the org's
live sources whose spec is approved, read from the registrations and never written to
`outbound_hosts_allowlist`, which is the operator's.

Every server and workers process reads them (`refresh`) when it starts and every 30 s
after, and an approval lists its source's hosts on the process that made it at once
(`note_approved`), so every other process lists a newly approved host within 30 s and a
removed source's hosts leave at the next read. Until the first read succeeds none of them
is listed. Only `registrations.vet`, the vetting of a live source's host, asks the check
with its org, so no other client and no other org reaches them.

`pending_hosts` is what a spec answer lists: the source's hosts that approving it would
add, read against the check as it is when the answer is made.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from server.core import hosts
from server.core.ch import set_query_tag
from server.live.app import registrations
from server.live.domain.model import SourceRow

log = logging.getLogger(__name__)

# not a setting: the time the docs give every process to list a newly approved host
REFRESH_S: Final = 30.0


async def refresh(ch: Any = None) -> None:
    """Read every org's approved hosts into the check. A failed read keeps the hosts the
    last one found."""
    try:
        found = await registrations.approved_hosts(ch)
    except Exception as e:  # noqa: BLE001 — a failed read keeps the last hosts read
        log.warning("live: the approved hosts were not read: %s", type(e).__name__)
        return
    hosts.set_registered_hosts(found)


def start_refresher(ch: Any) -> asyncio.Task[None]:
    async def _loop() -> None:
        set_query_tag("live.egress_hosts_refresh")
        while True:
            await refresh(ch)
            await asyncio.sleep(REFRESH_S)

    return asyncio.create_task(_loop(), name="loom-live-egress-hosts")


def registration_hosts(row: SourceRow) -> list[str]:
    """The source's host and replica hosts: the hosts its approval adds."""
    return [h for h in (row.host, *row.replica_hosts) if h]


def pending_hosts(row: SourceRow) -> list[str]:
    """The source's hosts the check does not list for its org's live calls yet: none once
    its spec is approved, or once the operator lists them."""
    return hosts.unlisted_hosts(registration_hosts(row), live_org=row.org)


def note_approved(row: SourceRow) -> None:
    """List the hosts of `row`, whose spec this process just approved."""
    hosts.note_registered(row.org, registration_hosts(row))
