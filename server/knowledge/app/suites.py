"""knowledge.suites.publish / get / list.

A regression suite is a record of one namespace: a name, the memory keys and key
prefixes it covers, and the cases a change to those keys must not break. An
evaluation job outside Loom fetches a suite, runs its cases and grades the answers;
Loom stores the suite and serves it to the namespace's administrators only.

Each publish writes one frozen revision and names the revision it was made from; of
two publishes made from one revision the second is refused with the current revision.
A memory key is covered by at most one suite of its namespace. The check and the
insert run under a deployment-wide claim on the namespace's suites.

A publish's audit row records counts, the document's length and a keyed hash of it
(`publish_audit_subject`): the audit log is read by every reader of the namespace and
outlives an erasure, so no case text or id reaches it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from server.auth import machines
from server.auth.authz import CachedGate
from server.auth.context import current_auth
from server.auth.sharing import is_personal
from server.core import leases
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.knowledge.api.models_suites import (
    KnowledgeSuitesGetInput,
    KnowledgeSuitesGetOutput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesListOutput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesPublishOutput,
    SuiteCase,
    _SuiteHead,
)
from server.knowledge.domain import suites
from server.knowledge.store import suites as repo
from server.memory.app.provenance import writer_actor
from server.operations.base import Role
from server.settings import settings
from server.tasks.app.run import existing_run_ids

# 125_knowledge_suites.sql made the table: a build below it serves no suite op and its
# namespace erasure leaves the rows.
SUITES_MIGRATION = 125  # tests/unit/test_knowledge_suites.py ties it to the file


async def handle_knowledge_suites_publish(
    input: KnowledgeSuitesPublishInput,
) -> KnowledgeSuitesPublishOutput:
    """Write the suite's next revision when `expected_revision` is the current one and
    no other suite covers a key of the selection. A publish of the current document
    writes nothing, so a retry of one that landed answers without a second revision."""
    if is_personal(input.namespace):
        # Only its user's erasure removes a personal collection, and that erasure does
        # not reach a suite.
        raise ValidationError("a personal collection (col-me-…) has no regression suite")
    keys = suites.selection(input.memory_keys)
    prefixes = suites.selection(input.memory_key_prefixes)
    cases = [case.model_dump() for case in input.cases]
    suites.check_document(input.expected_revision, keys, prefixes, cases)
    if not await machines.fleet_at(get_client(), SUITES_MIGRATION):
        raise OverloadedError(
            "not every replica serves regression suites yet; retry once the rollout is done",
            retry_after_s=30,
        )
    name = "knowledge-suites:" + json.dumps([input.org, input.namespace])
    # A lease has no fencing: `settle_writes` keeps the claim until an insert whose
    # reply was lost can no longer land, so the next publish never reads a head that
    # an older insert then follows with the same revision number.
    async with leases.holding(name, ttl_s=30, wait_s=5.0, settle_writes=True) as held:
        if not held:
            raise OverloadedError(
                "another publish to this namespace's suites is being saved; retry shortly"
            )
        with own_write_reads():
            heads = await repo.heads(input.org, input.namespace)
            head = await repo.head(input.org, input.namespace, input.suite)
        current = int(head["revision"]) if head else 0
        cases = suites.with_stored_origins(cases, suites.parse_cases(head["cases"]) if head else [])
        suites.check_origin_namespaces(cases)
        document = suites.canonical(cases)
        if head is not None and (keys, prefixes, document) == (
            list(head["memory_keys"]),
            list(head["memory_key_prefixes"]),
            head["cases"],
        ):
            return KnowledgeSuitesPublishOutput(written=False, revision=current)
        if input.expected_revision != current:
            return KnowledgeSuitesPublishOutput(written=False, conflict=True, revision=current)
        _check_namespace(input.suite, heads, keys, prefixes)
        await repo.insert_row(
            {
                "org": input.org,
                "namespace": input.namespace,
                "suite": input.suite,
                "revision": current + 1,
                "memory_keys": keys,
                "memory_key_prefixes": prefixes,
                "case_ids": [case["case_id"] for case in cases],
                "case_kinds": [case["kind"] for case in cases],
                "cases": document,
                "written_by": writer_actor(),
                "written_at": naive_utc_now(),
            }
        )
    return KnowledgeSuitesPublishOutput(written=True, revision=current + 1)


def _check_namespace(
    suite: str, heads: list[dict[str, Any]], keys: list[str], prefixes: list[str]
) -> None:
    """Refuse a revision that would put a 201st suite in the namespace, or that covers
    a key another suite's current revision covers."""
    others = [h for h in heads if h["suite"] != suite]
    if len(others) == len(heads) and len(heads) >= suites.MAX_SUITES:
        raise PreconditionFailedError(
            f"the namespace holds {suites.MAX_SUITES} suites, retired ones included, "
            "which is the most it can hold"
        )
    hit = suites.overlap(
        suites.coverage((h["suite"], h["memory_keys"], h["memory_key_prefixes"]) for h in others),
        keys,
        prefixes,
    )
    if hit is not None:
        raise PreconditionFailedError(
            f"{hit[0]!r} overlaps suite {hit[1]!r}: a memory key is covered by one suite"
        )


