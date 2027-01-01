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
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_ASSOCIATED = re.compile(r"\b([A-Z]\w*)::([a-z_]\w*)\b")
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
    request = " ".join(s for s in re.split(r"(?<=[.?!])\s+", prose) if s.endswith("?"))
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


def _function(unit: CodeUnit) -> str:
    if unit.kind != "function" or not (source := _source(unit)):
        return ""
    # Raw strings, block comments and nested declarations need a full parse.
    if re.search(r'\br#*"|/\*', source):
        return ""
    code = _INERT.sub(" ", source)
    # A formatter commonly takes Formatter<'_>. Remove lifetime markers
    # only in type arguments, leaving malformed character literals visible.
    code = re.sub(r"(?<=<)'(\w+)(?=\s*[,>])", r"\1", code)
    match = re.match(r"(?:pub(?:\(crate\))?\s+)?fn\s+(\w+)\(", code)
    if (
        not match
        or not unit.symbol.endswith("::" + match[1])
        or not code.endswith("}")
        or code.count("{") != code.count("}")
        or re.search(r"""["']|\b(?:fn|use|mod)\b""", code[match.end() :])
    ):
        return ""
    return code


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

    def conflicts(self, owner: str, name: str, method: CodeUnit | None = None) -> bool:
        # The extractor stores the last component of an impl receiver.
        # Its outline can identify a different type, or a competing method
        # that did not rank alongside the body.
        prefix = f"{owner}::impl"
        for key, blocks in self.by_name.items():
            if key != prefix and not key.startswith(prefix + " "):
                continue
            for block in blocks:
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

    def trait(self, owner: str, trait: str, name: str) -> CodeUnit | None:
        # The method symbol alone cannot distinguish two traits defining fmt.
        block = self.one(f"{owner}::impl {trait}")
        module = "fmt" if trait == "Display" else "cmp"
        standard = rf"(?:(?:(?:std|core)::)?{module}::)?{trait}"
        if (
            not block
            or block.kind != "class_skeleton"
            or block.elided
            or block.granularity != "unit"
            or block.start_line < 1
            or len(block.body) > MAX_BODY_CHARS
            or not re.match(rf"\s*impl {standard} for {owner}\s*\{{", block.body)
        ):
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
        if len(parts) != 2 or any(
            u is not hits[0]
            and u.path.endswith(".rs")
            and unnumbered(u.symbol).endswith("::" + parts[1])
            for u in hits
        ):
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
    if not calls and not _METHOD.search(prose):
        return None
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
    return RustSelection(trial, tuple(indices), kept)
