"""Two Go constructors can register different implementations of one operation."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings
from server.code.app.search.go_registrations import place_go_registrations
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.extract import bounded_parse, lang_go
from server.code.domain.extract.lang_go import parse_go
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from server.code.store.index import CodeRepo
from server.observability import degradations
from server.settings import settings
from tests.unit.code_search_world import chunk_row
from tests.unit.test_code_go_method_path import _pin
from tests.unit.test_code_ranked_calls import _order
from tests.unit.test_code_related_methods import _state

_HEAD = "b" * 40
_QUERY = (
    "I have a wire.Router named bus. I am comparing bus.Fold and bus.Straight. "
    'After I call bus.Send("ch", "hi"), what does each destination receive?'
)
_SOURCES = {
    "router.go": b"""package wire

type Sink interface { Send(string) }
type slot struct { out Sink }
type Router struct { entries map[string]slot }
func (r *Router) add(s Sink, key string) { r.entries[key] = slot{s} }
func (r *Router) Send(key, data string) {
    target := r.entries[key]
    target.out.Send(data)
}
""",
    "fold.go": b"""package wire

type folder struct { text string }
func buildFold() *folder { return &folder{} }
func (r *Router) Fold(key string) { r.foldAt(key) }
func (r *Router) foldAt(key string) {
    r.add(buildFold(), key)
}
func (f *folder) Send(s string) {
    result := transform(s)
    f.text = result
}
func transform(s string) string { return "[" + s + "]" }
""",
    "plain.go": b"""package wire

