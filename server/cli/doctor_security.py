"""`loom doctor --security`: one security canary round on a running server, or the newest
finished one (`--last`), or the canary's removal (`--remove`), over the platform admin
routes `/v1/admin/security_canary.*`. The server runs the round; the command starts it or
attaches to the one running, waits for it and prints each check. Exit 1 when any check
failed or did not run, the round's state is unknown at its deadline, or a route refused.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from server.cli._client import (
    SDK_SERVER_OPTIONS,
    answered_detail,
    connect,
    detail_line,
    not_signed_in,
    post_json,
    printed_command,
    refused_for_agent,
    sdk_words,
)

# Each route as the path that follows the server's address and a `/`.
RUN = "v1/admin/security_canary.run"
RESULTS = "v1/admin/security_canary.results"
REMOVE = "v1/admin/security_canary.remove"
# Seconds between two reads of a running round, and between two progress lines.
POLL_S = 2.0  # not a setting: the client's pace, which no server sees
PROGRESS_S = 10.0  # not a setting: the client's pace, which no server sees
# Past the round's own deadline: its rows are written in the minute after it.
# not a setting: the minute the server's round lease outlives the deadline
GRACE_S = 60
NEEDS_ADMIN = "loom doctor --security needs a platform admin token"
NONE_FINISHED = "no security canary round has finished"
NEEDS_YES = "loom doctor --security --remove erases the canary namespaces; run it again with --yes"
CONFIRM = (
    "Disable the canary principal sa:loom-canary (its tokens are revoked) and erase and "
    "delete the canary namespaces that carry the canary tag (security_canary_namespaces: "
    "loom-canary-a, loom-canary-b by default)? [y/N] "
)


def usage_refusal(args: argparse.Namespace) -> str:
    """Why the flags do not go together ('' when they do); the command exits 2 on one."""
    security, last = getattr(args, "security", False), getattr(args, "last", False)
    remove, yes = getattr(args, "remove", False), getattr(args, "yes", False)
    if (last or remove or yes) and not security:
        return "--last, --remove and --yes go with --security"
    if last and remove:
        return "--last and --remove do not go together"
    if yes and not remove:
        return "--yes goes with --remove"
    return ""


def _confirmed(args: argparse.Namespace) -> int | None:
    """None when the removal may go on; else the exit code, with nothing sent."""
    if args.yes:
        return None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(NEEDS_YES, file=sys.stderr)
        return 2
    sys.stderr.write(CONFIRM)
    sys.stderr.flush()
    answer = sys.stdin.readline().strip().lower()
    return None if answer in ("y", "yes") else 1


def _post(
    base: str, route: str, body: dict[str, Any], token: str, args: argparse.Namespace
) -> dict[str, Any] | None:
    """The route's answer; None after printing why there is none to use."""
    status, out = post_json(f"{base}/{route}", body, token, timeout=600.0)
    if status == 0:
        print(f"/{route} → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return None
    if status in (401, 403):
        print(NEEDS_ADMIN, file=sys.stderr)
        if status == 401 and not token:
            print(not_signed_in(args), file=sys.stderr)
        return None
    if not 200 <= status < 300:
        print(f"/{route} → {detail_line(status, '', answered_detail(out))}", file=sys.stderr)
        return None
    return out


def _checks(out: dict[str, Any]) -> list[dict[str, Any]]:
    found = out.get("checks")
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def _report(out: dict[str, Any], args: argparse.Namespace, *, started: bool | None) -> int:
    """Print a round's checks (or, with --json, one object) and answer the exit code."""
    checks = _checks(out)
    failed = [str(c.get("check")) for c in checks if c.get("result") == "fail"]
    not_run = [str(c.get("check")) for c in checks if c.get("result") == "not_run"]
    finished = out.get("state") == "finished"
    if args.json:
        shown: dict[str, Any] = {"round_id": out.get("round_id", ""), "state": out.get("state")}
        if started is not None:
            shown["started"] = started
        shown |= {
            "started_at": out.get("started_at"),
            "ended_at": out.get("ended_at"),
            "checks": checks,
            "failed": failed,
            "not_run": not_run,
        }
        print(json.dumps(shown, indent=2))
    else:
        for c in checks:
            print(f"canary {c.get('check')}: {c.get('result')} ({c.get('detail', '')})")
        if not finished:
            print(f"round {out.get('round_id', '')}: {out.get('state')}", file=sys.stderr)
    return 0 if finished and not failed and not not_run else 1


def _wait(
    base: str, token: str, args: argparse.Namespace, round_id: str, timeout_s: int
) -> dict[str, Any] | None:
    """The round's answer once it finished, or the last one at its deadline."""
    limit = timeout_s + GRACE_S
    begun = time.monotonic()
    said = begun
    while True:
        out = _post(base, RESULTS, {"round_id": round_id}, token, args)
        if out is None or out.get("state") == "finished":
            return out
        now = time.monotonic()
        if now - begun >= limit:
            return out
        if now - said >= PROGRESS_S:
            said = now
            print(
                f"round {round_id}: running, {int(now - begun)}s of at most {limit}s",
                file=sys.stderr,
            )
        time.sleep(POLL_S)


def _run(base: str, token: str, args: argparse.Namespace) -> int:
    begun = _post(base, RUN, {}, token, args)
    if begun is None:
        return 1
    round_id, started = str(begun.get("round_id", "")), bool(begun.get("started"))
    word = "started security canary round" if started else "attached to running round"
    print(f"{word} {round_id}", file=sys.stderr)
    out = _wait(base, token, args, round_id, int(begun.get("timeout_s") or 0))
    if out is None:
        return 1
    return _report(out, args, started=started)


def _last(base: str, token: str, args: argparse.Namespace) -> int:
    out = _post(base, RESULTS, {"round_id": ""}, token, args)
    if out is None:
        return 1
    if out.get("state") != "finished":
        print(NONE_FINISHED, file=sys.stderr)
        return 1
    return _report(out, args, started=None)


def _remove(base: str, token: str, args: argparse.Namespace) -> int:
    """Exit 0 once every canary namespace found was erased and deleted, else 1."""
    out = _post(base, REMOVE, {}, token, args)
    if out is None:
        return 1
    status = str(out.get("erasure_status") or "")
    code = 0 if status in ("", "completed") else 1
    if args.json:
        print(json.dumps(out, indent=2))
        return code
    disabled = (
        "disabled"
        if out.get("principal_disabled")
        else "not disabled, as the canary org holds no principal a round made"
    )
    print(f"principal sa:loom-canary: {disabled}")
    if out.get("erasure_id"):
        print(f"erasure {out['erasure_id']}: {status}")
    for ns in out.get("namespaces_removed") or []:
        print(f"namespace {ns}: erased and deleted")
    if code:
        # `erasure.status` is addressed by the erasure's id and names no org: the line
        # carries the server, and the profile whose session signed the run.
        follow = printed_command(
            ["loom", "erasure", "status", str(out.get("erasure_id", ""))],
            sdk_words(args, SDK_SERVER_OPTIONS),
        )
        print(
            "the canary namespaces stay until their erasure completes: "
            f"`{follow}` follows it, and --remove again retries",
            file=sys.stderr,
        )
    return code


def run_security(args: argparse.Namespace) -> int:
    """`loom doctor --security`, its flags checked by `usage_refusal` first."""
    if args.remove and (stop := _confirmed(args)) is not None:
        return stop
    token, source = connect(args)
    if refused_for_agent(source):
        return 2
    base = args.server_url.rstrip("/")
    if args.remove:
        return _remove(base, token, args)
    if args.last:
        return _last(base, token, args)
    return _run(base, token, args)
