"""Keep a Rust call with the implementations already in the retrieval pool."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import _ELIDE_MARKER, continuation_prefix
from server.code.domain.extract.lang_rust import module_scope_rust
from server.code.domain.extract.py_layouts import is_vendored
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_ASSOCIATED = re.compile(r"\b([A-Z]\w*)::([a-z_]\w*)\b")
_FREE = re.compile(r"(?<![\w.:])(?:[a-z_]\w*::)+[a-z_]\w*\b(?!:)")
_METHOD = re.compile(r"(?<![\w.])([a-z_]\w*)\.([a-z_]\w*)\(")
_OUTPUT = re.compile(
    r"(?:\([^()]*\)\s*\.\s*|(?:\([^()]*\))?\s+(?:and(?: call)?|followed by)\s+)to_string\(\)"
)
_OTHER_FORMAT = re.compile(
    r"[{}]|\b(?:fmt|debug|lowerhex|upperhex|lowerexp|upperexp|pointer|octal|binary|"
    r"hex(?:adecimal)?|compare[ds]?|comparing|versus|vs|differ(?:s|ent|ence)?|same \w+ as)\b",
    re.I,
)
_CALL = re.compile(r"(?<![.:\w])([a-z_]\w*)\(")
_INERT = re.compile(r"""//[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])'""")
_ELIDED_METHOD = re.compile(
    r"(?m)^[ \t]*(?:(?:pub(?:\(\w+\))?|unsafe|async|const)[ \t]+)*fn[ \t]+[^\n]*\n"
    + re.escape(_ELIDE_MARKER["rust"])
)


@dataclass(frozen=True, slots=True)
class RustSelection:
    ranked: list[CodeUnit]
    selected: tuple[int, ...]
    duplicates: list[CodeUnit]
    query: str = ""


def _requests(prose: str) -> str:
    return " ".join(s for s in re.split(r"(?<=[.?!])\s+", prose) if s.endswith("?"))


def _question(query: str) -> str:
    from server.code.app.search.function_question import (
        _LOCATION,
        _LOOKUP,
        _RESULT_QUESTION,
        _asks_for_its_callers,
    )

    if not query.endswith("?") or len(query) > MAX_BODY_CHARS or "~~~" in query or "```" in query:
        return ""
    prose = re.sub(r""""(?:\\.|[^"\\])*"|(?<!\w)'[^']*'(?!\w)""", " ", query)
    # The setup can name a build job or a release. Check what the user asks for.
    request = _requests(prose)
    if (
        _LOOKUP.search(prose)
        or _LOCATION.search(prose)
        or _asks_for_its_callers(prose)
        or not asks_for_implementation(request)
        or not (_RESULT_QUESTION.search(request) or asks_about_behavior(request))
    ):
        return ""
    return prose


