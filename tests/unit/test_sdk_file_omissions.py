"""A suffix can be checked before the parser constructs a value without it."""

import sys

import pytest

from tests.unit.test_sdk_file_stage_links import _HEAD, _catalog

_ROOT = """mod scan;
mod codec;
pub struct Record { key: Key }
pub struct StampDetails { raw: Tag }
"""
_READ = """use crate::{Record, StampDetails};

fn stamp_value(s: &str) -> Result<(StampDetails, &str), Fault> {
    let (raw, rest) = tag(s)?;
    Ok((StampDetails { raw }, rest))
}

fn parse_record(source: &str) -> Result<(Record, &str), Fault> {
    let (key, tail) = key_value(source)?;
    let tail = if tail.starts_with('#') {
        let tail = &tail[1..];
        let (stamp, tail) = stamp_value(tail)?;
        if stamp.is_empty() {
            return Err(Fault::Empty);
        }
        tail
    } else { tail };
    let record = Record { key };
    Ok((record, tail))
}
"""
_CASE = "A record with a stamp suffix parses successfully, but the record I get back has no stamp details. Where is the suffix checked and where is the result assembled without it?"
_OTHER = "A record parses with a stamp suffix, but the returned record lacks stamp details. Where is the suffix validated, and where is the record built without it?"
_SHORT = "Where does the parser validate the stamp suffix but omit it from the returned record?"
_PATH = "src/scan.rs"
_SRC = {
    "src/lib.rs": _ROOT,
    _PATH: _READ,
    "src/codec.rs": "pub fn serialize(r: Record) -> String { r.key.to_string() }\n",
}


def _select(q=_CASE, text=_READ, *, stale="", compiler="", edits=None, answer=False):
    src = (_SRC | {_PATH: text}) | (edits or {})
    catalog = _catalog(src, stale=stale, compiler=compiler)
    local = catalog.with_sources(src, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *args: src, expected_commit=_HEAD)
    assert local and lazy
    assert not catalog.shortlist(q, expected_commit=_HEAD)
    if answer:
        assert catalog.source_paths_for(q, expected_commit=_HEAD)
    for method in (local.shortlist, lazy.shortlist):
        assert not method(q, expected_commit="f" * 40)
        assert method(q, expected_commit=_HEAD) == ((_PATH,) if answer else ())


@pytest.mark.parametrize(
    "q",
    [
        _CASE,
        _OTHER,
        _SHORT,
        _SHORT.replace("validate", "check"),
        _OTHER.replace("validated", "checked").replace("built", "constructed"),
    ],
)
@pytest.mark.parametrize("inline", [False, True])
def test_both_proven_sites_can_be_in_one_file(q, inline):
    body = (
        _READ.replace("let record = Record { key };\n    Ok((record,", "Ok((Record { key },")
        if inline
        else _READ
    )
    _select(q, body, answer=True)


@pytest.mark.parametrize(
    "a,b",
    [
        ("stamp_value(tail)?", "other(tail)?"),
        ("stamp_value(tail)?", "stamp_value(source)?"),
        ("stamp_value(tail)?", "stamp_value(tail).unwrap()"),
        ("tail.starts_with", "source.starts_with"),
        ("tail.starts_with", "false && tail.starts_with"),
        ("tail.starts_with", "tail.ends_with"),
        ("StampDetails, &str", "Other, &str"),
        ("StampDetails, &str", "StampDetails, u32"),
        ("let (stamp, tail)", "let (mark, tail)"),
        ("let (stamp, tail)", "let (stamp, rest)"),
        ("stamp.is_empty()", "tail.is_empty()"),
        ("stamp.is_empty()", "!stamp.is_empty()"),
        ("stamp.is_empty()", "stamp.is_empty() && false"),
        ("let tail = &tail[1..]", "let tail = &tail[3..]"),
        ("let tail = &tail[1..]", "let stamp_value = other; let tail = &tail[1..]"),
        ("let (key, tail)", "let stamp_value=other; let (key, tail)"),
        ("let (key, tail)", "return Err(Fault::Empty); let (key, tail)"),
        ("if stamp.is_empty()", "save(stamp); if stamp.is_empty()"),
        ("if stamp.is_empty()", "let copy = stamp; if stamp.is_empty()"),
        ("return Err(Fault::Empty);", "log(stamp);"),
        ("return Err(Fault::Empty);", "return Err(Fault::Invalid(stamp));"),
        ("        tail\n", "        stamp\n"),
        ("} else { tail }", "} else { source }"),
        ("let record =", "stash!(tail); let record ="),
        ("let record =", "let extra = stamp; let record ="),
        ("Record { key }", "Record { key, stamp }"),
        ("Record { key }", "Record { key, stamp: other }"),
        ("Record { key }", "Record { key, ..other }"),
        ("Ok((record,", "Ok((earlier,"),
        ("Ok((record,", "let record = other; Ok((record,"),
        ("fn stamp_value", "#[cfg(test)]\nfn stamp_value"),
        ("fn parse_record", "#[cfg(test)]\nfn parse_record"),
    ],
)
def test_an_unused_word_or_unverified_branch_cannot_prove_omission(a, b):
    assert a in _READ
    _select(text=_READ.replace(a, b))


