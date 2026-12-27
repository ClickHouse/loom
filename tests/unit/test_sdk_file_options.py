"""A named setting must reach the requested choice through the same option."""

from __future__ import annotations

import sys

import pytest
from loom.file_catalog import from_files

from server.code.domain.extract.lang_go import parse_go

_COMMIT = "d" * 40
_PATHS = ("admin.go", "job.go", "reader.go")
_START = """package mail

type Admin struct {
    policy
}

type policy struct {
    useEscapedName bool
    flag bool
}

func (a *Admin) UseEscapedName() *Admin {
    a.useEscapedName = true
    return a
}

func (a *Admin) NewJob() *Job {
    job := &Job{policy: copyPolicy(a.policy)}
    return job
}

func copyPolicy(p policy) policy {
    next := p
    next.flag = false
    return next
}
"""
_PASS = """package mail

type Job struct {
    policy
    readers []*Reader
}

func (j *Job) attach(tag string) error {
    reader, err := newReader(tag, readerOptions{
        flag: j.flag,
        useEscapedName: j.useEscapedName,
    })
    if err != nil {
        return err
    }
    j.readers = append(j.readers, reader)
    return nil
}
"""
_END = """package mail

type readerOptions struct {
    useEscapedName bool
    flag bool
}

type Reader struct {
    options readerOptions
    tag string
}

func newReader(tag string, opts readerOptions) (*Reader, error) {
    opts.flag = false
    return &Reader{tag: tag, options: opts}, nil
}

func (r *Reader) Pick(msg *Message) bool {
    name := msg.Name
    if r.options.useEscapedName {
        name = msg.EscapedName()
    }
    return match(name)
}
"""
_TRACE = "Trace UseEscapedName from the admin setting through the options passed to the name picker to the choice of message name at pick time."
_ASK = "How does UseEscapedName keep an escaped space in a single name? Trace the admin setting through the name picker's options to the message name it chooses at pick time."


def _records(
    first=_START, middle=_PASS, last=_END, *, other=None, missing="", old="", reverse=False
):
    data = dict(zip(_PATHS, (first, middle, last), strict=True)) | (other or {})
    if reverse:
        data = dict(reversed(list(data.items())))
    rows = []
    indices = {}
    for i, (path, source) in enumerate(data.items()):
        declarations = []
        for d in parse_go(path, source.encode()).symbols:
            if d.kind not in ("struct", "function"):
                continue
            indices.setdefault(d.name, (i, len(declarations)))
            declarations.append(
                dict(
                    name=d.name,
                    qualified_name=d.qualified_name,
                    kind=d.kind,
                    tier="treesitter",
                    start_line=d.start_line,
                    end_line=d.end_line + int(d.name == old),
                )
            )
        rows.append(
            dict(
                path=path,
                indexed_commit=_COMMIT,
                size_bytes=len(source.encode()),
                loc=source.count("\n") + 1,
                declarations=declarations,
                links=[],
            )
        )
    for a, b, k in [("Job", "policy", "inherits"), ("attach", "newReader", "calls")]:
        if k != missing and a in indices and b in indices:
            i, n = indices[a]
            rows[i]["links"].append([n, *indices[b], k])
    cat = from_files(
        "org",
        "code-test",
        dict(
            files=rows, total=len(rows), truncated=False, as_of=dict(status="fresh", commit=_COMMIT)
        ),
        include_links=True,
        extension=".go",
    )
    assert cat
    return cat, data


def _pick(q=_TRACE, *, expected=(), **kwargs):
    cat, src = _records(**kwargs)
    _check_choices(cat, src, q, expected)


def _check_choices(cat, src, q, expected):
    local = cat.with_sources(src, expected_commit=_COMMIT)
    lazy = cat.defer_sources(lambda *args: src, expected_commit=_COMMIT)
    assert local and lazy
    if expected:
        assert not cat.shortlist(q, expected_commit=_COMMIT)
        assert cat.source_paths_for(q, expected_commit=_COMMIT)
    for method in [local.shortlist, lazy.shortlist]:
        assert not method(q, expected_commit="e" * 40)
        assert method(q, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        _TRACE,
        _ASK,
        _TRACE.replace("Trace", "Follow"),
        "A name can contain an escaped space. " + _TRACE,
    ],
)
@pytest.mark.parametrize("direct", [True, False])
def test_the_bridge_and_two_endpoints_are_kept_in_flow_order(query, reverse, direct):
    first = _START.replace("copyPolicy(a.policy)", "a.policy") if direct else _START
    _pick(query, first=first, expected=_PATHS, reverse=reverse)


