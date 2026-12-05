"""`loom skill list | show | check | save | delete`: read the skills a server holds,
check a folder, save one as a draft, and delete a revision or a whole skill.

`list` prints the catalog `skill.list` answers. `show` prints one skill as `skill.get`
answers it: the server's notice, `SKILL.md`, then the files beside it. Exit 0 when the
skill is printed, 1 when there is no such skill.

`check` reads a folder (`loom.skills.read_folder`), sends its files to `skill.check` and
prints what was left out, every refusal, the findings, the operations the text names
and the content hash. Exit 0 when the package rules pass, 1 on a refusal, 2 when the
folder cannot be read (nothing is sent).

`save` reads a folder and, without `--apply`, only reads the server: the check report,
the revision the save would write and the one it would replace. With `--apply` it sends
the folder to `skill.save` with the `--expected-revision` given, 0 when none is: the
number is never filled from a read, so a save never replaces a revision its writer has
not seen. Exit 0 when the save would be accepted or was stored, 1 on a refusal or a
conflict, 2 when the folder cannot be read.

`delete` names a skill `<namespace>/<name>` and, without `--apply`, only reads it: which
revisions would go and whether the published one is among them. With `--apply` it calls
`skill.delete` for `--revision N`, or for the whole skill when the flag is absent, and
prints whether the deleted text has left the table. Exit 0 when the plan was printed or
the op answered, 1 when there is no such skill or revision to plan for, 2 when
`--revision` is below 1.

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
SAVE_OP = "skill.save"
DELETE_OP = "skill.delete"

_GROUP_HELP = """List and read the skills a Loom server holds, check a skill folder against
its package rules, save one as a draft, and delete a revision or a whole skill.

  loom skill list
  loom skill show loom --builtin
  loom skill check skills/deploy-notes
  loom skill save skills/deploy-notes --namespace team
  loom skill delete team/deploy-notes --revision 2
"""

_LIST_HELP = """List skills: the ones your namespaces hold, then the ones built into the
server.

  loom skill list
  loom skill list --kind builtin --query memory --json
  loom skill list --state all --open-drafts

A namespace's skill is listed to a caller who may write to the namespace. The default
lists published skills; --state all adds the ones with only drafts.

Exit 0, or 2 when the server does not serve skill.list.
"""

_SHOW_HELP = """Print one skill: the server's notice, SKILL.md, then the files beside it.

  loom skill show loom --builtin
  loom skill show loom-memory --builtin --files

A skill built into the server is named alone, with --builtin. A namespace's skill is
named <namespace>/<name>; --revision N reads one revision of it, and --history lists
every act recorded on it.

The notice says how the server serves the skill, not what a client has loaded. The
text of a revision that is not published is printed under a line that says so: read it
to review it, not to follow it.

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


_SAVE_HELP = """Save a skill folder as the next draft revision of a namespace's skill.

  loom skill save skills/deploy-notes --namespace team
  loom skill save skills/deploy-notes --namespace team --apply --expected-revision 2

Without --apply nothing is saved: the command prints the check report, the revision the
save would write, the revision it would replace and the command that saves it.

--apply sends the folder with --expected-revision N, the latest revision you saw, or 0
when the flag is absent (a new skill). The server refuses the save when the skill has
moved past N, and the command prints the revision it holds.

A saved revision is a draft: the namespace's writers read it, and no session is served
it.

Exit 0 when the save would be accepted or was stored, 1 on a refusal or a conflict, 2
when the folder cannot be read or the server does not serve skill.save.
"""

