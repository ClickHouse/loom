"""The hosts the outbound host check lists for an org's live calls: those of the org's
live sources whose spec is approved, read from the registrations and never written to
`outbound_hosts_allowlist`, which is the operator's.

Every server and workers process reads them (`refresh`) before it serves and every 30 s
after, and an approval lists its source's hosts on the process that made it at once
(`note_approved`), so every other process lists a newly approved host within 30 s and a
removed source's hosts leave at the next read. Until the first read succeeds none of them
is listed. Only `registrations.vet`, the vetting of a live source's host, asks the check
with its org, so no other client and no other org reaches them. An approval vets every
host it lists first (`first_refusal`), so under `enforce` it lists none the check refuses.

`pending_hosts` is what a spec answer lists: the source's hosts that approving it would
add, read against the check as it is when the answer is made.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from server.core import hosts
from server.core.ch import query_tag, set_query_tag
from server.live.app import registrations
from server.live.domain.model import SourceRow
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the time the docs give every process to list a newly approved host
REFRESH_S: Final = 30.0
_TAG: Final = "live.egress_hosts_refresh"


async def refresh(ch: Any = None) -> None:
    """Read every org's approved hosts into the check. A failed read keeps the hosts the
    last one found."""
    try:
        found = await registrations.approved_hosts(ch)
    except Exception as e:  # noqa: BLE001 — a failed read keeps the last hosts read
        log.warning("live: the approved hosts were not read: %s", type(e).__name__)
        return
    hosts.set_approved_hosts(found)


async def start_refresher(ch: Any) -> asyncio.Task[None]:
    """Read the approved hosts before the process serves or runs a pass, so an approved
    source's re-check never meets the empty list, then every `REFRESH_S`."""
    with query_tag(_TAG):
        await refresh(ch)

    async def _loop() -> None:
        set_query_tag(_TAG)
        while True:
            await asyncio.sleep(REFRESH_S)
            await refresh(ch)

    return asyncio.create_task(_loop(), name="loom-live-egress-hosts")


def registration_hosts(row: SourceRow) -> list[str]:
    """The source's host and replica hosts: the hosts its approval adds."""
    return [h for h in (row.host, *row.replica_hosts) if h]


async def first_refusal(row: SourceRow) -> str:
    """The refusal of the first of the source's hosts the vetting refuses, in host order,
    "" when it refuses none. An approval lists every one of them for the org's live calls,
    the replica hosts the golden check never connects to among them, so it vets them all."""
    vetted = await asyncio.gather(*(registrations.vet(row.org, h) for h in registration_hosts(row)))
    return next((refusal for refusal, _ in vetted if refusal), "")


def pending_hosts(row: SourceRow) -> list[str]:
    """The source's hosts the check does not list for its org's live calls yet: none once
    its spec is approved or the operator lists them, and none under `enforce`, where an
    approval refuses an unlisted host instead of adding it."""
    if settings.outbound_hosts_mode == "enforce":
        return []
    return hosts.unlisted_hosts(registration_hosts(row), live_org=row.org)


def note_approved(row: SourceRow) -> None:
    """List the hosts of `row`, whose spec this process just approved."""
    hosts.note_approved_hosts(row.org, registration_hosts(row))
