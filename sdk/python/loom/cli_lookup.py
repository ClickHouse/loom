"""`loom lookup`: find files, definitions, callers and declarations in the code index.

  loom lookup def parse_args
  loom lookup callers Parser.parse_args
  loom lookup outline src/cli/parser.py --namespace code-api
  loom lookup paths "where are command options parsed?"
  loom lookup preview "where are command options parsed?"
  loom lookup batch --extension .py "Where is parse_args defined?" "Where is load_config defined?"

`batch QUESTION ...` asks for a single catalog and suggests files for each
question from committed sources at HEAD. Local edits are outside this snapshot.
Only `--search-misses` can send questions to the server. See `loom lookup batch --help`.

`paths QUESTION` asks `code.search` for the first five distinct files among its
first eight hits. It prints one repository-relative path per line in rank order.
Run it in a checkout with an indexed origin or name a repository with `--namespace`.
It refuses the default namespace (`-`). No hits or an abstention means no paths
and exit 4. Check standard error for incomplete results, uncertain matches or
a failing or stale index. Use `--json` for the search answer and its trace.

`preview QUESTION` asks once for up to three files under the same rules. Each
path stands alone on a line. The next line gives the full hit range, such as
`lines 175-340`. Below it are up to three numbered opening lines verified
against the indexed file. Long lines can be missing.
Use the file's `code.read expected_commit` hint to read more at that revision.
One hint at the end applies to all files. A location alone says `[location only]`.
Tabs and other nonprinting characters in source are escaped. Use `--json` for
the original text.

`def NAME` asks `code.symbol` for the definitions of NAME, at most 10 and without their
source, and prints each as `path:line  name(parameters)`. `callers NAME` asks
`code.callers` for the calls one hop away and prints each call site as
`path:line  caller`, followed by `-> definition` where the call binds to another
definition than the one named (the base declaration an override stands for, a member of
a class) and where the walk started from more than one definition. NAME is a bare or
qualified name, or the `path:line` of a line inside the definition. `outline PATH` asks
`code.outline` for the declarations of a file that the operation lists by default
(functions, methods, classes and structs among them), and prints each as
`path:line  kind  name(parameters)`.

In a checkout the repository is the one its origin names, and PATH is read from the
current directory, as is the path of a `path:line` that is a file there. `--namespace`
names the repository by its code namespace instead, and a path is then the file's path in
it. Only `def`, `callers` and `outline` can use the server's default repository.
They use it outside a checkout or in one without an origin. If the server cannot
find the checkout's repository in its index, these three commands use the default
too and say so on standard error. Without a default the server refuses those calls.

Every line is of the commit the server indexed, the line of a `path:line` too. In a
checkout that holds that commit, standard error names the printed files, and the file of
a `path:line`, that have another version there and, for `callers`, the other changed
source files, since a call in them may be missing. Git compares them on this machine,
after the answer is printed, and nothing of a file is sent.

For other lookups, `--json` prints the server's answer in place of the lines.
Checkout notes go to standard error with either format. Without `--json`, standard
error also lists what the server did not apply or could not read.

Exit 0 for an answer. Exit 3 for an ambiguous name. `def` prints each definition and
exits 3 when they hold more than one qualified name; overloads of one name exit 0.
`callers` exits 3 when definitions of more than one qualified name hold the name: it
prints the call sites of all of them, each followed by the definition it calls, or, for
a name too many hold to walk, only the qualified names to choose from on standard error.
For both, a class and its own constructor (`DB::Widget::Widget`) count as one name, and
so do the methods of the one class a registered name is bound to. A constructor joined
to its class with a dot (`mod::Widget.Widget`) is a second name: a table under a
database of its own name is spelled the same way. A `path:line` is never ambiguous: for
a line inside a nested function the walk starts from that function and the one around
it, and each line names the one it calls. Exit 4 when the
index holds nothing to print, whatever the name: no definition of it, no recorded
caller, or none of those declarations in the file. A function with no recorded caller that
a table, an event or a list registers exits 4 too: it can be called indirectly, and
standard error lists where it is registered. For a name no definition holds,
`callers` prints the server's refusal on standard error, with `--json` too, and `def`
names the namespaces the repository depends on that define it. Recorded callers are a
floor: a call bound at run time is in no index, and `callers` says on standard error
when call sites that name the definition were left unbound, when files changed since
their calls were read, and when calls of a constructor through a factory may be missing.
Exit 1 when the server refuses the request, an unknown branch included, and 2 for a
usage error, a PATH outside the checkout included, and for no stored session and no
`--org`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loom import _checkout, cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_default_namespace import code_agent
from loom.cli_docs import checkout_repository, in_repository_org
from loom.cli_repo_groups import _mappings
from loom.errors import NotFound
from loom.file_selection import (
    definition_request,
    preview_opening,
    preview_request,
    repository_path,
)

if TYPE_CHECKING:
    from loom.agent import Agent

AMBIGUOUS, NOTHING = 3, 4
# A `path:line` target, as the server reads one (`resolve._parse_location`; a test holds
# `_file_at_line` to it): the path ends in a file extension.
_AT_LINE = re.compile(r"[\w./+@()\[\]-]+\.[A-Za-z0-9]+:\d+")
_NAME_HELP = "a bare or qualified name, or the path:line of a line inside the definition"
_PATH_HELP = (
    "the file: from the current directory in a checkout whose repository is indexed, from the "
    "repository's root elsewhere and with --namespace"
)
_DEFAULT_ANSWERED = (
    "answered from the server's default repository: this checkout's is not indexed here, or "
    "could not be read. Name one with --namespace"
)
# The files whose calls the index reads: a changed one may hold a call that a list of
# callers lacks. tests/unit/test_plugin_source_extensions.py holds them to the server's
# parsers.
SOURCE_EXTENSIONS = tuple(
    ".c .h .cc .cpp .cxx .hpp .hxx .inl .ipp .py .pyi .pyw .ipynb .js .jsx .mjs .cjs .ts .tsx "
    ".mts .cts .vue .svelte .astro .component.html .go .rs .java .kt .kts .cs .php .rb .rake "
    ".gemspec .swift .scala .sc .lua .jsonnet .libsonnet .tpl .tmpl .gotmpl .sh .sh.in .bash "
    ".bats .command .dash .ksh .mksh .tmux .tool .zsh .proto".split()
)
_PATHS_SHOWN = 6
# Why the callers printed are a floor, by the answer's cause.
_FLOOR = {
    "scip_stale_files": "files changed since their calls were read: a caller in them may be "
    "missing or stale (see --json)",
    "ctor_edges_absent": "calls of a constructor through a factory may be missing: search the "
    "class name too",
}
# Why an outline lists nothing, by the operation's verdict.
_NO_OUTLINE = {
    "no_indexed_paths": "the index lists none of those declarations for that path",
    "not_covered": "the index does not hold that file",
    "no_match": "the index could not read that file's declarations",
}
# `callers` prints the calls of the definition named: no other edge kind, and no walk
# widened to the overrides of a base declaration.
_CALLS_ONLY = {"edge_kinds": ["calls"], "include_ambiguous": False, "include_lessons": False}


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "lookup",
        help="find files, definitions, callers or declarations in the code index",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    kinds = p.add_subparsers(dest="lookup", required=True)
    for name, target, what, text in (
        ("def", "NAME", _NAME_HELP, "print where NAME is defined"),
        ("callers", "NAME", _NAME_HELP, "print the call sites of NAME"),
        ("outline", "PATH", _PATH_HELP, "print the file's declarations"),
        ("paths", "QUESTION", "a question about the code", "print up to five ranked file paths"),
        (
            "preview",
            "QUESTION",
            "a question about the code",
            "show verified lines or locations in up to three files",
        ),
    ):
        k = kinds.add_parser(name, help=text, description=text)
        k.add_argument("target", metavar=target, help=what)
        k.add_argument(
            "--namespace",
            default="",
            metavar="NS",
            help="the repository's code namespace (default: this checkout's repository)",
        )
        k.add_argument("--json", action="store_true", help="print the server's answer")
        _session_options(k)

    batch = kinds.add_parser(
        "batch",
        help="suggest files for several questions from one catalog at HEAD",
        description=(
            "Read one source catalog for a trusted Git checkout. Use regular Git blobs at HEAD, "
            "ignoring local edits. Each numbered result suggests files to inspect. An open "
            "result means no suggestion. Exit 4 if any question stays open or the catalog "
            "cannot be verified. No model chooses files."
        ),
    )
    batch.add_argument(
        "target",
        nargs="+",
        metavar="QUESTION",
        help="up to 32 questions of up to 256 printable characters each",
    )
    batch.add_argument(
        "--namespace",
        default="",
        metavar="NS",
        help="code namespace indexed at HEAD (default: this checkout's repository)",
    )
    batch.add_argument(
        "--extension",
        default="",
        metavar="EXT",
        help="limit the catalog and reported files to one extension, such as .py",
    )
    batch.add_argument(
        "--search-misses",
        action="store_true",
        help=(
            "send unresolved prose questions to search. If other file types block "
            "inspection, retry once with --extension. Search may embed each request"
        ),
    )
    batch.add_argument(
        "--json",
        action="store_true",
        help="print the commit, scope and ordered suggestions as JSON",
    )
    _session_options(batch)


def _named(kind: object, name: object, signature: object) -> str:
    """`name(parameters)`. A signature that is not parameter text follows the name after
    a space. In an outline, where `kind` is the declaration's, one that only restates the
    kind and the name (a SQL object's `table db.events`) is left out."""
    name, text = str(name or "-"), " ".join(str(signature or "").split())
    restated, _, tail = text.partition(" ")
    # The signature spells the object as written: quoted, or under a `{macro}` database.
    last = name.rpartition("::")[2].rpartition(".")[2]
    if kind and restated == kind and tail and tail.rpartition(".")[2].strip('"`') == last:
        return name
    return f"{name}{'' if text[:1] in ('', '(', '[', '<') else ' '}{text}"


def _distinct(names: list[str]) -> list[str]:
    """`names`, each once, without a constructor whose class is among them
    (`DB::Widget::Widget` beside `DB::Widget`): the two are one thing to look up."""
    held = dict.fromkeys(names)
    return [n for n in held if n.rpartition("::")[0] not in held or not _constructor(n)]


def _constructor(name: str) -> bool:
    # ponytail: the `::` spelling only. `mod::Widget.Widget` is a constructor in a language
    # that joins a member with a dot and a table under its database in SQL, and the names
    # of a callers answer come without their paths. A path per name would lift this.
    parts = name.split("::")
    return len(parts) >= 2 and parts[-1] == parts[-2]


def _definitions(answer: Mapping[str, Any], target: str) -> tuple[list[str], list[str], int]:
    found = _mappings(answer.get("definitions"))
    lines = [
        f"{d.get('path')}:{d.get('start_line') or 1}  "
        f"{_named('', d.get('symbol'), d.get('signature'))}"
        for d in found
    ]
    if lines:
        # As for `callers`, a name bound through a registration is one class's methods.
        one = answer.get("resolved_by") == "registration"
        several = len(_distinct([str(d.get("symbol")) for d in found])) > 1 and not one
        return lines, [], AMBIGUOUS if answer.get("ambiguous") and several else 0
    where = "at that line" if _file_at_line(target) else "of that name"
    notes = [f"no definition {where} in the index"]
    summary = answer.get("summary")
    present = summary.get("present") if isinstance(summary, Mapping) else None
    if isinstance(present, list) and present:
        notes.append(f"defined in: {', '.join(str(ns) for ns in present)}")
    return [], notes, NOTHING


def _file_at_line(target: str) -> str:
    """The file of a `target` the server reads as a `path:line`, spelled as the index has
    it: the server trims the target, turns each backslash into a slash and drops a leading
    `./` or `/`. '' for a name."""
    path = target.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    return path.rpartition(":")[0] if _AT_LINE.fullmatch(path) else ""


def _callers(answer: Mapping[str, Any], target: str) -> tuple[list[str], list[str], int]:
    if answer.get("ambiguous"):
        names = [str(c) for c in answer.get("candidates") or []]
        head = "ambiguous: name one of (at most 20 are listed)"
        return [], [head, *(f"  {n}" for n in names)], AMBIGUOUS
    seeds = list(dict.fromkeys(str(s) for s in answer.get("seed_symbols") or []))
    # A name bound through a registration seeds the methods of the one class behind it,
    # and a `path:line` seeds the innermost definition and the one around it.
    one = answer.get("resolved_by") == "registration" or _file_at_line(target)
    several = len(_distinct(seeds)) > 1 and not one
    lines = [
        f"{e.get('path')}:{e.get('line')}  {e.get('from_symbol') or '-'}"
        + (f"  -> {e.get('to_symbol') or '-'}" if seeds != [e.get("to_symbol")] else "")
        for e in _mappings(answer.get("edges"))
    ]
    # The walk's own note names wire fields. What it says of an override or a member, the
    # `-> definition` of a line says; the rest is worded here from the answer's fields.
    notes = ["the list was cut short: more callers are recorded"] if answer.get("truncated") else []
    declined = int(answer.get("unresolved_calls") or 0) + int(answer.get("ambiguous_calls") or 0)
    if declined:
        notes.append(
            f"call sites that name it and were left unbound: {declined}. Search the name too"
        )
    causes = answer.get("causes")
    notes += [text for cause, text in _FLOOR.items() if cause in (causes or [])]
    if several:
        notes += ["ambiguous: the callers of", *(f"  {s}" for s in _distinct(seeds))]
    registered = [f"  {r.get('text')}" for r in _mappings(answer.get("registrations"))]
    if more := answer.get("registrations_more"):
        registered.append(f"  and {more} more")
    if lines and registered:
        notes.append("also registered, so it can be called indirectly:")
    elif registered:
        notes.append(
            "no direct call recorded; the function is registered, so it can be called indirectly:"
        )
    elif not lines:
        notes.append("no caller recorded in the index")
    code = AMBIGUOUS if several else 0
    return lines, [*notes, *registered], code if lines else NOTHING


def _outline(answer: Mapping[str, Any], _target: str) -> tuple[list[str], list[str], int]:
    lines = [
        f"{answer.get('path')}:{e.get('start_line') or 1}  {e.get('kind') or '-'}  "
        f"{_named(e.get('kind'), e.get('qualified_name'), e.get('signature'))}"
        for e in _mappings(answer.get("entries"))
    ]
    if lines:
        return lines, [], 0
    verdict = str(answer.get("verdict") or "")
    return (
        [],
        [_NO_OUTLINE.get(verdict) or f"the outline is empty: {verdict}".removesuffix(": ")],
        NOTHING,
    )


def _paths(answer: Mapping[str, Any], _target: str) -> tuple[list[str], list[str], int]:
    risk = answer.get("retrieval_risk")
    paths = [row["path"] for row in _mappings(answer.get("results"))]
    notes = []
    if (
        answer.get("partial")
        or answer.get("epistemic") == "partial"
        or answer.get("legs_timed_out")
    ):
        notes.append(f"partial search: {answer.get('partial_reason') or 'incomplete results'}")
    if (answer.get("coverage") or {}).get("complete") is False:
        notes.append("incomplete search coverage")
    state = answer.get("as_of") or {}
    if state.get("failing_tiers"):
        notes.append("an index tier is failing (see --json)")
    if state.get("stale") or state.get("status") != "fresh" or not state.get("commit"):
        status = "stale" if state.get("stale") else state.get("status") or "unknown"
        notes.append(
            f"index freshness: {status}" if state.get("commit") else "index freshness unknown"
        )
    # More hits are expected for a shortlist. Keep other notices, including
    # incomplete vector coverage when it follows the paging hint.
    note = str(answer.get("note") or "").removeprefix("More hits with bodies=auto.").lstrip("; ")
    if note:
        notes.append(note)
    if answer.get("abstain") or risk == "abstain":
        notes.append(str(answer.get("abstain_reason") or "the search abstained"))
        return [], notes, NOTHING
    if not paths:
        return [], [*notes, "no matching file in the index"], NOTHING
    if risk != "low":
        notes.append(f"retrieval risk: {risk or 'unknown'}")
    if answer.get("pick_confidence") == "low":
        notes.append("low confidence in the first match")
    return paths, notes, 0


def _preview(answer: Mapping[str, Any], target: str) -> tuple[list[str], list[str], int]:
    paths, notes, code = _paths(answer, target)
    rows = _mappings(answer.get("results"))
    output: list[str] = []
    shared = bool(rows) and all(row.get("next") == rows[0].get("next") for row in rows)
    for row in rows:
        lines = preview_opening(row)
        if lines is None:
            return [], ["loom lookup preview: invalid preview in search answer"], 1
        output.append(row["path"])
        output.append(f"lines {row['start_line']}-{row['end_line']}")
        output.extend(lines)
        if not lines:
            output.append("[location only] code.read")
        elif not shared:
            output.append(row["next"])
    if shared and rows[0]["next"] != "code.read":
        output.append(rows[0]["next"])
    return output if paths else [], notes, code


_Render = Callable[[Mapping[str, Any], str], tuple[list[str], list[str], int]]
# For each lookup: its op, the request it sends for a target, and how its answer prints.
_LOOKUPS: dict[str, tuple[str, Callable[[str], dict[str, Any]], _Render]] = {
    "def": ("code.symbol", definition_request, _definitions),
    "callers": ("code.callers", lambda t: {"name": t, **_CALLS_ONLY}, _callers),
    "outline": ("code.outline", lambda t: {"path": t, "include_lessons": False}, _outline),
    "paths": (
        "code.search",
        lambda t: {
            "query": t,
            "bodies": "paths",
            "top_k": 8,
            "annotate": False,
            "include_lessons": False,
        },
        _paths,
    ),
    "preview": ("code.search", preview_request, _preview),
}


@dataclass(frozen=True, slots=True)
class _Source:
    """The repository a lookup reads."""

    namespace: str = ""  # '' for the server's default
    # The checkout the repository is of, and the commit of it the server indexed; None for
    # a repository no checkout named.
    checkout: _checkout.Checkout | None = None
    commit: str = ""
    # The server's default stands in for the checkout's repository.
    stands_in: bool = False


async def _source(agent: Agent, namespace: str) -> _Source:
    """The repository `namespace` names, else the current checkout's, else the server's
    default. The agent acts in the org of the checkout's."""
    checkout = None if namespace else _checkout.find()
    if checkout is None or not checkout.origin:
        return _Source(namespace)
    row = await checkout_repository(agent, checkout.origin)
    if row is None:
        return _Source(stands_in=True)
    in_repository_org(agent, row)
    return _Source(row["namespace"], checkout, str(row.get("git_head") or ""))


def _in_scope(source: _Source, answer: Mapping[str, Any], *, preview: bool) -> bool:
    """A path printed on its own must name one file in the requested repository."""
    rows = answer.get("results")
    if answer.get("fanout") or not isinstance(rows, list) or len(rows) > (3 if preview else 5):
        return False
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping) or row.get("namespace") not in (None, "", source.namespace):
            return False
        path = row.get("path")
        if (
            not isinstance(path, str)
            or (preview and (path in seen or len(path) > 1024))
            or not repository_path(path)
        ):
            return False
        seen.add(path)
        if source.checkout:
            try:
                _checkout.relative_path(source.checkout, path, cwd=source.checkout.root)
            except (OSError, ValueError):
                return False
    return True


