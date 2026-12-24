"""The fault gate: a Postgres-authority deployment from this checkout under one fixed timeline
of faults (schedule.py), judged by the oracle (oracle.py) on zero violations.

    python -m scripts.gates.fault_gate --profile postgres --out <dir> [--seed N] [--self-check]

--self-check runs setup, a short workload and one quiet erasure, then plants a defect for
each check (child.py `plant`) and passes only when the oracle names each of them and nothing
else: it shows the gate can fail, for a pull request that changes the gate. The full run
takes about three hours (schedule.JOB_TIMEOUT_MIN). The artifact directory holds the
ledger, the timeline, the phase times, the logs and the report (report.json); the exit
code is 0 on a pass, 1 on a violation or an overrun, 2 when setup failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from scripts.gates.testsupport.fault_gate import census, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    CH_PORTS,
    PEAK_GB,
    ROOT,
    Deployment,
    GateError,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, stop_times, write_artifact
from scripts.gates.testsupport.fault_gate.workload import Workload


def _sha() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()


async def _orgs(runner: Runner) -> None:
    """fg-admin, then the four workload orgs, placed on the cell by org.create."""
    url = runner.d.servers["A"].url
    for org in (schedule.ADMIN_ORG, *schedule.ORGS):
        a = await runner.wl.client.call(
            url, "org.create", {"name": org}, org=schedule.ADMIN_ORG, admin=True
        )
        if a.status != 200:
            raise GateError(f"org.create {org} answered {a.status} {a.code}")


async def _run(runner: Runner, phases: tuple[schedule.Phase, ...]) -> None:
    await _orgs(runner)
    for phase in phases:
        if phase.name in ("setup", "teardown"):
            continue
        await runner.run_phase(phase)
        if runner.d.peak_gb > PEAK_GB:
            raise GateError(f"peak memory {runner.d.peak_gb:.1f} GB passed {PEAK_GB:.0f} GB")


def _self_check_phases() -> tuple[schedule.Phase, ...]:
    S = schedule.Step
    return (
        schedule.Phase(
            "preload",
            8,
            (
                S("preload", args={"memories": 2_000, "chunks": 200, "turns": 40}),
                S("workload_start"),
            ),
        ),
        schedule.Phase("erase", 10, (S("erase_during", 30, args={"fault": "F1a"}), S("pause", 90))),
        schedule.Phase("quiesce", 10, (S("quiesce"),)),
    )


async def _self_check(runner: Runner) -> list[str]:
    """Plant one defect per check and return what the oracle should have named but did not,
    and every violation it named that no plant explains."""
    await _run(runner, _self_check_phases())
    wl = runner.wl
    erased = next(e for e in wl.ledger.erasures if e.scope_type == "user_id")
    keyed = [
        w
        for w in wl.ledger.writes
        if w.op == "memory.bulk_set" and w.acknowledged() and w.version and not erased.holds(w)
    ]
    covered = next((w for w in wl.ledger.writes if w.sentinel and erased.covers(w)), None)
    if len(keyed) < 2 or covered is None:
        return ["the short workload wrote too little to plant in"]
    lost, unsent = keyed[0], keyed[-1]
    planted = {
        "lost": list(lost.ident()),
        "unsent": list(unsent.ident()),
        "scope": {
            "org": erased.org,
            "namespace": covered.namespace,
            "user_id": erased.value,
            "text": covered.sentinel,
        },
        "ch_ports": list(CH_PORTS),
    }
    await asyncio.to_thread(runner.d.child, "plant", planted)
    runner.phase = "self-check"
    await runner.oracle()
    found = runner.report["oracles"][-1]["violations"]
    expected = {
        "I1": f"request {lost.request}",
        "R": "/".join(unsent.ident()),
        "I2": "covered sentinel in ch",
    }
    missing = [
        f"{inv}: {ref}"
        for inv, ref in expected.items()
        if not any(v.startswith(inv) and ref in v for v in found)
    ]
    lost_key, unsent_key = "/".join(lost.ident()), "/".join(unsent.ident())
    explained = (
        lost_key,
        unsent_key,
        f"request {lost.request}",
        "planted",
        covered.sentinel,
        f"I2 {erased.id}: ",
    )
    stray = [v for v in found if not any(x in v for x in explained)]
    return [f"not named: {m}" for m in missing] + [f"unexplained: {v}" for v in stray]


def _timeline(out: Path, seed: int, run_id: str, phases: tuple[schedule.Phase, ...]) -> None:
    """The timeline, the seed and the build, recorded before anything starts."""
    record = {
        "seed": seed,
        "sha": _sha(),
        "run_id": run_id,
        "phases": [
            {"name": p.name, "budget_min": p.budget_min, "steps": [s.__dict__ for s in p.steps]}
            for p in phases
        ],
    }
    (out / "timeline.json").write_text(json.dumps(record, indent=2, default=str))


async def _main(
    args: argparse.Namespace, out: Path, run_id: str, seed: int, phases: tuple[schedule.Phase, ...]
) -> int:
    d = Deployment(run_id, out)
    wl: Workload | None = None
    runner: Runner | None = None
    code = 0
    try:
        start = time.monotonic()
        times = await asyncio.to_thread(d.setup)
        urls = {name: s.url for name, s in d.servers.items()}
        wl = Workload(seed, urls, out)
        runner = Runner(d, wl, seed)
        runner.report["setup"] = {
            **{k: round(v, 1) for k, v in times.items()},
            "lowered": d.facts["lowered"],
            "off": d.facts["off"],
            "D_s": d.facts["d_s"],
        }
        if times["setup"] / 60 > phases[0].budget_min:
            runner.report["overruns"].append(
                f"setup: {times['setup'] / 60:.1f} min of {phases[0].budget_min}"
            )
        if args.self_check:
            problems = await _self_check(runner)
            runner.report["self_check"] = problems
            code = 1 if problems else 0
        else:
            await _run(runner, phases)
            violations = [v for o in runner.report["oracles"] for v in o["violations"]]
            code = 1 if violations or runner.report["overruns"] else 0
        runner.report["elapsed_min"] = round((time.monotonic() - start) / 60, 1)
    except (GateError, subprocess.TimeoutExpired) as e:
        print(f"fault gate: {e}", file=sys.stderr)
        if runner is not None:
            runner.report["error"] = str(e)
        code = 2
    finally:
        if wl is not None:
            await wl.stop()
            await wl.client.close()
            wl.ledger.dump(out / "ledger.jsonl")
        d.teardown()
        if runner is not None and wl is not None:
            runner.report["stop_times"] = stop_times(runner.marks, wl.ledger.writes)
            runner.report["peak_gb"] = round(d.peak_gb, 1)
            write_artifact(out / "report.json", runner)
    print(json.dumps({"exit": code, "report": str(out / "report.json")}))
    return code


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--profile", choices=["postgres"], required=True, help="The storage profile to run"
    )
    p.add_argument("--out", required=True, help="The artifact directory")
    p.add_argument("--seed", type=int, help="The workload's seed (default: random, recorded)")
    p.add_argument("--run-id", default="", help="The id every container and process carries")
    p.add_argument(
        "--self-check", action="store_true", help="Plant one defect per check and expect each named"
    )
    args = p.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    problems = census.check(ROOT)
    if problems:
        print("fault gate census:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    run_id = args.run_id or secrets.token_hex(4)
    seed = args.seed if args.seed is not None else int.from_bytes(os.urandom(4), "big")
    phases = schedule.timeline(seed)
    _timeline(out, seed, run_id, phases)
    return asyncio.run(_main(args, out, run_id, seed, phases))


if __name__ == "__main__":
    raise SystemExit(main())