@pytest.mark.parametrize("name", ["stamp_value", "parse_record", "StampDetails", "Record"])
@pytest.mark.parametrize("tier", ["stale", "compiler"])
def test_all_participants_have_current_boundaries(name, tier):
    _select(**{tier: name})


@pytest.mark.parametrize(
    "q",
    [
        _CASE.replace("stamp details", "record details"),
        _CASE.replace("stamp details", "stamp text"),
        _CASE.replace("stamp suffix", "format suffix"),
        _CASE.replace("parses successfully", "fails to parse"),
        _CASE.replace("assembled without", "assembled with"),
        _CASE.replace("record I", "message I"),
        _CASE.replace("has no", "includes"),
        _CASE.replace("record", "number"),
        _CASE.replace("checked", "defined"),
        _CASE.replace("the suffix", "the prefix"),
        _CASE.replace("suffix checked", "stamp checked"),
        _OTHER.replace("record built", "schema built"),
        _OTHER.replace("returned record", "returned file"),
        _SHORT.replace("omit", "use"),
        _SHORT.replace("stamp", "key"),
        _SHORT.replace("returned record", "returned file"),
        _SHORT + " Which tests cover this?",
        _CASE.replace("where is the result", "in which two files is the result"),
        _CASE.replace("the result", "the other result"),
    ],
)
def test_requested_roles_must_agree(q):
    _select(q)


@pytest.mark.parametrize(
    "q",
    [
        "Where is the record constructed without the stamp suffix? Where is the suffix validated?",
        "Which function checks a stamp suffix but leaves it out of the returned record?",
        "Where is the stamp suffix validated and then dropped from the returned record?",
        "Where does the parser check the stamp suffix without storing it in the record?",
        "Where does the parser validate a stamp suffix before dropping it from the record?",
        "A record with a stamp suffix parses. The resulting record doesn't contain stamp details. Where is the suffix checked and the record built without it?",
        "I can parse a record with a stamp suffix, but the record doesn’t include stamp details. Where is the record built without it and where is the suffix checked?",
        "The parser accepts a stamp suffix on a record. Where is it checked and omitted from the result?",
    ],
)
def test_check_and_omission_refer_to_the_same_suffix_in_either_order(q):
    _select(q, answer=True)


_VALID = "A record with a valid stamp suffix parses successfully, but the returned value lacks stamp details."
_VERIFY = "Where is that suffix validated?"
_BUILD = "Where is the record constructed without it?"


@pytest.mark.parametrize(
    "q",
    [
        f"{_VALID} {_VERIFY} {_BUILD}",
        f"{_VALID} {_BUILD} {_VERIFY}",
        _VALID + " Where does the parser verify that suffix and construct the object without it?",
        _VALID.replace("returned value", "resulting record")
        + " Where is that suffix checked and where is the result built without it?",
    ],
)
def test_a_valid_suffix_may_be_checked_and_omitted_at_two_locations(q):
    _select(q, answer=True)


@pytest.mark.parametrize(
    "old,new",
    [
        ("valid stamp", "invalid stamp"),
        ("valid stamp", "valid header"),
        ("stamp details", "stamp counts"),
        ("returned value", "returned message"),
        ("that suffix", "that prefix"),
        ("validated", "not validated"),
        ("record constructed", "entry constructed"),
        ("without it", "with it"),
    ],
)
def test_the_checked_suffix_and_missing_output_must_match_the_question(old, new):
    query = f"{_VALID} {_VERIFY} {_BUILD}"
    assert old in query
    _select(query.replace(old, new))


