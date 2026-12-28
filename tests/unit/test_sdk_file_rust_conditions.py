"""Choose a Rust branch only when the tested value reaches the requested operation."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _LIB, _catalog

_LAZY = "For an optional ticket I provide a closure to create a failure. Where can I verify that it runs only when the value is absent?"
_ROWS = "Our debug output prints a number for each ticket but leaves a single ticket unnumbered. Where does the formatter decide whether to show those numbers?"
_BIND = "src/convert.rs"
_DRAW = "src/layout.rs"
_OPTION = """impl<T> Admit<T> for Option<T> {
    fn admit<M, F>(self, explain: F) -> Result<T, Fault>
    where
        M: Display,
        F: FnOnce() -> M,
    {
        match self {
            Some(pass) => Ok(pass),
            None => Err(Fault::denied(explain(), trace!())),
        }
    }
}
"""
_RENDER = """impl Board {
    fn debug(&self, out: &mut fmt::Formatter) -> fmt::Result {
        if let Some(ticket) = self.next() {
            let several = ticket.next().is_some();
            for (slot, entry) in Queue::from(ticket).enumerate() {
                writeln!(out)?;
                let mut prefix = Label {
                    sink: out,
                    index: if several { Some(slot) } else { None },
                };
                write!(prefix, "{}", entry)?;
            }
        }
        Ok(())
    }
}
"""
_FILES = {
    _LIB: "mod convert;\nmod layout;\nmod ticket;\n",
    _BIND: _OPTION,
    _DRAW: _RENDER,
    "src/ticket.rs": "pub struct Ticket;\n",
}


@pytest.mark.parametrize(
    ("query", "path"),
    [
        (_LAZY, _BIND),
        (
            "When a scan yields an optional token, I pass a callback that constructs a failure reason. Where can I confirm it runs only if the value is empty?",
            _BIND,
        ),
        ("Where is the failure callback invoked only if the optional value is missing?", _BIND),
        ("Which function invokes the error closure only when the option is empty?", _BIND),
        (
            "I supply an error factory for an optional input. Where is it called only when the input is absent?",
            _BIND,
        ),
        (_ROWS, _DRAW),
        (_ROWS.replace("output prints", "summaries show"), _DRAW),
        (_ROWS.replace(" but leaves", " for large queues, but leaves"), _DRAW),
        ("Which method numbers tickets only when there are multiple tickets in the output?", _DRAW),
        ("Where does the formatter number tickets only if there is more than one ticket?", _DRAW),
    ],
)
def test_choose_the_only_verified_branch(query: str, path: str) -> None:
    files = _FILES | {
        "src/ticket.rs": "pub struct Ticket;\n// " + query + "\n" + "//" + "x" * 131072
    }
    catalog = _catalog(files)
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == catalog.source_paths
    reader = Mock(return_value=files)
    deferred = catalog.defer_sources(reader, expected_commit=_HEAD)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    assert deferred and eager
    for local in deferred, eager:
        assert not local.shortlist(query, expected_commit="f" * 40)
    reader.assert_not_called()
    for local in deferred, eager, deferred:
        assert local.shortlist(query, expected_commit=_HEAD) == (path,)
    reader.assert_called_once_with(_HEAD, catalog.source_paths)


def test_inline_callback_bound_and_reversed_arms() -> None:
    source = """impl<T> Recover<T> for Option<T> {
    fn recover<F: FnOnce() -> Fault>(self, fallback: F) -> Result<T, Fault> {
        match self {
            None => Err(fallback()),
            Some(data) => Ok(data),
        }
    }
}
"""
    files = _FILES | {_BIND: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_LAZY, expected_commit=_HEAD) == (_BIND,)


def test_formatter_can_emit_a_heading_before_the_conditional_number() -> None:
    source = _RENDER.replace("impl Board", "impl Debug for Board").replace("fn debug", "fn fmt")
    source = source.replace("let several", 'write!(out, "Queue")?; let several').replace(
        "sink: out,", "sink: out, active: false,"
    )
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_ROWS, expected_commit=_HEAD) == (_DRAW,)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Option<T>", "Result<T, Fault>"),
        ("FnOnce()", "Clone"),
        ("explain: F", "explain: G"),
        ("explain: F", "#[cfg(any())] explain: F"),
        ("F: FnOnce", "#[cfg(any())] F: FnOnce"),
        ("match self", "explain(); match self"),
        ("match self", "match unrelated"),
        ("Ok(pass)", "Ok(explain())"),
        ("Some(pass) => Ok(pass)", "Some(mut pass) => Ok(mutpass)"),
        ("explain()", "other()"),
        ("explain()", "|| explain()"),
        ("explain()", "other() /* explain() */"),
        ("None =>", "None if allowed() =>"),
        ("None =>", "#[cfg(any())] None =>"),
        ("Some(pass)", "#[cfg(any())] Some(pass)"),
    ],
)
def test_the_callback_must_be_called_on_the_missing_arm_only(old: str, new: str) -> None:
    files = _FILES | {_BIND: _OPTION.replace(old, new)}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_LAZY, expected_commit=_HEAD)


def test_a_parameter_modifier_is_not_part_of_the_callback_name() -> None:
    source = _OPTION.replace("explain: F", "mut explain: F")
    for call, expected in (("explain()", (_BIND,)), ("mutexplain()", ())):
        files = _FILES | {_BIND: source.replace("explain()", call)}
        local = _catalog(files).with_sources(files, expected_commit=_HEAD)
        assert local and local.shortlist(_LAZY, expected_commit=_HEAD) == expected


def test_a_conditional_generic_bound_cannot_supply_the_callback_type() -> None:
    source = _OPTION.replace("admit<M, F>", "admit<M, #[cfg(any())] F: FnOnce() -> M>")
    source = source.replace("F: FnOnce() -> M,", "")
    files = _FILES | {_BIND: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_LAZY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("name", "invocation"),
    [
        ("return_error", "return _error()"),
        ("returnfailure", "return failure()"),
        ("yield_value", "yield _value()"),
        ("explain", "fallback::explain()"),
        ("explain", "explain(fallback())"),
    ],
)
def test_constructor_argument_must_be_a_direct_callback_call(name: str, invocation: str) -> None:
    source = _OPTION.replace("explain: F", name + ": F").replace("explain()", invocation)
    files = _FILES | {_BIND: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_LAZY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "parameter",
    [
        "out: &mut String, #[cfg(any())] out: &mut fmt::Formatter",
        "#[cfg(any())] out: &mut fmt::Formatter",
        "#[cfg_attr(any(), cfg(test))] out: &mut fmt::Formatter",
        "out: &mutfmt::Formatter",
        "out: &mutFormatter",
        "out: &fmt::Formatter",
        "out: &mut String, out: &mut fmt::Formatter",
    ],
)
def test_formatter_parameter_must_be_an_unconditional_mutable_reference(parameter: str) -> None:
    source = _RENDER.replace("out: &mut fmt::Formatter", parameter)
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "prefix",
    [
        "let a: () = Err(fmt::Error)?;",
        "let prior = check_state()?;",
        "let prior = { check_state()?; 42 };",
        "let prior = other(check_state()?);",
        "let prior = if flag { Err(fmt::Error)? } else { 0 };",
        'write!(out, "{}", return prior)?;',
    ],
)
def test_a_fallible_prefix_cannot_establish_reachability(prefix: str) -> None:
    files = _FILES | {_DRAW: _RENDER.replace("if let", prefix + "\n        if let")}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


def test_a_direct_initializer_and_formatter_lifetime_can_precede_the_loop() -> None:
    source = _RENDER.replace("fmt::Formatter", "fmt::Formatter<'_>").replace(
        "if let Some(ticket) = self.next()",
        "let first = unsafe { Self::head(self) };\n"
        "        if out.alternate() { return Debug::fmt(first, out); }\n"
        '        write!(out, "{}", first)?;\n'
        "        if let Some(ticket) = first.next()",
    )
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_ROWS, expected_commit=_HEAD) == (_DRAW,)


@pytest.mark.parametrize(
    ("name", "use"),
    [
        ("out", "writeln!(out)"),
        ("slot", "Some(slot)"),
        ("entry", 'write!(prefix, "{}", entry)'),
    ],
)
def test_an_exit_within_the_loop_cannot_resemble_a_local_name(name: str, use: str) -> None:
    source = _RENDER.replace(name, "return_" + name)
    source = source.replace(
        use.replace(name, "return_" + name), use.replace(name, "return _" + name)
    )
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "fields",
    [
        "#[cfg(any())] index: if several { Some(slot) } else { None }, "
        "#[cfg(not(any()))] index: Some(slot),",
        "#[cfg(test)] index: if several { Some(slot) } else { None },",
        "index: if several { Some(slot) } else { None }, index: Some(slot),",
        "index: if several { Some(slot) } else { None }, number: Some(slot),",
        "other: return Ok(()), index: if several { Some(slot) } else { None },",
        "index: if several { Some(slot) } else { None }, done: exit(),",
        "index: if several { Some(slot) } else { None }, ..defaults",
    ],
)
def test_the_whole_writer_initializer_must_be_available(fields: str) -> None:
    source = _RENDER.replace("index: if several { Some(slot) } else { None },", fields)
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ticket.next()", "ticket.owner()"),
        ("ticket.next()", "other.next()"),
        ("if let Some(ticket)", "#[cfg(any())] if let Some(ticket)"),
        ("if let Some(ticket)", "let out = other; if let Some(ticket)"),
        ("sink: out,", "#[cfg(any())] sink: out,"),
        ("sink: out,", "sink: out, #[cfg(any())] active: false,"),
        ("sink: out,", "sink: out, sink: false,"),
        ("sink: out,", "sink: out, r#sink: false,"),
        ("sink: out,", "sink: out, other: out,"),
        ("is_some()", "is_none()"),
        ("from(ticket)", "from(another)"),
        ("if several", "if enabled"),
        ("if several", "if !several"),
        ("Some(slot)", "Some(12)"),
        ("Some(slot)", "Some(entry)"),
        ("else { None }", "else { Some(slot) }"),
        ("write!(prefix", "write!(out"),
        ("{}", "ok"),
        ("entry)?", "ticket)?"),
        ("let several", "return Ok(()); let several"),
        ("let several", 'write!(out, "{}", return Ok(()))?; let several'),
        ("let mut prefix", "let several = true; let mut prefix"),
        ("fn debug", "fn display"),
        ("ticket", "parcel"),
    ],
)
def test_the_rendered_number_must_depend_on_another_item(old: str, new: str) -> None:
    files = _FILES | {_DRAW: _RENDER.replace(old, new)}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "path", "name"), [(_LAZY, _BIND, "admit"), (_ROWS, _DRAW, "debug")]
)
@pytest.mark.parametrize(
    "problem", ["rival", "cfg", "stale", "compiler", "parser", "budget", "orphan"]
)
def test_require_one_available_indexed_branch(
    query: str, path: str, name: str, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _FILES.copy()
    if problem == "rival":
        files["src/rival.rs"] = files[path]
        files[_LIB] += "mod rival;\n"
    if problem == "cfg":
        files[path] = "#[cfg(test)]\n" + files[path]
    if problem == "budget":
        files[path] += "//" + "a" * 131072
    if problem == "orphan":
        files[_LIB] = "mod ticket;\n"
    catalog = _catalog(
        files,
        stale=name if problem == "stale" else "",
        compiler=name if problem == "compiler" else "",
    )
    if problem == "parser":
        monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    reader = Mock(return_value=files)
    deferred = catalog.defer_sources(reader, expected_commit=_HEAD)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_HEAD)
    assert not deferred.shortlist(query, expected_commit=_HEAD)
    if problem == "parser":
        reader.assert_not_called()


@pytest.mark.parametrize(("query", "path"), [(_LAZY, _BIND), (_ROWS, _DRAW)])
@pytest.mark.parametrize("layout", ["flat", "directory", "inline"])
@pytest.mark.parametrize("rival", [False, True], ids=["unique", "competing"])
def test_module_layout_cannot_hide_a_second_implementation(
    query: str, path: str, layout: str, rival: bool
) -> None:
    files = _FILES.copy()
    other = files[path].replace("Admit", "Another").replace("admit", "another")
    other = other.replace("Board", "OtherBoard")
    if not rival:
        files[path] = ""
    if layout == "inline":
        target = _LIB
        files[_LIB] += "pub(crate) mod rival {\n" + other + "}\n"
    else:
        target = "src/rival.rs" if layout == "flat" else "src/rival/mod.rs"
        files[_LIB] += "pub(crate) mod rival;\n"
        files[target] = other
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_HEAD)
    assert eager and deferred
    expected = () if rival else (target,)
    for local in eager, deferred:
        assert local.shortlist(query, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(("query", "path"), [(_LAZY, _BIND), (_ROWS, _DRAW)])
def test_conflicting_external_module_layouts_cannot_bind_a_method(query: str, path: str) -> None:
    files = _FILES | {path.removesuffix(".rs") + "/mod.rs": "pub struct Conflict;\n"}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(("query", "path"), [(_LAZY, _BIND), (_ROWS, _DRAW)])
def test_a_directory_module_shares_the_parse_budget(query: str, path: str) -> None:
    files = _FILES.copy()
    files[path.removesuffix(".rs") + "/mod.rs"] = files.pop(path) + "//" + "x" * 131072
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("guard", ["#[cfg(test)] mod spare {", "mod spare {\n#![cfg(test)]"])
def test_disabled_inline_modules_do_not_supply_active_methods(guard: str) -> None:
    files = _FILES | {_LIB: _FILES[_LIB] + guard + "\n" + _OPTION + "}\n"}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_LAZY, expected_commit=_HEAD) == (_BIND,)


@pytest.mark.parametrize(("query", "path"), [(_LAZY, _BIND), (_ROWS, _DRAW)])
@pytest.mark.parametrize("level", ["module", "impl", "method"])
@pytest.mark.parametrize("lint", ["allow", "warn", "deny", "forbid", "expect"])
def test_a_lint_cannot_hide_a_competing_implementation(
    query: str, path: str, level: str, lint: str
) -> None:
    files = _FILES.copy()
    source = (
        files[path].replace("Admit", "Other").replace("admit", "other").replace("Board", "Panel")
    )
    attr = f"#[{lint}(dead_code)]\n"
    files[_LIB] += (attr if level == "module" else "") + "mod peer;\n"
    if level == "method":
        source = source.replace("fn ", attr + "fn ", 1)
    files["src/peer.rs"] = (attr if level == "impl" else "") + source
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("extra", ["", "#[cfg(test)]", "#[allow_generated(foo)]"])
def test_only_lint_attributes_can_be_ignored_in_an_attribute_stack(extra: str) -> None:
    source = "#[ allow ( dead_code ) ]\n" + extra + "\n#[warn(unused)]\n" + _OPTION
    files = _FILES | {_BIND: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_LAZY, expected_commit=_HEAD) == (() if extra else (_BIND,))


@pytest.mark.parametrize(
    "scope", ["fmt::", "::fmt::", "std::fmt::", "core::fmt::", "::std::fmt::", "::core::fmt::"]
)
@pytest.mark.parametrize("qualified_output", [True, False])
def test_a_qualified_debug_trait_must_still_compete(scope: str, qualified_output: bool) -> None:
    source = _RENDER.replace("impl Board", f"impl {scope}Debug for Panel").replace(
        "fn debug", "fn fmt"
    )
    if qualified_output:
        source = source.replace("fmt::Formatter", scope + "Formatter")
    files = _FILES | {_LIB: _FILES[_LIB] + "mod peer;\n", "src/peer.rs": source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)
    files[_DRAW] = ""
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_ROWS, expected_commit=_HEAD) == ("src/peer.rs",)


@pytest.mark.parametrize("trait", ["Display", "fmt::Display", "app::fmt::Debug", "another::Debug"])
def test_unrelated_trait_paths_do_not_identify_debug_output(trait: str) -> None:
    source = _RENDER.replace("impl Board", f"impl {trait} for Panel").replace("fn debug", "fn fmt")
    files = _FILES | {_DRAW: source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_ROWS, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("ty", "kind"),
    [
        ("::core::option::Option", "FnOnce"),
        ("Option", "std::ops::FnOnce"),
        ("std::option::Option", "::core::ops::FnOnce"),
    ],
)
def test_a_standard_qualified_optional_callback_competes(ty: str, kind: str) -> None:
    source = _OPTION.replace("Admit", "Another").replace("admit", "another")
    source = source.replace("Option", ty).replace("FnOnce", kind)
    files = _FILES | {_LIB: _FILES[_LIB] + "mod peer;\n", "src/peer.rs": source}
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and not local.shortlist(_LAZY, expected_commit=_HEAD)
    files[_BIND] = ""
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local and local.shortlist(_LAZY, expected_commit=_HEAD) == ("src/peer.rs",)


@pytest.mark.parametrize(
    "query",
    [
        _LAZY.replace("absent", "present"),
        _LAZY.replace("it runs", "it never runs"),
        _LAZY.replace("closure", "string"),
        _LAZY.replace("it runs", "the logger runs"),
        _LAZY.replace("verify that", "check the account if"),
        _LAZY.replace("absent?", "absent and where is it logged?"),
        "Explain the parser, I supply an error factory for an optional input. Where is it called only when the input is absent?",
        "Locate the serializer, " + _ROWS.lower(),
        "Can you check the signer, " + _ROWS.lower(),
        "Show the schema, " + _LAZY.lower(),
        "In the shipping package, " + _LAZY.lower(),
        "Within billing, " + _ROWS.lower(),
        _LAZY.replace("a failure.", "a failure in the checkout file."),
        _ROWS.replace("unnumbered.", "unnumbered in the export package."),
        _LAZY.replace("a failure.", "a failure, describe the gateway."),
        _ROWS.replace("unnumbered.", "unnumbered, give me the caller."),
        _ROWS.replace("unnumbered.", "unnumbered, show a number on the receipt."),
        _LAZY.replace("a failure.", "a failure, is the cache full."),
        _LAZY.replace("a failure.", "a failure, but show the number of retries."),
        _LAZY.replace("a failure.", "a failure but print a number on the receipt."),
        _LAZY.replace("a failure.", "a failure, but display the number beside each ticket."),
        _ROWS.replace("unnumbered.", "unnumbered, but show the number of payments."),
        _ROWS.replace("unnumbered.", "unnumbered but display a number for each receipt."),
        _ROWS.replace("but leaves", "but show a number on the receipt but leaves"),
        _ROWS.replace("output prints", "output should show"),
        _ROWS.replace("unnumbered", "numbered"),
        _ROWS.replace("single ticket", "single invoice"),
        _ROWS.replace("show those numbers", "sort the numbers"),
        _ROWS.replace("formatter", "serializer"),
        _ROWS.replace("Our debug", "Trace our debug"),
        _ROWS.replace("those numbers?", "those numbers in the archive module?"),
    ],
)
def test_do_not_explain_a_different_condition(query: str) -> None:
    local = _catalog(_FILES).with_sources(_FILES, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "path", "token"), [(_LAZY, _BIND, "match self"), (_ROWS, _DRAW, "if let Some")]
)
@pytest.mark.parametrize(
    "mark",
    ["#[must_use]", "#[track_caller]", "#[inline (always)]", "#[cold]", '#[doc = "example"]', ""],
)
def test_comments_and_attributes_cannot_hide_a_competitor(
    query: str, path: str, token: str, mark: str
) -> None:
    files = _FILES.copy()
    files[_LIB] += "mod rival;\n"
    source = (
        files[path].replace("Admit", "Other").replace("admit", "other").replace("Board", "Panel")
    )
    if mark:
        source = source.replace("fn ", mark + "\n    fn ", 1)
    else:
        source = source.replace(token, "// " + "x" * 8200 + "\n        " + token, 1)
    files["src/rival.rs"] = source
    for competing in True, False:
        if not competing:
            files[path] = ""
        catalog = _catalog(files)
        for local in (
            catalog.with_sources(files, expected_commit=_HEAD),
            catalog.defer_sources(lambda *_: files, expected_commit=_HEAD),
        ):
            assert local and local.shortlist(query, expected_commit=_HEAD) == (
                () if competing else ("src/rival.rs",)
            )
