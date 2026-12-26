"""Merged changes read from a repository's own first-parent history.

The PR history of an entry on a self-hosted server Loom reads no PR API from (GitHub
Enterprise, Gitea, Bitbucket Server) comes from the bare mirror: the server writes the
number of the pull request it lands into the commit on the target branch, as a merge's
message or a squash's subject. A first-parent commit that names no
number (a direct push, a fast-forward or rebase merge) is left out: the ledger's key is
the number, and a made-up one would be served to an agent as a pull request.

Every reader of the ledger takes `#N` in a commit or a memory for pull request N, as on
GitHub. The remote does not say which server it is, so an entry opts in (`forge: git`) to
say its server's `#N` names a pull request; GitLab and Azure DevOps number theirs apart
from the issues or work items `#N` names there.

`git_lines` and `unix_time` are the readers every module shares for a line and a commit
time of git's output.

Pure: no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import batched
from typing import NamedTuple

# The `git log -z` format `parse_list` reads. A NUL ends each field and `-z` ends each
# commit with one, and neither a name nor a message holds a NUL, so none can open a field.
LIST_FORMAT = "%H%x00%P%x00%ct%x00%an%x00%s%x00%b"
# The `git log -z --numstat` format `parse_numstat` reads. A NUL opens each commit, so
# two NULs in a row stand only between two commits: a path is never empty and holds no
# NUL, whatever else it holds.
NUMSTAT_FORMAT = "%x00%H"
TITLE_CHARS = 500
# not a setting: what GitHub's client keeps of a PR's files (`github.pr_files`)
FILES_CAP = 600
# not a setting: the last second a `DateTime` column holds, in the year 2106: every
# commit time Loom stores or ships is one
_UNIX_TIME_MAX = 0xFFFFFFFF

# A PR number, in ASCII digits (`\d` takes any Unicode digit); 0 names none.
_N = r"([1-9][0-9]{0,8})"
# GitHub and GitHub Enterprise: the title is the body's first line.
_GITHUB_MERGE = re.compile(rf"^Merge pull request #{_N} from \S")
# Gitea and Forgejo: the title is quoted in the subject.
_GITEA_MERGE = re.compile(rf"^Merge pull request '(.+)' \(#{_N}\) from ")
# Bitbucket Server 7 and later, and before 7 (whose body lists commits, not a title).
_BITBUCKET_SERVER = re.compile(rf"^Pull request #{_N}: (.+)$")
_BITBUCKET_SERVER_OLD = re.compile(rf"^Merge pull request #{_N} in \S+ from ")
# A squash merge: `<title> (#N)`.
_SQUASH = re.compile(rf"^(.*\S) \(#{_N}\)$")


def git_lines(text: str) -> list[str]:
    """The lines git wrote, each without its newline, and without the CR of a source line
    or a commit message that ends its lines with CRLF. `str.splitlines` also breaks on
    separators that text copied from a repository can hold (U+2028, a form feed, a lone
    CR), which would make lines git never wrote."""
    return [line.removesuffix("\r") for line in (text or "").removesuffix("\n").split("\n")]


def unix_time(text: str) -> int | None:
    """`text` as a Unix time, None when it is not one a `DateTime` column holds:
    `str.isdigit` passes digits `int` refuses and sets no length. Leading zeros count
    for no length: git prints a zero-padded time as the commit holds it."""
    digits = text.strip()
    if not (digits.isascii() and digits.isdigit()):
        return None
    digits = digits.lstrip("0") or "0"
    if len(digits) > len(str(_UNIX_TIME_MAX)):
        return None
    when = int(digits)
    return when if when <= _UNIX_TIME_MAX else None


@dataclass(frozen=True, slots=True)
class FirstParentCommit:
    sha: str
    parents: tuple[str, ...]
    at: int  # committer time, epoch seconds: when the change landed on the branch
    author: str
    subject: str
    body: str


class Change(NamedTuple):
    number: int
    title: str
    body: str


class Landed(NamedTuple):
    """A first-parent commit and the pull request it lands."""

    commit: FirstParentCommit
    change: Change


def parse_list(text: str) -> list[FirstParentCommit]:
    """`git log -z --format=LIST_FORMAT` output as commits, newest first; a record whose
    fields do not parse is skipped."""
    out: list[FirstParentCommit] = []
    for parts in batched(text.split("\x00"), 6):
        when = unix_time(parts[2]) if len(parts) == 6 else None
        if when is None:
            continue
        sha, parents, _, author, subject, body = parts
        out.append(
            FirstParentCommit(
                sha=sha.strip(),
                parents=tuple(parents.split()),
                at=when,
                author=author,
                subject=subject.strip(),
                body=body.strip(),
            )
        )
    return out


def parse_numstat(text: str) -> dict[str, tuple[list[str], int, int]]:
    """`git log -z --format=NUMSTAT_FORMAT --numstat` output as sha -> (files, lines
    added, lines deleted), each path as git stores it. A binary file counts no lines."""
    out: dict[str, tuple[list[str], int, int]] = {}
    for record in text.removeprefix("\x00").split("\x00\x00"):
        sha, _, stat = record.partition("\x00")
        if not sha:  # git listed no commit
            continue
        files: list[str] = []
        added = deleted = 0
        for entry in stat.split("\x00"):
            plus, minus, path = (entry.lstrip("\n").split("\t", 2) + ["", ""])[:3]
            if not path:
                continue
            files.append(path)
            added += int(plus) if plus.isdigit() else 0
            deleted += int(minus) if minus.isdigit() else 0
        out[sha.strip()] = (files, added, deleted)
    return out


def merged_change(subject: str, body: str) -> Change | None:
    """The pull request a first-parent commit lands, from the message its server writes;
    None for a commit that names none."""
    if m := _GITEA_MERGE.match(subject):
        return Change(int(m[2]), m[1], body)
    if m := _BITBUCKET_SERVER.match(subject):
        return Change(int(m[1]), m[2], body)
    # A merge's subject ends in its branch, never ` (#N)`: a squash titled with one, as a
    # backport's, lands the squash's number.
    if m := _SQUASH.match(subject):
        return Change(int(m[2]), m[1], body)
    if m := _GITHUB_MERGE.match(subject):
        head, _, rest = body.strip().partition("\n")  # the title, then the description
        return Change(int(m[1]), head.strip() or subject, rest.strip())
    if m := _BITBUCKET_SERVER_OLD.match(subject):
        return Change(int(m[1]), subject, body)
    return None
