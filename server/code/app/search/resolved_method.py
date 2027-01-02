"""Fit requested methods before spending the page on their own type outline."""

from __future__ import annotations

import re
from itertools import chain

from server.code.app.search import connectivity as graph
from server.code.app.search.called_helpers import note_gap
from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.emitted_hook import _without_arguments
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation
from server.code.app.search.python_configuration import _ASSIGNMENT_END
from server.code.app.search.ranked_python import source_lines
from server.code.app.search.related_methods import _eligible
from server.code.app.search.rust_evidence import _function as rust_function
from server.code.app.search.rust_evidence import _scope_matches
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.tokenize import _subtokens
from server.code.domain.idents import spelled_names
from server.code.domain.index.state import IndexState
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.units import CodeUnit, budget_units, whole_for_card
from server.code.store.index import CodeRepo

_TYPE_SUBJECT = re.compile(
    r"\b(?:attributes?|properties|fields?|members?|methods?|functions?|"
    r"constructors?|classes|class|traits?|types?|interfaces?|subclasses)\b",
    re.I,
)
_SETUP_SUBJECT = re.compile(
    r"\b(?:construction|initiali[sz](?:ers?|ation)|instantiat(?:e|es|ed|ing|ion)|"
    r"default (?:arguments?|parameters?))\b",
    re.I,
)


def _qualified(method: CodeUnit, query: str) -> bool:
    """Require an explicit owner, including when the question omits parentheses."""
    parts, _ = spelled_names(query, _MAX_NAMES + 1)
    name = bare_name(method.symbol)
    if len(parts) > _MAX_NAMES or not name.isidentifier():
        return False
    paths = [p for p in parts if len(p) > 1]
    if len(paths) != 1 or paths[0][-1] != name:
        return False
    path = paths[0]
    actual = tuple(re.split(r"\.|::", method.symbol))
    if actual[-len(path) :] == path:
        return True
    # The root crate's external name is not indexed. Accept it only
    # when the remaining path, including any inline modules, matches.
    return (
        method.path.endswith(".rs")
        and actual[0] == "crate"
        and path[1:] == actual[1:]
        and _scope_matches(list(path[:-2]), method)
    )


