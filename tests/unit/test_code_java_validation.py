"""A Java action can reject an invalid input before checking the completed result."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_documentation import _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order

_QUERY = (
    'I configure reader.field("width").asNumber().positive(). '
    'Does reader.read("width") throw? What error occurs for reader.read("width", "0")?'
)


def _rows() -> tuple[list[CodeUnit], _SearchState]:
    owner = "FrameReader"
    doc = _unit(1, owner).model_copy(
        update={"kind": "other", "symbol": "", "body": "/** Reads fields from a frame. */\n"}
    )
    builder = _unit(2, "FieldBuilder").model_copy(
        update={
            "kind": "other",
            "symbol": "",
            "body": "/** Returned by {@link FrameReader#field(String)}. */\n",
        }
    )
    doc.end_line, builder.end_line = doc.start_line, builder.start_line
    rows = [
        doc,
        builder,
        _unit(3, owner),
        _unit(4, "Field"),
        _unit(5, "Other"),
        _function(
            6,
            "read",
            (
                "public Frame read(String... data) { Frame frame = new Frame(); "
                "for (String token : data) stage.consume(this, token, frame); "
                "validate(frame); return frame; }"
            ),
            owner,
        ),
        _function(
            7,
            "validate",
            (
                "private void validate(Frame result) { if (result.isEmpty()) throw new EmptyFrame(); }"
            ),
            owner,
        ),
        _function(
            8, "field", "public FieldBuilder field(String name) { return get(name); }", owner
        ),
        _function(
            9,
            "asNumber",
            (
                "public Field<Integer> asNumber() { Field<Integer> f = new NumberField<>(key()); "
                "reader.register(f); return f; }"
            ),
            "FieldBuilder",
        ),
        _function(
            10,
            "consume",
            (
                "@Override protected void consume(FrameReader reader, String token, Frame frame) { "
                "if (token.isBlank()) throw new BadNumber(); frame.put(token); }"
            ),
            "NumberField",
        ),
    ]
    rows[2].body = "class FrameReader { private Field<?> stage; }\n"
    rows[2].end_line = rows[2].start_line
    st = _state()
    st.java_methods["read"] = (rows[5].path, rows[5].symbol)
    return rows, st


async def test_the_check_and_the_selected_implementation_appear_with_the_public_action() -> None:
    rows, st = _rows()
    ordered = await _order(st, rows, _QUERY)
    assert [u.unit_id for u in ordered[:5]] == ["1", "6", "7", "9", "10"]
    assert st.result.pool == ordered
    assert [u.score for u in ordered] == [u.score for u in rows]
    await _serve(st, ordered, _QUERY, 1200)
    assert all(u.body for u in st.result.units[1:])
    assert st.result.tokens_returned <= 1200
    assert "throw new EmptyFrame" in st.result.units[2].body
    assert "throw new BadNumber" in st.result.units[4].body


@pytest.mark.parametrize(
    "change",
    [
        "type",
        "input",
        "unverified",
        "chained",
        "indexed",
        "caller",
        "method",
        "returned",
        "local",
        "throws",
        "method_not_argument",
        "assigned",
        "nested",
        "named",
        "other",
        "multiple",
        "missing",
        "history",
        "origin",
    ],
)
def test_a_named_action_needs_a_unique_check_on_the_returned_object(change: str) -> None:
    rows, st = _rows()
    query = _QUERY
    match change:
        case "type":
            query = "OtherReader reader = new OtherReader(); " + query
        case "input":
            query = query.replace('"0"', "7")
        case "unverified":
            st.java_methods.clear()
        case "chained":
            query = query.replace('reader.read("width")', 'reader.read("width").save()')
        case "indexed":
            query = query.replace('reader.read("width")', 'reader.read("width")[0]')
        case "caller":
            query = 'Which functions call reader.read("x") when an error occurs?'
        case "method":
            query = query.replace("reader.read", "other.read")
        case "returned":
            rows[5].body = rows[5].body.replace("return frame", "return another")
        case "local":
            rows[5].body = rows[5].body.replace("validate(frame)", "other.validate(frame)")
        case "throws":
            rows[6].body = rows[6].body.replace("throw new", "log(new").replace("();", "());")
        case "method_not_argument":
            rows[6].body = rows[6].body.replace("result.isEmpty()", "result() == null")
        case "assigned":
            rows[5].body = rows[5].body.replace("return frame", "frame = other; return frame")
        case "nested":
            rows[5].body = rows[5].body.replace("validate(frame)", "defer(() -> validate(frame))")
        case "named":
            st = _state(2)
        case "other":
            query = query.replace("throw", "write").replace("error", "output")
        case "multiple":
            rows[5].body = rows[5].body.replace("return frame", "check(frame); return frame")
            rows.append(
                _function(
                    11, "check", rows[6].body.replace("validate", "check").rstrip(), "FrameReader"
                )
            )
        case "missing":
            rows[6].elided = True
        case "history":
            st.history_units = [rows[1]]
        case "origin":
            rows[8].namespace = "elsewhere"
    assert place_java_context(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (5, "validate(frame)", "if (enabled()) validate(frame)"),
        (5, "validate(frame)", "try { validate(frame); } catch (Failure e) {}"),
        (5, "validate(frame)", "Runnable r = () -> validate(frame)"),
        (5, "validate(frame)", "validate(other)"),
        (5, "validate(frame)", "this.frame = frame; if (ready) { validate(frame); }"),
        (6, "result.isEmpty()", "other.isEmpty()"),
        (6, "if (result.isEmpty())", "log(result); if (other.isEmpty())"),
        (6, "if (result.isEmpty())", "result = replacement; if (result.isEmpty())"),
        (
            6,
            "if (result.isEmpty()) throw new EmptyFrame();",
            "try { if (result.isEmpty()) throw new EmptyFrame(); } catch (EmptyFrame e) {}",
        ),
    ],
)
def test_help_for_one_result_does_not_replace_the_page_for_another(
    index: int, old: str, new: str
) -> None:
    rows, st = _rows()
    assert old in rows[index].body
    rows[index].body = rows[index].body.replace(old, new)
    assert place_java_context(st, rows, _QUERY, []) is rows
    assert not st.body_group


def test_a_field_checked_before_the_same_named_local_is_not_the_result() -> None:
    rows, st = _rows()
    rows[5].body = (
        rows[5]
        .body.replace("validate(frame); ", "")
        .replace("Frame frame =", "clear(); validate(frame); Frame frame =")
    )
    assert place_java_context(st, rows, _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "change",
    [
        "A DifferentReader is configured. ",
        "I have a reader of type api.Parser. ",
        "I'm using a Parser called reader. Here's my example. ",
        "Parser backup, reader; ",
        "I also call reset(). ",
        "Suppose that the field is defined by other.<String>init(). ",
        "For another.reader.read(data), ",
        "We also call read(readData()). ",
        "I use other .read(data). ",
        'I call reader .read("x"). ',
        "Try reader.read(data). ",
        "Consider reader.read(nested()). ",
        "Ignore // reader.read(). ",
    ],
)
def test_a_conflicting_action_keeps_the_original_page(change: str) -> None:
    rows, st = _rows()
    assert place_java_context(st, rows, change + _QUERY, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    ("i", "old", "new"),
    [
        (7, "FieldBuilder", "OtherBuilder"),
        (7, "String", "boolean"),
        (8, "new NumberField", "new OtherField"),
        (8, "new NumberField<>(key())", "new NumberField<>(key()).asText()"),
        (8, "new NumberField<>(key())", "new NumberField<>(key()).copy(key(), other())"),
        (8, "return f", "return another"),
        (8, "register(f)", "register(other)"),
        (8, "asNumber()", "asNumber(int n)"),
        (9, "FrameReader", "OtherReader"),
        (9, "Frame frame", "Other frame"),
        (9, "@Override ", ""),
        (9, "throw new BadNumber();", "return;"),
        (9, "void consume", "void render"),
        (5, "stage.consume", "stage.save"),
        (5, "this, token, frame", "this, token, other"),
        (5, "this, token, frame", "other, token, frame"),
        (
            9,
            "if (token.isBlank()) throw new BadNumber();",
            "try { if (token.isBlank()) throw new BadNumber(); } catch (BadNumber e) {}",
        ),
    ],
)
def test_an_unrelated_override_cannot_join_the_result(i: int, old: str, new: str) -> None:
    rows, st = _rows()
    assert old in rows[i].body
    rows[i].body = rows[i].body.replace(old, new)
    ordered = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in ordered[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")


def test_nested_calls_inside_a_constructor_preserve_the_allocated_type() -> None:
    rows, st = _rows()
    rows[8].body = rows[8].body.replace("key()", "alias(key(), name()), options()")
    place_java_context(st, rows, _QUERY, [])
    assert st.body_group == ("6", "7", "9", "10")


def _forwarder() -> tuple[list[CodeUnit], _SearchState]:
    rows, st = _rows()
    rows[5].body = rows[5].body.replace("stage.consume", "stage.process")
    rows.append(
        _function(
            11,
            "process",
            "final void process(FrameReader reader, String token, Frame frame) { "
            "if (active) consume(reader, token, frame); }",
            "Field",
        )
    )
    return rows, st


def _indirect() -> tuple[list[CodeUnit], _SearchState]:
    rows, st = _forwarder()
    rows[2].body = "class FrameReader { private Stage stage; private Field<?> field; }\n"
    rows[5].body = rows[5].body.replace("stage.process", "stage.route")
    rows[10].body = rows[10].body.replace("Frame frame)", "Frame frame, boolean valid)")
    rows.append(
        _function(
            12,
            "handle",
            "void handle(String token, Frame frame) { field.process(this, token, frame, true); }",
            "FrameReader",
        )
    )
    rows.append(
        _function(
            14,
            "route",
            "void route(FrameReader caller, String token, Frame result) { "
            "caller.handle(token, result); }",
            "Stage",
        )
    )
    return rows, st


@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("kind", ["AuditSink", "Field<String>", ""])
async def test_the_named_receiver_must_accept_the_configured_type(
    forwarded: bool, kind: str
) -> None:
    rows, st = _forwarder() if forwarded else _rows()
    if kind:
        rows[2].body = f"class FrameReader {{ private final {kind} stage; }}\n"
    else:
        rows[2].body = "class FrameReader { }\n"
    rows.append(
        _function(
            15,
            "consume",
            "final void consume(FrameReader reader, String token, Frame frame) { log(token); }",
            "AuditSink",
        )
    )
    ordered = await _order(st, rows, _QUERY)
    assert st.body_group == ("6", "7")
    await _serve(st, ordered, _QUERY, 1200)
    assert not any("BadNumber" in u.body for u in st.result.units)


@pytest.mark.parametrize(
    "change",
    [
        "matching",
        "other",
        "comment",
        "detached",
        "extra",
        "shadowed",
        "overload",
        "missing_import",
        "wrong_literal",
        "boolean",
        "chained",
        "sibling",
        "caught",
        "indirect",
        "wrong_arity",
        "literal",
    ],
)
async def test_the_callback_must_come_from_the_stage_factory_on_the_reader(change: str) -> None:
    rows, st = _indirect()
    if change != "missing_import":
        rows[0].body += "import static pkg.Stage.active;\n"
    rows[2].body = rows[2].body.replace("Stage stage", "Stage stage = active()")
    rows[12] = _function(
        14,
        "active",
        "static Stage active() { return new Stage() { @Override protected void "
        "route(FrameReader caller, String token, Frame result) { "
        "String input = token.trim(); caller.handle(input, token, result); } }; }",
        "Stage",
    )
    rows[11].body = rows[11].body.replace("handle(", "handle(String input, ")
    if change == "other":
        rows[2].body = rows[2].body.replace("active()", "inactive()")
    elif change == "detached":
        rows[12].body = rows[12].body.replace("String input", "} void replay() { String input")
    elif change == "comment":
        rows[12].body = rows[12].body.replace(
            "caller.handle(input, token, result);", "/* caller.handle(input, token, result); */"
        )
    elif change == "extra":
        rows[12].body = rows[12].body.replace("String input", "Integer input")
    elif change in {"overload", "shadowed"}:
        if change == "overload":
            rows[12].body = rows[12].body.replace("active()", "active(boolean foo)")
        rows.append(
            _function(
                15,
                "active",
                "static Stage active() { return another; }",
                "FrameReader" if change == "shadowed" else "Stage",
            )
        )
        if change == "overload":
            rows[-1].symbol += "#2"
    elif change in {"boolean", "wrong_literal", "wrong_arity"}:
        rows[12].body = rows[12].body.replace("active()", "active(final boolean foo)")
        if change != "wrong_arity":
            arg = "true" if change == "boolean" else "42"
            rows[2].body = rows[2].body.replace("active()", f"active({arg})")
    elif change in {"chained", "literal"}:
        call = 'active("choice")' if change == "literal" else "active().other()"
        rows[2].body = rows[2].body.replace("active()", call)
    elif change == "sibling":
        rows[12].body = rows[12].body.replace(
            "String input", "try { open(); } catch (Failure e) { log(e); } String input"
        )
    elif change in {"caught", "indirect"}:
        call = "caller.handle(input, token, result);"
        code = (
            "Runnable work = () -> " + call
            if change == "indirect"
            else "try { " + call + " } catch (BadNumber ignored) {}"
        )
        rows[12].body = rows[12].body.replace(call, code)
    ordered = await _order(st, rows, _QUERY)
    accepted = change in {"matching", "boolean", "sibling"}
    assert st.body_group == (("6", "7", "9", "10") if accepted else ("6", "7"))
    await _serve(st, ordered, _QUERY, 1200)
    assert any("BadNumber" in u.body for u in st.result.units) == accepted


@pytest.mark.parametrize("kind", ["Field<?>", "NumberField", "AuditSink", "Field<String>", ""])
def test_a_lookup_needs_a_compatible_result_declaration(kind: str) -> None:
    rows, st = _indirect()
    rows[11].body = rows[11].body.replace("field.process(", "find(token).process(")
    if kind:
        rows.append(
            _function(
                15,
                "find",
                f"private {kind} find(String name) {{ return registry.get(name); }}",
                "FrameReader",
            )
        )
    place_java_context(st, rows, _QUERY, [])
    accepted = kind in {"Field<?>", "NumberField"}
    assert st.body_group == (("6", "7", "9", "10") if accepted else ("6", "7"))


@pytest.mark.parametrize(
    "change",
    ["unrelated", "missing", "different", "result", "token", "reader", "argument", "rebound"],
)
async def test_an_indirect_call_needs_a_matching_route_to_the_reader(change: str) -> None:
    rows, st = _indirect()
    if change == "unrelated":
        rows[2].body = rows[2].body.replace("Stage stage", "AuditSink stage = new AuditSink()")
        rows[5].body = rows[5].body.replace("stage.route", "stage.record")
        rows[11].body = rows[11].body.replace("handle(", "replay(")
        rows[11].symbol = rows[11].symbol.replace(".handle", ".replay")
        rows.append(
            _function(
                15,
                "record",
                "void record(FrameReader reader, String token, Frame result) { log(token); }",
                "AuditSink",
            )
        )
    elif change == "missing":
        rows.pop()
    elif change == "different":
        rows[2].body = rows[2].body.replace("Stage stage", "AuditSink stage")
    else:
        rows[12].body = rows[12].body.replace(
            "caller.handle(token, result)",
            {
                "result": "caller.handle(token, other)",
                "token": "caller.handle(other, result)",
                "reader": "other.handle(token, result)",
                "argument": "caller.handle(42, token, result)",
                "rebound": "result = other; caller.handle(token, result)",
            }[change],
        )
    ordered = await _order(st, rows, _QUERY)
    assert st.body_group == ("6", "7")
    await _serve(st, ordered, _QUERY, 1200)
    assert not any("BadNumber" in u.body for u in st.result.units)


@pytest.mark.parametrize("route", ["direct", "through_base", "indirect"])
@pytest.mark.parametrize("source", ["static", "local", "nested", "assignment"])
def test_an_explicitly_different_dispatch_target_cannot_supply_a_rule(
    route: str, source: str
) -> None:
    rows, st = {"direct": _rows, "through_base": _forwarder, "indirect": _indirect}[route]()
    receiver = "field" if route == "indirect" else "stage"
    caller = rows[11] if route == "indirect" else rows[5]
    if source == "local":
        caller.body = caller.body.replace(
            "{ ", "{ AuditSink " + receiver + " = new AuditSink(); ", 1
        )
    elif source == "assignment":
        caller.body = caller.body.replace("{ ", "{ " + receiver + " = auditSink; ", 1)
    else:
        callee = "AuditSink" if source == "static" else "log." + receiver
        caller.body = caller.body.replace(receiver + ".", callee + ".")
    ordered = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in ordered[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")


def test_a_parameter_can_hide_the_field_that_dispatches_a_rule() -> None:
    rows, st = _indirect()
    rows[11].body = rows[11].body.replace("handle(", "handle(AuditSink field, ")
    place_java_context(st, rows, _QUERY, [])
    assert st.body_group == ("6", "7")


@pytest.mark.parametrize("route", ["direct", "through_base", "indirect"])
@pytest.mark.parametrize("initializer", ["new TextField()", "defaults.text()", "other"])
async def test_an_initialized_receiver_cannot_stand_in_for_the_configured_field(
    route: str, initializer: str
) -> None:
    rows, st = {"direct": _rows, "through_base": _forwarder, "indirect": _indirect}[route]()
    receiver = "field" if route == "indirect" else "stage"
    rows[2].body = (
        "public class FrameReader { private final Field<String> "
        f"{receiver} /* input */ = {initializer}; }}\n"
    )
    rows.append(
        _function(
            13,
            "consume",
            "@Override protected void consume(FrameReader reader, String token, Frame frame) { "
            "frame.put(token); }",
            "TextField",
        )
    )
    ordered = await _order(st, rows, _QUERY)
    assert st.body_group == ("6", "7")
    await _serve(st, ordered, _QUERY, 1200)
    assert "throw new EmptyFrame" in st.result.units[2].body
    assert not any("BadNumber" in u.body for u in st.result.units)


def test_assignments_in_a_different_class_or_comment_do_not_bind_the_receiver() -> None:
    rows, st = _rows()
    rows[2].body += "/* stage = new TextField(); */\n"
    rows[3].body = "class Field { private final Field stage = new TextField(); }\n"
    place_java_context(st, rows, _QUERY, [])
    assert st.body_group == ("6", "7", "9", "10")


@pytest.mark.parametrize(
    "parameter", ["@Nonnull String", "java.io.Serializable", "String", "String..."]
)
def test_a_second_setup_overload_cannot_disappear_during_type_filtering(parameter: str) -> None:
    rows, st = _rows()
    rows[7].body = rows[7].body.replace("String name", "Object name")
    st.java_methods["field"] = None
    duplicate = _function(
        11, "field", f"public TextBuilder field({parameter} name) {{ return text; }}", "FrameReader"
    )
    place_java_context(st, rows, _QUERY, [duplicate])
    assert st.body_group == ("6", "7")


def test_a_setup_overload_requiring_two_values_cannot_take_a_single_string() -> None:
    rows, st = _rows()
    st.java_methods["field"] = None
    duplicate = _function(
        11,
        "field",
        "public TextBuilder field(String name, String help) { return text; }",
        "FrameReader",
    )
    place_java_context(st, rows, _QUERY, [duplicate])
    assert st.body_group == ("6", "7", "9", "10")


@pytest.mark.parametrize("indirect", [False, True])
def test_the_base_can_forward_arguments_to_the_selected_rule(indirect: bool) -> None:
    rows, st = _indirect() if indirect else _forwarder()
    ordered = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in ordered[:5]] == ["1", "6", "7", "9", "10"]


@pytest.mark.parametrize("case", ["type", "literal", "overload", "number", "missing", "unknown"])
def test_extra_dispatcher_arguments_must_match_the_unique_signature(case: str) -> None:
    rows, st = _indirect()
    if case == "type":
        rows[10].body = rows[10].body.replace("boolean valid", "int format")
    elif case == "literal":
        rows[11].body = rows[11].body.replace("true", "null")
    elif case == "number":
        rows[11].body = rows[11].body.replace("true", "5")
    elif case == "missing":
        rows[11].body = rows[11].body.replace(", true", "")
    elif case == "unknown":
        rows[11].body = rows[11].body.replace("true", "check()")
    else:
        rows.append(
            _function(
                13,
                "process",
                "void process(FrameReader reader, String token, Frame frame, Boolean valid) { log(frame); }",
                "Field",
            )
        )
    ordered = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in ordered[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")


@pytest.mark.parametrize(
    ("i", "old", "new"),
    [
        (10, "reader, token, frame", "reader, token, backup"),
        (10, "reader, token, frame", "reader, other, frame"),
        (10, "consume(", "other.consume("),
        (10, "if (active)", "frame = other; if (active)"),
        (10, "if (active)", "token = fallback; if (active)"),
        (10, "final void", "void"),
        (10, "FrameReader", "OtherReader"),
        (10, "Frame frame)", "Frame frame, boolean valid)"),
        (5, "stage.process", "stage.store"),
        (5, "stage.process", "stage.consumeSilently"),
        (5, "stage.process", "register(token); for (Integer token : indexes) stage.process"),
        (5, "stage.process", "register(token); stage.process"),
        (9, "token.isBlank()", "other.isBlank()"),
        (9, "token.isBlank()", "token() == null"),
        (9, "if (token", "token = other; if (token"),
    ],
)
def test_an_unrelated_dispatcher_does_not_show_the_override(i: int, old: str, new: str) -> None:
    rows, st = _forwarder()
    assert old in rows[i].body
    rows[i].body = rows[i].body.replace(old, new)
    ordered = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in ordered[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")


@pytest.mark.parametrize("forwarded", [False, True])
def test_an_override_for_another_token_type_keeps_only_the_result_check(forwarded: bool) -> None:
    rows, st = _forwarder() if forwarded else _rows()
    for u in rows[9:]:
        u.body = u.body.replace("String token", "Integer token").replace(
            "token.isBlank()", "token == null"
        )
    rows.append(
        _function(
            12,
            "consume",
            "protected void consume(FrameReader reader, String token, Frame frame) { log(token); }",
            "Field",
        )
    )
    order = place_java_context(st, rows, _QUERY, [])
    assert [u.unit_id for u in order[:3]] == ["1", "6", "7"]
    assert st.body_group == ("6", "7")


def test_a_duplicate_guard_outside_the_page_is_still_ambiguous() -> None:
    rows, st = _rows()
    dupe = rows[6].model_copy(update={"unit_id": "split", "elided": True})
    assert place_java_context(st, rows, _QUERY, [dupe]) is rows
