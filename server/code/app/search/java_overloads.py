"""Choose a Java overload for a named definition already in the search results."""

from __future__ import annotations

import re
from typing import Any

from server.code.app.search.java_companions import restore_overloads
from server.code.app.search.java_context import _Method, _method
from server.code.app.search.java_members import _INERT, _LITERAL
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import asks_for_implementation
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, unit_from_chunk

_Row = dict[str, Any]
_MAX_METHODS = 16  # not a setting: bound signature checks for one name
_TYPE = r"(?:java\.lang\.)?String|int|char|boolean"


def _literal(arg: str) -> str:
    if arg in {"true", "false"}:
        return "boolean"
    if arg == '""':
        return "String"
    if arg == "'x'":
        return "char"
    if re.fullmatch(r"0|[1-9][0-9]{0,8}", arg):
        return "int"
    return ""


def _arguments(query: str, owner: str, name: str) -> tuple[str, ...]:
    """A bare name accepts one literal. A type can also identify a static overload."""
    text = _mask(query)
    if len(re.findall(rf"\b{name}\b", text)) != 1:
        return ()
    call = re.search(rf"(?<![\w$]){name}\s*\(([^()]*)\)", text)
    if not call:
        return ()
    before = text[: call.start()].rstrip()
    args = tuple(_literal(arg.strip()) for arg in call[1].split(","))
    if not all(args) or len(args) > 8 or before.endswith("::"):
        return ()
    if not before.endswith("."):
        return args if len(args) == 1 else ()
    if (
        len(args) < 2
        or any(token in text for token in ("/*", "*/", "//"))
        or not re.fullmatch(r"[A-Z]\w*", owner)
        # Two possessives can hide another call or a receiver declaration
        # inside what looks like a quoted example. Check the original words.
        or len(re.findall(rf"\b{name}\b", query)) != 1
        or len(re.findall(rf"\b{owner}\b", query)) != 1
        or not (target := re.search(rf"(?<![\w.$]){owner}\s*\.$", before))
        or before[: target.start()].rstrip().endswith((".", "::"))
    ):
        return ()
    return args


def _quote(match: re.Match[str]) -> str:
    value = match[0]
    if value.startswith('"'):
        return '""'
    # A longer single-quoted example is not a Java character literal.
    if len(value) == 3 and ord(value[1]) <= 0xFFFF:
        return "'x'"
    return "#"


def _mask(query: str) -> str:
    # A pair of contractions can otherwise turn the first call into a quoted string.
    return _LITERAL.sub(_quote, re.sub(r"(?<=\w)'(?=\w)", "’", query))


def _parameters(method: _Method) -> dict[str, str]:
    match = re.fullmatch(
        rf"public (?:static )?(?:final )?[\w.]+ +{method.name} *\( *([^()]*)\) *",
        method.declaration,
    )
    if not match:
        return {}
    params: dict[str, str] = {}
    for param in match[1].split(","):
        item = re.fullmatch(rf"(?:final )?({_TYPE}) +(\w+)", param.strip())
        if not item or item[2] in params:
            return {}
        params[item[2]] = item[1].removeprefix("java.lang.")
    return params


def _signature(row: _Row, name: str) -> tuple[bool, tuple[str, ...]] | None:
    if not row.get("chunk_id") or len(row.get("symbol_ids") or ()) != 1:
        return None
    method = _method(0, unit_from_chunk(row))
    if not method or method.name != name or not (params := _parameters(method)):
        return None
    return method.declaration.startswith("public static "), tuple(params.values())


def _select(pinned: _Row, peers: list[_Row], name: str, kinds: tuple[str, ...]) -> _Row:
    # A held definition can be absent from fusion. Do not drop it or
    # introduce a new hit. Both complete declarations must already rank.
    if not 2 <= len(peers) <= _MAX_METHODS:
        return pinned
    same = [row for row in peers if row.get("chunk_id") == pinned.get("chunk_id")]
    if len(same) != 1 or any(
        same[0].get(k) != pinned.get(k)
        for k in ("content", "start_line", "end_line", "symbol_ids", "kind")
    ):
        return pinned
    current = _signature(pinned, name)
    if not current or current[1] == kinds or (len(kinds) > 1 and not current[0]):
        return pinned
    if len(kinds) == 1 and len(current[1]) != 1:
        return pinned
    options = [row for row in peers if _signature(row, name) == (current[0], kinds)]
    if len(options) != 1:
        return pinned
    target = options[0]
    if target["symbol_ids"] == pinned["symbol_ids"] or not (
        target["start_line"] > pinned["end_line"] or target["end_line"] < pinned["start_line"]
    ):
        return pinned
    return target


