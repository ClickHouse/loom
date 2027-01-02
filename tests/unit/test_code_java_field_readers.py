"""A configured Java option can be applied by a different method in the class."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.extract.lang_java import parse_java
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from tests.unit.code_search_world import chunk_row
from tests.unit.test_code_ranked_calls import _order
from tests.unit.test_code_related_methods import _state

_HEAD = "e" * 40
_PATH = "lib/FrameRule.java"
_QUERY = (
    "I use decoder.rule(\"color\").whenEmpty().replaceWith('x'). "
    'What does decoder.read("  ") return?'
)
_CODE = """package lib;
public class FrameRule {
    private String replacement;
    /**
     * <pre>stream.rule("key").whenEmpty().<strong>replaceWith('z')</strong>;</pre>
     */
    public final FrameRule replaceWith(char ch) {
        replacement = String.valueOf(ch);
        return this;
    }
    String apply(String value) {
        if (value.isEmpty()) return clean(replacement);
        return value.trim();
    }
    public String current() { return replacement; }
}
"""


def _case(
    monkeypatch: pytest.MonkeyPatch, code: str = _CODE
) -> tuple[Mock, _SearchState, list[CodeUnit]]:
    data = code.encode()
    lines = code.splitlines(keepends=True)
    rows = {}
    for sym in parse_java(_PATH, data).symbols:
        if sym.kind == "function":
            rows[sym.name] = {
                **chunk_row(sym.name, _PATH, sym.qualified_name, sym.start_line),
                "symbol_ids": [sym.id],
                "kind": "function",
                "content": "".join(lines[sym.start_line - 1 : sym.end_line]),
                "end_line": sym.end_line,
            }
    repo = Mock(spec_set=CodeRepo)
    repo.state_with_clock.return_value = (
        {"code-packets": {"git_head": {"value": _HEAD, "version": 1}}},
        1,
    )
    repo.file_rows_for_paths.return_value = {
        _PATH: dict(indexed_commit=_HEAD, blob_sha=blob_sha(data), index_error="", loc=len(lines))
    }
    repo.symbol_spans_by_ids.side_effect = lambda org, ns, ids, **kw: [
        dict(r, symbol_id=r["symbol_ids"][0], qualified_name=r["scope"], extent_commit=_HEAD)
        for r in rows.values()
        if r["symbol_ids"][0] in ids
    ]
    repo.definition_chunks.side_effect = lambda org, ns, model, keys: [
        r for r in rows.values() if (r["path"], r["scope"]) in keys
    ]
    repo.function_chunk_starts.side_effect = lambda org, ns, model, keys, **kw: {
        key: key[2] for key in keys
    }
    repo.symbol_stats.return_value = {}
    monkeypatch.setattr(script_bindings, "verified_sources", AsyncMock(return_value={_PATH: data}))
    monkeypatch.setattr(graph, "_HELPER_SECONDS", 30)
    setter = unit_from_chunk(rows["replaceWith"], score=0.05)
    setter.via, setter.lexical_rank = "lexical", 40
    ranked = [
        CodeUnit(
            unit_id=str(i),
            path=f"lib/Doc{i}.java",
            kind="other",
            body="/** A decoder reads the configured format. */\n",
            start_line=1,
            end_line=1,
            score=1 / i,
            via="both",
            lexical_rank=i,
            vector_rank=i,
        )
        for i in range(1, 7)
    ]
    ranked[0].path = "lib/RecordDecoder.java"
    doc = ranked[1]
    doc.path, doc.start_line, doc.end_line = _PATH, 4, 6
    doc.body = "".join(lines[3:6])
    state = _state()
    state.ranked_symbols = {setter.unit_id: rows["replaceWith"]["symbol_ids"]}
    return repo, state, [*ranked, setter]


@pytest.mark.parametrize(
    "modifier",
    [
        "@Nullable private",
        "private @Nullable",
        "@Check(value = 1) private",
        "private volatile",
        "private transient",
    ],
)
async def test_a_private_field_can_have_other_modifiers(
    monkeypatch: pytest.MonkeyPatch, modifier: str
) -> None:
    code = _CODE.replace("private String", f"{modifier} String")
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order[:3]] == ["1", "replaceWith", "apply"]


@pytest.mark.parametrize("name", ["replacement", "this.replacement"])
async def test_a_negated_setting_selects_the_branch(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    code = (
        _CODE.replace("String replacement;", "boolean replacement;")
        .replace("char ch", "boolean ch")
        .replace("String.valueOf(ch)", "ch")
        .replace("'z'", "false")
        .replace("value.isEmpty()) return clean(replacement)", f'!{name}) return "none"')
        .replace("public String current", "public boolean current")
    )
    repo, st, rows = _case(monkeypatch, code)
    query = _QUERY.replace("'x'", "false")
    order = await _order(repo, st, rows, query, 5)
    assert [u.unit_id for u in order[:3]] == ["1", "replaceWith", "apply"]


@pytest.mark.parametrize("prefix", ["What does", "Does"])
async def test_setting_and_consumer_fit_beside_the_leading_result(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    repo, st, ranked = _case(monkeypatch)
    query = _QUERY.replace("What does", prefix)
    baseline = await _order(repo, _state(), ranked, query, 5)
    order = await _order(repo, st, ranked, query, 5)
    assert [u.unit_id for u in order[:3]] == ["1", "replaceWith", "apply"]
    assert order[1].lexical_rank == 40
    assert order[2].via == "connectivity"
    assert st.result.pool == order
    assert len({u.unit_id for u in order}) == len(ranked) + 1
    assert [u.score for u in order] == [u.score for u in baseline] + [baseline[-1].score]
    await _serve_page(
        repo,
        "acme",
        "code-packets",
        st,
        order,
        top_k=5,
        token_budget=950,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    assert "String.valueOf(ch)" in st.result.units[1].body
    assert "clean(replacement)" in st.result.units[2].body
    assert st.result.tokens_returned <= 950


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "action",
        "literal",
        "shape",
        "type",
        "name",
        "elision",
        "evidence",
        "named",
        "scope",
        "other",
        "origin",
        "tier",
        "history",
        "partial",
        "duplicate",
    ],
)
async def test_unrelated_or_ambiguous_calls_keep_the_candidate_pool(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repo, st, ranked = _case(monkeypatch)
    query = _QUERY
    match change:
        case "unknown":
            query = query.replace("whenEmpty", "onError")
        case "action":
            query = query.replace("What does", "Where is")
        case "literal":
            query = query.replace("'x'", '"x"')
        case "shape":
            query = query.replace("'x'", "defaultChar")
        case "type":
            ranked[-1].body = ranked[-1].body.replace("char ch", "int ch")
        case "name":
            ranked[-1].symbol += "Copy"
        case "elision":
            ranked[-1].elided = True
        case "evidence":
            ranked[1].body = "/** No example. */\n"
        case "named":
            st.definition_rows = [{"chunk_id": "1", "symbol_ids": ["a"]}]
        case "scope":
            st.constrained = True
        case "other":
            ranked[0].path = "lib/Doc1.py"
        case "origin":
            ranked[1].namespace = "elsewhere"
        case "tier":
            st.ranked_symbols = {}
        case "history":
            st.history_units = [ranked[0]]
        case "partial":
            st.result.legs_timed_out = ["vector"]
        case "duplicate":
            ranked.append(ranked[-1].model_copy(update={"unit_id": "competing"}))
    order = await _order(repo, st, ranked, query, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize(
    "prefix",
    [
        "OtherDecoder decoder = new OtherDecoder(); ",
        "Alternative decoder = source; ",
        "Other<Frame> decoder = source; ",
        "I have a Parser<?> decoder. ",
        "I have a decoder of type lib.Parser. ",
        "I'm using a Parser called decoder. Here's my example. ",
        "I'm using backup.read(data). That's my first call. ",
        "I use a decoder of type lib.Parser<Thing>. ",
        "Parser backup, decoder; ",
        "lib.Parser<String> backup, first, decoder; ",
        "I use a RecordDecoder called decoder. Parser backup, decoder; ",
        "I have a `Parser<? extends Frame> decoder`. ",
        "I have a Parser<?> decoder with a fallback. ",
        "I use a Parser named decoder. ",
        "I use a Parser called `decoder`. ",
        "I use a Parser<?> named decoder. ",
        "I use a Parser<?> as my decoder. ",
        "I use a Parser<String> as my decoder. ",
        "I use a `MAP<?> decoder` with a fallback. ",
        "I use a MAP<?> decoder with a fallback. ",
        "I use a `MAP<?>` decoder with a fallback. ",
        "I use a MAP<List<Frame>> decoder with a fallback. ",
        "I use a RecordDecoder<String> primary and a Parser<?> named decoder. ",
        "I use a RecordDecoder<?> primary and a Parser<Foo<Bar>> decoder. ",
        "I use a RecordDecoder<Foo<Bar>> primary and a MAP<?> decoder; ",
        "var decoder = new Alternative(); ",
        "decoder is an OtherDecoder. ",
        "I configured a DifferentDecoder. ",
        "decoder = other; ",
        "decoder = new FrameDecoder(); ",
        "// ",
    ],
)
async def test_a_declared_receiver_takes_precedence_over_a_similar_name(
    monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    order = await _order(repo, st, rows, prefix + _QUERY, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize("setup_in_question", [False, True])
@pytest.mark.parametrize(
    "receiver",
    ["", "backup", "this.backup", "other.backup", "this.decoder", "readers[0]", "getBackup()"],
)
async def test_two_setup_calls_cannot_supply_the_requested_receiver(
    monkeypatch: pytest.MonkeyPatch, receiver: str, setup_in_question: bool
) -> None:
    repo, st, rows = _case(monkeypatch)
    query = _QUERY.replace("decoder.read", receiver + ".read" if receiver else "read")
    if setup_in_question:
        query = query.replace("return?", "return after decoder.reset()?")
    else:
        query = "I call decoder.reset(). " + query
    order = await _order(repo, st, rows, query, 5)
    assert not st.body_group
    assert [u.unit_id for u in order] == [u.unit_id for u in rows]
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize("caller", ["backup.<String>", "backup. <Map<A, B>>", "this.backup.<T>"])
async def test_a_type_argument_must_not_hide_another_receiver(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    query = _QUERY.replace("decoder.read", caller + "read").replace(
        "return?", "return after decoder.reset()?"
    )
    order = await _order(repo, st, rows, query, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize(
    "sentence",
    [
        "I call decoder.reset(). What does decoder.rule(\"color\").whenEmpty().replaceWith('x') return, the same instance or a copy?",
        "I call decoder.reset(). Does `decoder.rule(\"color\").whenEmpty().replaceWith( 'x' )` return a new object?",
        "After decoder.reset(), does decoder.rule(\"color\").whenEmpty().replaceWith('x') return the same instance or a copy?",
        "Does decoder.rule(\"color\").whenEmpty().replaceWith('x') return a new object after decoder.reset()?",
    ],
)
async def test_only_a_request_for_another_call_needs_the_field_reader(
    monkeypatch: pytest.MonkeyPatch, sentence: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    order = await _order(repo, st, rows, sentence, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize("prefix", ["I use", "I'm using"])
async def test_an_operation_on_the_named_receiver_can_start_another_chain(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    repo, st, rows = _case(monkeypatch)
    query = (
        prefix
        + " a RecordDecoder called decoder. "
        + _QUERY.replace(
            'What does decoder.read("  ") return?', 'Does decoder.read("  ").isEmpty() throw?'
        )
    )
    order = await _order(repo, st, rows, query, 5)
    assert [u.unit_id for u in order[:3]] == ["1", "replaceWith", "apply"]


@pytest.mark.parametrize(
    "argument", ["Defaults.EMPTY", "0.5", "Kind.DEFAULT.value", "Config.FIELDS[0]"]
)
async def test_a_dot_in_an_argument_does_not_start_a_method(
    monkeypatch: pytest.MonkeyPatch, argument: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    query = _QUERY.replace("'x'", argument)
    await _order(repo, st, rows, query, 5)
    assert not st.body_group
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize("suffix", [".resize(width())", " .resize(3)", "[index]"])
async def test_a_shared_prefix_is_not_the_whole_configuration(
    monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    query = _QUERY.replace("('x')", "('x')" + suffix)
    await _order(repo, st, rows, query, 5)
    assert not st.body_group
    repo.file_rows_for_paths.assert_not_awaited()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("private String replacement;", "public String replacement;"),
        ("private String replacement;", "private static String replacement;"),
        ("private String replacement;", "private final String replacement;"),
        ("String apply(", "static String apply("),
        ("String apply(String value)", "String apply(String value, String replacement)"),
        ("if (value.isEmpty())", 'String replacement = "local"; if (value.isEmpty())'),
        ("if (value.isEmpty())", 'replacement = "new"; if (value.isEmpty())'),
        ("if (value.isEmpty())", 'this.replacement = "new"; if (value.isEmpty())'),
        ("clean(replacement)", "clean(other.replacement)"),
        ("clean(replacement)", 'clean("replacement")'),
        ("clean(replacement)", "clean(value /* replacement */)"),
        ("clean(replacement)", "compute(() -> clean(replacement))"),
        ("public String current()", "public String apply()"),
        ("replacement = String", "String replacement; replacement = String"),
        ("replacement = String", "ch = 'a'; replacement = String"),
        ("replacement = String", "ch++; replacement = String"),
        ("replacement = String", "(ch)++; replacement = String"),
        ("return value.trim();", r"return \u0076alue.trim();"),
        ("return value.trim();", "return ;{"),
    ],
)
async def test_only_a_use_of_the_same_private_field_can_join(
    monkeypatch: pytest.MonkeyPatch, before: str, after: str
) -> None:
    repo, st, rows = _case(monkeypatch, _CODE.replace(before, after))
    order = await _order(repo, st, rows, _QUERY, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)


@pytest.mark.parametrize(
    ("statement", "accepted"),
    [
        ("this.replacement = replacement;", True),
        ("validate(replacement); this.replacement = replacement;", True),
        ("this.replacement = String.valueOf(replacement);", True),
        ("replacement = replacement;", False),
        ("replacement = other(); this.replacement = replacement;", False),
        ("this.replacement = other(); this.replacement = replacement;", False),
        ("String replacement = other(); this.replacement = replacement;", False),
    ],
)
async def test_a_parameter_can_share_the_name_of_an_explicit_field(
    monkeypatch: pytest.MonkeyPatch, statement: str, accepted: bool
) -> None:
    code = (
        _CODE.replace("char ch", "String replacement")
        .replace("'z'", '"z"')
        .replace("replacement = String.valueOf(ch);", statement)
    )
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY.replace("'x'", '"x"'), 5)
    expected = ["1", "replaceWith", "apply"] if accepted else ["1", "2", "3"]
    assert [u.unit_id for u in order[:3]] == expected


@pytest.mark.parametrize(
    ("assignment", "accepted"),
    [
        ("value = replacement", True),
        ("value = this.replacement", True),
        ("value += replacement", True),
        ("replacement = value", False),
        ("this.replacement += value", False),
        ("value = other.replacement", False),
    ],
)
async def test_a_branch_can_copy_the_field_into_its_result(
    monkeypatch: pytest.MonkeyPatch, assignment: str, accepted: bool
) -> None:
    code = _CODE.replace("return clean(replacement)", assignment).replace("value.trim()", "value")
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert any(u.unit_id == "apply" for u in order) is accepted


@pytest.mark.parametrize(
    "unrelated",
    [
        "audit(replacement); if (ready()) flush();",
        "if (ready()) flush(); audit(replacement);",
        "Audit log = new Audit(replacement); if (ready()) flush();",
    ],
)
async def test_only_the_conditional_return_uses_the_setting_in_a_branch(
    monkeypatch: pytest.MonkeyPatch, unrelated: str
) -> None:
    code = _CODE.replace("return replacement;", unrelated + " return null;").replace(
        "clean(replacement)", "replacement"
    )
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert [u.unit_id for u in order[:3]] == ["1", "replaceWith", "apply"]
    assert all(u.unit_id != "current" for u in order)


@pytest.mark.parametrize("reassign", [False, True])
@pytest.mark.parametrize(
    "branch",
    [
        "if (filter.accepts()) return filter.result();",
        "if (filter.accepted) return filter.result;",
        "if (filter.state.accepted) return filter.result;",
    ],
)
async def test_a_branch_can_use_a_local_constructed_with_the_field(
    monkeypatch: pytest.MonkeyPatch, reassign: bool, branch: str
) -> None:
    code = _CODE.replace(
        "if (value.isEmpty()) return clean(replacement);",
        "Filter filter = new Filter(value, this.replacement);\n"
        + ("        filter = other();\n" if reassign else "")
        + "        "
        + branch,
    )
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert any(u.unit_id == "apply" for u in order) is not reassign


@pytest.mark.parametrize(
    "action",
    [
        "filter.ready = true",
        "filter.state.ready = true",
        "filter.count++",
        "(filter.count)++",
        "(filter).count++",
        "audit(other.filter)",
    ],
)
async def test_writing_a_local_member_is_not_a_read(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    code = _CODE.replace(
        "if (value.isEmpty()) return clean(replacement);",
        f"Filter filter = new Filter(value, this.replacement); if (ready()) {action};",
    )
    repo, st, rows = _case(monkeypatch, code)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)


@pytest.mark.parametrize(
    ("escape", "ok"),
    [(r"\u0000", True), (r"\u00e9", True), (r"\u000a", False), (r"\u0027", False)],
)
async def test_structural_unicode_escapes_can_change_the_parse(
    monkeypatch: pytest.MonkeyPatch, escape: str, ok: bool
) -> None:
    code = _CODE.replace(
        "public String current()",
        f"private static final char EMPTY = '{escape}';\n    public String current()",
    )
    repo, st, rows = _case(monkeypatch, code)
    await _order(repo, st, rows, _QUERY, 5)
    assert bool(st.body_group) is ok


@pytest.mark.parametrize(
    "issue", ["moved", "seed", "ambiguous", "reader", "path", "budget", "repair", "denied"]
)
async def test_unverified_source_does_not_displace_evidence(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    repo, st, rows = _case(monkeypatch)
    if issue == "moved":
        repo.state_with_clock.side_effect = [
            repo.state_with_clock.return_value,
            ({"code-packets": {"git_head": {"value": "c" * 40, "version": 2}}}, 2),
        ]
    elif issue == "seed":
        rows[-1].body = rows[-1].body.replace("String.valueOf", "NewValue.of")
    elif issue == "ambiguous":
        spans = repo.symbol_spans_by_ids.side_effect
        repo.symbol_spans_by_ids.side_effect = lambda *a, **kw: spans(*a, **kw) * 2
    elif issue == "reader":
        select = repo.definition_chunks.side_effect
        repo.definition_chunks.side_effect = lambda *a, **kw: [
            dict(row, content=row["content"].replace("value.trim()", "value"))
            for row in select(*a, **kw)
        ]
    elif issue == "path":
        rows[-1].path = rows[1].path = "test/FrameRule.java"
    elif issue == "budget":
        monkeypatch.setattr(graph, "_HELPER_SECONDS", 0)
    elif issue == "repair":
        repo.file_rows_for_paths.return_value[_PATH]["index_error"] = "error"
    elif issue == "denied":
        repo.file_rows_for_paths.side_effect = PermissionError
        with pytest.raises(PermissionError):
            await _order(repo, st, rows, _QUERY, 5)
        return
    order = await _order(repo, st, rows, _QUERY, 5)
    assert not st.body_group and all(u.unit_id != "apply" for u in order)
    assert st.result.pool == order


async def test_multiline_examples_and_two_consumers_share_the_same_cursor_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = (
        _CODE.replace("().<strong>", "() \n     * .<strong>")
        .replace("clean(replacement)", "clean(this.replacement)")
        .replace("return replacement;", "if (ready()) return check(replacement); return null;")
    )
    expected = []
    for depth in (2, 5, 8):
        repo, st, rows = _case(monkeypatch, code)
        rows[1].end_line += 1
        rows[1].body = "".join(code.splitlines(keepends=True)[3:7])
        order = await _order(repo, st, rows, _QUERY, depth)
        assert [u.unit_id for u in order[:4]] == ["1", "replaceWith", "apply", "current"]
        if expected:
            assert expected == st.result.pool
        expected = list(order)
