"""`loom skill check <dir>`: check a skill folder against the server's package rules.

Reads the folder (`loom.skills.read_folder`), sends its files to `skill.check` and
prints what was left out, every refusal, the findings, the operations the text names
and the content hash. Exit 0 when the package rules pass, 1 on a refusal, 2 when the
folder cannot be read (nothing is sent) or the server does not serve the op.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from loom.skills import FolderError, FolderFiles, read_folder

OP = "skill.check"

_HELP = """Check a skill folder (a SKILL.md and the text files beside it) against the
package rules of the server, and list the operations its text names.

  loom skill check skills/deploy-notes
  loom skill check skills/deploy-notes --namespace team --json

Files whose path has a segment starting with `.`, and a __MACOSX folder, are left out
and listed. A link, a file that is not a regular file and a file that is not UTF-8 stop
the command before anything is sent.

A passing check says the package rules pass. It does not say the text is safe to follow.

Exit 0 when the rules pass, 1 on a refusal, 2 when the folder cannot be read or the
server does not serve skill.check.
"""


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "skill",
        help="check a skill folder against the server's package rules",
        description=_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    check = actions.add_parser(
        "check",
        help="check a folder and list the operations it names",
        description=_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check.add_argument("dir", help="the skill folder: it holds SKILL.md")
    check.add_argument("--namespace", help="namespace to check under (default: the token's first)")
    check.add_argument("--org", help="its org (default: the token's)")
    check.add_argument("--json", action="store_true", help="print the answer as JSON")
    check.add_argument("--server", help="server URL (default: LOOM_BASE_URL or localhost)")
    check.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


def local_findings(
    folder: Path, files: FolderFiles, answer: dict[str, Any]
) -> list[dict[str, Any]]:
    """What only the reader of the folder knows: the paths it left out, and a folder
    whose name is not the frontmatter `name` (the server never sees the folder's name)."""
    found = [
        {"code": "left_out", "path": path, "line": 0, "message": f"{path}: not sent"}
        for path in files.left_out
    ]
    name = answer.get("name") or ""
    if name and folder.name != name:
        found.append(
            {
                "code": "folder_name_differs",
                "path": "SKILL.md",
                "line": 0,
                "message": "SKILL.md: the folder's name is not the frontmatter `name`; the "
                "open skill format requires them equal",
            }
        )
    return found


def _shown(text: object) -> str:
    """`text` with each character that is not printable written as its escape (`\\x1b`).
    A file name can hold any of them, and a terminal that acts on one can hide the lines
    after it."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in str(text)
    )


def _operation_line(entry: dict[str, Any], build: str) -> str:
    head = f"  {entry.get('name'):<34} {entry.get('kind'):<5}"
    where = f"{entry.get('path')}:{entry.get('line')}"
    if not entry.get("known"):
        held = f"not held by build {build}" if build else "not held by this build"
        return f"{head} {held}  {where}"
    role = str(entry.get("required_role") or "-").lower()
    return f"{head} {role:<14} mcp={entry.get('mcp')}  {where}"


def _note_line(kind: str, note: dict[str, Any]) -> str:
    """One refusal or finding. A message opens with its file's path, except that the
    server names a file whose path is invalid by its place in the request, which the
    report does not print: the path follows such a message."""
    message, path = str(note.get("message") or ""), str(note.get("path") or "")
    where = "" if message.startswith(path) else f"  {path}"
    return f"{kind:<10} {note.get('code'):<24} {message}{where}"


def render(answer: dict[str, Any], local: list[dict[str, Any]], build: str) -> str:
    """The report as text: local findings, refusals, findings, operations, hash, verdict."""
    lines = [f"left out   {f['path']}" for f in local if f["code"] == "left_out"]
    lines += [_note_line("refused", r) for r in answer.get("refusals") or []]
    findings = [*(answer.get("findings") or []), *(f for f in local if f["code"] != "left_out")]
    lines += [_note_line("finding", f) for f in findings]
    operations = answer.get("operations") or []
    if operations:
        lines.append("operations named in code spans:")
        lines += [_operation_line(entry, build) for entry in operations]
    if answer.get("content_sha256"):
        lines.append(f"content_sha256  {answer['content_sha256']}")
    size = f"{answer.get('file_count', 0)} files, {answer.get('bytes', 0)} bytes"
    if answer.get("ok"):
        lines.append(f"ok: the package rules pass ({size}). This does not say the text is safe.")
    else:
        lines.append(f"refused: {len(answer.get('refusals') or [])} rules broken ({size})")
    return "\n".join(_shown(line) for line in lines)


async def _check(
    args: argparse.Namespace, files: FolderFiles, server: str | None
) -> tuple[Any, str]:
    """The op's answer and the serving build's commit; `None` when the op is not served."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "", args.namespace or "", "loom-cli", base_url=server, profile=args.profile
    )
    try:
        # The identity, from the token unless given, as `loom call` reads it.
        claims = agent.transport.token_claims()
        agent.org = args.org or (claims.org if claims else None) or "dev"
        agent.namespace = args.namespace or (
            claims.namespaces[0] if claims and claims.namespaces else "local"
        )
        caps = await agent.capabilities()
        if not caps.has(OP):
            return None, caps.build_commit
        return await agent.call(OP, files=list(files)), caps.build_commit
    finally:
        await agent.close()


def run(args: argparse.Namespace, server: str | None) -> int:
    """Run `loom skill check`; a request that fails raises, as every command's does."""
    folder = Path(args.dir)
    try:
        files = read_folder(folder)
    except (FolderError, OSError) as e:
        print(f"loom skill check: {_shown(e)}; nothing was sent", file=sys.stderr)
        return 2
    answer, build = asyncio.run(_check(args, files, server))
    if answer is None:
        print(f"loom skill check: this server does not serve {OP}", file=sys.stderr)
        return 2
    local = local_findings(folder.resolve(), files, answer)
    if args.json:
        print(json.dumps({**answer, "findings": [*answer.get("findings", []), *local]}, indent=2))
    else:
        print(render(answer, local, build))
    return 0 if answer.get("ok") else 1
