"""Citation credits: the one writer of `loom.citation_credits`.

A call that cited items and checked them credits each distinct item against its run:
the assistant for the quotes an answer carried that its reads verified, the citation
check for its `found` answers, and a person's `correct` or `partly_correct` label for
the items the answer cited that the labeler still reads (docs/architecture/
read-receipts.md, "Citation credits"). A credit is written under the current caller: the
actor from the token, and a user that counts as a distinct citer only when the credential
vouches for it.

A credit never fails the call that cites. A call made under private work or for a
mirrored session writes none, nor does an item under a reserved name: the table refuses a
mirror's or a code store's name with every row of its insert, and `record` drops a derived
shadow's name, which the gate admits no token to, too. Nothing is written until every
live replica runs the table's migration, since an older one's erasure has no step for it.
The rows join the process's read batch (`read_batch`), so a slow store loses credits,
never a call. Each outcome is counted in `loom.citation.credits`.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from server.core import instances, request_work
from server.core.diagnostics import public_diagnostics
from server.core.naming import is_reserved_name, named
from server.identity.domain.read_scope import pinned_user
from server.knowledge.app import copy_freshness
from server.knowledge.domain.citation_credits import BASIS_OPERATION, Basis, CreditItem, distinct
from server.knowledge.store import citation_credits as store
from server.knowledge.store import documents as documents_repo
from server.memory.app import read_batch
from server.memory.app.provenance import writer_actor
from server.observability import metrics
from server.observability.run_context import clean_run_id

log = logging.getLogger(__name__)

CREDITS = read_batch.register(store.TABLE, store.insert)

CreditOutcome = Literal["written", "mirror", "private", "gated", "error"]


@dataclass(frozen=True, slots=True)
class _OrgOnly:
    """The input the receipts' reader is built from: the org alone, so the run, user and
    session are the request's own."""

    org: str


def record(
    basis: Basis,
    items: Iterable[CreditItem],
    *,
    org: str,
    run_id: str = "",
    bound_user: str = "",
) -> int:
    """Queue one credit per distinct item of `items` against `run_id`, else the request's
    ledger run, else `req:<request_id>`. `bound_user` is a person the credential already
    vouched for (an answer's folded asker, a label's folded labeler); without one the user
    is the one the request read as, bound only when the token is pinned to it. The rows
    queued; never raises."""
    try:
        kept = distinct(items)
        if not kept:
            return 0
        if request_work.mirror_marked() or not public_diagnostics():
            _count(basis, kept, "private")
            return 0
        mirrors = [i for i in kept if is_reserved_name(i.namespace)]
        if mirrors:
            # Dropped before the queue: the table refuses a mirror's or a code store's
            # name, and one refused row fails the whole batch insert. A derived shadow's
            # name, which the table accepts but no token is admitted to, is dropped too.
            _count(basis, mirrors, "mirror")
            kept = [i for i in kept if not is_reserved_name(i.namespace)]
            if not kept:
                return 0
        if not instances.every_live_replica_at(store.MIGRATION):
            _count(basis, kept, "gated")
            if CREDITS.log_due("gate"):
                log.warning(
                    "citation credits not written: a live replica is older than migration %d",
                    store.MIGRATION,
                )
            return 0
        CREDITS.enqueue(store.build_rows(_citer(basis, org, run_id, bound_user), basis, kept))
        _count(basis, kept, "written")
        return len(kept)
    except Exception as e:  # noqa: BLE001 — a credit must not fail the citing call
        record_failure(basis, e)
        return 0


def record_failure(basis: Basis, error: BaseException) -> None:
    """Count credits of `basis` that could not be worked out or queued, and log it at most
    once a minute, naming the error's class only: no key or text."""
    metrics.record_citation_credit(basis=basis, kind="", outcome="error")
    if CREDITS.log_due("record"):
        log.warning(
            "citation credits (%s) not recorded (non-fatal): %s", basis, type(error).__name__
        )


async def live_items(org: str, namespace: str, items: Sequence[CreditItem]) -> set[tuple[str, str]]:
    """The (kind, item_key) pairs of `items` a read now finds in `namespace`: a source
    that holds a live document the caller's label scope admits, as the citation check
    reads one (a copy of an assigned source nobody verified within the bound holds none),
    and a memory key the caller reads a row of. At most one keyed read of each kind;
    neither records a receipt or an exposure."""
    # Imported here: the memory handlers import the knowledge plane.
    from server.memory.app.handlers import rows_by_keys

    uris = list(dict.fromkeys(i.item_key for i in items if i.kind == "document"))
    keys = list(dict.fromkeys(i.item_key for i in items if i.kind == "memory"))
    found: set[tuple[str, str]] = set()
    if uris:
        served = await copy_freshness.served(org, namespace, uris)
        admitted = await documents_repo.admitted_heads(org, namespace, served, columns=())
        found.update(("document", uri) for uri in admitted)
    if keys:
        found.update(("memory", row.memory_key) for row in await rows_by_keys(org, namespace, keys))
    return found


def _citer(basis: Basis, org: str, run_id: str, bound_user: str) -> store.Citer:
    """Who cites, identified as the receipts identify a reader, with the actor as
    `kind:subject` from the token. The input names no user, so the reader's user is the
    one the token's read scope binds, else the one the request named to the transport.
    The credential vouches for it only when the token is pinned to it: a token without a
    pin reads as any user its request names, so the users it names count as one citer."""
    # Imported here: the receipts module reads the memory plane's serving paths, and the
    # auth context imports the handlers.
    from server.auth.context import current_auth
    from server.memory.app.read_receipts import receipt_reader

    reader = receipt_reader(_OrgOnly(org))
    user_id = bound_user or reader.user_id
    pinned = named(pinned_user(current_auth()))
    return store.Citer(
        org=org,
        operation=BASIS_OPERATION[basis],
        run_id=clean_run_id(run_id) or reader.run_id or f"req:{reader.request_id}",
        request_id=reader.request_id,
        actor=writer_actor(),
        agent=reader.agent,
        user_id=user_id,
        user_bound=bool(bound_user) or (pinned is not None and user_id == pinned),
        session_id=reader.session_id,
    )


def _count(basis: Basis, items: Sequence[CreditItem], outcome: CreditOutcome) -> None:
    for kind, n in Counter(i.kind for i in items).items():
        metrics.record_citation_credit(basis=basis, kind=kind, outcome=outcome, n=n)