type literal struct { text string }
func plain() *literal { return &literal{} }
func (r *Router) Straight(key string) { r.add(plain(), key) }
func (l *literal) Send(x string) { l.text = x }
type other struct {}
func (o *other) Send(x string) {}
""",
}


def _case(
    monkeypatch: pytest.MonkeyPatch, sources: dict[str, bytes] = _SOURCES
) -> tuple[Mock, _SearchState, list[CodeUnit]]:
    rows: dict[str, dict[str, Any]] = {}
    files = {}
    for path, data in sources.items():
        lines = data.decode().splitlines(keepends=True)
        files[path] = dict(
            indexed_commit=_HEAD, blob_sha=blob_sha(data), index_error="", loc=len(lines)
        )
        for sym in parse_go(path, data).symbols:
            if sym.kind != "function" and sym.name != "Router":
                continue
            name = sym.qualified_name.partition("::")[2]
            rows[name] = {
                **chunk_row(name, path, sym.qualified_name, sym.start_line),
                "kind": "function" if sym.kind == "function" else "class_skeleton",
                "symbol_ids": [sym.id],
                "content": "".join(lines[sym.start_line - 1 : sym.end_line]),
                "end_line": sym.end_line,
            }

    repo = Mock(spec_set=CodeRepo)
    repo.state_with_clock.return_value = (
        {"code-packets": {"git_head": {"value": _HEAD, "version": 1}}},
        1,
    )
    repo.file_rows_for_paths.return_value = files
    repo.symbol_spans_by_ids.side_effect = lambda org, ns, ids, **kw: [
        dict(r, symbol_id=r["symbol_ids"][0], qualified_name=r["scope"], extent_commit=_HEAD)
        for r in rows.values()
        if r["symbol_ids"][0] in ids
    ]
    repo.definition_chunks.side_effect = lambda org, ns, model, keys: [
        r for r in rows.values() if (r["path"], r["scope"]) in keys
    ]
    repo.function_chunk_starts.side_effect = lambda org, ns, model, keys, **kw: {
        k: k[2] for k in keys
    }
    repo.symbol_stats.return_value = {}
    monkeypatch.setattr(script_bindings, "verified_sources", AsyncMock(return_value=sources))
    monkeypatch.setattr(graph, "_HELPER_SECONDS", 30)

    st = _state()
    names = [
        "Router::foldAt",
        "Router",
        "Router::Straight",
        "Router::Fold",
        "other::Send",
        "Router::Send",
        "Router::add",
    ]
    ranked = [unit_from_chunk(rows[name], score=1 / i) for i, name in enumerate(names, 1)]
    for i, u in enumerate(ranked, 1):
        u.via, u.lexical_rank = "both", i
    _pin(st, ranked[1])
    st.ranked_symbols = {u.unit_id: rows[u.unit_id]["symbol_ids"] for u in ranked}
    return repo, st, ranked


@pytest.mark.parametrize(
    "question",
    [
        _QUERY,
        _QUERY.replace(
            "what does each destination receive?", "what payload does it get in each test?"
        ),
    ],
)
async def test_registered_types_select_the_two_methods_and_their_input_helper(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    # Score assignment starts from the slots after file saturation.
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    repo, st, rows = _case(monkeypatch)
    order = await _order(repo, st, rows, question, 5)
    assert order[:2] == rows[:2]
    assert [u.unit_id for u in order[2:5]] == ["folder::Send", "literal::Send", "transform"]
    assert all(u.via == "connectivity" for u in order[2:5])
    assert st.body_group == tuple(u.unit_id for u in order[2:5])
    assert st.work["called_helpers"] == 3
    assert [u.unit_id for u in order[5:]] == [u.unit_id for u in rows[2:]]
    assert [u.score for u in order] == [u.score for u in rows] + [rows[-1].score] * 3
    assert st.result.pool == order

    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*cards[:2], *order[2:5]]))
    await _serve_page(
        repo,
        "acme",
        "code-packets",
        st,
        order,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=question,
    )
    assert st.result.tokens_returned <= cap
    assert [u.body for u in st.result.units[2:]] == [u.body for u in order[2:5]]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("named bus", "named another"),
        _QUERY.replace("bus.Fold", "other.Fold"),
        _QUERY.replace("bus.Send", "other.Send"),
        _QUERY.replace("bus.Fold", "bus.Fold()"),
        _QUERY.replace("bus.Fold", '"bus.Fold"'),
        _QUERY.replace("bus.Straight", "bus.Fold"),
        _QUERY.replace("what does each destination receive?", "where are the tests?"),
        _QUERY.replace("what does each destination receive?", "which methods call it?"),
        _QUERY + " Show the tests.",
    ],
)
async def test_other_questions_keep_their_hits_without_a_walk(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    order = await _order(repo, st, rows, query, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.body_group
    repo.state_with_clock.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("plain.go", "r.add(plain()", "r.add(plain().alias"),
        ("plain.go", "r.add(plain()", "r.add(buildFold()"),
        ("plain.go", "r.add(plain()", "r.addOther(plain()"),
        ("plain.go", "func plain() *literal", "func plain() Sink"),
        ("plain.go", "func plain()", "func otherFactory()"),
        ("plain.go", "Send(x string)", "Send(x int)"),
        ("router.go", "target.out.Send(data)", "go target.out.Send(data)"),
        ("router.go", "target.out.Send(data)", "target.out.Send(data); target.out.Send(data)"),
        ("router.go", "target.out.Send(data)", "target = another; target.out.Send(data)"),
        ("router.go", "target.out.Send(data)", "other.Send(data)"),
        ("router.go", "target := r.entries[key]", "target := slot{}"),
        ("router.go", "add(s Sink,", "add(s Alternate,"),
        ("router.go", "Send(key, data string)", "Send(key, data string, other Sink)"),
    ],
)
async def test_one_unverified_choice_or_receiver_keeps_the_whole_order(
    monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str
) -> None:
    data = _SOURCES[path].replace(old.encode(), new.encode())
    if "other Sink" in new:
        data = data.replace(b"target.out.Send(data)", b"other.Send(data)")
    repo, st, rows = _case(monkeypatch, {**_SOURCES, path: data})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.body_group and "called_helpers" not in st.work


@pytest.mark.parametrize("issue", ["split", "pinned", "constrained", "prior", "unknown"])
async def test_ambiguous_or_reserved_hits_do_not_read_more_code(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    hidden: list[CodeUnit] = []
    if issue == "split":
        hidden = [rows[2].model_copy(update={"unit_id": "part"})]
    elif issue == "pinned":
        _pin(st, rows[1], rows[2])
    elif issue == "constrained":
        st.constrained = True
    elif issue == "prior":
        st.work["called_helpers_ms"] = 1
    else:
        st.ranked_symbols.pop(rows[3].unit_id)
    result = await place_go_registrations(repo, "acme", "code-packets", st, rows, _QUERY, hidden)
    assert result is rows
    repo.state_with_clock.assert_not_awaited()


@pytest.mark.parametrize("issue", ["moved", "seed", "signature", "span", "clash", "expired"])
async def test_unverified_registrations_leave_no_partial_group(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    if issue == "moved":
        repo.state_with_clock.side_effect = [
            repo.state_with_clock.return_value,
            ({"code-packets": {"git_head": {"value": "c" * 40, "version": 2}}}, 2),
        ]
    elif issue == "seed":
        rows[2].body = rows[2].body.replace("plain()", "plain(key)")
    elif issue == "signature":
        st.ranked_symbols[rows[3].unit_id] = ["stale"]
    elif issue == "span":
        repo.function_chunk_starts.side_effect = None
        repo.function_chunk_starts.return_value = {}
    elif issue == "clash":
        rows.append(
            rows[4].model_copy(
                update={
                    "unit_id": "rival",
                    "symbol": "/.wire::literal::Send",
                    "path": "alternate.go",
                }
            )
        )
    else:
        monkeypatch.setattr(graph, "_HELPER_SECONDS", 0)
    with degradations.scoped():
        result = await place_go_registrations(repo, "acme", "code-packets", st, rows, _QUERY, [])
        if issue == "expired":
            assert st.work["called_helpers_deadline"] == 1
            assert not degradations.keepable()
    assert result is rows
    assert not st.body_group and not st.result.score_explanation_extra


async def test_a_read_refusal_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    repo, st, rows = _case(monkeypatch)
    repo.file_rows_for_paths.side_effect = PermissionError
    with pytest.raises(PermissionError):
        await _order(repo, st, rows, _QUERY, 5)


async def test_cold_setup_overlaps_verification_without_parsing_unverified_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, st, rows = _case(monkeypatch)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    parser = lang_go._parser
    parse = Mock(wraps=bounded_parse.parse)

    def load() -> Any:
        assert bounded_parse.LOCK_WAIT.get() is not None
        result = parser()
        loop.call_soon_threadsafe(started.set)
        return result

    async def verify(*args: Any) -> dict[str, bytes]:
        await asyncio.wait_for(started.wait(), timeout=5)
        parse.assert_not_called()
        return _SOURCES

    monkeypatch.setattr(lang_go, "_parser", load)
    monkeypatch.setattr(bounded_parse, "parse", parse)
    monkeypatch.setattr(bounded_parse, "cold", lambda: True)
    monkeypatch.setattr(bounded_parse, "start_if_cold", lambda: True)
    monkeypatch.setattr(script_bindings, "verified_sources", verify)
    order = await place_go_registrations(repo, "acme", "code-packets", st, rows, _QUERY, [])
    assert [u.unit_id for u in order[2:5]] == ["folder::Send", "literal::Send", "transform"]
    assert parse.call_count == len(_SOURCES)


@pytest.mark.parametrize("failure", [OSError, PermissionError])
@pytest.mark.parametrize("refused", [True, False])
async def test_failed_start_keeps_hits_and_cannot_hide_a_source_refusal(
    monkeypatch: pytest.MonkeyPatch, refused: bool, failure: type[OSError]
) -> None:
    repo, st, rows = _case(monkeypatch)
    loop = asyncio.get_running_loop()
    attempted = asyncio.Event()

    def fail() -> None:
        loop.call_soon_threadsafe(attempted.set)
        raise failure("parser unavailable")

    async def verify(*args: Any) -> dict[str, bytes]:
        await asyncio.wait_for(attempted.wait(), timeout=5)
        if refused:
            raise PermissionError("source refused")
        return _SOURCES

    monkeypatch.setattr(bounded_parse, "_idle", None)
    monkeypatch.setattr(bounded_parse, "_start", fail)
    monkeypatch.setattr(script_bindings, "verified_sources", verify)
    with degradations.scoped():
        order = place_go_registrations(repo, "acme", "code-packets", st, rows, _QUERY, [])
        if refused:
            with pytest.raises(PermissionError, match="source refused"):
                await order
        else:
            assert await order is rows
            assert not degradations.keepable()
    assert attempted.is_set() and bounded_parse.cold()
    repo.definition_chunks.assert_not_awaited()


async def test_implementations_keep_their_input_order_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = _SOURCES["fold.go"].replace(b"result := transform(s)", b"result := s")
    first: list[CodeUnit] = []
    later: list[CodeUnit] = []
    query = _QUERY.replace("bus.Fold and bus.Straight", "bus.Straight or bus.Fold")
    for depth, page in ((3, first), (8, later)):
        repo, st, rows = _case(monkeypatch, {**_SOURCES, "fold.go": plain})
        order = await _order(
            repo, st, rows, query if depth == 3 else query.replace(" ", "\n"), depth
        )
        assert st.body_group == ("literal::Send", "folder::Send")
        assert st.work["called_helpers"] == 2
        page.extend(order)
    assert first[:3] + later[3:] == first == later


@pytest.mark.parametrize(
    "dispatch", ["r.fallback.Send(data)", "target := r.fallback; target.Send(data)"]
)
async def test_an_unrelated_field_can_implement_the_same_interface(
    monkeypatch: pytest.MonkeyPatch, dispatch: str
) -> None:
    router = (
        _SOURCES["router.go"]
        .replace(b"entries map[string]slot", b"entries map[string]slot; fallback Sink")
        .replace(b"target := r.entries[key]\n    target.out.Send(data)", dispatch.encode())
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.body_group
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.parametrize(
    "dispatch",
    [
        "r.active = r.standby; r.active.Send(data)",
        "r.active = r.standby; target := r.active; target.Send(data)",
        "target := r.active; r.active = r.standby; r.active.Send(data)",
        'if key == "x" { r.active = r.standby }; r.active.Send(data)',
        "r = otherRouter; r.active.Send(data)",
        "*r = Router{active: r.standby}; r.active.Send(data)",
        'if key != "" { *r = Router{active:r.standby} }; r.active.Send(data)',
    ],
)
async def test_the_action_cannot_replace_the_registered_receiver(
    monkeypatch: pytest.MonkeyPatch, dispatch: str
) -> None:
    router = (
        _SOURCES["router.go"]
        .replace(b"entries map[string]slot", b"active Sink; standby Sink")
        .replace(b"r.entries[key] = slot{s}", b"r.active = s")
        .replace(b"target := r.entries[key]\n    target.out.Send(data)", dispatch.encode())
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.parametrize(
    "write,read",
    [
        ('"standby"', '"primary"'),
        ('"standby"', "key"),
        ("standby", "primary"),
        ("standby", "key"),
        ("key", "primary"),
        ("key", '"primary"'),
    ],
)
@pytest.mark.parametrize("local", [True, False])
async def test_fixed_keys_cannot_be_equated_by_the_receiver_type(
    monkeypatch: pytest.MonkeyPatch, write: str, read: str, local: bool
) -> None:
    dispatch = (
        f"target := r.entries[{read}]; target.out.Send(data)"
        if local
        else f"r.entries[{read}].out.Send(data)"
    )
    router = (
        _SOURCES["router.go"]
        .replace(b"r.entries[key] = slot{s}", b"r.entries[" + write.encode() + b"] = slot{s}")
        .replace(b"package wire", b'package wire\nconst standby = "b"\nconst primary = "a"')
        .replace(b"target := r.entries[key]\n    target.out.Send(data)", dispatch.encode())
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.parametrize("written", ["active", "standby", "act"])
@pytest.mark.parametrize(
    "dispatch",
    [
        "r.destinations.active.Send(data)",
        "target := r.destinations; target.active.Send(data)",
        "target := r.destinations.active; target.Send(data)",
    ],
)
async def test_nested_dispatch_preserves_the_selector_path(
    monkeypatch: pytest.MonkeyPatch, written: str, dispatch: str
) -> None:
    router = (
        _SOURCES["router.go"]
        .replace(
            b"type slot struct { out Sink }",
            b"type slots struct { active Sink; standby Sink; act Sink }",
        )
        .replace(b"entries map[string]slot", b"destinations slots")
        .replace(b"r.entries[key] = slot{s}", f"r.destinations.{written} = s".encode())
        .replace(b"target := r.entries[key]\n    target.out.Send(data)", dispatch.encode())
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    if written == "active":
        assert [u.unit_id for u in order[2:5]] == ["folder::Send", "literal::Send", "transform"]
    else:
        assert [u.unit_id for u in order] == [u.unit_id for u in rows]
        assert not st.body_group
        repo.definition_chunks.assert_not_awaited()


async def test_a_direct_dispatch_can_read_the_field_written_at_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _SOURCES["router.go"].replace(
        b"target := r.entries[key]\n    target.out.Send(data)", b"r.entries[key].out.Send(data)"
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order[2:5]] == ["folder::Send", "literal::Send", "transform"]


@pytest.mark.parametrize(
    "write",
    [
        "r.standby = s; r.active = &other{}",
        "r.active = &other{}",
        "r.active = s; r.active = &other{}",
        "r.standby, r.active = s, &other{}",
        "s = &other{}; r.active = s",
        "r.ignore(s)",
        "r.active = s; *r = Router{active:r.standby}",
        'if key != "" { var s Sink = &other{}; r.active = s }',
        'if key != "" { var s, t Sink = &other{}, nil; _ = t; r.active = s }',
    ],
)
async def test_only_the_registered_implementation_can_explain_the_dispatch(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    router = (
        _SOURCES["router.go"]
        .replace(b"entries map[string]slot", b"active Sink; standby Sink")
        .replace(b"r.entries[key] = slot{s}", write.encode())
        .replace(b"target := r.entries[key]\n    target.out.Send(data)", b"r.active.Send(data)")
    ) + b"func (r *Router) ignore(s Sink) { r.active = &other{} }\n"
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.body_group
    repo.definition_chunks.assert_not_awaited()


@pytest.mark.parametrize("member", ["out", "backup"])
@pytest.mark.parametrize(
    ("change", "key", "valid"),
    [
        ("", "item.name", True),
        ('item.name = "standby"', "item.name", False),
        ('item.name = "standby"; k := r.normalize(item.name)', "k", False),
        ("k := r.normalize(item.name); item.name = k", "k", True),
        ('k := r.normalize(item.name); k = "standby"', "k", False),
    ],
)
async def test_a_forwarded_registration_can_pack_the_value_into_a_named_member(
    monkeypatch: pytest.MonkeyPatch, member: str, change: str, key: str, valid: bool
) -> None:
    router = (
        (
            _SOURCES["router.go"]
            .replace(b"out Sink", b"out Sink; backup Sink; name string")
            .replace(b"map[string]slot", b"map[string]*slot")
            .replace(b"r.entries[key] = slot{s}", b"r.prepare(s, key)")
        )
        + f"""func (r *Router) prepare(s Sink, key string) *slot {{
    item := &slot{{name:key, {member}:s}}
    r.keep(item)
    return item
}}
func (r *Router) normalize(key string) string {{ return key }}
func (r *Router) keep(item *slot) {{
    if r.entries == nil {{ r.entries = make(map[string]*slot) }}
    {change}
    r.entries[{key}] = item
}}
""".encode()
    )
    repo, st, rows = _case(monkeypatch, {**_SOURCES, "router.go": router})
    order = await _order(repo, st, rows, _QUERY, 5)
    if member == "out" and valid:
        assert [u.unit_id for u in order[2:5]] == ["folder::Send", "literal::Send", "transform"]
    else:
        assert [u.unit_id for u in order] == [u.unit_id for u in rows]
        repo.definition_chunks.assert_not_awaited()


@pytest.mark.parametrize(
    ("fold", "plain"),
    [
        ("fold_linux.go", "plain.go"),
        ("fold_linux.go", "plain_windows.go"),
        ("fold.go", "plain_arm64.go"),
    ],
)
async def test_platform_specific_files_cannot_establish_a_common_build(
    monkeypatch: pytest.MonkeyPatch, fold: str, plain: str
) -> None:
    sources = {
        "router.go": _SOURCES["router.go"],
        fold: _SOURCES["fold.go"],
        plain: _SOURCES["plain.go"],
    }
    repo, st, rows = _case(monkeypatch, sources)
    start = Mock(side_effect=PermissionError("parser unavailable"))
    monkeypatch.setattr(bounded_parse, "_idle", None)
    monkeypatch.setattr(bounded_parse, "_start", start)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    assert not st.body_group
    start.assert_not_called()
    repo.definition_chunks.assert_not_awaited()