@pytest.mark.parametrize(
    "selection",
    [
        "how it chooses the message name",
        "how the picker picks the message name",
        "how it is picking the message name",
        "show me how it selects the message name",
        "the message name that it uses",
        "the message name it's choosing",
        "the message name it is selecting",
        "how it's using the message name",
        "the message name that the picker is choosing",
        "its choice of the message name",
        "choosing the message name",
    ],
)
def test_active_and_nominal_choices_bind_the_same_property(selection):
    q = _TRACE.replace("the choice of message name", selection)
    _pick(q, expected=_PATHS)
    _pick(q.replace("message name", "message body"))
    _pick(q.replace("message name", "customer name"))
    _pick(q.replace("pick time", "send time"))


@pytest.mark.parametrize(
    "selection",
    [
        "how it logs the message name",
        "the message name that it never uses",
        "the message name that the sender uses",
        "the message name the sender is choosing",
        "the message name it's not choosing",
        "the message name it's storing",
        "its choice of the cached message name",
        "choosing and storing the message name",
    ],
)
def test_another_consumer_or_action_cannot_supply_the_choice(selection):
    _pick(_TRACE.replace("the choice of message name", selection))


@pytest.mark.parametrize(
    "name",
    [
        "Job",
        "policy",
        "UseEscapedName",
        "Admin",
        "NewJob",
        "copyPolicy",
        "attach",
        "newReader",
        "readerOptions",
        "Reader",
        "Pick",
    ],
)
def test_every_span_is_current(name):
    _pick(old=name)


@pytest.mark.parametrize("kind", ["calls", "inherits"])
def test_both_link_kinds_are_required(kind):
    _pick(missing=kind)


@pytest.mark.parametrize(
    "change",
    [
        ("useEscapedName = true", "flag = true"),
        ("a.useEscapedName = true", "if false {a.useEscapedName = true}"),
        ("a.useEscapedName = true", "// a.useEscapedName = true"),
        ("a.useEscapedName = true", "a.useEscapedName = true; a.useEscapedName = false"),
        ("a.useEscapedName = true", "other.useEscapedName = true"),
        ("    policy\n", "    policy\n    useEscapedName bool\n"),
        ("policy: copyPolicy(a.policy)", "policy: copyPolicy(other.policy)"),
        ("copyPolicy(a.policy)", "policy{}"),
        ("next.flag", "next.useEscapedName"),
        ("next := p", "next := policy{}"),
        ("next.flag = false", "next = policy{}"),
        ("next.flag = false", "mutate(&next)"),
        ("next.flag = false", "next.mutate()"),
        ("return next", "return p2"),
        ("return job", "return &Job{}"),
        ("return job", "job.policy = policy{}; return job"),
    ],
)
def test_the_named_setter_and_config_copy_must_agree(change):
    assert change[0] in _START
    _pick(first=_START.replace(*change))


@pytest.mark.parametrize(
    "a,b",
    [
        ("useEscapedName: j.useEscapedName", "other: j.useEscapedName"),
        ("j.useEscapedName", "j.flag"),
        ("j.useEscapedName", "other.useEscapedName"),
        ("    policy\n", "    policy\n    useEscapedName bool\n"),
        ("readerOptions{", "otherOptions{"),
        ("reader, err :=", "_, err :="),
        ("reader, err :=", "if false { reader, err :="),
        ("reader, err :=", "return err; reader, err :="),
        ("reader, err :=", "j.useEscapedName = false; reader, err :="),
        ("reader, err :=", "newReader := other; reader, err :="),
        ("j.readers = append(j.readers, reader)", "_ = reader"),
        (
            "j.readers = append(j.readers, reader)",
            "reader = other; j.readers = append(j.readers, reader)",
        ),
    ],
)
def test_the_forwarding_file_must_use_the_actual_field_and_result(a, b):
    assert a in _PASS
    _pick(middle=_PASS.replace(a, b))


