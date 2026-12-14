"""`loom copy-rule run | schedule | list`: preview or run a namespace's copy rule,
consent to its schedule, and list a namespace's rules.

  loom copy-rule run runbooks --namespace team
  loom copy-rule run runbooks --namespace team --apply --revision 3
  loom copy-rule schedule runbooks --namespace team --every 1d --revision 3
  loom copy-rule schedule runbooks --namespace team --off
  loom copy-rule list --namespace team

Without `--apply`, `run` previews the rule with `memory.copy_rule.run`: it prints the
rule's revision, how many source memories the rule selects and what a run would do
with them, then one line per memory with its status, the reason and its key. Nothing is
written, and no memory's text is printed.

With `--apply` it runs the rule: each new match is written as a proposal under the
owner's name, for another administrator of the namespace to accept or reject. A rule
holds at most 25 undecided proposals: a run writes up to that bound and reports the
rest as `deferred`. Two callers run a rule, and the server refuses any other:

- The rule's owner, signed in, for an enabled rule. The run names the revision it
  previewed with `--revision`, and is refused when the rule changed since.
- A service account that writes the namespace, for a rule whose owner consented to a
  schedule that is live and due. It runs without `--revision`; one it passes is checked.
  The run is made on the owner's authority and recorded: the command prints `outcome:`
  with what it was recorded as, and exits 1 for `refused` and `failed`. An account
  that does not read the rule's source is printed the proposals written and no count
  over the source.

`schedule` stores your consent that the rule may run unattended every `--every` hours
or days (`1h` to `720h`, `1d` to `30d`) at the revision you previewed, named with
`--revision`; `--off` turns the schedule off. It reads the rule and saves it back as
stored with the schedule, at once. The caller is the rule's owner. A consent for a
revision the rule is not at is refused, a change of the rule's conditions ends the
schedule, and a pause keeps it. Storing a schedule runs nothing.

`list` prints one line a rule, by id: its revision, source, whether it is enabled, its
owner, its schedule, its last unattended run and when it is next due; `--json` prints
the answer whole. The reason of a last run is printed for the rule's owner and for a
caller who reads the rule's source.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_declaration import agent_options

# The counts of the answer, in the order they are printed.
_COUNTS = ("would_apply", "applied", "failed", "noop", "refused", "already_copied")
# `--every`: a whole number of hours or days.
_EVERY = re.compile(r"([1-9][0-9]*)([hd])")

# Sends one op for the command's namespace and answers its result.
_Call = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _add_target(p: Any, *, namespace: str) -> None:
    p.add_argument("--namespace", required=True, help=namespace)
    p.add_argument("--org", help="its org (default: the token's)")
    p.add_argument(
        "--server",
        help="server URL (default: LOOM_BASE_URL, else the one `loom login` signed in to)",
    )
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "copy-rule",
        help="preview, run, schedule and list a namespace's copy rules",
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
    run.add_argument(
        "--revision",
        type=int,
        help="the revision a preview printed; the owner's run with --apply needs it",
    )
    add_apply_flags(run, sends="propose each new match")
    _add_target(run, namespace="the namespace that keeps the rule")
    schedule = actions.add_parser(
        "schedule",
        help="consent that a copy rule runs unattended at the revision previewed, or turn it off",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    schedule.add_argument("rule_id", help="the rule to schedule")
    schedule.add_argument(
        "--every", metavar="<n>h|<n>d", help="the interval: 1h to 720h, or 1d to 30d"
    )
    schedule.add_argument(
        "--revision", type=int, help="the revision a preview printed; required with --every"
    )
    schedule.add_argument("--off", action="store_true", help="turn the rule's schedule off")
    _add_target(schedule, namespace="the namespace that keeps the rule")
    listing = actions.add_parser(
        "list",
        help="list a namespace's copy rules with their schedules and last runs",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    listing.add_argument("--json", action="store_true", help="print the answer as JSON")
    _add_target(listing, namespace="the namespace whose rules to list")


async def _calls(
    args: argparse.Namespace,
    base_url: str | None,
    steps: Callable[[_Call], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """What `steps` answers, given a call that sends one op with the stored session."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "",
        args.namespace,
        "loom-cli",
        base_url=base_url,
        profile=args.profile,
        **agent_options(),
    )
    try:
        if not args.org:
            # The org, from the token unless given, as `loom call` reads it.
            claims = agent.transport.token_claims()
            agent.org = (claims.org if claims else None) or "dev"
        return await steps(agent.call)
    finally:
        await agent.close()


