"""Follow a Java factory returning a nested wrapper to the override the question calls."""

from __future__ import annotations

import re
from itertools import chain

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.java_members import (
    _INERT,
    _LITERAL,
    _POLAR,
    _body,
    _closes_block,
    _request,
    _unresolved_type,
)
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_BINDING = re.compile(r"(?<![\w$.])([a-z]\w*) *= *([a-z]\w*)\.([a-z]\w*) *\( *\)(?=`?[.;] )")
_CALL = re.compile(r"(?<![\w$.])([a-z]\w*)\.([a-z]\w*) *\( *(\w*) *\)(?! *(?:\.\w|\[))")
_ACTION = re.compile(
    r"\b(?:show|explain|list|locate|give|identify|describe|which|who|where|compare|trace|"
    r"called|invoked|delegates?|refers?|usages?|examples?|definitions?)\b",
    re.I,
)


def wrapper_request(query: str) -> str:
    """Keep a description of observed calls separate from questions about their callers."""
    from server.code.app.search.function_question import _LOCATION, _LOOKUP, _OTHER_SUBJECT

    if len(query) > MAX_BODY_CHARS or not query.rstrip().endswith("?"):
        return ""
    text = " ".join(query.split())
    if any(token in text for token in ("```", "~~~", "//", "/*", "::", "->")):
        return ""
    if _ACTION.search(text) or _LOOKUP.search(text) or _LOCATION.search(text):
        return ""
    if not asks_for_implementation(text) or _OTHER_SUBJECT.search(text):
        return ""
    request = _request(text.replace("; ", ". "))
    return request if asks_about_behavior(request) or _POLAR.search(request) else ""


def _assignment_types(text: str, before: str, wrapper: str, source: str) -> set[str] | None:
    # A type can appear anywhere in the explanation. The end of an
    # inline code span can delimit it just as a semicolon would.
    clause = re.split(r"[.;?!] +", before.replace("`", ""))[-1].strip()
    variable = rf"(?:{wrapper}|{source})"
    typed = rf"\b([A-Z]\w*)(?:<[\w, ]+>)? {variable}\b"
    names = set(re.findall(rf"{typed} *(?=`)", text))
    text = text.replace("`", "")
    names.update(re.findall(rf"{typed} *(?=[;.,](?: |$)|(?:and|as|or)\b)", text))
    description = (
        r"(?: variable)?(?: is (?:an? |of type |an instance of )?|"
        r" has (?:static |declared )?type | of type | *: *)"
    )
    names.update(re.findall(rf"\b{variable}{description}([A-Z]\w*)\b", text))
    names.update(re.findall(rf"\b([A-Z]\w*) as (?:the |my )?{variable}\b", text))
    if not clause or re.fullmatch(r"(?:I|we) (?:set|assign|have)|(?:final )?var", clause, re.I):
        return names
    declared = re.fullmatch(r"(?:final )?([A-Z]\w*)(?:<[\w, ]+>)?", clause)
    if not declared:
        return None
    return names | {declared[1]}


def _calls(query: str) -> tuple[str, str, bool, set[str], set[str]] | None:
    from server.code.app.answer_excerpts import asks_for_named_callers

    if "=" not in query or not (request := wrapper_request(query)):
        return None
    text = _LITERAL.sub("#", " ".join(query.split()))
    binding = _BINDING.search(text)
    if not binding or len(re.findall(r"(?<![=!<>])=(?!=)", text)) != 1:
        return None
    wrapper, source, factory = binding.groups()
    before = text[: binding.start()]
    declared = _assignment_types(text, before, wrapper, source)
    if source == wrapper or "?" in before or declared is None:
        return None
    # The assigned variable must receive both calls. A second qualifier
    # or a chained expression can change which object runs the method.
    calls = _CALL.findall(text[binding.end() :])
    repeated = (wrapper, factory, "")
    if len(calls) != 2 or repeated not in calls:
        return None
    calls.remove(repeated)
    value, method, argument = calls[0]
    if argument and (not argument.isidentifier() or argument in {"true", "false", "null"}):
        return None
    if value != wrapper or method == factory or len(_CALL.findall(request)) != 2:
        return None
    if any(not _CALL.search(part) for part in request.rstrip("?").split("?")):
        return None
    subjects = set(re.findall(r"\b\w+\b", _CALL.sub(" ", request)))
    if subjects.intersection((method, factory)):
        return None
    names, _ = spelled_names(text, _MAX_NAMES + 1)
    allowed = {(source, factory), (wrapper, factory), (wrapper, method)}
    if len(names) > _MAX_NAMES or any(len(p) > 1 and p not in allowed for p in names):
        return None
    if any(asks_for_named_callers(request, name) for name in (factory, method)):
        return None
    # An earlier step can position an input for the call.
    rest = _CALL.sub(" ", text)
    rest = re.sub(r"\b(?:after|before|following) \w+ *\( *\)", " ", rest, flags=re.I)
    if "(" in rest or ")" in rest:
        return None
    return factory, method, bool(argument), subjects, declared


