"""`loom skill list | show | check`: read the skills a server holds, and check a folder.

`list` prints the catalog `skill.list` answers. `show` prints one skill as `skill.get`
answers it: the server's notice, `SKILL.md`, then the files beside it. Exit 0 when the
skill is printed, 1 when there is no such skill.

`check` reads a folder (`loom.skills.read_folder`), sends its files to `skill.check` and
prints what was left out, every refusal, the findings, the operations the text names
and the content hash. Exit 0 when the package rules pass, 1 on a refusal, 2 when the
folder cannot be read (nothing is sent).

Every action exits 2 when the server does not serve its op.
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
LIST_OP = "skill.list"
GET_OP = "skill.get"

_GROUP_HELP = """List and read the skills a Loom server holds, and check a skill folder
against its package rules.

  loom skill list
  loom skill show loom --builtin
  loom skill check skills/deploy-notes
"""

_LIST_HELP = """List the skills the server holds: the ones built into its image.

  loom skill list
  loom skill list --kind builtin --query memory --json

Exit 0, or 2 when the server does not serve skill.list.
"""

_SHOW_HELP = """Print one skill: the server's notice, SKILL.md, then the files beside it.

  loom skill show loom --builtin
  loom skill show loom-memory --builtin --files

A skill built into the server is named alone, with --builtin. A namespace's skill is
named <namespace>/<name>.

The notice says how the server serves the skill, not what a client has loaded.

Exit 0 when the skill is printed, 1 when there is no such skill, 2 when the server does
not serve skill.get.
"""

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


def _action(actions: Any, name: str, help: str, description: str) -> Any:
    return actions.add_parser(
        name,
        help=help,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def _caller_flags(p: Any) -> None:
    p.add_argument("--org", help="the org to call under (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the answer as JSON")
    p.add_argument("--server", help="server URL (default: LOOM_BASE_URL or localhost)")
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "skill",
        help="list and read the server's skills, and check a skill folder",
        description=_GROUP_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    listing = _action(actions, "list", "list the skills the server holds", _LIST_HELP)
    listing.add_argument("--namespace", help="namespace to list under (default: the token's first)")
    listing.add_argument(
        "--kind",
        choices=("team", "builtin", "all"),
        help="builtin: the server's own skills; team: a namespace's (default: all)",
    )
    listing.add_argument("--query", help="keep the skills whose name or description holds this")
    _caller_flags(listing)
    show = _action(actions, "show", "print one skill: its notice, SKILL.md and files", _SHOW_HELP)
    show.add_argument("skill", help="<namespace>/<name>, or <name> with --builtin")
    show.add_argument("--builtin", action="store_true", help="read a skill built into the server")
    show.add_argument("--files", action="store_true", help="print the text of every file")
    _caller_flags(show)
    check = _action(actions, "check", "check a folder and list the operations it names", _HELP)
    check.add_argument("dir", help="the skill folder: it holds SKILL.md")
    check.add_argument("--namespace", help="namespace to check under (default: the token's first)")
    _caller_flags(check)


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


def _shown(text: object, *, keep: str = "") -> str:
    """`text` with each character that is not printable written as its escape (`\\x1b`),
    except the ones in `keep`. A file name can hold any of them, and a terminal that acts
    on one can hide the lines after it."""
    return "".join(
        c if c.isprintable() or c in keep else c.encode("unicode_escape").decode("ascii")
        for c in str(text)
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


def render_list(answer: dict[str, Any]) -> str:
    """The catalog as text: one line a skill, then how many the query matches."""
    skills = answer.get("skills") or []
    lines = []
    for skill in skills:
        # A namespace's skill is named as `show` takes it; a built-in has no namespace.
        name = "/".join(part for part in (skill.get("namespace"), skill.get("name")) if part)
        lines.append(f"{skill.get('kind')!s:<8} {name:<28} {skill.get('description')}")
    total = answer.get("total", 0)
    lines.append(f"{total} skills" if len(skills) == total else f"{len(skills)} of {total} skills")
    return "\n".join(_shown(line) for line in lines)


def _text(text: object) -> str:
    """A file's text for the terminal: its line feeds and tabs kept, its last line feed
    left to the line that follows."""
    return _shown(str(text or "").removesuffix("\n"), keep="\n\t")


def render_show(answer: dict[str, Any]) -> str:
    """One skill as text: the notice, `SKILL.md`, then each file's path, size and digest,
    and its text where the answer carries it."""
    parts = [_shown(answer.get("notice")), "", _text(answer.get("content"))]
    files = answer.get("files") or []
    if files:
        parts += ["", "files:"]
        parts += [
            _shown(f"  {f.get('path')}  {f.get('bytes')} bytes  sha256 {f.get('sha256')}")
            for f in files
        ]
    for f in files:
        if f.get("text"):
            parts += ["", _shown(f"==> {f.get('path')} <=="), _text(f["text"])]
    return "\n".join(parts)


async def _call(
    args: argparse.Namespace,
    server: str | None,
    op: str,
    fields: dict[str, Any],
    namespace: str | None,
) -> tuple[Any, str]:
    """The op's answer and the serving build's commit; `None` when the op is not served."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "", namespace or "", "loom-cli", base_url=server, profile=args.profile
    )
    try:
        # The identity, from the token unless given, as `loom call` reads it.
        claims = agent.transport.token_claims()
        agent.org = args.org or (claims.org if claims else None) or "dev"
        agent.namespace = namespace or (
            claims.namespaces[0] if claims and claims.namespaces else "local"
        )
        caps = await agent.capabilities()
        if not caps.has(op):
            return None, caps.build_commit
        return await agent.call(op, **fields), caps.build_commit
    finally:
        await agent.close()


