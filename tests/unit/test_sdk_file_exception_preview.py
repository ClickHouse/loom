"""A wrapper suggestion needs the same field on both sides of an indexed call."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import FileSelection, LinkedPair
from loom.file_sources import SourceCatalog

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_WORK = "lib/jobs.py"
_ERROR = "lib/failures.py"
_TRY = """from .failures import mark_failure

class Worker:
    def send_batch(self, parcel):
        printer = self.device()
        with mark_failure(parcel=parcel):
            status = printer.write(parcel)
        return status
"""
_CATCH = """import contextlib

class PrintFailure(Exception):
    def __init__(self, *, parcel=None):
        self.parcel = parcel

@contextlib.contextmanager
def mark_failure(parcel=None):
    try:
        yield
    except PrintFailure as failure:
        if parcel is not None:
            failure.parcel = parcel
        raise failure
"""
_QUESTION = (
    "Our printer raises PrintFailure without a parcel, but the operator can read fault.parcel. "
    "Where does the worker wrap the printer call and how is the exception updated?"
)
_FILES = {_WORK: _TRY, _ERROR: _CATCH}
_LINKS = ((0, 1, 1, 2),)
pytestmark = pytest.mark.asyncio


def _source(
    files: dict[str, str], links: tuple[tuple[int, int, int, int], ...] = _LINKS
) -> SourceCatalog:
    catalog = _catalog(files, links)
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local is not None
    return local


async def _preview(query: str = _QUESTION, **overrides: Any) -> FileSelection:
    lines = _CATCH.splitlines()
    row = dict(
        path=_ERROR,
        start_line=4,
        end_line=5,
        symbol="lib.failures::PrintFailure::__init__",
        kind="function",
        body="".join(f"{n}\t{lines[n - 1]}\n" for n in (4, 5)),
        granularity="preview",
        elided=False,
        via="both",
        next=f"code.read expected_commit={_REV}",
    )
    row.update(overrides)
    reply = dict(as_of=dict(status="fresh", commit=_REV), retrieval_risk="low", results=[row])
    agent = Mock(org="main")
    agent.transport.post = AsyncMock(return_value=reply)
    result = await CodeClient(agent).file_selection(query, namespace="code-parcel")
    agent.transport.post.assert_awaited_once()
    return result


@pytest.mark.parametrize("query", [_QUESTION, _QUESTION.replace(" without a parcel", "")])
async def test_only_an_open_preview_with_source_can_suggest_the_wrapper(query: str) -> None:
    choice = await _preview(query)
    src = _source(_FILES)
    assert not choice.shortlist
    assert not src.shortlist(query, expected_commit=_REV)
    assert not choice.linked_pair(query, sources=src, expected_commit=_REV)
    assert not choice.candidate_lines(query, sources=src, texts=_FILES, expected_commit=_REV)
    assert choice.inspect_preview(query, sources=src, texts=_FILES, expected_commit=_REV) == (
        LinkedPair(_WORK, _ERROR, "indexed_call"),
        (),
    )
    assert not choice.shortlist


@pytest.mark.parametrize(
    ("part", "replacement"),
    [
        ("parcel,", "token,"),
        ("fault.parcel", "fault.batch"),
        ("worker", "manager"),
        ("printer call", "database call"),
        ("wrap", "schedule"),
        ("exception updated", "exception logged"),
        ("exception updated", "exception message updated"),
        ("exception updated", "exception updated with a code"),
        ("exception updated", "exception setup"),
        ("worker wrap the printer", "printer wrap the worker"),
        ("worker", "asynchronous worker"),
        ("worker", "background worker"),
        ("the exception", "a different exception"),
        ("worker", "worker in one file"),
        ("call and", "call without imports and"),
        ("call and", "call in tests and"),
    ],
)
async def test_different_action_or_scope_is_not_a_wrapper(part: str, replacement: str) -> None:
    query = _QUESTION.replace(part, replacement)
    assert query != _QUESTION
    choice = await _preview(query)
    assert not choice.inspect_preview(
        query, sources=_source(_FILES), texts=_FILES, expected_commit=_REV
    )[0]


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_WORK, ".failures", ".other"),
        (
            _WORK,
            "with mark_failure",
            "if parcel is not None:\n            return self.submit(parcel)\n        with mark_failure",
        ),
        (
            _WORK,
            "with mark_failure",
            "if parcel:\n            raise ValueError()\n        with mark_failure",
        ),
        (
            _WORK,
            "printer = self.device()\n"
            "        with mark_failure(parcel=parcel):\n            status = printer.write(parcel)",
            "with mark_failure(parcel=parcel):\n            status = printer.write(parcel)\n"
            "        printer = self.device()",
        ),
        (_WORK, "with mark_failure", "mark_failure = other\n        with mark_failure"),
        (_WORK, "(parcel=parcel)", "(parcel=other)"),
        (_WORK, "printer.write(parcel)", "printer.write(item)"),
        (_WORK, "class Worker", "mark_failure = other\nclass Worker"),
        (_ERROR, "@contextlib.contextmanager", "@unrelated"),
        (_ERROR, "except PrintFailure", "except Exception"),
        (_ERROR, "failure.parcel", "other.parcel"),
        (_ERROR, "failure.parcel", "failure.batch"),
        (_ERROR, "is not None", "is None"),
        (_ERROR, "raise failure", "raise Exception()"),
        (_ERROR, "mark_failure(parcel=None)", "mark_failure(parcel=0)"),
        (_ERROR, "yield", "return"),
    ],
)
async def test_call_and_write_must_be_in_the_checked_bodies(path: str, old: str, new: str) -> None:
    files = {**_FILES, path: _FILES[path].replace(old, new)}
    assert files != _FILES
    choice = await _preview()
    assert not choice.inspect_preview(
        _QUESTION, sources=_source(files), texts=files, expected_commit=_REV
    )[0]


async def test_missing_or_competing_link_leaves_the_pair_open() -> None:
    choice = await _preview()
    more = _TRY + _TRY[_TRY.index("    def") :].replace("send_batch", "resend_batch")
    files = {**_FILES, _WORK: more}
    for links in ((), (*_LINKS, (0, 2, 1, 2))):
        index = _source(files, links)
        assert not choice.inspect_preview(
            _QUESTION, sources=index, texts=files, expected_commit=_REV
        )[0]


async def test_supplied_text_must_match_the_preview_and_digest() -> None:
    index = _source(_FILES)
    fresh = await _preview()
    for path in _FILES:
        changed = {**_FILES, path: _FILES[path] + "\n"}
        assert not fresh.inspect_preview(
            _QUESTION, sources=index, texts=changed, expected_commit=_REV
        )[0]
    assert fresh.preview
    for bad in (
        await _preview(end_line=6),
        await _preview(symbol="lib.failures::Other::__init__"),
        await _preview(body=fresh.preview["results"][0]["body"].replace("self", "that")),
    ):
        assert not bad.inspect_preview(
            _QUESTION, sources=index, texts=_FILES, expected_commit=_REV
        )[0]


async def test_a_modifier_cannot_be_dropped_to_pick_a_different_caller() -> None:
    files = {**_FILES, "lib/backup.py": _TRY.replace("class Worker", "class BackgroundWorker")}
    local = _source(files, (*_LINKS, (2, 1, 1, 2)))
    q = _QUESTION.replace("worker", "background worker")
    choice = await _preview(q)
    assert not choice.inspect_preview(q, sources=local, texts=files, expected_commit=_REV)[0]


async def test_a_guard_on_a_member_can_precede_the_wrapped_call() -> None:
    files = {
        **_FILES,
        _WORK: _TRY.replace(
            "with mark_failure",
            "if not valid(parcel.label):\n            raise ValueError()\n        with mark_failure",
        ),
    }
    choice = await _preview()
    assert choice.inspect_preview(
        _QUESTION, sources=_source(files), texts=files, expected_commit=_REV
    )[0] == LinkedPair(_WORK, _ERROR, "indexed_call")


@pytest.mark.parametrize(
    "prefix",
    [
        "ready = parcel is not None\nif ready:",
        "item = parcel\nif item is not None:",
        "if True:",
        "if not valid(parcel):",
        "if not valid(parcel.tag, parcel is None):",
        "if not valid(parcel.tag) or parcel is not None:",
    ],
)
async def test_unknown_guards_may_exclude_every_nonempty_argument(prefix: str) -> None:
    before = prefix.replace("\n", "\n        ") + "\n            raise ValueError()\n        "
    files = {**_FILES, _WORK: _TRY.replace("with mark_failure", before + "with mark_failure")}
    choice = await _preview()
    assert not choice.inspect_preview(
        _QUESTION, sources=_source(files), texts=files, expected_commit=_REV
    )[0]
