"""credential_upkeep — counts, each hour, the deployment's stored credentials older than
`credential_max_age_days`, by kind, for `loom.credentials.overdue` and the alert
`LoomCredentialRotationDue` (docs/features/credentials.md).

A credential's age is the one `credentials.list` shows, by the same rule
(`server.identity.domain.credentials.age_start`): from the column the registry names (a
connected account's connection time), else from its sealed value's own header, which a
reseal keeps; a delegation's from its consent. Every org is read, each entry's rows in
force keyset-paged on its key, and each org's live consents through the consent store; no
value is read and no row is written.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from typing import Final

from server.auth import consent
from server.core.datetimes import utc_now
from server.identity.domain.credentials import age_days, age_start, overdue
from server.identity.store import credentials as store
from server.observability import credential_age
from server.settings import settings
from server.workers.status import record_pass

WORKER: Final = "credential_upkeep"
_PAGE: Final = 5000  # not a setting: rows per statement of a background count


@dataclass(frozen=True)
class PassResult:
    counted: int
    overdue: int


async def run_pass() -> PassResult:
    with record_pass(WORKER):
        max_age = int(settings.credential_max_age_days)
        now = utc_now()
        counts: Counter[str] = Counter(
            {str(s.entry.kind): 0 for s in store.sources()} | {"delegation": 0}
        )
        counted = 0
        if max_age:
            for source in store.sources():
                after: tuple[str, ...] | None = None
                while True:
                    page = await store.entry_page(
                        source, org=None, after=after, limit=_PAGE, values=False
                    )
                    for row in page:
                        start = age_start(source.entry, row)
                        counts[str(source.entry.kind)] += overdue(age_days(start, now), max_age)
                    counted += len(page)
                    if len(page) < _PAGE:
                        break
                    after = page[-1]["key"]
            for org in await consent.live_orgs():
                at = ("", "", "")
                while True:
                    found, more = await consent.listing(
                        org, persons=None, view=None, after=at, limit=_PAGE
                    )
                    counted += len(found)
                    counts["delegation"] += sum(
                        overdue(age_days(c.granted_at, now), max_age) for c in found
                    )
                    if not more:
                        break
                    at = (found[-1].bot, found[-1].person, found[-1].consent_id)
        credential_age.set_overdue(counts, at=time.monotonic())
        return PassResult(counted=counted, overdue=sum(counts.values()))
