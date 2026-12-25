"""The content profile's fault cases (scripts/gates/testsupport/fault_gate/cases.py): every
planned case has one owner, the registry refuses a case registered twice, one its owner's
plan does not name and one that does not declare what its fault acts on, and every case runs
at every rung, a fault on Loom's side of a store connection through the fault proxy."""

from __future__ import annotations

from collections import Counter

import pytest

from scripts.gates.testsupport.fault_gate import cases
from scripts.gates.testsupport.fault_gate.cases import Case, CaseRefused
from scripts.gates.testsupport.fault_gate.schedule import Phase


def _case(name: str, owner: str, *targets: str) -> Case:
    return Case(name, owner, targets, Phase(name, 1))


def test_every_planned_case_belongs_to_exactly_one_owner() -> None:
    names = Counter(name for planned in cases.PLAN.values() for name in planned)
    assert [name for name, n in names.items() if n > 1] == []
    assert all(statement for planned in cases.PLAN.values() for statement in planned.values())


def test_every_owned_mechanism_names_an_owner_with_cases() -> None:
    assert set(cases.OWNED.values()) <= set(cases.PLAN)
    assert {kind for kind, _ in cases.OWNED} == {"table", "lease", "worker"}


def test_the_registered_cases_pass_the_registry() -> None:
    assert cases.registry(cases.CASES.values()) == dict(cases.CASES)


def test_a_case_registered_twice_is_refused() -> None:
    case = _case("masking-killed", "content-erasure-scopes", "process")
    with pytest.raises(CaseRefused, match="masking-killed is registered twice"):
        cases.registry((case, case))


def test_a_case_another_owner_plans_is_refused() -> None:
    case = _case("masking-killed", "content-writers", "process")
    with pytest.raises(CaseRefused, match="not a case of content-writers"):
        cases.registry((case,))


def test_a_case_with_no_target_or_an_unknown_one_is_refused() -> None:
    with pytest.raises(CaseRefused, match="does not declare what its fault acts on"):
        cases.registry((_case("masking-killed", "content-erasure-scopes"),))
    with pytest.raises(CaseRefused, match="unknown targets"):
        cases.registry((_case("masking-killed", "content-erasure-scopes", "kernel"),))


def test_every_case_runs_at_every_rung_and_proxied_faults_go_through_the_proxy() -> None:
    proxied = _case("stale-lease-address", "content-writers", "proxy")
    service = _case("shard-restored", "content-backup-restore", "clickhouse", "process")
    for case in cases.registry((proxied, service)).values():
        assert list(cases.legs(case)) == ["L", "H1", "H2", "H3"]
    assert {leg for legs in cases.legs(proxied).values() for leg in legs} == {
        "the run's fault proxies",
        "the rung's fault proxy sidecars",
    }
    legs = cases.legs(service)
    assert legs["L"] == ("the run's ClickHouse containers", "the run's Loom processes")
    for rung in ("H1", "H2", "H3"):
        assert legs[rung] == ("ClickHouse services of the rung's own", "the rung's Loom pods")
