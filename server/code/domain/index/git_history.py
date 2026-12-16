"""Merged changes read from a repository's own first-parent history.

The PR history of an entry on a host Loom reads no PR API from (GitLab, Bitbucket, Azure
DevOps, a self-hosted git server) comes from the bare mirror: each forge writes the
number of the change it lands into the commit on the target branch, as a merge's message
or a squash's subject. A first-parent commit that names no number (a direct push, a
fast-forward or rebase merge) is left out: the ledger's key is the number, and a made-up
one would be served to an agent as a pull request.

Pure: no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# The `git log` format `parse_log` reads: one record per commit, fields split by US.
LOG_FORMAT = "%x1e%H%x1f%an%x1f%ct%x1f%s%x1f%b%x1f"
TITLE_CHARS = 500
FILES_CAP = 600  # what GitHub's client keeps of a PR's files (`github.pr_files`)

# GitHub, GitHub Enterprise and Bitbucket Server: the title is the body's first line.
_MERGE = re.compile(r"^Merge pull request #(\d{1,9})\b")
# Gitea and Forgejo: the title is quoted in the subject.
_GITEA_MERGE = re.compile(r"^Merge pull request '(.+)' \(#(\d{1,9})\) from ")
# Bitbucket Cloud: the title is the body's first line.
_BITBUCKET = re.compile(r"^Merged in \S+ \(pull request #(\d{1,9})\)")
# Azure DevOps.
_AZURE = re.compile(r"^Merged PR (\d{1,9}): (.+)$")
# GitLab, in a merge's body (and a squash's, when the project adds it).
_GITLAB = re.compile(r"^See merge request \S+!(\d{1,9})\s*$", re.M)
# A squash merge on GitHub, Gitea or Forgejo: `<title> (#N)`.
_SQUASH = re.compile(r"^(.*\S) \(#(\d{1,9})\)$")
# On these hosts `#N` in a subject names an issue, not the change.
_OWN_FORMS = frozenset({"gitlab", "bitbucket"})


@dataclass(frozen=True, slots=True)
class FirstParentCommit:
    sha: str
    author: str
    at: int  # committer time, epoch seconds: when the change landed on the branch
    subject: str
    body: str
    files: tuple[str, ...]
    additions: int
    deletions: int


def parse_log(text: str) -> list[FirstParentCommit]:
    """`git log --format=LOG_FORMAT --numstat` output as commits, newest first. A binary
    file counts no lines."""
    out: list[FirstParentCommit] = []
    for record in text.split("\x1e")[1:]:
        sha, author, at, subject, body, stat = record.split("\x1f", 5)
        files: list[str] = []
        added = deleted = 0
        for line in stat.splitlines():
            plus, _, rest = line.partition("\t")
            minus, _, path = rest.partition("\t")
            if not path:
                continue
            files.append(path)
            added += int(plus) if plus.isdigit() else 0
            deleted += int(minus) if minus.isdigit() else 0
        out.append(
            FirstParentCommit(
                sha=sha.strip(),
                author=author,
                at=int(at),
                subject=subject.strip(),
                body=body.strip(),
                files=tuple(files),
                additions=added,
                deletions=deleted,
            )
        )
    return out


def host_kind(provider: str, commits: list[FirstParentCommit]) -> str:
    """The remote's provider, or `gitlab` for a host of unknown name whose merges carry
    GitLab's `See merge request` line: a self-hosted GitLab, where `(#N)` names an issue."""
    if provider == "git" and any(_GITLAB.search(c.body) for c in commits):
        return "gitlab"
    return provider


def merged_change(subject: str, body: str, *, provider: str) -> tuple[int, str, str] | None:
    """(number, title, description) of the change a first-parent commit lands, from the
    message its forge writes; None for a commit that names none. `provider` is the
    remote's (`parse_remote`): on GitLab and Bitbucket a trailing `(#N)` names an issue."""
    lines = body.splitlines()
    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    head = lines[first].strip() if first is not None else ""
    rest = "\n".join(lines[first + 1 :]).strip() if first is not None else ""
    if m := _GITEA_MERGE.match(subject):
        return int(m[2]), m[1], body
    if m := (_MERGE.match(subject) or _BITBUCKET.match(subject)):
        return int(m[1]), head or subject, rest
    if m := _AZURE.match(subject):
        return int(m[1]), m[2], body
    if m := _GITLAB.search(body):
        if subject.startswith("Merge branch "):
            return int(m[1]), head or subject, rest
        return int(m[1]), subject, body
    if provider not in _OWN_FORMS and (m := _SQUASH.match(subject)):
        return int(m[2]), m[1], body
    return None
