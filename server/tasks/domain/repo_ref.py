"""A run's repository reference, normalised without the registry: the 10-hex id the coding
plugins compute from the `origin` remote, which exists whether or not the repository is in
the code index, and the `owner/name` a person reads."""

from __future__ import annotations

from dataclasses import dataclass

from server.code.domain.index.remote import remote_parts, repo_id_of
from server.tasks.domain.run_text import clean

REF_MAX = 300  # not a setting: run.begin's and run.progress's wire bound on `repo`
NAME_MAX = 200  # not a setting: the stored `repo_name`'s bound, read by every build


@dataclass(frozen=True, slots=True)
class RepoRef:
    repo_id: str  # 10 hex; '' when the reference names no repository Loom can identify
    name: str  # owner/name for display; '' when `parse` takes none from the reference


NO_REPO = RepoRef("", "")


def parse(ref: str) -> RepoRef:
    """The id `ref` names (`repo:<id>`, `<id>`, a remote URL or `host/owner/name`) and its
    `owner/name` (the last two of the first three path parts, as `repo_tag` reads them),
    cleaned as a run's text is. No name when the name, or a part after it, holds an `@`:
    the reader cuts a user info only where it knows its end, so the text before an `@`
    that is left can be a part of one. The id is the one the reduced text names either
    way. `owner/name` alone or a code namespace names no id here: the registry resolves
    it."""
    ref = (ref or "").strip()[:REF_MAX]
    if not ref:
        return NO_REPO
    repo_id = repo_id_of(ref)
    if repo_id == ref.removeprefix("repo:"):
        return RepoRef(repo_id, "")  # the id itself names no owner or name
    parts = remote_parts(ref)
    # The name and every part after it: the host leads a reduction of three parts or more.
    named = parts[1:] if len(parts) >= 3 else parts
    if len(parts) < 2 or any("@" in part for part in named):
        return RepoRef(repo_id, "")
    return RepoRef(repo_id, clean("/".join(named[:2]), NAME_MAX))


def run_repo_name(stored: object) -> str:
    """A run's stored `repo_name` as it is answered or copied into a link: '' for one
    that holds an `@`, which a row can hold but no answer shows. The row keeps the name
    alone, so the name is all a read can judge."""
    name = str(stored or "")
    return "" if "@" in name else name
