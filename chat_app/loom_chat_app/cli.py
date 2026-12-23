"""`chat-app [--config PATH] [--json] <command>`.

Text for a person by default; under `--json`, one JSON object per line on stdout. The
exit codes do not depend on it: 1 for a command that found nothing to do, 2 for a
config refusal, 3 when the store cannot be reached, 4 when `serve` stopped because the
platform's event stream ended rather than on a stop signal; any other error that ends
`serve` is raised. A refusal never prints a value from the config file. `serve` first
runs the checks only Loom can answer (`app.live_checks`), refusing as a static error
does, then runs one replica until a stop signal, with `delegation.enabled` serving the
consent callback beside it (`callback`); its log lines are JSON either way, so
`--json` changes only how a refusal at start prints. `preview` prints a platform payload,
which is JSON either way; `--json` prints it on one line. `check-config` loads the config
file as every command does and reaches nothing else: `ok`, or the refusal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from typing import Any

from loom_chat_app import adapters, app, config, intake, inventory, store
from loom_chat_app.store.base import Store, StoreUnavailable


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chat-app", description="The Loom chat answer app.")
    parser.add_argument("--config", help="the config file (default: LOOM_CHAT_APP_CONFIG)")
    parser.add_argument("--json", action="store_true", help="one JSON object per line")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="answer chat events until SIGTERM or SIGINT, then drain")
    replay = commands.add_parser("replay", help="send a dead turn back to be answered")
    which = replay.add_mutually_exclusive_group(required=True)
    which.add_argument("turn_id", nargs="?", help="the dead turn to replay")
    which.add_argument("--list", action="store_true", help="list dead turns, newest first")
    replay.add_argument("--limit", type=_limit, default=50, help="dead turns listed (1-1000)")
    forget = commands.add_parser(
        "forget", help="delete a person's turns, feedback rows, grants and prompts"
    )
    forget.add_argument("--person", required=True, help="the person's platform member id")
    forget.add_argument("--workspace", help="only this workspace (default: every one)")
    preview = commands.add_parser(
        "preview", help="print the payload an adapter posts for a message entry"
    )
    preview.add_argument("entry", help="the message entry id")
    preview.add_argument("--adapter", help="the adapter (default: the config's)")
    preview.add_argument(
        "--var",
        action="append",
        default=[],
        type=_var,
        help="a var as k=v, in place of its example",
    )
    commands.add_parser("check-config", help="load the config file, and say ok or why not")
    return parser


def _var(text: str) -> tuple[str, str]:
    name, sep, value = text.partition("=")
    if not sep or not name:
        raise argparse.ArgumentTypeError("a var is k=v")
    return name, value


def _limit(text: str) -> int:
    n = int(text)
    if not 1 <= n <= 1000:
        raise argparse.ArgumentTypeError("the limit is 1 to 1000")
    return n


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class _Out:
    def __init__(self, as_json: bool) -> None:
        self.as_json = as_json

    def say(self, text: str, data: dict[str, Any]) -> None:
        print(json.dumps(data) if self.as_json else text)

    def fail(self, text: str, data: dict[str, Any]) -> None:
        print(json.dumps(data) if self.as_json else text, file=sys.stderr)


async def _replay(turns: Store, args: argparse.Namespace, out: _Out) -> int:
    if not args.list:
        if await turns.replay(args.turn_id):
            out.say(f"replayed {args.turn_id}", {"replayed": args.turn_id})
            return 0
        out.fail(f"no dead turn {args.turn_id}", {"error": "no_dead_turn", "turn_id": args.turn_id})
        return 1
    dead = await turns.dead(args.limit)
    total = (await turns.counts()).by_state.get("dead", 0)
    for t in dead:
        updated = t.updated_at.isoformat()
        out.say(
            f"{t.turn_id}  {t.platform}/{t.workspace}/{t.conversation}  "
            f"attempts {t.attempts}  {t.reason}  {updated}",
            {
                "turn_id": t.turn_id,
                "platform": t.platform,
                "workspace": t.workspace,
                "conversation": t.conversation,
                "attempts": t.attempts,
                "reason": t.reason,
                "updated_at": updated,
            },
        )
    out.say(f"{len(dead)} of {total} dead turns", {"shown": len(dead), "total": total})
    return 0


async def _forget(store: Store, platform: str, args: argparse.Namespace, out: _Out) -> int:
    turns, feedback, grants, prompts = await store.forget(platform, args.person, args.workspace)
    out.say(
        f"forgot {_plural(turns, 'turn', 'turns')}, "
        f"{_plural(feedback, 'feedback row', 'feedback rows')}, "
        f"{_plural(grants, 'grant row', 'grant rows')} and "
        f"{_plural(prompts, 'prompt row', 'prompt rows')}",
        {"turns": turns, "feedback": feedback, "grants": grants, "prompts": prompts},
    )
    return 0


def _preview(adapter: str, args: argparse.Namespace, out: _Out) -> int:
    if adapter not in adapters.names():
        out.fail(f"no adapter {adapter}", {"error": "no_adapter", "adapter": adapter})
        return 1
    try:
        body = inventory.preview(adapter, args.entry, dict(args.var))
    except inventory.InventoryError as e:
        out.fail(str(e), {"error": "no_entry_or_var", "entry": args.entry})
        return 1
    print(
        json.dumps(body, sort_keys=True)
        if out.as_json
        else json.dumps(body, indent=2, sort_keys=True)
    )
    return 0


async def _run(cfg: config.ChatAppConfig, args: argparse.Namespace, out: _Out) -> int:
    turns = store.for_config(cfg)
    await turns.open()
    try:
        if args.command == "replay":
            return await _replay(turns, args, out)
        # The configured platform's rows: a member id is unique within one platform.
        return await _forget(turns, cfg.platform.adapter, args, out)
    finally:
        await turns.close()


def _serve(cfg: config.ChatAppConfig) -> int:
    try:
        asyncio.run(app.main(cfg))
    except intake.IntakeEnded:
        return 4  # logged as `intake_ended` before the drain
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    out = _Out(args.json)
    if args.command == "preview" and args.adapter:
        # Needs no config, credential or network call.
        return _preview(args.adapter, args, out)
    try:
        cfg = config.load(config.path_from(args.config))
        if args.command == "check-config":
            out.say("ok", {"ok": True})
            return 0
        if args.command == "preview":
            return _preview(cfg.platform.adapter, args, out)
        if args.command == "serve":
            return _serve(cfg)
        return asyncio.run(_run(cfg, args, out))
    except config.ConfigError as e:
        data = {"refused": e.code, "key": e.path, **({"reason": e.reason} if e.reason else {})}
        out.fail(str(e), data)
        return 2
    except StoreUnavailable as e:
        out.fail(f"store unavailable: {e}", {"error": "store_unavailable", "class": str(e)})
        return 3


if __name__ == "__main__":
    sys.exit(main())