def _source(unit: CodeUnit) -> str:
    if (
        unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or len(unit.body) > MAX_BODY_CHARS
    ):
        return ""
    lines = retained_source_lines(
        dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    return "".join(lines or ()).strip()


def _function(unit: CodeUnit, *, leaf: bool = False, receiver: bool = False) -> str:
    if unit.kind != "function" or not (source := _source(unit)):
        return ""
    # Raw strings and block comments need a full parse.
    if re.search(r'\br#*"|/\*', source):
        return ""
    code = _INERT.sub(" ", source)
    # Lifetimes can qualify both a reference and a type argument.
    code = re.sub(r"(?<=&)'\w+(?=\s)", "", code)
    code = re.sub(r"(?<=[<,])(\s*)'(\w+)(?=\s*[,>])", r"\1\2", code)
    generics = r"(?:<[\w, :]+>)?" if leaf else ""
    match = re.match(rf"(?:pub(?:\(crate\))?\s+)?fn\s+(\w+){generics}\(", code)
    if (
        not match
        or not unit.symbol.endswith("::" + match[1])
        or (receiver and not re.match(r"\s*&?(?:mut\s+)?self\s*[,)]", code[match.end() :]))
        or not _one_block(code)
        or re.search(r"""["']""", code[match.end() :])
        # Only a leaf can contain local items. We never follow its calls.
        or (not leaf and re.search(r"\b(?:fn|use|mod)\b", code[match.end() :]))
    ):
        return ""
    return code


def _one_block(code: str, *, implementation: bool = False) -> bool:
    depth = 0
    pattern = r"[{}!]" if implementation else r"[{}]"
    for token in re.finditer(pattern, code):
        # An item macro can add an override. A macro inside a method cannot.
        if token[0] == "!":
            if depth <= 1:
                return False
            continue
        depth += 1 if token[0] == "{" else -1
        if depth <= 0:
            return depth == 0 and token.end() == len(code)
    return False


def _outline(block: CodeUnit, pattern: str) -> str:
    if (
        block.kind != "class_skeleton"
        or block.elided
        or block.granularity != "unit"
        or block.start_line < 1
        or len(block.body) > MAX_BODY_CHARS
    ):
        return ""
    # An outline replaces method bodies with placeholders, so its line
    # count need not match the span of the declaration.
    source = _INERT.sub(" ", block.body)
    return source if re.match(pattern, source) else ""


class _Pool:
    """An impl may live in a different module from its type, within one crate."""

    def __init__(self, first: CodeUnit, hits: list[CodeUnit]) -> None:
        self.by_name: dict[str, list[CodeUnit]] = defaultdict(list)
        self.inline_types: set[str] = set()
        crate = first.path.split("/")
        if "src" not in crate:
            return
        prefix = "/".join(crate[: crate.index("src") + 1]) + "/"
        paths: dict[str, str] = {}
        for u in hits:
            path = u.path
            if (
                not path.startswith(prefix)
                or path.startswith(prefix + "bin/")
                or "src" in path[len(prefix) :].split("/")
                # The library and the default executable are separate crates.
                or (
                    path != first.path
                    and (path == prefix + "main.rs" or first.path == prefix + "main.rs")
                )
                or not path.endswith(".rs")
                or not u.symbol
            ):
                continue
            if path not in paths:
                paths[path] = (
                    ""
                    if (
                        _noise_path(path, prose=True)
                        or is_test_unit_path(path)
                        or is_generated_file(path)
                        or is_ci_or_docs_path(path)
                        or is_vendored(path)
                    )
                    else module_scope_rust(path) + "::"
                )
            module = paths[path]
            if module and u.symbol.startswith(module):
                name = unnumbered(u.symbol[len(module) :])
                self.by_name[name].append(u)
                if u.kind == "class_skeleton" and "::" in name:
                    self.inline_types.add(name.rpartition("::")[2])

    def one(self, name: str, path: str = "") -> CodeUnit | None:
        # Different modules can define different types under one short name.
        owner, sep, _ = name.partition("::")
        if owner in self.inline_types or (sep and len(self.by_name.get(owner, ())) > 1):
            return None
        hits = [u for u in self.by_name.get(name, ()) if not path or path == u.path]
        return hits[0] if len(hits) == 1 else None

    def conflicts(
        self,
        owner: str,
        name: str,
        method: CodeUnit | None = None,
        *,
        verified: CodeUnit | None = None,
    ) -> bool:
        # The extractor stores the last component of an impl receiver.
        # Its outline can identify a different type, or a competing method
        # that did not rank alongside the body.
        prefix = f"{owner}::impl"
        for key, blocks in self.by_name.items():
            if key != prefix and not key.startswith(prefix + " "):
                continue
            for block in blocks:
                if block is verified:
                    continue
                if block.elided or len(block.body) > MAX_BODY_CHARS:
                    return True
                contains = (
                    method is not None
                    and block.path == method.path
                    and block.start_line <= method.start_line <= method.end_line <= block.end_line
                )
                if contains:
                    if not re.match(rf"\s*impl\s+(?:[\w:]+\s+for\s+)?{owner}\s*\{{", block.body):
                        return True
                elif re.search(rf"\bfn\s+{name}\b", block.body):
                    return True
        return False

    def member(self, block: CodeUnit, owner: str, name: str) -> CodeUnit | None:
        method = self.one(f"{owner}::{name}")
        if (
            not method
            or method.path != block.path
            or not block.start_line < method.start_line <= method.end_line < block.end_line
            or self.conflicts(owner, name, verified=block)
        ):
            return None
        return method

    def trait(self, owner: str, trait: str, name: str) -> CodeUnit | None:
        # The method symbol alone cannot distinguish two traits defining fmt.
        block = self.one(f"{owner}::impl {trait}")
        module = "fmt" if trait == "Display" else "cmp"
        standard = rf"(?:(?:(?:std|core)::)?{module}::)?{trait}"
        if not block or not _outline(block, rf"\s*impl {standard} for {owner}\s*\{{"):
            return None
        methods = [
            u
            for u in self.by_name.get(f"{owner}::{name}", ())
            if u.path == block.path
            and block.start_line < u.start_line <= u.end_line < block.end_line
        ]
        return methods[0] if len(methods) == 1 and _function(methods[0]) else None

    def calls(self, caller: CodeUnit) -> list[CodeUnit]:
        code = _function(caller)
        head, _, body = code.partition("{")
        if re.search(r"\w!\s*[(\[{]", body):
            return []
        callees: list[CodeUnit] = []
        seen = set()
        for match in islice(_CALL.finditer(body), 12):
            name = match[1]
            if name in seen or body[: match.start()].rstrip().endswith(("::", ".")):
                continue
            seen.add(name)
            u = self.one(name, caller.path)
            if (
                u
                and u is not caller
                and _function(u)
                and not re.search(rf"\b{name}\b(?!\()", head + " " + body[: match.start()])
                and (u.end_line < caller.start_line or u.start_line > caller.end_line)
            ):
                callees.append(u)
        return callees


def _forwarded(pool: _Pool, entry: CodeUnit, owner: str) -> list[CodeUnit]:
    # A single qualified call can delegate to a trait implementation in another file.
    body = _function(entry).partition("{")[2]
    call = re.fullmatch(rf"\s*(?:Self|{owner})::(\w+)\([^(){{}}]*\)\s*\}}", body)
    if (
        not call
        or not (target := pool.one(f"{owner}::{call[1]}"))
        or target is entry
        or not _function(target)
        or pool.conflicts(owner, call[1], target)
    ):
        return []
    # Two branches can wrap the same validator with different arguments.
    direct = pool.calls(target)
    paths: dict[str, list[tuple[CodeUnit, CodeUnit]]] = defaultdict(list)
    for step in direct:
        for child in pool.calls(step):
            paths[child.unit_id].append((step, child))
    common = [pairs[0] for pairs in paths.values() if len(pairs) > 1]
    if len(common) == 1:
        return [entry, target, *common[0]]
    return [entry, target, *(direct if len(direct) == 1 else [])]


def _scope_matches(modules: list[str], unit: CodeUnit) -> bool:
    if not modules:
        return True
    # Only a workspace member has a known external crate name. Module
    # components are still significant for a root crate and crate:: paths.
    package, *path = module_scope_rust(unit.path).split("::")
    return (
        modules[0] not in {"self", "super"}
        and (package == "crate" or modules[0] in {package, "crate"})
        and modules[1:] == path
    )


def _call_subject(query: str) -> str:
    # Describing a call in the setup and asking what it returns are both
    # distinct from asking for its callers. Keep other requests intact.
    parts = re.split(r"(?<=[.?!])\s+", query)
    for i, part in enumerate(parts):
        if part.endswith(".") and not re.search(
            r"\b(?:show|identify|list|give|name|trace|describe|explain|which|who)\b", part, re.I
        ):
            parts[i] = re.sub(r"\bcall (?=\w+(?:::|\(| with\b))", "", part)
        elif re.match(r"what (?:does|will|would)\b", part, re.I):
            parts[i] = re.sub(
                r"\bcall to (?=(?:\w+::)+\w+\([^()]*\) (?:return|do|yield|produce)\b)", "", part
            )
    return " ".join(parts)


def _delegate(pool: _Pool, caller: CodeUnit) -> CodeUnit | None:
    head, _, body = _function(caller).partition("{")
    call = re.fullmatch(r"\s*([a-z_]\w*)\([^(){}]*\)\s*}", body)
    if not call or re.search(rf"\b{call[1]}\b", head):
        return None
    target = pool.one(call[1], caller.path)
    if (
        not target
        or not (target.end_line < caller.start_line or target.start_line > caller.end_line)
        or not _function(target, leaf=True)
    ):
        return None
    return target


def _unique_name(hits: list[CodeUnit], entry: CodeUnit, name: str) -> bool:
    return not any(
        u is not entry and u.path.endswith(".rs") and unnumbered(u.symbol).endswith("::" + name)
        for u in hits
    )


def _module_functions(hits: list[CodeUnit], prose: str) -> list[CodeUnit]:
    paths = list(dict.fromkeys(_FREE.findall(prose)))
    if (
        not 1 <= len(paths) <= 2
        or len({p.rpartition("::")[0] for p in paths}) != 1
        or re.search(r"::|\b\w+\s*\(|!\s*[\[({]", _FREE.sub("#", prose))
    ):
        return []
    # Keep both leading calls when the question compares their behavior.
    first = hits[0]
    pool = _Pool(first, hits)
    entries = hits[: len(paths)]
    for path in paths:
        *modules, name = path.split("::")
        entry = pool.one(name)
        if (
            not entry
            or entry.path != first.path
            or entry not in entries
            or not _scope_matches(modules, entry)
            or not _function(entry)
            or not _unique_name(hits, entry, name)
        ):
            return []
    selected = {u.unit_id: u for u in entries}
    for entry in entries:
        if target := _delegate(pool, entry):
            selected.setdefault(target.unit_id, target)
    return list(selected.values()) if len(selected) > len(entries) else []


def _fluent_methods(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], query: str, prose: str
) -> RustSelection | None:
    from server.code.app.answer_excerpts import called_names

    first = ranked[0]
    owner = first.symbol.rpartition("::")[2]
    if (
        not re.fullmatch(r"[A-Z]\w*", owner)
        or not (actual := called_names(prose))
        or re.search(r"\.\s*\w+\s*\(|!\s*[({\[]|::\s*<", prose)
        or not re.match(rf"(?:pub )?struct {owner}(?:<'\w+>)?\s*{{", _source(first))
    ):
        return None
    paths = set(re.findall(r"(?<![\w.:])(?:[a-z_]\w*::)+\w+\b", prose))
    if len(paths) != 1:
        return None
    path = paths.pop()
    *modules, typ = path.split("::")
    if typ != owner or not _scope_matches(modules, first):
        return None
    hits = ranked + duplicates
    pool = _Pool(first, hits)
    if (
        first is not pool.one(owner)
        or not _unique_name(hits, first, owner)
        or not (block := pool.one(f"{owner}::impl"))
        or block.path != first.path
        or not (outline := _outline(block, rf"\s*impl(?:<'\w+>)?\s+{owner}(?:<'\w+>)?\s*{{"))
    ):
        return None
    words = set(re.findall(r"\b\w+\b", prose))
    names = words.intersection(re.findall(r"\bfn\s+(\w+)\b", outline))
    if not 2 <= len(names) <= 4 or not actual.issubset(names):
        return None
    members = []
    readers = 0
    for unit in hits:
        if not unit.path.endswith(".rs"):
            continue
        scope, _, name = unnumbered(unit.symbol).rpartition("::")
        if name not in names or scope.rpartition("::")[2] not in words:
            continue
        if unit.via != "both" or unit is not pool.member(block, owner, name):
            return None
        head = _function(unit).partition("{")[0]
        if re.search(r"\(&self\)\s*->", head):
            readers += 1
        elif not re.search(rf"\(&mut self,.*\)\s*->\s*&mut (?:Self|{owner}(?:<\w+>)?)\s*$", head):
            return None
        members.append(unit)
    if len(members) != len(names) or readers != 1:
        return None
    # A crate qualifier alone cannot name a macro or function of the same name.
    subject = re.sub(rf"\b{path}\b", owner, query)
    return _selection(ranked, duplicates, members, query=_call_subject(subject))


