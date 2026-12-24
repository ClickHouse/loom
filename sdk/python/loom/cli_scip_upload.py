"""`loom scip-upload`: feed a code namespace's compiler tier from the host that builds the
repository.

  loom scip-upload --index index.scip --namespace code-api --producer scip-clang \\
      --commit "$(git rev-parse HEAD)"
  loom scip-upload --delta delta.json --namespace code-api --producer scip-python

`--index` takes the finished SCIP index of the whole repository, converts it with the
converter Loom's own harness runs (`pip install 'clickhouse-loom[scip]'`) and sends the
delta. `--delta` sends a delta file as it is: one a script of Loom's
`scripts/scip_harness` wrote, or a tool of your own. When to send which, and how to build a
delta: https://loom.clickhouse.com/docs/guides/feed-the-compiler-tier/

Needs the writer role on the namespace, and the server's `code_scip_apply` worker on.
Prints the batch id, then how its apply ended. Exit 0 when it applied (with `--wait 0`,
when it was sent), 1 when it failed or did not apply in time, 2 when the command could not
run or the server refused it.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from loom.cli_curator import _session_options
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, EXIT_OK, _escaped
from loom.cli_person import refused
from loom.errors import LoomError


def add_parser(sub: Any) -> None:
    from loom.scip import PART_BYTES, PRODUCERS

    p = sub.add_parser(
        "scip-upload",
        help="send a SCIP index or delta built on this host to a namespace's compiler tier",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--index", metavar="FILE", help="a SCIP index of the whole repository")
    source.add_argument("--delta", metavar="FILE", help="a delta file, sent as it is")
    p.add_argument("--namespace", required=True, help="the code namespace")
    p.add_argument("--producer", required=True, choices=PRODUCERS, help="the indexer it is from")
    p.add_argument(
        "--commit",
        default="",
        help="the commit the index was built at; a delta names its own, and another is refused",
    )
    p.add_argument(
        "--source-root",
        metavar="DIR",
        help="with --index: the checkout it was built in (default: the directory it names)",
    )
    p.add_argument(
        "--part-bytes",
        type=int,
        default=PART_BYTES,
        metavar="N",
        help="the most bytes of one part, for a proxy that caps request bodies "
        "(default: %(default)s)",
    )
    p.add_argument(
        "--wait",
        type=float,
        default=600.0,
        metavar="SECONDS",
        help="how long to wait for the apply (default: %(default)g; 0: do not)",
    )
    _session_options(p)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom scip-upload`; its exit code."""
    from loom.scip import convert

    try:
        if args.delta:
            if args.source_root is not None:
                raise ValueError("--source-root goes with --index")
            return asyncio.run(_send(args, base_url, args.delta))
        if not args.commit:
            raise ValueError("--index needs --commit")
        with tempfile.TemporaryDirectory() as work:
            delta = Path(work) / "delta.json"
            convert(
                args.index,
                delta,
                producer=args.producer,
                commit=args.commit,
                source_root=args.source_root,
            )
            return asyncio.run(_send(args, base_url, delta))
    except LoomError as e:
        return refused("scip-upload", e)
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        print(_escaped(f"scip-upload: {e}"), file=sys.stderr)
        return EXIT_FAILED


async def _send(args: argparse.Namespace, base_url: str | None, delta: str | Path) -> int:
    from loom.cli_default_namespace import code_agent
    from loom.scip import send, wait

    async with code_agent(args, base_url) as agent:
        batch_id = await send(
            agent,
            delta,
            namespace=args.namespace,
            producer=args.producer,
            commit=args.commit,
            part_bytes=args.part_bytes,
        )
        print(f"batch {batch_id}: sent", flush=True)
        if args.wait <= 0:
            return EXIT_OK
        answer = await wait(agent, batch_id, namespace=args.namespace, seconds=args.wait)
    why = answer.get("error") or (
        f"not applied after {args.wait:g} s; is the server's code_scip_apply worker on?"
        if answer["status"] == "pending"
        else ""
    )
    print(_escaped(f"batch {batch_id}: {answer['status']}" + (f": {why}" if why else "")))
    return EXIT_OK if answer["status"] == "applied" else EXIT_NEGATIVE
