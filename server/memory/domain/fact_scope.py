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

On the write side, a step that lets one row or fact retire, absorb, fold, deduplicate,
replace or refuse another compares only rows of one scope key (`scope_key`): an everywhere
fact is never absorbed by a session row, and a one-time override never disputes or
replaces the standing rule. `peers_for` keeps a peer read's rows of the write's key, and
`peer_sql` is its ClickHouse twin for the statements that carry their own `LIMIT`.
"""

from __future__ import annotations

import hashlib
import re
import string
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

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

# The prefixes of the tags a scope key reads (`scope_key`, `scope_tag_subset`).
SCOPE_TAG_PREFIXES: Final = ("scope:", PERSON_PREFIX, LINEAGE_PREFIX, REPO_PREFIX, BRANCH_PREFIX)
EVERYWHERE_KEY: Final = ("everywhere",)
# The number of schemas/migrations/211_scope_ending.sql. The pipeline stamps no scope tag
# until every replica runs it (`line_isolation.hold_scoped_until_fleet`): a build without
# the one-scope rules could fold an everywhere write into a scoped row.
SCOPE_MIGRATION: Final = 211
# How the extractor's context and the durability verifier mark a scoped memory or fact:
# outside any fence, so a stored body can neither forge nor hide it.
SCOPE_MARK: Final[dict[str, str]] = {
    "session": "[this session only] ",
    "branch": "[this branch only] ",
}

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


def scoped_sql(alias: str = "") -> str:
    """Whether a row is scoped, as a ClickHouse predicate (`is_scoped`)."""
    return f"hasAny({alias}tags, {_array(SCOPE_TAGS)})"


# The surfaces that serve rows of several namespaces in one result (code lessons, the
# review brief, the profile) leave out every scoped row: a per-caller line would make one
# result differ by session.
SCOPED_SQL: Final = scoped_sql()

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


def scope_tags(label: str, extra_tags: Iterable[str]) -> list[str]:
    """The scope tags of a captured fact the extractor labelled `label`, written with the
    capture's `extra_tags`: a branch fact needs the capture's `branch:` and `repo:` tags,
    and without them (the default branch, a detached HEAD, no repository) holds for the
    session. Any other label applies everywhere."""
    if label == "session":
        return ["scope:session"]
    if label != "branch":
        return []
    held = [str(t) for t in extra_tags]
    named = all(any(t.startswith(p) for t in held) for p in (BRANCH_PREFIX, REPO_PREFIX))
    return ["scope:branch"] if named else ["scope:session"]


def scope_mark(kind: str) -> str:
    """The mark of a session or branch memory (`SCOPE_MARK`), "" for any other."""
    return SCOPE_MARK.get(kind, "")


def _value_of(tags: Sequence[str], prefix: str) -> str | None:
    """The rest of the first tag with `prefix`; None when no tag has it."""
    return next((t[len(prefix) :] for t in tags if t.startswith(prefix)), None)


def scope_key(tags: Iterable[str], session: str) -> tuple[str, ...]:
    """Which rows a row with `tags`, written in `session`, is one scope with: its session
    lineage (its `lineage:` tag, else its session id as ClickHouse `lower` folds it), its
    repository and branch, its person, or everywhere. `scope_id_sql` is its twin."""
    held = [str(t) for t in tags]
    if "scope:session" in held:
        lineage = _value_of(held, LINEAGE_PREFIX)
        return ("session", ascii_lower(session) if lineage is None else lineage)
    if "scope:branch" in held:
        return (
            "branch",
            _value_of(held, REPO_PREFIX) or "",
            _value_of(held, BRANCH_PREFIX) or "",
        )
    if "scope:person" in held:
        return ("person", _value_of(held, PERSON_PREFIX) or "")
    return EVERYWHERE_KEY


def scope_id(tags: Iterable[str], session: str) -> str:
    """`scope_key` as one string, as `scope_id_sql` computes it."""
    return "|".join(scope_key(tags, session))


def scope_tag_subset(tags: Iterable[str]) -> list[str]:
    """The tags `scope_key` reads; `scope_tags_sql` is its twin."""
    return [t for t in map(str, tags) if t.startswith(SCOPE_TAG_PREFIXES)]


def one_scope(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two rows (`tags`, `session_id`) have one scope key."""
    return scope_key(a.get("tags") or (), str(a.get("session_id") or "")) == scope_key(
        b.get("tags") or (), str(b.get("session_id") or "")
    )


def peers_for[T: Mapping[str, Any]](rows: Iterable[T], write_key: tuple[str, ...]) -> list[T]:
    """The rows of `write_key`'s scope, judged by their `scope_tags` as `peer_sql` judges
    them. A row whose read carried no `scope_tags` is never a peer: its scope is unknown."""
    want = "|".join(write_key)
    return [
        r
        for r in rows
        if r.get("scope_tags") is not None
        and scope_id(r["scope_tags"], str(r.get("session_id") or "")) == want
    ]


def scope_tags_sql(alias: str = "") -> str:
    """`scope_tag_subset` over a row's tags, as a ClickHouse expression."""
    starts = " OR ".join(f"startsWith(t, '{p}')" for p in SCOPE_TAG_PREFIXES)
    return f"arrayFilter(t -> {starts}, {alias}tags)"


def _tag_rest_sql(alias: str, prefix: str) -> str:
    """The rest of a row's first tag with `prefix`; '' when none has it (`arrayFirst`)."""
    return f"substring(arrayFirst(t -> startsWith(t, '{prefix}'), {alias}tags), {len(prefix) + 1})"


def scope_id_sql(alias: str = "") -> str:
    """`scope_id` as a ClickHouse expression."""
    a = alias
    lineage = (
        f"if(arrayExists(t -> startsWith(t, '{LINEAGE_PREFIX}'), {a}tags),"
        f" {_tag_rest_sql(a, LINEAGE_PREFIX)}, lower({a}session_id))"
    )
    return (
        f"multiIf(has({a}tags, 'scope:session'), concat('session|', {lineage}),"
        f" has({a}tags, 'scope:branch'), concat('branch|', {_tag_rest_sql(a, REPO_PREFIX)},"
        f" '|', {_tag_rest_sql(a, BRANCH_PREFIX)}),"
        f" has({a}tags, 'scope:person'), concat('person|', {_tag_rest_sql(a, PERSON_PREFIX)}),"
        " 'everywhere')"
    )


def peer_sql(alias: str = "") -> str:
    """The rows of the write's scope key (`peer_params`), for a peer statement whose
    `LIMIT` must count only those."""
    return f"{scope_id_sql(alias)} = {{fs_write_id:String}}"


def peer_params(write_key: tuple[str, ...]) -> dict[str, str]:
    return {"fs_write_id": "|".join(write_key)}
