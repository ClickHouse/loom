"""A snapshot needs the same collection at mutation and at invocation."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import from_files

_SOURCE = """\
export function makeQueue() {
  let activeHandlers = new Map()
  let newHandlers = activeHandlers
  function separate() {
    if (newHandlers === activeHandlers) {
      newHandlers = new Map()
      activeHandlers.forEach((handler, id) => { newHandlers.set(id, handler) })
    }
  }
  function register(id, handler) {
    separate()
    newHandlers.set(id, handler)
    return function cancel() {
      separate()
      newHandlers.delete(id)
    }
  }
  function flush() {
    const frozen = (activeHandlers = newHandlers)
    frozen.forEach(handler => { handler() })
  }
  return { register, flush }
}
"""
_QUERY = (
    "A callback still runs when its registration is removed. "
    "Where does the queue isolate active handlers during a flush?"
)
_REV = "c" * 40
_PATH = "lib/queue.ts"


async def _check(text, query=_QUERY):
    src = {_PATH: text, "lib/notes.ts": "export function cancelCallback() { return false }\n"}
    files, results = [], []
    for path, code in src.items():
        name = code.split("(")[0].split()[-1]
        symbol = path[:-3].replace("/", ".") + "::" + name
        files.append(
            dict(
                path=path,
                size_bytes=len(code.encode()),
                indexed_commit=_REV,
                loc=code.count("\n") + 1,
                declarations=[
                    dict(
                        name=name,
                        qualified_name=symbol,
                        tier="treesitter",
                        kind="function",
                        start_line=1,
                        end_line=len(code.splitlines()),
                    )
                ],
            )
        )
        results.append(
            dict(
                namespace="code-work",
                path=path,
                symbol=symbol,
                via="both",
                body="1\t" + code.splitlines()[0] + "\n",
                granularity="preview",
                elided=False,
                kind="function",
                start_line=1,
                end_line=1,
                next="code.read expected_commit=" + _REV,
            )
        )
    stamp = dict(status="fresh", commit=_REV)
    catalog = from_files(
        "org",
        "code-work",
        dict(files=files, as_of=stamp, total=2, truncated=False),
        extension=".ts",
    )
    assert catalog
    preview = dict(results=results, as_of=stamp, retrieval_risk="low")
    client = CodeClient(Mock(org="org", transport=Mock(post=AsyncMock(return_value=preview))))
    assert not (await client.file_selection(query, namespace="code-work")).shortlist
    eager = catalog.with_sources(src, expected_commit=_REV)
    lazy = catalog.defer_sources(Mock(return_value=src), expected_commit=_REV)
    assert eager and lazy
    assert not eager.shortlist(query, expected_commit=_REV)
    first = await client.file_selection(query, namespace="code-work", sources=eager)
    second = await client.file_selection(query, namespace="code-work", sources=lazy)
    assert first.shortlist == second.shortlist
    return first.shortlist


@pytest.mark.parametrize("direct", [False, True])
async def test_the_same_snapshot_is_copied_mutated_and_invoked(direct):
    text = _SOURCE
    if direct:
        text = text.replace(
            "newHandlers = new Map()\n      activeHandlers.forEach((handler, id) => { newHandlers.set(id, handler) })",
            "newHandlers = new Map(activeHandlers)",
        )
    assert await _check(text) == (_PATH,)


@pytest.mark.parametrize(
    "old,new",
    [
        ("handler()", "save(handler)"),
        ("handler()", "other()"),
        ("newHandlers ===", "newHandlers !=="),
        ("newHandlers.set(id, handler) })", "newHandlers.set(id, id) })"),
        ("activeHandlers.forEach", "others.forEach"),
        ("frozen.forEach", "others.forEach"),
        ("activeHandlers = newHandlers", "activeHandlers = others"),
        ("let newHandlers = activeHandlers", "let newHandlers = others"),
        ("function flush()", "function flush(activeHandlers)"),
        ("function separate()", "function separate(newHandlers)"),
        ("newHandlers.delete", "activeHandlers.delete"),
        ("function cancel() {", "function cancel() { newHandlers.delete(id);"),
        ("function cancel() {", "function cancel() { id += 1;"),
        ("function cancel() {", "function cancel() { activeHandlers.clear();"),
        (
            "function register(id, handler) {",
            "function register(id, handler) { newHandlers.clear();",
        ),
        ("new Map()", "newMap()"),
        ("makeQueue()", "makeQueue(Map)"),
        ("newHandlers.delete(id)", "newHandlers.delete(another)"),
        ("newHandlers.set(id, handler)\n    return", "newHandlers.set(id, id)\n    return"),
        (
            "separate()\n      newHandlers.delete",
            "let id = other; separate()\n      newHandlers.delete",
        ),
        ("const frozen", "return; const frozen"),
        ("function flush() {", "function flush(others) { newHandlers = others;"),
        ("const frozen", "newHandlers = new Map(); const frozen"),
        ("const frozen", "newHandlers.clear(); const frozen"),
        ("function cancel() {", "function cancel() { return;"),
        ("separate()\n      newHandlers.delete", "newHandlers.delete"),
        ("newHandlers.delete(id)", "other.delete(id)"),
        ("newHandlers.delete(id)", "newHandlers.has(id)"),
        ("separate()\n    newHandlers.set", "newHandlers.set"),
    ],
)
async def test_comments_unrelated_collections_and_shadowed_inputs_do_not_count(old, new):
    assert old in _SOURCE
    assert not await _check(_SOURCE.replace(old, new))


async def test_a_different_requested_operation_is_not_a_snapshot():
    for verb in [
        "persist",
        "encrypt",
        "restore a snapshot of",
        "log a snapshot of",
        "serialize a snapshot of",
    ]:
        assert not await _check(_SOURCE, _QUERY.replace("isolate", verb))


async def test_ordinary_function_cannot_use_a_snapshot_request_to_skip_the_owner_check():
    assert not await _check(
        "export function flush(handlers) { if (handlers.activeHandlers && queue.enabled) return logRemovedCallback(handlers) }\n"
    )