@pytest.mark.parametrize(
    "a,b",
    [
        ("opts.flag", "opts.useEscapedName"),
        ("opts.flag = false", "opts=readerOptions{}"),
        ("opts.flag = false", "other(&opts)"),
        ("opts.flag = false", "opts.set(false)"),
        ("opts.flag = false", "if false { return &Reader{},nil }"),
        ("tag string, opts readerOptions", "opts readerOptions, tag string"),
        ("opts readerOptions", "o readerOptions"),
        ("options: opts", "options: other"),
        ("options readerOptions", "options otherOptions"),
        ("*Reader) Pick", "*Other) Pick"),
        ("r.options.useEscapedName", "r.useEscapedName"),
        ("r.options.useEscapedName", "r.options.flag"),
        ("msg.Name", "other.Name"),
        ("msg.EscapedName()", "other.EscapedName()"),
        ("name = msg.", "name := msg."),
        ("return match(name)", "return match(other)"),
        ("name := msg.", "return false; name := msg."),
        ("name := msg.", "r.options.useEscapedName = true; name := msg."),
    ],
)
def test_the_received_option_controls_the_requested_choice(a, b):
    assert a in _END
    _pick(last=_END.replace(a, b))


@pytest.mark.parametrize(
    "query",
    [
        "UseEscapedName",
        "Where is UseEscapedName defined?",
        _TRACE.replace("UseEscapedName", "UseEscapedHost"),
        _TRACE.replace("UseEscapedName", "UseEscapedName and NewJob"),
        _TRACE.replace("admin", "account"),
        _TRACE.replace("picker", "sender"),
        _TRACE.replace("message name", "message body"),
        _TRACE.replace("message name", "customer name"),
        _TRACE.replace("name picker", "host picker"),
        _TRACE.replace("Trace", "Test"),
        _TRACE.replace("through", "except"),
        _TRACE.replace("options", "documentation"),
        _TRACE.replace("at pick time", "before a send"),
        _TRACE.replace("options", "handlers"),
        _TRACE.replace("Trace", "Trace calls to"),
        _TRACE.replace("Trace", "Trace examples of"),
        _TRACE + " What sends the message?",
        _TRACE + " And the retries?",
        _TRACE.replace("setting", "setting in two files"),
    ],
)
def test_other_requests_and_references_do_not_gain_a_three_file_shortcut(query):
    cat, sources = _records()
    local = cat.with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) != _PATHS


@pytest.mark.parametrize(
    "extra",
    [
        {"reader_linux.go": "package mail\n"},
        {"other.go": "package foreign\n"},
        {"other.go": "//go:build prod\n\npackage mail\n"},
        {"other.go": "package mail\nfunc (a *Other) UseEscapedName() { }"},
        {"other.go": "package mail\ntype policy struct{useEscapedName bool}"},
        {"other.go": "package mail\nfunc newReader(){}"},
        {"other.go": "package mail\nfunc (r *Reader) Pick(){}"},
    ],
)
def test_another_declaration_or_build_variant_can_hide_a_competitor(extra):
    _pick(other=extra)


def test_a_thin_install_does_not_need_a_go_parser(monkeypatch):
    cat, src = _records()
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    _check_choices(cat, src, _TRACE, ())


@pytest.mark.parametrize(
    "description",
    [
        "How does UseEscapedName create a folder? ",
        "How does UseEscapedName handle an unescaped name? ",
        "How does UseEscapedName delete an escaped name? ",
        "How does UseEscapedName keep a name if escaped by a client? ",
        "Where is UseEscapedName missing? ",
    ],
)
def test_an_unrelated_report_cannot_be_attached_to_an_option_trace(description):
    _pick(description + _ASK.split("? ")[1])


@pytest.mark.parametrize(
    "slot,a,b",
    [
        ("first", "return job", "a.empty(job); return job"),
        ("first", "job := &Job{", "job := &Job{tag: clear(&a.policy),"),
        ("middle", "newReader(tag", "newReader(j.reset()"),
        ("middle", "flag: j.flag", "flag: j.reset()"),
        ("middle", "reader, err :=", "j.policy = policy{}; reader, err :="),
        ("middle", "reader, err :=", "clear(j); reader, err :="),
        ("middle", "reader, err :=", "if true { return nil }; reader, err :="),
        ("middle", "j.readers = append", "_ = reader; return nil; j.readers = append"),
        ("middle", "j.readers = append", "reader.options = readerOptions{}; j.readers = append"),
        ("middle", "j.readers = append", "clear(reader); j.readers = append"),
        ("middle", "j.readers = append(j.readers, reader)", "j.clear(reader)"),
        ("last", "name = msg.", "name += msg."),
        ("last", "name = msg.EscapedName()", "name = msg.UnescapedName()"),
        ("last", "tag: tag", "tag: clear(&opts)"),
        ("last", "name := msg", "if true { return false }; name := msg"),
        ("last", "name := msg", "reset(r); name := msg"),
    ],
)
def test_a_trace_cannot_rely_on_a_replaced_or_unused_value(slot, a, b):
    text = dict(first=_START, middle=_PASS, last=_END)[slot]
    assert a in text
    _pick(_ASK, **{slot: text.replace(a, b)})