def _receiver_word(receiver: str) -> str:
    # The index spells the type as it appears in the impl header.
    if re.fullmatch(r"\[\w+\]", receiver):
        return "slice"
    if re.fullmatch(r"\[\w+;\s*\w+\]", receiver):
        return "array"
    if receiver.startswith("(") and receiver.endswith(")") and "," in receiver:
        return "tuple"
    return receiver


def _general_impl(receiver: str, trait: str, outline: str) -> bool:
    # A category word cannot choose a concrete element type, array length
    # or a tuple that requires two elements to have the same type.
    if not receiver.startswith(("[", "(")):
        return True
    header = " ".join(outline.partition("{")[0].split())
    match = re.fullmatch(
        rf"impl<([\w :,]+)> {trait} for {re.escape(receiver)}(?: where ([\w :,]+))?", header
    )
    if not match:
        return False
    fields, _, length = receiver[1:-1].partition(";")
    elements = [item.strip() for item in fields.rstrip(",").split(",")]
    length = length.strip()
    if len(elements) != len(set(elements)) or length in elements:
        return False
    # The trait itself can be required of an element. Other bounds may
    # exclude the values in the question, even on a generic impl.
    types = []
    for parameter in match[1].rstrip(",").split(","):
        parameter = parameter.strip()
        if length and re.fullmatch(rf"const {re.escape(length)} *: *usize", parameter):
            length = ""
            continue
        declared = re.fullmatch(rf"([A-Z]\w*)(?: *: *{trait})?", parameter)
        if not declared:
            return False
        types.append(declared[1])
    if length or sorted(types) != sorted(elements):
        return False
    if match[2]:
        for clause in match[2].rstrip(",").split(","):
            bound = re.fullmatch(rf"(\w+) *: *{trait}", clause.strip())
            if not bound or bound[1] not in elements:
                return False
    return True


