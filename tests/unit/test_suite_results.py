"""Results of a regression suite's cases for one content of a memory key: a submit
stores one complete set for the suite's current revision under the token's actor, and
one read returns the state of a key's content with the comparison of its newest set."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pydantic
import pytest

from server.auth import machines
from server.core import instances
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_suites import (
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesSubmitResultsInput,
)
from server.knowledge.app import suite_results as app
from server.knowledge.store import suite_results as store
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

RUNNER = principal("admin", namespaces=("ns",), subject="suite-runner")
SHA = "a" * 64
OTHER_SHA = "b" * 64
KEY = "billing/refunds"
OPS = ("knowledge.suites.submit_results", "knowledge.suites.results")
# The suite `billing` at revision 5: it covers one key and one prefix and holds three
# cases, as `heads_with_ids` reads it.
HEAD = {
    "suite": "billing",
    "revision": 5,
    "required": 0,
    "memory_keys": [KEY],
    "memory_key_prefixes": ["billing/plans/"],
    "case_ids": ["card-number", "old-window", "refund-window"],
    "case_kinds": ["decline", "must_not_state", "expect"],
    "written_by": "human:lead@example.com",
    "written_at": datetime(2026, 10, 21, 12, 0, 0),
}
# The gate itself: the `ch` fixture replaces it on the module the handler reads.
_FLEET_AT = machines.fleet_at


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """A ClickHouse that holds the suite `billing` and no result set, behind a fleet
    that runs the results migration."""
    fake = RecordingCH().on(
        "FROM loom.knowledge_suites",
        lambda sql, params: [HEAD] if params.get("suite", "billing") == "billing" else [],
    )
    fake.on("FROM loom.knowledge_suite_results", [])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")

    async def _fleet(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(app.machines, "fleet_at", _fleet)
    return fake


def _outcomes(**candidate: str) -> list[dict[str, Any]]:
    """One outcome a case of `HEAD`, a pass unless `candidate` says otherwise (a case id
    with `-` is passed with `_`)."""
    sent = {name.replace("_", "-"): outcome for name, outcome in candidate.items()}
    return [{"case_id": c, "candidate": sent.get(c, "pass")} for c in HEAD["case_ids"]]


def _body(**fields: Any) -> KnowledgeSuitesSubmitResultsInput:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "revision": 5,
        "memory_key": KEY,
        "content_sha256": SHA,
        "outcomes": _outcomes(),
        "config": {"model": "m-1", "grader": "exact", "trials": "3 of 3"},
    }
    return KnowledgeSuitesSubmitResultsInput(**{**base, **fields})


def _submit(**fields: Any) -> Any:
    with acting_as(RUNNER):
        return asyncio.run(app.handle_knowledge_suites_submit_results(_body(**fields)))


def _results(key: str = KEY, sha: str = SHA) -> Any:
    body = KnowledgeSuitesResultsInput(org="o", namespace="ns", memory_key=key, content_sha256=sha)
    with acting_as(RUNNER):
        return asyncio.run(app.handle_knowledge_suites_results(body))


def _stored(ch: RecordingCH) -> list[dict[str, Any]]:
    return ch.inserted("loom.knowledge_suite_results")


# --- submit ---------------------------------------------------------------------------


def test_a_complete_set_for_the_head_is_stored_once(ch: RecordingCH) -> None:
    sent = [
        {"case_id": "refund-window", "candidate": "pass", "baseline": "fail"},
        {"case_id": "card-number", "candidate": "pass", "baseline": "pass"},
        {"case_id": "old-window", "candidate": "pass"},
    ]
    out = _submit(outcomes=sent, memory_key="billing/plans/pro")
    assert (out.state, out.passed, out.failed, out.unavailable) == ("satisfied", 3, 0, 0)
    [row] = _stored(ch)
    recorded_at = row.pop("recorded_at")
    assert isinstance(recorded_at, datetime) and recorded_at.tzinfo is None
    assert row == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "memory_key": "billing/plans/pro",
        "content_sha256": SHA,
        "suite_revision": 5,
        # the three arrays are parallel, in case id order, whatever order was sent
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["pass", "pass", "pass"],
        "baseline": ["pass", "", "fail"],
        "config": {"model": "m-1", "grader": "exact", "trials": "3 of 3"},
        "runner": "process:suite-runner",
    }


@pytest.mark.parametrize(
    ("outcomes", "want"),
    [
        ({"refund_window": "fail"}, ("failed", 2, 1, 0)),
        ({"refund_window": "unavailable"}, ("missing", 2, 0, 1)),
        ({"refund_window": "fail", "card_number": "unavailable"}, ("failed", 1, 1, 1)),
    ],
)
def test_the_answer_is_the_state_and_counts_of_the_set(
    ch: RecordingCH, outcomes: dict[str, str], want: tuple[str, int, int, int]
) -> None:
    out = _submit(outcomes=_outcomes(**outcomes))
    assert (out.state, out.passed, out.failed, out.unavailable) == want
    assert len(_stored(ch)) == 1


def test_a_subset_or_an_unknown_case_is_refused(ch: RecordingCH) -> None:
    with pytest.raises(ValidationError, match=r"revision 5.*missing \['refund-window'\]"):
        _submit(outcomes=_outcomes()[:2])
    extra = [*_outcomes(), {"case_id": "made-up", "candidate": "pass"}]
    with pytest.raises(ValidationError, match=r"unknown \['made-up'\]"):
        _submit(outcomes=extra)
    with pytest.raises(ValidationError, match="'card-number'.*twice"):
        _submit(outcomes=[*_outcomes(), _outcomes()[0]])
    assert _stored(ch) == []


def test_a_set_for_a_revision_that_is_not_the_head_is_refused(ch: RecordingCH) -> None:
    for revision in (4, 6):
        with pytest.raises(PreconditionFailedError) as refused:
            _submit(revision=revision)
        assert str(refused.value) == (
            f"suite billing is at revision 5; these results are for revision {revision}"
        )
    assert _stored(ch) == []


def test_a_suite_with_no_revision_is_not_found(ch: RecordingCH) -> None:
    with pytest.raises(NotFoundError, match="'shipping'"):
        _submit(suite="shipping")
    assert _stored(ch) == []


def test_a_key_the_suite_does_not_cover_is_refused(ch: RecordingCH) -> None:
    with pytest.raises(ValidationError, match="does not cover memory key 'shipping/eta'"):
        _submit(memory_key="shipping/eta")
    assert _stored(ch) == []


def test_a_set_names_its_model(ch: RecordingCH) -> None:
    for config in ({}, {"grader": "exact"}, {"model": " "}):
        with pytest.raises(ValidationError, match="`model`"):
            _submit(config=config)
    with pytest.raises(ValidationError, match="'Model'"):
        _submit(config={"model": "m-1", "Model": "m-2"})
    with pytest.raises(pydantic.ValidationError):
        _body(config={"model": "m-1", **{f"k{i}": "v" for i in range(16)}})
    # refused before any read
    assert ch.calls == []


def test_the_hash_is_lower_case_hex() -> None:
    for sha in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "", f" {'a' * 63}"):
        with pytest.raises(pydantic.ValidationError):
            _body(content_sha256=sha)
        with pytest.raises(pydantic.ValidationError):
            KnowledgeSuitesResultsInput(org="o", namespace="ns", memory_key=KEY, content_sha256=sha)


def test_the_body_takes_at_most_200_outcomes_of_three_values() -> None:
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[])
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[{"case_id": f"c{i}", "candidate": "pass"} for i in range(201)])
    with pytest.raises(pydantic.ValidationError):
        _body(outcomes=[{"case_id": "refund-window", "candidate": "skipped"}])
    with pytest.raises(pydantic.ValidationError):
        _body(revision=0)


def test_the_runner_comes_from_the_token(ch: RecordingCH) -> None:
    fields = set(KnowledgeSuitesSubmitResultsInput.model_fields)
    assert not fields & {"runner", "actor", "written_by", "recorded_at"}
    person = principal(
        "admin", namespaces=("ns",), subject="lead@example.com", service_account=False
    )
    with acting_as(person):
        asyncio.run(app.handle_knowledge_suites_submit_results(_body()))
    _submit()
    assert [row["runner"] for row in _stored(ch)] == [
        "human:lead@example.com",
        "process:suite-runner",
    ]


def test_submit_reads_no_memory_row(ch: RecordingCH) -> None:
    """A set is stored for a hash no proposal holds: the submit reads the suite's
    current revision and nothing else."""
    _submit(content_sha256="c" * 64)
    assert len(_stored(ch)) == 1
    [read] = ch.statements()
    sql = " ".join(read.sql.split())
    assert "FROM loom.knowledge_suites WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "suite = {suite:String}" in sql and "case_ids" in sql
    assert "cases" not in sql.replace("case_ids", "")  # no case text
    assert read.params == {"org": "o", "ns": "ns", "suite": "billing", "lim": 200}
    assert not ch.statements("loom.memory")


@pytest.mark.parametrize("fleet", ["behind", "empty", "unread"])
def test_submit_waits_for_the_fleet(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    async def _read_live(client: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments is True  # every deployment, not only this one
        if fleet == "unread":
            raise RuntimeError("ClickHouse did not answer")
        if fleet == "empty":
            return []
        at = app.RESULTS_MIGRATION
        return [{"schema_version": at}, {"schema_version": at - 1}]

    monkeypatch.setattr(app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    with pytest.raises(OverloadedError) as refused:
        _submit()
    assert refused.value.extra["retry_after_s"] == 30
    assert ch.calls == []


def test_a_fleet_at_the_migration_stores_the_set(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _read_live(client: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return [{"schema_version": app.RESULTS_MIGRATION}]

    monkeypatch.setattr(app.machines, "fleet_at", _FLEET_AT)
    monkeypatch.setattr(instances, "read_live", _read_live)
    assert _submit().state == "satisfied" and len(_stored(ch)) == 1


def test_the_results_migration_constant_names_the_file() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    from server.core.paths import MIGRATIONS_DIR
    from server.knowledge.app.suites import SUITES_MIGRATION

    assert (MIGRATIONS_DIR / f"{app.RESULTS_MIGRATION:03d}_knowledge_suite_results.sql").exists()
    # a build that serves suites and not results is below the gate
    assert app.RESULTS_MIGRATION > SUITES_MIGRATION


def test_the_audit_subject_holds_counts_and_no_case_id(ch: RecordingCH) -> None:
    body = _body(
        outcomes=_outcomes(refund_window="fail", card_number="unavailable"),
        config={"model": "secret-model-name", "grader": "rubric v2", "candidate_read": "added"},
    )
    with acting_as(RUNNER):
        answer = asyncio.run(app.handle_knowledge_suites_submit_results(body))
    subject = app.submit_audit_subject(body, answer.model_dump())
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "suite": "billing",
        "revision": 5,
        "memory_key": KEY,
        "content_sha256": SHA,
        "passed": 1,
        "failed": 1,
        "unavailable": 1,
        "config_keys": ["candidate_read", "grader", "model"],
    }
    recorded = json.dumps(subject)
    for case_id in HEAD["case_ids"]:
        assert case_id not in recorded
    for value in body.config.values():
        assert value not in recorded
    op = OPERATIONS_BY_NAME["knowledge.suites.submit_results"]
    assert op.audit is True and op.audit_subject is app.submit_audit_subject
    assert OPERATIONS_BY_NAME["knowledge.suites.results"].audit is False


# --- results --------------------------------------------------------------------------


def test_a_key_no_suite_covers_reads_not_covered(ch: RecordingCH) -> None:
    out = _results("shipping/eta")
    assert out.model_dump() == {
        "covered": False,
        "suite": "",
        "revision": 0,
        "required": False,
        "state": "",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "runner": "",
        "config": {},
        "recorded_at": None,
        "earlier": 0,
        "earlier_failed": 0,
        "cases": [],
        "kinds": {},
    }
    # one read of the namespace's suites and none of the results
    assert len(ch.statements()) == 1 and not ch.statements("loom.knowledge_suite_results")


def test_a_covered_key_with_no_set_reads_missing(ch: RecordingCH) -> None:
    out = _results("billing/plans/pro")
    assert (out.covered, out.suite, out.revision, out.state) == (True, "billing", 5, "missing")
    assert (out.passed, out.failed, out.unavailable, out.cases) == (0, 0, 0, [])
    assert (out.runner, out.config, out.recorded_at) == ("", {}, None)
    assert out.kinds == {"decline": 1, "expect": 1, "must_not_state": 1}
    heads, sets = ch.statements()
    assert "suite = {suite:String}" not in heads.sql and "case_ids" in heads.sql
    assert sets.params == {
        "org": "o",
        "ns": "ns",
        "key": "billing/plans/pro",
        "suite": "billing",
        "sha": SHA,
        "rev": 5,
    }
    scope = "WHERE org = {org:String} AND namespace = {ns:String}"
    assert scope in " ".join(heads.sql.split()) and scope in " ".join(sets.sql.split())


def test_the_deciding_set_is_served_with_each_case_and_its_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = datetime(2026, 10, 22, 9, 30, 0)
    deciding = {
        "content_sha256": SHA,
        "suite_revision": 5,
        "sets": 3,
        "failed_sets": 2,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["fail", "unavailable", "pass"],
        "baseline": ["pass", "pass", "fail"],
        "config": {"model": "m-1"},
        "runner": "process:suite-runner",
        "recorded_at": at,
        "passed": 1,
        "failed": 1,
        "unavailable": 1,
    }
    other = {**deciding, "content_sha256": OTHER_SHA, "sets": 1, "failed_sets": 0}
    fake = RecordingCH().on("FROM loom.knowledge_suites", [{**HEAD, "case_kinds": ["decline"] * 3}])
    fake.on("FROM loom.knowledge_suite_results", [deciding, other])
    fake.install(monkeypatch, "server.knowledge.app.suite_results")
    out = _results()
    assert (out.state, out.passed, out.failed, out.unavailable) == ("failed", 1, 1, 1)
    assert (out.runner, out.config, out.recorded_at) == (
        "process:suite-runner",
        {"model": "m-1"},
        at,
    )
    # two older sets, of which one failed: the deciding set's own failure is not earlier
    assert (out.earlier, out.earlier_failed) == (2, 1)
    assert [c.model_dump() for c in out.cases] == [
        {
            "case_id": "card-number",
            "kind": "decline",
            "baseline": "pass",
            "candidate": "fail",
            "change": "regressed",
        },
        {
            "case_id": "old-window",
            "kind": "decline",
            "baseline": "pass",
            "candidate": "unavailable",
            "change": "unavailable",
        },
        {
            "case_id": "refund-window",
            "kind": "decline",
            "baseline": "fail",
            "candidate": "pass",
            "change": "fixed",
        },
    ]
    # a kind the revision has no case of is named with 0
    assert out.kinds == {"decline": 3, "expect": 0, "must_not_state": 0}


def test_a_set_for_other_content_alone_reads_outdated(monkeypatch: pytest.MonkeyPatch) -> None:
    other = {"content_sha256": OTHER_SHA, "suite_revision": 5, "sets": 1, "failed_sets": 0}
    earlier = {"content_sha256": SHA, "suite_revision": 4, "sets": 1, "failed_sets": 0}
    for rows in ([other], [earlier], [other, earlier]):
        fake = RecordingCH().on("FROM loom.knowledge_suites", [HEAD])
        fake.on("FROM loom.knowledge_suite_results", rows)
        fake.install(monkeypatch, "server.knowledge.app.suite_results")
        out = _results()
        assert (out.state, out.passed, out.failed, out.unavailable) == ("outdated", 0, 0, 0)
        assert out.cases == [] and out.runner == "" and out.recorded_at is None


# --- the statement, on clickhouse-local ---------------------------------------------


def _set(
    candidate: list[str],
    at: str,
    *,
    runner: str,
    sha: str = SHA,
    revision: int = 5,
    key: str = KEY,
    namespace: str = "ns",
) -> str:
    ids = ["card-number", "old-window", "refund-window"]
    # The columns a result set names; `target_kind` takes its default.
    return (
        "INSERT INTO loom.knowledge_suite_results (org, namespace, suite, memory_key, "
        "content_sha256, suite_revision, case_ids, candidate, baseline, config, runner, "
        "recorded_at) VALUES "
        f"('o', '{namespace}', 'billing', '{key}', '{sha}', {revision}, {ids}, {candidate}, "
        f"['pass', '', 'fail'], {{'model': 'm-1'}}, '{runner}', '{at}')"
    )


def _read(*sets: str, sha: str = SHA, revision: int = 5) -> tuple[dict[str, Any] | None, bool]:
    local = LocalCH(ddl("knowledge_suite_results"), *sets)
    return asyncio.run(store.sets_for("o", "ns", KEY, "billing", sha, revision, ch=local))


@needs_clickhouse
def test_a_tie_on_the_time_takes_the_worse_set() -> None:
    """A passing set does not hide a failing one recorded at the same instant, and a
    set with a case that could not run is taken before a clean one."""
    at = "2026-10-22 09:30:00.000"
    clean = _set(["pass", "pass", "pass"], at, runner="clean")
    outage = _set(["pass", "unavailable", "pass"], at, runner="outage")
    failing = _set(["pass", "pass", "fail"], at, runner="failing")
    for order in ([clean, outage, failing], [failing, outage, clean], [outage, failing, clean]):
        deciding, other = _read(*order)
        assert deciding is not None and other is False
        assert deciding["runner"] == "failing" and int(deciding["failed"]) == 1
        assert (int(deciding["sets"]), int(deciding["failed_sets"])) == (3, 1)
    for order in ([clean, outage], [outage, clean]):
        deciding, _ = _read(*order)
        assert deciding is not None and deciding["runner"] == "outage"
        assert (int(deciding["passed"]), int(deciding["unavailable"])) == (2, 1)


@needs_clickhouse
def test_the_newest_set_decides_and_earlier_failures_are_counted() -> None:
    """A retry until green reads `satisfied` and leaves its failed attempts counted."""
    sets = [
        _set(["fail", "pass", "pass"], "2026-10-22 09:00:00.000", runner="first"),
        _set(["pass", "fail", "pass"], "2026-10-22 09:10:00.000", runner="second"),
        _set(["pass", "pass", "pass"], "2026-10-22 09:20:00.000", runner="third"),
        # other content, an earlier revision, another key and another namespace
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", sha=OTHER_SHA),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", revision=4),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", key="billing/vat"),
        _set(["fail", "fail", "fail"], "2026-10-22 09:30:00.000", runner="x", namespace="other"),
    ]
    deciding, other = _read(*sets)
    assert deciding is not None and other is True
    assert deciding["runner"] == "third" and deciding["recorded_at"].startswith("2026-10-22 09:20")
    assert deciding["case_ids"] == ["card-number", "old-window", "refund-window"]
    assert deciding["candidate"] == ["pass", "pass", "pass"]
    assert deciding["baseline"] == ["pass", "", "fail"] and deciding["config"] == {"model": "m-1"}
    assert [int(deciding[k]) for k in ("passed", "failed", "unavailable")] == [3, 0, 0]
    assert (int(deciding["sets"]), int(deciding["failed_sets"])) == (3, 2)
    # content with no set of its own, beside sets for other content: none decides
    assert _read(*sets, sha="c" * 64) == (None, True)
    assert _read(*sets[:3], revision=6) == (None, True)
    assert _read() == (None, False)


# --- the surface ------------------------------------------------------------------------


def test_the_result_ops_are_admin_only_and_kept_off_mcp() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.transport import mcp_op

    for name in OPS:
        op = OPERATIONS_BY_NAME[name]
        assert name in _MCP_HIDDEN_OPS and op.maturity == "experimental"
        assert op.required_role is Role.ADMIN and op.idempotent
        refusal = mcp_op.hidden_refusal(name, None)
        assert refusal is not None and refusal["code"] == "OP_NOT_ON_MCP"
        # a token narrowed below the namespace is refused at the gate
        assert not honours_read_scope(name)
    refusal = mcp_op.hidden_refusal("knowledge.suites.submit_results", None)
    assert refusal is not None and refusal["instead"] == "a runner records results; nothing to call"


def test_a_submit_and_a_read_take_their_rate_classes() -> None:
    from server.core.ratelimit import op_class_for

    assert op_class_for("knowledge.suites.submit_results") == "knowledge.add"
    assert op_class_for("knowledge.suites.results") == "knowledge.read"
