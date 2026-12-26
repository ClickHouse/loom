"""Parity replay, coverage and retrieval phases and the recorded checks: a baseline search
system's recorded queries replayed against a loaded Loom deployment under read-only tokens,
and each check row's figure compared with the baseline's, from the SDK package's one
implementation (`loom.parity`). No ClickHouse access and no model call, but under `--op
search.query` the server reranks with its default reranker, which may call a model, and
both phases read at the present time without `known_as_of`; --judge asks for the judged
phase, which calls a judge model.

    PYTHONPATH=$PWD .venv/bin/python bench/baseline_replay.py --recording r.jsonl \\
        --map m.csv --server "$LOOM_BASE_URL" --principal-token bot=env:BOT_TOKEN \\
        --out /tmp/parity

Each `--principal-token LABEL=env:VAR` names the variable holding the viewer token the
recording's principal LABEL replays under; `default` names the token of unlabelled queries
(else the variable `--token-env` names), and `reference` a token whose reads measure reach
loss. Every token is checked read-only through `/v1/whoami` before any query. The report
goes to `--out` as `parity-report.json` and `parity-report.md`. Exit codes: 0 every gate
passed; 1 a gate failed, or the run was refused or not answered; 2 bad flags or input; 130
interrupted, with the report so far written and marked incomplete. The method:
docs/benchmarks/running.md, "Parity replay".

`--judge --judge-model M` adds the judged phase (`bench/baseline_judged.py`), which spends
one judge call per pooled document: it runs only on request, and the replay imports it
only then. `--from-judged` reads the judgements of an earlier `--judge` run back; the
phase's flags, the gate's among them, are refused without one of the two, and the flags
of judging alone with `--from-judged`.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from bench import _gate

ROOT = Path(__file__).resolve().parents[1]
try:
    from loom.parity import replay
except ModuleNotFoundError:  # a checkout without the SDK installed
    sys.path.insert(0, str(ROOT / "sdk" / "python"))
    from loom.parity import replay

JUDGE_WORKERS_MAX = 16
# The flags only the judged phase reads: without --judge or --from-judged each would do
# nothing, so each is refused.
JUDGED_ONLY = (
    "--judge-model",
    "--human-audit-share",
    "--human-audit-out",
    "--human-audit-labels",
    "--judged-out",
    "--pairwise",
    "--judge-workers",
    "--gate",
    "--gate-band",
    "--gate-min-delta",
    "--gate-failure-limit",
    "--trust-snapshot",
    "--trust-thresholds",
)
# The flags only judging reads: --from-judged calls no judge and writes no judged or audit
# file, so each is refused beside it.
JUDGING_ONLY = ("--judged-out", "--human-audit-out", "--judge-workers")


def _share(value: str) -> float:
    try:
        share = float(value)
    except ValueError:
        share = 0.0
    if not 0 < share <= 1:
        raise argparse.ArgumentTypeError("takes a share above 0 and at most 1")
    return share


def _workers(value: str) -> int:
    n = int(value) if value.isdigit() else 0
    if not 1 <= n <= JUDGE_WORKERS_MAX:
        raise argparse.ArgumentTypeError(f"takes a whole number from 1 to {JUDGE_WORKERS_MAX}")
    return n


def add_judged_arguments(ap: argparse.ArgumentParser) -> None:
    """The judged phase's flags and the bench gate's."""
    ap.add_argument("--judge", action="store_true", help="run the judged phase (paid)")
    ap.add_argument("--judge-model", default="", help="the judge model; required with --judge")
    ap.add_argument(
        "--human-audit-share",
        type=_share,
        default=0.2,
        help="share of the graded documents drawn for people to grade (default 0.2)",
    )
    ap.add_argument(
        "--human-audit-out",
        type=Path,
        default=None,
        help="the sample people grade (default <out>/audit.jsonl), readable by its owner alone",
    )
    ap.add_argument(
        "--human-audit-labels", type=Path, default=None, help="people's grades, read back"
    )
    ap.add_argument(
        "--judged-out",
        type=Path,
        default=None,
        help="every judgement (default <out>/judged.jsonl), readable by its owner alone",
    )
    ap.add_argument(
        "--from-judged",
        type=Path,
        default=None,
        help="read the judgements of an earlier --judge run in place of calling the judge",
    )
    ap.add_argument(
        "--pairwise",
        action="store_true",
        help="compare the two result lists too, in both presentation orders",
    )
    ap.add_argument(
        "--judge-workers",
        type=_workers,
        default=4,
        help=f"concurrent judge calls (1-{JUDGE_WORKERS_MAX}; default 4)",
    )
    _gate.add_gate_arguments(ap, repeats=False, credit=False)


def _given(
    ap: argparse.ArgumentParser, args: argparse.Namespace, flags: Sequence[str]
) -> list[str]:
    """The flags among `flags` whose value is not the default."""
    dests = {flag: flag.removeprefix("--").replace("-", "_") for flag in flags}
    return [flag for flag, dest in dests.items() if getattr(args, dest) != ap.get_default(dest)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    replay.add_arguments(ap)
    ap.add_argument(
        "--token-env",
        default="LOOM_API_KEY",
        help="the variable holding the default token (default LOOM_API_KEY)",
    )
    add_judged_arguments(ap)
    args = ap.parse_args(argv)
    if args.judge and not args.judge_model:
        ap.error("--judge needs --judge-model")
    if args.judge and args.from_judged:
        ap.error("pass --judge to judge or --from-judged to reuse judgements, not both")
    if args.judge_calibration:
        ap.error(
            "--judge-calibration does not apply: the judged gates compare graded scores, which "
            "take no calibration; a trust snapshot carries the judge's rates"
        )
    if not (args.judge or args.from_judged):
        for flag in _given(ap, args, JUDGED_ONLY):
            ap.error(f"{flag} is read by the judged phase alone: pass --judge or --from-judged")
    if args.from_judged:
        for flag in _given(ap, args, JUDGING_ONLY):
            ap.error(f"{flag} is read by --judge alone: --from-judged calls no judge")
        if _given(ap, args, ("--human-audit-share",)):
            ap.error(
                "--human-audit-share is read by --judge alone: --from-judged draws the sample "
                "again with the share its file records"
            )
    if not 0 <= args.gate_failure_limit <= 1:
        ap.error("--gate-failure-limit takes a share from 0 to 1")
    base_url = args.server or os.environ.get("LOOM_BASE_URL")
    if not base_url:
        ap.error("name the server with --server or LOOM_BASE_URL")
    default_token = os.environ.get(args.token_env) or None
    after = None
    if args.judge or args.from_judged:
        from bench import baseline_judged  # the paid phase, and the server code it reads

        try:
            prepared = baseline_judged.prepare(args, base_url)
        except replay.InputError as e:
            print(e, file=sys.stderr)
            return 2
        after = functools.partial(baseline_judged.run, args, prepared=prepared)
    return asyncio.run(
        replay.run(args, base_url=base_url, default_token=default_token, after=after)
    )


if __name__ == "__main__":
    raise SystemExit(main())
