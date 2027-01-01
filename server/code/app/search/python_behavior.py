"""Keep the Python code that interprets a marker or generates a special method."""

from __future__ import annotations

import ast
import re

from server.code.app.search import constructors
from server.code.app.search.callable_factory import place_factory
from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.public_import import binds_helper
from server.code.app.search.python_bindings import binding_counts, identity_check
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo

# Only inspect a few functions, even if a module uses one marker throughout.
_MAX_FUNCTIONS = 6  # not a setting: a per-request bound on parsing
_LOOKUP = re.compile(
    r"\b(?:where|locate|find|files?|paths?|callers|references?|signatures?)\b", re.I
)
_OPTION = re.compile(r"[(,]\s*([a-z]\w*)\s*=(?!=)")
_CALL = re.compile(r"(?<![\w.:>])([a-z]\w*)\s*\(")
_QUALIFIED = re.compile(r"(?<![\w.:>])([a-z]\w*)\.([a-z]\w*)\s*(\([^()]*\))")
_ARGUMENT = re.compile(
    r"\b(how (?:can|must|should|does|will|would)) a caller "
    r"((?:pass|supply|specify|provide|set|give) (?:(?:a|an|the) )?(?:\w+|`\w+`)"
    r"(?: to (?:the )?(?:generated )?constructor)?\?)",
    re.I,
)
_EFFECT = r"what happens(?: to (?:the )?(?:constructor|class|declaration))?"
_CONDITION = (
    r"(?:if|when) (?:I|we) (?P<action>write|use|declare|add|specify|define|set|"
    r"(?:change|replace) (?:only )?(?:the )?(?:\w+ ){0,2}(?:declaration|field) (?:to|with))"
)
_EFFECT_FIRST = re.compile(rf"{_EFFECT}(?: (?:at|during) \w+(?: time)?)? {_CONDITION}", re.I)
_EXAMPLE_FIRST = re.compile(rf"(?:with|given|{_CONDITION})", re.I)
_DECLARATION_TAIL = re.compile(
    r"(?: (?:inside|within|on|for|in (?:a|an|the|my|our|your|class)) "
    r"(?:(?:a|an|the|my|our|your) )?\w+)?"
    rf"(?P<question>,? (?:{_EFFECT}|"
    r"how (?:does|will|would) (?:the )?(?:constructor|class) behave))? *\?",
    re.I,
)


def _visible(unit: CodeUnit) -> CodeUnit:
    """Check only the source span, without retrieval context or later pieces."""
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    source = "".join(lines or ())
    return unit if source == unit.body else unit.model_copy(update={"body": source})


def _target(query: str, ranked: list[CodeUnit]) -> tuple[str, str, str, CodeUnit] | None:
    """Connect the question's public spelling to one implementation package."""
    if "```" in query or "~~~" in query:
        return None
    query = " ".join(query.split())
    if "?" not in query or _LOOKUP.search(query) or not asks_for_implementation(query):
        return None
    names, _ = spelled_names(query, _MAX_NAMES + 1)
    if len(names) > _MAX_NAMES:
        return None
    markers = [p for p in names if len(p) > 1 and p[-1].isupper()]
    methods = set(_OPTION.findall(query)).intersection(_CALL.findall(query))
    if len(markers) + len(methods) != 1:
        return None
    # The answer helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers

    if markers:
        if len(markers[0]) != 2 or not asks_about_behavior(query):
            return None
        owner, name = markers[0]
        method = ""
        public = {p[1] for p in names if len(p) == 2 and p[0] == owner and p[1] != name}
    else:
        method = methods.pop()
        name = f"__{method}__"
        calls = {
            (pkg, api)
            for pkg, api, args in _QUALIFIED.findall(query)
            if method in _OPTION.findall(args)
        }
        if len(calls) != 1 or not re.search(r"\b(?:what|which|how|why)\b", query, re.I):
            return None
        owner, api = calls.pop()
        public = {api}
    if asks_for_named_callers(query, method or name):
        return None
    # A second definition remains ambiguous even off the page or without
    # a docstring describing the generated method.
    candidates = [
        (i, u)
        for i, u in enumerate(ranked)
        if u.kind == "function"
        and u.path.endswith(".py")
        and u.symbol.partition("::")[0] == module_scope(u.path)
        and u.symbol.partition("::")[2] in public
    ]
    if len({u.path for _, u in candidates}) != 1:
        return None
    for i, u in candidates:
        if i < _FIRST_PAGE and u.via == "both":
            visible = _visible(u)
            if visible.body and (not method or name in visible.body[:MAX_BODY_CHARS]):
                return name, method, owner, visible
    return None


