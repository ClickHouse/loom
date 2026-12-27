"""Trace a Rust clone's freshly allocated bytes to the field released by Drop."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import location_request
from loom.file_rust import _code, _may_exit, _steps
from loom.file_selection import _locations
from loom.file_stage_links import (
    ModuleLoader,
    _items,
    _Module,
    _parser,
    _text,
    _verified,
    rust_package,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration


class CopySite(NamedTuple):
    path: str
    owners: frozenset[str]
    text: frozenset[str]
    conditional: bool


_BUFFER = r"(?:an? |another |its own )?(?:fresh |new |separate )?(?:memory|buffer|storage)"
_CONTENT = r"(?:its |the )?(?:contents|data|bytes)"
_INDEPENDENT = (
    r"(?: so (?:that )?dropping (?:one|either)(?: copy| value)? "
    r"(?:keeps|leaves) the other (?:alive|valid|unchanged|intact))?"
)
_CLONE = (
    r"(?:cloning|a clone of) (?:an? |the )?(?:(long|large|heap-allocated) )?"
    r"([a-zA-Z]+(?: [a-z]+)?)"
)
_LOCATION = re.compile(
    rf"[Ww]here does {_CLONE} allocate {_BUFFER} and copy {_CONTENT}{_INDEPENDENT}"
)
_METHOD = re.compile(
    rf"(?:[Ww]hich|[Ww]hat) (?:method|function|code) allocates {_BUFFER} "
    rf"and copies {_CONTENT} (?:when|for) {_CLONE}{_INDEPENDENT}"
)


def needs_copy(query: str, catalog: FileCatalog) -> bool:
    """A module name in the receiver's description cannot identify the buffer owner."""
    return bool(
        len(query) <= 256
        and catalog.extension in ("", ".rs")
        and "clon" in query.lower()
        and re.search(r"\bclon(?:ing|e)\b", query, re.I)
        and re.search(r"\b(?:(?:de|re)?allocat\w*|cop(?:y|ying|ies)|dropping)\b", query, re.I)
        and any(m.path.endswith(".rs") for m in catalog._modules)
    )


def _subject(query: str, catalog: FileCatalog) -> tuple[str, bool, bool] | None:
    ask = location_request(query)
    if (
        not ask
        or ask.report
        or not (match := _LOCATION.fullmatch(ask.action) or _METHOD.fullmatch(ask.action))
    ):
        return None
    words = match[2].split()
    name = "".join(w.capitalize() for w in words) if match[2].islower() else match[2]
    text = False
    if name not in catalog._owners and len(words) == 2 and words[1] in ("label", "tag", "string"):
        # A textual description may name one constituent of a compound type.
        candidates = [
            key
            for key, rows in catalog._owners.items()
            if re.fullmatch(words[0].capitalize() + "[A-Z]\\w*", key)
            and any(row.kind == "struct" for row in rows)
        ]
        if len(candidates) != 1:
            return None
        name, text = candidates[0], True
    rows = catalog._owners.get(name, ())
    if len(rows) != 1 or rows[0].kind != "struct":
        return None
    return name, text, bool(match[1])


def _receiver(catalog: FileCatalog) -> tuple[str, str] | None:
    copies, drops = (catalog._owners.get(k, ()) for k in ("clone", "drop"))
    if len(copies) != 1 or len(drops) != 1 or copies[0].path != drops[0].path:
        return None
    owner = copies[0].qualified.removesuffix("::clone")
    if drops[0].qualified != owner + "::drop" or not (
        match := re.fullmatch(r"crate::(\w+)::(\w+)", owner)
    ):
        return None
    return match[1], match[2]


def can_copy(query: str, catalog: FileCatalog) -> bool:
    return bool(
        rust_package(catalog) and _receiver(catalog) and _subject(query, catalog) and _parser()
    )


def copy_paths(query: str, catalog: FileCatalog, site: CopySite | None) -> tuple[str, ...]:
    if not site or not (subject := _subject(query, catalog)):
        return ()
    name, text, conditional = subject
    if name not in (site.text if text else site.owners) or (conditional and not site.conditional):
        return ()
    return _locations(query, (site.path,))


def _method(mod: _Module, receiver: str, trait: str) -> list[Node]:
    key = receiver + "::" + trait.lower()
    fn = mod.functions.get(key)
    if not fn or fn.end_byte - fn.start_byte > 8192 or not fn.parent:
        return []
    impl = fn.parent.parent
    if (
        not impl
        or _text(impl.child_by_field_name("trait")) != trait
        or _code(fn.child_by_field_name("parameters"))
        != ("(&self)" if trait == "Clone" else "(&mutself)")
        or _text(fn.child_by_field_name("return_type")) != ("Self" if trait == "Clone" else "")
    ):
        return []
    return _steps(fn.child_by_field_name("body"))


