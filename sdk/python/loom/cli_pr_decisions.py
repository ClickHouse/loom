"""`loom pr decisions`: preview and apply the Loom decisions block of a pull request's
description, the current decisions of the runs behind the PR as the server renders them.

  loom pr decisions         # the open PR of this checkout's branch
  loom pr decisions 42      # PR 42
  loom pr decisions 42 --repo github.com/acme/shop --apply --expect 9c1e04b7aa21

The repository is `--repo` (host/owner/name), else gh's default repository of the
checkout, else its origin. On github.com gh reads the PR (sign in with `gh auth login`):
the one named, else the open PR whose head is the checkout's branch. The runs are the
ones linked to the PR and the one `--run` names, in `--namespace` (default: the token's);
with neither, your runs on the PR's head branch.

Without `--apply` it prints the decisions with their dashboard links, the block as
reviewers read it, what applying adds and removes, and the command that applies this
block; `--raw` also prints the block's Markdown. The command writes the description with
`gh pr edit`, only while the block is still the one shown (`--expect`). A block edited by
hand is not replaced without `--overwrite`. Text outside the block never changes. With
no open PR for the branch, or on a host other than github.com, it prints the block to
paste. `--json` prints the server's answer in place of the lines.

Exit 0 when the block is shown, applied or already current, or there is nothing to add.
Exit 1 when nothing is written: no run found, a part of the decisions could not be read,
the description's block is broken or leaves no room, the block changed since it was
shown or was edited by hand, or `--apply` has no PR on github.com to write. Exit 2 when
the command could not run: no repository you can read, gh missing or signed out, a
failed gh call, a refusal of the server, a server out of reach, or a server that does
not serve decision.pr_block.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote, urlencode

from loom import _checkout, pr_offer_state
from loom._address import server_shown
from loom.cli_curator import _session_options
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, EXIT_OK, _escaped, line
from loom.cli_output import (
    ignored_line,
    print_note_lines,
    printed_command,
    session_tail,
    session_words,
)
from loom.cli_person import person_session, refused
from loom.errors import LoomError, NotFound
from loom.pr_lines import (
    DEGRADED_WORDS,
    FORGE_WORDS,
    FOUND_BY,
    PR_LINES,
    REASON_WORDS,
    count_noun,
)

OP: Final = "decision.pr_block"
GH_TIMEOUT_S: Final = 20  # one gh call: a hung gh never holds the command
GITHUB: Final = "github.com"  # the one host whose PRs Loom reads with gh
PR_FILES_MAX: Final = 3_000  # GitHub's list of a PR's files stops here, as `pr_files` does
APPLY_EVERYWHERE_SHOWN: Final = 3  # private keys printed with their command
_FIELDS: Final = "body,url,headRefName,files,changedFiles"
# Degraded parts of the sent description, each with a line of its own.
_BODY_PARTS: Final = frozenset({"block_markers_broken", "body_too_long"})
_PR_PATH = re.compile(r"/pull/\d+/?$")


def _pr_number(text: str) -> int:
    n = int(text) if text.isdigit() else 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"a PR number, got {text!r}")
    return n


def add_parser(sub: Any) -> None:
    pr = sub.add_parser("pr", help="pull request commands")
    prs = pr.add_subparsers(dest="pr_command", required=True)
    p = prs.add_parser(
        "decisions",
        help="preview or apply the Loom decisions block of a PR",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "number", nargs="?", type=_pr_number, help="the PR; default the branch's open PR"
    )
    p.add_argument("--repo", help="host/owner/name; default gh's default repository, else origin")
    p.add_argument(
        "--apply", action="store_true", help="write the block into the description with gh"
    )
    p.add_argument("--expect", metavar="HASH", help="apply only if the block is still this one")
    p.add_argument("--overwrite", action="store_true", help="replace hand edits inside the block")
    p.add_argument("--raw", action="store_true", help="also print the raw block")
    p.add_argument("--run", metavar="ID", help="read this run's decisions too")
    p.add_argument(
        "--namespace",
        metavar="NS",
        help="the namespace of --run and of your runs (default: the token's)",
    )
    p.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(p)


@dataclass(frozen=True, slots=True)
class _Pr:
    """The PR a block is for, as the forge read it."""

    number: int  # 0 before the PR exists
    branch: str  # its head branch; the checkout's in a flow with no PR read
    body: str | None  # its description; None in a paste flow, which sends none
    files: tuple[str, ...] = ()
    complete: bool = True  # `files` holds every changed path


@dataclass(frozen=True, slots=True)
class _Ask:
    """What one run of the command acted on."""

    repo: str  # host/owner/name
    pr: _Pr
    namespace: str  # the call's
    server: str  # the dashboard's address, shown without a credential

    @property
    def repo_name(self) -> str:
        return _checkout.owner_name(self.repo)

    @property
    def host(self) -> str:
        return self.repo.split("/", 1)[0]


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom pr decisions`; its exit code."""
    return asyncio.run(_run(args, base_url))


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    checkout = _checkout.find()
    repo = _repository(args, checkout)
    if not repo:
        return EXIT_FAILED
    if not args.number and checkout is None:
        command = f"loom pr decisions <n> --repo{session_tail([repo, *session_words(args)])}"
        return _fail(PR_LINES["no_branch"].format(command=command))
    try:
        async with person_session(args, base_url) as agent:
            if not (await agent.capabilities()).has(OP):
                return _fail(PR_LINES["older_server"])
            on_github = repo.startswith(f"{GITHUB}/")
            pr = _github_pr(args, checkout, repo) if on_github else _other_host_pr(args, checkout)
            if isinstance(pr, int):
                return pr
            answer = await agent.call(OP, _body(args, repo, pr))
            ask = _Ask(repo, pr, agent.namespace, server_shown(agent.transport.base_url))
    except NotFound:
        return _fail(PR_LINES["not_readable"].format(repo=repo))
    except LoomError as e:
        return refused("pr decisions", e)
    out, err, code = _outcome(args, ask, answer)
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        for text in out:
            print(line(text))
    # The degraded parts were worded above: of the notes, only the fields not applied.
    ignored = "" if args.json else ignored_line(answer)
    print_note_lines(note for note in [*map(_escaped, err), ignored] if note)
    return code


