"""`loom knowledge source push status|enable|confirm|disable`: the change notifications
a source's provider sends, over `knowledge.source.push_status`,
`knowledge.source.push_configure` and `knowledge.source.push_confirm`, as the token's
principal. The text form prints the keys named here and no other, so a field a later
server adds is not printed by this build; `--json` prints the answer whole. A pending
verification token is printed only by `status --reveal-challenge`. A signing secret is
read from a file or standard input, sent in the one request and printed nowhere. The
deployment's switch and the next step are worded on standard error, the switch on
standard output in the text form. The server, the token and every refusal are
`server.cli.knowledge_source._call`'s."""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from datetime import UTC, datetime
from typing import Any

from server.cli.knowledge_source import _call, _common, _one_line, _text_file

SWITCH_OFF = (
    "Source push is off on this deployment: no notification is answered and every source "
    "keeps polling. An operator sets LOOM_KNOWLEDGE_SOURCE_PUSH_ENABLED=true; a setup can "
    "be read and disabled meanwhile."
)
# The text keys of an answer printed as they are, in the order they print.
TEXT_KEYS = (
    "status",
    "provider",
    "generation",
    "callback_url",
    "provider_id",
    "challenge_fingerprint",
)

_PUSH_HELP = (
    "Read, start, confirm and end the change notifications a source's provider sends; "
    "the source keeps polling beside them."
)
_STATUS_HELP = (
    "Print a source's notification setup: its status, its callback address, its "
    "generation, its channels' expiry and the last notification that started a sync "
    "(knowledge.source.push_status). A pending Notion verification token is printed only "
    "with --reveal-challenge."
)
_ENABLE_HELP = (
    "Start a new notification setup for a gdrive, notion or linear source and print its "
    "status, the address to give the provider and the next step "
    "(knowledge.source.push_configure). A source that has a setup gets a new one: its "
    "address changes, and a notion or linear source is confirmed again."
)
_CONFIRM_HELP = (
    "Activate the pending setup of a notion or linear source "
    "(knowledge.source.push_confirm). Give the pending setup's --generation as `push "
    "status` prints it. A notion setup takes --challenge-fingerprint and a linear one "
    "--signing-secret-file: the secret itself is never an argument."
)
_DISABLE_HELP = (
    "End a source's notification setup; the source keeps polling (knowledge.source.push_configure)."
)

# The next step of a setup, by its status and provider: each ends in the command that
# takes it, which `_next_step` completes with the source and what the answer holds.
_NEXT_LINEAR = (
    "Next: create a webhook in Linear with the callback_url, subscribed to Documents and "
    "Projects, then confirm with a file that holds its signing secret (- reads standard "
    "input): loom knowledge source push confirm"
)
_NEXT_NOTION_TOKEN = (
    "Next: add the callback_url to the Notion connection, subscribed to the page, "
    "database and data source events. When Notion has sent its verification token, read "
    "it: loom knowledge source push status"
)
_NEXT_NOTION_CONFIRM = (
    "Next: verify the token in Notion (push status --reveal-challenge prints it), then "
    "confirm: loom knowledge source push confirm"
)
_NEXT_UNFINISHED = (
    "Next: the setup did not finish. Start a new one: loom knowledge source push enable"
)
_NEXT_OBSOLETE = (
    "Next: the source's credential or items changed after this setup. Start a new one: "
    "loom knowledge source push enable"
)
_NEXT_EXPIRED = (
    "Next: a channel passed its expiry without a renewal. Start a new setup: "
    "loom knowledge source push enable"
)


def register_knowledge_source_push_cli(ssub: Any) -> None:
    push = ssub.add_parser("push", help=_PUSH_HELP, description=_PUSH_HELP)
    psub = push.add_subparsers(dest="push_command", required=True)
    p_status = _command(psub, "status", _STATUS_HELP)
    p_status.add_argument(
        "--reveal-challenge",
        action="store_true",
        help="Also print the verification token a pending Notion setup holds, to paste into Notion",
    )
    p_status.set_defaults(func=_cmd_status)
    _command(psub, "enable", _ENABLE_HELP).set_defaults(func=_cmd_configure, enabled=True)
    p_confirm = _command(psub, "confirm", _CONFIRM_HELP)
    p_confirm.add_argument(
        "--generation",
        required=True,
        help="The pending setup's generation, as `push status` prints it",
    )
    proof = p_confirm.add_mutually_exclusive_group(required=True)
    proof.add_argument(
        "--challenge-fingerprint",
        metavar="FINGERPRINT",
        help="notion: the challenge_fingerprint `push status` prints, once the token is "
        "verified in Notion",
    )
    proof.add_argument(
        "--signing-secret-file",
        metavar="FILE",
        help="linear: the file holding the webhook's signing secret; - reads it from stdin",
    )
    p_confirm.set_defaults(func=_cmd_confirm)
    _command(psub, "disable", _DISABLE_HELP).set_defaults(func=_cmd_configure, enabled=False)


def _command(psub: Any, name: str, text: str) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = psub.add_parser(name, help=text, description=text)
    _common(parser)
    parser.add_argument("--name", required=True, help="The source's name in the namespace")
    parser.add_argument("--json", action="store_true", help="Print the answer as JSON")
    return parser