def _source(unit: CodeUnit, name: str) -> str:
    if not _body(unit, name):
        return ""
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    # Keep literal arguments visible so a nonempty argument list cannot vanish.
    code = _INERT.sub(lambda m: " " if m[0].startswith("/") else "#", "".join(lines or ()))
    return " ".join(code.split())


def _returned(unit: CodeUnit, owner: str, factory: str) -> tuple[str, bool] | None:
    """Return the wrapper class and whether the factory can reuse the receiver."""
    # A final factory cannot be shadowed when called again on the wrapper.
    declaration, _, body = _source(unit, factory).partition("{")
    if not re.fullmatch(
        rf"public final {re.escape(owner)}(?:<[\w, ]+>)? {re.escape(factory)} *\( *\)",
        declaration.strip(),
    ):
        return None
    body = re.sub(r" ?([(){}!;.]) ?", r"\1", body.strip())[:-1]
    created: list[tuple[str, str]] = re.findall(r"\breturn new ([A-Z]\w*)\((this)?\);", body)
    if len(created) != 1:
        return None
    nested, argument = created[0]
    # Only a direct construction or a guard returning the existing
    # wrapper proves the type of the result on every branch.
    create = f"return new {nested}({argument});"
    if body == create:
        return nested, False
    for name in (nested, f"{owner}.{nested}"):
        guard = f"this instanceof {name}"
        if body in (
            f"if(!({guard})){{{create}}}return this;",
            f"if({guard}){{return this;}}{create}",
        ):
            return nested, True
    return None


def _signatures(body: str, *, nested: bool = False) -> bool:
    # An outline keeps only the first line of a method. An annotation
    # or the return type alone can hide the method name.
    previous = ""
    for line in _INERT.sub(" ", body).splitlines():
        text = line.strip()
        if text.startswith("#") and not (nested and previous == "@Override"):
            if previous.startswith("@") or not re.search(r"\b\w+\s*\(", previous):
                return False
        previous = text
    return True


def _complete_outline(body: str) -> bool:
    # A split after a nested class can look like the end of the owner.
    # Each marker hides the closing brace of a multiline method, too.
    if '"""' in body or r"\u" in body:
        return False
    code = _INERT.sub(" ", body).rstrip()
    if re.search(r"""["']|/\*|\*/""", code):
        return False
    code = re.sub(r"\{[ \t]*\r?\n[ \t]*# … body elided", "", code)
    return _closes_block(code.partition("{")[2])


def _visible_signatures(outer: CodeUnit, inner: CodeUnit) -> bool:
    # Overrides in the nested class can implement known base methods.
    return _signatures(outer.body.replace(inner.body.strip(), "", 1)) and _signatures(
        inner.body, nested=True
    )


