"""Headless bot parity replay: a recorded question set asked through `assistant.ask` as three
callers of one org, a person's own token, a bot's own token and the bot's delegation token
for that person, and the overlap of the documents each answer cites. Every question is
three model calls, which spend provider money: run it only on request.

    PYTHONPATH=$PWD .venv/bin/python bench/bot_parity_replay.py --server "$LOOM_BASE_URL" \\
        --questions q.jsonl --org acme --namespace support --out /tmp/bot-parity

Each line of `--questions` is a JSON object with `question`, and optionally `id` and the
`namespace` it is asked in (else `--namespace`). The tokens are read from the variables
`--person-token-env`, `--bot-token-env` and `--delegated-token-env` name, never from the
command line; each bot token's roles come from its `/v1/whoami`, before any question. Per
question and caller the report keeps the status (0, with the error's type, when no
response came back) and the cited documents (namespace and address); per pair of callers,
the mean overlap of their cited sets (Jaccard, over the questions both answered). A cited
document in a namespace outside the bot token's roles fails the run. The report goes to
`--out` as `bot-parity.json`. Exit codes: 0 the report is written and no bot answer cites
outside its roles; 1 one does, or a bot token's roles could not be read; 2 bad flags or
input. Every question declares session protection (`X-Loom-Session-Protection: v1`): an
answer reads mirrored copies only for a client that does.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from bench._http import post

CALLERS = ("person", "bot", "delegated")
BOTS = ("bot", "delegated")
# Without it no caller's answer cites a mirrored copy, and every pair agrees on none.
PROTECTED = {"X-Loom-Session-Protection": "v1"}


def _questions(path: Path, namespace: str) -> list[dict[str, str]]:
    """The questions of `path`, each with an id and the namespace it is asked in."""
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not str(row.get("question") or "").strip():
            raise ValueError(f"{path}:{n}: a JSON object with a question")
        ns = str(row.get("namespace") or namespace)
        if not ns:
            raise ValueError(f"{path}:{n}: no namespace, and no --namespace")
        out.append({"id": str(row.get("id") or n), "question": row["question"], "namespace": ns})
    return out


def _roles(client: httpx.Client, server: str, token: str) -> set[str]:
    """The namespaces a token reads, as its `/v1/whoami` names them."""
    r = client.get(f"{server}/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    who = r.json()
    return set(who.get("ns_roles") or {}) or set(who.get("namespaces") or ())


def _ask(client: httpx.Client, server: str, token: str, org: str, q: dict[str, str]) -> dict:
    """One answer as the report keeps it: the status and the cited documents, or status 0
    and the error's type when no response came back."""
    body = {"org": org, "namespace": q["namespace"], "question": q["question"]}
    try:
        answer = post(
            client,
            f"{server}/v1/assistant.ask",
            body,
            token=token,
            headers=PROTECTED,
            timeout_s=300,
        )
    except httpx.HTTPStatusError as e:
        return {"status": e.response.status_code, "cited": []}
    except httpx.HTTPError as e:
        # A timeout or a dropped connection loses this answer, never those already paid for.
        return {"status": 0, "cited": [], "error": type(e).__name__}
    cited = {
        (str(c.get("namespace") or q["namespace"]), str(c.get("ref") or ""))
        for c in answer.json().get("citations") or ()
        if c.get("kind") == "doc"
    }
    return {"status": answer.status_code, "cited": sorted(cited)}


def _overlap(rows: list[dict[str, Any]], a: str, b: str) -> float | None:
    """The mean Jaccard overlap of `a`'s and `b`'s cited sets over the questions both
    answered; None when no question was."""
    scores = []
    for row in rows:
        x, y = row[a], row[b]
        if x["status"] != 200 or y["status"] != 200:
            continue
        left, right = {tuple(c) for c in x["cited"]}, {tuple(c) for c in y["cited"]}
        scores.append(len(left & right) / len(left | right) if left | right else 1.0)
    return sum(scores) / len(scores) if scores else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--server", default=os.environ.get("LOOM_BASE_URL", ""))
    ap.add_argument("--questions", type=Path, required=True)
    ap.add_argument("--org", required=True)
    ap.add_argument("--namespace", default="", help="for a question that names none")
    ap.add_argument("--person-token-env", default="PERSON_TOKEN")
    ap.add_argument("--bot-token-env", default="BOT_TOKEN")
    ap.add_argument("--delegated-token-env", default="DELEGATED_TOKEN")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if not args.server:
        ap.error("name the server with --server or LOOM_BASE_URL")
    envs = {
        "person": args.person_token_env,
        "bot": args.bot_token_env,
        "delegated": args.delegated_token_env,
    }
    tokens = {caller: os.environ.get(env, "") for caller, env in envs.items()}
    if missing := [envs[c] for c, t in tokens.items() if not t]:
        ap.error(f"no token in {', '.join(missing)}")
    try:
        questions = _questions(args.questions, args.namespace)
    except (OSError, ValueError) as e:
        ap.error(str(e))
    server = args.server.rstrip("/")
    with httpx.Client(timeout=60.0) as client:
        try:
            roles = {caller: _roles(client, server, tokens[caller]) for caller in BOTS}
        except httpx.HTTPError as e:
            print(f"a bot token's roles could not be read: {e}", file=sys.stderr)
            return 1
        rows = []
        for q in questions:
            row: dict[str, Any] = {"id": q["id"], "namespace": q["namespace"]}
            row |= {c: _ask(client, server, tokens[c], args.org, q) for c in CALLERS}
            rows.append(row)
    outside = [
        {"id": row["id"], "caller": caller, "cited": ns}
        for row in rows
        for caller in BOTS
        for ns, _ in row[caller]["cited"]
        if ns not in roles[caller]
    ]
    report = {
        "questions": len(rows),
        "overlap": {
            f"{a}/{b}": _overlap(rows, a, b) for a, b in itertools.combinations(CALLERS, 2)
        },
        "outside_roles": outside,
        "answers": rows,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "bot-parity.json").write_text(json.dumps(report, indent=2) + "\n")
    for pair, score in report["overlap"].items():
        print(f"{pair:<20} {'n/a' if score is None else f'{score:.3f}'}")
    print(f"cited outside a bot token's roles: {len(outside)}")
    return 1 if outside else 0


if __name__ == "__main__":
    raise SystemExit(main())
