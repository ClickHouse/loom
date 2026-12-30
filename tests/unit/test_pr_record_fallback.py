"""A PR question the memory pool cannot answer is answered
from the merged-PR record, with the issues its closing links name."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import closing
from server.memory.app import code_grounding as g
from server.memory.app.ask import records


def test_describe_pr_renders_state_title_and_linked_issues() -> None:
    row = {
        "author": "dev-river",
        "title": "Disable space-filling curve analysis for UInt64",
        "merged_at": datetime(2026, 9, 14, 19, 58),
        "linked_issues": [119651],
    }
    text = g.describe_pr(119663, row)
    assert "PR #119663" in text and "@dev-river" in text
    assert "merged on 2026-09-14" in text and "links issue #119651" in text
    # as-of before the merge: not merged yet
    early = g.describe_pr(119663, row, datetime(2026, 9, 1).date())
    assert "NOT merged yet as of 2026-09-01" in early
    assert g.describe_pr(1, {}) == ""
    assert g._linked_issue_numbers({"linked_issues": ["5", None, 0, 7]}) == [5, 7]


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> dict[int, list[int]]:
    """change -> the issues its closing links name, as `closing` reads them."""
    by: dict[int, list[int]] = {}

    async def closed(org: str, ns: str, prs: list[int], **_: Any) -> dict[int, list[int]]:
        return {p: by.get(p, []) for p in prs}

    monkeypatch.setattr(closing, "closed_issues", closed)
    return by


def test_injected_pr_fact_carries_linked_issues(monkeypatch, closes) -> None:
    closes[119663] = [119651, 119652]

    class _Repo:
        async def prs_by_number(
            self, org: str, ns: str, nums: list[int], **k: Any
        ) -> dict[int, Any]:
            return {
                119663: {
                    "pr_number": 119663,
                    "author": "a",
                    "title": "t",
                    "merged_at": datetime(2026, 9, 14),
                    "linked_issues": [3],  # the column's numbers: never served
                }
            }

        async def items_by_number(self, *a: Any, **k: Any) -> dict[int, Any]:
            return {}

    import server.code.store.index as cr

    monkeypatch.setattr(cr, "CodeRepo", _Repo)
    monkeypatch.setattr(g, "_resolve_code_target", lambda si, st: ("clickhouse", "code-clickhouse"))
    hits = asyncio.run(
        g._inject_pr_facts("was PR #119663 merged?", [], SimpleNamespace(), SimpleNamespace())
    )
    assert len(hits) == 1
    assert "links issues #119651, #119652" in hits[0].content_excerpt


def test_fallback_answers_from_the_pr_record_before_the_items_row(monkeypatch, closes) -> None:
    closes[119663] = [119651]

    class _Repo:
        async def items_by_number(self, org: str, ns: str, nums: list[int]) -> dict[int, Any]:
            return {
                119663: {
                    "kind": "pr",
                    "state": "open",
                    "author": "a",
                    "title": "t",
                    "created_at": datetime(2026, 9, 1),
                }
            }

        async def prs_by_number(
            self, org: str, ns: str, nums: list[int], **k: Any
        ) -> dict[int, Any]:
            return {
                119663: {
                    "pr_number": 119663,
                    "author": "dev-river",
                    "title": "t",
                    "merged_at": datetime(2026, 9, 14),
                }
            }

    import server.code.store.index as cr

    monkeypatch.setattr(cr, "CodeRepo", _Repo)
    monkeypatch.setattr(g, "_resolve_code_target", lambda si, st: ("clickhouse", "code-clickhouse"))
    from server.settings import settings

    out = asyncio.run(
        records._gh_items_fallback_answer(
            "Was PR #119663 merged, and which issue does it link to?",
            SimpleNamespace(as_of=None),
            settings,
            [],
            "m",
            None,
        )
    )
    assert out is not None and out.source == "record" and not out.abstain
    assert "merged on 2026-09-14" in out.answer and "#119651" in out.answer
    assert out.memory_keys == ["code_pr:code-clickhouse:119663"]


def test_fallback_default_is_on() -> None:
    pass


class _OneMergedPr:
    """A code index whose ledger holds merged PR 119663 and whose items table is empty."""

    async def prs_by_number(self, org: str, ns: str, nums: list[int], **k: Any) -> dict:
        row = {"pr_number": 119663, "author": "a", "title": "t", "merged_at": datetime(2026, 9, 14)}
        return {119663: row} if 119663 in nums else {}

    async def items_by_number(self, *a: Any, **k: Any) -> dict[int, Any]:
        return {}


@pytest.mark.parametrize(("theirs", "kept"), [([], True), ([119651], False)])
def test_a_pr_fact_whose_closure_a_sources_link_adds_to_is_no_precedent(
    monkeypatch, theirs: list[int], kept: bool
) -> None:
    """The code plane's own closing links are the same for every reader of the code
    namespace, a source's only for the callers who read it: an answer grounded on a PR
    record whose closed issues a source's link added to is kept out of the precedent
    store, which replays an answer to every reader of the memory namespace."""
    from server.code.domain import pr_links
    from server.knowledge.app import item_links_read
    from server.observability import degradations

    repository = "acme/widgets"

    async def own(org: str, ns: str, ends: list[str], **k: Any) -> dict[str, Any]:
        return {}

    async def readable(org: str, ns: str, ends: Any, *a: Any) -> dict[str, list[Any]]:
        return {e: [(pr_links.issue_address(repository, n), ()) for n in theirs] for e in ends}

    import server.code.store.index as cr

    monkeypatch.setattr(cr, "CodeRepo", _OneMergedPr)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda o, n: SimpleNamespace(remote_repo=repository)
    )
    monkeypatch.setattr(item_links_read, "owned_ends", own)
    monkeypatch.setattr(closing, "_readable", readable)

    async def grounded() -> tuple[list[Any], bool]:
        with degradations.unit():
            hits = await g._inject_pr_facts(
                "was PR #119663 merged?",
                [],
                SimpleNamespace(),
                None,
                code_target=("acme", "code-widgets"),
            )
            return hits, degradations.keepable()

    hits, keepable = asyncio.run(grounded())
    assert len(hits) == 1 and keepable is kept
    assert ("links issue #119651" in hits[0].content_excerpt) is not kept


def test_the_fallback_reads_no_code_namespace_the_caller_may_not_read(monkeypatch) -> None:
    """The transport authorized the memory namespace alone: the fallback reads the bound
    code namespace, its records and their closure, only for a caller who may read it."""
    from server.auth import authz
    from server.settings import settings

    class _Unread:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"read {name} of a code namespace the caller may not read")

    async def refused(org: str, ns: str, role: Any) -> bool:
        return False

    import server.code.store.index as cr

    monkeypatch.setattr(cr, "CodeRepo", _Unread)
    monkeypatch.setattr(g, "_resolve_code_target", lambda si, st: ("acme", "code-widgets"))
    monkeypatch.setattr(authz, "row_reach", refused)
    out = asyncio.run(
        records._gh_items_fallback_answer(
            "Was PR #119663 merged?", SimpleNamespace(as_of=None), settings, [], "m", None
        )
    )
    assert out is None