def prefer_literal_overload(st: _SearchState, fused: list[tuple[_Row, float]], query: str) -> None:
    """The name lookup returns the first chunk for a path and scope, even for overloads."""
    from server.code.app.search.function_question import asks_for_behavior_source
    from server.code.app.search_fanout import FANOUT_MEMBER

    rows = st.definition_rows
    if (
        not rows
        or len(rows) != st.work.get("named_definitions")
        or not any(str(r.get("path", "")).endswith(".java") for r in rows)
        or len(fused) > 3 * _POOL
        or st.constrained
        or st.history_rows
        or st.history_units
        or st.history_section
        or st.intent
        or st.shape == "symbol"
        or st.result.route != "hybrid"
        or st.result.abstain
        or st.result.partial
        or FANOUT_MEMBER.get()
        or len(query) > 2048
        or "(" not in query
        or '"""' in query
        or r"\u" in query
        or not asks_for_behavior_source(query)
    ):
        return
    names = [str(row.get("scope", "")).rpartition(".")[2] for row in rows]
    for i, (row, name) in enumerate(zip(rows, names, strict=True)):
        owner = str(row.get("scope", "")).rpartition("::")[2].rpartition(".")[0]
        if (
            not re.fullmatch(r"[a-z]\w*", name)
            or names.count(name) != 1
            or row.get("kind") != "function"
            or not str(row.get("path", "")).endswith(".java")
            or not (kinds := _arguments(query, owner, name))
            or (len(kinds) > 1 and not asks_for_implementation(query))
        ):
            continue
        peers = [
            r for r, _ in fused if r.get("path") == row["path"] and r.get("scope") == row["scope"]
        ]
        rows[i] = _select(row, peers, name, kinds)


def _forwarded(unit: CodeUnit, method: _Method, params: dict[str, str]) -> tuple[str, ...]:
    """Keep literal types when checking a single return that appends default arguments."""
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines:
        return ()
    source = _INERT.sub(lambda m: " " if m[0].startswith("/") else _quote(m), "".join(lines))
    call = re.fullmatch(
        rf"\s*return\s+{method.name}\s*\(([^()]*)\)\s*;\s*}}\s*", source.partition("{")[2]
    )
    if not call:
        return ()
    args = [arg.strip() for arg in call[1].split(",")]
    if not len(params) < len(args) <= 8 or args[: len(params)] != list(params):
        return ()
    extra = tuple(_literal(arg) for arg in args[len(params) :])
    return (*params.values(), *extra) if all(extra) else ()


def _declares(outline: CodeUnit, unit: CodeUnit, method: _Method) -> bool:
    if (
        outline.elided
        or outline.namespace
        or outline.granularity != "unit"
        or len(outline.body) > MAX_BODY_CHARS
        or not outline.start_line <= unit.start_line <= unit.end_line <= outline.end_line
        or (
            outline.start_line == unit.start_line
            and not outline.body.startswith(continuation_prefix("//"))
        )
    ):
        return False
    header = outline.body.removeprefix(continuation_prefix("//")).partition("\n")[0]
    if not re.fullmatch(rf"(?:public )?(?:final )?class {method.owner} *{{ *", header):
        return False
    code = " ".join(_INERT.sub(" ", outline.body).split())
    return code.count(method.declaration.strip() + " {") == 1


def _implementation(
    pool: list[CodeUnit], direct: _Method, kinds: tuple[str, ...]
) -> _Method | None:
    root = pool[0]
    unit = pool[direct.index]
    matches: list[_Method] = []
    # Only consider complete static declarations in this class. An extra
    # overload might take a wider argument or an unrelated set of defaults.
    peers = [i for i, u in enumerate(pool) if unnumbered(u.symbol) == unit.symbol]
    if len(peers) > _MAX_METHODS:
        return None
    for i in peers:
        if i == direct.index:
            continue
        u = pool[i]
        if u.path != unit.path or u.namespace or not (method := _method(i, u)):
            return None
        if (
            method.declaration.startswith("public static ")
            and tuple(_parameters(method).values()) == kinds
        ):
            matches.append(method)
    if len(matches) != 1:
        return None
    helper = matches[0]
    target = pool[helper.index]
    if (
        not target.unit_id
        or unit.unit_id == target.unit_id
        or not (unit.end_line < target.start_line or target.end_line < unit.start_line)
        or any(u.path != root.path and u.path.endswith("/" + direct.owner + ".java") for u in pool)
    ):
        return None
    # A long class can split between the delegating method and its target.
    outlines = [
        u
        for u in pool
        if u.kind == "class_skeleton"
        and u.path == root.path
        and u.symbol == root.symbol
        and (
            u is root
            or u.start_line == root.end_line + 1
            and u.body.startswith(continuation_prefix("//"))
        )
    ]
    if sum(_declares(u, target, helper) for u in outlines) != 1:
        return None
    return helper


def select_static_overload(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit], reserved: tuple[int, ...]
) -> tuple[list[CodeUnit], tuple[int, ...]] | None:
    """Keep the named static overload together with the body it calls."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    root = ranked[0]
    if (
        len(reserved) != 1
        or root.kind != "class_skeleton"
        or not duplicates
        or len(ranked) < _POOL_KEEP
        or len(ranked) + len(duplicates) > 3 * _POOL
        or len(query) > 2048
        or "(" not in query
        or '"""' in query
        or r"\u" in query
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
    ):
        return None
    i = reserved[0]
    unit = ranked[i]
    if (
        unit.namespace
        or unit.path != root.path
        or unit.via != "both"
        or not (direct := _method(i, unit))
        or unit.symbol != f"{root.symbol}.{direct.name}"
        or not direct.declaration.startswith("public static ")
        or len(params := _parameters(direct)) <= 1
        or _arguments(query, direct.owner, direct.name) != tuple(params.values())
        or not _declares(root, unit, direct)
        or not (kinds := _forwarded(unit, direct, params))
        or not group_subject(query, ranked[:_FIRST_PAGE], (unit.unit_id,))
    ):
        return None
    pool = [*ranked, *duplicates]
    if not (helper := _implementation(pool, direct, kinds)):
        return None
    return restore_overloads(ranked, pool, [direct, helper], {direct.name})