def _override(
    unit: CodeUnit,
    method: str,
    argument: bool,
    outer: CodeUnit,
    inner: CodeUnit,
    declarations: list[CodeUnit],
) -> str | None:
    """Return the parameter type, an empty string for no argument, or None on ambiguity."""
    declaration = _source(unit, method).partition("{")[0].strip()
    param = r"(?:final )?([\w.<>[\]]+) \w+" if argument else ""
    throws = r"(?: throws [\w., ]+)?"
    match = re.fullmatch(
        rf"@Override public (?:final )?[\w.<>[\]]+ {re.escape(method)} *\( *{param} *\){throws}",
        declaration,
    )
    if not match or len(declarations) > 1 or not _visible_signatures(outer, inner):
        return None
    # An overload can survive in an outline even if its own body missed
    # the pool. Remove only the declarations verified against source.
    signature = re.compile(rf"\b{re.escape(method)} *\(")
    outlines = [
        " ".join(_INERT.sub(" ", u.body).split()).replace(declaration, "", 1)
        for u in (outer, inner)
    ]
    parameter = match[1] if argument else ""
    param = rf"(?:final )?{re.escape(parameter)} \w+" if argument else ""
    abstract = re.compile(
        rf"\bpublic abstract [\w.<>[\]]+ {re.escape(method)} *\( *{param} *\){throws} *;"
    )
    if signature.search(outlines[1]) or signature.search(abstract.sub("", outlines[0], count=1)):
        return None
    if not declarations:
        return parameter
    # A subclass can inherit another overload. Keep the original order
    # unless the base declares just the abstract method being overridden.
    base = declarations[0]
    if (
        base.path != outer.path
        or base.symbol != f"{outer.symbol}.{method}"
        or base.kind != "function"
        or base.elided
        or base.granularity != "unit"
        or len(base.body) > MAX_BODY_CHARS
        or not outer.start_line < base.start_line <= base.end_line < outer.end_line
    ):
        return None
    lines = retained_source_lines(
        dict(content=base.body, start_line=base.start_line, end_line=base.end_line)
    )
    declared = " ".join("".join(lines or ()).split())
    return parameter if abstract.fullmatch(declared) else None


def _inside(
    outer: CodeUnit,
    inner: CodeUnit,
    factory: CodeUnit,
    method: CodeUnit,
    owner: str,
    nested: str,
    *,
    reuses_receiver: bool,
) -> bool:
    if any(
        u.kind != "class_skeleton"
        or u.elided
        or u.granularity != "unit"
        or len(u.body) > MAX_BODY_CHARS
        or not _complete_outline(u.body)
        for u in (outer, inner)
    ):
        return False
    # An instanceof guard also admits subclasses that override the target.
    final = "final " if reuses_receiver else "(?:final )?"
    return (
        0 < outer.start_line < factory.start_line <= factory.end_line < outer.end_line
        and outer.start_line < inner.start_line < inner.end_line < outer.end_line
        and inner.start_line < method.start_line <= method.end_line < inner.end_line
        and (factory.end_line < inner.start_line or inner.end_line < factory.start_line)
        and bool(
            re.match(
                rf"\s*(?:public )?(?:abstract )?class {re.escape(owner)}(?:<[\w, ]+>)?\s*\{{",
                outer.body[:MAX_BODY_CHARS],
            )
        )
        and bool(
            re.match(
                rf"\s*(?:private |protected |public )?(?:static )?{final}class "
                rf"{re.escape(nested)} extends {re.escape(owner)}(?:<[\w, ]+>)?\s*\{{",
                inner.body[:MAX_BODY_CHARS],
            )
        )
    )


def _anchored(ranked: list[CodeUnit], factory: CodeUnit, base: str) -> bool:
    # A method retrieved by only one leg needs a first-page match on
    # the owning type, the method itself or its preceding documentation.
    return any(
        u.path == factory.path
        and u.via == "both"
        and not u.elided
        and (u is factory or u.symbol == base or u.end_line + 1 == factory.start_line)
        for u in ranked[:_FIRST_PAGE]
    )


def _external_owner(rows: list[CodeUnit], query: str, method: str, parameter: str) -> bool:
    # A receiver named anywhere in the question can inherit a factory
    # outside the index. Only exclude an input introduced for the call
    # whose parameter type we verified in the override.
    text = re.sub(r"<[\w, ]+>", "", query.replace("; ", ". "))
    if parameter:
        sentences = re.split(r"(?<=[.?!])\s+", text)
        for i, sentence in enumerate(sentences):
            if sentence.endswith("?") and any(
                fn == method and arg for _, fn, arg in _CALL.findall(sentence)
            ):
                sentences[i] = re.sub(
                    rf"\ban? {re.escape(parameter)}\b", "an input", sentence, count=1
                )
        text = " ".join(sentences)
    owners: dict[str, CodeUnit] = {}
    for u in rows:
        if u.kind != "class_skeleton" or not u.path.endswith(".java"):
            continue
        name = bare_name(unnumbered(u.symbol))
        if not name or name not in text:
            continue
        if name in owners and owners[name].path != u.path:
            return True
        if re.match(
            rf"\s*(?:(?:public|final|abstract) )*class {re.escape(name)}(?:<[\w, ]+>)?\s*\{{",
            u.body[:MAX_BODY_CHARS],
        ):
            owners[name] = u
    return _unresolved_type(text, owners)


