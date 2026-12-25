"""`loom.person_address_history`: each address a person was named by, kept after the
person is deactivated, renamed or deleted, so a mail source's personal-mailbox guard
(`server.knowledge.app.mail_guard`) still refuses a mailbox at an address that was a
person's. Every statement of the table is here.

A row holds `person_hash(org, "email", address)` and never the address. A provisioning
write records each address it drops from a user row, before the row is written, the cell
token's under org '' and an org token's under the org (`server.auth.scim`, through the
recorder `server/wiring.py` hands it), so the guard reads both; a deletion's clearing of
the user's entries is such a write. The row keeps its email and every address it still
holds, deleted or not, which the guard reads from the row itself. A user erasure records
the address of each alias row it deletes, in any state, before the delete. A write keeps
the first time an address was seen and moves the last one; nothing deletes a row but the
org's own deletion: the table is a refusal record that outlives the person on purpose, as
the erasure keep-out entries do.

The table lives beside the org identity source's store (`org_identity`), the other person
store only the knowledge plane reads: the guard is its one reader, and the provisioning
store, which writes it, reaches it through the recorder, as it must reach any plane."""

from __future__ import annotations

import time
from collections.abc import Collection
from datetime import datetime
from typing import Any

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import utc_now
from server.core.repo_base import _default_client
from server.erasure.domain.person_hash import person_hash

TABLE = "loom.person_address_history"
COLUMNS = ("org", "address_sha256", "source", "first_seen_at", "last_seen_at", "version")
PROVISIONING = "provisioning"  # a user row of the provisioning (SCIM) store
ALIAS = "alias"  # a person's alias row, which a user erasure deletes


def hashes_of(org: str, addresses: Collection[str]) -> set[str]:
    """`person_hash(org, "email", a)` of each address that is not blank."""
    return {person_hash(org, "email", a) for a in addresses if a.strip()}


async def record(org: str, addresses: Collection[str], source: str) -> int:
    """Record that `addresses` named a person of `org` in `source`: one row per address,
    keeping the first time it was seen. Committed before it returns, so the guard's next
    read on any replica finds it. How many rows."""
    hashes = sorted(hashes_of(org, addresses))
    if not hashes:
        return 0
    ch = _default_client()
    by_hash, params = ch_params.one_of("address_sha256", hashes, "hashes")
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT address_sha256, min(first_seen_at) AS first FROM {TABLE}"
            f" WHERE org = {{org:String}} AND source = {{source:String}} AND {by_hash}"
            " GROUP BY address_sha256",
            params={"org": org, "source": source, **params},
        )
    first: dict[str, datetime] = {str(r["address_sha256"]): r["first"] for r in rows}
    now, version = utc_now(), time.time_ns()
    written: list[dict[str, Any]] = [
        {
            "org": org,
            "address_sha256": h,
            "source": source,
            "first_seen_at": first.get(h, now),
            "last_seen_at": now,
            "version": version,
        }
        for h in hashes
    ]
    await ch.insert(TABLE, written, settings=committed_insert_settings())
    return len(written)


async def held(wanted: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
    """Of the (org, address hash) pairs `wanted`, those a row holds, from any source. One
    decision statement on the sort key, read past every committed write; raises when it
    cannot be read."""
    pairs = sorted(set(wanted))
    if not pairs:
        return set()
    with sequential_reads(), decision_reads():
        rows = await _default_client().query_all(
            f"SELECT DISTINCT org, address_sha256 FROM {TABLE}"
            " WHERE (org, address_sha256) IN {pairs:Array(Tuple(String, String))}",
            params={"pairs": pairs},
        )
    return {(str(r["org"]), str(r["address_sha256"])) for r in rows}