def _from_root(checkout: _checkout.Checkout, lookup: str, target: str) -> str:
    """`target` with its path, typed from the current directory, as one from the checkout's
    root. ValueError for the PATH of an outline outside the checkout. A `path:line` that
    names no file of the checkout is as typed: a path from the root already."""
    if lookup == "outline":
        return _checkout.relative_path(checkout, target)
    path, _, line = target.rpartition(":")
    if _file_at_line(target) and os.path.isfile(path):
        with contextlib.suppress(ValueError):
            return f"{_checkout.relative_path(checkout, path)}:{line}"
    return target


def _cited_paths(lookup: str, target: str, answer: Mapping[str, Any]) -> list[str]:
    """The file of a `path:line` target and those whose lines the answer prints, each once."""
    if lookup == "outline":
        return [str(answer.get("path"))] if answer.get("entries") else []
    if lookup == "paths":
        return [r["path"] for r in _mappings(answer.get("results"))]
    blocks = ("definitions",) if lookup == "def" else ("edges", "registrations")
    rows = [row for block in blocks for row in _mappings(answer.get(block))]
    asked = [path] if (path := _file_at_line(target)) else []
    return list(dict.fromkeys([*asked, *(str(row.get("path")) for row in rows)]))


def _listed(paths: Sequence[str]) -> str:
    shown, more = ", ".join(paths[:_PATHS_SHOWN]), len(paths) - _PATHS_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


