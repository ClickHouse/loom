"""The finding counts of a curator pass: a namespace's usage report, its integrity
report and its worklist, each run as its op runs it at the op's default inputs, and
folded to how many each rule counted.

The reports run in process, side by side, each under its own bound and its own read
barrier. Nothing of the transport runs, so a report writes no usage row, no audit row
and no read receipt, and with no principal its read scope is the whole namespace. A
report that raises or runs out of time is skipped by its name and the others are kept
(docs/architecture/curator.md).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable

from server.identity.api.models_namespace_catalog import (
    NamespaceAuditInput,
    NamespaceAuditOutput,
    NamespaceValidateInput,
    NamespaceValidateOutput,
)
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app.namespace_audit import handle_namespace_audit
from server.identity.app.namespace_validate import handle_namespace_validate
from server.identity.app.request_scope import request_scope
from server.memory.app import worklist
from server.memory.app.search import pg_validation
from server.memory.domain import curator as codes
from server.memory.domain.finding_counts import SOURCES, Counts
from server.memory.domain.worklist import Caller, Waiting
from server.workers import pass_context

log = logging.getLogger(__name__)

_AUDIT, _VALIDATE, _WORKLIST = SOURCES


def fold(
    audit: NamespaceAuditOutput | None,
    validate: NamespaceValidateOutput | None,
    waiting: Waiting | None,
) -> Counts:
    """The counts of three reports, each its answer or None for one that did not
    answer. A finding of a rule its report skipped is left out, so no skipped rule has a
    count."""
    found = Counts({}, {}, {}, [], [])
    # Each finding under the name its report gives it: a code, or a check.
    named = (
        (_AUDIT, audit, [(f.code, f) for f in audit.findings] if audit else []),
        (_VALIDATE, validate, [(f.check, f) for f in validate.findings] if validate else []),
    )
    for source, report, findings in named:
        if report is None:
            found.rules_skipped.append(source)
            continue
        skipped = set(report.coverage.rules_skipped)
        for code, finding in findings:
            if code in skipped:
                continue
            key = f"{source}.{code}"
            found.counts[key] = finding.count
            found.severity[key] = finding.severity
            found.rule_versions[key] = finding.rule_version
        found.rules_run.extend(f"{source}.{name}" for name in report.coverage.rules_run)
        found.rules_skipped.extend(f"{source}.{name}" for name in report.coverage.rules_skipped)
    if waiting is None:
        found.rules_skipped.append(_WORKLIST)
        return found
    for counted in waiting.kinds:
        key = f"{_WORKLIST}.{counted.kind.kind}"
        # A capped kind stores its total, which is a floor.
        found.counts[key] = counted.total
        found.rule_versions[key] = counted.kind.rule_version
        found.rules_run.append(key)
    found.rules_skipped.extend(
        f"{_WORKLIST}.{kind.kind}" for kind in waiting.not_listed if kind.cause == "unavailable"
    )
    return found


async def _waiting(org: str, namespace: str) -> Waiting:
    """The namespace's worklist as an admin reads it, with every kind counted and none
    listed. The op's handler would read as the caller of a request, and a pass has
    none."""
    defaults = NamespaceWorklistInput.model_fields
    async with pg_validation.published_reads(org, [namespace]):
        return await worklist.waiting(
            org,
            namespace,
            defaults["window_days"].default,
            defaults["limit"].default,
            request_scope(),
            caller=Caller("admin", ""),
            kinds=[],
        )


async def _bounded[T](source: str, org: str, namespace: str, report: Awaitable[T]) -> T | None:
    """The report's answer, or None for one that raised or ran past `REPORT_SECONDS`."""
    try:
        return await asyncio.wait_for(report, codes.REPORT_SECONDS)
    except Exception as e:  # noqa: BLE001 — one report's failure must not lose the other two
        log.warning(
            "curator: the %s report failed in %s/%s: %s", source, org, namespace, type(e).__name__
        )
        pass_context.note_failure(e, "findings")
        return None


async def reports(org: str, namespace: str) -> Counts:
    """Run the three reports of the namespace side by side and fold what answered."""
    audit, validate, waiting = await asyncio.gather(
        _bounded(
            _AUDIT,
            org,
            namespace,
            handle_namespace_audit(NamespaceAuditInput(org=org, namespace=namespace)),
        ),
        _bounded(
            _VALIDATE,
            org,
            namespace,
            handle_namespace_validate(NamespaceValidateInput(org=org, namespace=namespace)),
        ),
        _bounded(_WORKLIST, org, namespace, _waiting(org, namespace)),
    )
    return fold(audit, validate, waiting)
