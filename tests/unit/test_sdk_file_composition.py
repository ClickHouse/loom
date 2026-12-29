"""A wrapper chain must pass the mapped functions to the fold in the requested order."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom import file_behaviors
from loom.code import CodeClient
from loom.file_catalog import FileCatalog, from_files

_REV = "a" * 40
_SETUP, _FOLD = "src/setup.ts", "src/layers.ts"
_ASK = (
    "We added several interceptors. Where do they wrap the send method, "
    "and where is the wrapping order set so the first interceptor is outermost?"
)
_SOURCE = {
    _SETUP: """import combine from './layers'
import type { Interceptor, Channel } from './types'

export default function attach(): Channel
export default function attach(...interceptors: Interceptor[]) {
  return open => (host, port) => {
    const channel = open(host, port)
    let send = () => { throw new Error("not ready") }
    const api = { receive: channel.receive, send: msg => send(msg) }
    const callbacks = interceptors.map(build => build(api))
    send = combine<typeof send>(...callbacks)(channel.send)
    return { ...channel, send }
  }
}
""",
    _FOLD: """type Step = (...values: any[]) => any

export default function combine(step: Step): Step
export default function combine(...steps: Step[]) {
  if (steps.length === 0) { return (arg: any) => arg }
  if (steps.length === 1) { return steps[0] }
  return steps.reduce((outer, inner) => (...values: any[]) => outer(inner(...values)))
}
""",
}


def _catalog(
    texts: dict[str, str],
    *,
    links: bool = True,
    stale: str = "",
    duplicate: str = "",
    alternate: str = "",
    omitted: bool = False,
    names: tuple[str, str] = ("attach", "combine"),
) -> FileCatalog:
    files: list[dict[str, Any]] = []
    for index, (path, text) in enumerate(texts.items()):
        declarations = []
        calls: list[list[int | str]] = []
        if path.endswith(("setup.ts", "layers.ts")):
            name = names[0] if path.endswith("setup.ts") else names[1]
            start = 1 + text[: text.rindex("export default function")].count("\n")
            row = dict(
                name=name,
                qualified_name=path[:-3].replace("/", ".") + "::" + name,
                start_line=start,
                end_line=len(text.splitlines()) - int(path == stale),
                tier="treesitter",
                kind="function",
            )
            declarations = [row] * (2 if path == duplicate else 1)
            if path.endswith("setup.ts") and links:
                calls = [[0, index + 1, 0, "calls"]]
        files.append(
            dict(
                path=path,
                declarations=declarations,
                links=calls,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                indexed_commit=_REV,
            )
        )
    if alternate:
        files[0]["links"] = [[0, 1, 0, alternate]]
    if omitted:
        for file in files:
            del file["links"]
    catalog = from_files(
        "org",
        "source",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_REV)
        ),
        include_links=True,
    )
    assert catalog
    return catalog


def _check(
    texts: dict[str, str], query: str = _ASK, *, read: bool = True, **options: Any
) -> tuple[str, ...]:
    catalog = _catalog(texts, **options)
    reads = []

    def load(revision: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((revision, paths))
        return texts

    eager = catalog.with_sources(texts, expected_commit=_REV)
    lazy = catalog.defer_sources(load, expected_commit=_REV)
    assert eager and lazy
    assert not catalog.shortlist(query, expected_commit=_REV)
    assert not lazy.shortlist(query, expected_commit="d" * 40)
    assert not reads
    result = eager.shortlist(query, expected_commit=_REV)
    assert lazy.shortlist(query, expected_commit=_REV) == result
    assert lazy.shortlist(query, expected_commit=_REV) == result
    assert catalog.source_paths_for(query, expected_commit=_REV) == (tuple(texts) if read else ())
    assert reads == ([(_REV, tuple(texts))] if read else [])
    return result


@pytest.mark.parametrize(
    ("direction", "call", "outside"),
    [
        ("reduce", "outer(inner(...values))", "first"),
        ("reduceRight", "outer(inner(...values))", "last"),
        ("reduce", "inner(outer(...values))", "last"),
        ("reduceRight", "inner(outer(...values))", "first"),
    ],
)
def test_the_order_depends_on_the_iteration_and_the_two_operands(
    direction: str, call: str, outside: str
) -> None:
    texts = {
        **_SOURCE,
        _FOLD: _SOURCE[_FOLD].replace("reduce", direction).replace("outer(inner(...values))", call),
    }
    query = _ASK.replace("first", outside)
    assert _check(texts, query) == (_SETUP, _FOLD)
    assert not _check(texts, query.replace("outermost", "innermost"))


@pytest.mark.parametrize(
    "query",
    [
        "I registered a chain of filters. Where do they wrap the original forward function, and where does their composition place the last layer on the inside?",
        "I registered multiple filters. Where do they decorate forward, and where is the nesting set with the first on the outside?",
    ],
)
def test_the_names_come_from_the_rest_parameter_and_the_final_property(query: str) -> None:
    texts = {
        path: text.replace("interceptors", "filters")
        .replace("send", "forward")
        .replace("combine<typeof forward>", "combine")
        .replace("values", "xs")
        for path, text in _SOURCE.items()
    }
    assert _check(texts, query) == (_SETUP, _FOLD)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_SETUP, "'./layers'", "'./elsewhere'"),
        (_SETUP, "import combine", "import type combine"),
        (_SETUP, "open =>", "combine =>"),
        (_SETUP, "host, port", "interceptors, port"),
        (_SETUP, "interceptors.map", "interceptors.reverse().map"),
        (_SETUP, "build => build(api)", "build => other(api)"),
        (_SETUP, "build => build(api)", "api => api(api)"),
        (_SETUP, "build => build(api)", "async build => build(api)"),
        (_SETUP, "interceptors.map(", "interceptors.map?.("),
        (_SETUP, "combine<typeof send>", "wrong<typeof send>"),
        (_SETUP, "...callbacks", "...callbacks.reverse()"),
        (_SETUP, "...callbacks", "...other"),
        (_SETUP, "send = combine", "if (false) send = combine"),
        (_SETUP, "send = combine", "callbacks.reverse(); send = combine"),
        (_SETUP, "send = combine", "const replace = interceptors.pop(); send = combine"),
        (_SETUP, "channel.send", "channel.receive"),
        (_SETUP, "channel.send", "other.send"),
        (_SETUP, "...channel, send", "send, ...channel"),
        (_SETUP, "...channel, send", "...channel, receive"),
        (_SETUP, "let send =", "const send ="),
        (_SETUP, "open(host, port)", "interceptors.reverse()"),
        (_SETUP, "const api", "const hidden = channel.send = other; const api"),
        (_SETUP, "open(host, port)", "open?.(host, port)"),
        (_SETUP, "msg => send(msg)", "msg => interceptors.reverse()"),
        (_SETUP, "msg => send(msg)", "msg => channel.send = other"),
        (_SETUP, "msg => send(msg)", "msg => send = other"),
        (_SETUP, "msg => send(msg)", "msg => eval(msg)"),
        (_SETUP, "throw new Error", "interceptors.reverse(); throw new Error"),
        (_SETUP, "return open", "return async open"),
        (_SETUP, "return open", "return (open = other)"),
        (_SETUP, "send = combine", "send = combine?."),
        (_SETUP, "combine from", "combine, { replace } from"),
        (_SETUP, "combine from", "different from"),
        (_SETUP, "...channel, send", "...channel, send, send: other"),
        (_SETUP, "const callbacks", "const [callbacks]"),
        (_FOLD, "steps.reduce(", "steps.reverse().reduce("),
        (_FOLD, "steps.reduce(", "steps.reduce?.("),
        (_FOLD, "return steps.reduce(", "steps.reverse(); return steps.reduce("),
        (_FOLD, "return steps.reduce(", "return /* steps.reduce */ other.reduce("),
        (_FOLD, "return steps.reduce(", "const ignored = steps.reduce("),
        (_FOLD, "length === 1", "length === 2"),
        (_FOLD, "outer(inner(...values))", "outer(inner(values))"),
        (_FOLD, "outer(inner(...values))", "outer(inner(...values), inner)"),
        (_FOLD, "outer(inner(...values))", '"outer(inner(...values))"'),
        (_FOLD, "outer(inner(...values))", "outer(inner(...values)) || inner"),
        (_FOLD, "(outer, inner)", "(outer, inner = outer)"),
        (_FOLD, "(outer, inner)", "async (outer, inner)"),
        (_FOLD, "values", "inner"),
        (_FOLD, "function combine(...", "function other(..."),
        (_FOLD, "default function combine(...", "default async function combine(..."),
        (_FOLD, "outer(inner(...values))", "outer?.(inner(...values))"),
        (_FOLD, "steps.reduce", "steps?.reduce"),
        (_FOLD, "steps.reduce", "steps.reduceRight"),
        (_FOLD, "outer, inner", "outer, outer"),
        (_FOLD, "steps.reduce", "unrelated("),
    ],
)
def test_the_chain_needs_every_binding_and_call_in_order(path: str, old: str, new: str) -> None:
    assert old in _SOURCE[path]
    assert not _check({**_SOURCE, path: _SOURCE[path].replace(old, new)})


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("interceptors", "plugins"),
        ("send", "receive"),
        ("send", "sends"),
        ("first", "last"),
        ("wrap the", "replace the"),
        ("outermost", "outside or inside"),
        ("order set", "order reversed"),
        ("is outermost", "is never outermost"),
        ("several interceptors", "a single interceptor"),
        ("several interceptors", "an interceptor"),
    ],
)
def test_the_report_must_name_both_roles_and_one_order(old: str, new: str) -> None:
    assert old in _ASK
    assert not _check(_SOURCE, _ASK.replace(old, new), read=new in {"receive", "sends", "last"})


@pytest.mark.parametrize("path", [_SETUP, _FOLD])
def test_the_edge_needs_one_current_declaration_at_each_end(path: str) -> None:
    assert not _check(_SOURCE, duplicate=path, read=False)
    assert not _check(_SOURCE, stale=path)


def test_without_a_call_or_a_parser_the_reader_stays_cold(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not _check(_SOURCE, links=False, read=False)
    assert not _check(_SOURCE, omitted=True, read=False)
    assert not _check(_SOURCE, alternate="inherits", read=False)
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: None)
    assert not _check(_SOURCE, read=False)


def test_the_source_budget_includes_unlinked_files() -> None:
    extra = {**_SOURCE, "other.ts": "//" + "x" * (128 * 1024)}
    assert not _check(extra, read=False)
    assert not _check({**_SOURCE, **{f"extra{i}.ts": "// extra" for i in range(31)}}, read=False)


def test_a_second_matching_pair_is_ambiguous() -> None:
    duplicate = {"alt/" + path: text for path, text in _SOURCE.items()}
    assert not _check({**_SOURCE, **duplicate})


def test_unverified_or_missing_bytes_cannot_supply_a_pair() -> None:
    catalog = _catalog(_SOURCE)
    assert not catalog.with_sources(_SOURCE, expected_commit="b" * 40)
    assert not catalog.with_sources({_FOLD: _SOURCE[_FOLD]}, expected_commit=_REV)
    assert not catalog.with_sources({**_SOURCE, _FOLD: _SOURCE[_FOLD][1:]}, expected_commit=_REV)


def test_a_direct_parameter_can_supply_the_base_object() -> None:
    setup = _SOURCE[_SETUP].replace("open => (host, port)", "channel")
    setup = setup.replace("    const channel = open(host, port)\n", "")
    setup = setup.replace('let send = () => { throw new Error("not ready") }', "let send: Step")
    assert _check({**_SOURCE, _SETUP: setup}) == (_SETUP, _FOLD)


def test_an_unrelated_order_question_keeps_the_ordinary_source_lookup() -> None:
    query = (
        "We added several rows. Where is the order of rows set, "
        "and where is the first item inside a row?"
    )
    catalog = _catalog(_SOURCE, links=False)
    assert catalog.source_paths_for(query, expected_commit=_REV) == tuple(_SOURCE)


@pytest.mark.parametrize("other", ["tests", "examples", "vendor"])
def test_an_auxiliary_module_cannot_supply_a_wrapper_pair(other: str) -> None:
    texts = {other + "/" + p: text for p, text in _SOURCE.items()}
    texts[_FOLD] = _SOURCE[_FOLD]
    catalog = _catalog(texts)
    assert not catalog.source_paths_for(_ASK, expected_commit=_REV)
    local = catalog.with_sources({p: texts[p] for p in catalog.source_paths}, expected_commit=_REV)
    assert local and not local.shortlist(_ASK, expected_commit=_REV)


def test_a_pronoun_matching_a_declaration_does_not_establish_order() -> None:
    names = ("they", "wrappingOrder")
    texts = {
        path: text.replace("attach", names[0]).replace("combine", names[1])
        for path, text in _SOURCE.items()
    }
    assert not _check(texts, _ASK.replace("first", "last"), names=names)
    assert _check(texts, names=names) == (_SETUP, _FOLD)
    texts["src/types.tsx"] = "export type Message = any\n"
    assert not _check(texts, _ASK.replace("first", "last"), names=names, read=False)


def test_mixed_sources_cannot_bypass_the_link_or_the_read_budget() -> None:
    texts = {**_SOURCE, "extra.py": "#" + "x" * 132_000}
    assert not _check(texts, links=False, read=False)


def test_the_property_name_is_case_sensitive() -> None:
    setup = _SOURCE[_SETUP].replace("send", "Send").replace("channel.receive", "channel.send")
    texts = {**_SOURCE, _SETUP: setup}
    assert not _check(texts)
    assert _check(texts, _ASK.replace("send", "Send")) == (_SETUP, _FOLD)


@pytest.mark.parametrize("links,misleading", [(False, False), (False, True), (True, True)])
async def test_a_preview_cannot_bypass_the_link_or_nesting_order(
    links: bool, misleading: bool
) -> None:
    texts = dict(_SOURCE)
    names = ("attach", "combine")
    if misleading:
        names = ("wrapSend", "wrappingOrder")
        texts[_SETUP] = "// Where do they wrap the send method\n" + texts[_SETUP].replace(
            "attach", names[0]
        )
        texts[_FOLD] = "// Set the wrapping order so the first interceptor is outermost\n" + texts[
            _FOLD
        ].replace("steps.reduce", "steps.reduceRight")
        texts = {p: text.replace("combine", names[1]) for p, text in texts.items()}
    await _check_preview(texts, names, _ASK, links=links)


async def test_preview_names_alone_cannot_prove_the_order() -> None:
    names = ("requestInterceptors", "sendMessage")
    texts = {
        path: text.replace("attach", names[0]).replace("combine", names[1])
        for path, text in _SOURCE.items()
    }
    query = (
        "We added several requestInterceptors. Where do they wrap the sendMessage method, "
        "and where is the wrapping order set so the last wrapper is outermost?"
    )
    await _check_preview(texts, names, query, links=False)


async def _check_preview(
    texts: dict[str, str], names: tuple[str, str], query: str, *, links: bool
) -> None:
    catalog = _catalog(texts, names=names, links=links)
    preview = {
        "as_of": {"status": "fresh", "commit": _REV},
        "retrieval_risk": "low",
        "results": [
            {
                "path": row.path,
                "symbol": row.qualified,
                "kind": row.kind,
                "via": "both",
                "start_line": row.start,
                "end_line": row.end,
                "body": f"{row.start}\t{texts[row.path].splitlines()[row.start - 1]}\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + _REV,
            }
            for name in names
            for row in catalog._owners[name]
        ],
    }
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    client = CodeClient(agent)
    read = Mock(return_value=texts)
    eager = catalog.with_sources(texts, expected_commit=_REV)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    assert eager and deferred
    assert not catalog.shortlist(query, expected_commit=_REV)
    assert not eager.shortlist(query, expected_commit=_REV)
    if links:
        assert eager.shortlist(_ASK.replace("first", "last"), expected_commit=_REV) == (
            _SETUP,
            _FOLD,
        )
    for local in (None, eager, deferred):
        result = await client.file_selection(query, namespace="source", sources=local)
        assert result.preview is preview and not result.shortlist
    read.assert_not_called()