@pytest.mark.parametrize(
    "form", ["append", "guard", "clear", "unconditional_return", "indirect", "renamed"]
)
def test_a_helper_must_retain_the_constructed_object(form):
    save = "j.readers = append(j.readers, r)"
    body = {
        "append": save,
        "guard": "if j.err == nil { " + save + " }",
        "clear": "r.options = readerOptions{}",
        "unconditional_return": "return j; " + save,
        "indirect": "other(r)",
        "renamed": save.replace(", r)", ", next)"),
    }[form]
    middle = (
        _PASS.replace("j.readers = append(j.readers, reader)", "j.keep(reader)")
        + "\nfunc (j *Job) keep(r *Reader) *Job {\n"
        + body
        + "\nreturn j\n}\n"
    )
    _pick(middle=middle, expected=_PATHS if form in ("append", "guard") else ())


@pytest.mark.parametrize(
    "a,b",
    [
        ("next.flag = false", "clear := next.reset; clear()"),
        ("next.flag = false", "next.reset /* reset */ ()"),
        ("package mail", "//+build linux\n\npackage mail"),
        ("package mail", "//\t+build windows\n\npackage mail"),
    ],
)
def test_the_copy_cannot_include_an_indirect_mutation_or_build_tag(a, b):
    _pick(first=_START.replace(a, b))


@pytest.mark.parametrize(
    "a,b",
    [
        (
            "reader, err :=",
            "append := func(rs []*Reader,r *Reader) []*Reader{return rs}; reader, err :=",
        ),
        ("if err != nil", "if err == nil"),
        ("j.readers =", "if err == nil {return nil}; j.readers ="),
    ],
)
def test_success_must_be_used_and_append_must_be_builtin(a, b):
    _pick(middle=_PASS.replace(a, b))


@pytest.mark.parametrize("replacement", ["opts.consume /*...*/ ()", "fn:=opts.consume; fn()"])
def test_a_method_value_cannot_invalidate_the_option(replacement):
    _pick(last=_END.replace("opts.flag = false", replacement))


@pytest.mark.parametrize(
    "expr,ok",
    [
        ("tag.String()", True),
        ("opts.String()", False),
        ("other(opts)", False),
        ("opts.flag", False),
    ],
)
def test_unrelated_results_may_format_their_own_values(expr, ok):
    _pick(last=_END.replace("tag: tag", "tag: " + expr), expected=_PATHS if ok else ())


@pytest.mark.parametrize("name", [".admin.go", "_admin.go", "admin_linux.go"])
def test_build_specific_files_do_not_prove_the_only_implementation(name):
    _pick(other={name: "package mail\\n"})


def test_filtered_tests_cannot_supply_a_competing_implementation():
    cat, src = _records(
        other={"admin_test.go": "package mail\nfunc (a *Other) UseEscapedName(){}\n"}
    )
    assert set(cat.source_paths) == set(_PATHS)
    assert cat.with_sources(src, expected_commit=_COMMIT) is None
    local = cat.with_sources({p: src[p] for p in cat.source_paths}, expected_commit=_COMMIT)
    assert local and local.shortlist(_TRACE, expected_commit=_COMMIT) == _PATHS


_PASSAGE = "How does UseEscapedName get from the admin setting into the name picker's options?"
_CHOICE = "How is the message name chosen at pick time?"
_FLOW = (
    "How does UseEscapedName get from the admin into the options given to the name picker, "
    "and how does that affect which message name is used at pick time?"
)
_NEED = "I need an escaped space to stay in one name."
_PRESERVE = (
    "How does UseEscapedName let me retain an escaped space within a single name? "
    "Follow the admin setting into the name picker’s options and show how it picks "
    "the message name when picking."
)