def _trait_pair(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], prose: str, trait: str, name: str
) -> RustSelection | None:
    from server.code.app.answer_excerpts import asks_for_named_callers, called_names
    from server.code.app.search.function_question import asks_for_wrapper

    first, entry = ranked[:2]
    if (
        not (source := _outline(first, rf"\s*(?:pub )?trait {trait}\s*{{"))
        or not re.search(rf"\bfn\s+{name}\b", source)
        or re.search(r"!\s*[({\[]|::\s*<", prose)
        or asks_for_named_callers(prose, name)
        or asks_for_wrapper(prose, name)
        or not first.start_line < entry.start_line <= entry.end_line < first.end_line
        or entry.path != first.path
        or any(
            parts[-2:] != (trait, name) and parts != (trait,)
            for parts in spelled_names(prose, 3)[0]
        )
    ):
        return None
    hits = ranked + duplicates
    pool = _Pool(first, hits)
    if (
        first is not pool.one(trait)
        or entry is not pool.one(f"{trait}::{name}")
        or not _unique_calls(prose, [(trait, name)], hits)
        or not (helper := _delegate(pool, entry))
    ):
        return None
    # Bare mentions of required methods can describe the example's trait
    # implementation. Keep explicit calls and other named receivers in place.
    words = set(re.findall(r"\b\w+\b", prose))
    declarations = set(re.findall(r"\bfn\s+(\w+)[^;{}]*;", source))
    required = words.intersection(declarations)
    requested = set(re.findall(r"\b\w+\b", _requests(prose)))
    if len(required) > 1 or required.intersection(called_names(prose) | requested):
        return None
    # A specialization may inherit the default and have no method hit.
    receivers = set()
    for unit in hits:
        if not unit.path.endswith(".rs"):
            continue
        scope, _, member = unnumbered(unit.symbol).rpartition("::")
        owner = scope.rpartition("::")[2]
        if unit.kind == "function":
            # A required method can be the only hit for another receiver
            # that inherits the default, even without an outline.
            if member != name and member not in declarations:
                continue
        elif unit.kind != "class_skeleton" or member != f"impl {trait}":
            continue
        if owner != trait and _receiver_word(owner) in words:
            receivers.add(owner)
    if len(receivers) != 1:
        return None
    owner = receivers.pop()
    # A tuple impl binds a fixed arity. A concrete tuple or size in
    # the example needs stronger evidence than a shared category word.
    if _receiver_word(owner) == "tuple" and re.search(
        r"\([^)]*,|\d|[- ]tuple\b(?!\s*[?.!])|\b(?:pair|triple|single|double|two|three)\b",
        prose,
        re.I,
    ):
        return None
    header = rf"\s*impl(?:<[\w :,]+>)?\s+{trait}\s+for\s+{re.escape(owner)}\s*(?:where\b|{{)"
    if (
        not (block := pool.one(f"{owner}::impl {trait}"))
        or not (outline := _outline(block, header))
        or not _general_impl(owner, trait, outline)
        or not re.search(rf"\bfn\s+{name}\b", outline)
        or block.path != first.path
        or not (method := pool.member(block, owner, name))
        or not _unique_name(hits, method, f"{owner}::{name}")
        or not _function(method)
    ):
        return None
    subject = re.sub(rf"\b{trait}::{name}\b", trait, prose)
    if required:
        subject = re.sub(rf"\b{required.pop()}\b", "#", subject)
    return _selection(ranked, duplicates, [entry, helper, method], query=subject)


def _fields(pool: _Pool, entry: CodeUnit, owner: str, name: str, prose: str) -> list[CodeUnit]:
    calls = list(dict.fromkeys(_METHOD.findall(prose)))
    if (
        len(calls) != 2
        or calls[0][0] != calls[1][0]
        or calls[0][1] != name
        or not re.search(rf"\b{owner}\b", prose)
        or not (shape := pool.one(owner, entry.path))
        or shape.kind != "class_skeleton"
    ):
        return []
    other = calls[1][1]
    # A mention of the leading type need not describe the receiver.
    # A conflicting annotation matters even when its method missed the pool.
    receiver = calls[0][0]
    annotated = re.findall(rf"\b{receiver}\s*:\s*(?:&(?:mut )?)?(?:\w+::)*([A-Z]\w*)\b", prose)
    if set(annotated) - {owner}:
        return []
    owners = re.findall(rf"\b((?:\w+::)+){owner}\b", prose)
    if any(not _scope_matches(prefix.split("::")[:-1], shape) for prefix in owners):
        return []
    traits = set(re.findall(rf"\b([A-Z]\w*)::{other}\(", _function(entry)))
    source = _source(shape)
    if (
        len(traits) != 1
        or f"{owner}::{other}" in pool.by_name
        or not re.fullmatch(rf"(?:pub )?struct {owner}\s*\{{[^{{}}/]*\}}", source)
    ):
        return []
    # A derived method can apply the same trait to each field. Preserve
    # the ranking between implementations if the group exceeds the budget.
    fields = re.findall(r"(?m)^\s*(?:pub )?\w+:\s*([A-Z]\w*)\s*,", source)
    trait = traits.pop()
    # The type can implement the trait by hand and ignore some fields,
    # even when only its impl block made the pool.
    if f"{owner}::impl {trait}" in pool.by_name or pool.conflicts(owner, other):
        return []
    found = [m for field in dict.fromkeys(fields) if (m := pool.trait(field, trait, other))]
    return [entry, *sorted(found, key=lambda u: -u.score)] if 1 <= len(found) <= 2 else []


def _displays(
    pool: _Pool, first: CodeUnit, calls: list[tuple[str, str]], *, direct: bool
) -> list[CodeUnit]:
    if not 1 <= len(calls) <= 2:
        return []
    selected: list[CodeUnit] = []
    for owner, name in calls:
        entry = pool.one(f"{owner}::{name}")
        value = rf"(?:Self|{owner})"
        # A direct dot call formats the returned type itself. A description
        # of formatting the parsed value can refer to a successful result.
        returned = (
            value
            if direct
            else (rf"(?:{value}|Option<\s*{value}\s*>|Result<\s*{value}(?:\s*,\s*[\w:]+)?\s*>)")
        )
        if (
            not entry
            or (not selected and first is not entry and first is not pool.one(owner))
            or f"{owner}::to_string" in pool.by_name
            or pool.conflicts(owner, "to_string")
            or not re.search(
                rf"\)\s*->\s*{returned}\s*$",
                _function(entry).partition("{")[0],
            )
            or not (method := pool.trait(owner, "Display", "fmt"))
        ):
            return []
        selected.append(method)
    return selected


