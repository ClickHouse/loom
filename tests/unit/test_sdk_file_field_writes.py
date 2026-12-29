"""A configured field name must reach both the move and the later write."""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import from_files
from loom.file_options import go_loader

from server.code.domain.extract.lang_go import parse_go

_SHA = "a" * 40
_WRITER = """package records

type Names map[string]string
func (n Names) lookup(id string) string {
    if alias, ok := n[id]; ok { return alias }
    return id
}

type XMLWriter struct {
    Keys Names
    Group string
}
func (w *XMLWriter) Render(row *Record) Values {
    out := make(Values)
    for k, v := range row.Tags { out[k] = v }
    if w.Group != "" {
        wrapper := make(Values, 1)
        wrapper[w.Group] = out
        out = wrapper
    }
    protect(out, w.Keys)
    out[w.Keys.lookup(KeyZone)] = row.Zone
    return out
}
"""
_HELPER = """package records

const KeyZone = "zone"
func protect(tags Values, names Names) {
    key := names.lookup(KeyZone)
    if value, found := tags[key]; found {
        tags["user." + key] = value
        delete(tags, key)
    }
}
"""
_INPUT = """package records

type Values map[string]any
type Record struct {
    Tags Values
    // Zone is the region of the event.
    Zone string
}
"""
_GROUP = (
    "In XML output, where are custom fields nested under a separate key "
    "and where are clashes with the built-in zone renamed?"
)
_WRITE = (
    "In XML records a custom field conflicts with the built-in region. "
    "Where is the supplied value moved aside and where is the actual region stored?"
)
_PAIR = ("xml_writer.go", "reserve.go")
_OTHER_WRITER = "package records\n\n" + _WRITER[_WRITER.index("type XMLWriter") :]
_CONFLICT = (
    "In flat XML records a supplied field conflicts with the chosen customer key. "
    "Where is the original value renamed and where is the standard record customer "
    "stored under the same key?"
)
_SHORT = _WRITER.replace("KeyZone", "KeyCust").replace("row.Zone", "row.Customer")
_RESERVE = _HELPER.replace("KeyZone", "KeyCust").replace('"zone"', '"cust"')
_RECORD = (
    _INPUT.replace("Zone string", "Customer string\n    Account string")
    + """
func (r *Record) Clone() *Record { return &Record{Tags: r.Tags} }
func (r *Record) Fill(cust string) *Record {
    copy := r.Clone()
    copy.Customer = cust
    return copy
}
"""
)


def _catalog(
    writer=_WRITER, helper=_HELPER, source=_INPUT, *, pair=_PAIR, links=True, stale="", extra=None
):
    texts = {pair[0]: writer, pair[1]: helper, "record.go": source, **(extra or {})}
    files = []
    calls = []
    for index, (path, text) in enumerate(texts.items()):
        rows: list[dict[str, object]] = []
        for row in parse_go(path, text.encode()).symbols:
            if row.kind not in ("struct", "function", "type"):
                continue
            if row.name == "Render":
                calls.append((index, len(rows)))
            if row.name == "protect" and path == pair[1]:
                target = index, len(rows)
            rows.append(
                dict(
                    name=row.name,
                    qualified_name=row.qualified_name,
                    kind=row.kind,
                    start_line=row.start_line,
                    end_line=row.end_line + int(row.name == stale),
                    tier="treesitter",
                )
            )
        files.append(
            dict(
                path=path,
                indexed_commit=_SHA,
                size_bytes=len(text.encode()),
                loc=text.count("\n") + 1,
                declarations=rows,
                links=[],
            )
        )
    if links:
        for file, method in calls:
            files[file]["links"].append([method, *target, "calls"])
    catalog = from_files(
        "org",
        "ns",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_SHA)
        ),
        include_links=True,
    )
    assert catalog
    return catalog, texts