def _fail(text: str, code: int = EXIT_FAILED) -> int:
    """`text` on standard error, a line at a time; `code`."""
    for part in text.splitlines():
        print(_escaped(part), file=sys.stderr)
    return code


def _gh(argv: Sequence[str], cwd: str | None = None) -> subprocess.CompletedProcess[str] | None:
    """gh's run with `argv`; None when gh is missing or does not finish in GH_TIMEOUT_S."""
    try:
        return subprocess.run(
            ["gh", *argv],
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _repository(args: argparse.Namespace, checkout: _checkout.Checkout | None) -> str:
    """The repository to act on, host/owner/name: `--repo`, else gh's default repository
    of a checkout of a github.com repository (a fork's names its upstream), else the
    checkout's origin; '' with not_readable printed when none is named."""
    if args.repo:
        repo = _checkout.canonical_remote(args.repo)
        named = _checkout.USER_INFO.sub(r"\1", args.repo)  # never a credential
    else:
        done = None
        if checkout and checkout.remote.startswith(f"{GITHUB}/"):
            done = _gh(["repo", "set-default", "--view"], cwd=checkout.root)
        viewed = done.stdout.strip() if done is not None and done.returncode == 0 else ""
        # gh names a github.com repository by owner/name alone.
        full = _checkout.canonical_remote(viewed) or _checkout.canonical_remote(
            f"{GITHUB}/{viewed}"
        )
        repo = full or (checkout.remote if checkout else "")
        named = viewed or PR_LINES["this_directory"]
    if not repo:
        _fail(PR_LINES["not_readable"].format(repo=named))
    return repo


def _github_pr(
    args: argparse.Namespace, checkout: _checkout.Checkout | None, repo: str
) -> _Pr | int:
    """The PR on github.com: the one named, else the open PR of the checkout's branch, as
    gh reads it; an exit code with its line printed when gh cannot, or `--apply` has no
    open PR to write."""
    no_gh = PR_LINES["no_gh"].format(host=GITHUB)
    auth = _gh(["auth", "status", "--hostname", GITHUB])
    if auth is None or auth.returncode != 0:
        return _fail(no_gh)
    branch = checkout.branch if checkout else ""  # `_run` refused no number outside one
    if args.number:
        done = _gh(["pr", "view", str(args.number), "--repo", repo, "--json", _FIELDS])
    else:
        listed = ["--head", branch, "--state", "open", "--limit", "1"]
        done = _gh(["pr", "list", "--repo", repo, *listed, "--json", f"number,{_FIELDS}"])
    if done is None:
        return _fail(no_gh)
    try:
        found = json.loads(done.stdout) if done.returncode == 0 else None
    except ValueError:
        found = None
    if found is None:
        return _fail(done.stderr.strip() or done.stdout.strip() or no_gh)
    # `pr view` answers the PR, `pr list` a list of at most one.
    view = found[0] if isinstance(found, list) and found else found
    if not isinstance(view, Mapping):
        if args.apply:
            no_pr = PR_LINES["no_open_pr_apply"].format(branch=branch, repo=repo)
            return _fail(no_pr, EXIT_NEGATIVE)
        return _Pr(0, branch, None)
    n = int(view.get("number") or args.number)
    at = _checkout.canonical_remote(_PR_PATH.sub("", str(view.get("url") or "")))
    if at != repo:
        return _fail(PR_LINES["other_repo"].format(n=n, found=at, repo=repo))
    files = [str(f.get("path")) for f in view.get("files") or [] if isinstance(f, Mapping)]
    count = int(view.get("changedFiles") or 0)
    if count > len(files):
        files = _all_files(repo, n) or files
    files = files[:PR_FILES_MAX]
    head = str(view.get("headRefName") or "")
    return _Pr(n, head, str(view.get("body") or ""), tuple(files), count <= len(files))


def _all_files(repo: str, n: int) -> list[str] | None:
    """Every changed path of PR `n` from GitHub's REST list, which `gh pr view` cuts at
    100 and GitHub at 3,000; None when gh does not read it."""
    page = f"repos/{repo.split('/', 1)[1]}/pulls/{n}/files?per_page=100"
    done = _gh(["api", "--paginate", "--hostname", GITHUB, page, "--jq", ".[].filename"])
    if done is None or done.returncode != 0:
        return None
    return [path for path in done.stdout.splitlines() if path]


def _other_host_pr(args: argparse.Namespace, checkout: _checkout.Checkout | None) -> _Pr:
    """The PR on a host other than github.com, which gh does not read for Loom: its
    number, and the checkout's branch."""
    return _Pr(args.number or 0, checkout.branch if checkout else "", None)


def _body(args: argparse.Namespace, repo: str, pr: _Pr) -> dict[str, Any]:
    body: dict[str, Any] = {
        "repo": repo,
        "pr_number": pr.number,
        "branch": pr.branch,
        "pr_files": list(pr.files),
        "pr_files_complete": pr.complete,
    }
    if args.run:
        body["run_id"] = args.run
    if pr.body is not None:
        body["body"] = pr.body
    return body


def _outcome(
    args: argparse.Namespace, ask: _Ask, a: Mapping[str, Any]
) -> tuple[list[str], list[str], int]:
    """What the answer prints on standard output and on standard error, and the exit
    code; with `--apply`, the write. The first row that holds decides: the states that
    show nothing come before any block, paste line or apply command."""
    head = (
        PR_LINES["head"].format(repo_name=ask.repo_name, n=ask.pr.number)
        if ask.pr.number
        else PR_LINES["head_branch"].format(branch=ask.pr.branch, repo_name=ask.repo_name)
    )
    degraded = [str(d) for d in a.get("degraded") or []]
    if unread := [d for d in degraded if d not in _BODY_PARTS]:
        return [head + PR_LINES["degraded"].format(part=_parts(unread))], [], EXIT_NEGATIVE
    if not a.get("runs"):
        no_run = PR_LINES["no_run"].format(branch=ask.pr.branch, namespace=ask.namespace)
        return [head + no_run], [], EXIT_NEGATIVE
    if "block_markers_broken" in degraded:
        return [head + PR_LINES["broken"]], [], EXIT_NEGATIVE
    if "body_too_long" in degraded:
        chars = f"{int(a.get('body_chars') or 0):,}"
        return [head + PR_LINES["too_long"].format(chars=chars)], [], EXIT_NEGATIVE
    decisions = list(a.get("decisions") or [])
    changed = bool(a.get("changed"))
    if not decisions and not changed:
        _remember(args, ask, a)
        first, *rest = _nothing(args, a)
        return [head + first, *rest], [], EXIT_OK
    if ask.pr.body is None:
        return _paste(args, ask, a)
    if args.apply and args.expect and a.get("hash") != args.expect:
        return [head + PR_LINES["changed"]], [], EXIT_NEGATIVE
    if args.apply and a.get("edited") and not args.overwrite:
        return [head + PR_LINES["edited"], *_diff(ask.pr.body, a)], [], EXIT_NEGATIVE
    if not changed:
        if not args.apply:
            listed = [head + _header(ask, a), *_decision_lines(ask, decisions)]
            return [*listed, head + PR_LINES["current"]], [], EXIT_OK
        _remember(args, ask, a)
        return [head + PR_LINES["current"]], [], EXIT_OK
    if args.apply:
        return _write(args, ask, a, head)
    return _dry_run(args, ask, a, head), [PR_LINES["dry_run"]], EXIT_OK


def _parts(codes: Sequence[str]) -> str:
    """The degraded line's `{part}`: each code's words, in the answer's order."""
    words = []
    for code in codes:
        name, _, count = code.partition(":")
        known = DEGRADED_WORDS.get(name)
        n = int(count) if count.isdigit() else 0
        words.append(
            known.format(namespaces=count_noun(n, "namespace"))
            if known is not None
            else PR_LINES["degraded_part_unknown"]
        )
    return ", ".join(dict.fromkeys(words))


def _nothing(args: argparse.Namespace, a: Mapping[str, Any]) -> list[str]:
    """Why there is nothing to show, the first line to follow the head: every decision
    kept private (with the commands that let the private ones in), none current, or none
    recorded."""
    withheld = a.get("withheld") or {}
    private, sensitive = int(withheld.get("private") or 0), int(withheld.get("sensitive") or 0)
    if private + sensitive:
        kept = count_noun(private + sensitive, "decision")
        text = PR_LINES["all_private"].format(decisions=kept, private=private, sensitive=sensitive)
        if not private:
            return [text]
        keys = [k for k in withheld.get("private_keys") or [] if isinstance(k, Mapping)]
        spaces = {str(k.get("namespace")) for k in keys}
        where = spaces.pop() if len(spaces) == 1 else PR_LINES["private_where_many"]
        shown = keys[:APPLY_EVERYWHERE_SHOWN]
        session = session_words(args)
        out = [text + PR_LINES["all_private_apply"].format(where=where)]
        out += [
            PR_LINES["apply_everywhere"].format(
                key=_word(str(k.get("key"))), namespace=_word(str(k.get("namespace")))
            )
            + session_tail(session)
            for k in shown
        ]
        if private > len(shown):
            out.append(PR_LINES["and_more"].format(count=private - len(shown)))
        return out
    gone = a.get("not_current") or {}
    counts = {why: int(gone.get(why) or 0) for why in REASON_WORDS}
    if total := sum(counts.values()):
        reasons = ", ".join(f"{n} {REASON_WORDS[why]}" for why, n in counts.items() if n)
        return [
            PR_LINES["none_current"].format(
                decisions=count_noun(total, "decision"), reasons=reasons
            )
        ]
    return [PR_LINES["no_decisions"].format(runs=", ".join(map(str, a.get("runs") or [])))]


def _word(text: str) -> str:
    """One word of a printed command, quoted for a shell and escaped for a terminal."""
    return _escaped(shlex.quote(text))


def _paste(
    args: argparse.Namespace, ask: _Ask, a: Mapping[str, Any]
) -> tuple[list[str], list[str], int]:
    """The block to paste: for a branch with no open PR, or on a host gh does not read for
    Loom, where `--apply` cannot write."""
    block = str(a.get("block") or "").splitlines()
    if ask.host == GITHUB:  # no open PR: `--apply` exited before the call
        no_pr = PR_LINES["no_open_pr"].format(branch=ask.pr.branch, repo=ask.repo)
        return [no_pr, *block], [], EXIT_OK
    forge = FORGE_WORDS.get(str(a.get("forge") or ""), ask.host)
    code = EXIT_NEGATIVE if args.apply else EXIT_OK
    if ask.pr.number:
        pasted = PR_LINES["paste_forge"].format(
            repo_name=ask.repo_name, forge=forge, n=ask.pr.number
        )
        return [*block, pasted], [], code
    return [PR_LINES["paste_forge_unnumbered"].format(forge=forge), *block], [], code


def _header(ask: _Ask, a: Mapping[str, Any]) -> str:
    """dry_header: the decisions shown, the runs by how they were found, and the
    decisions kept private."""
    groups: dict[str, list[str]] = {}
    for run_id, source in zip(a.get("runs") or [], a.get("runs_from") or [], strict=False):
        groups.setdefault(str(source), []).append(str(run_id))
    runs = " and ".join(
        PR_LINES["run_group" if len(ids) == 1 else "runs_group"].format(
            ids=", ".join(ids),
            found_by=FOUND_BY.get(source, source).format(branch=ask.pr.branch),
        )
        for source, ids in groups.items()
    )
    withheld = a.get("withheld") or {}
    private, sensitive = int(withheld.get("private") or 0), int(withheld.get("sensitive") or 0)
    kept = (
        PR_LINES["kept_tail"].format(
            count=private + sensitive, private=private, sensitive=sensitive
        )
        if private + sensitive
        else ""
    )
    decisions = count_noun(len(a.get("decisions") or []), "decision")
    return PR_LINES["dry_header"].format(decisions=decisions, runs=runs, kept=kept)


def _decision_lines(ask: _Ask, decisions: Sequence[Mapping[str, Any]]) -> list[str]:
    """Each decision shown, with its link to the dashboard's Memories page."""
    out = []
    for d in decisions:
        ns, key = str(d.get("namespace")), str(d.get("key"))
        query = urlencode({"namespace": ns, "memory": key}, safe=":", quote_via=quote)
        out += [
            PR_LINES["decision_line"].format(namespace=ns, key=key, line=d.get("line")),
            PR_LINES["decision_link"].format(url=f"{ask.server}/memories?{query}"),
        ]
    return out


def _changes(a: Mapping[str, Any]) -> list[str]:
    """One line a decision applying adds, then one a decision it removes, with why."""
    out = [PR_LINES["plus"].format(line=d.get("line")) for d in a.get("added") or []]
    for r in a.get("removed") or []:
        why, successor = str(r.get("why")), str(r.get("successor_line") or "")
        if why == "superseded" and not successor:
            why = "superseded_hidden"
        template = PR_LINES.get(f"minus_{why}", PR_LINES["minus_superseded_hidden"])
        out.append(template.format(line=r.get("line"), successor=successor))
    return out


def _diff(sent: str, a: Mapping[str, Any]) -> list[str]:
    """The sent description against the answer's, line ends read as the server reads
    them."""
    before, after = (str(text).replace("\r\n", "\n").splitlines() for text in (sent, a["body"]))
    return list(difflib.unified_diff(before, after, n=1, lineterm=""))


def _remember(args: argparse.Namespace, ask: _Ask, a: Mapping[str, Any]) -> None:
    """With `--apply` on an open PR, store the answer's `offer_hash` as what the PR's block
    now is, unless `--run` named a run an offer does not read. A state file that cannot be
    written costs one more offer, never the write."""
    if args.apply and ask.pr.body is not None and not args.run:
        with contextlib.suppress(OSError):
            pr_offer_state.remember(ask.repo, ask.pr.number, str(a.get("offer_hash") or ""))


def _write(
    args: argparse.Namespace, ask: _Ask, a: Mapping[str, Any], head: str
) -> tuple[list[str], list[str], int]:
    """Write the answer's description to the PR with gh, through a file only this user
    reads, deleted after; then what changed."""
    folder = pr_offer_state.STATE_PATH.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=folder, prefix=".pr-body-")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(str(a["body"]))
        number = str(ask.pr.number)
        done = _gh(["pr", "edit", number, "--repo", ask.repo, "--body-file", path])
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    if done is None:
        return [], [PR_LINES["no_gh"].format(host=GITHUB)], EXIT_FAILED
    if done.returncode != 0:
        return [], (done.stderr.strip() or done.stdout.strip()).splitlines(), EXIT_FAILED
    _remember(args, ask, a)
    decisions, removed = a.get("decisions") or [], a.get("removed") or []
    if not decisions:
        said = PR_LINES["emptied"]
    elif _had_block(ask, a):
        said = PR_LINES["updated_block"].format(
            count=len(decisions), added=len(a.get("added") or []), removed=len(removed)
        )
    else:
        said = PR_LINES["added_block"].format(decisions=count_noun(len(decisions), "decision"))
    return [head + said, *_changes(a)], [], EXIT_OK