def _unique_calls(prose: str, calls: list[tuple[str, str]], hits: list[CodeUnit]) -> bool:
    # A crate-local pool cannot choose between two identically spelled
    # entry points. Check qualifiers and all hits before narrowing to a crate.
    if len(calls) > 2:
        return False
    if calls:
        qualified = set(re.findall(r"\b(?:\w+::)*[A-Z]\w*::[a-z_]\w*\b", prose))
        if len(qualified) != len(calls):
            return False
    else:
        # The dot call takes its receiver type from the first method.
        # Its owner must be unique across the workspace too.
        parts = hits[0].symbol.split("::")[-2:]
        if len(parts) != 2 or not _unique_name(hits, hits[0], parts[1]):
            return False
        qualified = {"::".join(parts)}
    for path in qualified:
        *modules, typ, name = path.split("::")
        suffix = f"::{typ}::{name}"
        entries = [
            u for u in hits if u.path.endswith(".rs") and unnumbered(u.symbol).endswith(suffix)
        ]
        if len(entries) != 1:
            return False
        # The declaration can be in another module, including an inline
        # module in the same file. A short owner cannot disambiguate them.
        owners = [
            u
            for u in hits
            if u.kind == "class_skeleton"
            and u.path.endswith(".rs")
            and unnumbered(u.symbol).endswith(f"::{typ}")
        ]
        if owners and (len(owners) > 1 or not _Pool(entries[0], owners).one(typ)):
            return False
        if not _scope_matches(modules, (owners or entries)[0]):
            return False
    return True


def _trait_pool(first: CodeUnit, hits: list[CodeUnit], trait: str) -> _Pool | None:
    """A long trait can have several ranked outlines, each with the same header."""
    if first.symbol != f"{module_scope_rust(first.path)}::{trait}":
        return None
    parts = [
        u for u in hits if u.path.endswith(".rs") and unnumbered(u.symbol).endswith("::" + trait)
    ]
    marker = continuation_prefix("//")
    end = 0
    declaration = ""
    members: set[str] = set()
    for u in sorted(parts, key=lambda part: part.start_line):
        if (
            u.path != first.path
            or u.symbol != first.symbol
            or u.start_line <= end
            or u.end_line < u.start_line
            or not (source := _outline(u, ""))
        ):
            return None
        # Conditional declarations can disagree even if only one method
        # body was retrieved. Check every signature retained by the outlines.
        for member in re.findall(r"(?m)^\s*(?:unsafe )?fn\s+(?:r#)?(\w+)\b", source):
            if member in members:
                return None
            members.add(member)
        if u.body.startswith(marker):
            header = u.body.removeprefix(marker).partition("\n")[0]
        elif end:
            return None
        else:
            header = source.lstrip().partition("\n")[0]
        header = header.strip()
        if (declaration and header != declaration) or not re.fullmatch(
            rf"(?:pub )?trait {trait}\s*{{", header
        ):
            return None
        declaration = header
        end = u.end_line
    return _Pool(first, [u for u in hits if u is first or u.symbol != first.symbol])


@dataclass(frozen=True, slots=True)
class _Adapter:
    owner: str
    path: str
    arity: int


def _adapter_type(code: str, pool: _Pool, trait: str) -> _Adapter | None:
    # A factory taking self by value ties the next receiver to its return type.
    head = code.partition("{")[0]
    match = re.search(
        r"\(self(?:,[^()]*)?\)\s*->\s*([A-Z]\w*)<Self((?:,\s*[A-Z]\w*)*)>"
        r"\s*(?:where\s+Self:\s*Sized,?\s*)?$",
        head,
    )
    if not match or not (shape := pool.one(match[1])) or shape.kind != "class_skeleton":
        return None
    # The implementation can require the same trait of every type argument.
    # The factory proves that for Self, and for its own bounded parameters.
    extra = [p.strip() for p in match[2].split(",")[1:]]
    generics = re.search(r"\bfn\s+\w+<([^<>]+)>", head)
    if extra:
        if not generics:
            return None
        bounds = [p.strip() for p in generics[1].split(",")]
        if len(bounds) != len(extra) or any(
            not re.fullmatch(rf"{name}\s*:\s*{trait}", bound)
            for name, bound in zip(extra, bounds, strict=True)
        ):
            return None
    elif generics:
        return None
    params = re.fullmatch(rf"(?:pub )?struct {match[1]}<([\w, ]+)>\s*{{[^{{}}]*}}", _source(shape))
    if not params or params[1].count(",") != match[2].count(","):
        return None
    return _Adapter(match[1], shape.path, params[1].count(",") + 1)


def _complete_impl(block: CodeUnit) -> bool:
    # The marker replaces everything after the first line of a method,
    # including its closing brace. A one-line method keeps both braces.
    source = _ELIDED_METHOD.sub("\n", block.body)
    if re.search(r'\b[bc]?r#*"|/\*', source) or re.search(r"\br#\w", block.body):
        return False
    return _one_block(_INERT.sub(" ", source).rstrip(), implementation=True)


def _adapter_impl(pool: _Pool, shape: _Adapter, trait: str, bound: str) -> CodeUnit | None:
    owner = shape.owner
    key = f"{owner}::impl" + (f" {trait}" if trait else "")
    block = pool.one(key)
    if not block or block.path != shape.path or not (outline := _outline(block, r"\s*impl<")):
        return None
    prefix = r"(?:\w+::)*" if trait != bound else ""
    role = rf"{prefix}{trait} for " if trait else ""
    header = " ".join(outline.partition("{")[0].split())
    match = re.fullmatch(
        rf"impl<([\w, :+]+)> {role}{owner}<([\w, ]+)>(?: where ([\w, :+]+))?", header
    )
    if not match or not _complete_impl(block):
        return None
    # A specialized impl, or an extra bound on its parameters, can select a
    # different method for the concrete values supplied in the question.
    args = [arg.strip() for arg in match[2].split(",")]
    declared = [arg.strip() for arg in match[1].split(",")]
    bound_pattern = rf": *{bound}(?: *\+ *Sized)?"
    if len(args) != shape.arity or len(args) != len(declared) or len(set(args)) != len(args):
        return None
    for arg, param in zip(args, declared, strict=True):
        if not arg.isidentifier() or not re.fullmatch(rf"{arg}(?:{bound_pattern})?", param):
            return None
    if match[3]:
        for clause in match[3].rstrip(",").split(","):
            bound_name = re.fullmatch(rf"(\w+){bound_pattern}", clause.strip())
            if not bound_name or bound_name[1] not in args:
                return None
    return block


