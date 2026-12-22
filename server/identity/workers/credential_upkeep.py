"""credential_upkeep — counts, each hour, the deployment's stored credentials older than
`credential_max_age_days`, by kind, for `loom.credentials.overdue` and the alert
`LoomCredentialRotationDue` (docs/features/credentials.md).

A credential's age is the one `credentials.list` shows, by the same rule
(`server.identity.domain.credentials.age_start`): from the column the registry names (a
connected account's connection time), else from its sealed value's own header, which a
reseal keeps; a delegation's from its consent. Every org is read, each entry keyset-paged
on its key; no value is read and no row is written.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from typing import Final

from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.identity.domain.credentials import age_days, age_start, overdue, stored_time
from server.identity.store import credentials as store
from server.observability import credential_age
from server.settings import settings
from server.workers.status import record_pass

WORKER: Final = "credential_upkeep"
INTERVAL_S: Final = credential_age.INTERVAL_S
_PAGE: Final = 5000  # not a setting: rows per statement of a background count


@dataclass(frozen=True)
class PassResult:
    counted: int
    overdue: int


async def run_pass() -> PassResult:
    with record_pass(WORKER):
        set_query_tag(f"worker.{WORKER}")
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
            consents = await store.live_consents(None)
            counted += len(consents)
            counts["delegation"] += sum(
                overdue(age_days(stored_time(r["granted_at"]), now), max_age) for r in consents
            )
        credential_age.set_overdue(counts, at=time.monotonic())
        return PassResult(counted=counted, overdue=sum(counts.values()))
