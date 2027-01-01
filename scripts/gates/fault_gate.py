"""The fault gate: a deployment from this checkout under one fixed timeline of faults
(schedule.py), judged by the oracle (oracle.py) on zero violations.

    python -m scripts.gates.fault_gate --profile postgres|clickhouse|lite|content
        --out <dir> [--seed N] [--self-check] [--faults-section <file>]
    python -m scripts.gates.fault_gate --target hosted --rung <name> --out <dir> [--seed N]
    python -m scripts.gates.fault_gate --target kept --results <file> --out <dir>
        [--seed N] [--faults-section <file>]

The profile picks the deployment (deployment.py) and the faults its mode has: the Postgres
authority beside two ClickHouse replicas, ClickHouse-only on the same two replicas, Loom
Lite on embedded chDB, or the Postgres authority's deployment beside content shards.
--self-check runs setup, a short workload and quiet erasures, then plants violations of the
invariants and of the store comparison the profile checks (child.py `plant`, a read handed
another org's text and, on content shards, a cold search and a failed backup) and passes
only when the oracle names each of them and nothing else: it shows the gate can fail, for a
pull request that changes the gate. A full run takes up to an hour on Lite and five to six
on the others: each phase has its budget (schedule.py), and their sum is within the job's
timeout (schedule.JOB_TIMEOUT_MIN). The artifact directory holds the ledger, the timeline,
the phase times, the logs and the report (report.json); the exit code is 0 on a pass, 1 on a
violation, an overrun or an `unproven` entry (a fault that tested nothing or not all it
should, or no read of a key judged), 2 when setup or the harness failed. With
`--faults-section` a content run also writes its cases as the content scale ladder's faults
section (cases.py `faults_section`), whatever its outcome: a case it did not judge is not
held.

`--target hosted` runs the fault timeline against a Postgres-authority cell on hosted
services at a rung of the validation ladder, at the load of its row in rungs.py, from a Job
in the cell's namespace (hosted.py, .github/workflows/fault-gate-hosted.yml). It refuses a
rung with no row or without its timed budgets, starts only with every endpoint and
credential hosted.REQUIRED names in its environment, and fails when the cell holds well
short of the row's documents or the steady phase offers short of its load. Each run names
its orgs from its run id (rungs.org_names).

`--target kept` runs the content profile with its shards on the ClickHouse Cloud services a
hosted rung of the content scale ladder kept, which `--results` names (kept.py).
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import secrets
import subprocess
import sys
import time
import traceback
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

# The workload builds a person's erasure with the SDK, which `uv sync` does not install.
sys.path.append(str(Path(__file__).resolve().parents[2] / "sdk" / "python"))

from scripts.gates.testsupport.fault_gate import (
    cases,
    census,
    hosted,
    kept,
    oracle,
    rungs,
    schedule,
    shard_backups,
)
from scripts.gates.testsupport.fault_gate.child import SEALED_PLANT
from scripts.gates.testsupport.fault_gate.deployment import (
    PEAK_GB,
    PROFILES,
    ROOT,
    Deployment,
    GateError,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, write_artifact
from scripts.gates.testsupport.fault_gate.workload import AGENT, Workload, sign_as_the_servers


def _sha() -> str:
    """The checkout's commit, or in the gate image (no checkout) the commit the Loom image
    was built at."""
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    return sha or os.environ.get("LOOM_BUILD_COMMIT", "")


async def _hosted(out: Path, run_id: str, seed: int, rung: rungs.Rung) -> int:
    """The timeline at a hosted rung, held to the rung's job timeout. A step's own timeout
    is a harness error, not the run's overrun."""
    assert rung.oracle_budget_min is not None and rung.job_timeout_min is not None
    sign_as_the_servers(os.environ["LOOM_JWT_SECRET"])
    d = hosted.HostedDeployment(run_id, out, os.environ)
    wl = Workload(
        seed,
        {"A": d.url},
        out,
        orgs=rung.org_names(run_id),
        rates={"write": rung.write_rates(), "read": rung.read_rates()},
        # A connection for each request a second the row offers.
        connections=int(sum(rung.offered().values())),
        preload=schedule.PRELOAD_HOSTED,
        bounded=True,
    )
    runner = hosted.HostedRunner(d, wl, seed, rung)
    runner.report["rung"] = dataclasses.asdict(rung)
    code = 0
    start = time.monotonic()
    try:
        setup = await asyncio.to_thread(d.setup)
        runner.report["setup"] = {k: round(v, 1) for k, v in setup.items()}
        runner.lease_ttl_s = d.lease_ttl_s
        phases = schedule.hosted(seed, rung.oracle_budget_min.value, d.lease_ttl_s)
        if schedule.total_budget_min(phases) >= rung.job_timeout_min.value:
            raise GateError(f"rung {rung.name}'s phases outlast its job timeout")
        short = rung.short_of_documents(d.documents)
        if short:
            raise GateError(short)
        _timeline(out, f"hosted:{rung.name}", seed, run_id, phases)
        await hosted.create_orgs(wl, d.url, rungs.admin_org(run_id))
        budget_s = rung.job_timeout_min.value * 60 - (time.monotonic() - start)
        try:
            async with asyncio.timeout(budget_s) as limit:
                await _phases(runner, phases)
        except TimeoutError:
            if not limit.expired():
                raise
            runner.report["overruns"].append(f"the run passed its {rung.job_timeout_min.value} min")
        runner.judge_faults()
        code = runner.exit_code()
        runner.report["elapsed_min"] = round((time.monotonic() - start) / 60, 1)
    except (GateError, subprocess.TimeoutExpired) as e:
        print(f"fault gate: {e}", file=sys.stderr)
        runner.report["error"] = str(e)
        code = 2
    except Exception as e:  # noqa: BLE001 — a broken harness exits 2, never as a violation's 1
        traceback.print_exc()
        print(f"fault gate: harness error: {type(e).__name__}: {e}", file=sys.stderr)
        runner.report["error"] = f"harness: {type(e).__name__}: {e}"
        code = 2
    finally:
        await wl.stop()
        await wl.client.close()
        wl.ledger.dump(out / "ledger.jsonl")
        d.teardown()
        write_artifact(out / "report.json", runner)
    print(json.dumps({"exit": code, "report": str(out / "report.json")}))
    return code


