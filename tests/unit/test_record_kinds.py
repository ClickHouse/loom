"""The kinds of development knowledge are declared once (`record_kinds`), a row's state is
read from its own tags, and the SQL twins of that read are built from the same constants."""

from __future__ import annotations

import re

import pytest

from server.memory.api.models_kinds import KindState, kind_state
from server.memory.domain import record_kinds as rk
from server.memory.domain.memory_types import (
    DEFINITION,
    JUDGED_ALONE_TYPES,
    KEY_IDENTIFIED_TYPES,
    KIND_TYPES,
    judged_alone,
)
from tests.unit.kinds_rows import TAG_CASES, head, row


def test_kinds_are_the_kind_types() -> None:
    assert set(rk.KINDS) == KIND_TYPES
    assert all(spec.schema == spec.kind == name for name, spec in rk.KINDS.items())
    assert rk.NON_DECISION_KINDS == KIND_TYPES - {"decision"}


def test_key_identified_types_hold_every_kind() -> None:
    assert KIND_TYPES | {DEFINITION} == KEY_IDENTIFIED_TYPES


def test_judged_alone_types_are_the_three_kinds_and_definition() -> None:
    assert JUDGED_ALONE_TYPES == rk.NON_DECISION_KINDS | {DEFINITION}
    assert judged_alone(row("experiment")) and judged_alone(head("hypothesis"))
    assert not judged_alone(row("decision")) and not judged_alone({"memory_type": None})


@pytest.mark.parametrize(
    ("memory_type", "tags", "state"),
    [
        ("semantic", ["kind-status:refuted"], None),
        ("requirement", [], rk.State("requirement", "")),
        ("requirement", ["kind-status:open"], rk.State("requirement", "")),
        ("hypothesis", [], rk.State("hypothesis", "open")),
        (
            "hypothesis",
            [
                "kind-status:refuted",
                "kind-status-by:exp:ledger-latency",
                "kind-status-on:2026-12-14",
            ],
            rk.State("hypothesis", "refuted", "exp:ledger-latency", "2026-12-14"),
        ),
        (
            "experiment",
            ["kind-status:planned", "kind-status-by:writer"],
            rk.State("experiment", "planned"),
        ),
        (
            "requirement",
            ["set-aside:scope", "set-aside-on:2026-12-15", "set-aside-note:not this quarter"],
            rk.State(
                "requirement",
                "",
                set_aside=rk.SetAsideFacts("scope", "not this quarter", "2026-12-15"),
            ),
        ),
    ],
)
def test_state_of_reads_each_case(
    memory_type: str, tags: list[str], state: rk.State | None
) -> None:
    assert rk.state_of(memory_type, tags) == state


def test_a_decision_reads_its_stage() -> None:
    assert rk.state_of("decision", ["decision", "decision:proposed"]) == rk.State(
        "decision", "proposed"
    )
    assert rk.state_of("decision", ["decision"]) == rk.State("decision", "decided")
    # A decision's status comes from its stage tag, never from a status tag.
    assert rk.state_of("decision", ["kind-status:proposed"]) == rk.State("decision", "decided")


def test_a_decision_serves_kind_state_only_when_set_aside() -> None:
    assert kind_state("decision", ["decision", "decision:proposed"]) is None
    assert kind_state("semantic", ["set-aside:priority"]) is None
    served = kind_state(
        "decision", ["decision:proposed", "set-aside:priority", "set-aside-on:2026-12-15"]
    )
    assert served is not None and served.model_dump(mode="json") == {
        "kind": "decision",
        "status": "proposed",
        "status_by": "",
        "status_on": "",
        "set_aside": {"reason": "priority", "note": "", "on": "2026-12-15"},
    }
    assert kind_state("experiment", []) == KindState(kind="experiment", status="done")


def test_an_unknown_status_reads_the_default() -> None:
    assert rk.state_of("hypothesis", ["kind-status:maybe"]) == rk.State("hypothesis", "open")
    assert rk.state_of("experiment", ["kind-status:refuted"]) == rk.State("experiment", "done")


def test_an_untagged_experiment_reads_done() -> None:
    assert rk.state_of("experiment", ["tried"]) == rk.State("experiment", "done")


def test_refuted_wins_over_set_aside() -> None:
    state = rk.state_of("hypothesis", ["kind-status:refuted", "set-aside:scope"])
    assert state is not None and state.set_aside is not None
    assert rk.pursuit(state) == "refuted"
    assert rk.pursuit(rk.state_of("hypothesis", ["set-aside:scope"])) == "set_aside"
    assert rk.pursuit(None) == ""


def test_an_unknown_set_aside_reason_reads_other() -> None:
    state = rk.state_of("experiment", ["set-aside:dropped", "set-aside-note:too slow"])
    assert state is not None and state.set_aside == rk.SetAsideFacts("other", "too slow", "")


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
def test_state_value_and_cause_value_match_the_table(
    memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert rk.state_value(memory_type, tags) == state
    assert rk.cause_value(memory_type, tags) == cause


def test_sql_twins_name_only_constants() -> None:
    twins = [rk.state_sql(), rk.cause_sql("m"), rk.not_current_sql(), rk.NOT_CURRENT_SQL]
    text = " ".join(twins)
    for prefix in (rk.STATUS, rk.STATUS_BY, rk.SET_ASIDE, rk.SET_ASIDE_NOTE):
        assert f"'{prefix}'" in text
    offsets = {len(p) + 1 for p in (rk.STATUS, rk.STATUS_BY, rk.SET_ASIDE, rk.SET_ASIDE_NOTE)}
    assert {int(n) for n in re.findall(r"\b\d+\b", text)} <= offsets
    assert "m.tags" in rk.cause_sql("m") and "m.memory_type" in rk.cause_sql("m")
    assert rk.NOT_CURRENT_SQL == rk.not_current_sql()