def _had_block(ask: _Ask, a: Mapping[str, Any]) -> bool:
    """Whether the sent description holds a block: its characters outside one are fewer
    than its own."""
    return ask.pr.body is not None and int(a.get("body_chars") or 0) < len(ask.pr.body)


def _dry_run(args: argparse.Namespace, ask: _Ask, a: Mapping[str, Any], head: str) -> list[str]:
    """A block to add, update or empty: its decisions, its preview, what applying it adds
    and removes, and the command that applies it."""
    out = [head + _header(ask, a), *_decision_lines(ask, a.get("decisions") or [])]
    runs, sources = a.get("runs") or [], a.get("runs_from") or []
    if sources and all(source == "branch" for source in sources):
        out.append(PR_LINES["using_branch_runs"].format(runs=", ".join(runs), branch=ask.pr.branch))
    elsewhere = a.get("elsewhere") or {}
    if count := int(elsewhere.get("count") or 0):
        prs = ", ".join(f"{ask.repo_name}#{n}" for n in elsewhere.get("prs") or [])
        out.append(PR_LINES["elsewhere"].format(decisions=count_noun(count, "decision"), prs=prs))
    out.append(PR_LINES["preview_title"])
    out += [f"  {text}" if text else "" for text in str(a.get("preview") or "").splitlines()]
    if _had_block(ask, a):
        added, removed = len(a.get("added") or []), len(a.get("removed") or [])
        out.append(PR_LINES["updates"].format(added=added, removed=removed))
    else:
        out.append(PR_LINES["adds"])
    out += _changes(a)
    if spans := int(a.get("redacted") or 0):
        out.append(PR_LINES["redacted"].format(spans=count_noun(spans, "span")))
    if a.get("edited"):
        out += [head + PR_LINES["edited"], *_diff(str(ask.pr.body), a)]
    # The command repeats this run's PR, runs and namespace, so it reads the same block.
    words = ["loom", "pr", "decisions", str(ask.pr.number), "--repo", ask.repo]
    if args.run:
        words += ["--run", args.run]
    if args.namespace:
        words += ["--namespace", args.namespace]
    after = ["--apply", "--expect", str(a.get("hash") or "")]
    if a.get("edited"):
        after.append("--overwrite")
    command = printed_command(words, session_words(args), after)
    out.append(PR_LINES["apply_command"].format(command=command))
    if args.raw:
        out += str(a.get("block") or "").splitlines()
    return out
