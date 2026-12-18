"""`loom parity run`: replay a baseline search system's recorded queries, and the documents
it ranked for each, against a loaded Loom deployment under read-only tokens, and report
coverage (phase 1) and recall@k, overlap@k and identifier parity (phase 2) per class and
principal, judged against fixed thresholds.

  loom parity run --recording queries.jsonl --map idmap.csv --server https://loom.example.com
  loom parity run --recording queries.jsonl --map idmap.csv \\
      --principal-token bot=env:BOT_TOKEN --principal-token reference=env:REF_TOKEN

With only the SDK installed, `python -m loom parity run` runs the same. It sends GET
/v1/whoami for each token, then knowledge.get and knowledge.search, and nothing else: it
writes nothing to the server and calls no model. The server is --server, else
LOOM_BASE_URL, never the one a sign-in stored. Unlabelled queries replay under the token
`--principal-token default=env:VAR` names, else LOOM_API_KEY, else ~/.loom/token. A
stored sign-in is never used: it is a person's session, not a viewer token (make one
with `loom token create --namespace-role <namespace>=viewer`).

Progress goes to standard error. The report is written to --out as parity-report.json
and parity-report.md, each readable by its owner alone; --json prints the JSON report
on standard output in place of the summary. Exit 0 when every threshold passes and 1
when one fails; 1 too when the run was refused, not answered, or answered without
applying a field it sent, which writes no report; 2 on bad flags or input; 130 when
interrupted, with the report so far written and marked incomplete.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any, Final

from loom.parity import replay
from loom.transport import first_key, token_from_file

HELP: Final = "replay a baseline system's recorded queries under read-only tokens and report parity"


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "parity",
        help=HELP,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # `cli._server` reads it; the replay names its server itself.
    p.set_defaults(profile=None)
    actions = p.add_subparsers(dest="parity_cmd", required=True, metavar="ACTION")
    replay.add_arguments(
        actions.add_parser(
            "run",
            help="replay the recording and write the report",
            description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
    )


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom parity run`; its exit code. `base_url` falls back to the signed-in
    server, so it is not used: a replay goes only to a server it was named."""
    server = args.server or os.environ.get("LOOM_BASE_URL")
    if not server:
        print("parity: name the server with --server or LOOM_BASE_URL", file=sys.stderr)
        return 2
    default = first_key(os.environ.get("LOOM_API_KEY"), token_from_file())
    return asyncio.run(replay.run(args, base_url=server, default_token=default))