@pytest.mark.parametrize(
    ("query", "paths"),
    [
        (_GROUP, _PAIR),
        (_WRITE, _PAIR[::-1]),
        (
            "Our XML records used to rename a custom zone field. "
            "Grouping the extra fields under one key changed that. "
            "Where is the grouping applied and where are collisions with the reserved zone renamed?",
            _PAIR,
        ),
    ],
)
def test_linked_field_writes_in_both_loading_modes(query, paths):
    catalog, texts = _catalog(
        extra={
            "plain.go": _OTHER_WRITER.replace("XMLWriter", "PlainWriter"),
            "misc/bits.go": "package misc\nfunc protect() {}\n",
            "bits_unix.go": "//go:build unix\n\npackage records\nfunc init() {}\n",
        }
    )
    assert not catalog.shortlist(query, expected_commit=_SHA)
    for local in (
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
        catalog.with_sources(texts, expected_commit=_SHA),
    ):
        assert local
        assert not local.shortlist(query, expected_commit="c" * 40)
        assert local.shortlist(query, expected_commit=_SHA) == paths
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(texts)


def _pick(query=_GROUP, **kwargs):
    catalog, texts = _catalog(**kwargs)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local
    return local.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("*XMLWriter", "*PlainWriter"),
        ("row.Tags", "row.Other"),
        ("out[k] = v", "out[k] = nil"),
        ('w.Group != ""', 'w.Group != "" && false'),
        ("wrapper[w.Group]", "wrapper[w.Other]"),
        ("wrapper[w.Group] = out", "wrapper[w.Group] = row.Tags"),
        ("out = wrapper", "other = wrapper"),
        ("protect(out, w.Keys)", "// protect(out, w.Keys)"),
        ("protect(out, w.Keys)", "defer protect(out, w.Keys)"),
        ("protect(out, w.Keys)", "if false { protect(out, w.Keys) }"),
        ("protect(out, w.Keys)", "other.protect(out, w.Keys)"),
        ("protect(out", "protect := alternative; protect(out"),
        ("protect(out", "return out; protect(out"),
        ("protect(out", "protect(row.Tags"),
        ("w.Keys)", "w.Other)"),
        ("out[w.Keys", "out = make(Values); out[w.Keys"),
        ("out[w.Keys", "clear(out); out[w.Keys"),
        ("out[w.Keys", "return out; out[w.Keys"),
        ("out[w.Keys", "panic(0); out[w.Keys"),
        ("out[w.Keys", "w.Keys = nil; out[w.Keys"),
        ("out[w.Keys", "row.Tags[w.Keys"),
        ("out[w.Keys", "out[w.Other"),
        ("lookup(KeyZone)", "lookup(KeyCity)"),
        ("lookup(KeyZone)", "other(KeyZone)"),
        ("= row.Zone", "= row.City"),
        ("return alias", "return id"),
        ("n[id]", 'n["other"]'),
        ("return out", "return out)"),
    ],
)
def test_writer_must_pass_the_grouped_map_before_writing_the_input_field(old, new):
    assert not _pick(writer=_WRITER.replace(old, new))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("package records", "package other"),
        ("key := names", "return; key := names"),
        ("key := names", "key := alternate"),
        ("names.lookup(KeyZone)", "names.lookup(KeyCity)"),
        ("tags[key]", "tags[other]"),
        ("; found", "; !found"),
        ("; found", "; found && false"),
        ('"user." + key', '"" + key'),
        ('"user." + key', '"user." + other'),
        ('tags["user.', 'other["user.'),
        ("= value", "= nil"),
        ("delete(tags, key)", "delete(tags, other)"),
        ("delete(tags, key)", "delete(other, key)"),
        ("delete(tags, key)", "// delete(tags, key)"),
        ("delete(tags, key)", "go delete(tags, key)"),
        ("delete(tags, key)", "tags[key] = value"),
        ("delete(tags, key)", "delete := noop; delete(tags, key)"),
    ],
)
def test_helper_must_move_the_same_lookup_result_and_delete_its_old_key(old, new):
    assert not _pick(helper=_HELPER.replace(old, new))


