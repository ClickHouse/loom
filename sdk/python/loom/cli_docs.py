"""`loom docs`: Loom's documents from a terminal, with the stored session (`loom login`).
`loom knowledge` runs on the server host; `loom docs` reaches any server you signed in to.

  loom docs ls docs/adr/
  loom docs cat docs/adr/0001.md --lines 10:40 -n
  loom docs grep -i 'token validation' docs/

Every command reads in `--namespace` (default: the first namespace of your token, as
`loom call` reads it). Exit 0 when it printed what was asked, 1 when there was nothing to
print (no entry, no line, no match), 2 when it could not run: a usage error, a refusal of
the server, a server out of reach, or a field or an operation the server does not support.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from loom.cli_declaration import agent_options
from loom.errors import LoomError, NotAppliedError

if TYPE_CHECKING:
    from loom.agent import Agent

EXIT_OK, EXIT_NEGATIVE, EXIT_FAILED = 0, 1, 2
# Every string a `loom docs` command prints of its own, by key.
CLI_TEXT: Mapping[str, str] = {
    "cli.refused": "loom docs {cmd}: {message} ({reason})",
    "cli.not_supported": "this server does not support {field}; nothing was {what}",
    "cli.files.ls_stopped": "loom docs ls: stopped after {n} entries; list a deeper prefix",
    "cli.files.no_such_document": "loom docs cat: {address}: no such document",
    "cli.files.grep_stopped": (
        "loom docs grep: stopped after {n} lines; narrow the pattern or the prefix, or raise "
        "--limit"
    ),
}
# The address form that names a document's namespace: namespace names never hold '/'.
KNOWLEDGE_ADDRESS = "knowledge:"

Runner = Callable[[argparse.Namespace, "Agent"], Awaitable[int]]
Done = Literal["listed", "printed", "searched"]


def add_parser(sub: Any) -> None:
    from loom import cli_docs_files

    p = sub.add_parser(
        "docs",
        help="read Loom's documents as files with the stored session "
        "(`loom knowledge` runs on the server host)",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--namespace", help="the namespace to read (default: your token's first namespace)"
    )
    common.add_argument("--org", help="its org (default: the token's)")
    common.add_argument(
        "--server",
        help="server URL (default: LOOM_BASE_URL, else the one `loom login` signed in to)",
    )
    common.add_argument(
        "--profile", help="credentials profile (default: LOOM_PROFILE or 'default')"
    )
    common.add_argument("--json", action="store_true", help="print the operation's answer")
    actions = p.add_subparsers(dest="action", required=True)
    cli_docs_files.add_ls_parser(actions, common)
    cli_docs_files.add_cat_parser(actions, common)
    cli_docs_files.add_grep_parser(actions, common)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run one `loom docs` command; its exit code."""
    from loom import cli_docs_files

    commands: dict[str, tuple[Runner, Done]] = {
        "ls": (cli_docs_files.run_ls, "listed"),
        "cat": (cli_docs_files.run_cat, "printed"),
        "grep": (cli_docs_files.run_grep, "searched"),
    }
    runner, done = commands[args.action]

    async def go() -> int:
        try:
            async with docs_session(args, base_url) as agent:
                return await runner(args, agent)
        except NotAppliedError as e:
            return refuse_not_applied(e.fields, what=done)
        except LoomError as e:
            return fail(args.action, e)

    return asyncio.run(go())


@contextlib.asynccontextmanager
async def docs_session(args: argparse.Namespace, base_url: str | None) -> AsyncIterator[Agent]:
    """An agent with the stored session on `--namespace` and `--org`, each from the token
    unless given (as `loom call` reads them), closed on the way out."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "",
        args.namespace or "",
        "loom-cli",
        base_url=base_url,
        profile=args.profile,
        **agent_options(),
    )
    try:
        claims = agent.transport.token_claims()
        agent.org = args.org or (claims.org if claims else None) or "dev"
        agent.namespace = args.namespace or (
            claims.namespaces[0] if claims and claims.namespaces else "local"
        )
        yield agent
    finally:
        await agent.close()


def fail(cmd: str, err: LoomError) -> int:
    """Print a refusal of the server, or why it could not be reached, with its reason (the
    error code when it names none); exit 2."""
    message = err.detail.get("message") or str(err)
    reason = err.detail.get("reason") or err.code
    print(
        CLI_TEXT["cli.refused"].format(cmd=cmd, message=_escaped(message), reason=_escaped(reason)),
        file=sys.stderr,
    )
    return EXIT_FAILED


def refuse_not_applied(fields: Sequence[str], *, what: Done) -> int:
    """Print that the server does not support `fields` (or an operation), so nothing was
    done; exit 2."""
    print(
        CLI_TEXT["cli.not_supported"].format(field=", ".join(fields), what=what),
        file=sys.stderr,
    )
    return EXIT_FAILED


def resolve_document(target: str, *, namespace: str) -> tuple[str, str]:
    """(namespace, source_uri) of a document address: `knowledge:<namespace>/<source_uri>`
    names its namespace, anything else is a source_uri in `namespace`."""
    named, slash, source_uri = target.removeprefix(KNOWLEDGE_ADDRESS).partition("/")
    if target.startswith(KNOWLEDGE_ADDRESS) and named and slash and source_uri:
        return named, source_uri
    return namespace, target


def address(namespace: str, source_uri: str, *, qualified: bool) -> str:
    """A document's address as the commands print it: its source_uri, or its knowledge
    address when the command reads more than one namespace, so `cat` reads it back."""
    return f"{KNOWLEDGE_ADDRESS}{namespace}/{source_uri}" if qualified else source_uri


def line(text: object, *, keep: str = "\t") -> str:
    """`text` for standard output: as stored when the output is piped, so tools read it
    exactly; on a terminal every character that is not printable, but those in `keep`, is
    shown escaped, so stored control sequences never reach the terminal."""
    return _escaped(text, keep) if sys.stdout.isatty() else str(text)


def _escaped(text: object, keep: str = "") -> str:
    """`text` with every character that is not printable, but those in `keep`, in its
    `repr` form."""
    return "".join(c if c.isprintable() or c in keep else repr(c)[1:-1] for c in str(text))
