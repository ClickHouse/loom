"""A read that names a change stays inside the namespace's indexed head. The ledger and the
mirror run ahead of an index of an older checkout, so a PR number, a merge commit or a
window can name a change the index does not have: it reads as one nobody recorded, and a
namespace at its branch tip reads what it read before. The ledger reads run real SQL on
clickhouse-local; the mirror predicate runs real git on a repository the test builds."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.code.app.index import commit_coverage, history_bound
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local
from tests.unit.test_code_history_head_bound import (
    _SHA,
    _START,
    NS,
    ORG,
    _head_at,
    _merged_at,
    _numbers,
    _Read,
    local,
)
from tests.unit.test_code_history_head_bound import chain as chain  # the fixture

_YEAR_AGO = _START - timedelta(days=365)
_PATHS = ["src/x.py"]


def _pr(number: int, title: str = "Fix quota") -> str:
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, author, labels, "
        "files, merge_commit_sha, merged_at, lexemes, linked_issues) VALUES "
        f"('{ORG}', '{NS}', {number}, '{title}', 'dev', ['pr-bugfix'], {_PATHS!r}, "
        f"'{_SHA[number]}', '{_merged_at(number):%Y-%m-%d %H:%M:%S}', 'quota fix', [7])"
    )


def _comment(pr: int) -> str:
    return (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, line, "
        f"author, body, comment_created_at) VALUES ('{ORG}', '{NS}', {pr}, {pr}, 'src/x.py', 3, "
        f"'reviewer', 'this branch needs the lock held across the whole read, see below', "
        f"'{_START - timedelta(days=90):%Y-%m-%d %H:%M:%S}')"
    )


def _pack(pr: int) -> str:
    return (
        "INSERT INTO loom.code_context_packs (org, namespace, pr_number, merge_commit_sha, pack) "
        f"VALUES ('{ORG}', '{NS}', {pr}, '{str(pr % 10) * 40}', 'pack of {pr}')"
    )


def _brief(pr: int) -> str:
    return (
        "INSERT INTO loom.code_review_briefs (org, namespace, pr_number, merge_sha, payload) "
        f"VALUES ('{ORG}', '{NS}', {pr}, '{str(pr % 10) * 40}', '{{}}')"
    )


def _repo(*state: str) -> CodeRepo:
    """The ledger holds changes 1 to 4. The rows about a change (a review comment, a
    context pack, a review brief) are of changes 2 and 3, and of 9, which the ledger
    does not hold. The comment on change 3 was written before change 2 merged: a PR is
    reviewed while it is open."""
    tables = ("code_pr_history", "code_index_state", "code_pr_reviews", "code_context_packs")
    return CodeRepo(
        clickhouse_local.LocalCH(
            *(clickhouse_local.ddl(t) for t in (*tables, "code_review_briefs")),
            *(_pr(n) for n in (1, 2, 3, 4)),
            *(row(n) for row in (_comment, _pack, _brief) for n in (2, 3, 9)),
            *state,
        )
    )


def _held(rows: dict[int, Any]) -> list[int]:
    return sorted(rows)


async def _merge_commits(r: CodeRepo) -> Any:
    return await r.merge_commits_of(ORG, NS, [1, 2, 3, 4])


async def _merge_commit(r: CodeRepo) -> Any:
    return [await r.merge_commit_of(ORG, NS, n) for n in (2, 3)]


async def _by_number(r: CodeRepo) -> Any:
    return _held(await r.prs_by_number(ORG, NS, [1, 2, 3, 4]))


async def _records(r: CodeRepo) -> Any:
    return _held(await r.pr_records_by_number(ORG, NS, [1, 2, 3, 4]))


async def _facts(r: CodeRepo) -> Any:
    return [bool(await r.pr_facts(ORG, NS, n)) for n in (2, 3)]


async def _merge_facts(r: CodeRepo) -> Any:
    by_number = [await r.pr_merge_facts(ORG, NS, pr_number=n) for n in (2, 3)]
    by_commit = [await r.pr_merge_facts(ORG, NS, merge_sha=_SHA[n]) for n in (2, 3)]
    return [row and int(row["pr_number"]) for row in (*by_number, *by_commit)]


async def _in_window(r: CodeRepo) -> Any:
    rows = await r.pr_history_in_window(ORG, NS, "src/x.py", since=_YEAR_AGO, until=_START)
    return _numbers(rows)


async def _touching(r: CodeRepo) -> Any:
    rows = await r.prs_touching_in_window(
        ORG, NS, paths=_PATHS, dirs=[], before=_START, after=_YEAR_AGO, limit=10
    )
    return _numbers(rows)


async def _labelled(r: CodeRepo) -> Any:
    rows = await r.labelled_fixes_in_window(ORG, NS, since=_YEAR_AGO, label_prefix="pr-bugfix")
    return _numbers(rows)


async def _comments(r: CodeRepo) -> Any:
    return _numbers(await r.review_comments_for(ORG, NS, _PATHS))


async def _context_pack(r: CodeRepo) -> Any:
    return [bool(await r.context_pack(ORG, NS, n)) for n in (2, 3, 9)]


async def _context_packs(r: CodeRepo) -> Any:
    rows, total = await r.list_context_packs(ORG, NS, limit=10, offset=0)
    one, _ = await r.list_context_packs(ORG, NS, limit=10, offset=0, pr_number=3)
    return _numbers(rows), total, _numbers(one)


async def _review_brief(r: CodeRepo) -> Any:
    by_number = [await r.review_brief(ORG, NS, pr_number=n) for n in (2, 3, 9)]
    by_commit = [await r.review_brief(ORG, NS, merge_sha=str(n) * 40) for n in (2, 3, 9)]
    return [bool(row) for row in (*by_number, *by_commit)]


# Each reader with what it returns inside the head at change 2, and at the branch tip.
_READS: list[tuple[str, _Read, Any, Any]] = [
    ("merge_commits_of", _merge_commits, {n: _SHA[n] for n in (1, 2)}, dict(_SHA)),
    ("merge_commit_of", _merge_commit, [_SHA[2], ""], [_SHA[2], _SHA[3]]),
    ("prs_by_number", _by_number, [1, 2], [1, 2, 3, 4]),
    ("pr_records_by_number", _records, [1, 2], [1, 2, 3, 4]),
    ("pr_facts", _facts, [True, False], [True, True]),
    ("pr_merge_facts", _merge_facts, [2, None, 2, None], [2, 3, 2, 3]),
    ("pr_history_in_window", _in_window, [1, 2], [1, 2, 3, 4]),
    ("prs_touching_in_window", _touching, [1, 2], [1, 2, 3, 4]),
    ("labelled_fixes_in_window", _labelled, [1, 2], [1, 2, 3, 4]),
    ("review_comments_for", _comments, [2, 9], [2, 3, 9]),
    ("context_pack", _context_pack, [True, False, True], [True, True, True]),
    ("list_context_packs", _context_packs, ([2, 9], 2, []), ([2, 3, 9], 3, [3])),
    ("review_brief", _review_brief, [True, False, True] * 2, [True] * 6),
]
_IDS = [name for name, *_ in _READS]


@local
@pytest.mark.parametrize(("read", "inside"), [(r, i) for _, r, i, _ in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_a_change_the_indexed_head_does_not_contain_is_not_read(
    read: _Read, inside: Any
) -> None:
    """The index is at change 2 and the ledger runs through change 4. Changes 3 and 4
    are not read by number, by merge commit or inside a window that spans them, and no
    row about them is: a review comment on change 3 written before the head, its
    context pack, its review brief. A row about a change the ledger does not hold
    stays."""
    assert await read(_repo(*_head_at(2))) == inside


@local
@pytest.mark.parametrize(("read", "whole"), [(r, w) for _, r, _, w in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_a_namespace_at_its_branch_tip_reads_every_change(read: _Read, whole: Any) -> None:
    assert await read(_repo(*_head_at(4))) == whole


@local
@pytest.mark.asyncio
async def test_a_later_change_reads_as_a_number_the_ledger_does_not_hold() -> None:
    """The answer for a change outside the head is the answer for a number, or a merge
    commit, nobody recorded: the same empty shape, with nothing that says it exists."""
    repo = _repo(*_head_at(2))
    assert await repo.prs_by_number(ORG, NS, [3]) == await repo.prs_by_number(ORG, NS, [77])
    assert await repo.pr_records_by_number(ORG, NS, [3]) == {}
    assert await repo.merge_commits_of(ORG, NS, [3, 4]) == {}
    assert await repo.merge_commit_of(ORG, NS, 3) == await repo.merge_commit_of(ORG, NS, 77)
    assert await repo.pr_facts(ORG, NS, 3) is None and await repo.pr_facts(ORG, NS, 77) is None
    for unknown in ({"pr_number": 77}, {"merge_sha": "f" * 40}):
        assert await repo.pr_merge_facts(ORG, NS, **unknown) is None
    assert await repo.pr_merge_facts(ORG, NS, pr_number=3) is None
    assert await repo.pr_merge_facts(ORG, NS, merge_sha=_SHA[3]) is None
    assert await repo.context_pack(ORG, NS, 3) is None
    assert await repo.review_brief(ORG, NS, pr_number=3, merge_sha="3" * 40) is None


@local
@pytest.mark.asyncio
async def test_the_bound_needs_a_row_for_the_current_head_and_the_whole_ledger_is_a_choice() -> (
    None
):
    """No published row, or a row resolved for another head, bounds nothing, as for the
    reads that rank by history. The ingest reads the change it is indexing before the
    head moves to it (`within_head=False`), and code.pr_check's pool is the whole
    ledger."""
    for unbound in (_repo(), _repo(*_head_at(2, resolved_for=1))):
        assert await _by_number(unbound) == [1, 2, 3, 4]
        assert await _comments(unbound) == [2, 3, 9]
        assert await _review_brief(unbound) == [True] * 6
    repo = _repo(*_head_at(2))
    ahead = await repo.pr_merge_facts(ORG, NS, pr_number=3, within_head=False)
    assert ahead is not None and int(ahead["pr_number"]) == 3
    assert _numbers(await repo.merged_prs_full(ORG, NS, [1, 2, 3, 4])) == [1, 2, 3, 4]


@local
@pytest.mark.asyncio
async def test_a_backport_merged_after_the_indexed_head_is_not_this_branchs_record() -> None:
    """`Backport #7 …` landed twice on the branch: once inside the head, once after."""
    titled = [
        _pr(2, "Backport #7 to 26.3: Fix quota").replace(", 2, ", ", 12, "),
        _pr(3, "Backport #7 to 26.3: Fix quota again").replace(", 3, ", ", 13, "),
    ]
    old, tip = _repo(*titled, *_head_at(2)), _repo(*titled, *_head_at(4))
    assert _numbers(await old.backport_prs_titled(ORG, NS, 7)) == [12]
    assert _numbers(await tip.backport_prs_titled(ORG, NS, 7)) == [12, 13]


# ---------------------------------------------------------------- a commit on the mirror


@pytest.mark.asyncio
async def test_the_indexed_head_contains_itself_and_its_ancestors_only(
    chain: tuple[str, list[str]],
) -> None:
    """The mirror holds three commits and the index is at the second. A read that names
    the third, by its full sha or an abbreviation, is told what a read naming a commit
    the mirror lacks is told."""
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    assert await history_bound.contains(git_dir, head, head)
    assert await history_bound.contains(git_dir, head, first)
    assert await history_bound.contains(git_dir, head, first[:10])
    assert not await history_bound.contains(git_dir, head, later)
    assert not await history_bound.contains(git_dir, head, later[:10])
    assert not await history_bound.contains(git_dir, head, "f" * 40)
    assert not await history_bound.contains(git_dir, head, "not a revision")
    # at the branch tip every commit of the branch is inside
    assert all([await history_bound.contains(git_dir, later, sha) for sha in (first, head, later)])


@pytest.mark.asyncio
async def test_no_head_bounds_nothing_and_no_mirror_places_nothing(
    chain: tuple[str, list[str]],
) -> None:
    """A namespace with nothing indexed has no head to stay inside. A host without the
    mirror, or a head the mirror lacks, cannot place a commit: it is not contained."""
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    assert await history_bound.contains(git_dir, "", later)
    assert await history_bound.contains("", head, head), "the head is itself, mirror or not"
    assert not await history_bound.contains("", head, first)
    assert not await history_bound.contains(git_dir, "e" * 40, first)


class _State:
    def __init__(self, head: str) -> None:
        self.head = head
        self.reads: list[tuple[str, str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append((org, ns, key))
        return self.head


@pytest.mark.asyncio
async def test_holds_asks_the_namespaces_own_head(chain: tuple[str, list[str]]) -> None:
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    repo = _State(head)
    assert await history_bound.holds(repo, ORG, NS, git_dir, first)
    assert not await history_bound.holds(repo, ORG, NS, git_dir, later)
    assert repo.reads == [(ORG, NS, "git_head")] * 2
    assert await history_bound.holds(_State(""), ORG, NS, git_dir, later)
