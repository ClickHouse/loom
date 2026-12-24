"""`loom scip-upload`: convert a SCIP index built on this host into the compiler-tier
delta and upload it to a code namespace, then wait for its apply.

  loom scip-upload --index index.scip --namespace acme-api --producer clang \\
      --commit "$(git rev-parse HEAD)" --source-root .
  loom scip-upload --index index.scip --namespace acme-web --producer typescript \\
      --commit "$SHA" --base "$BASE" --changed-files changed.txt \\
      --deleted-files deleted.txt --part-bytes 1000000

The indexer runs in your own build (scip-clang, scip-typescript, scip-go or
scip-python); this command converts its `index.scip` with the converter the server's
compiler-tier harness runs, which needs protobuf (`pip install 'clickhouse-loom[scip]'`),
and uploads the delta through `code.scip_ingest` in parts of at most `--part-bytes`
(lower it when a proxy caps request bodies). The upload needs the writer role on the
namespace: the stored session or LOOM_API_KEY. The server applies the batch with its
`code_scip_apply` worker; `--wait` bounds how long this command waits for that (0 does
not wait).

`--changed-files` and `--deleted-files` name the window's paths (a newline or NUL
separated list), as for the harness: without `--changed-files` every document of the
index is converted, and `--full` says the index covers the whole repository. For a Go
module below the repository root, `--path-prefix` names its directory and
`--source-root` the repository checkout; `--exclude-generated` leaves out generated
documents. Paths are repository-relative as git lists them, with no `./`. The options
reach the converter the way the harness's flags do. The checkout must be the one the
index was built from: a file it lacks is not reported.

Prints the converter's summary, the batch id and the apply's outcome. Exit 0 when the
batch applied (or, with `--wait 0`, when every part was taken), 1 when it failed or was
not applied in time, 2 when the command could not run: a refusal of the server, a
server out of reach, an index or a path list the command could not read, or an index
that `--producer` did not build.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from loom.cli_curator import _session_options
from loom.cli_docs import EXIT_FAILED, _escaped
from loom.cli_person import refused
from loom.errors import LoomError


def _part_bytes(text: str) -> int:
    value = int(text)
    if value < 4:
        raise argparse.ArgumentTypeError(f"at least 4 bytes, got {text!r}")
    return value


def add_parser(sub: Any) -> None:
    from loom.scip import MAX_PART_BYTES, PRODUCERS, WAIT_S

    p = sub.add_parser(
        "scip-upload",
        help="convert a SCIP index built on this host and upload it as a namespace's compiler tier",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--index", required=True, type=Path, help="the index.scip to upload")
    p.add_argument("--namespace", required=True, help="the code namespace it indexes")
    p.add_argument(
        "--producer", required=True, choices=sorted(PRODUCERS), help="the indexer that built it"
    )
    p.add_argument("--commit", required=True, help="the commit the index was built at")
    p.add_argument("--base", default="", help="the commit the window starts at, if any")
    p.add_argument("--changed-files", type=Path, help="the window's paths (default: all)")
    p.add_argument("--deleted-files", type=Path, help="the paths the window deleted")
    p.add_argument(
        "--source-root",
        help="the checkout the index's paths are relative to (default: the index's "
        "project root; '' reads none)",
    )
    p.add_argument("--full", action="store_true", help="the index covers the whole repository")
    p.add_argument(
        "--path-prefix",
        default="",
        metavar="DIR",
        help="the repository directory of the module the index was built in (one scip-go "
        "run per go.mod): the delta's paths, and the window's, are repository-relative; "
        "needs --source-root, the repository checkout",
    )
    p.add_argument(
        "--exclude-generated",
        action="store_true",
        help="leave out documents whose source says they are generated (Go's `// Code "
        "generated ... DO NOT EDIT.`, a leading `@generated`), as the entry's "
        "exclude_generated does",
    )
    p.add_argument(
        "--part-bytes",
        type=_part_bytes,
        default=MAX_PART_BYTES,
        metavar="N",
        help=f"the most bytes of one uploaded part (default {MAX_PART_BYTES})",
    )
    p.add_argument(
        "--wait",
        type=float,
        default=WAIT_S,
        metavar="SECONDS",
        help=f"how long to wait for the apply (default {WAIT_S:g}; 0 does not wait)",
    )
    _session_options(p)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom scip-upload`; its exit code."""
    from loom.scip.scip_to_delta import _path_list, _summary

    try:
        changed = _path_list(str(args.changed_files)) if args.changed_files else None
        deleted = _path_list(str(args.deleted_files)) if args.deleted_files else []
    except OSError as e:
        print(_escaped(f"scip-upload: {e}"), file=sys.stderr)
        return EXIT_FAILED
    with tempfile.TemporaryDirectory() as work:
        delta = Path(work) / "delta.json"
        counts = _convert(args, delta, changed, deleted)
        if counts is None:
            return EXIT_FAILED
        print(_summary(counts))
        return asyncio.run(_upload(args, base_url, delta))


def _convert(
    args: argparse.Namespace, delta: Path, changed: list[str] | None, deleted: list[str]
) -> dict[str, Any] | None:
    from loom.scip import PRODUCERS, write_delta_file

    try:
        return write_delta_file(
            args.index,
            delta,
            commit=args.commit,
            producer=PRODUCERS[args.producer],
            base=args.base,
            changed_files=changed,
            deleted_files=deleted,
            source_root=args.source_root,
            full=args.full,
            path_prefix=args.path_prefix,
            exclude_generated=args.exclude_generated,
        )
    except SystemExit as e:  # the converter's own refusal: no protobuf, an unreadable index
        print(_escaped(f"scip-upload: {e}"), file=sys.stderr)
        return None
    except (OSError, ValueError) as e:
        print(_escaped(f"scip-upload: {args.index}: {e}"), file=sys.stderr)
        return None


async def _upload(args: argparse.Namespace, base_url: str | None, delta: Path) -> int:
    from loom.cli_default_namespace import code_agent
    from loom.scip import PRODUCERS, send_delta, wait_for_apply

    org = args.org or ""
    try:
        async with code_agent(args, base_url) as agent:
            sent = await send_delta(
                agent,
                delta,
                namespace=args.namespace,
                producer=PRODUCERS[args.producer],
                commit=args.commit,
                base=args.base,
                org=org,
                part_bytes=args.part_bytes,
                # set by `loom code entry-lock`: the server refuses a part once it moved
                entry_lease_holder=os.environ.get("LOOM_ENTRY_LEASE_HOLDER", ""),
            )
            # the batch's handle before the wait, which a failed status request ends
            print(f"batch {sent.batch_id}: {sent.parts} parts uploaded", flush=True)
            done = await wait_for_apply(
                agent, sent, namespace=args.namespace, org=org, wait_s=args.wait
            )
    except LoomError as e:
        return refused("scip-upload", e)
    if done.status == "applied":
        print("applied")
        return 0
    if done.status == "failed":
        print(_escaped(f"failed: {done.error}"), file=sys.stderr)
        return 1
    if args.wait <= 0:
        print("pending: not waited for")
        return 0
    print(
        f"pending: not applied after {args.wait:g}s (is the server's code_scip_apply worker on?)",
        file=sys.stderr,
    )
    return 1
