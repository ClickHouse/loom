"""Where a memory applies, and whether a request's line of work is inside it.

A row tagged `scope:session` applies to one session lineage, `scope:branch` to one branch
of one repository (it also needs its `branch:<b>` and `repo:<10 hex>` tags) and
`scope:person` to one person (`person:<16 hex>`, `person_tag`). When several are present
session wins, then branch, then person; a row with none applies everywhere. Tags are read
as stored, case-sensitively, which is how the pipeline and the plugins write them.

A request names its line of work with the `x-loom-lineage`, `x-loom-branch` and
`x-loom-repo` headers, and its person is the session owner (`ServeLine`). The automatic
surfaces serve a scoped row only on its line (`in_line`, and `in_line_sql`, its ClickHouse
twin: tests/unit/test_fact_scope.py checks both on the same rows); a request that names no
line serves no session or branch row. Explicit reads serve every row with its scope.
Scope is relevance, never authorization: it only narrows what a read already reaches.
"""

from __future__ import annotations

import hashlib
import re
import string
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

FactScope = Literal["everywhere", "session", "branch", "person"]
# The scope tags in precedence order.
SCOPE_TAGS: Final = ("scope:session", "scope:branch", "scope:person")
_SCOPE_OF_TAG: Final[dict[str, FactScope]] = {
    "scope:session": "session",
    "scope:branch": "branch",
    "scope:person": "person",
}
PERSON_PREFIX: Final = "person:"
BRANCH_PREFIX: Final = "branch:"
LINEAGE_PREFIX: Final = "lineage:"
REPO_PREFIX: Final = "repo:"
# The `loom.memory.drops` stage of a memory not served off its line: a drop stage, not
# an LLM stage.
DROP_STAGE: Final = "fact_scope"

_BRANCH: Final = re.compile(r"^[a-z0-9._/+-]{1,200}$")
_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


@dataclass(frozen=True, slots=True)
class ServeLine:
    """The line of work a request serves; "" = the request named none."""

    lineage: str = ""
    repo: str = ""  # the 10 hex digits of the repository tag
    branch: str = ""
    person: str = ""  # the 16 hex digits of the session owner's person tag


def person_tag(org: str, owner: str) -> str:
    """The tag of a person-scoped row of `owner` (`kind:subject`), salted by the org so a
    tag names no subject."""
    digest = hashlib.sha256(f"{org}\0{owner.casefold()}".encode()).hexdigest()
    return PERSON_PREFIX + digest[:16]


def fact_scope_of(tags: Iterable[str]) -> FactScope:
    """Where a row with `tags` applies, by precedence."""
    held = {str(t) for t in tags}
    return next((_SCOPE_OF_TAG[t] for t in SCOPE_TAGS if t in held), "everywhere")


def is_scoped(tags: Iterable[str]) -> bool:
    return fact_scope_of(tags) != "everywhere"


def _first(tags: Iterable[str], prefix: str) -> str:
    return next((t[len(prefix) :] for t in map(str, tags) if t.startswith(prefix)), "")


def wire_of(tags: Iterable[str]) -> tuple[FactScope, str]:
    """(scope, branch) as a read serves them: the branch of a branch row, else ""."""
    tags = [str(t) for t in tags]
    scope = fact_scope_of(tags)
    return scope, _first(tags, BRANCH_PREFIX) if scope == "branch" else ""


def kept_tags(tags: Sequence[str]) -> list[str]:
    """`tags` without what scopes the row (its scope tags and person tag): an apply
    everywhere keeps the provenance (`branch:`, `lineage:`, `repo:`)."""
    return [t for t in tags if t not in SCOPE_TAGS and not t.startswith(PERSON_PREFIX)]


def normalize_branch(raw: object) -> str:
    """A branch name as a line names it: trimmed and lowercased, "" when it does not fit
    `[a-z0-9._/+-]{1,200}`."""
    branch = str(raw or "").strip().lower()
    return branch if _BRANCH.match(branch) else ""


def ascii_lower(s: str) -> str:
    """`s` with ASCII letters lowercased, as ClickHouse `lower` does."""
    return s.translate(_ASCII_LOWER)


def in_line(tags: Sequence[str], row_session: str, line: ServeLine) -> bool:
    """Whether an automatic surface serves a row with `tags`, written in `row_session`,
    to a request on `line`. `in_line_sql` is its twin."""
    scope = fact_scope_of(tags)
    if scope == "session":
        return bool(line.lineage) and (
            ascii_lower(row_session) == line.lineage or LINEAGE_PREFIX + line.lineage in tags
        )
    if scope == "branch":
        return (
            bool(line.branch and line.repo)
            and REPO_PREFIX + line.repo in tags
            and BRANCH_PREFIX + line.branch in tags
        )
    if scope == "person":
        return bool(line.person) and PERSON_PREFIX + line.person in tags
    return True


def _array(tags: Sequence[str]) -> str:
    return "[" + ", ".join(f"'{t}'" for t in tags) + "]"


def in_line_sql(alias: str = "") -> str:
    """`in_line` as a ClickHouse predicate; `alias` is the table's with its dot ("m."), ""
    for none. Bound by `in_line_params`. A negated `hasAny` cannot use the `tags_skip`
    index, so it is one array scan per row the statement's key prefix already selects."""
    a = alias
    return (
        f"(NOT hasAny({a}tags, {_array(SCOPE_TAGS)})"
        f" OR (has({a}tags, 'scope:session') AND {{fs_lineage:String}} != ''"
        f" AND (lower({a}session_id) = {{fs_lineage:String}}"
        f" OR has({a}tags, {{fs_lineage_tag:String}})))"
        f" OR (NOT has({a}tags, 'scope:session') AND has({a}tags, 'scope:branch')"
        f" AND {{fs_branch:String}} != ''"
        f" AND has({a}tags, {{fs_repo_tag:String}}) AND has({a}tags, {{fs_branch_tag:String}}))"
        f" OR (NOT hasAny({a}tags, {_array(SCOPE_TAGS[:2])}) AND has({a}tags, 'scope:person')"
        f" AND {{fs_person:String}} != '' AND has({a}tags, {{fs_person_tag:String}})))"
    )


def in_line_params(line: ServeLine) -> dict[str, str]:
    """The parameters of `in_line_sql`. An empty value disables its term; a branch
    without a repository is none."""
    branch = line.branch if line.repo else ""
    return {
        "fs_lineage": line.lineage,
        "fs_lineage_tag": LINEAGE_PREFIX + line.lineage,
        "fs_repo_tag": REPO_PREFIX + line.repo,
        "fs_branch": branch,
        "fs_branch_tag": BRANCH_PREFIX + branch,
        "fs_person": line.person,
        "fs_person_tag": PERSON_PREFIX + line.person,
    }


# The surfaces that serve rows of several namespaces in one result (code lessons, the
# review brief, the profile) leave out every scoped row: a per-caller line would make one
# result differ by session.
SCOPED_SQL: Final = f"hasAny(tags, {_array(SCOPE_TAGS)})"

# memory.list's `applies` filter: the rows of one scope, by precedence. Positive `has`
# terms let the `tags_skip` index prune granules.
_APPLIES_SQL: Final[dict[str, str]] = {
    "session": "has(tags, 'scope:session')",
    "branch": "has(tags, 'scope:branch') AND NOT has(tags, 'scope:session')",
    "person": f"has(tags, 'scope:person') AND NOT hasAny(tags, {_array(SCOPE_TAGS[:2])})",
}


def applies_sql(value: str) -> str:
    """The predicate of memory.list's `applies` filter for `value`."""
    return f"({_APPLIES_SQL[value]})"