def _adapter_member(
    pool: _Pool, shape: _Adapter, trait: str, parts: tuple[str, ...], default: CodeUnit | None
) -> CodeUnit | None:
    owner = shape.owner
    name = parts[-1]
    # A bare method can be inherent or inherit the calling trait's default.
    roles = (parts[0],) if len(parts) == 2 else ("", trait)
    for role in roles:
        block = _adapter_impl(pool, shape, role, trait)
        if not block:
            # A partial inherent impl could hide a method that takes precedence.
            if not role and f"{owner}::impl" in pool.by_name:
                return None
            continue
        code = _INERT.sub(" ", block.body)
        if header := re.search(rf"\bfn\s+{name}\b", code):
            # Another method may require a feature without affecting this one.
            preceding = re.split(r"\bfn\b", code[: header.start()])[-1]
            if re.search(r"#\s*\[\s*cfg(?:_attr)?\b", preceding):
                return None
            return pool.member(block, owner, name)
        if (
            role == trait
            and f"{owner}::{name}" not in pool.by_name
            and not pool.conflicts(owner, name)
        ):
            return default
    return None


def _factory_scope(modules: list[str], entry: CodeUnit, trait: str) -> bool:
    if _scope_matches(modules, entry):
        return True
    # A public export may omit the internal module. Require the factory's
    # own example to import that spelling from the crate root.
    if (
        len(modules) != 1
        or modules[0] in {"crate", "self", "super"}
        or module_scope_rust(entry.path).partition("::")[0] not in {"crate", modules[0]}
    ):
        return False
    docs = entry.body.removesuffix("\n").split("\n")[: -(entry.end_line - entry.start_line + 1)]
    for line in docs:
        match = re.fullmatch(rf"/// use {modules[0]}::(\w+|\{{[\w, ]+\}});", line.strip())
        if match and trait in (s.strip() for s in match[1].strip("{}").split(",")):
            return True
    return False


def _other_receiver(
    hits: list[CodeUnit], prose: str, receivers: dict[str, str], traits: set[str]
) -> bool:
    # A consuming method can change the receiver. Check each explicit
    # receiver against the method in that sentence, even for an unranked type.
    for clause in re.split(r"(?<=[.?!;])\s+", prose):
        # A different named type can appear without a preposition or any
        # ranked hit. Exclude sentence starts and the types we just resolved.
        capitals = set(re.findall(r"\b[A-Z]\w*\b", clause.partition(" ")[2]))
        if capitals - traits - set(receivers.values()) - {"I"}:
            return True
        explicit = re.findall(
            r"(?i:\b(?:on|for|receiver is) (?:(?:a|an|the|another|my|our|this|that) )?)"
            r"(?:&\s*(?:'\w+\s+)?(?:mut\s+)?)?(?:\w+::)*(\w+)\b",
            clause,
        )
        if not explicit:
            continue
        owners = {
            owner for method, owner in receivers.items() if re.search(rf"\b{method}\b", clause)
        }
        if len(owners) != 1:
            return True
        owner = owners.pop()
        if any(word not in {owner, owner.lower()} for word in explicit):
            return True
    candidates = set(re.findall(r"\b\w+\b", prose)) - traits - set(receivers.values())
    # A type may inherit the requested method. Any one of its other
    # methods can be the only ranked evidence of that receiver.
    for unit in hits:
        if not unit.path.endswith(".rs"):
            continue
        scope, _, member = unnumbered(unit.symbol).rpartition("::")
        if member in candidates and _outline(
            unit, r"\s*(?:pub(?:\(\w+\))? )?(?:struct|enum|union)\b"
        ):
            return True
        other = scope.rpartition("::")[2]
        if other in candidates and (
            (unit.kind == "function" and other[:1].isupper())
            or (unit.kind == "class_skeleton" and member.startswith("impl"))
        ):
            return True
    return False


def _adapters(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], prose: str
) -> RustSelection | None:
    from server.code.app.answer_excerpts import called_names

    # A relative path can lose its qualifier when scanned. An inner
    # call supplies an argument, not a method on the returned adapter.
    if re.search(r"\b(?:self|Self|super)\s*::|\([^()]*\(|(?<!:):(?!:)", prose):
        return None
    names, _ = spelled_names(prose, _FIRST_PAGE + 1)
    if (
        not 2 <= len(names) <= _FIRST_PAGE
        or len(names[0]) < 2
        or any(len(p) > 2 for p in names[1:])
        or re.search(r"\.\s*\w+\s*\(|!\s*[({\[]|::\s*<|->", prose)
        or called_names(prose).difference(p[-1] for p in names)
    ):
        return None
    first = ranked[0]
    *modules, trait, name = names[0]
    hits = ranked + duplicates
    if (
        not re.fullmatch(r"[A-Z]\w*", trait)
        or not (pool := _trait_pool(first, hits, trait))
        or not (entry := pool.one(f"{trait}::{name}", first.path))
        or entry.via != "both"
        or not _unique_name(hits, entry, f"{trait}::{name}")
        or not (shape := _adapter_type(_function(entry, leaf=True, receiver=True), pool, trait))
        or not _factory_scope(modules, entry, trait)
    ):
        return None
    selected = {entry.unit_id} if entry in ranked[:_FIRST_PAGE] else set()
    receivers = {}
    traits = {trait}
    for i, parts in enumerate(names[1:], 1):
        # A qualified call supplies its own receiver as the first argument.
        # The factory's return type cannot establish that binding.
        if len(parts) == 2 and re.search(rf"::\s*{re.escape(parts[-1])}\s*\(", prose):
            return None
        # A trait qualifies the method, but does not fix the receiver.
        if len(parts) == 2:
            traits.add(parts[0])
        if parts[-1] in receivers:
            return None
        receivers[parts[-1]] = shape.owner
        default = pool.one(f"{trait}::{parts[-1]}", first.path)
        method = _adapter_member(pool, shape, trait, parts, default)
        if (
            not method
            or method.via != "both"
            or not (code := _function(method, leaf=True, receiver=True))
        ):
            return None
        selected.add(method.unit_id)
        if (
            default
            and default is not method
            and default in ranked[:_FIRST_PAGE]
            and len(parts) == 1
        ):
            if not _function(default, leaf=True, receiver=True):
                return None
            selected.add(default.unit_id)
        # A method that consumes the adapter can change the receiver again.
        if i + 1 < len(names) and re.search(r"\(\s*(?:mut )?self\b", code.partition("{")[0]):
            if not (next_shape := _adapter_type(code, pool, trait)):
                return None
            shape = next_shape
    if _other_receiver(hits, prose, receivers, traits):
        return None
    members = [u for u in ranked if u.unit_id in selected]
    if len(selected) < 2 or len(members) != len(selected):
        return None
    return _selection(ranked, duplicates, members, query=_call_subject(prose))


