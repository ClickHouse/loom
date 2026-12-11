"""knowledge.suites.submit_results / results.

A runner outside Loom runs every case of a regression suite's current revision for one
exact content of a memory key the suite covers, with the candidate and, in the same
run, on the published state. `submit_results` stores those outcomes as one result set;
`results` reads the state of a key's content and the comparison of its newest set.

A set is evidence about a proposal and changes no fact: nothing here reads or writes a
memory row, so a set for a hash no proposal holds is stored. The state is derived on
each read (`server/knowledge/domain/suite_state.py`) and never stored. The runner is
the actor of the token, never a body field.

A submit's audit row records counts and the `config` keys (`submit_audit_subject`):
the audit log is read by every reader of the namespace and outlives an erasure, so no
case id and no `config` value reaches it.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, get_args

from server.auth import authz, machines
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    CaseKind,
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesResultsOutput,
    KnowledgeSuitesSubmitResultsInput,
    KnowledgeSuitesSubmitResultsOutput,
    SuiteCaseResult,
)
from server.knowledge.domain import suite_state, suites
from server.knowledge.store import suite_results as repo
from server.knowledge.store import suites as suites_repo
from server.memory.app.provenance import writer_actor
from server.operations.base import Role

# 133_knowledge_suite_results.sql made the table: a build below it serves neither op
# and its namespace erasure leaves the rows.
RESULTS_MIGRATION = 133  # tests/unit/test_suite_results.py ties it to the file


async def handle_knowledge_suites_submit_results(
    input: KnowledgeSuitesSubmitResultsInput,
) -> KnowledgeSuitesSubmitResultsOutput:
    """Store one result set when it is for the suite's current revision, the suite
    covers the key and the outcomes name every case of the revision once. The answer
    is the state and counts of the set as sent."""
    case_ids = [outcome.case_id for outcome in input.outcomes]
    suite_state.check_case_ids(case_ids)
    suite_state.check_config(input.config)
    if not await machines.fleet_at(get_client(), RESULTS_MIGRATION):
        raise OverloadedError(
            "not every replica serves suite results yet; retry once the rollout is done",
            retry_after_s=30,
        )
    with own_write_reads():  # a runner submits right after a publish, on any replica
        heads = await suites_repo.heads_with_ids(input.org, input.namespace, input.suite)
    if not heads:
        raise NotFoundError(f"suite {input.suite!r} has no revision in this namespace")
    head = heads[0]
    current = int(head["revision"])
    if input.revision != current:
        raise PreconditionFailedError(
            f"suite {input.suite} is at revision {current}; these results are for "
            f"revision {input.revision}"
        )
    covered = suites.coverage([(input.suite, head["memory_keys"], head["memory_key_prefixes"])])
    if covered.suite_for(input.memory_key) is None:
        raise ValidationError(
            f"suite {input.suite!r} does not cover memory key {input.memory_key!r}"
        )
    suite_state.check_complete(current, head["case_ids"], case_ids)
    outcomes = sorted(input.outcomes, key=lambda outcome: outcome.case_id)
    candidate = [outcome.candidate for outcome in outcomes]
    await repo.insert_set(
        {
            "org": input.org,
            "namespace": input.namespace,
            "suite": input.suite,
            "memory_key": input.memory_key,
            "content_sha256": input.content_sha256,
            "suite_revision": current,
            "case_ids": [outcome.case_id for outcome in outcomes],
            "candidate": candidate,
            "baseline": [outcome.baseline or "" for outcome in outcomes],
            "config": dict(input.config),
            "runner": writer_actor(),
            "recorded_at": naive_utc_now(),
        }
    )
    counts = suite_state.counts(candidate)
    return KnowledgeSuitesSubmitResultsOutput(
        state=suite_state.set_state(counts),
        passed=counts.passed,
        failed=counts.failed,
        unavailable=counts.unavailable,
    )


async def handle_knowledge_suites_results(
    input: KnowledgeSuitesResultsInput,
) -> KnowledgeSuitesResultsOutput:
    """The state of one content of a memory key under the suite that covers the key,
    with the newest result set for that content at the suite's current revision. No
    case text: `knowledge.suites.get` serves it."""
    with own_write_reads():  # a reviewer reads right after a runner's submit
        heads = await suites_repo.heads_with_ids(input.org, input.namespace)
        covered = suites.coverage(
            (h["suite"], h["memory_keys"], h["memory_key_prefixes"]) for h in heads
        )
        suite = covered.suite_for(input.memory_key)
        if suite is None:
            return KnowledgeSuitesResultsOutput(covered=False)
        head = next(h for h in heads if h["suite"] == suite)
        revision = int(head["revision"])
        deciding, other_set = await repo.sets_for(
            input.org, input.namespace, input.memory_key, suite, input.content_sha256, revision
        )
    return KnowledgeSuitesResultsOutput(
        covered=True,
        suite=suite,
        revision=revision,
        required=bool(head["required"]),
        state=suite_state.state(_counts(deciding), other_set=other_set),
        kinds={kind: 0 for kind in get_args(CaseKind)} | suites.kind_counts(head["case_kinds"]),
        **(_deciding_fields(deciding, head) if deciding is not None else {}),
    )


async def sets_for_contents(
    org: str, namespace: str, key: str, hashes: Collection[str], *, ch: Any = None
) -> list[dict[str, Any]] | None:
    """The result-set groups of memory key `key` recorded for a content whose hash is
    one of `hashes`, as `newest_counts` returns them; None unless the caller is an
    administrator of the namespace, the role `knowledge.suites.results` requires. A
    caller that reads the key under a lower role is told nothing of its result sets. A
    role that could not be verified is answered as a lower one, and the request is
    marked as the server's: the refusal decides this part of the answer."""
    if not await authz.row_in_scope(org, namespace, Role.ADMIN):
        return None
    if not hashes:
        return []
    rows = await repo.newest_counts(org, namespace, [key], ch=ch)
    return [row for row in rows if row["content_sha256"] in hashes]


