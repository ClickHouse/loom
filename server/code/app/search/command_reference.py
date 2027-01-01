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

_INVOCATION = re.compile(
    r"\b(?i:run|running|invoke|execute) `?"
    r"([a-zA-Z][\w-]*(?: (?:-\w|[a-zA-Z][\w-]*)){0,2}) "
    r"(--[a-zA-Z][\w-]*|[\w./-]+?(\.[a-zA-Z]\w*(?:\.[a-zA-Z]\w*)?))"
    r"`?(?=[ ,?!]|\. |$)"
)
_OUTPUT = re.compile(
    r"\b(?:defaults?|outputs?|prints?|writes?|written|creates?|created|saves?|saved|"
    r"produces?|produced|returns?|exits?)\b",
    re.I,
)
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


class CommandRequest(NamedTuple):
    prose: str
    command: str
    argument: str


def command_request(query: str) -> CommandRequest | None:
    """One invocation with a long option or a data filename and a question about output."""
    if len(query) > MAX_BODY_CHARS:
        return None
    query = " ".join(query.split())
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
        or re.search(r"(?:^| )-[-a-zA-Z]|[|;&()]|```|~~~", prose)
        or (call[3] and (lang_for_path(call[2]) or detect_by_extension(call[2])))
        or not _implementation_request(prose)
        or asks_for_tests(query)
        or _CODE_REQUEST.search(prose)
        or not _OUTPUT.search(subject)
        or spelled_names(prose, 1)[0]
        or not group_subject(subject, [], ())
    ):
        return None
    return CommandRequest(prose, call[1], call[3] or call[2])


def _matches(
    unit: CodeUnit, command: re.Pattern[str], argument: re.Pattern[str], request: CommandRequest
) -> bool:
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
    # Adjacent list entries or table rows can use the same switch for
    # different commands. Require the output rule on the invocation's line.
    executable = request.command.partition(" ")[0]
    other = re.compile(rf"(?<![\w./-]){re.escape(executable)}(?![\w./-])")
    if request.argument.startswith("--"):
        for line in unit.body.splitlines():
            rest, count = argument.subn(" ", line)
            if (
                count == 1
                and not re.search(r"--|[<>;&]", rest)
                and not other.search(rest)
                and _OUTPUT.search(rest)
            ):
                return True
        return False
    # A filename suffix can be explained beside the usage example. The
    # example alone says nothing about the result of an invocation.
    paragraphs = re.split(r"\n\s*\n", unit.body)
    for i, p in enumerate(paragraphs):
        # A neighboring usage example cannot establish a rule about a
        # different subcommand of the same executable.
        if other.search(command.sub(" ", p)):
            continue
        if argument.search(p) and _OUTPUT.search(argument.sub(" ", p)):
            if any(command.search(text) for text in paragraphs[max(0, i - 1) : i + 2]):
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
    command = re.compile(rf"(?<![\w./-]){re.escape(request.command)}(?![\w./-])")
    # Other commands in the same guide can use the same switch.
    evidence = request.argument
    if evidence.startswith("--"):
        evidence = f"{request.command} {evidence}"
    argument = re.compile(rf"(?<![\w./-]){re.escape(evidence)}(?![\w=-]|\.\w)")
    matches = [
        i for i, u in enumerate(ranked[:_POOL_KEEP]) if _matches(u, command, argument, request)
    ]
    if len(matches) != 1 or (index := matches[0]) < 2:
        return ranked
    # The first two bodies get the first claim on the budget. Scores stay in
    # order and the hit keeps its original leg ranks for the next page.
    st.result.score_explanation_extra = "command_reference=1"
    order = [ranked[0], ranked[index], *ranked[1:index], *ranked[index + 1 :]]
    for i in range(1, index + 1):
        order[i] = order[i].model_copy(update={"score": ranked[i].score})
    return order
