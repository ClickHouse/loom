"""A request whose read plan binds a mirror runs its answer as private work, which keeps
its statements and diagnostics off the request, and a check inside that could not verify
still marks the answer the server's, as it does on a request that reads no mirror
(`fail_closed.private_answer`)."""

from __future__ import annotations

import ast
from collections import Counter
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
_DECISIONS = "decisions"
# The functions that choose plain private work by a condition, with how many such blocks
# each holds and why plain private work loses no mark there: none runs a check or builds a
# label condition inside, or the request's ledger row reads no mark.
_PLAIN_PRIVATE: dict[tuple[str, str], tuple[int, str]] = {
    ("server/assistant/app/runtime.py", "_admitted"): (
        1,
        "the native assistant's answer, whose own ledger row (`assistant.app.routes`) "
        "takes no server fault: no mark is read",
    ),
    ("server/assistant/app/runtime.py", "stream"): (2, "the native assistant's answer, as above"),
    ("server/knowledge/app/facet_reads.py", "counts"): (
        1,
        "one statement over a mirror's rows, under the label condition `count_set` built "
        "before the block",
    ),
    ("server/knowledge/app/facet_reads.py", "count_documents"): (1, "one statement, as above"),
    ("server/knowledge/app/facet_reads.py", "query"): (1, "two statements, as above"),
    ("server/knowledge/app/source_locate.py", "_heads"): (
        1,
        "store reads of a mirror namespace's heads (`document_state.head_facts`), with no "
        "label condition",
    ),
    ("server/knowledge/app/source_locate.py", "_read_shown"): (
        1,
        "store reads of a mirror namespace's removal records (`_causes`), with no label condition",
    ),
    ("server/memory/app/read_receipts.py", "holding.release"): (
        1,
        "files the receipts of an answer made under private work: rows built in memory "
        "and written, with no check",
    ),
    ("server/memory/app/read_receipts.py", "keep_part"): (1, "files receipts, as above"),
    ("server/memory/app/read_receipts.py", "flush_deferred"): (1, "files receipts, as above"),
}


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


def _is_private_work(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    return name == "private_work"


def _chosen_private_work(tree: ast.Module) -> Iterator[str]:
    """The enclosing function of each conditional expression with a `private_work()` arm,
    either way round and over any number of lines, and of each `return private_work()`,
    a helper that hands a caller the block."""

    def walk(node: ast.AST, scope: tuple[str, ...]) -> Iterator[str]:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            scope = (*scope, node.name)
        if (
            isinstance(node, ast.IfExp)
            and (_is_private_work(node.body) or _is_private_work(node.orelse))
        ) or (isinstance(node, ast.Return) and node.value and _is_private_work(node.value)):
            yield ".".join(scope)
        for child in ast.iter_child_nodes(node):
            yield from walk(child, scope)

    return walk(tree, ())


def test_no_answer_runs_chosen_private_work_that_drops_its_marks() -> None:
    """Fails when a function chooses plain private work by a conditional expression, such
    as one on whether the request's plan binds a mirror, or hands it out with `return
    private_work()`, either of which hides the request's bag from every check inside: such
    a block goes through `fail_closed.private_answer`, or is counted in `_PLAIN_PRIVATE`
    with the reason it loses no mark. The census sees only those two forms: a block chosen
    by an `if` statement, or entered in a helper of its own, is its author's to route
    through `private_answer`."""
    found: Counter[tuple[str, str]] = Counter()
    for path in (ROOT / "server").rglob("*.py"):
        if "private_work" in (source := path.read_text()):
            relative = path.relative_to(ROOT).as_posix()
            found.update((relative, f) for f in _chosen_private_work(ast.parse(source)))
    assert found == Counter({key: count for key, (count, _why) in _PLAIN_PRIVATE.items()})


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
