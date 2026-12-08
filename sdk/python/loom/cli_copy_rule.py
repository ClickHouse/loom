"""`loom copy-rule run`: preview a namespace's copy rule, or run it.

  loom copy-rule run runbooks --namespace team
  loom copy-rule run runbooks --namespace team --apply --revision 3

Without `--apply` the command previews the rule with `memory.copy_rule.run`: it prints
the rule's revision, how many source memories the rule selects and what a run would do
with them, then one line per memory with its status, the reason and its key. Nothing is
written, and no memory's text is printed.

With `--apply` it runs the rule: each new match is written as a proposal under your
name, for another administrator of the namespace to accept or reject. A run names the
revision it previewed with `--revision`, and is refused when the rule changed since. The
caller is the rule's owner and the rule is enabled. A rule holds at most 25 undecided
proposals: a run writes up to that bound and reports the rest as `deferred`.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
from typing import Any

from loom.cli_apply import APPLY_HINT, add_apply_flags

# The counts of the answer, in the order they are printed.
_COUNTS = ("would_apply", "applied", "failed", "noop", "refused", "already_copied")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "copy-rule",
        help="preview or run a namespace's copy rule",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    run = actions.add_parser(
        "run",
        help="preview what a copy rule would propose, or propose it with --apply",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run.add_argument("rule_id", help="the rule to run")
    run.add_argument("--namespace", required=True, help="the namespace that keeps the rule")
    run.add_argument(
        "--revision", type=int, help="the revision a preview printed; required with --apply"
    )
    add_apply_flags(run, sends="propose each new match")
    run.add_argument("--org", help="its org (default: the token's)")
    run.add_argument(
        "--server",
        help="server URL (default: LOOM_BASE_URL, else the one `loom login` signed in to)",
    )
    run.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


async def _answer(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    """The `memory.copy_rule.run` answer for the rule, with the stored session."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "", args.namespace, "loom-cli", base_url=base_url, profile=args.profile
    )
    try:
        if not args.org:
            # The org, from the token unless given, as `loom call` reads it.
            claims = agent.transport.token_claims()
            agent.org = (claims.org if claims else None) or "dev"
        body: dict[str, Any] = {"rule_id": args.rule_id, "dry_run": args.dry_run}
        if not args.dry_run:
            body["revision"] = args.revision
        answer: dict[str, Any] = await agent.call("memory.copy_rule.run", body)
        return answer
    finally:
        await agent.close()


def _line(text: object) -> str:
    """`text` on one terminal line: a key is its writer's text, so a line break or a
    control character in it is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def render(answer: Mapping[str, Any]) -> str:
    """The answer as lines: the rule and its revision, the counts, then each row."""
    wrote = answer.get("dry_run") is False
    out = [
        f"copy rule {_line(answer.get('rule_id'))} revision {_line(answer.get('revision'))}, "
        f"from {_line(answer.get('from_namespace'))}: "
        f"{'run' if wrote else 'preview'}, {answer.get('matched', 0)} matched"
        + (
            "; more than 1000 matched, the first 1000 were evaluated"
            * bool(answer.get("truncated"))
        ),
        ", ".join(f"{name} {answer.get(name, 0)}" for name in _COUNTS)
        + f"; {answer.get('pending', 0)} undecided before this call",
    ]
    reasons = answer.get("reasons")
    if isinstance(reasons, Mapping) and reasons:
        out.append("reasons: " + ", ".join(f"{_line(k)} {_line(v)}" for k, v in reasons.items()))
    for row in answer.get("rows") or []:
        if isinstance(row, Mapping):
            why = f" ({_line(row['reason'])})" if row.get("reason") else ""
            out.append(f"  {_line(row.get('status'))}{why}: {_line(row.get('memory_key'))}")
    return "\n".join(out)


def run(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom copy-rule run` prints. A run without `--revision` sends nothing."""
    if not args.dry_run and args.revision is None:
        raise ValueError(
            "--apply needs --revision: preview the rule first and pass the revision it prints"
        )
    answer = asyncio.run(_answer(args, base_url))
    if not args.dry_run:
        return render(answer)
    revision = _line(answer.get("revision"))
    return f"{render(answer)}\n{APPLY_HINT}, with --revision {revision}"
