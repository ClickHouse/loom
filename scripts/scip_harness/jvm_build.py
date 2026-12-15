#!/usr/bin/env python3
"""Run one JVM build command as a repository job.

The JVM harness executes the repository's own Maven build plugins,
so the build is a repository job: `run_job` puts it inside the sandbox when
the host has one, and refuses it when `LOOM_CODE_SANDBOX_REQUIRED` is set and
the host does not. The whole tree the pass builds is mounted writable so a
module build can read its parent pom and sibling modules, with its `.git`
read-only, and so is each `--readonly` path (the repository a worktree's `.git`
names).

The harness runs this helper from the Loom root in its own environment, so the
settings `run_job` reads resolve as the server's do (the `.env` there,
`LOOM_SETTINGS_FILE`). The build itself sees only `build_env`'s allowlist of that
environment: no writer token, no deployment credential.

    jvm_build.py --cwd DIR --checkout DIR [--readonly DIR] --writable DIR
        --m2 DIR --timeout SECONDS -- <command> [args...]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

# The harness runs this file by path, so the server package is not on the default
# path. The helper lives in scripts/scip_harness/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# What a JVM build sees of the harness's environment.
_PASSED = (
    "PATH",
    "HOME",
    "JAVA_HOME",
    "MAVEN_OPTS",
    "LANG",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)

# Inside the sandbox the job's one route out is its relay, named by HTTPS_PROXY.
# Maven reads no proxy variable, only the proxies of its settings file, so the job
# writes one into its own HOME and points user.home there: the JVM takes user.home
# from the password database, whose home the job cannot see.
_MAVEN_RELAY = r"""
relay=${HTTPS_PROXY:?the sandbox names no relay}
relay=${relay#*://}
relay=${relay%%/*}
mkdir -p "$HOME/.m2"
cat >"$HOME/.m2/settings.xml" <<EOF
<settings>
  <proxies>
    <proxy><id>relay-https</id><active>true</active><protocol>https</protocol><host>${relay%:*}</host><port>${relay##*:}</port></proxy>
    <proxy><id>relay-http</id><active>true</active><protocol>http</protocol><host>${relay%:*}</host><port>${relay##*:}</port></proxy>
  </proxies>
</settings>
EOF
MAVEN_OPTS="${MAVEN_OPTS:+$MAVEN_OPTS }-Duser.home=$HOME"
export MAVEN_OPTS
exec "$@"
"""


def build_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted part of `environ` a build runs with."""
    return {name: environ[name] for name in _PASSED if environ.get(name)}


def in_sandbox(argv: list[str]) -> list[str]:
    """`argv` behind the step that gives Maven the sandbox's relay. Outside the
    sandbox the build runs as given: HOME is then the operator's own."""
    return ["/bin/sh", "-c", _MAVEN_RELAY, "jvm-build", *argv]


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
        help="another writable path (the build's own temp dir)",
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

    # Imported after the path insert above, which a module-level import would precede.
    from server.code.app.index.sandbox import (
        SandboxRequiredError,
        run_job,
        sandbox_available,
    )
    from server.settings import settings

    sandboxed = sandbox_available()
    if settings.code_sandbox_required and not sandboxed:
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
    env = build_env(os.environ)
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
                in_sandbox(argv) if sandboxed else argv,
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