async def handle_knowledge_suites_get(input: KnowledgeSuitesGetInput) -> KnowledgeSuitesGetOutput:
    """One revision of a suite with its cases; the current one by default. An origin is
    served only when the caller can read its run and the run still exists; any other is
    left out with no marker."""
    with own_write_reads():  # a job reads right after a publish, on any replica
        row = await repo.head(input.org, input.namespace, input.suite, input.revision)
        if row is None:
            return KnowledgeSuitesGetOutput(found=False)
        cases = suites.parse_cases(row["cases"])
        served = await _served_origins(input.org, cases)
    for case in cases:
        case["origin"] = [o for o in case["origin"] if (o["namespace"], o["run_id"]) in served]
    return KnowledgeSuitesGetOutput(
        found=True,
        revision=int(row["revision"]),
        memory_keys=list(row["memory_keys"]),
        memory_key_prefixes=list(row["memory_key_prefixes"]),
        cases=[SuiteCase.model_validate(case) for case in cases],
        written_by=str(row["written_by"]),
        written_at=row["written_at"],
    )


async def _served_origins(org: str, cases: list[suites.Case]) -> set[tuple[str, str]]:
    """The `(namespace, run_id)` origins of `cases` the caller is served: those of a
    namespace the caller holds `viewer` on (every namespace with no auth context, as
    `authz.row_in_scope`) whose run the ledger still holds."""
    pairs = {(str(o["namespace"]), str(o["run_id"])) for case in cases for o in case["origin"]}
    auth = current_auth()
    if auth is not None:
        gate = CachedGate(auth, org)
        readable = {
            namespace
            for namespace in sorted({namespace for namespace, _ in pairs})
            if await gate.admits(namespace, Role.VIEWER)
        }
        pairs = {pair for pair in pairs if pair[0] in readable}
    return await existing_run_ids(org, pairs)


async def handle_knowledge_suites_list(
    input: KnowledgeSuitesListInput,
) -> KnowledgeSuitesListOutput:
    """The current revision of every suite of the namespace, with no case text or id."""
    with own_write_reads():
        rows = await repo.heads(input.org, input.namespace)
    return KnowledgeSuitesListOutput(
        suites=[
            _SuiteHead(
                suite=str(r["suite"]),
                revision=int(r["revision"]),
                memory_keys=list(r["memory_keys"]),
                memory_key_prefixes=list(r["memory_key_prefixes"]),
                case_counts=suites.kind_counts(r["case_kinds"]),
                written_by=str(r["written_by"]),
                written_at=r["written_at"],
            )
            for r in rows
        ]
    )


def publish_audit_subject(
    input: KnowledgeSuitesPublishInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a publish's audit row records, never a case's text or id: the suite, what
    the publish was made from and what it answered, counts of what the document covers
    and holds, and the length and keyed hash of its cases as sent."""
    document = suites.canonical([case.model_dump() for case in input.cases])
    return {
        "org": input.org,
        "namespace": input.namespace,
        "suite": input.suite,
        "expected_revision": input.expected_revision,
        "revision": int(response["revision"]),
        "written": bool(response["written"]),
        "conflict": bool(response["conflict"]),
        "memory_keys": len(set(input.memory_keys)),
        "memory_key_prefixes": len(set(input.memory_key_prefixes)),
        "cases": suites.kind_counts(case.kind for case in input.cases),
        "chars": len(document),
        "content_hmac": _keyed(document),
    }


def _keyed(document: str) -> str:
    """A hash of a suite's cases keyed with the root secret, cut to 16 hex characters.
    Two publishes of one document record the same value, and a reader of the audit log,
    who holds no key, cannot test a guessed case against it as against a plain hash."""
    key = hashlib.sha256(b"loom.suite-audit:" + str(settings.jwt_secret).encode()).digest()
    return hmac.new(key, document.encode(), hashlib.sha256).hexdigest()[:16]