def _ask(
    args: argparse.Namespace,
    server: str | None,
    op: str,
    fields: dict[str, Any],
    namespace: str | None,
) -> tuple[Any, str]:
    """`_call`, saying so on standard error when the server does not serve the op."""
    answer, build = asyncio.run(_call(args, server, op, fields, namespace))
    if answer is None:
        print(f"loom skill {args.action}: this server does not serve {op}", file=sys.stderr)
    return answer, build


def _list(args: argparse.Namespace, server: str | None) -> int:
    fields = {"kind": args.kind, "query": args.query}
    sent = {name: value for name, value in fields.items() if value is not None}
    answer, _ = _ask(args, server, LIST_OP, sent, args.namespace)
    if answer is None:
        return 2
    print(json.dumps(answer, indent=2) if args.json else render_list(answer))
    return 0


def _show(args: argparse.Namespace, server: str | None) -> int:
    namespace, _, name = args.skill.rpartition("/")
    if args.builtin == bool(namespace):
        print(
            "loom skill show: name a namespace's skill <namespace>/<name>, "
            "or a built-in skill <name> with --builtin",
            file=sys.stderr,
        )
        return 2
    fields = {
        "name": name,
        "kind": "builtin" if args.builtin else "team",
        "include_files": args.files,
    }
    answer, _ = _ask(args, server, GET_OP, fields, namespace or None)
    if answer is None:
        return 2
    if args.json:
        print(json.dumps(answer, indent=2))
    elif answer.get("found"):
        print(render_show(answer))
    if not answer.get("found"):
        print("loom skill show: no such skill", file=sys.stderr)
        return 1
    return 0


def _check(args: argparse.Namespace, server: str | None) -> int:
    folder = Path(args.dir)
    try:
        files = read_folder(folder)
    except (FolderError, OSError) as e:
        print(f"loom skill check: {_shown(e)}; nothing was sent", file=sys.stderr)
        return 2
    answer, build = _ask(args, server, OP, {"files": list(files)}, args.namespace)
    if answer is None:
        return 2
    local = local_findings(folder.resolve(), files, answer)
    if args.json:
        print(json.dumps({**answer, "findings": [*answer.get("findings", []), *local]}, indent=2))
    else:
        print(render(answer, local, build))
    return 0 if answer.get("ok") else 1


def run(args: argparse.Namespace, server: str | None) -> int:
    """Run `loom skill <action>`; a request that fails raises, as every command's does."""
    return {"list": _list, "show": _show, "check": _check}[args.action](args, server)
