"""Publication of committed knowledge documents a request did not publish, under the
Postgres authority: the delivery worker (`server.knowledge.workers.pg_delivery`) takes
the deliveries whose writer's lease ran out and inserts their loom.documents rows.

loom.documents is ReplacingMergeTree(version), so a row the writer did insert before
its lease ran out collapses into this copy. A delivery that keeps failing is parked
after LOOM_PG_DELIVERY_MAX_ATTEMPTS refusals, with its last error, and holds back only
itself. A delivery of a document whose privacy removal record reads `purged` is not
sent: it is parked with `pg_documents.PURGED_NOT_PUBLISHED` until an operator acts, and
a delivery that carries that text is parked again at every claim, whatever the records
hold. A pass whose records cannot be read sends nothing.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidTag

from server.core import ch_errors, org_registry, pg_lease
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.pg_lease import PublicationPending
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import removals
from server.knowledge.store import document_removals, pg_documents
from server.knowledge.store import documents as documents_repo
from server.settings import settings

log = logging.getLogger(__name__)

_Claim = tuple[str, str, str, int]  # (org, namespace, source_uri, version): a delivery's key


def _key(d: pg_documents.Delivery) -> _Claim:
    return d.org, d.namespace, d.source_uri, d.version


async def _withheld(claims: Sequence[pg_documents.Delivery]) -> set[_Claim]:
    """The claims the publication withholds, each by its key: one whose row carries the
    text a withheld delivery is parked with (`Delivery.withheld`), whatever the records
    hold, and one of a document whose privacy removal record reads `purged`
    (`removals.of_purged_document`). One read of the records at the claimed addresses,
    each claim's own org, namespace and address hash. Records that cannot be read
    release the claims unsent and raise."""
    if not claims:
        return set()
    at = {_key(d): (d.org, d.namespace, address_sha256(d.source_uri)) for d in claims}
    try:
        records = await document_removals.purges(sorted(set(at.values())))
    except Exception:
        # Fail closed: no delivery is sent on records that were not read.
        await pg_documents.release(claims)
        raise
    purged: dict[tuple[str, str, str], list[tuple[str, int, datetime]]] = defaultdict(list)
    for org, ns, address, doc_id, below, entered in records:
        purged[org, ns, address].append((doc_id, below, entered))
    return {
        _key(d)
        for d in claims
        # The text the row carries, then the stored row, not the opened one: a row that
        # cannot be opened is judged too.
        if d.withheld
        or removals.of_purged_document(
            str(d.row.get("doc_id") or ""), d.version, purged.get(at[_key(d)], ())
        )
    }


async def publish_due(limit: int) -> tuple[int, int, int]:
    """Deliveries claimed, published and refused this pass, each published under the
    claims' lease, one at a time: a delivery's retirement is its own (stamped at its
    tombstone's `superseded_at`, which restore matches, and bounded by its own version; a
    delivery without the retirement bit retires nothing), which one insert for several
    deliveries of a namespace cannot keep.
    ClickHouse unavailable (or in a state that clears by itself), or the lease ending
    before a publish starts (`pg_lease.leased` refuses on entry, before any send),
    refuses nothing: the pass stops and releases what it did not publish, counting no
    attempt. A send the lease's end cut off is refused by its start guard as a late send
    while ClickHouse answers, and counts, so one that always outlasts the lease parks.
    An org that is not active (`org_registry.work_refused`, read once per call) gets
    nothing: none claimed, or one suspended since the claim left as claimed. The org of
    each claim is asked before the read of the records and again before its send, so a
    claim is sent only when its address was read and its org still takes work.
    A delivery of a document whose privacy removal record reads `purged`, and one whose
    row carries `pg_documents.PURGED_NOT_PUBLISHED` whatever the records hold
    (`_withheld`, one read before the first send), sends nothing: it is parked
    with that text and counts as refused. Records that cannot be read release the claims
    unsent and raise."""
    refused = await org_registry.work_refused()
    if refused is None:
        return 0, 0, 0
    claims, deadline = await pg_documents.claim_due(limit, refused=refused)
    working = [d for d in claims if org_registry.takes_work(d.org, refused)]
    withheld = await _withheld(working)
    published = failed = 0
    delivered: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for i, d in enumerate(working):
        if not org_registry.takes_work(d.org, refused):
            continue
        if _key(d) in withheld:
            failed += 1
            await _park_withheld(d)
            continue
        try:
            row = await _opened(d)
            older = {d.source_uri} if d.targets & pg_documents.RETIRE_OLDER else frozenset()
            with pg_lease.leased(deadline):
                await documents_repo.publish([row], retire_older=older)
        except Exception as e:  # noqa: BLE001 — one delivery's failure holds back only itself
            cause = documents_repo.OlderNotRetired.unwrap(e)
            if isinstance(e, PublicationPending) or await ch_errors.refused_nothing(
                cause, probe=True
            ):
                log.warning("knowledge_pg_delivery: pass stopped (%s)", error_summary(cause))
                rest = [c for c in working[i:] if org_registry.takes_work(c.org, refused)]
                await pg_documents.release(rest)
                break
            failed += 1
            await _count_failure(d, cause)
            continue
        await pg_documents.complete(d.org, d.namespace, d.source_uri, d.version, token=d.token)
        delivered[d.org].append((d.namespace, d.source_uri))
        published += 1
    await _focus_anchors(delivered)
    return len(claims), published, failed


async def _opened(d: pg_documents.Delivery) -> dict[str, Any]:
    """The row `d` publishes, opened. A claim whose statement began before a purge rotated
    the source's key, and that locked the row once the rotation committed, holds the row
    sealed again beside the old key (`pg_documents.rotate_keys`): the key read again opens
    it. A row that opens under neither fails its own publish."""
    try:
        return d.document()
    except InvalidTag:
        return d._replace(content_key=await pg_documents.content_key(d)).document()


async def _focus_anchors(delivered: dict[str, list[tuple[str, str]]]) -> None:
    """Ask the anchor reconcile to parse what was delivered: the effects of a write whose
    request did not publish it were cut or failed, or ran before its row was in, so its
    anchors and marks may be behind it."""
    from server.knowledge.app import anchor_reconcile

    for org, docs in delivered.items():
        try:
            await anchor_reconcile.focus(org, documents=docs)
        except Exception as e:  # noqa: BLE001 — the reconcile's own paging reaches them later
            log.warning("knowledge_pg_delivery: anchor focus not written (%s)", error_summary(e))


async def _park_withheld(d: pg_documents.Delivery) -> None:
    """`d`, a delivery the publication withholds, parked unsent under its token: no claim
    takes it again until an operator acts, and a claim that takes it again parks it
    again by the text it carries. The warning names it by the sha256 of its address, the
    hash the stores key its records by: an operator finds the row by its `last_error`."""
    log.warning(
        "knowledge delivery %s/%s %s v%d %s",
        log_value(d.org),
        log_value(d.namespace),
        address_sha256(d.source_uri),
        d.version,
        pg_documents.PURGED_NOT_PUBLISHED,
    )
    await pg_documents.failed(d, pg_documents.PURGED_NOT_PUBLISHED, park=True)


async def _count_failure(d: pg_documents.Delivery, cause: BaseException) -> None:
    """One attempt of `d` counted, and parked at LOOM_PG_DELIVERY_MAX_ATTEMPTS."""
    park = d.attempts + 1 >= settings.pg_delivery_max_attempts
    if park:
        log.warning(
            "knowledge delivery %s/%s %s v%d parked after %d attempts: %s",
            d.org,
            d.namespace,
            d.source_uri,
            d.version,
            d.attempts + 1,
            error_summary(cause),
        )
    await pg_documents.failed(d, error_summary(cause), park=park)
