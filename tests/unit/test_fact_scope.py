"""Where a memory applies (`fact_scope`): the scope its tags give it, whether a request's
line of work is inside it (`in_line`), and the ClickHouse twins of both, checked on the
same rows."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ScopeUnknownError, ValidationError
from server.memory.domain import fact_scope
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.pack_rule import PackRule
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

REPO = "0123456789"
MINE = "aaaaaaaaaaaaaaaa"
THEIRS = "bbbbbbbbbbbbbbbb"
BRANCH_TAGS = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]

# (key, tags, session_id): one row per case the predicate tells apart.
ROWS: list[tuple[str, list[str], str]] = [
    ("everywhere", [], "-"),
    ("session_own", ["scope:session"], "S-ABC"),
    ("session_lineage_tag", ["scope:session", "lineage:s-abc"], "s-later"),
    ("session_other", ["scope:session"], "s-other"),
    ("branch_on", BRANCH_TAGS, "s-other"),
    ("branch_on_after_merge", BRANCH_TAGS, "s-other"),
    ("branch_other_repo", ["scope:branch", "branch:feat/x", "repo:9999999999"], "s-abc"),
    ("branch_other_branch", ["scope:branch", "branch:feat/y", f"repo:{REPO}"], "s-abc"),
    ("branch_without_tags", ["scope:branch"], "s-abc"),
    ("person_mine", ["scope:person", f"person:{MINE}"], "-"),
    ("person_theirs", ["scope:person", f"person:{THEIRS}"], "-"),
    # Session wins over branch, branch over person.
    ("session_over_branch", ["scope:session", *BRANCH_TAGS], "s-other"),
    ("branch_over_person", ["scope:branch", "scope:person", f"person:{MINE}"], "s-abc"),
    # Tags are matched as stored.
    ("upper_case_tag", ["Scope:Session"], "s-other"),
]

# When each row was written: every row on the 1st, but one branch row after its branch
# merged on the 5th.
WRITTEN: dict[str, datetime] = {"branch_on_after_merge": datetime(2026, 12, 10, 9, 0)}
FIRST = datetime(2026, 12, 1, 9, 0)
MERGED = datetime(2026, 12, 5, 9, 0)

LINES: dict[str, ServeLine] = {
    "none": ServeLine(),
    "full": ServeLine(lineage="s-abc", repo=REPO, branch="feat/x", person=MINE),
    # The branch merged: its rows written by then have ended.
    "merged": ServeLine(
        lineage="s-abc", repo=REPO, branch="feat/x", person=MINE, branch_merged_at=MERGED
    ),
    # A branch with no repository names no branch.
    "branch_without_repo": ServeLine(lineage="s-xyz", branch="feat/x"),
    "theirs": ServeLine(person=THEIRS),
}

# The rows each line serves.
SERVED: dict[str, set[str]] = {
    "none": {"everywhere", "upper_case_tag"},
    "full": {
        "everywhere",
        "session_own",
        "session_lineage_tag",
        "branch_on",
        "branch_on_after_merge",
        "person_mine",
        "upper_case_tag",
    },
    "merged": {
        "everywhere",
        "session_own",
        "session_lineage_tag",
        "branch_on_after_merge",
        "person_mine",
        "upper_case_tag",
    },
    "branch_without_repo": {"everywhere", "upper_case_tag"},
    "theirs": {"everywhere", "person_theirs", "upper_case_tag"},
}


@pytest.mark.parametrize("line", LINES)
def test_in_line_truth_table(line: str) -> None:
    served = {
        key
        for key, tags, session in ROWS
        if fact_scope.in_line(tags, session, LINES[line], created_at=WRITTEN.get(key, FIRST))
    }
    assert served == SERVED[line]


def test_merged_branch_term() -> None:
    line = LINES["merged"]
    # A row written at the merge has ended; one whose time is not known is served.
    assert not fact_scope.in_line(BRANCH_TAGS, "-", line, created_at=MERGED)
    assert fact_scope.in_line(BRANCH_TAGS, "-", line)
    assert fact_scope.in_line_params(line)["fs_merged_at"] == MERGED
    # A branch that has not merged: every row is after the epoch.
    assert fact_scope.in_line_params(LINES["full"])["fs_merged_at"] == datetime(1970, 1, 1)


def test_scope_of_by_precedence() -> None:
    assert fact_scope.fact_scope_of([]) == "everywhere"
    assert fact_scope.fact_scope_of(["scope:person", "scope:session"]) == "session"
    assert fact_scope.fact_scope_of(["scope:person", "scope:branch"]) == "branch"
    assert fact_scope.fact_scope_of(["x", "scope:person"]) == "person"
    assert fact_scope.fact_scope_of(["scope:Session"]) == "everywhere"
    assert fact_scope.wire_of(BRANCH_TAGS) == ("branch", "feat/x")
    # The branch rides only on a branch row.
    assert fact_scope.wire_of(["scope:session", "branch:feat/x"]) == ("session", "")
    assert fact_scope.wire_of(["branch:feat/x"]) == ("everywhere", "")
    # A tag no line names (a line names its branch normalized) is served as no branch.
    for tag in ("branch:Feat/X", "branch: feat/x", "branch:fix/#12"):
        assert fact_scope.wire_of(["scope:branch", tag]) == ("branch", "")


@pytest.mark.parametrize(
    ("first", "second", "served"),
    [
        # A tag no line names, then one a line names: the second is served.
        ("branch:Feat/X", "branch:feat/x", "feat/x"),
        ("branch:", "branch:feat/x", "feat/x"),
        # Two a line names: the first is served, and the line it names serves the row.
        ("branch:feat/x", "branch:feat/y", "feat/x"),
        ("branch:feat/y", "branch:feat/x", "feat/y"),
        # Neither: no branch is served.
        ("branch:Feat/X", "branch:fix/#12", ""),
    ],
)
def test_the_served_branch_is_a_tag_whose_line_serves_the_row(
    first: str, second: str, served: str
) -> None:
    """`wire_of` serves the first `branch:` tag in a line's form, whatever its place among
    the row's tags, so the branch a read and its label name is always one whose line
    `in_line` serves the row on. The row ends by that tag's merge (`branch_tag`), and by
    its first tag's when none is in that form."""
    tags = ["scope:branch", first, second, f"repo:{REPO}"]
    assert fact_scope.wire_of(tags) == ("branch", served)
    assert fact_scope.branch_tag(tags) == (f"branch:{served}" if served else first)
    # The lines a request can name for these tags: each one's branch, normalized.
    named = {fact_scope.normalize_branch(t.removeprefix("branch:")) for t in (first, second)}
    serving = {
        b for b in named - {""} if fact_scope.in_line(tags, "-", ServeLine(repo=REPO, branch=b))
    }
    assert (served in serving) if served else not serving


