"""Connect literal Rust iterator examples to the values the question asks for."""

from __future__ import annotations

import re
from typing import NamedTuple

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search.result_windows import FieldWindow, ResultWindow
from server.code.app.search.rust_iterator import iterator_evidence
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import unnumbered
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_EXAMPLE = re.compile(r'([a-z_]\w*)\(\s*"(?:\\.|[^"\\])*"\s*(?:,\s*([a-z_]\w*)\s*)?\)\.unwrap\(\)')
_SETUP = re.compile(
    r"let\s+([a-z_]\w*)\s*=\s*([A-Z]\w*)\s*\{\s*"
    r"((?:[a-z_]\w*\s*:\s*(?:true|false)\s*,\s*){1,8})"
    r"\.\.\s*\2::(new|default)\(\)\s*\}\s*;?"
)
_ITERATING = re.compile(r"\b(?:yield|(?:by|from|when) iterating (?:over|through))\b", re.I)
_ITERATED_PATHS = re.compile(
    r"\b(?:what|which) (?:(?:relative|absolute) )?paths?(?= "
    r"(?:(?:does|do|will|would) \w+\(\) yield\b|"
    r"(?:do|will|would) (?:I|we) get (?:from|by) iterating (?:over|through) \w+\(\)))",
    re.I,
)
_COORDINATE = (
    r"(?:(?:a|an|the|its|their|source|code|file|relative|absolute|full|exact) ){0,4}"
    r"(?:paths?|files?|links?|lines?(?: numbers?)?|(?:file|path) ?names?|"
    r"locations?|citations?|references?)\b"
)
# A request can override an existing source page. Require an imperative
# or explicit coordinates. A path after "with" can be the input and
# "no source files exist" can describe the contents of a directory.
_COORDINATE_CLAUSE = re.compile(
    r"(?:^|[.?!;,] *)(?:please )?(?:"
    rf"(?:(?:include|provide|show|list) {_COORDINATE}|"
    rf"(?:I|we) (?:would )?(?:also )?(?:need|want|like) {_COORDINATE})"
    rf"(?=$|[.,;?!]| (?:and|or) {_COORDINATE}| please\b|"
    r" (?:to|for|of) (?:the )?(?:source|code|implementation|definition|function|method)\b)|"
    rf"{_COORDINATE} (?:only|please)\b|"
    r"(?:with |including )?(?:file *: *line\b|"
    r"(?:(?:file )?(?:paths?|names?|files?) and )?line numbers?(?=$|[.,;?!]))|"
    r"(?:no|without|omit|skip|exclude|avoid|do not|don't) "
    r"(?:(?:include|including|show|showing|provide|providing|give|giving|paste|pasting) )?"
    r"(?:(?:any|the|actual|full|example|source|implementation) ){0,3}"
    r"(?:code|snippets?|sources?|implementation)(?=$|[.,;?!]| please\b))",
    re.I,
)
_OUTPUT = (
    r"(?:what|which)(?: (?:relative |absolute )?(?:results?|paths?|values?|items?|entries))? "
    r"(?:(?:does|do|will|would) \w+\(\) yield|"
    r"(?:do|will|would) (?:I|we) get (?:from|by) iterating (?:over|through) \w+\(\))"
)
_OUTPUT_ONLY = re.compile(rf"{_OUTPUT}(?:,? and {_OUTPUT})?\?", re.I)
_CONTEXT = re.compile(
    r"(?:(?:I|we) (?:am|are|call|have|use|run|pass|set|create|build)|"
    r"(?:when|if) (?:I|we|a|the|it)|(?:my|our|the|this) "
    r"(?:(?:working|current|test|sample) )?(?:directory|folder|input|file|tree|path|project)|"
    r"it (?:has|contains|holds|is)|there (?:is|are)|after|before|"
    r"assuming|given|using|for (?:a|the|my|our|input)|"
    r"with (?:\w+ )?(?:containing|matching|named))\b",
    re.I,
)
_RESULTS_ONLY = re.compile(
    r"(?:(?:I|we) (?:only )?(?:want|need) )?(?:only |just )?(?:the )?"
    r"(?:two |both )?(?:sets|results|values|answers|output)(?: only)?[.!]?",
    re.I,
)