def _conversion(mod: _Module, name: str) -> tuple[str, str] | None:
    """A representation conversion must take and use one argument."""
    if not (fn := mod.functions.get(name)) or fn.end_byte - fn.start_byte > 4096:
        return None
    params = _steps(fn.child_by_field_name("parameters"))
    body = _steps(fn.child_by_field_name("body"))
    if len(params) != 1 or not body:
        return None
    arg = _text(params[0].child_by_field_name("pattern"))
    if not arg.isidentifier():
        return None
    linked = {arg}
    for index, step in enumerate(body):
        value = step.child_by_field_name("value") or step
        if _may_exit(value) or not linked.intersection(re.findall(r"\w+", _text(value))):
            return None
        if index < len(body) - 1:
            name = _text(step.child_by_field_name("pattern"))
            if step.type != "let_declaration" or not name.isidentifier():
                return None
            linked.add(name)
    return _code(params[0].child_by_field_name("type")), _code(
        fn.child_by_field_name("return_type")
    )


def _pointer(
    mod: _Module,
    fields: dict[str, str],
    copy: Node,
    drop: Node,
    result: dict[str, str],
    old: str,
    new: str,
) -> bool:
    """Follow direct pointers and local conversions between the field type and byte pointers."""
    if direct := re.fullmatch(rf"let{old}=self\.(\w+);", _code(copy)):
        field = direct[1]
        return (
            fields.get(field) == "*mutu8"
            and _code(copy) == _code(drop)
            and result.get(field) == new
        )
    read = re.fullmatch(rf"let{old}=(\w+)\(self\.(\w+)\);", _code(copy))
    if not read or not (ty := fields.get(read[2])):
        return False
    free = re.fullmatch(rf"let{old}=(\w+)\(self\.{read[2]}\);", _code(drop))
    write = re.fullmatch(rf"(\w+)\({new}\)", result.get(read[2], ""))
    return bool(
        free
        and write
        and _conversion(mod, read[1]) in ((ty, "*constu8"), (ty, "*mutu8"))
        and _conversion(mod, free[1]) == (ty, "*mutu8")
        and _conversion(mod, write[1]) == ("*mutu8", ty)
    )


def _storage_plan(copy: list[Node], drop: list[Node], old: str, size: str, layout: str) -> bool:
    """Both methods must reconstruct the layout from the same inputs."""
    if not 3 <= len(copy) == len(drop) <= 10:
        return False
    inputs = {"self", old}
    seen = {old}
    for a, b in zip(copy[1:], drop[1:], strict=True):
        name = _text(a.child_by_field_name("pattern"))
        if (
            a.type != "let_declaration"
            or not name.isidentifier()
            or name in seen
            or _code(a) != _code(b)
            or _may_exit(a)
        ):
            return False
        seen.add(name)
        value = _code(a.child_by_field_name("value"))
        if not re.fullmatch(r"[\w:()+.,{}]+", value):
            return False
        if inputs.intersection(re.findall(r"\w+", value)):
            inputs.add(name)
    constructor = (
        rf"unsafe\{{Layout::from_size_align_unchecked\({size},\w+\)\}}"
        rf"|Layout::from_size_align\({size},\w+\)\.unwrap\(\)"
    )
    return size in inputs and bool(
        re.fullmatch(rf"let{layout}=(?:{constructor});", _code(copy[-1]))
    )


def _owns_bytes(
    copy: list[Node], drop: list[Node], owner: str, mod: _Module, fields: dict[str, str]
) -> bool:
    if len(copy) < 6 or len(drop) < 4:
        return False
    result = copy.pop()
    if result.type != "struct_expression" or _text(result.child_by_field_name("name")) not in (
        owner,
        "Self",
    ):
        return False
    moved = re.fullmatch(
        r"unsafe\{ptr::copy(?:_nonoverlapping)?\((\w+),(\w+),(\w+)\);?\}", _code(copy.pop())
    )
    if not moved:
        return False
    old, new, size = moved.groups()
    released = re.fullmatch(rf"unsafe\{{dealloc\({old},(\w+)\);?\}}", _code(drop.pop()))
    if not released or len({old, new, size, released[1]}) != 4:
        return False
    layout = released[1]
    if _code(copy[-1]) == f"if{new}.is_null(){{handle_alloc_error({layout});}}":
        copy.pop()
    if _code(copy.pop()) != f"let{new}=unsafe{{alloc({layout})}};":
        return False
    if not _storage_plan(copy, drop, old, size, layout):
        return False
    values = {
        _text(item.child_by_field_name("field")): _code(item.child_by_field_name("value"))
        for item in _steps(result.child_by_field_name("body"))
    }
    # Drop rebuilds the layout from these same fields on the copy.
    metadata = {key for step in drop[1:] for key in re.findall(r"self\.(\w+)", _code(step))}
    return _pointer(mod, fields, copy[0], drop[0], values, old, new) and all(
        values.get(k) == f"self.{k}" for k in metadata
    )


