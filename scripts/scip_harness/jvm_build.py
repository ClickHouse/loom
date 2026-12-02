#!/usr/bin/env python3
"""Run one JVM build command as a repository job.

The JVM harness executes the repository's own Maven build plugins, so the
build is a repository job: `run_job` puts it inside the sandbox when the host
has one, and refuses it when `LOOM_CODE_SANDBOX_REQUIRED` is set and the host
does not. The caller passes an already allowlisted environment (no writer
token, no deployment credentials); this module never widens it.

    jvm_build.py --cwd DIR --work DIR --timeout SECONDS -- <command> [args...]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

# The repository job runs with the checkout as cwd, so the server package is
# not on the default path. The helper lives in scripts/scip_harness/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cwd", required=True, help="the module directory, mounted writable")
    ap.add_argument("--work", required=True, help="the harness work dir, mounted writable")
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

    cwd, work = Path(args.cwd), Path(args.work)
    writable = [cwd, work]
    readonly = [cwd / ".git", Path(__file__).resolve().parent]
    # Maven writes its local repository and compiler output. Inside the
    # sandbox HOME is a scratch dir, so point Maven at a writable path.
    env = dict(os.environ)
    env["MAVEN_OPTS"] = (env.get("MAVEN_OPTS", "") + f" -Dmaven.repo.local={work / 'm2'}").strip()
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
        tail = result.stderr.decode("utf-8", "replace")[-2000:]
        print(f"jvm_build.py: {argv[0]} failed: {tail}", file=sys.stderr)
        return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
