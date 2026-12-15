#!/usr/bin/env python3
"""Run one JVM build command as a repository job.

The JVM harness executes the repository's own Maven build plugins,
so the build is a repository job: `run_job` puts it inside the sandbox when
the host has one, and refuses it when `LOOM_CODE_SANDBOX_REQUIRED` is set and
the host does not. The whole tree the pass builds is mounted writable so a
module build can read its parent pom and sibling modules, with its `.git`
read-only, and so is each `--readonly` path (the repository a worktree's `.git`
names). The caller passes an already allowlisted environment (no writer token,
no deployment credentials); this module never widens it.

    jvm_build.py --cwd DIR --checkout DIR [--readonly DIR] --writable DIR
        --m2 DIR --timeout SECONDS -- <command> [args...]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

# The repository job runs with the module directory as cwd, so the server
# package is not on the default path. The helper lives in scripts/scip_harness/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cwd", required=True, help="the module directory the build runs in")
    ap.add_argument("--checkout", required=True, help="the tree the pass builds, mounted writable")
    ap.add_argument(
        "--readonly",
        action="append",
        default=[],
        help="a path the build reads and never writes (the repository of a worktree)",
    )
    ap.add_argument(
        "--writable",
        action="append",
        default=[],
        help="another writable path (the harness work dir, a module's temp dir)",
    )
    ap.add_argument("--m2", required=True, help="the Maven local repository, shared by every build")
    ap.add_argument("--timeout", type=float, default=7200.0)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    argv = list(args.command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("jvm_build.py: no build command", file=sys.stderr)
        return 2

    # Server imports are lazy: this tool runs inside the harness's
    # credential-free environment, where no Loom service is reachable.
    from server.code.app.index.sandbox import (
        SandboxRequiredError,
        run_job,
        sandbox_available,
    )
    from server.settings import settings

    if settings.code_sandbox_required and not sandbox_available():
        print(
            "jvm_build.py: LOOM_CODE_SANDBOX_REQUIRED is set and the repository-job "
            "sandbox cannot run here — the build is refused",
            file=sys.stderr,
        )
        return 2

    cwd, checkout = Path(args.cwd), Path(args.checkout)
    writable = [checkout, *(Path(p) for p in args.writable)]
    readonly = [
        checkout / ".git",
        *(Path(p) for p in args.readonly),
        Path(__file__).resolve().parent,
    ]
    env = dict(os.environ)
    # Every build in the pass shares one local repository: the root
    # `mvn install` publishes sibling artifacts there for module builds to
    # resolve. An operator's MAVEN_OPTS (the worker's per-entry cache) wins —
    # and that path must be mounted too, or the sandbox hides it from Maven.
    opts = env.get("MAVEN_OPTS", "")
    if "maven.repo.local" not in opts:
        env["MAVEN_OPTS"] = (opts + f" -Dmaven.repo.local={args.m2}").strip()
        writable.append(Path(args.m2))
    else:
        match = re.search(r"-Dmaven\.repo\.local=(\S+)", opts)
        if match:
            cache = Path(match.group(1))
            # bwrap binds host paths as they are; a first-time operator cache
            # must exist before the job starts (Maven would create it later).
            cache.mkdir(parents=True, exist_ok=True)
            writable.append(cache)
    try:
        result = asyncio.run(
            run_job(
                argv,
                env=env,
                timeout_s=args.timeout,
                writable=writable,
                readonly=readonly,
                cwd=cwd,
                merge_stderr=True,
                network=True,
            )
        )
    except SandboxRequiredError as e:
        print(f"jvm_build.py: {e}", file=sys.stderr)
        return 2
    if result.returncode != 0:
        # merge_stderr=True puts the merged stream on stdout; report both so
        # the compiler diagnostic reaches the harness's log either way.
        out = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")[-2000:]
        print(f"jvm_build.py: {argv[0]} failed: {out}", file=sys.stderr)
        return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