def _requests(query: str) -> str:
    return " ".join(s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?"))


def _field_lines(body: str) -> str:
    # An elided signature can lose its closing parenthesis. Restrict its
    # effect to that declaration and indented continuations. A parenthesis
    # in a comment or docstring must never mask a subsequent field.
    lines = []
    signature = None
    for line in body.split("\n"):
        indent = len(line) - len(line.lstrip())
        if signature is not None and indent > signature:
            continue
        if re.match(r"\s*(?:pub(?:\([^)]*\))? +)?(?:async +)?(?:def|fn) +\w+", line):
            signature = indent
            continue
        signature = None
        # Parentheses can also group assignment targets in an outline.
        lines.append(
            line if re.match(r"\s*\([^()]*\)\s*=(?!=)", line) else _without_arguments(line)
        )
    return "\n".join(lines)


def _properties(subject: str) -> str:
    # "What value does it yield?" asks for a result, even when there
    # is an unrelated field named _value. Only expand a property request.
    clauses = re.split(r"[?!]|\.\s+|\band\b", subject.casefold())
    return " ".join(
        part
        for part in clauses
        if re.search(r"\b(?:defaults?|initial\w*|start\w*|construct\w*)\b", part)
        or re.match(r"\s*(?:what(?:'s| is| are| about)|is|are|which of)\b", part)
    )


def _other_member(
    subject: str, outline: CodeUnit, targets: set[str], *, followup: bool = False
) -> bool:
    # For a single method, require a second question whose complete
    # subject names a property. A condition on input is still about the call.
    requested = set()
    if followup:
        for question in _requests(subject).casefold().split("?")[1:]:
            match = re.fullmatch(
                r"what is (?:(?:the|its) )?([\w ]+)|is (\w+) an? \w+", question.strip()
            )
            if match:
                requested.add(match[1] or match[2])
        if not requested:
            return False
    # The object of a return question can also be a member's name.
    subject = re.sub(
        r"\bwhat (?:value|result|output)s? (?=(?:do|does|did|will|would) [^?!]*\breturn\b)",
        "what ",
        subject,
        flags=re.I,
    )
    fields = _field_lines(outline.body)
    properties = _properties(subject)
    parameters: set[str] = set()
    members = set(re.findall(r"\b(?:def|fn|const|type|class)\s+(\w+)", outline.body))
    methods = set(re.findall(r"\b(?:def|fn)\s+(\w+)", outline.body))
    if outline.path.endswith(".py"):
        for line in fields.splitlines():
            # An unpacking or chained assignment can define several names.
            for target in re.split(r"(?<![=!<>])=(?!=)", line.partition("#")[0])[:-1]:
                members.update(re.findall(r"\b\w+\b", target.partition(":")[0]))
        members.update(re.findall(r"(?m)^[ \t]*(\w+)[ \t]*:", fields))
        # A constructor parameter is not necessarily a field. It matters
        # for defaults or a separate question about the instance.
        if properties:
            parts = re.split(r"\bdef\s+(\w+)\s*\(", outline.body)
            for method, args in zip(parts[1::2], parts[2::2], strict=True):
                if method in {"__init__", "__new__"} and method not in targets:
                    parameters.update(re.findall(r"(?:^|,)\s*(\w+)\s*(?::|=)", args))
    elif outline.path.endswith(".rs"):
        # The field scan sees both public visibility forms as pub.
        members.update(
            re.findall(r"(?m)(?:^|[{,])[ \t]*(?:pub[ \t]+)?(\w+)[ \t]*(?::(?!:)|=(?!=|>))", fields)
        )
    # Match exact spellings throughout. Only expand private fields and
    # constants in a request for a property or its default. An empty
    # collection can have "no items" without asking for its _items field.
    exact = set(re.findall(r"\w+", subject))
    words = " " + " ".join(re.findall(r"\w+", properties)) + " "
    for name in (members | parameters) - targets - {bare_name(outline.symbol)}:
        if followup:
            spelled = " ".join(part.casefold() for part in _subtokens(name))
            if {name.casefold(), spelled, "default " + spelled} & requested:
                return True
            continue
        if (name in members and name in exact) or f" {name.casefold()} " in words:
            return True
        # Match methods by spelling. Neither "call" nor "is empty"
        # asks for a method named __call__ or is_empty.
        if name in methods or name.strip("_") in targets:
            continue
        parts = [part.casefold() for part in _subtokens(name)]
        if len(parts) > 1 and parts[0] == "default":
            parts = parts[1:]
        if parts and f" {' '.join(parts)} " in words:
            return True
    return False


def _subject(query: str, page: list[CodeUnit]) -> bool:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    method = page[1]
    if (
        not query.endswith("?")
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or not _qualified(method, query)
    ):
        return False
    # A method named in the setup need not be the subject of the question.
    request = _requests(query)
    parts, _ = spelled_names(request, _MAX_NAMES)
    target = bare_name(method.symbol)
    if not re.search(rf"\b{re.escape(target)}\b", request) and not re.search(
        r"\b(?:it|(?:this|that) (?:method|call))\b", request, re.I
    ):
        return False
    owner = re.escape(bare_name(page[0].symbol))
    if re.search(
        rf"\b{owner}\b(?!\s*(?:\.|::){re.escape(target)}\b)", request
    ) or _TYPE_SUBJECT.search(request):
        return False
    # In a result question, 'do I get' does not refer to a method called get.
    subject = re.sub(r"\b(?:do|did|will|would) (?:I|we|you) get\b(?!\s*\()", "", query, flags=re.I)
    # Preserve exact member lookups for a single method. Only a separate
    # request for a property needs the wider field and parameter scan.
    members = set(re.findall(r"\b(?:def|fn|const|type|class)\s+(\w+)", page[0].body))
    members.update(re.findall(r"(?m)^[ \t]*(\w+)[ \t]*(?::(?!:)|=(?!=|>))", page[0].body))
    others = members - {target, bare_name(page[0].symbol)}
    return (
        all(p[-1] == target for p in parts)
        and called_names(query) <= {target}
        and not others.intersection(re.findall(r"\b\w+\b", subject))
        and not _other_member(subject, page[0], {target}, followup=True)
        and group_subject(_requests(subject), page, (method.unit_id,))
    )


def fit_resolved_method(
    st: _SearchState, ranked: list[CodeUnit], question: str, token_budget: int
) -> tuple[list[CodeUnit], int] | None:
    served = st.result.units
    if (
        not 2 <= len(served) <= _FIRST_PAGE
        or served[0].kind != "class_skeleton"
        or not served[0].body
        or not served[1].elided
        or len(st.definition_rows) != 1
        or st.definition_rows[0].get("ambiguous_scope")
    ):
        return None
    query = " ".join(question.split())
    outline, method = ranked[:2]
    if (
        len(query) > MAX_BODY_CHARS
        or len(outline.body) > MAX_BODY_CHARS
        or method.kind != "function"
        or not method.path.endswith((".py", ".rs"))
        or method.path != outline.path
        or not outline.symbol
        or method.symbol.rpartition("::")[0] != outline.symbol
        or not method.unit_id
        or method.unit_id != str(st.definition_rows[0].get("chunk_id"))
        or not 0 < len(method.body) <= MAX_BODY_CHARS
        or method.elided
        or method.granularity != "unit"
        or method.body.startswith(continuation_prefixes())
        or _noise_path(method.path, prose=True)
        or is_test_unit_path(method.path)
        or not _eligible(st, ranked, query)
        or not _subject(query, served)
    ):
        return None
    # Keep the rest of the page exactly as delivered. Spare space from
    # the outline need not pay for unrelated bodies that missed the cut.
    units, cost = budget_units([outline, method, *served[2:]], token_budget, preferred_body=1)
    if len(units) == len(served) and units[1].body and units[2:] == served[2:]:
        return units, cost
    return None


def _ends_assignment(query: str, start: int) -> bool:
    """A subscript or conditional after the constructor can change the receiver."""
    depth = 1
    for token in re.finditer(r"[()]", query[start:]):
        depth += 1 if token[0] == "(" else -1
        if not depth:
            tail = query[start + token.end() :]
            # A constructor example can name its package after the binding.
            return bool(
                _ASSIGNMENT_END.match(tail)
                or re.match(r"\s+from\s+\w+(?:\.\w+)*[.!?,](?=\s|$)", tail)
            )
    return False


def _pair(query: str, outline: CodeUnit, page: list[CodeUnit], named: set[str]) -> set[str]:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    # A call in an argument supplies an input. The question must ask about
    # two different calls on the same receiver outside those arguments.
    request = _requests(query)
    prose = _without_arguments(request)
    paths, _ = spelled_names(prose, 3)
    if (
        len(paths) != 2
        # An independent request can need the type even without naming it.
        or any(
            part.strip() and not re.search(r"(?:\.|::)\w+ *\(", part)
            for part in re.split(
                r"\?|(?:,|\b(?:and|also|plus|or))\s+(?=(?:what|which|how|why|when|where)\b)",
                request,
                flags=re.I,
            )
        )
        or any(len(p) != 2 for p in paths)
        or paths[0][0] != paths[1][0]
        or any(
            not re.search(rf"(?<![\w.:]){obj}(?:\.|::){name} *\(", request) for obj, name in paths
        )
        or _TYPE_SUBJECT.search(query)
        or _SETUP_SUBJECT.search(query)
        or not asks_for_implementation(request)
        or not asks_for_behavior_source(query)
    ):
        return set()
    receiver = paths[0][0]
    owner = bare_name(outline.symbol)
    if not owner.isidentifier() or re.search(
        rf"\b{re.escape(owner)}\b(?:\s*(?:\.|::)\s*\w+)?\s*:?=(?!=|>)", query
    ):
        return set()
    owner_request = request
    # A namesake in another type can also rank on the page. Require the
    # type itself or a single explicit binding before the first use.
    if receiver != owner:
        binding = re.search(
            rf"(?<![\w.:]){receiver} *:?= *(?:new )?{owner}(?:(?:\.|::)(\w+))? *\(", query
        )
        if (
            not binding
            or not _ends_assignment(query, binding.end())
            or re.search(rf"\b{receiver}\b", query[: binding.start()])
            or re.search(rf"\b{receiver}\b(?!\.\w+ *\()", query[binding.end() :])
            or re.search(r"\) *(?:\.|::)\w+", query[binding.end() :])
        ):
            return set()
        if binding[1] and not any(
            u.unit_id in named
            and u.path == outline.path
            and u.path.endswith(".rs")
            and u.symbol == f"{outline.symbol}::{binding[1]}"
            and re.search(
                rf"\)\s*->\s*(?:Self|{owner}(?:<[\w ,]+>)?)\s*$",
                rust_function(u).partition("{")[0],
            )
            for u in page
        ):
            return set()
        owner_request = _requests(query[: binding.start()] + " (" + query[binding.end() :])
    # A question can also ask about the owner independently of the calls.
    if re.search(rf"\b{owner}\b(?!\s*(?:\.|::)\w+\s*\()", owner_request):
        return set()
    names = {p[1] for p in paths}
    # A request can precede the calls or sit in parentheses. Only ignore
    # keyword argument labels, which can coincide with method names.
    subject = re.sub(r"(?<=[(,]) *\w+ *=(?!=)", "", query)
    if _other_member(subject, outline, names):
        return set()
    ids = tuple(u.unit_id for u in page if bare_name(u.symbol) in names)
    return names if group_subject(prose, page, ids) else set()


async def _whole_methods(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, methods: list[CodeUnit]
) -> bool:
    # The first chunk carries no continuation marker. The rest may never
    # have ranked, so compare both hits with their parser extents.
    keys = [st.ranked_symbols.get(u.unit_id, []) for u in methods]
    if any(len(key) != 1 for key in keys):
        return False
    ids = [key[0] for key in keys]

    async def verify(_pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        nodes = await graph._definitions(repo, org, ns, ids, graph._eligible(org, ns, "", ""))
        if nodes.keys() != set(ids):
            return methods, frozenset()
        await graph._decorated_starts(
            repo, org, ns, st.model, nodes, zip(ids, methods, strict=True)
        )
        if any(
            not graph._owns(nodes[sid], u, first=True) or u.end_line != nodes[sid]["end_line"]
            for sid, u in zip(ids, methods, strict=True)
        ):
            return methods, frozenset()
        # A trait implementation can share an inherent method's name
        # without either its id or its chunk appearing in the ranking.
        definitions = await repo.file_parser_definitions(
            org, ns, methods[0].path, names=[], qualified_names=[u.symbol for u in methods]
        )
        if sorted(row["symbol_id"] for row in definitions) != sorted(ids):
            return methods, frozenset()
        await graph._verify_files(repo, org, ns, nodes)
        return methods, frozenset(ids)

    try:
        _, verified = await graph.bounded_walk(repo, org, ns, st, verify, metric="called_helpers")
    except graph._Gap as exc:
        note_gap(st, exc)
        return False
    return bool(verified)


async def fit_called_methods(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    question: str,
    token_budget: int,
) -> tuple[list[CodeUnit], int] | None:
    """The second called method may use its own outline's space, and only that space."""
    page = st.result.units
    if (
        not 3 <= len(page) <= _FIRST_PAGE
        or not page[0].path.endswith((".py", ".rs"))
        or page[0].kind != "function"
        or not page[0].body
        or not any(u.kind == "function" and u.elided for u in page)
        or not st.definition_rows
        or st.imported_id
        or st.work.get("called_helpers_reads")
        or any(row.get("ambiguous_scope") for row in st.definition_rows)
    ):
        return None
    named = {str(row.get("chunk_id")) for row in st.definition_rows}
    outlines = [i for i, u in enumerate(page) if u.kind == "class_skeleton" and u.unit_id in named]
    query = " ".join(question.split())
    if (
        len(outlines) != 1
        or page[outlines[0]].path != page[0].path
        or not 0 < len(page[outlines[0]].body) <= MAX_BODY_CHARS
        or not query.endswith("?")
        or len(query) > MAX_BODY_CHARS
        or not _eligible(st, ranked, query, fixed=len(page))
        or _noise_path(page[0].path, prose=True)
        or is_test_unit_path(page[0].path)
    ):
        return None
    outline = page[outlines[0]]
    names = _pair(query, outline, page, named)
    symbols = {outline.symbol + sep + name for name in names for sep in ("::", ".")}
    pair = [i for i, u in enumerate(page) if u.symbol in symbols and u.path == outline.path]
    if (
        len(pair) != 2
        or pair[0] != 0
        or {bare_name(page[i].symbol) for i in pair} != names
        or sum(unnumbered(u.symbol) in symbols for u in chain(ranked, st.repeated_units)) != 2
    ):
        return None
    second = pair[1]
    source = whole_for_card(page[second], ranked[second])
    if source is None or any(
        not source_lines(u) or u.body.startswith(continuation_prefixes()) for u in (page[0], source)
    ):
        return None
    candidates = page.copy()
    candidates[second] = source
    units, cost = budget_units(candidates, token_budget, body_group=(0, second))
    if (
        len(units) == len(page)
        and units[second].body
        and all(u == candidates[i] for i, u in enumerate(units) if i != outlines[0])
        and await _whole_methods(repo, org, ns, st, [page[0], source])
    ):
        return units, cost
    return None
