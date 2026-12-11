"""A repository's Markdown files as documents: the option as it is stored and the pure
rules of the documents leg of the code ingest pass
(`server.code.app.index.repo_documents`).

The option is the `repo_documents` state row of the repository's trunk code namespace
(`detail`: `{enabled, paths, link_template}`). `repo_documents_head` holds the commit the
documents were brought to, and in its `detail` what that pass left: the count of
documents, the count of paths left out over the cap, and the digest of the option and
the entry's deny rules it ran under, so a change of either repeats the comparison at an
unchanged commit.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import quote

from server.code.domain.index.remote import repo_tag
from server.knowledge.domain import source_fields

STATE_KEY = "repo_documents"
HEAD_KEY = "repo_documents_head"

DEFAULT_PATHS: tuple[str, ...] = ("**/*.md",)
MAX_PATHS = 20  # not a setting: the wire's bound on the option's globs
MAX_GLOB_CHARS = 256  # not a setting: the wire's bound on one glob of the option

# What a file's document is tagged, beside its repository's `repo:<id>`.
KIND_TAG = "source-kind:repo_file"
MEDIA_TYPE = "text/markdown"
# The suffixes of a Markdown file; a path a glob selects with another is left out.
_MARKDOWN = (".md", ".markdown")


@dataclass(frozen=True)
class Options:
    """The option of one repository; the default is off."""

    enabled: bool = False
    paths: tuple[str, ...] = DEFAULT_PATHS
    link_template: str = ""

    def detail(self) -> str:
        """The `detail` of the `repo_documents` row."""
        return json.dumps(
            {
                "enabled": self.enabled,
                "paths": list(self.paths),
                "link_template": self.link_template,
            },
            sort_keys=True,
        )

    def digest(self, entry_rules: str = "") -> str:
        """What the head row records of what a pass ran under: the option and
        `entry_rules`, the entry's path deny rules."""
        return hashlib.sha256((self.detail() + entry_rules).encode()).hexdigest()[:16]


def parse(detail: str | None) -> Options | None:
    """The option a `repo_documents` row's `detail` holds; None for no row or a detail
    that is not the object this module writes."""
    try:
        held = json.loads(detail or "")
    except ValueError:
        return None
    if not isinstance(held, dict) or not isinstance(held.get("paths"), list):
        return None
    return Options(
        enabled=held.get("enabled") is True,
        paths=tuple(str(p) for p in held["paths"][:MAX_PATHS]),
        link_template=str(held.get("link_template") or ""),
    )


@dataclass(frozen=True)
class Brought:
    """What the head row says of the last pass that brought the tree over."""

    head: str = ""
    count: int = 0
    left_out: int = 0
    digest: str = ""

    def detail(self) -> str:
        return json.dumps(
            {"count": self.count, "left_out": self.left_out, "options": self.digest},
            sort_keys=True,
        )


def brought(value: str | None, detail: str | None) -> Brought:
    """The head row as `Brought`; the default for no row."""
    try:
        held = json.loads(detail or "")
    except ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}

    def count(key: str) -> int:
        n = held.get(key)
        return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0

    return Brought(
        head=str(value or ""),
        count=count("count"),
        left_out=count("left_out"),
        digest=str(held.get("options") or ""),
    )


def repo_id(git_remote: str, repo: str) -> str:
    """The id of a repository's `repo:<id>` tag, which its documents' addresses carry;
    '' for an entry whose remote names no host, owner and name."""
    return repo_tag(git_remote or repo).removeprefix("repo:")


def address_prefix(rid: str) -> str:
    return f"repo-doc:{rid}:"


def address(rid: str, path: str) -> str:
    """The `source_uri` of the document of the file at `path`."""
    return address_prefix(rid) + path


def glob_problem(paths: Sequence[str]) -> str:
    """Why a glob of `paths` is not one the option stores; '' when each is."""
    for glob in paths:
        if not glob or len(glob) > MAX_GLOB_CHARS:
            return f"each glob of paths holds between 1 and {MAX_GLOB_CHARS} characters"
        if glob.startswith("/") or "\\" in glob or any(ord(c) < 32 for c in glob):
            return "a glob of paths is relative to the repository root and written with /"
    return ""


def _pattern(glob: str) -> str:
    """`glob` as a regular expression over a whole path: `**/` is any run of
    directories, none included, `**` any text, `*` and `?` stay inside one segment."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return "".join(out)


def selector(paths: Sequence[str]) -> Callable[[str], bool]:
    """Whether a path is a Markdown file one of the globs `paths` selects."""
    if not paths:
        return lambda _path: False
    matches = re.compile("|".join(f"(?:{_pattern(g)})" for g in paths)).fullmatch

    def selects(path: str) -> bool:
        return path.lower().endswith(_MARKDOWN) and matches(path) is not None

    return selects


def selected(tree: Mapping[str, str], paths: Sequence[str], cap: int) -> tuple[dict[str, str], int]:
    """(path -> blob id of the files of `tree` that are documents, how many are left
    out): the Markdown files the globs select, in path order, the ones past `cap` left
    out."""
    selects = selector(paths)
    chosen = sorted(p for p in tree if selects(p))
    return {p: tree[p] for p in chosen[:cap]}, max(0, len(chosen) - cap)


def _segments(text: str) -> str:
    return "/".join(quote(segment, safe="") for segment in text.split("/"))


def link(template: str, *, branch: str, path: str, commit: str) -> str | None:
    """The document's link: `template` with `{branch}`, `{path}` and `{commit}` filled
    in, each segment of the branch and the path percent-encoded; None for no template or
    a result a document does not store (`source_fields.stored_link`: https, a host)."""
    if not template:
        return None
    filled = (
        template.replace("{branch}", _segments(branch))
        .replace("{path}", _segments(path))
        .replace("{commit}", quote(commit, safe=""))
    )
    return source_fields.stored_link(filled)


def title_of(path: str, text: str) -> str:
    """The file's first level-one heading, else its path."""
    for line in text.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()[:200]
    return path
