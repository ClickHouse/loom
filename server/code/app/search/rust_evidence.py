"""Keep a Rust call with the implementations already in the retrieval pool."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation, is_generated_file
from server.code.app.search.state import _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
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


def _function(unit: CodeUnit, *, leaf: bool = False) -> str:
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
        or not _one_block(code)
        or re.search(r"""["']""", code[match.end() :])
        # Only a leaf can contain local items. We never follow its calls.
        or (not leaf and re.search(r"\b(?:fn|use|mod)\b", code[match.end() :]))
    ):
        return ""
    return code


def _one_block(code: str) -> bool:
    depth = 0
    for token in re.finditer(r"[{}]", code):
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
            parts[i] = re.sub(r"\bcall (?=\w+(?:::|\())", "", part)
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
    first = ranked[0]
    calls = list(dict.fromkeys(_ASSOCIATED.findall(prose)))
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