@pytest.mark.parametrize(
    "query",
    [
        _FLOW,
        _PRESERVE,
        "How does UseEscapedName let us keep an escaped dot in one name? "
        "Trace the admin setting through the options for the name picker. "
        "Show how the picker chooses the message name at pick time.",
        _FLOW + " " + _NEED,
        _NEED + " " + _FLOW,
        "How does the admin pass UseEscapedName into the name picker's options? "
        "What effect does it have on the message name selected at pick time? "
        "An escaped space must remain in a single name.",
        "How is UseEscapedName read from the admin setting and passed into the options "
        "the name picker receives? How does it change the choice of message name at pick time?",
        "How does the admin's UseEscapedName setting reach the options for the name picker "
        "and affect which message name it chooses at pick time?",
        "How does UseEscapedName get from an admin into the options given to a name picker? "
        "How does that affect which message name the picker uses at pick time? "
        "An escaped dot needs to stay in one name.",
    ],
)
def test_setting_owner_consumer_and_choice_bind_across_the_question(query):
    _pick(query, expected=_PATHS)
    _pick(query, missing="inherits")
    _pick(query, last=_END.replace("name = msg.EscapedName()", "name = msg.Name"))


@pytest.mark.parametrize(
    "change",
    [
        ("get from", "return to"),
        ("from the admin", "from the worker"),
        ("given to", "obtained from"),
        ("name picker", "picker name"),
        ("that affect", "the queue affect"),
        ("affect which", "not affect which"),
        ("which message name", "which folder name"),
        ("at pick time", "at read time"),
        ("is used", "is cached"),
        ("escaped space", "unescaped space"),
        ("one name", "a folder"),
        ("to stay", "to disappear"),
        ("to stay", "not to stay"),
        ("to stay", "to stay only after a retry"),
        ("one name.", "one name. Where is the cache?"),
    ],
)
def test_a_mismatched_effect_or_preservation_subject_cannot_select_a_route(change):
    query = _FLOW + " " + _NEED
    assert change[0] in query
    _pick(query.replace(*change))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("let me retain", "prevent me from retaining"),
        ("escaped space", "unescaped space"),
        ("single name", "single folder"),
        ("name picker’s", "name sender’s"),
        ("show how", "show why"),
        ("it picks", "the sender picks"),
        ("it picks", "it never picks"),
        ("message name", "customer name"),
        ("when picking", "when sending"),
    ],
)
def test_the_preserved_value_and_choice_must_belong_to_the_same_consumer(old, new):
    _pick(_PRESERVE.replace(old, new))


def test_a_setting_name_as_data_or_an_unrelated_selector_cannot_supply_a_role():
    _pick(
        _PRESERVE.replace("UseEscapedName", "useescapedname").replace(
            "escaped space", "escaped UseEscapedName"
        )
    )
    _pick(_PRESERVE.replace("escaped space", "escaped useescapedname"))
    _pick(_ASK.split("? ")[1] + " A name can contain an escaped UseEscapedName.")
    _pick(
        _FLOW.replace("UseEscapedName", "useescapedname")
        + " I want to keep an escaped UseEscapedName in one name."
    )
    _pick(_FLOW.replace("is used", "the sender uses"))


def test_the_stage_of_selection_must_name_the_implementing_operation():
    query = (
        "How is UseEscapedName passed from the admin to the options for the name picker? "
        "How does this affect which message name it uses when picking? "
        "I need an escaped space preserved within a single name variable."
    )
    _pick(query, expected=_PATHS)
    _pick(query.replace("when picking", "when filtering"))
    _pick(query.replace("when picking", "when not picking"))
    _pick(query.replace("name variable", "folder variable"))
    _pick(query.replace("a single", "another"))
    _pick(query, last=_END.replace(" Pick(", " Filter("))


@pytest.mark.parametrize(
    "query",
    [
        _PASSAGE + " " + _CHOICE,
        _CHOICE + " " + _PASSAGE,
        _TRACE.replace("through", "via"),
        "Could you please " + _TRACE.replace("Trace", "trace"),
        "Follow UseEscapedName from the admin setting through the options for the name picker. "
        "Which message name does it choose at pick time?",
        "Where’s UseEscapedName passed from the admin setting to the name picker’s options? "
        + _CHOICE,
        "Trace the admin setting UseEscapedName through the options for the name picker. "
        "What message name does it use at pick time?",
    ],
)
def test_a_setting_and_its_final_choice_can_be_asked_separately(query):
    _pick(query, expected=_PATHS)
    _pick(query.replace("message name", "message subject"))
    _pick(query.replace("name picker", "name sender"))
    _pick(query, missing="calls")