def _input_context(text: str) -> bool:
    # A language, platform or directory can introduce a setup clause.
    # It cannot turn a request about the answer into a description of input.
    if re.search(
        r"\b(?:your|you|please|answers?|responses?|reply|respond|citations?|"
        r"line numbers?|code|sources?|snippets?|file *: *line|locations?|references?|"
        r"output|format|examples?|should|must|would|can|could|only show)\b",
        re.sub(r"\b(?:source|code) files?\b", "files", text, flags=re.I),
        re.I,
    ):
        return False
    text = re.sub(r"^(?:in|on|inside) [\w+-]+(?:[.,:] *| +|$)", "", text, count=1, flags=re.I)
    if not text:
        return True
    if not _CONTEXT.match(text):
        return False
    # A leading language or environment can precede a separate request
    # for source coordinates. Leave that decision to the ordinary classifier.
    if re.search(
        rf"\b(?:with|including|alongside|plus) {_COORDINATE}"
        rf"(?=\s*(?:$|[,;.!?])| (?:and|or) {_COORDINATE})",
        text,
        re.I,
    ):
        return False
    # An instruction can follow an introductory phrase without punctuation.
    # Leave those sentences to the ordinary classifier.
    return not re.search(
        r"\b(?:cite|show|give|locate|provide|include|(?<!to )list|return|name|explain|write|"
        r"omit|skip|find|link|identify|tell|point|report|do not|don['’]t)\b|"
        r"\b(?:want|need|like|prefer|request|expect|require|avoid|exclude)\b",
        text,
        re.I,
    )


class _Request(NamedTuple):
    subject: str
    factory: str
    options: frozenset[str]
    option_type: str
    constructor: str


def asks_for_iterator_locations(query: str) -> bool:
    """A prefix or a separate statement can ask for locations without a question mark."""
    from server.code.app.search.function_question import _QUOTED_INPUT

    if not _ITERATING.search(query) or not any(
        _EXAMPLE.fullmatch(part.strip()) for part in query.split("`")[1::2]
    ):
        return False
    # A quoted coordinate is a format request, while a literal argument is input.
    text = _QUOTED_INPUT.sub(
        lambda m: m[0][1:-1] if re.fullmatch(r"file *: *line", m[0][1:-1], re.I) else "input()",
        query,
    )
    return bool(_COORDINATE_CLAUSE.search(text.replace("’", "'")))


def iterator_request(query: str) -> _Request | None:
    from server.code.app.search.function_question import (
        _EXTRA_REQUEST,
        _REQUEST,
        asks_for_behavior_source,
    )

    if (
        not 0 < len(query) <= 2048
        or ".unwrap()" not in query
        or query.count("\x60") % 2
        or "\x60\x60" in query
        or not _ITERATING.search(query)
    ):
        return None
    parts = query.split("\x60")
    if any(re.search(r"\w+\s*\(", text) for text in parts[::2]):
        return None
    calls = []
    inputs = list(parts[::2])
    setup = None
    for i in range(1, len(parts), 2):
        code = parts[i].strip()
        if m := _EXAMPLE.fullmatch(code):
            calls.append(m.groups())
            parts[i] = m[1] + "()"
        elif m := _SETUP.fullmatch(code):
            if setup or calls:
                return None
            setup = m
            parts[i] = "options"
        elif re.search(r"[(){};=?]", code):
            return None
        else:
            inputs.append(code)
            parts[i] = "input"
    if not calls or len(set(calls)) != 1:
        return None
    factory, arg = calls[0]
    fields: list[str] = []
    if setup:
        fields = re.findall(r"([a-z_]\w*)\s*:", setup[3])
        if arg != setup[1] or len(set(fields)) != len(fields):
            return None
    elif arg:
        return None
    if arg and re.search(rf"\b{arg}\b", " ".join(inputs)):
        return None
    if asks_for_iterator_locations(query):
        return None
    text = _ITERATED_PATHS.sub("which results", "".join(parts))
    questions: list[str] = []
    for sentence in re.split(r"(?<=[.?!;])\s+", text):
        if _EXTRA_REQUEST.search(
            re.sub(r"^((?:I|we)(?: would)? )also ", r"\1", sentence, flags=re.I)
        ):
            return None
        ask = _REQUEST.search(sentence)
        if not ask and "?" not in sentence:
            # After an output question, leave extra instructions to the
            # ordinary classifier unless they only restate the desired result.
            if not (_RESULTS_ONLY.fullmatch(sentence) if questions else _input_context(sentence)):
                return None
            continue
        if (
            not ask
            or (ask.start() and not _input_context(sentence[: ask.start()]))
            or not _OUTPUT_ONLY.fullmatch(sentence[ask.start() :])
        ):
            return None
        questions.append(sentence[ask.start() :])
    subject = " ".join(questions)
    if (
        subject.count(factory + "()") != len(calls)
        or not asks_for_behavior_source(subject)
        or not asks_for_behavior_source(text)
    ):
        return None
    return _Request(
        subject, factory, frozenset(fields), setup[2] if setup else "", setup[4] if setup else ""
    )


