"""The leak probe: whether a mirrored source's copies reach only the readers their own
access lists admit, read through the read path a search takes (`source_access.probe_plan`,
then `ReadPlan.check`), never through the list check alone
(docs/architecture/source-contract.md#the-leak-probe).

A qualification turn of a mirrored source, from a worker that lists `qualify_canary`,
puts one access probe: a copy whose list names one email and one group that no reader
holds, since `.invalid` is a reserved domain. Once the turn's last commit lands, the
server reads it as a reader on no list, as a reader named like the group, and as the
member; then it judges the member's copy one second past the source's bound on a list's
age. Only the member's current read may be served, the positive control. Any other
answer keeps `document_permissions` unproven, under the case that failed.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Final

from server.auth.reader_identity import ReaderIdentity
from server.core.ch import query_tag, sequential_reads
from server.core.logging_config import log_value
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerCanary
from server.knowledge.app import source_access
from server.knowledge.app.conformance import PERMISSIONS
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_contract import WordResult
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents
from server.settings import settings

log = logging.getLogger(__name__)

ROUTE: Final = "source_leak_probe"
_PREFIX: Final = "loom-canary-"
_DOMAIN: Final = "probe.invalid"


def canary() -> KnowledgeSourceWorkerCanary:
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
    return WordResult(PERMISSIONS, "failed", f"leak_probe:{case}", "")


def _cases(canary: Mapping[str, str]) -> tuple[tuple[str, ReaderIdentity, bool], ...]:
    """(case, reader, served): a reader on no list, of the member's own domain, so a list
    widened to that domain admits it; one whose name is the probe's group; and the member,
    the one the probe's list admits."""
    nonce = canary["document_id"].removeprefix(_PREFIX)
    other = f"other-{nonce}"
    domain = frozenset({_DOMAIN})
    return (
        ("non_member", ReaderIdentity(other, frozenset({f"{other}@{_DOMAIN}"}), domain), False),
        ("unmapped", ReaderIdentity(canary["group"], frozenset(), frozenset()), False),
        (
            "member",
            ReaderIdentity(f"canary-{nonce}", frozenset({canary["member"]}), frozenset()),
            True,
        ),
    )


async def probe(src: KnowledgeSource, uri: str, canary: Mapping[str, str]) -> WordResult:
    """`document_permissions` as the read path serves the access probe at `uri`, the copy
    `canary` names of `src` (with the mirror it lives in): proven when only its member
    reads it, and not past the source's bound; otherwise failed, `leak_probe:<case>`. A
    probe outside a mirror proves nothing (`namespace_wide`), nor one the source does not
    hold (`not_stored`), nor a read that bound no source or failed (`unread`)."""
    with query_tag(ROUTE):
        result = await _probe(src, uri, canary)
    if result.outcome != "proven":
        log.warning(
            "source leak probe failed org=%s namespace=%s source=%s case=%s",
            log_value(src.org),
            log_value(src.namespace),
            log_value(src.name),
            result.reason.removeprefix("leak_probe:"),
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
        if await documents.get_one(src.org, home, uri, own_write=True) is None:
            return failed("not_stored")
    plan: source_access.ReadPlan | None = None
    admitted: list[source_access.Admitted] = []
    for case, reader, served in _cases(canary):
        plan = await source_access.probe_plan(src, reader)
        admitted = await plan.check([candidate_of(home, uri)])
        # A plan that bound no source, or whose read failed, admits nothing to anyone: a
        # refusal it answers proves nothing.
        if plan.failed or plan.unread or not plan.sources:
            return failed("unread")
        if bool(admitted) is not served:
            return failed(case)
    assert plan is not None  # the member's, the last case
    evidence = source_access.AccessEvidence.from_admitted(admitted[0])
    bound = plan.document_bounds.get(
        (evidence.namespace, evidence.source_id), settings.knowledge_source_acl_stale_seconds
    )
    # Served implies a list read at a time: a copy without one is never current.
    stale_at = datetime.fromisoformat(evidence.access.checked_at) + timedelta(seconds=bound + 1)
    if plan.current_evidence(evidence, at=stale_at):
        return failed("stale_served")
    return WordResult(PERMISSIONS, "proven", "", "")
