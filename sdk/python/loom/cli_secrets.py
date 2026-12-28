"""A secret a command sends, such as a live source's credential, read from a file, standard
input or a named environment variable, never from an argument: an argument stays in the
shell history and in the process list, where any user of the machine reads it.

`add_secret_options` declares `--<what>-file PATH` (`-` reads standard input) and
`--<what>-env NAME` on a `SecretParser`, and a `--<what>` option that refuses with exit 2
before anything is sent. `read_secret` reads the one given. A field token that would carry
the secret (`credential=…`) and a leftover argument that might be it are refused before
any token is typed (`leftover_refusal`, which `loom.cli` asks), and so is an argument
argparse itself refuses. No message names the value: a refusal and every `SecretError`
name the option and not its argument, which may be the value given in place of a name, and
a decoding error is raised without its cause, which holds the bytes.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Collection, Sequence
from typing import Any, Final, NoReturn

# The longest secret read, in bytes; a longer one is refused before it is decoded.
SECRET_MAX_BYTES: Final = 65_536
# A field token's name: its first segment is a body field, a later one a key inside it.
_FIELD_TOKEN: Final = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\.[^.=]+)*:?=")
# argparse's errors that name options and nothing else; any other may quote an argument.
_OPTIONS_ONLY: Final = re.compile(
    r"the following arguments are required: [-\w/, ]+"
    r"|argument [-\w/]+: (?:expected one argument|not allowed with argument [-\w/]+)"
)


class SecretError(ValueError):
    """A secret that could not be read. The message names the option, never the value."""


def hint(what: str) -> str:
    """How to give the secret: its two options."""
    return f"give the {what} with --{what}-file PATH (- reads standard input) or --{what}-env NAME"


def refusal(command: str, what: str) -> str:
    """The refusal of a secret written on the command line, which sent nothing."""
    return (
        f"{command}: a {what} is never taken on the command line, and nothing was sent; "
        f"{hint(what)}"
    )


def stray_refusal(command: str, op: str, what: str, listing: str = "") -> str:
    """The refusal of an argument that is no option of `command` and no field of `op`, a
    misspelt one included: it may be the secret, so it is not shown. `listing` is the
    command that lists the op's fields, printed with the session options of the run; a
    caller that holds no parsed argument gives none, and the op is named alone."""
    fields = f"the fields ({listing})" if listing else f"the fields of {op}"
    return (
        f"{command}: an argument is no option of this command and no field of {op}; it may "
        f"be the {what}, so it is not shown, and nothing was sent; check the options "
        f"({command} --help) and {fields}, and {hint(what)}"
    )


class SecretParser(argparse.ArgumentParser):
    """The parser of a command that may read a secret. argparse words some errors with the
    argument it refuses, such as `--json=<value>` for an option that takes no value, and
    that argument may be the secret: once `add_secret_options` declares one, every error
    but one that names options alone gets `stray_refusal` instead. A parser that declares
    no secret keeps argparse's words."""

    def error(self, message: str) -> NoReturn:
        secret = self.get_default("secret_fields")
        if secret and not _OPTIONS_ONLY.fullmatch(message):
            command = self.get_default("command") or self.prog
            self.exit(2, stray_refusal(command, self.get_default("tokens_op"), secret[0]) + "\n")
        super().error(message)


class _RefuseInline(argparse.Action):
    """`--<what>`, with or without a value: exit 2 with the refusal, the value unread."""

    def __init__(
        self, option_strings: Sequence[str], dest: str, *, what: str, **kwargs: Any
    ) -> None:
        self.what = what
        # No default: the parsed arguments never hold a value under the secret's name.
        kwargs.setdefault("default", argparse.SUPPRESS)
        super().__init__(option_strings, dest, nargs="?", **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        command = getattr(namespace, "command", parser.prog)
        parser.exit(2, refusal(command, self.what) + "\n")


def add_secret_options(p: SecretParser, *, what: str) -> None:
    """`--<what>-file PATH|-` and `--<what>-env NAME`, one or the other, and `--<what>`,
    which always refuses. The parser's `secret_fields` names `what`, so a field token of
    that name is refused too, as is an argument argparse refuses, and its `stdin_options`
    names `--<what>-file`, so a field token does not read the standard input it reads; the
    parser declares the op its tokens belong to (`tokens_op`), whose fields a leftover
    argument is checked against."""
    given = p.add_mutually_exclusive_group()
    given.add_argument(
        f"--{what}-file",
        metavar="PATH",
        help=f"read the {what} from this file, or from standard input with -",
    )
    given.add_argument(
        f"--{what}-env",
        metavar="NAME",
        help=f"read the {what} from this environment variable",
    )
    p.add_argument(
        f"--{what}",
        action=_RefuseInline,
        what=what,
        metavar="REFUSED",
        help=f"refused: a {what} is read from --{what}-file or --{what}-env only",
    )
    p.set_defaults(secret_fields=(what,), stdin_options=(f"{what}_file",))


def secret_given(args: argparse.Namespace, *, what: str) -> bool:
    """Whether the run named a file or a variable for the secret."""
    return getattr(args, f"{what}_file", None) is not None or (
        getattr(args, f"{what}_env", None) is not None
    )


def _bytes(args: argparse.Namespace, what: str) -> bytes:
    """The secret's bytes, at most one past `SECRET_MAX_BYTES`, from where the run named."""
    name = getattr(args, f"{what}_env", None)
    if name is not None:
        value = os.environ.get(name)
        if not value:
            raise SecretError(
                f"--{what}-env: no variable of that name is set, or it is empty; name the "
                "variable, not its value"
            )
        # The bytes the environment holds: Python decoded them with surrogateescape.
        return value.encode("utf-8", "surrogateescape")
    path = getattr(args, f"{what}_file", None)
    if path is None:
        raise SecretError(hint(what))
    try:
        if path == "-":
            return sys.stdin.buffer.read(SECRET_MAX_BYTES + 1)
        with open(path, "rb") as f:
            return f.read(SECRET_MAX_BYTES + 1)
    except OSError as e:
        raise SecretError(f"--{what}-file: {e.strerror or type(e).__name__}") from None


def read_secret(args: argparse.Namespace, *, what: str) -> str:
    """The secret from `--<what>-file` or `--<what>-env`, less one trailing line break.
    Raises `SecretError` when neither is given, or the secret is unreadable, longer than
    `SECRET_MAX_BYTES`, not UTF-8 or blank."""
    data = _bytes(args, what)
    if len(data) > SECRET_MAX_BYTES:
        raise SecretError(f"the {what} is longer than {SECRET_MAX_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretError(f"the {what} is not UTF-8 text") from None
    text = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
    if not text.strip():
        raise SecretError(f"the {what} is empty")
    return text


def leftover_refusal(
    command: str,
    op: str,
    tokens: Sequence[str],
    secret: Sequence[str],
    fields: Collection[str],
    listing: str,
) -> str | None:
    """The refusal of leftover arguments one of which may be a secret, or None when each is
    a field token (`name=…` or `name:=…`, a dotted name included) whose first segment is
    one of `fields` and none of `secret`. A token of a secret's field gets `refusal`. Any
    other argument, such as a stray value, a misspelt option or field, or a value that
    holds `=` such as padded base64, gets `stray_refusal` with `listing`, the printed
    command that lists the op's fields: none reaches a refusal that would print it."""
    for token in tokens:
        named = _FIELD_TOKEN.match(token)
        if named is not None and named.group(1) in secret:
            return refusal(command, named.group(1))
        if named is None or named.group(1) not in fields:
            return stray_refusal(command, op, secret[0], listing)
    return None
