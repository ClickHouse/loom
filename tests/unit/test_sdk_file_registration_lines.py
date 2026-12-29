"""A suggestion can connect a registered default and a guard on the same option."""

from __future__ import annotations

import textwrap
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import FileSelection

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_OPTIONS = "lib/options.py"
_RUN = "lib/work.py"
_QUERY = (
    "Our @ship_order hook stops running for an expired cart. "
    "Which default does the decorator register, and where is it checked during shipping?"
)
_SET = (
    "SHIP_ORDER = 'ship_order'\n"
    "def ship_order(task, *, skip_expired=True):\n"
    "    return register(\n"
    "        task, SHIP_ORDER,\n"
    "        skip_expired=skip_expired,\n"
    "    )\n"
)
_GET = (
    "from .options import SHIP_ORDER\n"
    "\n"
    "def ready(store):\n"
    "    if not store:\n"
    "        return False\n"
    "    return store.ready\n"
    "\n"
    "\n"
    "def ship(store, cart):\n"
    "    before = cart.total()\n"
    "    for fn, options in store[SHIP_ORDER]:\n"
    "        if cart.expired and options['skip_expired']:\n"
    "            continue\n"
    "        before += fn(cart)\n"
    "    after = cart.total()\n"
    "    return after - before\n"
)
_FILES = {_OPTIONS: _SET, _RUN: _GET}
pytestmark = pytest.mark.asyncio


async def _choice(q: str, files: dict[str, str], **overrides: Any) -> FileSelection:
    src = files[_OPTIONS].splitlines()
    row = dict(
        path=_OPTIONS,
        start_line=2,
        end_line=len(src),
        symbol="lib.options::ship_order",
        kind="function",
        body="".join(f"{n}\t{src[n - 1]}\n" for n in (2, 3, 4)),
        granularity="preview",
        elided=False,
        via="both",
        next=f"code.read expected_commit={_REV}",
    )
    row.update(overrides)
    reply = dict(as_of=dict(status="fresh", commit=_REV), retrieval_risk="low", results=[row])
    agent = Mock(org="main")
    agent.transport.post = AsyncMock(return_value=reply)
    choice = await CodeClient(agent).file_selection(q, namespace="code-parcel")
    agent.transport.post.assert_awaited_once()
    return choice


async def test_registered_default_compares_a_guard_without_claiming_a_call() -> None:
    local = _catalog(_FILES, ()).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, _FILES)
    assert not local.shortlist(_QUERY, expected_commit=_REV)
    assert not choice.shortlist
    assert choice.linked_pair(_QUERY, sources=local, expected_commit=_REV) is None
    expected = ((_RUN, (9, 12)), (_OPTIONS, (2, 3, 5)))
    assert (
        choice.candidate_lines(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)
        == expected
    )
    assert choice.inspect_preview(_QUERY, sources=local, texts=_FILES, expected_commit=_REV) == (
        None,
        expected,
    )
    assert not choice.shortlist


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (_OPTIONS, "skip_expired=True", "skip_expired"),
        (_OPTIONS, "skip_expired=skip_expired", "skip_expired=not skip_expired"),
        (_OPTIONS, "skip_expired=skip_expired", "other=skip_expired"),
        (_OPTIONS, "skip_expired=skip_expired", "skip_expired=skip_expired, **overrides"),
        (_OPTIONS, "register(", "register(  #" + "é" * 64),
        (_RUN, ".options", "other"),
        (_RUN, "return after - before", "return after - before\nship = ready"),
        (_RUN, "if cart.expired", "if False"),
        (_RUN, "for fn", "SHIP_ORDER = 3\n    for fn"),
        (_RUN, "options['skip_expired']", "other['skip_expired']"),
        (_RUN, "options['skip_expired']", "options['skip_pending']"),
        (_RUN, "if cart", "options = {}\n        if cart"),
        (_RUN, "if cart", "if options['skip_expired']: continue\n        if cart"),
    ],
)
async def test_ambiguous_or_missing_option_is_not_evidence(
    path: str, before: str, after: str
) -> None:
    files = _FILES | {path: _FILES[path].replace(before, after)}
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, files)
    assert not choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("expired", "empty"),
        _QUERY.replace("checked", "written"),
        _QUERY.replace("default", "argument"),
        _QUERY.replace("where is it checked", "where is it checked in tests"),
    ],
)
async def test_the_request_must_support_the_option_and_its_read(query: str) -> None:
    local = _catalog(_FILES, ()).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(query, _FILES)
    assert not choice.candidate_lines(query, sources=local, texts=_FILES, expected_commit=_REV)


