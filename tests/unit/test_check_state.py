"""Each repository's check state as `check_state.check_states` computes it from its state
rows and its org's reconcile cursor: two orgs side by side, one still in its first
reconcile cycle and one past it, an id no configured repository has, and the minute's
cache.

A defect these fail on: one org's first cycle read as another's, a repository of an org
past its first cycle read `backfilling`, an unknown id that fails the read or reads
checked, and a cached state read from the store again."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.code.app import memory_links as code
from server.knowledge.app import check_state
from server.knowledge.domain.anchor_check import CHECKED_MARK, PASS_KEY, PassDetail
from server.settings import settings

BACKLOGGED, CHECKED = "acme", "globex"  # an org in its first reconcile cycle, one past it
HEAD = "h" * 40
NOW = datetime(2026, 11, 2, 9)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, str]]]:
    """Repository r1 is configured in both orgs, indexed and checked at HEAD; only
    CHECKED's first reconcile cycle has ended. Answers the state reads made."""
    made: list[list[tuple[str, str]]] = []
    cursors = {f"reconcile/{CHECKED}": json.dumps({"reconciled_at": "2026-11-01T00:00:00Z"})}
    detail = PassDetail(
        at="2026-11-02T08:59:00Z", outcome="ok", head=HEAD, checked=HEAD, anchored=True
    )

    def namespace_for_tags(org: str, tags: list[str]) -> str:
        return f"{org}-trunk" if tags == ["repo:r1"] else ""

    async def index_states(pairs: Any, keys: Any) -> dict[tuple[str, str], Any]:
        made.append(sorted(pairs))
        state = {
            "git_head": {"value": HEAD},
            CHECKED_MARK: {"value": HEAD},
            PASS_KEY: {"value": "ok", "detail": detail.to_json()},
        }
        return {p: state for p in pairs}

    async def link_cursor(name: str, *, namespace: str) -> str:
        return cursors.get(name, "")

    monkeypatch.setattr(code, "namespace_for_tags", namespace_for_tags)
    monkeypatch.setattr(code, "index_states", index_states)
    monkeypatch.setattr(code, "link_cursor", link_cursor)
    monkeypatch.setattr(check_state, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    return made


async def test_one_orgs_first_cycle_holds_no_other_org(reads: list[Any]) -> None:
    backlogged = await check_state.check_states(BACKLOGGED, ["r1"])
    checked = await check_state.check_states(CHECKED, ["r1"])
    assert backlogged["r1"].state == "backfilling"
    assert (checked["r1"].state, checked["r1"].checked_commit) == ("checked", HEAD)
    assert reads == [[(BACKLOGGED, "acme-trunk")], [(CHECKED, "globex-trunk")]]


async def test_an_id_no_repository_has_reads_not_checked_unknown(reads: list[Any]) -> None:
    out = await check_state.check_states(CHECKED, ["r9", "r1", "r9"])
    assert (out["r9"].state, out["r9"].reason) == ("not_checked", "unknown")
    assert out["r1"].state == "checked"
    assert reads == [[(CHECKED, "globex-trunk")]]  # the unknown id reads no state


async def test_a_state_is_read_once_a_minute(reads: list[Any]) -> None:
    first = await check_state.check_states(CHECKED, ["r1"])
    again = await check_state.check_states(CHECKED, ["r1"])
    assert again == first and len(reads) == 1
