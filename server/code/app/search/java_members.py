"""Select the implementations of calls on named Java types from the existing pool."""

from __future__ import annotations

import re
from collections import Counter
from itertools import chain

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.priors import _noise_path, asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"' + "|" + r"'(?:\\.|[^'\\])*'")
_INERT = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|" + _LITERAL.pattern)
_POLAR = re.compile(r"(?:^|[.?!,]\s+)(?:is|are|will|does|do|can|would)\s+[^?]+\?", re.I)
_CALLER = re.compile(
    r"\b(?:call(?:s|ed|ing)?|(?:us|invok|referenc|delegat)(?:e[ds]?|ing)|"
    r"construct(?:s|ed|ing|ion|ors?)?)\b",
    re.I,
)


def _body(unit: CodeUnit, name: str) -> bool:
    if (
        unit.kind != "function"
        or unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or not 0 < len(unit.body) <= 4096
        or unit.body.startswith(continuation_prefixes())
        or not unit.body.rstrip().endswith("}")
    ):
        return False
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines:
        return False
    # A split can fall just after a nested block. The continuation may
    # never have entered the pool. Check where the outer block closes.
    source = "".join(lines)
    if '"""' in source or r"\u" in source:
        return False
    code = _INERT.sub(" ", source).rstrip()
    if not code.endswith("}") or re.search(r"""["']|/\*|\*/""", code):
        return False
    declaration, opening, body = code.partition("{")
    if not opening or not re.search(rf"\b{re.escape(name)}\s*\(", declaration):
        return False
    return _closes_block(body)


def _closes_block(body: str) -> bool:
    """The last brace must close the opening brace just before this text."""
    if not body.endswith("}"):
        return False
    depth = 1
    for char in body[:-1]:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if not depth:
                return False
    return depth == 1


def _owners(ranked: list[CodeUnit], query: str) -> dict[str, CodeUnit]:
    names = set(re.findall(r"\b[A-Z]\w*\b", query))
    return {
        owner: u
        for u in ranked[:_FIRST_PAGE]
        if u.kind == "class_skeleton"
        and (owner := u.symbol.rpartition("::")[2]) in names
        and u.path.rsplit("/", 1)[-1] == f"{owner}.java"
        and not _noise_path(u.path, prose=True)
    }


def _request(text: str) -> str:
    # Separate the question from examples that introduce the calls.
    questions = [s for s in re.split(r"(?<=[.?!])\s+", text) if s.endswith("?")]
    request = " ".join(questions) if questions else text
    # A caller can be the subject even if its object is only a pronoun.
    verbs = re.sub(
        r"\b(?:(?:I|we) (?:call|use|invoke)|(?:first|second|last|next|the|this|that) call)\b",
        " ",
        request,
        flags=re.I,
    )
    if _CALLER.search(verbs):
        return ""
    return request


def _unresolved_type(text: str, owners: dict[str, CodeUnit]) -> bool:
    # A missing receiver won't have a row to check. Treat capitalized
    # names as possible types, including the first word in a question.
    for sentence in re.split(r"(?<=[.?!])\s+", text):
        rest = re.sub(
            r"^(?:What|How|Is|Are|Will|Does|Do|Can|Would|Which|If|When|On|In|Using|"
            r"With|For|After|Before|Comparing|The|My|We)\s+",
            "",
            sentence,
        )
        words = set(re.findall(r"\b[A-Z]\w*\b", rest))
        if words.difference(owners, ("I", "Java")):
            return True
    return False


def _example(ranked: list[CodeUnit], text: str, duplicates: list[CodeUnit]) -> str:
    # "In X, I..." can name either a library or a receiver. Omit X
    # only for one shared call on two other types with no such hit on X.
    from server.code.app.answer_excerpts import called_names

    prefix = re.match(r"^(?:In|Using) (\w+),? (?=I |we )", text)
    if not prefix:
        return text
    rest = text[prefix.end() :]
    calls = called_names(rest)
    if len(calls) != 1 or len(_owners(ranked, rest)) != 2:
        return text
    name = f"{prefix[1]}.{next(iter(calls))}"
    if any(unnumbered(u.symbol).rpartition("::")[2] == name for u in chain(ranked, duplicates)):
        return text
    return rest


