"""The content profile's fault cases (scripts/gates/testsupport/fault_gate/cases.py): every
planned case has one owner, and the registry refuses a case registered twice, one its
owner's plan does not name and one that does not declare what its fault acts on."""

from __future__ import annotations

from collections import Counter

import pytest

from scripts.gates.testsupport.fault_gate import cases
from scripts.gates.testsupport.fault_gate.cases import Case, CaseRefused
from scripts.gates.testsupport.fault_gate.schedule import Phase


def _case(name: str, owner: str, *targets: str) -> Case:
    return Case(name, owner, f"{name} is planted", targets, Phase(name, 1))


def test_every_planned_case_belongs_to_exactly_one_owner() -> None:
    names = Counter(name for planned in cases.PLAN.values() for name in planned)
    assert [name for name, n in names.items() if n > 1] == []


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
    proxied = _case("stale-lease-address", "content-writers", "proxy", "postgres")
    assert list(cases.registry((proxied,))) == ["stale-lease-address"]