_VECTOR = r"(?:vec! *\[[\w, .+-]*\]|Vec::new\(\))"
_TUPLE = re.compile(rf"\blet mut ([a-z_]\w*) *= *\( *((?:{_VECTOR} *, *)+{_VECTOR}) *,? *\) *;")
_MAPPED = re.compile(
    rf"(?<![\w.])([a-z_]\w*)\.([a-z_]\w*)\( *(?:{_VECTOR}|[a-z_]\w*)\.into_iter\(\)\.map\( *"
    r"(?:move )?\|([a-z_]\w*)\| *\3\.([a-z_]\w*)\([^(){};:]*\) *\) *\)"
)
_TRAIT_PATH = re.compile(r"(?<![\w.:])(?:[a-z_]\w*::)+[A-Z]\w*\b")


def _declares(block: CodeUnit, outline: str, name: str) -> bool:
    return (
        _complete_impl(block)
        and not re.search(r"#\s*\[\s*cfg(?:_attr)?\b", outline)
        and len(re.findall(rf"\bfn\s+{name}\b", outline)) == 1
    )


def _tuple_consumer(
    pool: _Pool, hits: list[CodeUnit], name: str, arity: int, item: str, count: int
) -> CodeUnit | None:
    # Different impls can spell the same tuple with different parameter names.
    blocks = []
    methods = []
    for u in hits:
        scope, _, member = unnumbered(u.symbol).rpartition("::")
        if not u.path.endswith(".rs") or "::(" not in scope:
            continue
        owner = "(" + scope.partition("::(")[2]
        # A simple tuple of a different arity cannot receive this call.
        if re.fullmatch(r"\([\w, ]+\)", owner) and owner[1:-1].rstrip(", ").count(",") + 1 != arity:
            continue
        if member == name:
            methods.append(u)
        elif member.startswith("impl "):
            if u.elided or len(u.body) > MAX_BODY_CHARS:
                return None
            if re.search(rf"\bfn\s+{name}\b", u.body):
                blocks.append((owner, member, u))
    if len(blocks) != 1 or len(methods) != 1:
        return None
    owner, role, block = blocks[0]
    method = methods[0]
    if (
        method.via != "both"
        or pool.one(f"{owner}::{role}") is not block
        or pool.member(block, owner, name) is not method
        or not (outline := _outline(block, r"\s*impl<"))
        or not _declares(block, outline, name)
    ):
        return None
    header = " ".join(outline.partition("{")[0].split())
    trait = role.removeprefix("impl ")
    impl = re.fullmatch(
        rf"impl<([\w, ]+)> {re.escape(trait)}<({item}<([\w, ]+)>)> for {re.escape(owner)}"
        r"(?: where (.+))?",
        header,
    )
    if not impl:
        return None
    # Independent parameters must cover both the receiver and the whole
    # mapped item. Each destination is a vector, so it can implement Extend.
    fields = [v.strip() for v in owner[1:-1].rstrip(", ").split(",")]
    args = [v.strip() for v in impl[3].split(",")]
    declared = [v.strip() for v in impl[1].split(",")]
    if (
        len(fields) != arity
        or len(args) != count
        or len(set(declared)) != len(declared)
        or sorted(declared) != sorted(fields + args)
        or not all(v.isidentifier() for v in declared)
    ):
        return None
    if impl[4]:
        for clause in impl[4].rstrip(",").split(","):
            bound = re.fullmatch(r"(\w+) *: *Extend<(\w+)>", clause.strip())
            if not bound or bound[1] not in fields or bound[2] not in args:
                return None
    code = _function(method, leaf=True, receiver=True)
    head = " ".join(code.partition("{")[0].split())
    signature = (
        rf"fn {name}<(\w+)>\(&mut self, *\w+ *: *\1\) where "
        rf"\1 *: *IntoIterator<Item *= *{re.escape(impl[2])}>,?"
    )
    return method if re.fullmatch(signature, head) else None


def _item_conflict(pool: _Pool, item: str, mapper: CodeUnit, consumer: CodeUnit) -> bool:
    if item in pool.inline_types:
        return True
    # A private type is visible only in its own module and descendants.
    # Both methods must be able to name the same declaration.
    scopes = [module_scope_rust(u.path) + "::" for u in (mapper, consumer)]
    found = False
    for unit in pool.by_name.get(item, ()):
        if _outline(unit, rf"\s*(?:enum|struct|union|type)\s+{item}\b"):
            module = module_scope_rust(unit.path) + "::"
            visible = [scope.startswith(module) for scope in scopes]
            if not any(visible):
                continue
            if not all(visible):
                return True
        if found:
            return True
        found = True
    return False