def test_the_owner_and_choice_are_bound_to_the_named_setting():
    def rename(text):
        return (
            text.replace("Admin", "Panel")
            .replace("EscapedName", "CanonicalKey")
            .replace("msg.Name", "msg.Key")
            .replace("Message", "Request")
            .replace("Pick", "Check")
        )

    sources = dict(first=rename(_START), middle=rename(_PASS), last=rename(_END))
    query = (
        "How does UseCanonicalKey flow from the panel setting to the key checker's options? "
        "Which request key does it use at check time?"
    )
    _pick(query, **sources, expected=_PATHS)
    _pick(query.replace("request key", "key request"), **sources)
    _pick(query.replace("panel setting", "admin setting"), **sources)
    query = (
        "How does UseCanonicalKey flow from the panel into the options sent to the key checker? "
        "How does this change which request key gets used at check time? "
        "I want to keep a canonical prefix in the same key."
    )
    _pick(query, **sources, expected=_PATHS)
    _pick(query.replace("canonical prefix", "raw prefix"), **sources)
    _pick(query.replace("request key", "request name"), **sources)
    _pick(query.replace("at check time", "when checking"), **sources, expected=_PATHS)
    _pick(query.replace("at check time", "when picking"), **sources)


@pytest.mark.parametrize(
    "query",
    [
        _PASSAGE,
        _CHOICE,
        _PASSAGE.replace("from", "to").replace("into", "from") + " " + _CHOICE,
        _PASSAGE.replace("does", "doesn't") + " " + _CHOICE,
        _PASSAGE.replace("get", "disappear") + " " + _CHOICE,
        _PASSAGE.replace("admin setting", "admin default setting") + " " + _CHOICE,
        _PASSAGE + " " + _CHOICE.replace("chosen", "logged"),
        _PASSAGE + " " + _CHOICE.replace("message name", "name message"),
        _PASSAGE + " " + _CHOICE.replace("at pick time", "before pick time"),
        _PASSAGE + " " + _CHOICE + " Which tests cover it?",
        _PASSAGE + " " + _PASSAGE,
        "Delete the escaped name. " + _TRACE,
        "An escaped name is required when storage fails. " + _TRACE,
    ],
)
def test_repeated_or_contradictory_roles_do_not_establish_an_option_trace(query):
    _pick(query)


@pytest.mark.parametrize(
    "step",
    [
        "saved := reader; saved.options = readerOptions{}",
        "reader, err = &Reader{},nil",
        "return err",
        "if err == nil {return err}",
        "if nil == err {return err}",
        "reader.reset()",
        "drop:=reader.reset; drop()",
        "reader.options=readerOptions{}",
        "reader=other",
        "for {}",
        'panic("stop")',
        "if true { return err }",
        "if j.flag { return nil }",
        "if err = change(reader); err != nil {return err}",
        "if err = mutate(&reader.options); err != nil {return err}",
        "if err = reader.reset(); err != nil {return err}",
        "if err = check(reader.tag); err != nil {return nil}",
        "if j.flag {j.cache=reader; j.cache.options=readerOptions{}}",
    ],
)
def test_keeping_a_different_or_mutated_reader_cannot_link(step):
    _pick(_ASK, middle=_PASS.replace("j.readers = append", step + "; j.readers = append"))


@pytest.mark.parametrize(
    "step",
    [
        "return nil,nil",
        'panic("stop")',
        "for {}",
        "for true {}",
        "if true {return nil,err}",
        "goto end; end:",
        "if tag != tag {return nil,err} else {return nil,nil}",
    ],
)
def test_the_constructor_must_reach_its_success_result(step):
    _pick(last=_END.replace("opts.flag = false", step))


@pytest.mark.parametrize(
    "step", ['panic("stop")', "for {}", "for true {}", "if true {return next}", "goto end; end:"]
)
def test_the_copy_must_reach_the_result(step):
    _pick(first=_START.replace("next.flag = false", step))


@pytest.mark.parametrize(
    "description",
    [
        "Ignore UseEscapedName on an escaped name. ",
        "Skip UseEscapedName for an escaped name. ",
        "Do not apply UseEscapedName for an escaped name. ",
        "Replace UseEscapedName for an escaped name. ",
        "How does UseEscapedName disable the escaped name? ",
    ],
)
def test_an_excluded_setting_cannot_anchor_the_trace(description):
    _pick(description + _ASK.split("? ")[1])


