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

A `repo:` tag without `scope:branch` says where a row was learned. Those surfaces leave
out a row tagged only with repositories the request does not name (`same_repository`, and
`same_repository_sql`, its twin); a request that names none is served them all.

On the write side, a step that lets one row or fact retire, absorb, fold, deduplicate,
replace or refuse another compares only rows of one scope key (`scope_key`): an everywhere
fact is never absorbed by a session row, and a one-time override never disputes or
replaces the standing rule. `peers_for` keeps a peer read's rows of the write's key, and
`peer_sql` is its ClickHouse twin for the statements that carry their own `LIMIT`. A row
stands for a write of the same words only where the write would be served
(`covers_repositories`), and one said again in another repository is served in both
(`joined_repositories`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from server.core.ascii_case import ascii_lower
from server.core.errors import ScopeUnknownError, ValidationError
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.record_kinds import PRIVATE_TO

FactScope = Literal["everywhere", "session", "branch", "person"]
# What a direct save may be kept to (`said_tags`); "" is everywhere.
OnlyFor = Literal["", "session", "branch"]
# Why a search ranks a memory below the others: nobody decided it, it applies only to another
# session, branch or person, or it was learned only in other repositories.
RankReason = Literal["stage", "scope", "repository"]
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
SCOPE_TAG_PREFIXES: Final = (
    "scope:",
    PERSON_PREFIX,
    LINEAGE_PREFIX,
    REPO_PREFIX,
    BRANCH_PREFIX,
    PRIVATE_TO,
)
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
# What memory.set advises when a restatement that names no scope kept its row's.
KEPT_ADVISORY: Final = (
    "scope_kept: this text is stored for one session, branch or person and still applies "
    "only there; memory.apply_everywhere makes it apply everywhere."
)
# What memory.set advises when a restatement's `repo:` tag was left out of its row's.
EVERYWHERE_ADVISORY: Final = (
    "everywhere_kept: this text is stored with no `repo:` tag and still applies in every "
    "repository; memory.update with the tag in `tags` limits it to that one."
)
# What memory.set advises when it was left out because a person stands behind the row.
PROTECTED_ADVISORY: Final = (
    "repository_kept: a person pinned or verified this text, so it still applies only in the "
    "repositories it was stored for and this save's `repo:` tag was not added; a person can add "
    "it with memory.update and `tags`."
)
_UNUSABLE_BRANCH_TAG: Final = "`branch:` tag names main, master or no valid branch"
# What a save for a branch advises when it was kept for its session and has a `branch:` tag
# that names none: to add a tag would not help (`branch_advisory`).
BRANCH_UNUSABLE_ADVISORY: Final = (
    f"branch_unknown: this save's {_UNUSABLE_BRANCH_TAG}, so the memory is kept for this "
    "session only."
)
# The `loom.memory.drops` stage of a memory left off a request's line: a drop stage, not
# an LLM stage.
DROP_STAGE: Final = "fact_scope"

_BRANCH: Final = re.compile(r"^[a-z0-9._/+-]{1,200}$")
# The coding plugins send no branch on a checkout's default branch (`lib/line-of-work.mjs`),
# so a memory kept for it would reach no request. It is one of these unless the remote's HEAD
# names another, which the server cannot tell.
_DEFAULT_BRANCHES: Final = frozenset({"main", "master"})


@dataclass(frozen=True, slots=True)
class ServeLine:
    """The line of work a request serves; "" = the request named none."""

    lineage: str = ""
    repo: str = ""  # the 10 hex digits of the repository tag
    branch: str = ""
    person: str = ""  # the 16 hex digits of the session owner's person tag
    # When the branch's pull request merged: its rows written by then have ended. None =
    # not merged, or not known.
    branch_merged_at: datetime | None = None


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


def tag_value(tags: Iterable[str], prefix: str, default: str = "") -> str:
    """The rest of the first tag with `prefix`; `default` when no tag has it."""
    return next((t[len(prefix) :] for t in map(str, tags) if t.startswith(prefix)), default)


def private_to(tags: Iterable[str]) -> str:
    """The team a row with `tags` is a person's private note about; "" for any other row."""
    return tag_value(tags, PRIVATE_TO)


def wire_of(tags: Iterable[str]) -> tuple[FactScope, str]:
    """(scope, branch) as a read serves them: the branch of a branch row is its first
    `branch:` tag, as stored, that is a branch name in its normalized form
    (`normalize_branch`), "" for any other row and when no tag is. A write without
    `only_for` keeps its tags as sent, so a copied row's `branch:` tags are its writer's
    text: a read, and every label that quotes the branch, serves only a name whose line
    serves the row (`in_line` compares each stored tag exactly, so a line matches only a
    tag in that form)."""
    tags = [str(t) for t in tags]
    scope = fact_scope_of(tags)
    if scope != "branch":
        return scope, ""
    named = (t[len(BRANCH_PREFIX) :] for t in tags if t.startswith(BRANCH_PREFIX))
    return scope, next((b for b in named if _in_line_form(b)), "")


def _in_line_form(branch: str) -> bool:
    """Whether `branch` is a branch name as a line names one (`normalize_branch` keeps it
    as it is)."""
    return bool(branch) and normalize_branch(branch) == branch


def branch_tag(tags: Iterable[str]) -> str:
    """The `branch:` tag whose merge ends a branch row: the first whose branch is in a
    line's form, the one a read serves (`wire_of`) and a label quotes, else the first;
    "" for none. `branch_tag_sql` is its twin."""
    held = [t for t in map(str, tags) if t.startswith(BRANCH_PREFIX)]
    named = (t for t in held if _in_line_form(t[len(BRANCH_PREFIX) :]))
    return next(named, held[0] if held else "")


def branch_tag_sql(alias: str = "") -> str:
    """`branch_tag` as a ClickHouse expression. The pattern is `_BRANCH` with its length
    bound as a length test: a tag that matches is ASCII, so its length is its bytes."""
    a, prefix = alias, BRANCH_PREFIX
    first = f"arrayFirst(t -> startsWith(t, '{prefix}'), {a}tags)"
    named = (
        f"arrayFirst(t -> length(t) <= {len(prefix) + 200}"
        f" AND match(t, '^{prefix}[a-z0-9._/+-]+$'), {a}tags)"
    )
    return f"if({named} != '', {named}, {first})"


def kept_tags(tags: Sequence[str]) -> list[str]:
    """`tags` without what scopes the row (its scope tags and person tag): an apply
    everywhere keeps the provenance (`branch:`, `lineage:`, `repo:`)."""
    return [t for t in tags if t not in SCOPE_TAGS and not t.startswith(PERSON_PREFIX)]


def normalize_branch(raw: object) -> str:
    """A branch name as a line names it: trimmed and lowercased, "" when it does not fit
    `[a-z0-9._/+-]{1,200}`."""
    branch = str(raw or "").strip().lower()
    return branch if _BRANCH.match(branch) else ""


def tagged_branch(tags: Iterable[str]) -> str:
    """The branch a save's own `branch:` tag names, "" for none and for a default branch."""
    branch = normalize_branch(tag_value(tags, BRANCH_PREFIX))
    return "" if branch in _DEFAULT_BRANCHES else branch


def in_line(
    tags: Sequence[str], row_session: str, line: ServeLine, *, created_at: datetime | None = None
) -> bool:
    """Whether an automatic surface serves a row with `tags`, written in `row_session` at
    `created_at` (None = not known), to a request on `line`. A branch row written by the
    time its branch merged has ended. `in_line_sql` is its twin."""
    scope = fact_scope_of(tags)
    if scope == "session":
        return bool(line.lineage) and (
            ascii_lower(row_session) == line.lineage or LINEAGE_PREFIX + line.lineage in tags
        )
    if scope == "branch":
        merged = line.branch_merged_at
        return (
            bool(line.branch and line.repo)
            and REPO_PREFIX + line.repo in tags
            and BRANCH_PREFIX + line.branch in tags
            and not (merged and created_at and created_at <= merged)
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
        f" AND has({a}tags, {{fs_repo_tag:String}}) AND has({a}tags, {{fs_branch_tag:String}})"
        f" AND {a}created_at > {{fs_merged_at:DateTime}})"
        f" OR (NOT hasAny({a}tags, {_array(SCOPE_TAGS[:2])}) AND has({a}tags, 'scope:person')"
        f" AND {{fs_person:String}} != '' AND has({a}tags, {{fs_person_tag:String}})))"
    )


# What `fs_merged_at` holds for a branch that has not merged: every row is after it.
_NEVER_MERGED: Final = datetime(1970, 1, 1)


def in_line_params(line: ServeLine) -> dict[str, Any]:
    """The parameters of `in_line_sql`. An empty value disables its term; a branch
    without a repository is none."""
    branch = line.branch if line.repo else ""
    return {
        "fs_lineage": line.lineage,
        "fs_lineage_tag": LINEAGE_PREFIX + line.lineage,
        "fs_repo_tag": REPO_PREFIX + line.repo,
        "fs_branch": branch,
        "fs_branch_tag": BRANCH_PREFIX + branch,
        "fs_merged_at": line.branch_merged_at or _NEVER_MERGED,
        "fs_person": line.person,
        "fs_person_tag": PERSON_PREFIX + line.person,
    }


def _repo_tags(tags: Iterable[str]) -> set[str]:
    return {t for t in map(str, tags) if t.startswith(REPO_PREFIX)}


def same_repository(tags: Iterable[str], repo_tags: Collection[str]) -> bool:
    """Whether an automatic surface serves a row with `tags` to a request from the
    repositories `repo_tags` (`repo:<id>`; none = the request named none, and every row is
    served): it has no `repo:` tag, or one of them. `same_repository_sql` is its twin."""
    held = _repo_tags(tags)
    return not repo_tags or not held or not held.isdisjoint(repo_tags)


def same_repository_sql(alias: str = "") -> str:
    """`same_repository` as a ClickHouse predicate, on the bound `repo_tags`."""
    return (
        "(empty({repo_tags:Array(String)})"
        f" OR NOT arrayExists(t -> startsWith(t, '{REPO_PREFIX}'), {alias}tags)"
        f" OR hasAny({alias}tags, {{repo_tags:Array(String)}}))"
    )


SAME_REPOSITORY_SQL: Final = same_repository_sql()


# The tags by which a search asks for the memories each reason ranks lower.
_ASKS_FOR: Final[Mapping[RankReason, tuple[str, ...]]] = {
    "stage": (PROPOSED_TAG,),
    "scope": ("scope:", PERSON_PREFIX, LINEAGE_PREFIX, BRANCH_PREFIX),
    "repository": (REPO_PREFIX,),
}


def rank_reasons(tags: Collection[str], *, include_scoped: bool = False) -> frozenset[RankReason]:
    """Why a search with `tags` ranks a memory lower: each `RankReason` but those whose
    memories it asks for, by a tag of theirs or, for scoped ones, `include_scoped`."""
    asked = {r for r, prefixes in _ASKS_FOR.items() if any(t.startswith(prefixes) for t in tags)}
    if include_scoped:
        asked.add("scope")
    return frozenset(_ASKS_FOR.keys() - asked)


def covers_repositories(kept: Iterable[str], written: Iterable[str]) -> bool:
    """Whether a row with `kept` tags is served in every repository one with `written` tags
    would be, so that a write of the same words may fold into it: it has no `repo:` tag, or
    each one the write has. A write with none applies everywhere, which no tagged row does."""
    held, said = _repo_tags(kept), _repo_tags(written)
    return not held or (bool(said) and said <= held)


def adds_repository(tags: Iterable[str], stored: Iterable[str]) -> bool:
    """Whether a restatement with `tags` names a repository its row, with `stored` tags, is
    not served in (`joined_repositories` then adds it)."""
    said, held = list(tags), list(stored)
    return (
        bool(_repo_tags(said))
        and not is_scoped([*said, *held])
        and not covers_repositories(held, said)
    )


def joined_repositories(
    tags: Iterable[str], stored: Iterable[str], *, protected: bool = False
) -> list[str]:
    """`tags` of a restatement of a row with `stored` tags, neither of them scoped: one that
    names a repository leaves the row served wherever it was, so it keeps the row's `repo:`
    tags beside its own, and has none when the row has none. Over a row a person stands
    behind, on a call not their own (`protected`: `protection_gate.holds`), it has the row's
    alone."""
    said, held = list(tags), list(stored)
    if not (protected or _repo_tags(said)) or is_scoped([*said, *held]):
        return said
    repos = _repo_tags(held)
    if protected or not repos:
        said = [t for t in said if t in repos or not t.startswith(REPO_PREFIX)]
    return list(dict.fromkeys([*said, *(t for t in held if t in repos)]))


def scoped_sql(alias: str = "") -> str:
    """Whether a row is scoped, as a ClickHouse predicate (`is_scoped`)."""
    return f"hasAny({alias}tags, {_array(SCOPE_TAGS)})"


# The surfaces that serve rows of several namespaces in one result (code lessons, the
# review brief, the profile) leave out every scoped row: a per-caller line would make one
# result differ by session.
SCOPED_SQL: Final = scoped_sql()


def _tag_rest_sql(alias: str, prefix: str) -> str:
    """The rest of a row's first tag with `prefix`; '' when none has it (`arrayFirst`)."""
    return f"substring(arrayFirst(t -> startsWith(t, '{prefix}'), {alias}tags), {len(prefix) + 1})"


def lineage_sql(alias: str = "") -> str:
    """`lineage_of` as a ClickHouse expression."""
    a = alias
    return (
        f"if(arrayExists(t -> startsWith(t, '{LINEAGE_PREFIX}'), {a}tags),"
        f" {_tag_rest_sql(a, LINEAGE_PREFIX)}, lower({a}session_id))"
    )


# memory.list's `applies` filter: the rows of one scope, by precedence. Positive `has`
# terms let the `tags_skip` index prune granules. `ended` takes the session lineages that
# ended (`fs_ended_lineages`) and the merged branches as (repo tag, branch tag, merged at)
# (`fs_merged`), both resolved before the list reads; a branch row matches by the tag its
# merge is read for (`branch_tag_sql`).
_APPLIES_SQL: Final[dict[str, str]] = {
    "session": "has(tags, 'scope:session')",
    "branch": "has(tags, 'scope:branch') AND NOT has(tags, 'scope:session')",
    "person": f"has(tags, 'scope:person') AND NOT hasAny(tags, {_array(SCOPE_TAGS[:2])})",
    "ended": (
        f"(has(tags, 'scope:session') AND {lineage_sql()} IN {{fs_ended_lineages:Array(String)}})"
        " OR (has(tags, 'scope:branch') AND NOT has(tags, 'scope:session')"
        f" AND arrayExists(m -> has(tags, m.1) AND {branch_tag_sql()} = m.2"
        " AND created_at <= m.3, {fs_merged:Array(Tuple(String, String, DateTime))}))"
    ),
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


def _missing_of_branch(tags: Sequence[str], branch: str, repo: str) -> tuple[str, str]:
    """What a save with `tags` for a branch lacks of its `branch` and `repo`, and how its tags
    name it: a tag it has that names none is to correct, not to add."""
    branch_tag, repo_tags = tag_value(tags, BRANCH_PREFIX), _repo_tags(tags)
    if not (branch or repo or branch_tag or repo_tags):
        return "branch and repository", "add the tags `branch:<name>` and `repo:<id>`"
    lacks, steps = [], []
    if not branch:
        lacks.append("branch")
        steps.append(
            f"its {_UNUSABLE_BRANCH_TAG}. Name another"
            if branch_tag
            else "add the tag `branch:<name>`"
        )
    if not repo:
        lacks.append("repository")
        steps.append(
            "send one `repo:<id>` tag, whose id is 10 hex digits"
            if repo_tags
            else "add the tag `repo:<id>`"
        )
    return " and ".join(lacks), " and ".join(steps)


def said_tags(
    tags: Iterable[str],
    *,
    stage: str,
    only_for: str,
    session: str,
    lineage: str,
    branch: str,
    repo: str,
    memory_key: str,
) -> list[str]:
    """`tags` with what a direct save's `stage` and `only_for` say. `session` is the
    session the save names, `lineage` and `branch` are the request's as `request_repo` parses
    them, and `repo` is the save's (`request_repo.repo_of_save`), "" for what is not named. A
    save for a branch the request does not name takes the one its own `branch:` tag names
    (`tagged_branch`), and with no branch or repository it is kept for the session, as a
    captured branch fact is (`scope_tags`). A branch save keeps no other `repo:` tag:
    `in_line` serves a branch row in every repository its tags name. Refuses an `only_for` the
    call names no line for, and one that a scope tag in `tags` contradicts; the refusal names
    `memory_key`, the entry of a batch it is about."""
    said = [t for t in tags if stage != "decided" or t != PROPOSED_TAG]
    if stage == "undecided":
        said.append(PROPOSED_TAG)
    if not only_for:
        return list(dict.fromkeys(said))

    def unnamed(what: str) -> ScopeUnknownError:
        return ScopeUnknownError(
            f"This call names no {what}", field="only_for", memory_key=memory_key
        )

    branch = branch or tagged_branch(said)
    if only_for == "branch" and branch and repo:
        line = ["scope:branch", BRANCH_PREFIX + branch, REPO_PREFIX + repo]
        read = ("scope:", BRANCH_PREFIX)
        # Dropped, not refused: MCP adds the tag of the namespace's repository to a save, and
        # a `branch:` tag may spell this branch in capitals.
        said = [t for t in said if not t.startswith(REPO_PREFIX) and tagged_branch((t,)) != branch]
    elif only_for == "branch" and "scope:branch" in said:
        what, step = _missing_of_branch(said, branch, repo)
        raise unnamed(f"{what}: {step}.")
    elif lineage or session:
        line = ["scope:session", LINEAGE_PREFIX + (lineage or ascii_lower(session))]
        read = ("scope:", LINEAGE_PREFIX)
    elif only_for == "session":
        raise unnamed("session: pass session_id, and do not save it without only_for.")
    else:
        what, step = _missing_of_branch(said, branch, repo)
        lacks = f"{what}: {step}"
        if not (branch or repo):
            lacks = f"{what}, and no session. {step[0].upper()}{step[1:]}"
        raise unnamed(f"{lacks}, or pass session_id. Do not save it without only_for.")
    if other := next((t for t in said if t.startswith(read) and t not in line), ""):
        raise ValidationError(
            f"only_for={only_for!r} and the tag {other!r} name different scopes: send one.",
            field="only_for",
            memory_key=memory_key,
        )
    return list(dict.fromkeys([*line, *said]))


def restated_tags(
    tags: Iterable[str], stored: Sequence[str], *, protected: bool = False
) -> list[str]:
    """`tags` of a restatement of a row with `stored` tags. One that names no scope keeps
    the row's, which only memory.apply_everywhere lifts: the same words said again do not
    turn a one-off instruction into a rule. Its own `repo:`, `branch:` and `lineage:` tags
    go: `in_line` serves a row on any line its tags name, so one would widen the scope. An
    unscoped row keeps its repositories (`joined_repositories`)."""
    said = list(tags)
    if is_scoped(said) or not is_scoped(stored):
        return joined_repositories(said, stored, protected=protected)
    plain = (t for t in said if not t.startswith(SCOPE_TAG_PREFIXES))
    return list(dict.fromkeys([*scope_tag_subset(stored), *plain]))


def without_fallback(tags: Sequence[str], stored: Iterable[str]) -> list[str]:
    """`tags` of a save for a branch that was kept for its session, said again over a row with
    `stored` tags: over one kept for a branch the save names no scope, so the row keeps its
    own (`restated_tags`)."""
    return kept_tags(tags) if fact_scope_of(stored) == "branch" else list(tags)


def branch_advisory(tags: Sequence[str], branch: str, repo: str) -> str:
    """What a save with `tags` for a branch advises when it is kept for its session; `branch`
    and `repo` as `said_tags` takes them."""
    branch = branch or tagged_branch(tags)
    if not branch and tag_value(tags, BRANCH_PREFIX):
        return BRANCH_UNUSABLE_ADVISORY
    what, step = _missing_of_branch(tags, branch, repo)
    return (
        f"branch_unknown: this call names no {what}, so the memory is kept for this session "
        f"only. To keep it for a branch, save it again and {step}."
    )


def kept_advisory(tags: Iterable[str], kept: Iterable[str]) -> str:
    """What memory.set advises when a restatement sent with `tags` is stored with `kept`
    (`restated_tags`): "" when every repository it names is stored."""
    kept = list(kept)
    if is_scoped(kept):
        return KEPT_ADVISORY
    repos = _repo_tags(kept)
    if _repo_tags(tags) <= repos:
        return ""
    return PROTECTED_ADVISORY if repos else EVERYWHERE_ADVISORY


def scope_mark(kind: str) -> str:
    """The mark of a session or branch memory (`SCOPE_MARK`), "" for any other."""
    return SCOPE_MARK.get(kind, "")


def lineage_of(tags: Iterable[str], session: str) -> str:
    """The session lineage of a row with `tags` written in `session`: its `lineage:` tag,
    else its session id as ClickHouse `lower` folds it. `lineage_sql` is its twin."""
    return tag_value(tags, LINEAGE_PREFIX, ascii_lower(session))


def scope_key(tags: Iterable[str], session: str) -> tuple[str, ...]:
    """Which rows a row with `tags`, written in `session`, is one scope with: its session
    lineage (its `lineage:` tag, else its session id as ClickHouse `lower` folds it), its
    repository and branch, its person, or everywhere; a private note's ends with the tag
    that names its team. `scope_id_sql` is its twin."""
    held = [str(t) for t in tags]
    private = [t for t in held if t.startswith(PRIVATE_TO)][:1]
    if "scope:session" in held:
        return ("session", lineage_of(held, session), *private)
    if "scope:branch" in held:
        repo, branch = tag_value(held, REPO_PREFIX), tag_value(held, BRANCH_PREFIX)
        return ("branch", repo, branch, *private)
    if "scope:person" in held:
        return ("person", tag_value(held, PERSON_PREFIX), *private)
    return (*EVERYWHERE_KEY, *private)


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


def scope_id_sql(alias: str = "") -> str:
    """`scope_id` as a ClickHouse expression."""
    a = alias
    private = f"arrayFirst(t -> startsWith(t, '{PRIVATE_TO}'), {a}tags)"
    return (
        f"concat(multiIf(has({a}tags, 'scope:session'), concat('session|', {lineage_sql(a)}),"
        f" has({a}tags, 'scope:branch'), concat('branch|', {_tag_rest_sql(a, REPO_PREFIX)},"
        f" '|', {_tag_rest_sql(a, BRANCH_PREFIX)}),"
        f" has({a}tags, 'scope:person'), concat('person|', {_tag_rest_sql(a, PERSON_PREFIX)}),"
        f" 'everywhere'), if({private} = '', '', concat('|', {private})))"
    )


def peer_sql(alias: str = "") -> str:
    """The rows of the write's scope key (`peer_params`), for a peer statement whose
    `LIMIT` must count only those."""
    return f"{scope_id_sql(alias)} = {{fs_write_id:String}}"


def peer_params(write_key: tuple[str, ...]) -> dict[str, str]:
    return {"fs_write_id": "|".join(write_key)}
