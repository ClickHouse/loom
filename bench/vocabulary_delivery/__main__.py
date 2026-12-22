"""Vocabulary delivery bench: are a team's terms told to a coding agent when its prompt or
the file it opens names them, within their token budgets, and at no cost where a
namespace has no terms?

    PYTHONPATH=$PWD .venv/bin/python -m bench.vocabulary_delivery --dry --out <file>
    PYTHONPATH=$PWD .venv/bin/python -m bench.vocabulary_delivery --prepare-repo
    PYTHONPATH=$PWD .venv/bin/python -m bench.vocabulary_delivery \\
        --base-url http://127.0.0.1:7777 --token $T \\
        --out /tmp/vocabulary_delivery.json [--drift]
    PYTHONPATH=$PWD .venv/bin/python -m bench.vocabulary_delivery --agent --dry-run
    PYTHONPATH=$PWD .venv/bin/python -m bench.vocabulary_delivery --agent --max-usd 5 \\
        --base-url http://127.0.0.1:7777 --token $T --out <file>

The fixture (`fixture/`) is an invented service: its repository, 24 terms, the memories
the arms share, 120 questions in eight strata and the drift lane's edits. A live run
commits the repository to `--repo-dir` (the git_dir the server's LOOM_CODE_REPOS_JSON
names for `--repo`), indexes it with `loom code backfill --no-fetch` in this shell's
environment, which must be the server's, and starts throwaway `bench-vocab-*`
namespaces, erased when it ends (`--keep-namespaces` keeps them). `--prepare-repo` only
commits the repository and prints the LOOM_CODE_REPOS_JSON to start the server with.

Every question is served in four arms, their order alternating per repeat (`arms.py`):
`off` (memories only), `on` (memories and terms), `dump` (every term's line on every
prompt, unbudgeted) and `matched` (the recall given the tokens `on` spent, its `top_k`
raised to fill them). The hooks' own functions serve each prompt and file read: a node
process imports the plugin's library and replays the events (`plugin_driver.mjs`), and
this process posts every request it asks for. Each `off` pack is sent again to a
namespace without terms (with no vocabulary field) and to one whose terms have no notes
or refs, and compared byte for byte.

Metrics per arm and stratum: reached (the term's name and notes, or a ref the question
asks for, read verbatim), wrong_sense, false_trigger, vocabulary tokens and tokens per
reached term, and the `on - off` delta of reached with its clustered bootstrap interval.

Gates (exit 1, each printed with its receipts): no arm with more failed requests than
`--gate-failure-limit` allows, zero overhead of the pack and of the plugin, the index,
prompt and file budgets, reached on the ambiguous questions, no request under the
manifest caps, the hooks' parse and match cost at the caps, and, with `--drift`, the
drift lane's precision and recall. Exit 2 is a usage error. `--agent` starts only when
every gate passed: a run that exits 1 is not one to publish, so its paid comparison
would buy nothing. The exit code then follows the paid arm's paired verdict: 1 on fail,
3 when withheld or unresolved. The verdict's block, with its reason, prints with or
without `--gate`.

Tiers. `--dry` needs no server and no node: synthetic results run through the scoring
and the gates. The live run is free: it needs a loopback server you started for it with
LOOM_LLM_PROVIDER=fake, a real local embedder (`local:bge-small`) and
LOOM_BACKGROUND_WORKERS=off, or on with `--drift`, whose lane commits edits to the
repository and waits for the refs worker after each; the first wait that times out ends
the lane. `--agent` is the paid arm (`agent.py`): a pinned reader answers from the `off`
and `on` texts and a pinned judge grades them, under `--max-usd`; `--dry-run` prints its
calls and worst-case spend. docs/benchmarks/running.md has the server environment.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from bench._gate import GATE_EXIT, add_gate_arguments, parse_calibration
from bench.bench_namespaces import erase_on_exit_sync
from bench.code_shunt_tokens import tokenizer_name
from bench.knowledge_retrieval import require_real_embedder
from bench.quality import run_metadata
from bench.vocabulary_delivery import agent, arms, drift, scoring
from bench.vocabulary_delivery.arms import Fixture, Served, entry_id, load_fixture
from bench.vocabulary_delivery.live import (
    PLUGIN,
    Loom,
    PluginDriver,
    backfill,
    pack_label,
    prepare_repo,
)

LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bench.vocabulary_delivery",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--base-url", default="http://127.0.0.1:7777", help="a loopback server")
    p.add_argument("--token", default="", help="a token admin on --org's namespaces")
    p.add_argument(
        "--out",
        type=Path,
        default=Path(tempfile.gettempdir()) / "vocabulary_delivery.json",
        help="the run's report (JSON); a published run's is committed under bench/results/",
    )
    p.add_argument("--org", default="bench")
    p.add_argument("--repo", default="vocab-bench/orders", help="the repository's name")
    p.add_argument(
        "--repo-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "loom-vocab-bench" / "orders",
        help="where the fixture repository is committed: the git_dir's checkout",
    )
    p.add_argument("--code-namespace", default="code-vocab-bench")
    p.add_argument(
        "--prepare-repo",
        action="store_true",
        help="commit the fixture repository and print the server's LOOM_CODE_REPOS_JSON",
    )
    p.add_argument("--repeats", type=int, default=3, help="each arm's passes (default 3)")
    p.add_argument("--dry", action="store_true", help="synthetic results, no server")
    p.add_argument("--drift", action="store_true", help="also run the drift lane")
    p.add_argument("--agent", action="store_true", help="the paid arm")
    p.add_argument("--max-usd", type=float, default=0.0, help="the paid arm's spend cap")
    p.add_argument("--dry-run", action="store_true", help="with --agent: the plan only")
    p.add_argument("--keep-namespaces", action="store_true")
    p.add_argument("--plugin", type=Path, default=PLUGIN, help="the plugin directory")
    p.add_argument("--node", default="node")
    add_gate_arguments(p, repeats=False, credit=False)
    return p


def repo_entry(args: argparse.Namespace) -> dict[str, Any]:
    """The server's code registry entry of the fixture repository: local only, never
    fetched."""
    return {
        "org": args.org,
        "namespace": args.code_namespace,
        "repo": args.repo,
        "git_dir": str(args.repo_dir.resolve() / ".git"),
        "git_remote": f"https://example.invalid/{args.repo}.git",
        "git_branch": "main",
        "public": True,
        "org_readable": True,
    }


def setup(
    loom: Loom, fixture: Fixture, names: dict[str, str], args: argparse.Namespace
) -> dict[str, Any]:
    """Start the run's namespaces and write what each holds; the `on` namespace's
    startup manifest."""
    for role, name in names.items():
        if role != "drift" or args.drift:
            loom.start_namespace(
                name, f"vocabulary delivery bench: {role}", keep=args.keep_namespaces
            )
    for role in ("off", "on", "match", "none", "bare"):
        loom.write_memories(names[role], fixture)
    loom.register_vocabulary(names["on"], fixture, args.repo)
    loom.register_vocabulary(names["bare"], fixture, args.repo, bare=True)
    return loom.manifest(names["on"])


def live(args: argparse.Namespace, fixture: Fixture) -> dict[str, Any]:
    """Set up, serve every arm and measure the hooks: the run's records."""
    with httpx.Client(trust_env=False) as client:
        loom = Loom(client, args.base_url, args.token, args.org)
        instrument = run_metadata(loom.health())
        require_real_embedder(instrument)
        prepare_repo(fixture.repo, args.repo_dir)
        try:
            backfill(args.org, args.code_namespace)
        except RuntimeError as e:
            raise SystemExit(str(e)) from None
        names = arms.namespace_names(secrets.token_hex(3))

        def erase(path: str, body: dict[str, Any]) -> Any:
            return loom.post(path.removeprefix("/v1/"), body)

        steps = None
        with erase_on_exit_sync(erase, org=args.org, keep=args.keep_namespaces):
            try:
                manifest = setup(loom, fixture, names, args)
                with PluginDriver(args.plugin, args.node) as driver:
                    served = arms.serve(
                        fixture,
                        driver,
                        repeats=args.repeats,
                        scopes={
                            role: {
                                "org": args.org,
                                "namespace": names[role],
                                "agent": "bench",
                                "project": "orders",
                            }
                            for role in ("off", "on", "match")
                        },
                        call_for=lambda arm: (
                            loom.comparing(names, pack_label) if arm == "off" else loom.call
                        ),
                        errors=loom.errors,
                        dump_lines=[str(e.get("line") or "") for e in manifest["entries"]],
                        repo_ids=sorted({k.split(":", 1)[0] for k in manifest.get("paths", {})}),
                        complete=manifest.get("complete") is not False
                        and manifest.get("lines_complete") is not False,
                    )
                    cost = driver.cost()
                if args.drift:
                    steps = drift.run(
                        loom,
                        fixture.drift,
                        args.repo_dir,
                        namespace=names["drift"],
                        repo_name=args.repo,
                        code_namespace=args.code_namespace,
                    )
            finally:
                if not args.keep_namespaces:
                    loom.release_refs()
    return {
        "instrument": instrument,
        "served": served,
        "pairs": loom.pairs,
        "cost": cost,
        "drift": steps,
        "errors": loom.errors,
    }