_DELETE_HELP = """Delete one revision of a namespace's skill, or the whole skill. An
administrator of the namespace may.

  loom skill delete team/deploy-notes --revision 2
  loom skill delete team/deploy-notes --revision 2 --apply
  loom skill delete team/deploy-notes --apply

Without --apply nothing is deleted: the command prints which revisions would go,
whether the published one is among them, and the command that deletes them.

--apply deletes revision N, or every revision when --revision is absent. A deleted
revision is not served and not read again, and its number is not given to another
revision. Deleting the published revision archives the skill: no older revision is
served in its place. The audit rows stay.

The deleted text leaves the table after the call answers. Run the command again to
check: it deletes nothing more and says whether the text is gone.

Exit 0 when the plan was printed or the delete was answered, 1 when there is no such
skill or revision to plan for, 2 when the skill is not named <namespace>/<name>,
--revision is below 1 or the server does not serve skill.delete.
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
        help="list and read the server's skills, check a folder, save a draft, delete",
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
    listing.add_argument(
        "--state",
        choices=("published", "unpublished", "archived", "all"),
        help="keep the skills in this state (default: published)",
    )
    listing.add_argument(
        "--open-drafts", action="store_true", help="keep only the skills with an open draft"
    )
    _caller_flags(listing)
    show = _action(actions, "show", "print one skill: its notice, SKILL.md and files", _SHOW_HELP)
    show.add_argument("skill", help="<namespace>/<name>, or <name> with --builtin")
    show.add_argument("--builtin", action="store_true", help="read a skill built into the server")
    show.add_argument("--files", action="store_true", help="print the text of every file")
    show.add_argument(
        "--revision", type=int, metavar="N", help="read revision N of a namespace's skill"
    )
    show.add_argument(
        "--history", action="store_true", help="list every act recorded on a namespace's skill"
    )
    _caller_flags(show)
    check = _action(actions, "check", "check a folder and list the operations it names", _HELP)
    check.add_argument("dir", help="the skill folder: it holds SKILL.md")
    check.add_argument("--namespace", help="namespace to check under (default: the token's first)")
    _caller_flags(check)
    save = _action(actions, "save", "save a folder as a namespace's next draft", _SAVE_HELP)
    save.add_argument("dir", help="the skill folder: it holds SKILL.md")
    save.add_argument("--namespace", required=True, help="the namespace that holds the skill")
    save.add_argument(
        "--expected-revision",
        type=int,
        metavar="N",
        help="the latest revision you saw (default: 0, a new skill)",
    )
    save.add_argument("--note", help="what this revision changes and why")
    save.add_argument("--source-repo", metavar="R", help="the repository the folder is from")
    save.add_argument("--source-path", metavar="P", help="the folder's path in that repository")
    save.add_argument("--source-commit", metavar="C", help="the commit the files are from")
    save.add_argument("--apply", action="store_true", help="save the draft (default: only read)")
    _caller_flags(save)
    delete = _action(actions, "delete", "delete a revision or a whole skill", _DELETE_HELP)
    delete.add_argument("skill", help="<namespace>/<name>")
    delete.add_argument(
        "--revision", type=int, metavar="N", help="delete revision N (default: the whole skill)"
    )
    delete.add_argument("--apply", action="store_true", help="delete (default: only read)")
    _caller_flags(delete)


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
        line = f"{skill.get('kind')!s:<8} {name:<28} {skill.get('description')}"
        # A server that holds no drafts answers no state.
        if skill.get("kind") == "team" and skill.get("state"):
            draft = skill.get("open_draft") or {}
            open_draft = f", draft revision {draft.get('revision')}" if draft else ""
            line += f"  [{skill.get('state')}{open_draft}]"
        lines.append(line)
    total = answer.get("total", 0)
    lines.append(f"{total} skills" if len(skills) == total else f"{len(skills)} of {total} skills")
    return "\n".join(_shown(line) for line in lines)


def _text(text: object) -> str:
    """A file's text for the terminal: its line feeds and tabs kept, its last line feed
    left to the line that follows."""
    return _shown(str(text or "").removesuffix("\n"), keep="\n\t")


_UNSERVED = "Not published: the text below was not reviewed. Read it to review it."


def _history_line(entry: dict[str, Any]) -> str:
    note = f"  {entry.get('note')}" if entry.get("note") else ""
    who = entry.get("actor") or "-"
    act, revision = entry.get("act"), entry.get("revision")
    return f"  {entry.get('at')}  {act!s:<8} revision {revision}  {who}{note}"


def render_show(answer: dict[str, Any]) -> str:
    """One skill as text: the notice, `SKILL.md`, then each file's path, size and digest,
    and its text where the answer carries it. The text of a revision that is not
    published follows a line that says so; a skill with nothing published and no
    revision named prints its state and its open draft."""
    parts = [_shown(answer.get("notice"))] if answer.get("notice") else []
    draft = answer.get("open_draft") or {}
    if not answer.get("revision") and answer.get("kind") == "team":
        parts.append(_shown(f"{answer.get('state')}: no revision is published."))
        if draft:
            parts.append(
                _shown(f"Revision {draft.get('revision')} is an open draft: --revision shows it.")
            )
    if answer.get("content"):
        parts += ["", _text(answer.get("content"))]
    elif answer.get("unserved_content"):
        parts += ["", _UNSERVED, "", _text(answer.get("unserved_content"))]
    files = answer.get("files") or answer.get("unserved_files") or []
    if files:
        parts += ["", "files:"]
        parts += [
            _shown(f"  {f.get('path')}  {f.get('bytes')} bytes  sha256 {f.get('sha256')}")
            for f in files
        ]
    for f in files:
        if f.get("text"):
            parts += ["", _shown(f"==> {f.get('path')} <=="), _text(f["text"])]
    history = answer.get("history") or []
    if history:
        parts += ["", "history:", *(_shown(_history_line(entry)) for entry in history)]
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
    fields = {
        "kind": args.kind,
        "query": args.query,
        "state": args.state,
        "open_draft_only": True if args.open_drafts else None,
    }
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
    if args.revision is not None:
        fields["revision"] = args.revision
    if args.history:
        fields["history"] = True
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


def _replaced(args: argparse.Namespace, server: str | None, name: str) -> dict[str, Any] | None:
    """The skill's latest revision as the server answers it to this caller: its number,
    state, author and when it was saved. An empty mapping when the namespace holds no
    such skill; None when the server does not serve a read."""
    # One page holds every skill of a namespace: the query keeps each skill whose name
    # or description holds `name`, and 200 is the op's largest page and the most skills
    # a namespace holds.
    listing = {
        "namespace_scope": "this",
        "kind": "team",
        "state": "all",
        "query": name,
        "limit": 200,
    }
    listed, _ = _ask(args, server, LIST_OP, listing, args.namespace)
    if listed is None:
        return None
    rows = [s for s in listed.get("skills") or [] if s.get("name") == name]
    latest = int(rows[0].get("latest_revision") or 0) if rows else 0
    if not latest:
        return {}
    fields = {"name": name, "revision": latest, "history": True}
    got, _ = _ask(args, server, GET_OP, fields, args.namespace)
    if got is None:
        return None
    acts = got.get("history") or []
    saved = [h for h in acts if h.get("act") == "save" and h.get("revision") == latest]
    return {
        "revision": latest,
        "state": got.get("revision_state"),
        "author": got.get("author") or "-",
        "saved_at": saved[-1].get("at") if saved else "",
        # A number a deleted revision held is never given again: the next one is above
        # every act the history shows.
        "next": max([latest, *(int(h.get("revision") or 0) for h in acts)]) + 1,
    }


def render_plan(folder: str, namespace: str, replaced: dict[str, Any]) -> str:
    """What a save would do, and the command that does it."""
    command = f"loom skill save {folder} --namespace {namespace} --apply"
    if not replaced:
        lines = ["next revision: 1 (a new skill)", "replaces: nothing"]
    else:
        lines = [
            f"next revision: {replaced['next']}",
            f"replaces: revision {replaced['revision']} ({replaced['state']}), saved by "
            f"{replaced['author']} at {replaced['saved_at']}",
        ]
        command += f" --expected-revision {replaced['revision']}"
    lines += ["nothing was saved. To save this folder as a draft:", f"  {command}"]
    return "\n".join(_shown(line) for line in lines)


def render_saved(answer: dict[str, Any], expected: int) -> str:
    """The answer of `skill.save` as text."""
    name = f"{answer.get('namespace')}/{answer.get('name')}"
    if answer.get("written"):
        line = (
            f"saved {name} revision {answer.get('revision')} as a draft "
            f"(content_sha256 {answer.get('content_sha256')})"
        )
    elif answer.get("conflict"):
        current = answer.get("current") or {}
        line = (
            f"conflict: {name} is at revision {current.get('revision')} (content_sha256 "
            f"{current.get('content_sha256') or '-'}), and this save was made from revision "
            f"{expected}. Nothing was saved."
        )
    elif answer.get("refusals"):
        lines = [_note_line("refused", r) for r in answer["refusals"]]
        lines.append(f"refused: {len(answer['refusals'])} rules broken. Nothing was saved.")
        return "\n".join(_shown(line) for line in lines)
    else:
        line = (
            f"unchanged: revision {answer.get('revision')} of {name} already holds these "
            "files. Nothing was saved."
        )
    return _shown(line)


def _save(args: argparse.Namespace, server: str | None) -> int:
    folder = Path(args.dir)
    try:
        files = read_folder(folder)
    except (FolderError, OSError) as e:
        print(f"loom skill save: {_shown(e)}; nothing was sent", file=sys.stderr)
        return 2
    if not args.apply:
        return _plan(args, server, folder, files)
    # The number the caller gave, never one read here: a save replaces only a revision
    # its writer has seen.
    expected = args.expected_revision or 0
    fields: dict[str, Any] = {"files": list(files), "expected_revision": expected}
    if args.note:
        fields["note"] = args.note
    source = {"repo": args.source_repo, "path": args.source_path, "commit": args.source_commit}
    if any(source.values()):
        fields["source"] = {key: value for key, value in source.items() if value}
    answer, _ = _ask(args, server, SAVE_OP, fields, args.namespace)
    if answer is None:
        return 2
    print(json.dumps(answer, indent=2) if args.json else render_saved(answer, expected))
    refused = bool(answer.get("conflict") or answer.get("refusals"))
    return 1 if refused else 0


def _plan(args: argparse.Namespace, server: str | None, folder: Path, files: FolderFiles) -> int:
    """`save` without `--apply`: reads only."""
    answer, build = _ask(args, server, OP, {"files": list(files)}, args.namespace)
    if answer is None:
        return 2
    local = local_findings(folder.resolve(), files, answer)
    replaced: dict[str, Any] | None = {}
    if answer.get("ok"):
        replaced = _replaced(args, server, str(answer.get("name") or ""))
        if replaced is None:
            return 2
    if args.json:
        report = {**answer, "findings": [*answer.get("findings", []), *local]}
        print(json.dumps({"check": report, "replaces": replaced or None}, indent=2))
    else:
        print(render(answer, local, build))
        if answer.get("ok"):
            print(render_plan(args.dir, args.namespace, replaced or {}))
    return 0 if answer.get("ok") else 1


def delete_plan(revision: int, answer: dict[str, Any]) -> dict[str, Any] | None:
    """What a delete of `revision` (0: the whole skill) would remove, from a read of the
    skill with its history: the revisions that go and the published one, 0 when none
    is. None when there is no such skill or revision."""
    # The history holds a `save` act for each revision that was not deleted.
    saves = [h for h in answer.get("history") or [] if h.get("act") == "save"]
    held = sorted({int(h.get("revision") or 0) for h in saves})
    if not answer.get("found") or not held or (revision and revision not in held):
        return None
    return {
        "revisions": [revision] if revision else held,
        # Read without a revision, the answer names the published one.
        "published_revision": int(answer.get("revision") or 0),
    }


def render_delete_plan(skill: str, revision: int, plan: dict[str, Any]) -> str:
    """The plan as text, and the command that deletes."""
    command = f"loom skill delete {skill} --apply"
    if revision:
        lines = [f"would delete: revision {revision} of {skill}"]
        command += f" --revision {revision}"
    else:
        numbers = ", ".join(str(n) for n in plan["revisions"])
        lines = [f"would delete: every revision of {skill} ({numbers}), and the skill"]
    published = plan["published_revision"]
    if not published:
        lines.append("no revision is published")
    elif published in plan["revisions"]:
        lines.append(
            f"revision {published} is the published one: the skill stops being served, and "
            "no older revision is served in its place"
        )
    else:
        lines.append("the published revision is not among them")
    lines += ["the audit rows stay", "nothing was deleted. To delete:", f"  {command}"]
    return "\n".join(_shown(line) for line in lines)


def render_deleted(skill: str, revision: int, answer: dict[str, Any]) -> str:
    """The answer of `skill.delete` as text: what the call deleted, then whether the
    deleted text has left the table."""
    what = f"revision {revision} of {skill}" if revision else skill
    count = int(answer.get("deleted_revisions") or 0)
    if not count:
        lines = [f"nothing was deleted: there is no {what}, or it was deleted before"]
    elif revision:
        lines = [f"deleted {what}"]
    else:
        lines = [f"deleted {what}: {count} revision{'' if count == 1 else 's'}"]
    if answer.get("archived"):
        lines.append("the skill is archived: no revision is served")
    scope = "this revision" if revision else "this skill"
    lines.append(
        f"no text of {scope} is left in the table"
        if answer.get("text_removed")
        else "removal started; run the command again to confirm"
    )
    return "\n".join(_shown(line) for line in lines)


def _delete(args: argparse.Namespace, server: str | None) -> int:
    namespace, _, name = args.skill.rpartition("/")
    if not namespace or not name:
        print("loom skill delete: name the skill <namespace>/<name>", file=sys.stderr)
        return 2
    # The op reads 0 as the whole skill, so a number below 1 is never sent: a script
    # that passes a number it read would delete every revision.
    if args.revision is not None and args.revision < 1:
        print(
            "loom skill delete: --revision takes a number from 1; leave it out to delete "
            "the whole skill",
            file=sys.stderr,
        )
        return 2
    revision = args.revision or 0
    if not args.apply:
        answer, _ = _ask(args, server, GET_OP, {"name": name, "history": True}, namespace)
        if answer is None:
            return 2
        plan = delete_plan(revision, answer)
        if plan is None:
            missing = f"revision {revision} of {args.skill}" if revision else args.skill
            print(f"loom skill delete: there is no {_shown(missing)}", file=sys.stderr)
            return 1
        print(
            json.dumps(plan, indent=2)
            if args.json
            else render_delete_plan(args.skill, revision, plan)
        )
        return 0
    answer, _ = _ask(args, server, DELETE_OP, {"name": name, "revision": revision}, namespace)
    if answer is None:
        return 2
    shown = (
        json.dumps(answer, indent=2) if args.json else render_deleted(args.skill, revision, answer)
    )
    print(shown)
    return 0


def run(args: argparse.Namespace, server: str | None) -> int:
    """Run `loom skill <action>`; a request that fails raises, as every command's does."""
    actions = {"list": _list, "show": _show, "check": _check, "save": _save, "delete": _delete}
    return actions[args.action](args, server)