async def _run(runner: Runner, phases: tuple[schedule.Phase, ...]) -> None:
    await hosted.create_orgs(runner.wl, runner.d.servers["A"].url, schedule.ADMIN_ORG)
    await _phases(runner, phases)


async def _phases(runner: Runner, phases: tuple[schedule.Phase, ...]) -> None:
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


def plant_writes(
    writes: Sequence[oracle.Write], erased: oracle.Erasure
) -> tuple[oracle.Write, oracle.Write] | None:
    """The self-check's lost and unsent writes: memory.bulk_set entries acknowledged at a
    version outside the erased scope, each of a key no other write wrote, since the oracle
    names the newest write of a key. The lost head moves into the erased scope, so it is of
    the erased org."""
    written = Counter(w.ident() for w in writes if w.op in oracle.MEMORY_WRITES)
    keyed = [
        w
        for w in writes
        if w.op == "memory.bulk_set"
        and w.acknowledged()
        and w.version
        and not erased.holds(w)
        and written[w.ident()] == 1
    ]
    lost = next((w for w in keyed if w.org == erased.org), None)
    if lost is None or keyed[-1] is lost:
        return None
    return lost, keyed[-1]


async def _self_check(runner: Runner) -> list[str]:
    """Plant a violation of each check and return what the oracle should have named but
    did not, and every violation it named that no plant explains."""
    await _run(runner, _self_check_phases())
    wl = runner.wl
    erased = next(e for e in wl.ledger.erasures if e.scope_type == "user_id")
    plants = plant_writes(wl.ledger.writes, erased)
    covered = next((w for w in wl.ledger.writes if w.sentinel and erased.covers(w)), None)
    foreign = next(
        (w for w in wl.ledger.writes if w.org != erased.org and w.sentinel and w.acknowledged()),
        None,
    )
    if plants is None or covered is None or foreign is None:
        return ["the short workload wrote too little to plant in"]
    lost, unsent = plants
    planted = {
        "lost": list(lost.ident()),
        "unsent": list(unsent.ident()),
        "scope": {
            "org": erased.org,
            "namespace": covered.namespace,
            "user_id": erased.value,
            "text": covered.sentinel,
        },
        "ch_ports": list(runner.d.ch_ports),
    }
    await asyncio.to_thread(runner.d.child, "plant", planted)
    # Another org's text, read back by a reader of the erased org.
    namespace = schedule.NAMESPACES[1]
    body = {
        "org": erased.org,
        "namespace": namespace,
        "agent": AGENT,
        "memory_key": "planted-foreign",
        "value": f"{foreign.sentinel} planted",
        "labels": [],
    }
    url = runner.d.servers["A"].url
    a = await wl.client.call(url, "memory.set", body, org=erased.org, writes_in=namespace)
    if a.status != 200:
        return [f"the cross-org plant answered {a}"]
    await wl.read(schedule.Op("memory.get", erased.org, namespace, "-", "-", "planted-foreign"))
    leak = wl.ledger.reads[-1]
    # On content shards, a search statement that reads a scanned table cold.
    cold = await asyncio.to_thread(runner.d.plant_cold_read)
    unsaved = await asyncio.to_thread(runner.d.plant_failed_backup)
    runner.phase = "self-check"
    await runner.oracle()
    found = runner.report["oracles"][-1]["violations"]
    expected = [
        ("I1", oracle.request_ref(lost)),
        ("I2", "covered sentinel in ch"),
        # The erasure's own census run again: it counts the planted rows.
        ("I2", f"{erased.id}: "),
        ("I3", oracle.read_ref(leak)),
    ]
    # R names the key whose ClickHouse rows went: the unsent one's from both replicas under
    # the Postgres authority, the lost one's from replica 1 alone under ClickHouse-only.
    # Lite holds one copy, whose loss is I1's alone.
    if runner.d.two_stores:
        expected += [
            ("R", f" {'/'.join(unsent.ident())}: "),
            ("I2", "covered sentinel in pg:loom.memory_current"),
            ("I2", "covered sentinel in pg:loom.working_memory"),
        ]
    elif len(runner.d.ch_ports) > 1:
        expected.append(("R", f" {'/'.join(lost.ident())}: "))
    if cold:
        # Named for its object-store read: its mark cache miss alone would not show that the
        # gate reads the cache log.
        scanned = "read a scanned table: vector_codes/"
        expected.append(("I4", f"statement {cold} on pooled-1 (knowledge.search): {scanned}"))
    if unsaved:
        expected.append(("I5", f"{shard_backups.shard_ref(unsaved)}: failed: "))
    missing = [
        f"{inv}: {ref}"
        for inv, ref in expected
        if not any(v.startswith(f"{inv} ") and ref in v for v in found)
    ]
    explained = (
        f" {'/'.join(lost.ident())}: ",
        f" {'/'.join(unsent.ident())}: ",
        oracle.request_ref(lost),
        oracle.request_ref(unsent),
        oracle.request_ref(covered),
        oracle.read_ref(leak),
        f"/{SEALED_PLANT}: ",
        "/planted: ",
        f"I2 {erased.id}: ",
        *([f"statement {cold} on pooled-1"] if cold else []),
        *([f"/fg-plant-{runner.d.run_id}/"] if unsaved else []),
    )
    stray = [v for v in found if not any(x in v for x in explained)]
    return [f"not named: {m}" for m in missing] + [f"unexplained: {v}" for v in stray]