def test_kept_tags() -> None:
    tags = ["topic", "scope:session", "lineage:s-abc", *BRANCH_TAGS, "scope:person", "person:ab"]
    assert fact_scope.kept_tags(tags) == ["topic", "lineage:s-abc", "branch:feat/x", f"repo:{REPO}"]
    assert not fact_scope.is_scoped(fact_scope.kept_tags(tags))


@pytest.mark.parametrize(
    ("raw", "branch"),
    [
        ("feat/x", "feat/x"),
        ("  Feat/X ", "feat/x"),
        ("release-1.2+fix_3", "release-1.2+fix_3"),
        ("a" * 200, "a" * 200),
        ("a" * 201, ""),
        ("feat x", ""),
        ("feat~1", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_branch(raw: object, branch: str) -> None:
    assert fact_scope.normalize_branch(raw) == branch


def test_person_tag_is_org_salted() -> None:
    tag = fact_scope.person_tag("acme", "human:Dana@example.com")
    assert tag.startswith("person:") and len(tag) == len("person:") + 16
    assert tag == fact_scope.person_tag("acme", "human:dana@example.com")
    assert tag != fact_scope.person_tag("other-org", "human:dana@example.com")
    assert "dana" not in tag


def test_in_line_params_leave_out_a_branch_without_a_repository() -> None:
    params = fact_scope.in_line_params(LINES["branch_without_repo"])
    assert (params["fs_branch"], params["fs_branch_tag"]) == ("", "branch:")
    full = fact_scope.in_line_params(LINES["full"])
    assert full["fs_branch_tag"] == "branch:feat/x" and full["fs_repo_tag"] == f"repo:{REPO}"


def _rows_sql(rows: list[tuple[str, list[str], str]] = ROWS) -> list[str]:
    def literal(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        return "'" + str(v) + "'"

    values = ", ".join(
        f"({literal(k)}, {literal(t)}, {literal(s)}, {literal(WRITTEN.get(k, FIRST))})"
        for k, t, s in rows
    )
    return [
        ddl("memory"),
        f"INSERT INTO loom.memory (memory_key, tags, session_id, created_at) VALUES {values}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("line", LINES)
def test_sql_twin_matches(line: str) -> None:
    rows = run(
        _rows_sql(),
        f"SELECT memory_key FROM loom.memory AS m WHERE {fact_scope.in_line_sql('m.')}",
        fact_scope.in_line_params(LINES[line]),
    )
    assert {r["memory_key"] for r in rows} == SERVED[line]


UPSTREAM = "repo:1111111111"

# The rows left out for a request that names no repository, for a checkout of `REPO`, and
# for one that also answers to `UPSTREAM`.
LEFT_OUT: dict[tuple[str, ...], set[str]] = {
    (): set(),
    (f"repo:{REPO}",): {"branch_other_repo", "learned_upstream"},
    (f"repo:{REPO}", UPSTREAM): {"branch_other_repo"},
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("repo_tags", LEFT_OUT)
def test_same_repository_and_its_sql_twin(repo_tags: tuple[str, ...]) -> None:
    """A row with no `repo:` tag applies in every repository, one tagged with several in
    each of them, and a request that names none is served every row."""
    rows = [
        *ROWS,
        ("learned_upstream", [UPSTREAM], "-"),
        ("learned_in_both", [UPSTREAM, f"repo:{REPO}"], "-"),
    ]
    want = {k for k, _, _ in rows} - LEFT_OUT[repo_tags]
    assert {k for k, t, _ in rows if fact_scope.same_repository(t, repo_tags)} == want
    got = run(
        _rows_sql(rows),
        f"SELECT memory_key FROM loom.memory AS m WHERE {fact_scope.same_repository_sql('m.')}",
        {"repo_tags": list(repo_tags)},
    )
    assert {r["memory_key"] for r in got} == want


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_packs_rule_and_its_sql_twin() -> None:
    """A pack serves what is on its line, of its repositories and decided."""
    rows = [
        *ROWS,
        ("learned_upstream", [UPSTREAM], "-"),
        ("undecided", ["decision:proposed"], "-"),
        ("undecided_here", ["decision:proposed", *BRANCH_TAGS], "-"),
    ]
    rule = PackRule(LINES["merged"], (f"repo:{REPO}",))
    served = {
        key
        for key, tags, session in rows
        if rule.serves(
            SimpleNamespace(
                memory_type="semantic",
                tags=tags,
                session_id=session,
                created_at=WRITTEN.get(key, FIRST),
            )
        )
    }
    assert served == SERVED["merged"]
    params: dict[str, Any] = {}
    sql = f"SELECT memory_key FROM loom.memory WHERE {rule.sql(params)}"
    assert {r["memory_key"] for r in run(_rows_sql(rows), sql, params)} == served


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_applies_ended_sql_twin() -> None:
    """`applies="ended"` lists the session rows of the lineages that ended and the branch
    rows written by the time their branch merged."""
    ended = ["s-abc", "s-other"]
    merged = [(f"repo:{REPO}", "branch:feat/x", MERGED)]
    rows = run(
        _rows_sql(),
        f"SELECT memory_key, {fact_scope.applies_sql('ended')} AS ended FROM loom.memory",
        {"fs_ended_lineages": ended, "fs_merged": merged},
    )

    def want(tags: list[str], session: str, written: datetime) -> bool:
        scope = fact_scope.fact_scope_of(tags)
        if scope == "session":
            return fact_scope.lineage_of(tags, session) in ended
        if scope == "branch":
            ends_by = fact_scope.branch_tag(tags)
            return any(r in tags and b == ends_by and written <= at for r, b, at in merged)
        return False

    got = {r["memory_key"]: bool(r["ended"]) for r in rows}
    assert got == {k: want(t, s, WRITTEN.get(k, FIRST)) for k, t, s in ROWS}
    assert got["branch_on"] and not got["branch_on_after_merge"]
    assert got["session_own"] and got["session_lineage_tag"] and got["session_over_branch"]


# Rows whose `branch:` tags name more than one branch, or none in a line's form.
TWO_BRANCH_TAGS: list[tuple[str, list[str], str]] = [
    ("unnormalized_first", ["scope:branch", "branch:Feat/X", "branch:feat/y", f"repo:{REPO}"], "-"),
    ("empty_first", ["scope:branch", "branch:", "branch:feat/y", f"repo:{REPO}"], "-"),
    ("both_named", ["scope:branch", "branch:feat/x", "branch:feat/y", f"repo:{REPO}"], "-"),
    ("neither_named", ["scope:branch", "branch:Feat/X", "branch:fix/#12", f"repo:{REPO}"], "-"),
    ("too_long_first", ["scope:branch", "branch:" + "a" * 201, "branch:feat/y"], "-"),
    ("longest_named", ["scope:branch", "branch:" + "a" * 200, "branch:feat/y"], "-"),
    ("no_branch_tag", ["scope:branch", f"repo:{REPO}"], "-"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_branch_tag_sql_twin() -> None:
    """The statements that read which branch's merge ends a row read the tag `branch_tag`
    names, for a row with two `branch:` tags too. Fails when the statement takes the
    first tag, or matches a tag the Python form does not hold in a line's form."""
    rows = [*ROWS, *TWO_BRANCH_TAGS]
    got = run(
        _rows_sql(rows), f"SELECT memory_key, {fact_scope.branch_tag_sql()} AS tag FROM loom.memory"
    )
    assert {r["memory_key"]: r["tag"] for r in got} == {
        k: fact_scope.branch_tag(t) for k, t, _ in rows
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("merged_tag", "ended"), [("branch:feat/y", True), ("branch:Feat/X", False)]
)
def test_applies_ended_matches_a_row_by_the_tag_its_label_quotes(
    merged_tag: str, ended: bool
) -> None:
    """A branch row tagged `branch:Feat/X` and then `branch:feat/y` is labelled
    `feat/y`'s, so `applies="ended"` lists it once `feat/y` merged, and not for a merge
    read for its first tag. Fails when the filter matches any of the row's tags."""
    rows = run(
        _rows_sql(TWO_BRANCH_TAGS[:1]),
        f"SELECT {fact_scope.applies_sql('ended')} AS ended FROM loom.memory",
        {"fs_ended_lineages": [], "fs_merged": [(f"repo:{REPO}", merged_tag, MERGED)]},
    )
    assert [bool(r["ended"]) for r in rows] == [ended]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_applies_and_scoped_sql_twins() -> None:
    sql = ", ".join(
        [
            "memory_key",
            f"{fact_scope.SCOPED_SQL} AS scoped",
            *(f"{fact_scope.applies_sql(v)} AS {v}" for v in ("session", "branch", "person")),
        ]
    )
    rows = run(_rows_sql(), f"SELECT {sql} FROM loom.memory")
    for r in rows:
        tags = next(t for k, t, _ in ROWS if k == r["memory_key"])
        assert bool(r["scoped"]) == fact_scope.is_scoped(tags)
        for value in ("session", "branch", "person"):
            assert bool(r[value]) == (fact_scope.fact_scope_of(tags) == value), r


def test_scope_tags_branch_without_branch_tag_is_session() -> None:
    """A branch fact needs the capture's branch and repository; without them (the default
    branch, a detached HEAD) it holds for the session."""
    line = ["branch:feat/x", f"repo:{REPO}", "lineage:abc"]
    assert fact_scope.scope_tags("branch", line) == ["scope:branch"]
    assert fact_scope.scope_tags("branch", [f"repo:{REPO}"]) == ["scope:session"]
    assert fact_scope.scope_tags("branch", ["branch:feat/x"]) == ["scope:session"]
    assert fact_scope.scope_tags("session", line) == ["scope:session"]
    assert fact_scope.scope_tags("", line) == fact_scope.scope_tags("everywhere", line) == []


SAVE_LINE = {
    "session": "",
    "lineage": "s-abc",
    "branch": "feat/x",
    "repo": REPO,
    "memory_key": "k",
}
NO_LINE = {**SAVE_LINE, "lineage": "", "branch": "", "repo": ""}


@pytest.mark.parametrize(
    ("tags", "say", "expected"),
    [
        (["a", "a"], {}, ["a"]),
        (["a"], {"stage": "undecided"}, ["a", PROPOSED_TAG]),
        ([PROPOSED_TAG], {"stage": "undecided"}, [PROPOSED_TAG]),
        (["a", PROPOSED_TAG], {"stage": "decided"}, ["a"]),
        (["a"], {"only_for": "session"}, ["scope:session", "lineage:s-abc", "a"]),
        (["a"], {"only_for": "branch"}, [*BRANCH_TAGS, "a"]),
        # A caller that sent the tags itself gets each once.
        (["a", *BRANCH_TAGS], {"only_for": "branch"}, [*BRANCH_TAGS, "a"]),
        # The request's repository, not the one MCP adds: a row naming both would apply on
        # the branch of that name in each.
        (["a", "repo:9999999999"], {"only_for": "branch"}, [*BRANCH_TAGS, "a"]),
        # A tag the scope does not read stays: a branch says where a session memory was said.
        (
            ["branch:feat/y"],
            {"only_for": "session"},
            ["scope:session", "lineage:s-abc", "branch:feat/y"],
        ),
        (
            ["a"],
            {"stage": "undecided", "only_for": "session"},
            ["scope:session", "lineage:s-abc", "a", PROPOSED_TAG],
        ),
        # The branch the request names, as git spells it.
        (["branch:Feat/X", "a"], {"only_for": "branch"}, [*BRANCH_TAGS, "a"]),
    ],
)
def test_said_tags(tags: list[str], say: dict[str, str], expected: list[str]) -> None:
    said = fact_scope.said_tags(tags, **{"stage": "", "only_for": "", **say}, **SAVE_LINE)
    assert said == expected
    if only_for := say.get("only_for"):
        own = ServeLine(lineage="s-abc", repo=REPO, branch="feat/x")
        others = [
            ServeLine(lineage="s-xyz", repo=REPO, branch="feat/y"),
            ServeLine(lineage="s-xyz", repo="9999999999", branch="feat/x"),
        ]
        assert fact_scope.fact_scope_of(said) == only_for
        assert fact_scope.in_line(said, "-", own)
        assert not any(fact_scope.in_line(said, "-", other) for other in others)


def test_said_tags_names_the_session_the_lineage_outranks() -> None:
    """A resumed session's lineage is the id its later sessions share, so it outranks the
    session the save names; with no lineage that session is folded as `in_line` compares it."""

    def lineage_of(**line: str) -> str:
        said = fact_scope.said_tags([], stage="", only_for="session", **{**NO_LINE, **line})
        return said[1]

    assert lineage_of(session="S-LATER", lineage="s-abc") == "lineage:s-abc"
    assert lineage_of(session="S-ÄBC") == "lineage:s-Äbc"


@pytest.mark.parametrize(
    ("tags", "line", "expected"),
    [
        (["branch:Feat/X"], {"branch": ""}, BRANCH_TAGS),
        # Kept for the session: no branch, one the plugins send no branch on, one that is no
        # branch name, or no repository.
        ([], {"branch": ""}, ["scope:session", "lineage:s-abc"]),
        (["branch:Main"], {"branch": ""}, ["scope:session", "lineage:s-abc", "branch:Main"]),
        (["branch:a b"], {"branch": ""}, ["scope:session", "lineage:s-abc", "branch:a b"]),
        (["branch:feat/x"], {"repo": ""}, ["scope:session", "lineage:s-abc", "branch:feat/x"]),
    ],
)
def test_said_tags_of_a_branch_save_whose_request_names_no_branch(
    tags: list[str], line: dict[str, str], expected: list[str]
) -> None:
    said = fact_scope.said_tags(tags, stage="", only_for="branch", **{**SAVE_LINE, **line})
    assert said == expected


@pytest.mark.parametrize(
    ("tags", "branch", "repo", "names"),
    [
        (["a"], "", REPO, ("branch", "add the tag `branch:<name>`")),
        (["branch:feat/x"], "", "", ("repository", "add the tag `repo:<id>`")),
        (["a"], "feat/x", "", ("repository", "add the tag `repo:<id>`")),
        (
            ["a"],
            "",
            "",
            ("branch and repository", "add the tags `branch:<name>` and `repo:<id>`"),
        ),
        (
            ["branch:feat/x", "repo:acme/api"],
            "",
            "",
            ("repository", "send one `repo:<id>` tag, whose id is 10 hex digits"),
        ),
        # The tag it would advise is there.
        (["branch:main"], "", REPO, None),
        (["branch:a b"], "", "", None),
    ],
)
def test_a_branch_advisory_names_the_tag_that_is_missing(
    tags: list[str], branch: str, repo: str, names: tuple[str, str] | None
) -> None:
    advisory = fact_scope.BRANCH_UNUSABLE_ADVISORY
    if names:
        advisory = (
            f"branch_unknown: this call names no {names[0]}, so the memory is kept for this "
            f"session only. To keep it for a branch, save it again and {names[1]}."
        )
    assert fact_scope.branch_advisory(tags, branch, repo) == advisory


@pytest.mark.parametrize(
    ("only_for", "tags", "line", "message"),
    [
        ("session", [], NO_LINE, "names no session: pass session_id"),
        (
            "branch",
            [],
            NO_LINE,
            r"names no branch and repository, and no session\. Add the tags `branch:<name>` and "
            r"`repo:<id>`, or pass session_id\. Do not save it without only_for\.$",
        ),
        (
            "branch",
            ["branch:feat/x"],
            NO_LINE,
            r"names no repository: add the tag `repo:<id>`, or pass session_id\. Do not save it",
        ),
        (
            "branch",
            [],
            {**NO_LINE, "repo": REPO},
            r"names no branch: add the tag `branch:<name>`, or pass session_id\. Do not save it",
        ),
        # Kept for the session, it would say two scopes.
        (
            "branch",
            ["scope:branch"],
            {**SAVE_LINE, "branch": ""},
            "no branch: add the tag `br.*`.$",
        ),
        (
            "branch",
            ["scope:branch"],
            {**SAVE_LINE, "repo": ""},
            "no repository: add the tag `re.*`.$",
        ),
        (
            "branch",
            ["scope:branch", "branch:main"],
            {**SAVE_LINE, "branch": ""},
            r"no branch: its `branch:` tag names main, .* branch\. Name another\.$",
        ),
    ],
)
def test_said_tags_refuses_a_line_the_call_does_not_name(
    only_for: str, tags: list[str], line: dict[str, str], message: str
) -> None:
    with pytest.raises(ScopeUnknownError, match=message) as refused:
        fact_scope.said_tags(tags, stage="", only_for=only_for, **line)
    assert refused.value.extra["memory_key"] == "k"


@pytest.mark.parametrize(
    ("only_for", "tag"),
    [
        ("session", "scope:branch"),
        ("session", "lineage:s-other"),
        ("branch", "scope:session"),
        ("branch", "scope:person"),
        ("branch", "branch:feat/y"),
    ],
)
def test_said_tags_refuses_a_tag_of_another_scope(only_for: str, tag: str) -> None:
    with pytest.raises(ValidationError, match=tag) as refused:
        fact_scope.said_tags(["a", tag], stage="", only_for=only_for, **SAVE_LINE)
    assert not isinstance(refused.value, ScopeUnknownError)
    assert refused.value.extra["memory_key"] == "k"


@pytest.mark.parametrize(
    ("stored", "said", "expected", "elsewhere"),
    [
        # MCP adds the `repo:` tag of the connection's own repository to a save.
        (
            BRANCH_TAGS,
            ["a", "repo:9999999999"],
            [*BRANCH_TAGS, "a"],
            ServeLine(repo="9999999999", branch="feat/x"),
        ),
        (
            ["scope:session", "lineage:s-abc", "old"],
            ["lineage:s-xyz", "a"],
            ["scope:session", "lineage:s-abc", "a"],
            ServeLine(lineage="s-xyz"),
        ),
    ],
)
def test_restated_tags_serve_no_other_line(
    stored: list[str], said: list[str], expected: list[str], elsewhere: ServeLine
) -> None:
    kept = fact_scope.restated_tags(said, stored)
    assert kept == expected
    assert fact_scope.in_line(kept, "-", ServeLine(lineage="s-abc", repo=REPO, branch="feat/x"))
    assert not fact_scope.in_line(kept, "-", elsewhere)


def test_restated_tags_that_name_a_scope_are_as_said() -> None:
    assert fact_scope.restated_tags(["scope:session"], BRANCH_TAGS) == ["scope:session"]


OURS, THEIRS_TOO, THIRD = f"repo:{REPO}", "repo:9999999999", "repo:7777777777"


@pytest.mark.parametrize(
    ("kept", "written", "covers"),
    [
        ([], [], True),
        ([], [OURS], True),
        ([OURS], [OURS], True),
        ([OURS, THEIRS_TOO], [OURS], True),
        ([OURS], [THEIRS_TOO], False),
        ([OURS], [OURS, THEIRS_TOO], False),
        # A write with no `repo:` tag applies in every repository, the tagged row in one.
        ([OURS], ["topic"], False),
    ],
)
def test_a_row_stands_for_a_write_only_where_the_write_is_served(
    kept: list[str], written: list[str], covers: bool
) -> None:
    assert fact_scope.covers_repositories(kept, written) is covers
    # What it means for automatic recall, for a request from each repository or from none.
    asked = [(OURS,), (THEIRS_TOO,), (THIRD,)]
    served_too = all(
        fact_scope.same_repository(kept, repo)
        for repo in asked
        if fact_scope.same_repository(written, repo)
    )
    assert served_too is covers


@pytest.mark.parametrize(
    ("stored", "said", "expected", "advice"),
    [
        (["old", OURS], ["a", THEIRS_TOO], ["a", THEIRS_TOO, OURS], ""),
        ([OURS], ["a", OURS], ["a", OURS], ""),
        # A memory of every repository is not limited to one by a repeat from it.
        (["old"], ["a", THEIRS_TOO], ["a"], fact_scope.EVERYWHERE_ADVISORY),
        # A write that names no repository says that the text applies in every one.
        ([OURS], ["a"], ["a"], ""),
        (BRANCH_TAGS, ["a", THEIRS_TOO], [*BRANCH_TAGS, "a"], fact_scope.KEPT_ADVISORY),
    ],
)
def test_a_restatement_leaves_a_memory_served_wherever_it_was(
    stored: list[str], said: list[str], expected: list[str], advice: str
) -> None:
    kept = fact_scope.restated_tags(said, stored)
    assert sorted(kept) == sorted(expected)
    assert fact_scope.kept_advisory(said, kept) == advice


@pytest.mark.parametrize(
    ("stored", "said", "expected", "advice"),
    [
        ([OURS], ["a", THEIRS_TOO], ["a", OURS], fact_scope.PROTECTED_ADVISORY),
        ([OURS, THEIRS_TOO], ["a", OURS], ["a", OURS, THEIRS_TOO], ""),
        ([OURS], ["a"], ["a", OURS], ""),
        (["old"], ["a", OURS], ["a"], fact_scope.EVERYWHERE_ADVISORY),
        (BRANCH_TAGS, ["a", THEIRS_TOO], [*BRANCH_TAGS, "a"], fact_scope.KEPT_ADVISORY),
    ],
)
def test_a_restatement_leaves_a_protected_memory_its_repositories(
    stored: list[str], said: list[str], expected: list[str], advice: str
) -> None:
    kept = fact_scope.restated_tags(said, stored, protected=True)
    assert kept == expected
    assert fact_scope.kept_advisory(said, kept) == advice


def test_scope_key_reads_only_the_scope_tags() -> None:
    lineage = ["scope:session", "lineage:abc", "topic"]
    assert fact_scope.scope_key(lineage, "S-1") == ("session", "abc")
    assert fact_scope.scope_key(["scope:session"], "S-Ä1") == ("session", "s-Ä1")
    assert fact_scope.scope_key(BRANCH_TAGS, "s") == ("branch", REPO, "feat/x")
    assert fact_scope.scope_key(["scope:person", f"person:{MINE}"], "s") == ("person", MINE)
    assert fact_scope.scope_key(["branch:feat/x", "lineage:abc"], "s") == fact_scope.EVERYWHERE_KEY
    for _, tags, session in ROWS + SCOPE_ROWS:
        subset = fact_scope.scope_tag_subset(tags)
        assert fact_scope.scope_key(subset, session) == fact_scope.scope_key(tags, session)


# (key, tags, session_id): the cases `scope_id` tells apart beyond `ROWS`.
SCOPE_ROWS: list[tuple[str, list[str], str]] = [
    ("two_repos", ["scope:branch", "repo:1111111111", "repo:2222222222", "branch:b"], "s"),
    ("empty_lineage", ["scope:session", "lineage:"], "S-1"),
    ("lineage_with_bar", ["scope:session", "lineage:a|b"], "s"),
    ("upper_ascii_session", ["scope:session"], "S-UPPER"),
    ("non_ascii_session", ["scope:session"], "S-ÄÖ-é"),
    ("person_without_tag", ["scope:person"], "s"),
    ("provenance_only", ["branch:feat/x", "lineage:abc", f"repo:{REPO}", "topic"], "s"),
    ("private", ["topic", "private-to:team-a"], "s"),
    ("private_other_team", ["private-to:team-b"], "s"),
    ("private_session", ["scope:session", "lineage:abc", "private-to:team-a"], "s"),
    ("private_branch", ["private-to:team-a", *BRANCH_TAGS], "s"),
    ("private_person", ["scope:person", f"person:{MINE}", "private-to:team-a"], "s"),
]


def _scope_rows_sql() -> list[str]:
    def literal(v: Any) -> str:
        if isinstance(v, list):
            return "[" + ", ".join(literal(x) for x in v) + "]"
        return "'" + str(v) + "'"

    values = ", ".join(
        f"({literal(k)}, {literal(t)}, {literal(s)})" for k, t, s in ROWS + SCOPE_ROWS
    )
    return [
        ddl("memory"),
        f"INSERT INTO loom.memory (memory_key, tags, session_id) VALUES {values}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_scope_id_sql_twin() -> None:
    rows = run(
        _scope_rows_sql(),
        f"SELECT memory_key, {fact_scope.scope_id_sql('m.')} AS sid FROM loom.memory AS m",
    )
    want = {k: fact_scope.scope_id(t, s) for k, t, s in ROWS + SCOPE_ROWS}
    assert {r["memory_key"]: r["sid"] for r in rows} == want
    # The peer predicate is the same comparison, bound to the write's scope id.
    for key in ("session_lineage_tag", "branch_on", "everywhere"):
        tags, session = next((t, s) for k, t, s in ROWS if k == key)
        write = fact_scope.scope_key(tags, session)
        peers = run(
            _scope_rows_sql(),
            f"SELECT memory_key FROM loom.memory AS m WHERE {fact_scope.peer_sql('m.')}",
            fact_scope.peer_params(write),
        )
        assert {r["memory_key"] for r in peers} == {
            k for k, v in want.items() if v == "|".join(write)
        }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_scope_tags_sql_twin() -> None:
    rows = run(
        _scope_rows_sql(),
        f"SELECT memory_key, {fact_scope.scope_tags_sql('m.')} AS st FROM loom.memory AS m",
    )
    want = {k: fact_scope.scope_tag_subset(t) for k, t, _ in ROWS + SCOPE_ROWS}
    assert {r["memory_key"]: list(r["st"]) for r in rows} == want