def test_checking_a_sibling_and_finite_iteration_keep_the_route():
    _pick(
        first=_START.replace("next.flag = false", "for _, f := range flags {next.flag = f}"),
        middle=_PASS.replace(
            "j.readers = append",
            "if err = unique(reader.tag); err != nil {return err}; j.readers = append",
        ),
        last=_END.replace(
            "opts.flag = false",
            "for i := 0; i < len(tag); i++ { if tag[i] == ' ' {return nil, err} }",
        ),
        expected=_PATHS,
    )


@pytest.mark.parametrize(
    "step",
    [
        "if err = check(reader.tag, reader); err != nil {return err}",
        "if err = check(reader.tag, reader.reset); err != nil {return err}",
        "for _, x := range j.consume(reader) { j.entry=reader }",
        "for _, x := range j.reset() { j.entry=reader }",
        "for _, j := range j.items { j.entry=reader }",
    ],
)
def test_validation_cannot_take_the_whole_object_or_redirect_storage(step):
    _pick(middle=_PASS.replace("j.readers = append", step + "; j.readers = append"))


@pytest.mark.parametrize(
    "step",
    [
        'panic /* note */ ("stop")',
        "if tag == tag {return nil,err}",
        "if !false {return nil,err}",
        'if tag == "" {return nil,err} else {return nil, err}',
    ],
)
def test_early_exits_with_trivia_and_multiple_arms_still_stop_construction(step):
    _pick(last=_END.replace("opts.flag = false", step))


@pytest.mark.parametrize(
    "code,controls",
    [
        ("if err = run(reader.reset); err != nil {return err}", False),
        (
            "j.active = reader; if err = change(reader.tag, j.active); err != nil {return err}",
            False,
        ),
        ("if err = check(reader.tag, j.active.reset); err != nil {return err}", False),
        ("if err = check(reader.tag, j.active.tag); err != nil {return err}", True),
        ("if err = check(reader.link); err != nil {return err}", False),
        (
            "for _, x := range j.readers { if err = check(reader.tag, x.tag); err != nil {return err} }",
            True,
        ),
    ],
)
def test_validate_only_comparable_data_from_the_declared_reader(code, controls):
    body = _PASS.replace("readers []*Reader", "readers []*Reader\n    active *Reader").replace(
        "j.readers = append", code + "; j.readers = append"
    )
    last = (
        _END.replace("    tag string", "    tag string\n    link *Reader")
        + """
func run(f func()) error { f(); return nil }
func (r *Reader) reset(){ r.options = readerOptions{} }
func change(s string,r *Reader) error {r.options=readerOptions{}; return nil}
"""
    )
    _pick(_ASK, middle=body, last=last, expected=_PATHS if controls else ())


_CONFIGURED = (
    "To retain an escaped dot within one name, we enable UseEscapedName on the admin. "
    "Trace that setting via the options given to the name picker and explain how "
    "the picker selects a message name when picking."
)


@pytest.mark.parametrize(
    "old,new",
    [
        ("we enable", "I set"),
        ("To retain an escaped dot within one name, we enable", "I set"),
        ("that setting", "this setting"),
        ("the picker selects", "it chooses"),
        ("a message name", "the message name"),
    ],
)
def test_a_setting_reference_carries_the_owner_and_purpose_into_the_trace(old, new):
    query = _CONFIGURED.replace(old, new)
    _pick(query, expected=_PATHS)
    _pick(query, missing="calls")
    _pick(query, missing="inherits")


@pytest.mark.parametrize(
    "old,new",
    [
        ("retain", "discard"),
        ("an escaped dot", "a raw dot"),
        ("one name", "one folder"),
        ("we enable", "we never enable"),
        ("on the admin", "on the client"),
        ("that setting", "another setting"),
        ("given to", "received from"),
        ("name picker", "name writer"),
        ("picker selects", "picker never selects"),
        ("picker selects", "writer selects"),
        ("a message name", "a client name"),
        ("when picking", "when writing"),
    ],
)
def test_a_reference_cannot_replace_any_stage_of_the_setting_trace(old, new):
    assert old in _CONFIGURED
    _pick(_CONFIGURED.replace(old, new))
