"""Match a report and its question to the same Rust function in a library."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _LIB, _catalog

_QUERY = "A stranded courier lost a signed parcel. Which function redirects expired deliveries?"
_BODY = "courier.redirect(courier.signed_parcel.expired_deliveries)"
_FN = """#[cold]
#[inline]
pub fn redirect_deliveries(courier: Courier) -> usize {
    courier.redirect(courier.signed_parcel.expired_deliveries)
}
"""
_ROOT = (
    """mod dispatch;
#[doc(hidden)]
mod shipping {
    use crate::Courier;
"""
    + _FN
    + """}\n"""
)
_OTHER = "pub fn open() -> bool { true }\n"


def _files(root: str = _ROOT, other: str = _OTHER) -> dict[str, str]:
    return {
        _LIB: root,
        "src/dispatch.rs": other,
        "src/policy.rs": "pub fn allowed() -> bool { false }\n",
    }


@pytest.mark.parametrize("root", [_ROOT, _FN], ids=["inline", "root"])
@pytest.mark.parametrize("extra", ["", "//" + "x" * 131072 + "\n"], ids=["small", "larger-package"])
def test_one_root_function_corroborates_the_action_and_report(root: str, extra: str) -> None:
    files = _files(root, extra + _OTHER)
    catalog = _catalog(files)
    assert not catalog.shortlist(_QUERY, expected_commit=_HEAD)
    reader = Mock(return_value=files)
    deferred = catalog.defer_sources(reader, expected_commit=_HEAD)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    assert deferred and eager
    assert not deferred.shortlist(_QUERY, expected_commit="b" * 40)
    reader.assert_not_called()
    for local in deferred, eager, deferred:
        assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)
    reader.assert_called_once_with(_HEAD, catalog.source_paths)


@pytest.mark.parametrize(
    "body",
    [
        "/* " + _BODY + " */ 0",
        'let _="' + _BODY + '"; 0',
        "let _=|| " + _BODY + "; 0",
        "let _=async { " + _BODY + " }; 0",
        "fn child(courier: Courier)->usize { " + _BODY + " } 0",
        "macro_name!(" + _BODY + "); 0",
        "return 0; " + _BODY,
        "if false { " + _BODY + " } else { 0 }",
        "if true { 0 } else { " + _BODY + " }",
        "courier.redirect(courier.boxed.expired_deliveries)",
        "courier.reroute(courier.signed_parcel.expired_deliveries)",
        "let redirect = courier.signed_parcel.expired_deliveries; redirect",
        "let note = courier.signed_parcel; courier.redirect(5)",
        '#[cfg(feature="night")] ' + _BODY,
    ],
)
def test_the_same_body_must_supply_both_details_and_the_named_action(body: str) -> None:
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "root",
    [
        "#![cfg(test)]\n" + _ROOT,
        _ROOT.replace("#[doc(hidden)]", "#[cfg(test)]"),
        _ROOT.replace("#[inline]", '#[cfg(feature="night")]'),
        _ROOT.replace("#[inline]", "#[test]"),
        _ROOT.replace("#[inline]", "#[rewrite]"),
        _ROOT.replace("shipping", "tests"),
        _ROOT.replace("use crate", "#![cfg(test)]\nuse crate"),
        _ROOT + " fn unclosed(",
    ],
)
def test_the_function_must_be_available_in_the_library(root: str) -> None:
    files = _files(root)
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize("other", [_FN, "pub fn redirect(number: usize)->usize{ number }\n"])
def test_a_competing_function_prevents_a_cold_read(other: str) -> None:
    files = _files(other=other)
    reader = Mock(side_effect=AssertionError)
    catalog = _catalog(files)
    local = catalog.defer_sources(reader, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)
    reader.assert_not_called()


@pytest.mark.parametrize("problem", ["compiler", "stale", "budget", "parser"])
def test_decline_unverifiable_sites(problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _files()
    if problem == "budget":
        files[_LIB] += "//" + "x" * 131072 + "\n"
    catalog = _catalog(
        files,
        stale="redirect_deliveries" if problem == "stale" else "",
        compiler="redirect_deliveries" if problem == "compiler" else "",
    )
    if problem == "parser":
        monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    reader = Mock(return_value=files)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    deferred = catalog.defer_sources(reader, expected_commit=_HEAD)
    assert eager and deferred
    assert not deferred.shortlist(_QUERY, expected_commit=_HEAD)
    assert not eager.shortlist(_QUERY, expected_commit=_HEAD)
    if problem != "stale":
        reader.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("Which function", "Which two files"),
        _QUERY.replace("deliveries?", "deliveries and accepts returns?"),
        _QUERY.replace("redirects", "never redirects"),
        _QUERY.replace("signed parcel.", "signed parcel?"),
        _QUERY.replace(
            "A stranded courier lost a signed parcel.",
            "Look for the stranded courier's signed parcel.",
        ),
        _QUERY.replace(
            "A stranded courier lost a signed parcel.",
            "After a failure, inspect the stranded courier's signed parcel.",
        ),
        _QUERY.replace("function", "test"),
        _QUERY.replace("deliveries?", "deliveries under billing?"),
        _QUERY.replace("redirects", "checks"),
    ],
)
def test_reject_unrelated_requests_and_conflicting_scope(query: str) -> None:
    files = _files()
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "rival",
    [
        "// stranded courier lost signed parcel\n",
        "// redirects expired deliveries\n",
        "// stranded\n",
    ],
)
def test_a_competing_passage_or_unique_detail_can_prevent_a_local_choice(rival: str) -> None:
    files = _files(other=rival + _OTHER)
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "detail", ["redirects", "expired deliveries expired deliveries expired deliveries"]
)
def test_an_incidental_mention_cannot_replace_the_only_declared_action(detail: str) -> None:
    files = _files(other=f"// {detail}\n" + _OTHER)
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)


def test_a_scoped_call_in_a_conditional_can_confirm_a_report() -> None:
    body = "if let Some(parcel)=courier.signed_parcel { relay::redirect(parcel.expired_deliveries) } else { 0 }"
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)


@pytest.mark.parametrize("extra", ["", "//" + "x" * 131072 + "\n"], ids=["small", "larger-package"])
def test_the_report_does_not_depend_on_resolving_unrelated_imports(extra: str) -> None:
    files = _files("use std::io::Result as IoResult;\n" + _ROOT, extra + _OTHER)
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_HEAD)
    assert eager and deferred
    for local in eager, deferred:
        assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)


@pytest.mark.parametrize(
    "body",
    [
        "if courier.ready { courier.redirect(courier.expired_deliveries) } else { courier.signed_parcel.total }",
        "if courier.ready { courier.signed_parcel.total } else { courier.redirect(courier.expired_deliveries) }",
        "if courier.ready { let note = courier.signed_parcel; courier.redirect(courier.expired_deliveries) } else { 0 }",
        "match courier.ready { true => courier.redirect(courier.expired_deliveries), false => courier.signed_parcel.total }",
        "let value = { let note = courier.signed_parcel; courier.redirect(courier.expired_deliveries) }; value",
        "if courier.redirect(courier.expired_deliveries) { courier.signed_parcel.total } else { 0 }",
        "if courier.ready { if courier.sent { courier.redirect(courier.expired_deliveries) } else { courier.signed_parcel.total } } else { 0 }",
    ],
)
def test_branches_and_separate_statements_cannot_supply_missing_details(body: str) -> None:
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _QUERY[:-1] + " in the dispatch module?",
        _QUERY[:-1] + " of the dispatch submodule?",
        _QUERY[:-1] + " of the dispatch crate?",
        _QUERY[:-1] + " in the policy file?",
        _QUERY[:-1] + " from dispatch?",
        _QUERY[:-1] + " but accepts returns?",
        _QUERY[:-1] + ", cancels invoices?",
        _QUERY.replace("a signed parcel.", "a signed parcel in the dispatch module."),
    ],
)
def test_do_not_discard_scope_or_another_action(query: str) -> None:
    files = _files()
    catalog = _catalog(files)
    reader = Mock(side_effect=AssertionError)
    eager = catalog.with_sources(files, expected_commit=_HEAD)
    deferred = catalog.defer_sources(reader, expected_commit=_HEAD)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_HEAD)
    assert not deferred.shortlist(query, expected_commit=_HEAD)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        "if let Some(signed_parcel) = courier.other { 0 } else { courier.redirect(courier.expired_deliveries) }",
        "let signed_parcel = courier.redirect(courier.expired_deliveries); signed_parcel",
        "if courier.ready { return 0; } else { return 1; } " + _BODY,
        "if courier.ready && false { " + _BODY + " } else { 0 }",
        "if courier.ready || true { 0 } else { " + _BODY + " }",
        "if let Some(signed_parcel) = courier.ready() { drop(signed_parcel) } else { send(redirect(courier)) }",
        "if let Some(signed_parcel) = courier.ready() { send(other) } else { send(redirect(courier)) }",
        "if let Some(signed_parcel) = courier.ready() { send(signed_parcel) } else { send(redirect(other)) }",
        "if let Some(signed_parcel) = courier.ready() { send(signed_parcel) } else { send(redirect(courier.other)) }",
    ],
)
def test_unused_bindings_and_unconditional_exits_do_not_confirm_an_action(body: str) -> None:
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_the_same_result_can_receive_a_value_directly_or_after_a_conversion() -> None:
    body = """if let Some(signed_parcel) = courier.ready() {
        queue::send(signed_parcel)
    } else {
        queue::send(relay::redirect(courier))
    }"""
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)


@pytest.mark.parametrize(
    "body",
    [
        "courier.redirect(return courier.signed_parcel.expired_deliveries)",
        "if return courier.ready() { 0 } else { " + _BODY + " }",
        "if let Some(parcel) = return courier.signed_parcel { " + _BODY + " } else { 0 }",
        "if let false = true { " + _BODY + " } else { 0 }",
        "if let _ = courier.signed_parcel { 0 } else { " + _BODY + " }",
        "if let Some(parcel) = Some(courier.signed_parcel) { 0 } else { " + _BODY + " }",
        "if let Wrapper(parcel) = courier.ready() { 0 } else { " + _BODY + " }",
    ],
)
def test_a_nested_return_or_an_unverified_condition_cannot_supply_the_action(body: str) -> None:
    files = _files(_ROOT.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)


def test_a_return_can_wrap_the_named_call() -> None:
    files = _files(_ROOT.replace(_BODY, "return " + _BODY + ";"))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_QUERY, expected_commit=_HEAD) == (_LIB,)


@pytest.mark.parametrize("modifier", ["ref", "mut"])
def test_pattern_modifiers_cannot_join_identifiers(modifier: str) -> None:
    name = modifier + "_signed_parcel"
    body = (
        f"if let Some({modifier} _signed_parcel) = courier.ready() "
        f"{{ send({name}) }} else {{ send(redirect(courier)) }}"
    )
    root = _ROOT.replace("courier: Courier", f"courier: Courier, {name}: Parcel")
    files = _files(root.replace(_BODY, body))
    local = _catalog(files).with_sources(files, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_QUERY, expected_commit=_HEAD)
