"""credential_upkeep — counts, each hour, the deployment's stored credentials older than
`credential_max_age_days`, by kind, for `loom.credentials.overdue` and the alert
`LoomCredentialRotationDue` (docs/features/credentials.md).

A credential's age is the one `credentials.list` shows, by the same rule
(`server.identity.domain.credentials.age_start`): from the column the registry names (a
connected account's connection time), else from its sealed value's own header, which a
reseal keeps; a delegation's from its consent. Every org is read, each entry's rows in
force keyset-paged on its key, and each org's live consents through the consent store; the
count reads no value and writes no row.

Each pass first keeps the deployment's audit key (`server.core.audit_keys.ensure`): it
makes the first key, and blanks the private part of a retired key past its grace, but not
the one the governance journal still signs under, which must co-sign the record of its
rotation; with the journal unread, it blanks none. With no sealing root configured nothing
is stored, not even the audit key, and the pass skips it.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass
from typing import Final

from server.auth import consent
from server.core import audit_keys, secrets_at_rest
from server.core import governance_journal_store as journal_store
from server.core.datetimes import utc_now
from server.identity.domain.credentials import age_days, age_start, overdue
from server.identity.store import credentials as store
from server.observability import credential_age
from server.settings import settings
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "credential_upkeep"
_PAGE: Final = 5000  # not a setting: rows per statement of a background count


@dataclass(frozen=True)
class PassResult:
    counted: int
    overdue: int


async def first_pass_due() -> bool:
    """Skip the boot wait only when this process can seal the journal's first key."""
    return secrets_at_rest.sealing_state() == "ready" and not await audit_keys.ready()


async def _journal_signer() -> tuple[str, ...] | None:
    """The kid the governance journal signs under, which `ensure` keeps; None when the
    journal could not be read, so no key is blanked."""
    try:
        kid = await journal_store.signing_kid()
    except Exception as e:  # noqa: BLE001 — an unread journal keeps every private part
        log.warning("credential_upkeep: governance journal not read: %s", type(e).__name__)
        return None
    return (kid,) if kid else ()


async def run_pass() -> PassResult:
    with record_pass(WORKER):
        if secrets_at_rest.configured():
            try:
                await audit_keys.ensure(keep=await _journal_signer())
            except Exception as e:  # noqa: BLE001 — the count runs whether or not the key was kept
                log.warning("credential_upkeep: audit key not kept: %s", type(e).__name__)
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