def _wrapped(root: _Module, name: str, receiver: str) -> tuple[bool, bool]:
    struct = root.structs[name]
    fields = _steps(struct.child_by_field_name("body"))
    if (
        len(fields) != 1
        or _text(fields[0].child_by_field_name("type")) != receiver
        or not re.fullmatch(
            r"#\[derive\((?:\w+,)*Clone(?:,\w+)*\)\]", _code(struct.prev_named_sibling)
        )
    ):
        return False, False
    field = _text(fields[0].child_by_field_name("name"))
    method = root.functions.get(name + "::as_str")
    return True, bool(
        method
        and _code(method.child_by_field_name("return_type")) == "&str"
        and _code(method.child_by_field_name("body")) == f"{{self.{field}.as_str()}}"
    )


def _fields(mod: _Module, row: _Declaration) -> dict[str, str]:
    # A representation attribute can affect layout without hiding the declaration.
    node = next((n for n in mod.root.named_children if _verified(n, row, mod.path)), None)
    if not node or row.kind != "struct":
        return {}
    prev = node.prev_named_sibling
    while prev and (prev.is_extra or prev.type == "attribute_item"):
        if not prev.is_extra and not _text(prev).startswith(("#[repr(", "#[derive(")):
            return {}
        prev = prev.prev_named_sibling
    fields = _steps(node.child_by_field_name("body"))
    if any(f.type != "field_declaration" for f in fields):
        return {}
    return {
        _text(f.child_by_field_name("name")): _code(f.child_by_field_name("type")) for f in fields
    }


def _inline(mod: _Module, owner: str, condition: str) -> bool:
    guard = re.fullmatch(r"self\.(is_(?:\w+_)?inline)\(\)", condition)
    if not guard or not (method := mod.functions.get(owner + "::" + guard[1])):
        return False
    steps = _steps(method.child_by_field_name("body"))
    return bool(
        _text(method.child_by_field_name("return_type")) == "bool"
        and len(steps) == 1
        and _code(steps[0]).startswith("self.")
    )


def copy_site(catalog: FileCatalog, load: ModuleLoader | None) -> CopySite | None:
    if not load or not (receiver := _receiver(catalog)):
        return None
    module, owner = receiver
    if not (root := load("lib")) or module not in root.children or not (mod := load(module)):
        return None
    types = catalog._owners.get(owner, ())
    imports = mod.imports
    if (
        len(types) != 1
        or not (fields := _fields(mod, types[0]))
        or any(t in catalog._owners or t in imports for t in ("Clone", "Drop"))
        or imports.get("alloc") not in ("std::alloc::", "alloc::alloc::", "crate::alloc::alloc::")
        or (
            imports["alloc"].startswith("crate::")
            and not any(_text(item) == "extern crate alloc;" for item in _items(root.root))
        )
        or imports.get("dealloc") != imports["alloc"]
        or imports.get("Layout") != imports["alloc"]
        or {"std", "core", "alloc", "ptr"} & mod.children
        or not (
            imports.get("ptr") in ("core::", "std::")
            or ("ptr" not in imports and imports.get("self") in ("core::ptr::", "std::ptr::"))
        )
    ):
        return None
    copy, drop = _method(mod, owner, "Clone"), _method(mod, owner, "Drop")
    conditional = len(copy) == 1 and copy[0].type == "if_expression"
    if conditional:
        condition = _code(copy[0].child_by_field_name("condition"))
        alt = _steps(copy[0].child_by_field_name("alternative"))
        if (
            not _inline(mod, owner, condition)
            or len(alt) != 1
            or not drop
            or _code(drop.pop(0)) != f"if{condition}{{return;}}"
        ):
            return None
        copy = _steps(alt[0])
    if not _owns_bytes(copy, drop, owner, mod, fields):
        return None
    owners, text = {owner}, set()
    if root.imports.get(owner) == f"crate::{module}::":
        method = mod.functions.get(owner + "::as_str")
        for name in root.structs:
            derived, string = _wrapped(root, name, owner)
            if derived:
                owners.add(name)
            if string and method and _code(method.child_by_field_name("return_type")) == "&str":
                text.add(name)
    return CopySite(mod.path, frozenset(owners), frozenset(text), conditional)