def _competing_factory(unit: CodeUnit, factory: str, named: set[str]) -> bool:
    # A factory in another class can have a matching signature in its
    # outline even if the method itself missed the pool.
    if unit.kind != "class_skeleton" or not unit.path.endswith(".java"):
        return False
    mentioned = bare_name(unnumbered(unit.symbol)) in named
    if not mentioned and factory not in unit.body:
        return False
    if len(unit.body) > MAX_BODY_CHARS:
        return True
    source = _INERT.sub(" ", unit.body)
    if mentioned and (unit.elided or not _signatures(unit.body)):
        return True
    # Even a nonempty parameter list can accept no arguments through
    # varargs. An outline can cut the declaration before the ellipsis.
    # An annotation element with a default is not a factory.
    return bool(re.search(rf"(?<![\w$.]){re.escape(factory)}\s*\((?!\s*\)\s*default\b)", source))


def select_java_wrapper(
    ranked: list[CodeUnit],
    query: str,
    duplicates: list[CodeUnit],
    indexed: dict[str, tuple[str, str] | None] | None = None,
) -> tuple[int, ...]:
    """Choose two bodies only when the receiver and returned type agree."""
    if not ranked or len(ranked) + len(duplicates) > 3 * _POOL or not (calls := _calls(query)):
        return ()
    factory, method, argument, subjects, declared = calls
    rows = list(chain(ranked, duplicates))
    candidates = [
        i
        for i, u in enumerate(rows)
        if u.path.endswith(".java") and bare_name(unnumbered(u.symbol)) == factory
    ]
    if len(candidates) != 1 or candidates[0] >= min(len(ranked), _POOL_KEEP):
        return ()
    index = candidates[0]
    found = ranked[index]
    path = found.path
    owner = path.rsplit("/", 1)[-1].removesuffix(".java")
    base = f"{module_scope(path)}::{owner}"
    if (
        declared - {owner}
        or found.symbol != f"{base}.{factory}"
        or found.via not in {"vector", "both", "lexical"}
        or _noise_path(path, prose=True)
        or is_generated_file(path)
        or is_ci_or_docs_path(path)
        or is_vendored(path)
        or not _anchored(ranked, found, base)
        or not (returned := _returned(found, owner, factory))
    ):
        return ()
    nested, reuses_receiver = returned
    wrapper = f"{base}.{nested}"
    expected = {base, wrapper, f"{wrapper}.{method}"}
    matches: dict[str, int] = {}
    declarations: list[CodeUnit] = []
    # A live symbol can identify the method hidden by an annotation.
    # A visible competing signature still wins over an index match.
    named = set(re.findall(r"\b[A-Z]\w*\b", query))
    if indexed and factory in indexed:
        if indexed[factory] != (path, found.symbol):
            return ()
        named.clear()
    for i, u in enumerate(rows):
        if u.namespace:
            return ()
        symbol = unnumbered(u.symbol)
        if symbol == f"{base}.{method}":
            declarations.append(u)
        if symbol not in expected:
            if _competing_factory(u, factory, named):
                return ()
            # A question can also name another implementation of the same method.
            if symbol.endswith(f".{method}") and subjects.intersection(
                symbol.rpartition("::")[2].split(".")[:-1]
            ):
                return ()
            continue
        if (
            u.path != path
            or u.symbol not in expected
            or u.symbol in matches
            or i >= min(len(ranked), _POOL_KEEP)
        ):
            return ()
        matches[u.symbol] = i
    if matches.keys() != expected:
        return ()
    outer, inner = ranked[matches[base]], ranked[matches[wrapper]]
    target = matches[f"{wrapper}.{method}"]
    override = ranked[target]
    if (
        not (
            override.via == "both"
            or (override.via == "vector" and 0 < override.vector_rank <= _FIRST_PAGE)
        )
        or not _inside(
            outer, inner, found, override, owner, nested, reuses_receiver=reuses_receiver
        )
        or (parameter := _override(override, method, argument, outer, inner, declarations)) is None
        or _external_owner(rows, query, method, parameter)
    ):
        return ()
    return index, target