def dry(args: argparse.Namespace, fixture: Fixture) -> dict[str, Any]:
    served, pairs, cost, steps = arms.dry(fixture, args.repeats)
    return {
        "instrument": {"tier": "dry"},
        "served": served,
        "pairs": pairs,
        "cost": cost,
        "drift": steps if args.drift else None,
        "errors": [],
    }


def report(
    args: argparse.Namespace, fixture: Fixture, run: dict[str, Any]
) -> tuple[dict[str, Any], list[scoring.Gate]]:
    served: Served = run["served"]
    questions = fixture.by_question
    entries = fixture.by_id
    gates = scoring.gates(
        events=served.events,
        sessions=served.sessions,
        pairs=run["pairs"],
        cost=run["cost"],
        questions=questions,
        entries=entries,
        failure_limit=args.gate_failure_limit,
        drift=run["drift"],
    )
    out = {
        "bench": "vocabulary_delivery",
        "tier": "dry" if args.dry else "live",
        "instrument": run["instrument"],
        "tokenizer": tokenizer_name(),
        "repeats": args.repeats,
        "fixture": {
            "entries": len(fixture.entries),
            "questions": len(fixture.questions),
            "drift_cases": len(fixture.drift),
        },
        "arms": scoring.summary(served.events, questions, entries),
        "delta": scoring.reached_delta(served.events, questions, entries),
        "gates": [asdict(g) for g in gates],
        "hook_cost": asdict(run["cost"]) if run["cost"] else None,
        "drift": scoring.drift_scores(run["drift"]) if run["drift"] is not None else None,
        "request_errors": run["errors"],
        "events": [asdict(e) for e in served.events],
    }
    return out, gates