def _line(text: object) -> str:
    """`text` on one terminal line: a key is its writer's text, so a line break or a
    control character in it is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def render(answer: Mapping[str, Any]) -> str:
    """The answer as lines: the rule and its revision, the counts, the outcome a
    service account's run was recorded as, then each row. Where the server withheld
    the counts over the source, the lines say so and print none of them: a withheld
    count is never a zero."""
    wrote = answer.get("dry_run") is False
    head = (
        f"copy rule {_line(answer.get('rule_id'))} revision {_line(answer.get('revision'))}, "
        f"from {_line(answer.get('from_namespace'))}: {'run' if wrote else 'preview'}, "
    )
    pending = f"; {answer.get('pending', 0)} undecided before this call"
    if answer.get("source_counts") == "withheld":
        out = [
            head + "source counts withheld",
            f"applied {answer.get('applied', 0)}, failed {answer.get('failed', 0)}" + pending,
        ]
    else:
        out = [
            head
            + f"{answer.get('matched', 0)} matched"
            + (
                "; more than 1000 matched, the first 1000 were evaluated"
                * bool(answer.get("truncated"))
            ),
            ", ".join(f"{name} {answer.get(name, 0)}" for name in _COUNTS) + pending,
        ]
    outcome = answer.get("outcome")
    if outcome:
        why = f" ({_line(answer['reason'])})" if answer.get("reason") else ""
        out.append(f"outcome: {_line(outcome)}{why}")
    reasons = answer.get("reasons")
    if isinstance(reasons, Mapping) and reasons:
        out.append("reasons: " + ", ".join(f"{_line(k)} {_line(v)}" for k, v in reasons.items()))
    for row in answer.get("rows") or []:
        if isinstance(row, Mapping):
            why = f" ({_line(row['reason'])})" if row.get("reason") else ""
            out.append(f"  {_line(row.get('status'))}{why}: {_line(row.get('memory_key'))}")
    return "\n".join(out)


def _run(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom copy-rule run` prints. The server decides who may run without a
    revision. A run recorded `refused` or `failed` raises with the answer, so the
    command fails as a scheduler reads it."""
    body: dict[str, Any] = {"rule_id": args.rule_id, "dry_run": args.dry_run}
    if not args.dry_run and args.revision is not None:
        body["revision"] = args.revision
    answer = asyncio.run(_calls(args, base_url, lambda call: call("memory.copy_rule.run", body)))
    if not args.dry_run:
        if answer.get("outcome") in ("refused", "failed"):
            raise ValueError(render(answer))
        return render(answer)
    revision = _line(answer.get("revision"))
    return f"{render(answer)}\n{APPLY_HINT}, with --revision {revision}"


def every_hours(text: str) -> int:
    """The hours `--every` names: `<n>h`, or `<n>d` as 24 times n; 1 to 720."""
    found = _EVERY.fullmatch(text)
    hours = int(found[1]) * (24 if found[2] == "d" else 1) if found else 0
    if not 1 <= hours <= 720:
        raise ValueError("--every takes a whole number of hours or days, 1h to 720h or 1d to 30d")
    return hours


