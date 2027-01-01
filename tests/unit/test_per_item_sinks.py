"""The stores a content read's request writes keep nothing of a request that served a
per-item item: each store `per_item_sinks` names consults the mirror mark before it writes,
each op that stores a conversation's turns takes the per-item outcome of its reads, each
other op that stores a session's content is session content, and no export op marks a
request itself."""

from __future__ import annotations

import ast
import functools
import importlib
import inspect
import pathlib
import pkgutil
import textwrap
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import answers_cache, answers_entry
from server.core import request_work
from server.llm.cache import CachedLLMClient
from server.llm.client import LLMResult
from server.operations import per_item_sinks
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.model_cache_fake import CacheTables, settle

# The names whose read in a store's function is its check of the mark: the request's mark,
# an assistant answer's or ticket's `mirrored`, or a knowledge plan's `marked`, which the
# mark set.
_MARK_READS = {"mirror_marked", "mirrored", "marked"}
_SERVER = pathlib.Path(__file__).resolve().parents[2] / "server"


def _reads_the_mark(fn: Any) -> bool:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _MARK_READS:
            return True
        if isinstance(node, ast.Name) and node.id in _MARK_READS:
            return True
    return False


def _marks(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        isinstance(node.func, ast.Name)
        and node.func.id == "mark_mirrored"
        or isinstance(node.func, ast.Attribute)
        and node.func.attr == "mark_mirrored"
    )


def _calls_mark_mirrored(tree: ast.AST) -> bool:
    return any(_marks(node) for node in ast.walk(tree))


def _marking_calls(tree: ast.Module) -> list[str | None]:
    """The top-level function or class each `mark_mirrored` call of `tree` stands in, None
    for a call outside both."""
    return [
        getattr(top, "name", None) for top in tree.body for node in ast.walk(top) if _marks(node)
    ]


def _module_name(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(_SERVER.parent).with_suffix("").parts)


@functools.cache
def _marking_modules() -> frozenset[str]:
    """Every server module that marks a request as one that served a mirrored item."""
    return frozenset(
        _module_name(path)
        for path in _SERVER.rglob("*.py")
        if "mark_mirrored" in (text := path.read_text()) and _calls_mark_mirrored(ast.parse(text))
    )


def _imported(tree: ast.AST) -> set[str]:
    """The modules a module imports, at its top or in a function, and the names it imports
    from each, as modules where they are."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


@pytest.mark.parametrize(
    "store",
    [*per_item_sinks.SINKS, *per_item_sinks.SESSIONS],
    ids=lambda s: s.name,
)
def test_each_store_consults_the_mirror_mark(store: per_item_sinks.Store) -> None:
    fn = pkgutil.resolve_name(store.where)
    assert callable(fn), store.where
    assert _reads_the_mark(fn), f"{store.where} writes without consulting the mirror mark"


@pytest.mark.parametrize("op", sorted(per_item_sinks.SESSION_OPS))
def test_each_session_store_op_is_session_content(op: str) -> None:
    assert OPERATIONS_BY_NAME[op].session_content


def test_each_turn_op_takes_its_outcome_through_the_census() -> None:
    """The ops that store a conversation's turns store each with its per-item outcome
    (`Operation.stores_turns`), through the store the session census names, and rely on no
    client's session rule."""
    turns = {name for name, op in OPERATIONS_BY_NAME.items() if op.stores_turns}
    assert turns == {"conversation.append", "conversation.import", "conversation.save_message"}
    assert not turns & set(per_item_sinks.SESSION_OPS)
    wheres = {store.where for store in per_item_sinks.SESSIONS}
    assert "server.memory.app.labels:turn_label" in wheres


def test_every_export_op_is_in_the_census() -> None:
    exports = {n for n in OPERATIONS_BY_NAME if "export" in n or n.endswith(".snapshot")}
    assert exports == set(per_item_sinks.EXPORTS)


@pytest.mark.parametrize("op", sorted(per_item_sinks.EXPORTS))
def test_no_export_op_marks_its_request(op: str) -> None:
    """An export op's handler module neither marks its request nor reads through a module
    that does: an export that read a mirror would store or hand on per-item content no
    one checked, so a new read of one fails here first. An audit row listed under a
    per-item item marks the request too, once the item's list admits the caller
    (`audit_label.served`). `request_work` reads no mirror itself
    (`test_request_work_marks_a_request_only_with_a_mark_a_read_made`)."""
    module = importlib.import_module(OPERATIONS_BY_NAME[op].handler.__module__)
    tree = ast.parse(inspect.getsource(module))
    assert not _calls_mark_mirrored(tree), f"{op} marks its request"
    marking = _marking_modules() - {"server.core.audit_label", "server.core.request_work"}
    assert not (_imported(tree) & marking), f"{op} reads through a mirror reader"


def test_request_work_marks_a_request_only_with_a_mark_a_read_made() -> None:
    """`request_work`, which every export op imports, calls `mark_mirrored` only in
    `note_rows`, with the mark a read through a marking module made inside `rows_apart`:
    what lets `test_no_export_op_marks_its_request` leave it out of the mirror readers.
    Fails when another of its functions marks a request, which ends that exemption."""
    assert _marking_calls(ast.parse(inspect.getsource(request_work))) == ["note_rows"]


def test_the_marking_modules_are_found() -> None:
    assert "server.knowledge.app.live_search" in _marking_modules()


class _Inner:
    provider, model = "fake", "m"

    async def complete(self, system: str, user: str, max_tokens: int = 1024, **kw: Any) -> Any:
        return LLMResult(text="answer", tokens_in=1, tokens_out=1, provider="fake", model="m")


async def test_a_marked_request_keeps_no_model_completion() -> None:
    fake = CacheTables()
    with request_work.bind(request_work.RequestWork()):
        request_work.mark_mirrored()
        await CachedLLMClient(_Inner(), org="acme", ch=fake).complete("s", "a prompt")
    await settle()
    assert fake.rows == {}
    await CachedLLMClient(_Inner(), org="acme", ch=fake).complete("s", "a prompt")
    await settle()
    assert len(fake.rows) == 1


async def test_a_marked_request_keeps_no_code_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import degradations
    from server.settings import settings

    stored: list[Any] = []

    async def store(ctx: Any, row: Any) -> None:
        stored.append(row)

    async def not_gone(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(answers_cache, "_store_then_check", store)
    monkeypatch.setattr(answers_cache, "_answer_may_be_gone", not_gone)
    monkeypatch.setattr(answers_cache, "_entry_row", lambda ctx, **kw: kw)
    monkeypatch.setattr(settings, "code_ask_negative_cache_ttl_s", 600)
    result = answers_entry.AskResult(source="abstained", abstain=True, abstain_reason="no_evidence")
    ctx = SimpleNamespace(index_head="h" * 40)

    degradations.begin()
    with request_work.bind(request_work.RequestWork()):
        request_work.mark_mirrored()
        await answers_cache._remember(ctx, result, None)
    assert stored == []
    with request_work.bind(request_work.RequestWork()):
        await answers_cache._remember(ctx, result, None)
    assert stored == [{"kind": "negative", "abstain_reason": "no_evidence"}]