def _method_part(fn: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> str:
    """A factory returns a generated definition or the nested function it wraps."""
    last = fn.body[-1]
    if not isinstance(last, ast.Return):
        return ""
    bindings = binding_counts(ast.walk(fn))
    value = last.value
    if isinstance(value, ast.Name) and value.id == name:
        if bindings[name] == 1 and any(
            isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef) and s.name == name
            for s in fn.body
        ):
            return "wrapper"
        return ""
    parts = value.elts if isinstance(value, ast.Tuple) else [value]
    returned = {item.id for item in parts if isinstance(item, ast.Name) and bindings[item.id] == 1}
    for stmt in fn.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in returned for t in stmt.targets
        ):
            source = stmt.value
        elif stmt is last and value is not None:
            source = value
        else:
            continue
        if isinstance(source, ast.JoinedStr) and source.values:
            source = source.values[0]
        if isinstance(source, ast.Constant) and isinstance(source.value, str):
            header = source.value.partition("\n")[0]
            if (
                header.startswith((f"def {name}(", f"async def {name}("))
                and ")" in header
                and header.endswith(":")
            ):
                return "template"
    return ""


def _sources(
    ranked: list[CodeUnit], name: str, method: str, package: str
) -> list[tuple[int, CodeUnit]]:
    # File saturation can push both helpers past the cursor cutoff. Bound
    # the candidates by their original retrieval ranks, before that decay.
    paths = {
        u.path
        for u in ranked[:_FIRST_PAGE]
        if u.kind == "function"
        and u.via == "both"
        and u.path.endswith(".py")
        and u.path.rpartition("/")[0] == package
        and not (
            _noise_path(u.path, prose=True)
            or is_vendored(u.path)
            or is_ci_or_docs_path(u.path)
            or is_generated_file(u.path)
        )
    }
    found: dict[str, tuple[int, CodeUnit]] = {}
    parsed = 0
    for i, u in enumerate(ranked):
        if (
            u.path not in paths
            or u.kind != "function"
            or u.elided
            or u.granularity != "unit"
            or u.start_line < 1
            or not (0 < u.vector_rank <= _POOL_KEEP or 0 < u.lexical_rank <= _POOL_KEEP)
            or len(u.body) > MAX_BODY_CHARS
            or name not in u.body
            or u.symbol.partition("::")[0] != module_scope(u.path)
            or not u.symbol.partition("::")[2].isidentifier()
            or (method and method not in bare_name(u.symbol).split("_"))
        ):
            continue
        parsed += 1
        if parsed > _MAX_FUNCTIONS:
            return []
        source = _visible(u)
        fn = python_function(source.body)
        if (
            not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
            or fn.name != bare_name(u.symbol)
            or fn.name == name
        ):
            continue
        if method:
            role = _method_part(fn, name)
        else:
            role = "check" if identity_check(fn, name) else ""
        if role:
            if role in found:
                return []
            found[role] = i, source
    if method:
        if "template" in found and "wrapper" in found:
            a, b = found["template"], found["wrapper"]
            if a[1].path == b[1].path == ranked[0].path and a[1].via == "both":
                return [a, b]
    elif "check" in found and found["check"][1].via == "both":
        return [found["check"]]
    return []