def _of_checkout(source: _Source, lookup: str, target: str, answer: Mapping[str, Any]) -> list[str]:
    """What the checkout the command runs in says of the answer: that another repository
    gave it, else the files whose lines moved since the indexed commit and those whose
    calls a list of callers may lack."""
    if source.stands_in:
        return [_DEFAULT_ANSWERED]
    commit = source.commit
    if lookup in ("paths", "preview"):
        # The index may have advanced since the repository listing.
        commit = str((answer.get("as_of") or {}).get("commit") or "")
    if source.checkout is None or (lookup != "preview" and not _checkout.COMMIT.fullmatch(commit)):
        return []
    notes = []
    revisions: dict[str, list[str]] = {}
    if lookup == "preview":
        # A verified file can predate the search head. Compare the revision quoted.
        for row in _mappings(answer.get("results")):
            revision = row["next"].partition("=")[2] or commit
            revisions.setdefault(revision, []).append(row["path"])
    else:
        revisions[commit] = _cited_paths(lookup, target, answer)
    for revision, paths in revisions.items():
        if not _checkout.COMMIT.fullmatch(revision):
            continue
        moved = _checkout.differing(source.checkout, paths, revision)
        if moved:
            notes.append(
                f"the lines for {_listed(moved)} are from the indexed commit {revision[:10]}; "
                "this checkout has another version"
            )
    if lookup != "callers" or answer.get("ambiguous"):  # a name to choose: no calls were read
        return notes
    changed = _checkout.changed_files(source.checkout.root, source.commit) or []
    # not `cited`: the comparison names no untracked file, and none at all when it times out
    unread = [p for p in changed if p.lower().endswith(SOURCE_EXTENSIONS) and p not in moved]
    if unread:
        files = "1 file" if len(unread) == 1 else f"{len(unread)} files"
        notes.append(
            f"calls in {files} changed since the indexed commit may be missing or listed at "
            f"an old line: {_listed(unread)}"
        )
    return notes


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    async with code_agent(args, base_url) as agent:
        if not args.org and not agent.transport.has_credential:
            hint = cli_output.sign_in(args)
            print(f"loom lookup: not signed in; {hint}, or pass --org", file=sys.stderr)
            return 2
        source = await _source(agent, args.namespace)
        if args.lookup == "batch":
            from loom.cli_lookup_batch import run as run_batch

            checkout = _checkout.find() if args.namespace else source.checkout
            return await run_batch(agent, source.namespace, checkout, args)
        op, request, render = _LOOKUPS[args.lookup]
        search = op == "code.search"
        target = args.target
        if search and source.namespace.strip() in ("", "-"):
            print(
                f"loom lookup {args.lookup}: name an indexed repository with --namespace",
                file=sys.stderr,
            )
            return 2
        if source.checkout is not None and not search:
            try:
                target = _from_root(source.checkout, args.lookup, target)
            except ValueError:
                print(
                    f"loom lookup: {_line(target)} is outside this checkout; name its "
                    "repository with --namespace",
                    file=sys.stderr,
                )
                return 2
        try:
            answer = await agent.call(op, {"namespace": source.namespace, **request(target)})
        except NotFound as e:
            # code.callers refuses a name no definition holds, where code.symbol answers
            # an empty list: both are nothing to print. Any other 404 (an unknown branch,
            # an address that serves no op) is a refusal.
            if args.lookup != "callers" or e.detail.get("code") != "RESOURCE_NOT_FOUND":
                raise
            cli_output.print_note_lines(map(_line, _of_checkout(source, args.lookup, target, {})))
            cli_output.report("lookup", e, args)
            return NOTHING
    if search and not _in_scope(source, answer, preview=args.lookup == "preview"):
        print(
            f"loom lookup {args.lookup}: expected paths in the selected repository", file=sys.stderr
        )
        return 1
    lines, notes, code = render(answer, target)
    if code == 1:
        cli_output.print_note_lines(notes)
        return code
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        for text in lines:
            print(_line(text))
    # Git can take a minute to compare a large checkout: a pipe has the answer before it.
    sys.stdout.flush()
    cli_output.print_note_lines(map(_line, _of_checkout(source, args.lookup, target, answer)))
    if not args.json:
        cli_output.print_note_lines(map(_line, notes))
        cli_output.print_notes(answer)
    return code


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom lookup`; a request the server refuses raises, as every command's does,
    and exits 1, but for the `code.callers` refusal of a name no definition holds."""
    return asyncio.run(_run(args, base_url))
