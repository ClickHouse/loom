"""The content profile's fault cases (scripts/gates/testsupport/fault_gate/cases.py): every
planned case has one owner, and the registry refuses a case registered twice, one its
owner's plan does not name and one that does not declare what its fault acts on. A content
run's report, as the content scale ladder's faults section, holds a case only when the run
judged it and it breached no invariant, and keeps the seconds a case timed a replica back to
warm."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from typing import cast

import pytest

from bench import content_scale_gates as gates
from bench.content_scale_gates import Check
from scripts.gates import fault_gate
from scripts.gates.testsupport.fault_gate import cases
from scripts.gates.testsupport.fault_gate.cases import Case, CaseRefused
from scripts.gates.testsupport.fault_gate.deployment import ContentDeployment, GateError
from scripts.gates.testsupport.fault_gate.faults import Runner
from scripts.gates.testsupport.fault_gate.schedule import Phase
from scripts.gates.testsupport.fault_gate.workload import Workload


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


# -- the content scale ladder's faults section ---------------------------------------------


async def _run_cases(problems: dict[str, list[str]]) -> Runner:
    """Each registered case run as the content profile runs it, its child answering
    `problems` (none for a case it does not name), then the oracle's record of the
    violations they left."""
    d = object.__new__(ContentDeployment)
    d.shard_ports = {"pooled-1": 1}
    d.child = lambda command, payload: {
        "invariant": "I3",
        "problems": problems.get(payload["case"], []),
    }
    runner = Runner(d, cast(Workload, None), 0)
    for name, case in cases.CASES.items():
        runner.phase = name  # as run_phase sets it
        await runner.child_case(**case.phase.steps[0].args)
    runner.report["oracles"].append({"violations": [str(v) for v in runner.violations]})
    return runner


async def test_a_breached_invariant_leaves_its_case_not_held_and_the_others_held() -> None:
    breached, quiet = "feed-gap", "rewound-sequence"
    runner = await _run_cases({breached: ["a revoked reader was admitted"]})
    runner.fact("warm_s", 12.5)  # the last case's phase timed a replica back to warm
    last = list(cases.CASES)[-1]

    section = cases.faults_section(runner.report)

    assert set(section["cases"]) == set(cases.CASES)
    assert section["cases"][breached] == {"held": False, "warm_s": None}
    assert section["cases"][quiet] == {"held": True, "warm_s": None}
    assert section["cases"][last]["warm_s"] == 12.5
    # The section is what the faults gate reads.
    found = gates.faults({"faults": section}, gates.Model())
    assert found.verdict == "fail"
    assert [c.name for c in found.checks if c.verdict == "fail"] == [breached]
    assert Check(f"{last}: back to warm", "recorded", "12.5 s") in found.checks


async def test_a_run_whose_cases_all_held_passes_the_gate() -> None:
    runner = await _run_cases({})
    section = cases.faults_section(runner.report)
    assert all(c["held"] for c in section["cases"].values())
    assert gates.faults({"faults": section}, gates.Model()).verdict == "pass"


async def test_a_violation_no_case_names_leaves_no_case_held() -> None:
    runner = await _run_cases({})
    runner.report["oracles"].append({"violations": ["I1 request r-1: an acknowledged write lost"]})
    section = cases.faults_section(runner.report)
    assert not any(c["held"] for c in section["cases"].values())


@pytest.mark.parametrize("ended", ["error", "no oracle", "case not run"])
async def test_a_case_the_run_did_not_judge_is_not_held(ended: str) -> None:
    runner = await _run_cases({})
    report = runner.report
    name = next(iter(cases.CASES))
    if ended == "error":
        report["error"] = "harness: RuntimeError: a shard stopped answering"
    elif ended == "no oracle":
        report["oracles"] = []
    else:
        del report["faults"][name]
    held = {n: c["held"] for n, c in cases.faults_section(report)["cases"].items()}
    others = [h for n, h in held.items() if n != name]
    assert not held[name]
    # A case that did not run leaves the others judged; an unjudged run leaves none held.
    assert all(others) if ended == "case not run" else not any(others)


def test_a_content_run_whose_setup_failed_writes_every_case_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def __init__(self, run_id: str, out: Path) -> None:
            pass

        def setup(self) -> None:
            raise GateError("no shard answered")

        def teardown(self) -> None:
            pass

    monkeypatch.setitem(fault_gate.PROFILES, "content", Broken)
    out = tmp_path / "faults.json"
    args = argparse.Namespace(profile="content", self_check=False, faults_section=str(out))

    assert asyncio.run(fault_gate._main(args, tmp_path, "r", 1, ())) == 2
    found = json.loads(out.read_text())
    assert found == {"cases": {n: {"held": False, "warm_s": None} for n in cases.CASES}}


@pytest.mark.parametrize(
    "argv",
    [
        ["--profile", "postgres"],
        ["--profile", "content", "--self-check"],
        ["--target", "hosted", "--rung", "H1"],
    ],
    ids=["another-profile", "self-check", "hosted"],
)
def test_the_faults_section_is_the_content_profiles_alone(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    section = ["--faults-section", str(tmp_path / "faults.json")]
    monkeypatch.setattr(sys, "argv", ["fault_gate", *argv, "--out", str(tmp_path), *section])
    with pytest.raises(SystemExit) as refused:
        fault_gate.main()
    assert refused.value.code == 2
    assert "--faults-section writes the content profile's cases" in capsys.readouterr().err