@pytest.mark.parametrize(
    "changes",
    [
        {"links": False},
        {"stale": "Render"},
        {"stale": "protect"},
        {"stale": "lookup"},
        {"pair": ("xml_linux.go", "reserve.go")},
        {"pair": ("xml_windows.gen.go", "reserve.go")},
        {"pair": ("xml_writer.go", "reserve_linux.extra.go")},
        {"pair": ("xml_writer.go", "reserve_arm64.go")},
        {"pair": ("xml_writer.go", "other/reserve.go")},
        {"writer": "//go:build linux\n\n" + _WRITER},
        {"helper": "// +build unix\n\n" + _HELPER},
        {"helper": "//\u00a0+build linux\n\n" + _HELPER},
        {"writer": "//\u2003+build linux\n\n" + _WRITER},
        {"extra": {"reserve_windows.go": _HELPER}},
        {"helper": _HELPER.replace("package records", 'package records\nimport "C"\nvar _ C.int')},
        {
            "writer": _WRITER.replace(
                "package records", "package records\nimport (`C`)\nvar _ C.int"
            )
        },
        {
            "extra": {
                "type_linux.go": "package records\ntype (\n Other struct{}\n XMLWriter struct{}\n)\n"
            }
        },
        {
            "extra": {
                "record_windows.go": "package records\ntype (\n Record = Other\n Other struct{}\n)\n"
            }
        },
        {"extra": {"tags.go": "//go:build linux\n\n" + _HELPER}},
        {"extra": {"other_arm.go": "package records\nfunc (*XMLWriter) Render(row *Record) {}\n"}},
        {"extra": {"other_arm.go": "package records\nfunc (* XMLWriter) Render(row *Record) {}\n"}},
        {
            "extra": {
                "other_arm.go": "package records\nfunc (* /*x*/ XMLWriter) Render(row *Record) {}\n"
            }
        },
        {
            "extra": {
                "other_arm.go": "package records\nfunc (other (*XMLWriter)) Render(row *Record) {}\n"
            }
        },
        {
            "extra": {
                "other_arm.go": "package records\nfunc (*Alias) Render(row *Record) {}\n",
                "shared.go": "package records\ntype Alias = XMLWriter\n",
            }
        },
        {
            "extra": {
                "other_arm.go": "package records\nfunc ( Names ) lookup(id string) string { return id }\n"
            }
        },
        {"extra": {"misc.go": "package records\nvar make = custom\n"}},
        {"extra": {"other.go": "package records\nfunc delete(m Values, k string) {}\n"}},
        {"extra": {"other.go": _OTHER_WRITER.replace("XMLWriter", "XMLEncoder")}},
    ],
)
def test_linked_participants_must_be_unique_and_unconditional(changes):
    assert not _pick(**changes)


@pytest.mark.parametrize(
    "query",
    [
        _GROUP.replace("XML", "YAML"),
        "Locate the parser. " + _GROUP,
        "Debug the parser. " + _GROUP,
        "List all callers. " + _GROUP,
        "The helper runs twice. Please identify the parser. " + _GROUP,
        _GROUP.replace("XML", "XML or CSV"),
        _GROUP.replace("renamed", "never renamed"),
        _GROUP.replace("nested", "flattened"),
        _GROUP.replace("clashes", "tests for clashes"),
        _WRITE.replace("region", "city", 1),
        _WRITE.replace("stored", "read"),
        _WRITE.replace("supplied", "actual"),
        _WRITE.replace("conflicts", "never conflicts"),
        _WRITE.replace("moved aside", "dropped"),
        _WRITE.replace("a custom", "a broken custom") + " Where is the grouping applied?",
    ],
)
def test_unsupported_questions_do_not_trigger_a_deferred_read(query):
    catalog, _ = _catalog()
    local = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_SHA)
    assert local and not local.shortlist(query, expected_commit=_SHA)


