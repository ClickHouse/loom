"""A request whose read plan binds a mirror runs its answer as private work, which keeps
its statements and diagnostics off the request, and a check inside that could not verify
still marks the answer the server's, as it does on a request that reads no mirror
(`fail_closed.private_answer`)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.auth import authz
from server.core import request_work
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_knowledge import KnowledgeSynthesizeInput
from server.knowledge.app import knowledge_search, source_access, synthesize
from server.knowledge.app.knowledge_search import SearchRequest
from server.knowledge.app.source_access import ReadPlan
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack, decision_targets

ROOT = Path(__file__).resolve().parents[2]
# Private work chosen by whether the request's plan binds a mirror, and private work
# chosen by a condition at all, written the other way round.
_MARKED_PRIVATE = re.compile(r"private_work\(\) if [^\n]*marked|else private_work\(\)")
_DECISIONS = "decisions"


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Iterator[request_work.RequestWork]:
    """A request whose grant on `decisions` cannot be read."""
    reach = authz.row_reach

    async def row_reach(org: str, namespace: str, role: Any = authz.Role.VIEWER) -> bool | None:
        return None if namespace == _DECISIONS else await reach(org, namespace, role)

    monkeypatch.setattr(authz, "row_reach", row_reach)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        yield bag


async def _unverified_decision() -> None:
    """A marks read's check of a decision's namespace, whose grant could not be read: the
    decision is served unreadable (`decision_targets.reader_view`)."""
    ref = (_DECISIONS, "decision:" + "a" * 16)
    views = await decision_targets.reader_view("acme", [ref], scope=WHOLE_NAMESPACE)
    assert not views[ref].readable


def test_no_answer_of_a_marked_request_runs_private_work_that_drops_its_marks() -> None:
    """Fails when a request's answer runs as private work because its plan binds a mirror
    through a block of its own, which hides the request's bag from every check inside:
    such a block goes through `fail_closed.private_answer`."""
    found = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in sorted((ROOT / "server").rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if _MARKED_PRIVATE.search(line)
    ]
    assert found == []


async def test_a_check_that_could_not_verify_marks_a_pack_whose_plan_binds_a_mirror(
    monkeypatch: pytest.MonkeyPatch, work: request_work.RequestWork
) -> None:
    """Fails when `context.pack`, whose sections run as private work under a plan that
    binds a mirror, drops the mark of a section's check that could not verify."""

    async def resolve(input: Any, *, scope: Any = None) -> SearchRequest:
        return SearchRequest(input.model_copy(deep=True), (input.namespace,), ())

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        return ReadPlan(org, marked=True)

    async def sections(*_: Any) -> tuple[None, None]:
        await _unverified_decision()
        return None, None

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(context_pack, "_start_out_of_date", lambda st: None)
    monkeypatch.setattr(context_pack, "_start_vocabulary", lambda st: None)
    monkeypatch.setattr(context_pack, "_gather_sections", sections)
    checked = await context_pack.run_checked_pack(
        ContextPackInput(
            org="acme", namespace="docs", agent="reader", query="question", include_knowledge=True
        )
    )
    assert checked.marked and work.answered_unverified


async def test_a_check_that_could_not_verify_marks_a_synthesis_whose_plan_binds_a_mirror(
    monkeypatch: pytest.MonkeyPatch, work: request_work.RequestWork
) -> None:
    """Fails when `knowledge.synthesize`, which reads and answers as private work under a
    plan that binds a mirror, drops the mark of its marks read's check that could not
    verify."""

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        return ReadPlan(org, marked=True)

    async def synthesized(input: KnowledgeSynthesizeInput, plan: ReadPlan) -> Any:
        assert plan.marked
        await _unverified_decision()
        return synthesize._abstain("no_chunks")

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(synthesize, "_synthesize", synthesized)
    await synthesize._read_and_answer(
        KnowledgeSynthesizeInput(org="acme", namespace="docs", source_uris=["a.md"], task="sum")
    )
    assert work.answered_unverified


async def test_a_pack_whose_plan_binds_no_mirror_marks_as_before(
    monkeypatch: pytest.MonkeyPatch, work: request_work.RequestWork
) -> None:
    """The same section check outside private work marks the request: the marked pack
    above answers as this one does."""

    async def sections(*_: Any) -> tuple[None, None]:
        await _unverified_decision()
        return None, None

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        return ReadPlan(org)

    async def resolve(input: Any, *, scope: Any = None) -> SearchRequest:
        return SearchRequest(input.model_copy(deep=True), (input.namespace,), ())

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(context_pack, "_start_out_of_date", lambda st: None)
    monkeypatch.setattr(context_pack, "_start_vocabulary", lambda st: None)
    monkeypatch.setattr(context_pack, "_gather_sections", sections)
    checked = await context_pack.run_checked_pack(
        ContextPackInput(
            org="acme", namespace="docs", agent="reader", query="question", include_knowledge=True
        )
    )
    assert not checked.marked and work.answered_unverified