@pytest.mark.parametrize(
    "q",
    [
        "Where is the record constructed without the stamp suffix? Where is the header validated?",
        "Where is the record constructed with the stamp suffix? Where is the suffix validated?",
        "Where is the record constructed without the stamp suffix? Where is the token suffix validated?",
        "Where is the record constructed without the stamp suffix? Where is the suffix never validated?",
        "Which function checks a stamp suffix but leaves the record out of the returned stamp?",
        "Which function checks a stamp suffix but leaves it out of the returned packet?",
        "Which function checks a stamp suffix but leaves it out of the returned record for errors?",
        "Where is the stamp suffix validated and then kept in the returned record?",
        "Where does the parser drop the stamp suffix from the record and then check it?",
        "Which function checks a stamp suffix but leaves it out of the returned RECORD?",
        "Where does the parser validate a stamp suffix after dropping it from the record?",
        "Where does the parser check the stamp suffix without storing the header in the record?",
        "The parser accepts a stamp suffix on a packet. Where is it checked and omitted from the record?",
        "A record with a stamp suffix parses. The resulting record doesn't contain stamp keys. Where is the suffix checked and the record built without it?",
        "A record with a stamp suffix parses. The resulting record contains stamp details. Where is the suffix checked and the record built without it?",
        "The parser accepts a stamp suffix on a record. Where is it checked and omitted from the result? Which tests cover this?",
    ],
)
def test_reversing_a_request_does_not_change_which_value_is_absent(q):
    _select(q)


def test_competing_code_and_unknown_modules_do_not_select(monkeypatch):
    _select(edits={"src/lib.rs": _ROOT.replace("mod scan;", "#[cfg(old)]\nmod scan;")})
    _select(edits={"src/codec.rs": _READ})
    _select(edits={"src/scan/mod.rs": _READ})
    _select(edits={"src/lib.rs": _ROOT.replace("key: Key", "key: Key, stamp: StampDetails")})
    monkeypatch.setitem(sys.modules, "tree_sitter_rust", None)
    _select()


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("tag(s)?", 'tag("always valid")?'),
        ("tag(s)?", "tag(s.trim())?"),
        ("{ raw }, rest", "{ raw }, s"),
        ("let (raw, rest) = tag(s)?;", "let raw = Tag::empty(); let rest = s;"),
        ("let (raw, rest) = tag(s)?;", "let (raw, rest) = tag(s)?; let raw=Tag::empty();"),
        ("let (raw, rest) = tag(s)?;", "let (raw, rest) = tag(s)?; let rest=s;"),
        ("{ raw }", "{ raw: other }"),
        (
            "let tail = if",
            "let guard = if tail.starts_with('#') { return Err(Fault::Empty); } else { () }; let tail = if",
        ),
        (
            "let tail = if",
            "let (key,tail) = if tail.starts_with('#') { return Ok((Record { key },tail)); } else { (key,tail) }; let tail = if",
        ),
        (
            "let tail = if",
            "let (key,tail) = if tail.starts_with('#') { return Err(Fault::Empty); } else { (key,tail) }; let tail = if",
        ),
        ("let tail = if", "let meta:Option<Key>=None; let tail = if meta.is_some() &&"),
        ("let tail = if", "let key=tail; let tail = if"),
        ("let tail = if", "let key=source; let tail = if"),
        ("let tail = if", "let key=other; let tail = if"),
        ("let tail = if", "let wrong = save(tail); let tail = if"),
        ("let tail = if", "let tail = if None.is_some() &&"),
        ("let tail = if", "let tail = if false_value.is_some() &&"),
        ("let (stamp, tail)", "let (mut stamp, tail)"),
        (
            "let (stamp, tail) = stamp_value(tail)?;",
            "let (stamp, tail) = stamp_value(tail)?; stamp = empty();",
        ),
    ],
)
def test_suffix_reader_and_other_bindings_must_preserve_data_flow(a, b):
    assert a in _READ
    _select(text=_READ.replace(a, b))