def select_java_members(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[int, ...]:
    """Group a method on two types, or two calls on one type, ahead of class outlines."""
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import group_subject

    text = _LITERAL.sub(" ", query)
    # Only the outer type receives the call. Strip type parameters from
    # the inside out, without touching a second mention of the same name.
    for _ in range(3):
        text, removed = re.subn(r"\b([A-Z]\w*)<[\w.,?\[\] ]*>", r"\1", text)
        if not removed:
            break
    if (
        ranked[0].kind != "class_skeleton"
        or "(" not in text
        or not (asks_about_behavior(text) or _POLAR.search(text))
        or not asks_for_implementation(text)
    ):
        return ()
    text = _example(ranked, text, duplicates)
    owners = _owners(ranked, text)
    calls = called_names(text)
    request = _request(text)
    if not calls or not request or not any(u is ranked[0] for u in owners.values()):
        return ()

    hits: dict[tuple[str, str], int] = {}
    seen: Counter[tuple[str, str]] = Counter()
    other_types = set(re.findall(r"\b[A-Z]\w*\b", text)).difference(owners)
    subjects = set(re.findall(r"\b\w+\b", request))
    competing = False
    for i, u in enumerate(chain(ranked, duplicates)):
        if not u.path.endswith(".java"):
            continue
        scope = unnumbered(u.symbol).rpartition("::")[2]
        if scope in owners and owners[scope].path != u.path:
            return ()
        owner, _, name = scope.partition(".")
        if owner in other_types:
            # A third receiver can be named in the question even when
            # both calls in the setup were fully qualified.
            if owner in subjects or name in calls:
                return ()
            if not name:
                competing = True
        if owner not in owners or name not in calls or name == owner:
            continue
        key = (owner, name)
        seen[key] += 1
        if (
            i < min(len(ranked), _POOL_KEEP)
            and u.path == owners[owner].path
            and u.symbol == f"{owners[owner].symbol}.{name}"
            and u.via == "both"
            and _body(u, name)
        ):
            hits[key] = i
    if len(hits) != 2 or any(seen[key] != 1 for key in hits):
        return ()
    (left, a), (right, b) = hits
    if (left != right and a != b) or ranked[0].symbol.rpartition("::")[2] not in (left, right):
        return ()
    # A setup can mention both methods and ask about a third, even when
    # the third method did not enter the pool.
    actual = called_names(request)
    # A weaker result for a different setup call cannot be replaced by
    # another implementation of the first call. Constructors can supply inputs.
    if actual - {a, b} or calls.difference((a, b), owners):
        return ()
    # A question about a wrapper can name both callees and ask about
    # neither. Require a comparison or result for every part of the request.
    if not _outcome(request):
        return ()
    # Keep the full qualifier. A package can contain another type with the
    # same simple name. A different member can be named without parentheses.
    names, _ = spelled_names(text, _MAX_NAMES + 1)
    if len(names) > _MAX_NAMES or any(len(path) > 1 and path not in hits for path in names):
        return ()
    qualified = {
        (receiver, method)
        for receiver, method in re.findall(r"\b(\w+)\s*\.\s*(\w+)\s*\(", text)
        if method in (a, b)
    }
    if qualified and qualified != hits.keys():
        return ()
    # A weaker hit on the second receiver can leave just two strong hits
    # on the first. Unqualified calls do not settle that comparison.
    extra = set(owners).difference((left, right))
    if extra or competing or _unresolved_type(text, owners):
        return ()
    selected = tuple(hits.values())
    ids = tuple(ranked[i].unit_id for i in selected)
    return selected if group_subject(query, ranked[:_FIRST_PAGE], ids) else ()


def _outcome(request: str) -> bool:
    if re.search(
        r"\b(?:wrappers?|callers?|helpers?|adapters?|handlers?|clients?|delegates?|"
        r"routines?|functions?|services?)\b",
        request,
        re.I,
    ):
        return False
    return all(
        re.search(
            r"\b(?:results?|returns?|same|different|shared|copied|equal|changes?|happens?)\b",
            part,
            re.I,
        )
        for part in request.split("?")
        if part.strip()
    )