def _counts(deciding: dict[str, Any] | None) -> suite_state.Counts | None:
    if deciding is None:
        return None
    return suite_state.Counts(
        int(deciding["passed"]), int(deciding["failed"]), int(deciding["unavailable"])
    )


def _deciding_fields(deciding: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    """The answer's fields that come from the deciding set: its counts, who recorded it
    with what, the older sets behind it, and one row per case with its kind in `head`.
    A set stored at a revision names that revision's cases, and a revision is frozen."""
    kind_of = dict(zip(head["case_ids"], head["case_kinds"], strict=True))
    has_fail = 1 if int(deciding["failed"]) else 0
    return {
        "passed": int(deciding["passed"]),
        "failed": int(deciding["failed"]),
        "unavailable": int(deciding["unavailable"]),
        "runner": str(deciding["runner"]),
        "config": dict(deciding["config"]),
        "recorded_at": deciding["recorded_at"],
        "earlier": int(deciding["sets"]) - 1,
        "earlier_failed": int(deciding["failed_sets"]) - has_fail,
        "cases": [
            SuiteCaseResult(
                case_id=case_id,
                kind=kind_of[case_id],
                baseline=baseline,
                candidate=candidate,
                change=suite_state.change(baseline, candidate),
            )
            for case_id, baseline, candidate in zip(
                deciding["case_ids"], deciding["baseline"], deciding["candidate"], strict=True
            )
        ],
    }


def submit_audit_subject(
    input: KnowledgeSuitesSubmitResultsInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a submit's audit row records, never a case's id or a `config` value: the
    suite and revision, the key and content hash the set is about, its cases by
    outcome, and the names of the `config` pairs."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "suite": input.suite,
        "revision": input.revision,
        "memory_key": input.memory_key,
        "content_sha256": input.content_sha256,
        "passed": int(response["passed"]),
        "failed": int(response["failed"]),
        "unavailable": int(response["unavailable"]),
        "config_keys": sorted(input.config),
    }
