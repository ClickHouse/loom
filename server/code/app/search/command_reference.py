"""Keep a command's documented output beside the leading implementation."""

from __future__ import annotations

import re
from typing import NamedTuple

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import (
    _PROSE_NAME_RE,
    _noise_path,
    asks_for_tests,
    is_generated_file,
    is_prose_path,
)
from server.code.app.search.related_methods import _eligible
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.idents import spelled_names
from server.code.domain.units import CodeUnit

_ARGUMENT = r"(?P<input>--[a-zA-Z][\w-]*|[\w./-]+?(?P<suffix>\.[a-zA-Z]\w*(?:\.[a-zA-Z]\w*)?))"
_INVOCATION = re.compile(
    r"\b(?i:run|running|invoke|execute) (?P<tick>`)?"
    r"(?P<command>[a-zA-Z][\w-]*(?: (?:-\w|[a-zA-Z][\w-]*)){0,2}) "
    rf"{_ARGUMENT}(?(tick)`|(?=[,?!]|\.(?: |$)|$| on (?:a|an|the|this|my) \w))"
)
# Require a question about the result. In "which script writes stdout?"
# the requested subject is the writer, even though it names the output.
_OUTPUT_QUESTION = re.compile(
    r"\b(?:(?:what|which) (?:[\w-]+ ){0,4}(?:do|does|will|would) (?:it|the command) "
    r"(?:print|output|write|create|save|produce|return|build)\b|"
    r"(?:what|which|how) (?:[\w-]+ ){0,4}(?:is|are|will be|would be) "
    r"(?:[\w-]+ ){0,3}(?:printed|written|created|saved|produced|returned|built)\b)",
    re.I,
)
_PREDICATE = re.compile(
    r"\b(?:prints|outputs|writes|saves|creates|produces|returns|exits|"
    r"(?:is|are|will be) (?:written|saved|created|printed|returned|produced))\b",
    re.I,
)
_OPTION = re.compile(r"(?<![\w-])--?\w")
_DEFAULT = re.compile(
    r"the default `{0,2}--(?:out(?:put)?(?:-?(?:dir(?:ectory)?|file|path))?|"
    r"dest(?:ination)?)`{0,2} is\b",
    re.I,
)
_USAGE = re.compile(r"^[ \t]*(?:usage|:prog|:title):[ \t]+(.+)$", re.I | re.M)
_DESTINATION = re.compile(
    r"\bwhere(?= (?:is|are|will) (?:\w+ ){1,4}(?:written|saved|created)\b)", re.I
)
_CONDITION = re.compile(
    r"\b(?:with|after|before) (?:an?|the) (?:\w+ )?\w+, (?=(?:what|which|where|how)\b)", re.I
)
_CODE_REQUEST = re.compile(
    r"\b(?:calls?|called|calling|invok(?:es?|ed|ing)|methods?|functions?|implementations?|"
    r"code(?:base)?|in (?:the )?sources?)\b",
    re.I,
)
_PRODUCER = re.compile(
    r"\b(?:which|what) (?:packages?|scripts?|lines?) (?:prints?|writes?|outputs?|produces?) "
    r"(?:(?:the|this|that) )?(?:outputs?|stdout|stderr)\b",
    re.I,
)


class CommandRequest(NamedTuple):
    prose: str
    command: str
    argument: str


def asks_for_command_producer(query: str) -> bool:
    """A script that writes stdout is a location. Queued lines that print are output."""
    return bool(_PRODUCER.search(query) and _INVOCATION.search(query))


def command_request(query: str) -> CommandRequest | None:
    """One invocation with a long option or a data filename and a question about output."""
    query = " ".join(query.split())
    if len(query) > MAX_BODY_CHARS:
        return None
    if not query.endswith("?") or not (call := _INVOCATION.search(query)):
        return None
    from server.code.app.search.function_question import (
        _REQUEST,
        _implementation_request,
        _source_lookup,
        group_subject,
    )

    # An input archive names data, while a source path can be a request for that file.
    prose = query[: call.start()] + " " + query[call.end() :]
    # A condition can name a result such as an export. Check the actual
    # question for a lookup, leaving any other request in place.
    subject = _DESTINATION.sub("how", _CONDITION.sub("", prose))
    for part in re.split(r"(?<=[.?!;])\s+", subject):
        if match := _REQUEST.search(part):
            if _source_lookup(part[match.start() :].lstrip(", ")):
                return None
        elif part.endswith("?") and _source_lookup(part):
            return None
    if (
        _INVOCATION.search(prose)
        or re.search(r"(?:^| )-[-a-zA-Z]|[<>|;&()]|```|~~~", prose)
        or (call["suffix"] and (lang_for_path(call["input"]) or detect_by_extension(call["input"])))
        or not _implementation_request(prose)
        or asks_for_tests(query)
        or _CODE_REQUEST.search(prose)
        or _PRODUCER.search(prose)
        or not _OUTPUT_QUESTION.search(subject)
        or spelled_names(prose, 1)[0]
        or not group_subject(subject, [], ())
    ):
        return None
    return CommandRequest(prose, call["command"], call["suffix"] or call["input"])