def _fields(unit: CodeUnit, names: frozenset[str], reader: str) -> FieldWindow | None:
    lines = retained_source_lines(
        dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    if not lines or len(lines) > 512:
        return None
    found = [
        i
        for i, line in enumerate(lines)
        if (m := re.match(r"\s*pub\s+(\w+)\s*:", line)) and m[1] in names
    ]
    if not found or len(found) != len(names):
        return None
    first = found[0]
    while first and lines[first - 1].lstrip().startswith("///"):
        first -= 1
    return FieldWindow(unit.start_line + first, unit.start_line + found[-1], reader)


def place_iterator(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> list[CodeUnit]:
    from server.code.app.search.function_question import group_subject
    from server.code.app.search.related_methods import _place

    if (
        st.result.path_prefix
        or st.supporting_ids
        or st.imported_id
        or (st.result.budget is not None and not st.result.budget.allows(1))
        or not (request := iterator_request(query))
        or not (
            evidence := iterator_evidence(
                ranked, hidden, request.factory, request.options, option_type=request.option_type
            )
        )
    ):
        return ranked
    selected = evidence.selected
    ids = tuple(ranked[i].unit_id for i in selected)
    if not group_subject(request.subject, ranked[:_FIRST_PAGE], ids):
        return ranked

    direct = {0}
    windows: dict[str, ResultWindow] = {}
    if request.option_type:
        for i, u in enumerate(ranked[:SEARCH_MAX_RESULTS]):
            name = unnumbered(u.symbol)
            if name.endswith("::" + request.option_type):
                direct.add(i)
                if (
                    i < _FIRST_PAGE
                    and u.kind == "class_skeleton"
                    and u.path == ranked[0].path
                    and name.rpartition("::")[0] == ranked[0].symbol.rpartition("::")[0]
                    and (span := _fields(u, request.options, ids[1]))
                ):
                    windows[u.unit_id] = span
            if name.endswith(f"::{request.option_type}::{request.constructor}"):
                direct.add(i)
    if not {str(row["chunk_id"]) for row in st.definition_rows} <= {
        ranked[i].unit_id for i in direct
    }:
        return ranked
    if st.result.budget is not None and not st.result.budget.left_ms():
        return ranked
    # The option reader must not replace an iterator that already fits
    # on the first page, even when the caller asks for fewer results.
    if request.option_type:
        direct.update(i for i in selected if i < _FIRST_PAGE)
    placed = _place(st, ranked, request.subject, hidden, selected, reserved=tuple(sorted(direct)))
    if placed is not ranked:
        st.group_question = request.subject
        # Keep the option reader whole if a narrower field declaration makes room.
        st.result_windows = windows | evidence.windows
        st.direct_sources = ranked, frozenset(ranked[i].unit_id for i in direct)
    return placed