@pytest.mark.parametrize("field", ["raw", "stamp_details", "r#stamp", "stamp_value", "copy"])
def test_a_field_can_capture_the_suffix_before_the_block(field):
    read = _READ.replace(
        "let tail = if", f"let {field} = tail.trim_start_matches('#').to_owned(); let tail = if"
    ).replace("Record { key }", "Record { key, " + field + " }")
    _select(
        text=read, edits={"src/lib.rs": _ROOT.replace("key: Key", f"key: Key, {field}: String")}
    )


@pytest.mark.parametrize("q", [_CASE, _SHORT])
def test_extra_owner_disqualifies_the_request_even_with_a_warm_catalog(q):
    _select(q, edits={"src/codec.rs": "pub struct Record { key: Key, stamp: StampDetails }\n"})


@pytest.mark.parametrize("decoration", ["", "#[cfg(test)]\n"])
def test_even_a_second_unsupported_reader_of_the_same_kind_can_compete(decoration):
    alternative = (
        "use crate::Record;\n"
        + decoration
        + "fn old(x:&str)->Result<(Record,&str), Fault> { unimplemented!() }\n"
    )
    _select(edits={"src/codec.rs": alternative})


def test_a_direct_conversion_and_multiple_fields_can_link():
    src = (
        _READ.replace(
            "let (raw, rest) = tag(s)?;",
            "let (buf,rest)=read_tag(s,Part::Stamp)?; let raw = unsafe { Tag::from_buffer(buf) };",
        )
        .replace("let tail = if", "let (kind,tail) = group(tail)?; let tail = if")
        .replace("Record { key }", "Record { key, kind }")
    )
    _select(
        text=src,
        edits={"src/lib.rs": _ROOT.replace("key: Key", "key: Key, kind: Kind")},
        answer=True,
    )


@pytest.mark.parametrize(
    ("tier", "caller"), [("stale", "other_value"), ("compiler", "other_record")]
)
def test_unverified_rivals_count_too(tier, caller):
    duplicate = _READ.replace("parse_record", "other_record").replace("stamp_value", "other_value")
    _select(edits={"src/codec.rs": duplicate}, **{tier: caller})


@pytest.mark.parametrize(
    "name",
    [
        "crate::Record",
        "super::Record",
        "/* data */ Record",
        "/* nested /* detail */ name */ Record",
        " ::crate::Record",
        "r#Record",
        "crate :: /* data */ Record",
    ],
)
def test_competition_includes_qualified_rival_types(name):
    other = (
        _READ.replace("parse_record", "other_record")
        .replace("stamp_value", "other_value")
        .replace("Result<(Record,", f"Result<({name},")
    )
    _select(edits={"src/codec.rs": other})


@pytest.mark.parametrize(
    "extra,valid",
    [
        (
            "if let Some(tail) = tail.strip_prefix('.') { (Some(tail.trim_start_matches('#').to_owned()),tail) }",
            False,
        ),
        ("if tail.starts_with('.') { (Some(1),tail) }", False),
        (
            "if let Some(tail) = tail.strip_prefix('.') { let (n,tail)=number(tail)?; (Some(tail),tail) }",
            False,
        ),
        (
            "if let Some(tail) = tail.strip_prefix('.') { let (n,tail)=number(tail)?; (Some(n),tail) }",
            True,
        ),
        (
            "if let Some(tail) = tail.strip_prefix('.') { let (n,tail)=number(source)?; (Some(n),tail) }",
            False,
        ),
        (
            "if let Some(tail) = tail.strip_prefix('.') { let (n,tail)=number(tail)?; (Some(n),source) }",
            False,
        ),
        (
            "if let Some(tail) = tail.strip_prefix('.') { if let Some((_,tail))=skip(tail) { (None,tail) } else { let (n,tail)=number(tail)?; (Some(n),tail) } }",
            True,
        ),
        (
            "if let Some(tail) = tail.strip_prefix('.') { if let Some((_,tail))=skip(tail) { (Some(tail),tail) } else { let (n,tail)=number(tail)?; (Some(n),tail) } }",
            False,
        ),
    ],
)
def test_a_prior_optional_component_must_consume_its_own_input(extra, valid):
    body = _READ.replace(
        "let tail = if",
        "let (copy,tail) = " + extra + " else { (None,tail) }; let tail = if copy.is_some() &&",
    ).replace("Record { key }", "Record { key, copy }")
    _select(
        text=body,
        edits={"src/lib.rs": _ROOT.replace("key: Key", "key: Key, copy: Option<String>")},
        answer=valid,
    )