def test_only_the_input_field_can_supply_a_second_name():
    source = _INPUT.replace("Zone is", "Other is")
    assert not _pick(_GROUP.replace("zone", "city"))
    assert not _pick(_WRITE, source=source)
    assert _pick(_WRITE.replace("region", "zone"), source=source) == _PAIR[::-1]


def test_grouping_and_final_write_are_distinct_requests():
    writer = _WRITER[: _WRITER.index("    if w.Group")] + _WRITER[_WRITER.index("    protect") :]
    assert _pick(_WRITE, writer=writer) == _PAIR[::-1]
    assert not _pick(_GROUP, writer=writer)
    lines = writer.splitlines()
    lines[-4], lines[-3] = lines[-3], lines[-4]
    assert not _pick(_WRITE, writer="\n".join(lines) + "\n")


def test_missing_parser_and_strict_package_loading(monkeypatch):
    catalog, texts = _catalog()
    assert not go_loader(catalog, texts)()
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    local = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_SHA)
    assert local and not local.shortlist(_WRITE, expected_commit=_SHA)
    eager = catalog.with_sources(texts, expected_commit=_SHA)
    assert eager and not eager.shortlist(_WRITE, expected_commit=_SHA)


def test_type_switch_and_sibling_keys_preserve_the_requested_flow():
    loop = """switch v := v.(type) {
        case error:
            out[k] = v.Error()
        default:
            out[k] = v
        }"""
    writer = (
        _WRITER.replace("out[k] = v", loop)
        .replace('w.Group != ""', 'w.Group != "" && len(row.Tags) > 0')
        .replace(
            "protect(out, w.Keys)",
            'protect(out, w.Keys, true)\n    if row.City != "" { out[w.Keys.lookup(KeyCity)] = row.City }',
        )
    )
    source = _INPUT.replace("Zone string", "Zone string\n    City string")
    helper = (
        _HELPER.replace(
            "func protect", 'const KeyCity = "city"\nconst KeyCode = "code"\nfunc protect'
        )
        .replace("names Names)", "names Names, enabled bool)")
        .replace(
            "    key :=",
            """    city := names.lookup(KeyCity)
    if v, ok := tags[city]; ok {
        tags["other." + city] = v
        delete(tags, city)
    }
    key :=""",
        )
        .removesuffix("}\n")
        + """    if enabled {
        code := names.lookup(KeyCode)
        if v, ok := tags[code]; ok {
            tags["other." + code] = v
            delete(tags, code)
        }
    }
}
"""
    )
    assert _pick(writer=writer, helper=helper, source=source) == _PAIR
    assert not _pick(_GROUP.replace("zone", "city"), writer=writer, helper=helper, source=source)
    assert not _pick(writer=writer.replace("v.Error()", "nil"), helper=helper, source=source)
    assert not _pick(
        writer=writer.replace("default:", "default: continue;"), helper=helper, source=source
    )

    for arg in ("w", "row", "out", "alias"):
        changed = writer.replace("= row.City }", f"= row.City.Reset({arg}) }}")
        if arg == "alias":
            changed = changed.replace("if row.City", "alias := w; if row.City")
        assert changed != writer
        assert not _pick(writer=changed, helper=helper, source=source)
    changed = writer.replace(
        "if row.City", 'layout := w.Group; if layout == "" { layout = fallback }; if row.City'
    ).replace("= row.City }", "= row.City.Format(layout) }")
    assert _pick(writer=changed, helper=helper, source=source) == _PAIR


@pytest.mark.parametrize(
    "suffix",
    ["armbe", "arm64be", "mips64p32", "mips64p32le", "ppc", "riscv", "s390", "sparc"],
)
def test_historical_architectures_are_still_filename_constraints(suffix: str) -> None:
    assert not _pick(pair=(f"xml_{suffix}.go", "reserve.go"))
    assert not _pick(pair=("xml_writer.go", f"reserve_linux_{suffix}.gen.go"))


