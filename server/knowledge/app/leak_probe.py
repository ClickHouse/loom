"""The leak probe: whether a mirrored source's copies reach only the readers their own
access lists admit, read through the read path a search takes (`source_access.probe_plan`,
then `ReadPlan.check`), never through the list check alone
(docs/architecture/source-contract.md#the-leak-probe).

A qualification turn of a mirrored source, from a worker that lists `qualify_canary`,
puts one access probe: a copy whose list names one email at the reserved `.invalid`
domain and one random group name no group directory maps, so no reader holds either.
Once the turn's last commit lands, the server reads it as a reader on no list, as a
reader named like the group, and as the member; then it judges the member's copy one
second past the source's bound on a list's age. Only the member's current read may be
served, the positive control. Any other answer keeps `document_permissions` unproven,
under the case that failed.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Final, NamedTuple

from server.auth.reader_identity import ReaderIdentity
from server.core.ch import query_tag, sequential_reads
from server.core.logging_config import log_value
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerCanary
from server.knowledge.app import source_access
from server.knowledge.app.conformance import PERMISSIONS, PROBE_REASON, PROBE_UNREAD
from server.knowledge.domain import access_list
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_contract import WordResult
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents

log = logging.getLogger(__name__)

ROUTE: Final = "source_leak_probe"
_PREFIX: Final = "loom-canary-"
_DOMAIN: Final = "probe.invalid"
# A probe whose own reads bound no source, held no bound or failed: no verdict, so the
# word owes nothing (`conformance.PROBE_UNREAD`).
_UNREAD: Final = WordResult(PERMISSIONS, "failed", PROBE_UNREAD, "")


def new_canary() -> KnowledgeSourceWorkerCanary:
    """A new access probe: its document id, the one member and the one group its list
    names, all from one random nonce."""
    nonce = secrets.token_hex(8)
    return KnowledgeSourceWorkerCanary(
        document_id=f"{_PREFIX}{nonce}",
        member=f"canary-{nonce}@{_DOMAIN}",
        group=f"probe-unmapped-{nonce}",
    )


def candidate_of(namespace: str, uri: str) -> dict[str, str]:
    """The one candidate `ReadPlan.check` takes for a stored copy: without chunks it reads
    only the namespace and the address."""
    return {"namespace": namespace, "source_uri": uri}


def failed(case: str) -> WordResult:
    """A `document_permissions` result the probe failed, naming its `case`."""
    return WordResult(PERMISSIONS, "failed", f"{PROBE_REASON}:{case}", "")


def _readers(
    canary: Mapping[str, str],
) -> tuple[tuple[tuple[str, ReaderIdentity], ...], ReaderIdentity]:
    """The readers the probe's list must keep out, each with its case: one on no list, of
    the member's own domain, so a list widened to that domain admits it, and one whose
    name is the probe's group; then the member, the one reader the list admits."""
    nonce = canary["document_id"].removeprefix(_PREFIX)
    other = f"other-{nonce}"
    refused = (
        (
            "non_member",
            ReaderIdentity(other, frozenset({f"{other}@{_DOMAIN}"}), frozenset({_DOMAIN})),
        ),
        ("unmapped", ReaderIdentity(canary["group"], frozenset(), frozenset())),
    )
    return refused, ReaderIdentity(f"canary-{nonce}", frozenset({canary["member"]}), frozenset())


async def probe(src: KnowledgeSource, uri: str, canary: Mapping[str, str]) -> WordResult:
    """`document_permissions` as the read path serves the access probe at `uri`, the copy
    `canary` names of `src` (with the mirror it lives in): proven when only its member
    reads it, and not past the source's bound; otherwise failed, `leak_probe:<case>`. A
    probe outside a mirror proves nothing (`namespace_wide`), nor one the source does not
    hold (`not_stored`), nor a read that bound no source, held no bound or failed
    (`unread`)."""
    # The block restores the caller's tag, which each `check` replaces with its own.
    with query_tag(ROUTE):
        try:
            result = await _probe(src, uri, canary)
        except Exception as e:  # noqa: BLE001 — an unreadable probe fails the word, never the commit
            log.warning("source leak probe read failed: %s", type(e).__name__)
            result = _UNREAD
    if result.outcome != "proven":
        log.warning(
            "source leak probe failed org=%s namespace=%s source=%s case=%s",
            log_value(src.org),
            log_value(src.namespace),
            log_value(src.name),
            result.reason.removeprefix(f"{PROBE_REASON}:"),
        )
    return result


async def _probe(src: KnowledgeSource, uri: str, canary: Mapping[str, str]) -> WordResult:
    try:
        home, _tag = domain.home(src)
    except ValueError:  # a mirrored source whose mirror is not known holds no copy
        return failed("not_stored")
    if home == src.namespace:
        return failed("namespace_wide")
    with sequential_reads():
        # not served: the probe checks only whether the mirror holds the document
        if await documents.get_one(src.org, home, uri, own_write=True) is None:
            return failed("not_stored")
    # Each reader's plan starts from this one read of the registry; its check reads it
    # again, as a search's does.
    rows = await source_access.registration(src)
    candidate = candidate_of(home, uri)
    refused, member = _readers(canary)
    for case, reader in refused:
        read = await _read_as(src, reader, rows, candidate)
        if read is None:
            return _UNREAD
        if read.admitted:
            return failed(case)
    read = await _read_as(src, member, rows, candidate)
    if read is None:
        return _UNREAD
    if not read.admitted:
        return failed("member")
    return _past_bound(read.plan, read.admitted[0])


class _Read(NamedTuple):
    plan: source_access.ReadPlan
    admitted: list[source_access.Admitted]


async def _read_as(
    src: KnowledgeSource,
    reader: ReaderIdentity,
    rows: list[dict[str, Any]],
    candidate: dict[str, str],
) -> _Read | None:
    """The plan a search binds for `src` from its registration `rows`, read as `reader`,
    and what its check serves of `candidate`; None for a plan that bound no source or
    whose read failed, which admits nothing to anyone, so a refusal it answers proves
    nothing."""
    with query_tag(ROUTE):  # the check before this one set its own tag
        plan = await source_access.probe_plan(src, reader, rows)
    admitted = await plan.check([candidate])
    if plan.failed or plan.unread or not plan.sources:
        return None
    return _Read(plan, admitted)


def _past_bound(plan: source_access.ReadPlan, admitted: source_access.Admitted) -> WordResult:
    """Proven unless the plan still serves the member's copy `admitted` one second past
    its source's bound on a list's age (`stale_served`); `unread` for a source the plan
    holds no bound for, or a copy with no list time, which a served copy of an assigned
    source never is."""
    evidence = source_access.AccessEvidence.from_admitted(admitted)
    bound = plan.document_bounds.get((evidence.namespace, evidence.source_id))
    checked = access_list.checked_time(evidence.access)
    if bound is None or checked is None:
        return _UNREAD
    if plan.current_evidence(evidence, at=checked + timedelta(seconds=bound + 1)):
        return failed("stale_served")
    return WordResult(PERMISSIONS, "proven", "", "")