def _consent(args: argparse.Namespace) -> dict[str, Any]:
    """The schedule fields the command sends; a command that names no interval, one out
    of range or no revision fails here, before a request."""
    if args.off:
        if args.every is not None or args.revision is not None:
            raise ValueError("--off takes neither --every nor --revision")
        return {"schedule_hours": 0}
    if args.every is None:
        raise ValueError("name the interval with --every <n>h|<n>d, or pass --off")
    hours = every_hours(args.every)
    if args.revision is None:
        raise ValueError(
            "--every needs --revision: preview the rule first and pass the revision it prints"
        )
    return {"schedule_hours": hours, "schedule_revision": args.revision}


def _schedule(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom copy-rule schedule` prints: the rule's schedule after the save."""
    consent = _consent(args)

    async def steps(call: _Call) -> dict[str, Any]:
        listed = await call("memory.copy_rule.list", {"rule_id": args.rule_id})
        rules = listed.get("rules") or []
        if not rules:
            raise ValueError(f"no copy rule {args.rule_id} in {args.namespace}")
        # The rule as stored, so the save changes its schedule and nothing else.
        stored = {name: rules[0][name] for name in ("from_namespace", "conditions", "enabled")}
        return await call("memory.copy_rule.set", {"rule_id": args.rule_id, **stored, **consent})

    answer = asyncio.run(_calls(args, base_url, steps))
    if "schedule_hours" in (answer.get("ignored_args") or ()):
        raise ValueError("this server does not store copy rule schedules: nothing was scheduled")
    rule = answer.get("rule") or {}
    schedule = rule.get("schedule")
    words = "no schedule"
    if isinstance(schedule, Mapping):
        live = "live" if schedule.get("live") else "not live"
        if not rule.get("enabled"):
            live += ": the rule is paused"
        words = (
            f"every {_line(schedule.get('every_hours'))}h, "
            f"consented {_line(schedule.get('consented_at'))}, {live}"
        )
    return f"copy rule {_line(rule.get('rule_id'))} revision {_line(rule.get('revision'))}: {words}"


def _last_run(rule: Mapping[str, Any]) -> str:
    """What a rule's line says of its last unattended run and of when it is next due.
    The reason follows the outcome when the server served one."""
    last = rule.get("last_run")
    words = "; never run"
    if isinstance(last, Mapping):
        why = f" ({_line(last['reason'])})" if last.get("reason") else ""
        words = (
            f"; last run {_line(last.get('started_at'))} {_line(last.get('outcome'))}{why}: "
            f"proposed {_line(last.get('applied', 0))}, failed {_line(last.get('failed', 0))}, "
            f"{_line(last.get('pending', 0))} undecided"
        )
    due = rule.get("next_due")
    return words + (f"; next due {_line(due)}" if due is not None else "")


def render_list(answer: Mapping[str, Any]) -> str:
    """One line a rule, in the answer's order; "" for a namespace with no rule."""
    out = []
    for rule in answer.get("rules") or []:
        schedule = rule.get("schedule")
        words = "none"
        if isinstance(schedule, Mapping):
            words = (
                f"every {_line(schedule.get('every_hours'))}h "
                f"for revision {_line(schedule.get('revision'))}, "
                f"consented {_line(schedule.get('consented_at'))}, "
                f"{'live' if schedule.get('live') else 'not live'}"
            )
        out.append(
            f"{_line(rule.get('rule_id'))} revision {_line(rule.get('revision'))}, "
            f"from {_line(rule.get('from_namespace'))}, "
            f"{'enabled' if rule.get('enabled') else 'paused'}, "
            f"owner {_line(rule.get('owner'))}; schedule: {words}" + _last_run(rule)
        )
    return "\n".join(out)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom copy-rule <action>`: prints its text when there is some; a request that
    fails raises, as every command's does."""
    if out := _printed(args, base_url):
        print(out)
    return 0


def _printed(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom copy-rule <action>` prints; "" prints nothing."""
    if args.action == "schedule":
        return _schedule(args, base_url)
    if args.action == "list":
        answer = asyncio.run(_calls(args, base_url, lambda call: call("memory.copy_rule.list", {})))
        return json.dumps(answer, indent=2, default=str) if args.json else render_list(answer)
    return _run(args, base_url)