@pytest.mark.parametrize("escaped", [r"\x43", r"\103", r"\u0043", r"\U00000043"])
def test_an_escaped_import_can_also_require_cgo(escaped: str) -> None:
    helper = _HELPER.replace("package records", f'package records\nimport "{escaped}"\nvar _ C.int')
    assert not _pick(helper=helper)


def test_an_abbreviated_key_needs_a_verified_input_assignment():
    catalog, texts = _catalog(_SHORT, _RESERVE, _RECORD)
    read = Mock(return_value=texts)
    eager = catalog.with_sources(texts, expected_commit=_SHA)
    deferred = catalog.defer_sources(read, expected_commit=_SHA)
    assert eager and deferred
    for query in (
        _CONFLICT,
        _CONFLICT.replace("standard record", "actual").replace("the same key", "that key"),
        _WRITE.replace("region", "customer"),
    ):
        assert not catalog.shortlist(query, expected_commit=_SHA)
        assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(texts)
        for view in eager, deferred:
            assert not view.shortlist(query, expected_commit="d" * 40)
            assert view.shortlist(query, expected_commit=_SHA) == _PAIR[::-1]
    read.assert_called_once_with(_SHA, tuple(texts))


def test_the_argument_can_be_copied_directly_to_the_receiver():
    direct = _RECORD.replace("copy.Customer", "r.Customer")
    assert _pick(_CONFLICT, writer=_SHORT, helper=_RESERVE, source=direct) == _PAIR[::-1]
    assert (
        _pick(_CONFLICT.replace("customer", "zone"), writer=_WRITER, helper=_HELPER, source=_INPUT)
        == _PAIR[::-1]
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("copy.Customer = cust", "// copy.Customer = cust"),
        ("copy.Customer = cust", "if false { copy.Customer = cust }"),
        ("copy.Customer = cust", "copy.Customer = cust; copy.Account = cust"),
        ("copy.Customer = cust", "copy.Customer = cust; if active { copy.Account = cust }"),
        ("copy.Customer = cust", "copy.Customer = format(cust)"),
        ("copy.Customer = cust", 'cust = "changed"; copy.Customer = cust'),
        ("copy.Customer = cust", "return r; copy.Customer = cust"),
        ("copy.Customer = cust", 'panic("stopped"); copy.Customer = cust'),
        ("copy.Customer = cust", 'if true { panic("boom") }; copy.Customer = cust'),
        ("copy.Customer = cust", "if r == nil { return r }; copy.Customer = cust"),
        ("copy.Customer = cust", "if true { for {} }; copy.Customer = cust"),
        ("copy.Customer = cust", "copy.Account = cust"),
        ("copy.Customer = cust", "p := &copy; *p = nil; copy.Customer = cust"),
        ("copy.Customer = cust", "(copy) = nil; copy.Customer = cust"),
        ("copy.Customer = cust", "p := &(copy); *p = nil; copy.Customer = cust"),
        ("copy.Customer = cust", "((copy)) = nil; copy.Customer = cust"),
        ("copy.Customer = cust", "other.Customer = cust"),
        ("copy := r.Clone()", "copy := other.Clone()"),
        ("copy := r.Clone()", "copy := r.Clone(); copy = other"),
        ("Clone() *Record", "Clone() *Other"),
        ("return &Record{Tags: r.Tags}", "return nil"),
        ("cust string", "cust int"),
        ("Account string", "Cust string"),
        ("cust", "client"),
    ],
)
def test_a_spelling_or_a_different_assignment_cannot_supply_the_key(old, new):
    assert old in _RECORD
    assert not _pick(_CONFLICT, writer=_SHORT, helper=_RESERVE, source=_RECORD.replace(old, new))


@pytest.mark.parametrize(
    "method",
    [
        "func (r *Record) Other(cust string) { if r != nil { r.Account = cust } }",
        "func (r *Record) Other(cust, name string) { r.Account = cust }",
        "func (r *Record) Other(name, cust string) { r.Account = cust }",
        "func (r *Record) Other(cust string) { if r == nil { return }; r.Account = cust }",
        "func (r Record) Other(cust string) Record { r.Account = cust; return r }",
    ],
)
def test_another_method_can_assign_the_abbreviation_to_a_different_field(method):
    assert not _pick(_CONFLICT, writer=_SHORT, helper=_RESERVE, source=_RECORD + method + "\n")