def _mapped_tuple(
    ranked: list[CodeUnit], duplicates: list[CodeUnit], prose: str
) -> RustSelection | None:
    binding = _TUPLE.search(prose)
    if not binding or not (call := _MAPPED.search(prose, binding.end())) or call[1] != binding[1]:
        return None
    rest = prose[: binding.start()] + prose[binding.end() : call.start()] + prose[call.end() :]
    paths = _TRAIT_PATH.findall(rest)
    arity = len(re.findall(_VECTOR, binding[2]))
    fields = re.compile(rf"\b{call[1]}\.(\d+)\b")
    if (
        len(paths) != 1
        or set(fields.findall(rest)).difference(map(str, range(arity)))
        or re.search(r"\blet\b|[(){}:=!]|\.\w", _TRAIT_PATH.sub(" ", fields.sub(" ", rest)))
        or not re.search(rf"\b{call[1]}\b", _requests(rest))
        or "//" in prose
        or "/*" in prose
    ):
        return None
    *modules, trait = paths[0].split("::")
    hits = ranked + duplicates
    pool = _Pool(ranked[0], hits)
    if (
        not (block := pool.one(trait))
        or not _unique_name(hits, block, trait)
        or not (outline := _outline(block, rf"\s*(?:pub )?trait {trait}(?: *: *Sized)?\s*{{"))
        or not _declares(block, outline, call[4])
        or not (mapper := pool.member(block, trait, call[4]))
        or mapper not in ranked[:_FIRST_PAGE]
        or mapper.via != "both"
        or not _unique_name(hits, mapper, call[4])
        or not _factory_scope(modules, mapper, trait)
    ):
        return None
    # An inherent method takes precedence over a trait default. Its
    # declaration can rank even when its body missed the pool.
    for u in hits:
        if u.path.endswith(".rs") and unnumbered(u.symbol).endswith(("::impl", f"::impl {trait}")):
            if (
                u.elided
                or len(u.body) > MAX_BODY_CHARS
                or re.search(rf"\bfn\s+(?:r#)?{call[4]}\b", u.body)
            ):
                return None
    head = _function(mapper, leaf=True, receiver=True).partition("{")[0]
    signature = re.split(r"\bwhere\b", head, maxsplit=1)[0]
    result = re.search(r"\)\s*->\s*([A-Z]\w*)<([\w, ]+)>\s*$", signature)
    if not result:
        return None
    consumer = _tuple_consumer(pool, hits, call[2], arity, result[1], result[2].count(",") + 1)
    if not consumer or _item_conflict(pool, result[1], mapper, consumer):
        return None
    # The first hit is fixed. Keep a mapper already in the next slot
    # ahead of the consumer so a short page still shows the original call.
    pair = [mapper, consumer] if mapper in ranked[:2] else [consumer, mapper]
    return _selection(ranked, duplicates, pair)


def select_rust(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> RustSelection | None:
    if (
        not ranked
        or len(ranked) + len(duplicates) > 3 * _POOL
        or not (prose := _question(query))
        or any(u.namespace or not u.unit_id for u in duplicates)
    ):
        return None
    if "let mut " in prose and ".map(" in prose:
        if pair := _mapped_tuple(ranked, duplicates, prose):
            return pair
    first = ranked[0]
    calls = list(dict.fromkeys(_ASSOCIATED.findall(prose)))
    if (
        first.kind == "class_skeleton"
        and calls
        and (adapters := _adapters(ranked, duplicates, prose))
    ):
        return adapters
    if len(ranked) >= 2 and first.kind == "class_skeleton" and len(calls) == 1:
        if pair := _trait_pair(ranked, duplicates, prose, *calls[0]):
            return pair
    if not calls and not _METHOD.search(prose):
        if "::" not in prose:
            return None
        if first.kind == "class_skeleton":
            return _fluent_methods(ranked, duplicates, query, prose)
        selected = _module_functions(ranked + duplicates, prose)
        return _selection(ranked, duplicates, selected, query=_call_subject(query))
    # An example can supply the input to a different call. Do not trade
    # its implementation for helpers of the example.
    formatting = bool(re.search(r"\bto_string\(\)", prose))
    # Keep a placeholder so the preceding verb cannot inherit the call's parentheses.
    rest = _ASSOCIATED.sub("#", prose)
    if formatting:
        rest = re.sub(r"\bto_string\(\)", " ", rest)
    elif not calls:
        rest = _METHOD.sub(" ", rest)
    if re.search(r"::\s*<|\b\w+\s*(?:\(|!\s*[\[({])", rest):
        return None
    hits = ranked + duplicates
    if not _unique_calls(prose, calls, hits):
        return None
    pool = _Pool(first, hits)
    for typ, method_name in calls:
        if pool.conflicts(typ, method_name, pool.one(f"{typ}::{method_name}")):
            return None
    if formatting:
        # A conversion inside a factory's arguments describes the input.
        # Each formatter needs its own conversion on the result.
        factories = list(_ASSOCIATED.finditer(prose))
        if (
            _OTHER_FORMAT.search(query)
            or len(factories) != prose.count("to_string()")
            or not all(_OUTPUT.match(prose, m.end()) for m in factories)
        ):
            return None
        selected = _displays(pool, first, calls, direct=bool(re.search(r"\.\s*to_string\(", prose)))
    else:
        owner, _, name = first.symbol.rpartition("::")
        owner = owner.rpartition("::")[2]
        if (
            not re.fullmatch(r"[A-Z]\w*", owner)
            or first is not pool.one(f"{owner}::{name}")
            or (not calls and pool.conflicts(owner, name, first))
            or not _function(first)
        ):
            return None
        if calls == [(owner, name)]:
            selected = _forwarded(pool, first, owner)
        else:
            selected = _fields(pool, first, owner, name, prose)
    return _selection(ranked, duplicates, selected, formatting=formatting)


def _selection(
    ranked: list[CodeUnit],
    duplicates: list[CodeUnit],
    selected: list[CodeUnit],
    *,
    formatting: bool = False,
    query: str = "",
) -> RustSelection | None:
    hits = ranked + duplicates
    if not selected or len({u.unit_id for u in hits}) != len(hits):
        return None
    # Only an implicit formatter can replace the hit in a shared (path,
    # symbol) slot. A refill could expose both, so keep its order intact.
    slots = {(u.path, u.symbol): i for i, u in enumerate(ranked)}
    indices = []
    trial = ranked.copy()
    for u in selected:
        i = slots.get((u.path, u.symbol))
        if i is None or i >= _POOL_KEEP:
            return None
        if trial[i] is not u:
            # A definition resolved by the query can occupy either leading slot.
            if not formatting or i < 2 or len(ranked) < _POOL_KEEP:
                return None
            trial[i] = u.model_copy(update={"score": ranked[i].score})
        indices.append(i)
    kept = duplicates
    if formatting:
        kept = [u for u in duplicates if slots.get((u.path, u.symbol)) not in indices]
    return RustSelection(trial, tuple(indices), kept, query)
