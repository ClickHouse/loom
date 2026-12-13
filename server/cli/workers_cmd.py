"""`loom workers status`: each background worker's last pass, over a running server's
`GET /v1/admin/workers.status`, as the token's principal (a platform administrator).
Under the worker that retires the copies of document sources it prints what the newest
stored pass counted and the reading of its passes over 28 days."""

from __future__ import annotations

import argparse
import json
import sys
from http import HTTPStatus
from typing import Any

from server.cli._client import (
    DEFAULT_BASE_URL,
    default_base_url,
    detail_line,
    get_json,
    refused_for_agent,
    resolve_token,
)

ROUTE = "/v1/admin/workers.status"
# The worker whose entry carries `counts` and `counts_28d`.
RETIRE_WORKER = "knowledge_source_retire"
# The worker whose entry carries one row per repository it follows.
ANCHOR_WORKER = "code_doc_anchors"


def register_workers_cli(sub: Any) -> None:
    p = sub.add_parser("workers", help="The background workers of a running server.")
    wsub = p.add_subparsers(dest="workers_command", required=True)
    p_status = wsub.add_parser(
        "status",
        help="Print each worker's last pass, and what the retirement of source copies "
        f"counted in its newest pass and over 28 days (GET {ROUTE}; platform administrator).",
    )
    p_status.add_argument("--worker", default=None, help="Print this worker alone")
    p_status.add_argument("--json", action="store_true", help="Print the route's answer as JSON")
    p_status.add_argument(
        "--server-url",
        default=default_base_url(),
        help=f"Server URL (default: $LOOM_BASE_URL, ~/.loom/config.json url, {DEFAULT_BASE_URL})",
    )
    p_status.add_argument(
        "--token", default=None, help="JWT (default: $LOOM_API_KEY, ~/.loom/token)"
    )
    p_status.set_defaults(func=_cmd_status)


def _cmd_status(args: argparse.Namespace) -> int:
    token, source = resolve_token(args.token)
    if refused_for_agent(source):
        return 2
    status, out = get_json(f"{args.server_url.rstrip('/')}{ROUTE}", token)
    if status == 0:
        print(f"workers.status → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return 1
    if status != HTTPStatus.OK:
        try:
            phrase = HTTPStatus(status).phrase
        except ValueError:
            phrase = ""
        detail = out.get("detail")
        # A string detail here is another server's page (a proxy's), never printed.
        line = detail_line(status, phrase, None if isinstance(detail, str) else detail)
        print(f"workers.status → {line}", file=sys.stderr)
        return 1
    found = out.get("workers")
    workers: dict[str, Any] = found if isinstance(found, dict) else {}
    if args.worker is not None:
        if args.worker not in workers:
            print(f"unknown worker: {args.worker}", file=sys.stderr)
            return 1
        workers = {args.worker: workers[args.worker]}
    if args.json:
        print(json.dumps({**out, "workers": workers}, indent=2, sort_keys=True))
        return 0
    for name in sorted(workers):
        row = workers[name] if isinstance(workers[name], dict) else {}
        for line in worker_lines(name, row):
            print(line)
    return 0


def worker_lines(name: str, row: dict[str, Any]) -> list[str]:
    """One line for the worker's last pass; under the retirement worker, what its newest
    stored pass counted and its 28-day reading, or that no count is recorded."""
    if not row.get("effective", True):
        state = "disabled"
    elif not row.get("last_run_at"):
        state = "never ran"
    else:
        state = str(row.get("last_pass_status") or "ok")
    line = f"{name}: {state}"
    if row.get("last_run_at"):
        line += f", last run {row['last_run_at']}"
    if name == RETIRE_WORKER:
        return [line, *(f"  {text}" for text in count_lines(row))]
    if name == ANCHOR_WORKER:
        return [line, *(f"  {repository_line(r)}" for r in row.get("repositories") or [])]
    return [line]


def repository_line(r: dict[str, Any]) -> str:
    """One repository under the document anchor worker: its last pass and its lag."""
    state = str(r.get("state") or "never ran")
    line = f"{r.get('org')}/{r.get('code_namespace')}: {state}"
    if r.get("gate"):
        line += f", gate {r['gate']}"
    if r.get("lag_s"):
        line += f", {r['lag_s']} s behind"
    if r.get("baselined_at_head"):
        line += f", {r['baselined_at_head']} baselines taken at the head"
    if r.get("skipped_reason"):
        line += f" ({r['skipped_reason']})"
    if r.get("error"):
        line += f": {r['error']}"
    return (
        line
        + f"; {r.get('raised_24h', 0)} marks raised, {r.get('cleared_24h', 0)} cleared in a day"
    )


def count_lines(row: dict[str, Any]) -> list[str]:
    """The sentences for `counts` and `counts_28d` of the retirement worker's entry."""
    counts, reading = row.get("counts"), row.get("counts_28d")
    lines = []
    if isinstance(counts, dict):
        lines.append(
            f"last pass: {_n(counts, 'expired_silent')} expired (worker stopped), "
            f"{_n(counts, 'expired_waiting')} expired (waiting for a person), "
            f"{_n(counts, 'silent_over_day')} not verified for over a day"
        )
    if isinstance(reading, dict):
        since = f" since {reading['first_pass_at']}" if reading.get("first_pass_at") else ""
        lines.append(
            f"last {_n(reading, 'days')} days: at most {_n(reading, 'silent_over_day_max')} not "
            f"verified for over a day in one pass; {_n(reading, 'expired_silent')} and "
            f"{_n(reading, 'expired_waiting')} expired; {_n(reading, 'passes')} passes{since}"
        )
    return lines or ["no counts recorded"]


def _n(counts: dict[str, Any], key: str) -> int:
    value = counts.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