async def test_stale_declarations_sources_and_openings_are_rejected() -> None:
    local = _catalog(_FILES, ()).with_sources(_FILES, expected_commit=_REV)
    assert local
    choice = await _choice(_QUERY, _FILES)
    for path in _FILES:
        files = _FILES | {path: _FILES[path] + "# changed\n"}
        assert not choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)
    wrong = await _choice(_QUERY, _FILES, symbol="lib.options::other")
    assert not wrong.candidate_lines(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)
    stale = await _choice(_QUERY, _FILES, body="2\tdef other(opts):\n")
    assert not stale.candidate_lines(_QUERY, sources=local, texts=_FILES, expected_commit=_REV)


@pytest.mark.parametrize(
    ("lookup", "expected", "tail"),
    [
        ("get(SHIP_ORDER, ())", True, ""),
        ("get(SHIP_ORDER, ())", False, "ship = ready\n"),
        ("get(SHIP_ORDER, other)", False, ""),
        ("get(IGNORE, ())", False, ""),
    ],
)
async def test_the_only_visible_reader_must_consume_the_imported_key(
    lookup: str, expected: bool, tail: str
) -> None:
    text = _GET.replace("store[SHIP_ORDER]", "store." + lookup)
    files = _FILES | {_RUN: text + tail}
    lines = text.splitlines()
    args = dict(
        path=_RUN,
        start_line=9,
        end_line=len(lines),
        symbol="lib.work::ship",
        body="".join(f"{i}\t{lines[i - 1]}\n" for i in (9, 10, 11)),
    )
    choice = await _choice(_QUERY, files, **args)
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    actual = choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)
    assert actual == (((_OPTIONS, (2, 3, 5)), (_RUN, (9, 12))) if expected else ())


async def test_another_declarations_opening_cannot_speak_for_the_visible_reader() -> None:
    files = _FILES | {_RUN: _GET.replace("store[SHIP_ORDER]", "store.get(SHIP_ORDER, ())")}
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    lines = files[_RUN].splitlines()
    choice = await _choice(
        _QUERY,
        files,
        path=_RUN,
        start_line=3,
        end_line=6,
        symbol="lib.work::ship",
        body="".join(f"{i}\t{lines[i - 1]}\n" for i in (3, 4, 5)),
    )
    assert not choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)


async def test_visible_reader_cannot_choose_between_a_module_and_a_package() -> None:
    text = _GET.replace("store[SHIP_ORDER]", "store.get(SHIP_ORDER, ())")
    files = _FILES | {_RUN: text, "lib/options/__init__.py": "SHIP_ORDER = 'other'\n"}
    lines = text.splitlines()
    choice = await _choice(
        _QUERY,
        files,
        path=_RUN,
        start_line=9,
        end_line=16,
        symbol="lib.work::ship",
        body="".join(f"{i}\t{lines[i - 1]}\n" for i in (9, 10, 11)),
    )
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    assert not choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)


@pytest.mark.parametrize(
    "params",
    [
        "task, *, strict=False,",
        "task, strict=False, *,",
        "task, strict=False, /, *,",
    ],
)
async def test_an_explicit_request_for_a_different_parameter_wins_over_the_symptom(
    params: str,
) -> None:
    query = _QUERY.replace("decorator register", "decorator register for strict mode")
    text = _SET.replace("task, *,", params).replace(
        "skip_expired=skip_expired", "strict=strict, skip_expired=skip_expired"
    )
    files = _FILES | {_OPTIONS: text}
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    choice = await _choice(query, files)
    assert not choice.candidate_lines(query, sources=local, texts=files, expected_commit=_REV)


@pytest.mark.parametrize("shadow", ["", "    ship = None\n", "Dispatcher = None\n"])
async def test_reader_and_its_class_must_be_unambiguous(shadow: str) -> None:
    body = _GET[_GET.index("def ship") :].replace("def ship(", "def ship(self, ")
    text = (
        "from .options import SHIP_ORDER\nclass Dispatcher:\n"
        + textwrap.indent(body, "    ")
        + shadow
    )
    files = _FILES | {_RUN: text}
    local = _catalog(files, ()).with_sources(files, expected_commit=_REV)
    assert local
    src = text.splitlines()
    choice = await _choice(
        _QUERY,
        files,
        path=_RUN,
        start_line=3,
        end_line=10,
        symbol="lib.work::Dispatcher::ship",
        body="".join(f"{i}\t{src[i - 1]}\n" for i in (3, 4, 5)),
    )
    lines = choice.candidate_lines(_QUERY, sources=local, texts=files, expected_commit=_REV)
    assert bool(lines) == (not shadow)