@pytest.mark.parametrize("variant", ["result", "record", "nested", "type", "direct"])
def test_rival_parsers_cannot_disappear_behind_a_different_spelling(variant):
    other = _READ.replace("parse_record", "other_record").replace("stamp_value", "other_value")
    if variant == "result":
        other = other.replace(
            "fn other_record", "type Decoded<T> = Result<T, Fault>;\nfn other_record"
        ).replace("Result<(Record, &str), Fault>", "Decoded<(Record, &str)>")
    elif variant in ("record", "type"):
        other = other.replace("fn other_record", "type Entry = Record;\nfn other_record").replace(
            "Result<(Record,", "Result<(Entry,"
        )
        if variant == "type":
            other = other.replace("Record { key }", "Entry { key }")
    elif variant == "nested":
        other = (
            other.replace("fn other_record", "fn bridge(s:&str)->bool { fn other_record")
            + "\nother_record(s).is_ok() }\n"
        )
    else:
        other = "use crate::Record;\nfn other_record(s:&str)->Record { let key=key(s); Record { key } }\n"
    _select(edits={"src/codec.rs": other})


def test_an_unrelated_trait_output_is_not_a_parser_alias():
    codec = "use crate::Record;\nimpl Codec for Output { type Value = Record; }\n"
    _select(edits={"src/codec.rs": codec}, answer=True)


_SUCCESS = "My record parses fine with a stamp suffix, yet the returned record lacks stamp details."
_OMITTED = "Where is that suffix validated, and where is the record constructed without it?"


@pytest.mark.parametrize(
    "report",
    [
        _SUCCESS,
        _SUCCESS.replace("My", "Our"),
        _SUCCESS.replace("fine", "successfully").replace("yet", "but"),
        _SUCCESS.replace("fine", "correctly"),
        _SUCCESS.replace("My", "A").replace("fine", "successfully"),
    ],
)
def test_possessive_keeps_the_owner_of_a_contrasting_parser_result(report):
    _select(report + " " + _OMITTED, answer=True)


@pytest.mark.parametrize(
    "a,b",
    [
        ("fine", "incorrectly"),
        ("fine", "only"),
        ("fine", "when tested"),
        ("yet", "or"),
        ("stamp details", "stamp flag"),
        ("My record", "My other record"),
        ("the returned record", "the returned view"),
        ("constructed without", "constructed with"),
        ("that suffix", "that prefix"),
    ],
)
def test_possessive_contrast_cannot_change_the_parser_result(a, b):
    _select((_SUCCESS + " " + _OMITTED).replace(a, b))


_CONTRAST = (
    "Why does a record parse correctly with a stamp suffix but contain no stamp details? "
    "Show where that suffix is verified and where the resulting record is assembled without it."
)


@pytest.mark.parametrize(
    "query",
    [
        _CONTRAST,
        "How can my record parse with a valid stamp suffix yet retain no stamp details? "
        "Point out where the result is built without it and where the stamp suffix is checked.",
        "How can a record parse successfully with a stamp suffix but have no stamp details? "
        + _OMITTED,
        _SUCCESS
        + " Point out where the suffix is checked and where the record is built without it.",
    ],
)
def test_a_parse_and_a_missing_field_can_share_a_subject(query):
    _select(query, answer=True)


@pytest.mark.parametrize(
    "old,new",
    [
        ("record parse", "token parse"),
        ("correctly", "incorrectly"),
        ("stamp suffix", "tag suffix"),
        ("but contain no", "but contain"),
        ("but contain no", "or contain no"),
        ("stamp details", "tag details"),
        ("stamp details", "stamp keys"),
        ("suffix is verified", "suffix is never verified"),
        ("resulting record", "resulting entry"),
        ("without it", "with it"),
        ("without it", "without it for empty records"),
    ],
)
def test_the_shared_subject_keeps_both_constraints(old, new):
    assert old in _CONTRAST
    _select(_CONTRAST.replace(old, new))


def test_a_contrast_question_still_requires_an_omitted_value():
    _select(_CONTRAST, _READ.replace("if stamp.is_empty()", "save(stamp); if stamp.is_empty()"))