def _marker_question(query: str, owner: str, marker: str, public: str) -> str:
    """A factory used as a marker's default can be an input to a behavior question."""
    query = " ".join(query.split())
    package = re.escape(owner)
    # Require a complete declaration. An operator or a selector after the
    # call makes the factory part of a larger expression.
    assignment = re.search(
        rf"(?<!\S)(?P<tick>`?)[^\W\d]\w* *: *{package}\.{re.escape(marker)}"
        rf"(?P<default> *= *{package}\.{re.escape(public)} *\( *\))(?P=tick)",
        query,
    )
    if not assignment or not (tail := _DECLARATION_TAIL.fullmatch(query[assignment.end() :])):
        return ""
    # Only a class description and a request about passing an argument
    # can precede the example. A second request can share a question mark.
    *setup, before = re.split(r"(?<=[.?!]) ", query[: assignment.start()].strip())
    prefix = _EXAMPLE_FIRST if tail["question"] else _EFFECT_FIRST
    if not (condition := prefix.fullmatch(before)):
        return ""
    if setup and _ARGUMENT.fullmatch(setup[-1]):
        setup.pop()
    description = rf"(?i:my|our|the|a) @?{package}\.\w+ (?i:class (?:declares|defines))"
    if setup and (
        len(setup) != 1
        or not re.fullmatch(rf"{description} [\w.,: ]+\.", setup[0])
        or re.search(rf"\b(?:{re.escape(public)}|default|whether|return\w*)\b", setup[0], re.I)
    ):
        return ""
    # In this conditional, "define" describes the input and "field" can
    # name the part being changed. Neither is a request for the factory.
    lead = query[: assignment.start()]
    if action := condition["action"]:
        lead = lead.removesuffix(action + " ") + "write "
    query = (
        lead
        + query[assignment.start() : assignment.start("default")]
        + query[assignment.end("default") :]
    )
    # A class declaration in the setup and a caller supplying an argument
    # describe the example. Leave explicit requests for definitions and callers intact.
    if setup:
        query = re.sub(rf"^{description}\b", "class", query)
    return _ARGUMENT.sub(r"\1 \2", query)


async def place_python_behavior(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
) -> list[CodeUnit]:
    """Keep the leader, slot scores and one cursor order for every page size."""
    if (
        len(ranked) <= _FIRST_PAGE
        or st.result.route != "hybrid"
        or st.result.pick_confidence
        or not ranked[0].path.endswith(".py")
        or ranked[0].via != "both"
        or not st.fusion_signals
        or st.constrained
        or st.shape == "symbol"
        or st.reranked
        or st.definition_rows
        or st.history_units
        or st.history_section
        or st.result.score_explanation_extra
        or st.result.abstain
        or st.result.partial
        or any(u.namespace or u.via == "definition" for u in ranked)
    ):
        return ranked
    # A longer cursor retry can reach a named class and give its constructor
    # priority. Keep the same prefix before that class enters the page.
    if constructors.named_owner(ranked, query) is not None:
        return ranked
    target = _target(query, ranked)
    if not target:
        return await place_factory(repo, org, ns, st, ranked, query, duplicates)
    name, method, owner, public = target
    package = public.path.rpartition("/")[0]
    sources = _sources(ranked, name, method, package)
    selected = [i for i, _ in sources]
    if not selected or 0 in selected:
        return ranked
    # A later definition can replace the first one even if the page shows only one.
    helpers = [u for _, u in sources]
    first = {(u.path, u.symbol): u.end_line for u in [public, *helpers]}
    if any(
        (end := first.get((u.path, u.symbol))) is not None
        and (u.start_line <= end or not u.body.startswith(continuation_prefixes()))
        for u in duplicates
    ):
        return ranked
    # A package qualifier alone does not name a function of the same spelling.
    mentioned = set(re.findall(r"\b\w+\b(?!\.\w)", query.casefold()))
    order = list(range(len(ranked)))
    if len(selected) == 1:
        j = selected[0]
        if j < _FIRST_PAGE:
            return ranked
        for i in range(1, _FIRST_PAGE):
            u = ranked[i]
            if (
                u.path == ranked[j].path
                and u.kind == "function"
                and u.symbol.count("::") == 1
                and bare_name(u.symbol).casefold() not in mentioned
            ):
                order[i], order[j] = j, i
                break
        else:
            return ranked
        reason = "sentinel"
    else:
        if max(selected) <= len(selected):
            return ranked
        order = [0, *selected, *(i for i in order[1:] if i not in selected)]
        displaced = set(range(_FIRST_PAGE)).difference(order[:_FIRST_PAGE])
        if any(bare_name(ranked[i].symbol).casefold() in mentioned for i in displaced):
            return ranked
        reason = "generated_method"
    if not await binds_helper(repo, org, ns, st, owner, public, "" if method else name, helpers):
        return ranked
    if not method:
        st.group_question = _marker_question(query, owner, name, bare_name(public.symbol))
    st.body_group = tuple(ranked[i].unit_id for i in selected)
    st.result.score_explanation_extra = reason
    return [
        ranked[j].model_copy(update={"score": ranked[i].score})
        if ranked[i].score != ranked[j].score
        else ranked[j]
        for i, j in enumerate(order)
    ]