def _timeline(
    out: Path, profile: str, seed: int, run_id: str, phases: tuple[schedule.Phase, ...]
) -> None:
    """The profile, the timeline, the seed and the build, recorded before anything
    starts."""
    record = {
        "profile": profile,
        "seed": seed,
        "sha": _sha(),
        "run_id": run_id,
        "phases": [
            {"name": p.name, "budget_min": p.budget_min, "steps": [s.__dict__ for s in p.steps]}
            for p in phases
        ],
    }
    (out / "timeline.json").write_text(json.dumps(record, indent=2, default=str))


def write_faults_section(path: Path, runner: Runner | None) -> None:
    """The content run's cases as the content scale ladder's faults section; with no runner,
    since setup failed, none of them held."""
    section = cases.faults_section(runner.report if runner is not None else {})
    path.write_text(json.dumps(section, indent=2) + "\n")


async def _main(
    args: argparse.Namespace,
    out: Path,
    d: Deployment,
    seed: int,
    phases: tuple[schedule.Phase, ...],
) -> int:
    wl: Workload | None = None
    runner: Runner | None = None
    code = 0
    try:
        start = time.monotonic()
        times = await asyncio.to_thread(d.setup)
        urls = {name: s.url for name, s in d.servers.items()}
        preload = schedule.PRELOAD_PG if d.two_stores else schedule.PRELOAD
        wl = Workload(seed, urls, out, preload=preload)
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
            runner.judge_faults()
            code = runner.exit_code()
        runner.report["elapsed_min"] = round((time.monotonic() - start) / 60, 1)
    except (GateError, subprocess.TimeoutExpired) as e:
        print(f"fault gate: {e}", file=sys.stderr)
        if runner is not None:
            runner.report["error"] = str(e)
        code = 2
    except Exception as e:  # noqa: BLE001 — a broken harness exits 2, never as a violation's 1
        traceback.print_exc()
        print(f"fault gate: harness error: {type(e).__name__}: {e}", file=sys.stderr)
        if runner is not None:
            runner.report["error"] = f"harness: {type(e).__name__}: {e}"
        code = 2
    finally:
        if wl is not None:
            await wl.stop()
            await wl.client.close()
            wl.ledger.dump(out / "ledger.jsonl")
        d.teardown()
        if runner is not None and wl is not None:
            runner.report["peak_gb"] = round(d.peak_gb, 1)
            write_artifact(out / "report.json", runner)
        if args.faults_section:
            write_faults_section(Path(args.faults_section), runner)
    print(json.dumps({"exit": code, "report": str(out / "report.json")}))
    return code


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--target", choices=("local", "hosted", "kept"), default="local")
    p.add_argument("--profile", choices=schedule.PROFILES, help="The storage profile, locally")
    p.add_argument("--rung", help="The hosted rung (rungs.py) to run at, with --target hosted")
    p.add_argument(
        "--results",
        help="With --target kept, the hosted rung's results that name its kept services",
    )
    p.add_argument("--out", required=True, help="The artifact directory")
    p.add_argument("--seed", type=int, help="The workload's seed (default: random, recorded)")
    p.add_argument("--run-id", default="", help="The id every container and process carries")
    p.add_argument(
        "--self-check",
        action="store_true",
        help="Plant a violation of each check, expect each named",
    )
    p.add_argument(
        "--faults-section",
        metavar="FILE",
        help="With the content profile, write its cases as the content scale ladder's faults "
        "section",
    )
    args = p.parse_args()
    if args.target == "kept":
        if not args.results or args.self_check or args.profile not in (None, "content"):
            p.error("--target kept runs the content profile: it takes --results, no --self-check")
        args.profile = "content"
    if args.faults_section and (
        args.target == "hosted" or args.profile != "content" or args.self_check
    ):
        p.error(
            "--faults-section writes the content profile's cases: it takes --profile content "
            "or --target kept, without --self-check"
        )
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    run_id = args.run_id or secrets.token_hex(4)
    seed = args.seed if args.seed is not None else int.from_bytes(os.urandom(4), "big")
    if args.target == "hosted":
        problems = [] if not args.self_check else ["--self-check runs locally only"]
        try:
            rung = rungs.rung(args.rung or "")
        except rungs.RungRefused as e:
            problems.append(str(e))
        problems += [f"{name} is unset" for name in hosted.missing(os.environ)]
        if problems:
            print("fault gate refuses to start:\n  " + "\n  ".join(problems), file=sys.stderr)
            return 2
        return asyncio.run(_hosted(out, run_id, seed, rung))
    if args.profile is None:
        p.error("--profile is required with --target local")
    problems = census.check(ROOT)
    if problems:
        print("fault gate census:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    sign_as_the_servers()
    if args.target == "kept":
        try:
            d: Deployment = kept.KeptDeployment(
                run_id, out, json.loads(Path(args.results).read_text())
            )
        except (OSError, ValueError, GateError) as e:
            print(f"fault gate refuses to start: {e}", file=sys.stderr)
            return 2
    else:
        d = PROFILES[args.profile](run_id, out)
    phases = schedule.timeline(seed, args.profile)
    label = "kept:content" if args.target == "kept" else args.profile
    _timeline(out, label, seed, run_id, phases)
    return asyncio.run(_main(args, out, d, seed, phases))


if __name__ == "__main__":
    raise SystemExit(main())