def printed(out: dict[str, Any], gates: list[scoring.Gate]) -> list[str]:
    lines = [f"vocabulary delivery ({out['tier']}): {json.dumps(out['instrument'])}"]
    lines.append(f"tokens: {out['tokenizer']}; repeats {out['repeats']}")
    for arm, s in out["arms"].items():
        lines.append(
            f"{arm}: {s['events']} events, {s['errors']} request errors, {s['requests']} "
            f"requests, {s['vocabulary_tokens']} vocabulary tokens, "
            f"{s['tokens_per_reached']} per reached term"
        )
        for stratum, m in s["strata"].items():
            lines.append(
                f"    {stratum}: reached {m['reached']}, wrong_sense {m['wrong_sense']}, "
                f"false_trigger {m['false_trigger']}, tokens {m['vocabulary_tokens']} (n={m['n']})"
            )
    d = out["delta"]
    lines.append(
        f"reached {d['pair']}: {d['mean']} [{d['lower_bound']}, {d['upper_bound']}] "
        f"over {d['n']} pairs in {d['clusters']} clusters"
    )
    for g in gates:
        lines += g.lines()
    failed = sum(not g.passed for g in gates)
    lines.append(
        f"{failed} of {len(gates)} gates failed" if failed else f"all {len(gates)} gates passed"
    )
    return lines


def main(argv: list[str] | None = None) -> int:
    p = parser()
    args = p.parse_args(argv)
    if args.repeats < 1:
        p.error("--repeats must be at least 1")
    if not 0 <= args.gate_failure_limit <= 1:
        p.error("--gate-failure-limit must be a share between 0 and 1")
    # The paid arm's gate parses it after every reader and judge call is paid for, so a
    # value it cannot read is refused before the run.
    try:
        parse_calibration(args.judge_calibration)
    except KeyError as e:
        p.error(f"--judge-calibration: {args.judge_calibration} has no {e} field")
    except json.JSONDecodeError as e:
        p.error(f"--judge-calibration: {args.judge_calibration} is not JSON: {e}")
    except (ValueError, TypeError, OSError) as e:
        p.error(f"--judge-calibration: {e}")
    fixture = load_fixture()
    if args.prepare_repo:
        prepare_repo(fixture.repo, args.repo_dir)
        entry = json.dumps([repo_entry(args)], separators=(",", ":"))
        print(f"LOOM_CODE_REPOS_JSON='{entry}'")
        return 0
    if args.agent and args.dry_run:
        print(json.dumps(agent.plan(fixture.questions, args.repeats), indent=2))
        return 0
    if args.agent and args.max_usd <= 0:
        p.error("--agent needs --max-usd")
    if args.agent and args.dry:
        p.error("--agent reads a live run's texts; --dry has none")
    if not args.dry and urlsplit(args.base_url).hostname not in LOOPBACK:
        p.error("use a loopback server started for this run")
    if args.agent and (
        why := agent.refusal(fixture.questions, args.repeats, args.max_usd, args.out)
    ):
        p.error(why)
    run = dry(args, fixture) if args.dry else live(args, fixture)
    out, gates = report(args, fixture, run)
    print("\n".join(printed(out, gates)))
    write(args.out, out)
    if not all(g.passed for g in gates):
        if args.agent:
            print("paid arm not started: a free gate failed", file=sys.stderr)
        return 1
    if not args.agent:
        return 0
    # The free tier's report is written first: the paid arm never loses it.
    raw = {entry_id(e): e for e in fixture.entries}
    out["agent"], agent_lines = agent.run(
        args, run["served"].events, fixture.by_question, raw, args.out
    )
    print("\n".join(agent_lines))
    write(args.out, out)
    verdict = out["agent"]["gate"]["verdict"]
    if code := GATE_EXIT[verdict]:
        print(f"the paid arm's gate reads {verdict}", file=sys.stderr)
    return code


def write(path: Path, out: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