@pytest.mark.parametrize("path,stale", [("extra_windows.go", ""), ("extra.go", "Other")])
def test_a_conditional_or_stale_method_can_still_compete(path, stale):
    extra = "package records\nfunc (r *Record) Other(cust string) { r.Account = cust }\n"
    assert not _pick(
        _CONFLICT, writer=_SHORT, helper=_RESERVE, source=_RECORD, extra={path: extra}, stale=stale
    )


def test_the_same_parameter_on_an_unrelated_type_does_not_compete():
    source = (
        _RECORD
        + "type Other struct { Account string }\nfunc (o *Other) Save(cust string) { o.Account = cust }\n"
    )
    assert _pick(_CONFLICT, writer=_SHORT, helper=_RESERVE, source=source) == _PAIR[::-1]


@pytest.mark.parametrize("name", ["Clone", "Fill", "Record", "Render", "protect"])
def test_an_abbreviated_key_still_needs_current_spans(name):
    assert not _pick(_CONFLICT, writer=_SHORT, helper=_RESERVE, source=_RECORD, stale=name)


@pytest.mark.parametrize("key,argument", [("Region", "region"), ("Cust2", "cust"), ("Crt", "crt")])
def test_an_unrelated_key_cannot_borrow_the_assignment(key, argument):
    assert not _pick(
        _CONFLICT,
        writer=_SHORT.replace("KeyCust", "Key" + key),
        helper=_RESERVE.replace("KeyCust", "Key" + key),
        source=_RECORD.replace("cust", argument),
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("customer key", "region key"),
        ("record customer", "event customer"),
        ("same key", "other key"),
        ("original value", "original region value"),
        ("stored", "never stored"),
        ("XML", "CSV"),
    ],
)
def test_conflicting_key_or_output_requests_do_not_load_source(old, new):
    catalog, _ = _catalog(_SHORT, _RESERVE, _RECORD)
    query = _CONFLICT.replace(old, new)
    assert not catalog.source_paths_for(query, expected_commit=_SHA)
    deferred = catalog.defer_sources(
        lambda *_: pytest.fail("unexpected read"), expected_commit=_SHA
    )
    assert deferred and not deferred.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize("links,named", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("gap", [" ", "  ", "\n", "\t"])
async def test_a_preview_cannot_replace_the_field_transfer(links, named, gap):
    name = "protectFields" if named else "protect"
    query = (
        "In XML records XMLWriter calls protectFields if a supplied field conflicts "
        "with the chosen customer key. Where is the original value renamed and "
        "where is the actual customer stored under that key?"
        if named
        else _CONFLICT
    )
    query = query.replace("XML records", "XML" + gap + "records")
    catalog, texts = _catalog(
        _SHORT.replace("protect", name),
        _RESERVE.replace("protect", name),
        _RECORD.partition("func (r *Record) Fill")[0] if named else _INPUT,
        links=links,
    )
    rows = (catalog._owners[name][0], catalog._owners["Render"][0])
    preview = {
        "as_of": {"status": "fresh", "commit": _SHA},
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
                "next": "code.read expected_commit=" + _SHA,
            }
            for row in rows
        ],
    }
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    read = Mock(return_value=texts)
    eager = catalog.with_sources(texts, expected_commit=_SHA)
    deferred = catalog.defer_sources(read, expected_commit=_SHA)
    assert eager and deferred
    assert not catalog.shortlist(query, expected_commit=_SHA)
    for view in (None, eager, deferred):
        result = await CodeClient(agent).file_selection(query, namespace="ns", sources=view)
        assert result.preview is preview and not result.shortlist
    read.assert_not_called()
