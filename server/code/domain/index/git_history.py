"""Merged changes read from a repository's own first-parent history.

The PR history of an entry on a self-hosted server Loom reads no PR API from (GitHub
Enterprise, Gitea, Bitbucket Server) comes from the bare mirror: the server writes the
number of the pull request it lands into the commit on the target branch, as a merge's
message or a squash's subject. A first-parent commit that names no
number (a direct push, a fast-forward or rebase merge) is left out: the ledger's key is
the number, and a made-up one would be served to an agent as a pull request.

Every reader of the ledger takes `#N` in a commit or a memory for pull request N, as on
GitHub. GitLab and Azure DevOps number their merge requests apart from the issues or work
items their `#N` names, so a history with their merge lines (`OTHER_NUMBERING`) is not
read.

Pure: no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# The `git log -z` format `parse_list` reads: the body last, so a separator in it stays in it.
LIST_FORMAT = "%H%x1f%P%x1f%ct%x1f%an%x1f%s%x1f%b"
# The `git log -z --numstat` format `parse_numstat` reads.
NUMSTAT_FORMAT = "%x1e%H"
TITLE_CHARS = 500
FILES_CAP = 600  # what GitHub's client keeps of a PR's files (`github.pr_files`)

# GitHub and GitHub Enterprise: the title is the body's first line.
_GITHUB_MERGE = re.compile(r"^Merge pull request #(\d{1,9}) from \S")
# Gitea and Forgejo: the title is quoted in the subject.
_GITEA_MERGE = re.compile(r"^Merge pull request '(.+)' \(#(\d{1,9})\) from ")
# Bitbucket Server 7 and later, and before 7 (whose body lists commits, not a title).
_BITBUCKET_SERVER = re.compile(r"^Pull request #(\d{1,9}): (.+)$")
_BITBUCKET_SERVER_OLD = re.compile(r"^Merge pull request #(\d{1,9}) in \S+ from ")
# A squash merge: `<title> (#N)`.
_SQUASH = re.compile(r"^(.*\S) \(#(\d{1,9})\)$")
# The lines GitLab and Azure DevOps write into the commits they land, for
# `git log -E --grep`: there `#N` names an issue or a work item.
OTHER_NUMBERING = (r"^See merge request [^ ]+![0-9]+", r"^Merged PR [0-9]+: ")


@dataclass(frozen=True, slots=True)
class FirstParentCommit:
    sha: str
    parents: tuple[str, ...]
    at: int  # committer time, epoch seconds: when the change landed on the branch
    author: str
    subject: str
    body: str


def parse_list(text: str) -> list[FirstParentCommit]:
    """`git log -z --format=LIST_FORMAT` output as commits, newest first; a record whose
    fields do not parse is skipped."""
    out: list[FirstParentCommit] = []
    for record in text.split("\x00"):
        parts = record.split("\x1f", 5)
        if len(parts) != 6 or not parts[2].strip().isdigit():
            continue
        sha, parents, at, author, subject, body = parts
        out.append(
            FirstParentCommit(
                sha=sha.strip(),
                parents=tuple(parents.split()),
                at=int(at),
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
    for record in text.split("\x1e")[1:]:
        sha, _, stat = record.partition("\x00")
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


def merged_change(subject: str, body: str) -> tuple[int, str, str] | None:
    """(number, title, description) of the pull request a first-parent commit lands,
    from the message its server writes; None for a commit that names none."""
    lines = body.splitlines()
    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    head = lines[first].strip() if first is not None else ""
    rest = "\n".join(lines[first + 1 :]).strip() if first is not None else ""
    if m := _GITEA_MERGE.match(subject):
        return int(m[2]), m[1], body
    if m := _GITHUB_MERGE.match(subject):
        return int(m[1]), head or subject, rest
    if m := _BITBUCKET_SERVER.match(subject):
        return int(m[1]), m[2], body
    if m := _BITBUCKET_SERVER_OLD.match(subject):
        return int(m[1]), subject, body
    if m := _SQUASH.match(subject):
        return int(m[2]), m[1], body
    return None