def _example(body: str, request: CommandRequest, other: re.Pattern[str]) -> bool:
    # Parse the same suffix in both places. A .tar.gz example can describe
    # different output from a .gz example.
    pattern = re.compile(rf"(?<![\w./-]){re.escape(request.command)} {_ARGUMENT}(?=[\s`:*]|$)")
    # The complete invocation must be followed by its output rule on the
    # same line. A modifier elsewhere on that line can change its meaning.
    for line in body.splitlines():
        if not (match := pattern.search(line)):
            continue
        if (match["suffix"] or match["input"]) != request.argument:
            continue
        rest = line[: match.start()] + " " + line[match.end() :]
        if _OPTION.search(rest) or re.search(r"[<>;&|]", rest) or other.search(rest):
            continue
        if _PREDICATE.match(line[match.end() :].lstrip(" `:*-")):
            return True
    return False


def _input_rule(paragraph: str, argument: re.Pattern[str]) -> bool:
    # A general rule must describe a single input type. A distinct
    # sentence can name its default setting before any mode overrides.
    if re.search(r"\.[a-zA-Z]\w*", argument.sub(" ", paragraph)):
        return False
    seen = False
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(paragraph.split())):
        if seen and (setting := _DEFAULT.match(sentence)):
            return not _OPTION.search(sentence[setting.end() :])
        if _OPTION.search(sentence):
            return False
        if argument.search(sentence):
            if _PREDICATE.search(argument.sub(" ", sentence)):
                return True
            seen = True
    return False


def _matches(unit: CodeUnit, request: CommandRequest) -> bool:
    if (
        unit.via != "both"
        or not 0 < unit.lexical_rank <= _FIRST_PAGE
        or not 0 < unit.vector_rank <= _FIRST_PAGE
        or not is_prose_path(unit.path)
        or _PROSE_NAME_RE.search(unit.path)
        or _noise_path(unit.path, prose=True)
        or is_generated_file(unit.path)
        or not unit.unit_id
        or unit.elided
        or len(unit.body) > MAX_BODY_CHARS
    ):
        return False
    executable = request.command.partition(" ")[0]
    other = re.compile(rf"(?<![\w./-]){re.escape(executable)}(?![\w./-])")
    # Without a subcommand the executable alone cannot distinguish the
    # requested usage from another one. Require a literal input example.
    if request.argument.startswith("--") or request.command == executable:
        return _example(unit.body, request, other)
    # A paragraph between different usage headings has no clear owner.
    heading = re.compile(rf"{re.escape(request.command)}(?:[ \t]+(?:INPUT|FILE|ARCHIVE))?")
    argument = re.compile(rf"(?<![\w./-]){re.escape(request.argument)}(?![\w=-]|\.\w)")
    paragraphs = re.split(r"\n\s*\n", unit.body)
    for i, p in enumerate(paragraphs):
        if other.search(p) or not argument.search(p):
            continue
        commands = _USAGE.findall("\n".join(paragraphs[max(0, i - 1) : i + 2]))
        if (
            commands
            and all(heading.fullmatch(c.strip()) for c in commands)
            and _input_rule(p, argument)
        ):
            return True
    return False


def place_command_reference(st: _SearchState, ranked: list[CodeUnit], query: str) -> list[CodeUnit]:
    """Prefer one reference that both legs ranked on the first page before prose decay."""
    if (
        st.definition_rows
        or not (request := command_request(query))
        or not _eligible(st, ranked, request.prose)
    ):
        return ranked
    matches = [i for i, u in enumerate(ranked[:_POOL_KEEP]) if _matches(u, request)]
    if len(matches) != 1 or (index := matches[0]) < 2:
        return ranked
    # The first two bodies get the first claim on the budget. Scores stay in
    # order and the hit keeps its original leg ranks for the next page.
    st.result.score_explanation_extra = "command_reference=1"
    order = [ranked[0], ranked[index], *ranked[1:index], *ranked[index + 1 :]]
    for i in range(1, index + 1):
        order[i] = order[i].model_copy(update={"score": ranked[i].score})
    return order