def _expiry(value: float) -> str:
    """Epoch seconds as ISO UTC to the second, the form `last_delivery_at` has; a number
    the calendar refuses as it is."""
    try:
        return datetime.fromtimestamp(value, tz=UTC).replace(microsecond=0).isoformat()
    except (OverflowError, OSError, ValueError):
        return str(value)


def _lines(out: dict[str, Any], reveal: bool) -> list[str]:
    """An answer in words: the switch line when the deployment's switch is not on, then
    `<key>: <value>` for each key this module names that holds a value. Text is kept on
    its line (`_one_line`); the verification token prints only with `reveal`; an active
    setup that answers an empty `last_delivery_at` says none came yet."""
    lines = [] if out.get("enabled") is True else [SWITCH_OFF]
    shown = (*TEXT_KEYS, "verification_token") if reveal else TEXT_KEYS
    for key in shown:
        value = out.get(key)
        if isinstance(value, str) and value:
            lines.append(f"{key}: {_one_line(value)}")
    channels, expires = out.get("channels"), out.get("expires_at")
    if type(channels) is int and channels > 0:
        lines.append(f"channels: {channels}")
    # A boolean is an int to `isinstance`, and no time.
    if isinstance(expires, int | float) and not isinstance(expires, bool) and expires > 0:
        lines.append(f"expires_at: {_expiry(expires)}")
    delivered = out.get("last_delivery_at")
    if isinstance(delivered, str) and delivered:
        lines.append(f"last_delivery_at: {_one_line(delivered)}")
    elif delivered == "" and out.get("status") == "active":
        lines.append("last_delivery_at: none yet")
    return lines


def _quoted(value: Any) -> str:
    """A value as one argument of a printed command, kept on its line."""
    return shlex.quote(_one_line(str(value or "")))


def _next_step(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """The one line that says what a person does next, chosen by the answer's status and
    provider; none while the deployment's switch is not on, and none for a setup that
    is active or disabled or has a status this build does not know. Each value of the
    printed command is one argument on one line (`_quoted`)."""
    if out.get("enabled") is not True:
        return []
    status, provider = out.get("status"), out.get("provider")
    fingerprint = out.get("challenge_fingerprint")
    source = f"--namespace {_quoted(args.namespace)} --name {_quoted(args.name)}"
    setup = f"{source} --generation {_quoted(out.get('generation'))}"
    if status == "obsolete":
        line = f"{_NEXT_OBSOLETE} {source}"
    elif status == "expired":
        line = f"{_NEXT_EXPIRED} {source}"
    elif status != "pending":
        return []
    elif provider == "linear":
        line = f"{_NEXT_LINEAR} {setup} --signing-secret-file FILE"
    elif provider != "notion":
        line = f"{_NEXT_UNFINISHED} {source}"
    elif fingerprint:
        line = f"{_NEXT_NOTION_CONFIRM} {setup} --challenge-fingerprint {_quoted(fingerprint)}"
    else:
        line = f"{_NEXT_NOTION_TOKEN} {source} --reveal-challenge"
    return [line]


def _send(args: argparse.Namespace, op: str, body: dict[str, Any], reveal: bool = False) -> int:
    def show(out: dict[str, Any]) -> None:
        for line in _lines(out, reveal):
            print(line)
        for line in _next_step(args, out):
            print(line, file=sys.stderr)

    def notes(out: dict[str, Any]) -> list[str]:
        return ([] if out.get("enabled") is True else [SWITCH_OFF]) + _next_step(args, out)

    if args.json:
        return _call(args, op, body, notes=notes)
    return _call(args, op, body, show=show)


def _cmd_status(args: argparse.Namespace) -> int:
    reveal = bool(args.reveal_challenge)
    body = {"name": args.name, "reveal_challenge": reveal}
    return _send(args, "knowledge.source.push_status", body, reveal)


def _cmd_configure(args: argparse.Namespace) -> int:
    body = {"name": args.name, "enabled": bool(args.enabled)}
    return _send(args, "knowledge.source.push_configure", body)


def _cmd_confirm(args: argparse.Namespace) -> int:
    body = {"name": args.name, "generation": args.generation}
    path = args.signing_secret_file
    if path is None:
        body["challenge_fingerprint"] = args.challenge_fingerprint
    else:
        # Not echoed: a secret typed in place of a path arrives here. `os.path.exists`
        # answers False where `Path.exists` raises with the value in its message (a
        # value longer than a file's name), and True for a pipe, which is read.
        if path != "-" and not os.path.exists(path):
            print("--signing-secret-file: cannot read the file it names", file=sys.stderr)
            return 2
        secret = _text_file(path, "--signing-secret-file")
        if secret is None:
            return 2
        if not secret:
            print(f"--signing-secret-file: {path} holds no secret", file=sys.stderr)
            return 2
        body["signing_secret"] = secret
    return _send(args, "knowledge.source.push_confirm", body)


__all__ = ["SWITCH_OFF", "register_knowledge_source_push_cli"]
