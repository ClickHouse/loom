"""Choose a Java overload for a named definition already in the search results."""

from __future__ import annotations

import re
from typing import Any

from server.code.app.search.java_context import _method
from server.code.app.search.java_members import _LITERAL
from server.code.app.search.state import _POOL, _SearchState
from server.code.domain.units import unit_from_chunk

_Row = dict[str, Any]
_MAX_METHODS = 16  # not a setting: bound signature checks for one name
_TYPE = r"(?:java\.lang\.)?String|int|char|boolean"


def _literal(text: str, name: str) -> str:
    # Keep quoted input distinct from a call mentioned inside a string.
    if len(re.findall(rf"\b{name}\b", text)) != 1:
        return ""
    call = re.search(rf"(?<![\w.$]){name}\s*\(\s*([^()]*)\)", text)
    if not call or text[: call.start()].rstrip().endswith((".", "::")):
        return ""
    arg = call[1].strip()
    if arg in {"true", "false"}:
        return "boolean"
    if arg == '""':
        return "String"
    if arg == "'x'":
        return "char"
    if re.fullmatch(r"0|[1-9][0-9]{0,8}", arg):
        return "int"
    return ""


def _quote(match: re.Match[str]) -> str:
    value = match[0]
    if value.startswith('"'):
        return '""'
    # A longer single-quoted example is not a Java character literal.
    if len(value) == 3 and ord(value[1]) <= 0xFFFF:
        return "'x'"
    return "#"


def _signature(row: _Row, name: str) -> tuple[bool, str] | None:
    if not row.get("chunk_id") or len(row.get("symbol_ids") or ()) != 1:
        return None
    method = _method(0, unit_from_chunk(row))
    if not method or method.name != name:
        return None
    match = re.fullmatch(
        rf"public (static )?(?:final )?[\w.]+ +{name} *\( *(?:final )?({_TYPE}) +\w+ *\) *",
        method.declaration,
    )
    if not match:
        return None
    return bool(match[1]), match[2].removeprefix("java.lang.")


def _select(pinned: _Row, peers: list[_Row], name: str, kind: str) -> _Row:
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
    if not current or current[1] == kind:
        return pinned
    options = [row for row in peers if _signature(row, name) == (current[0], kind)]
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
    text = _LITERAL.sub(_quote, query)
    names = [str(row.get("scope", "")).rpartition(".")[2] for row in rows]
    for i, (row, name) in enumerate(zip(rows, names, strict=True)):
        if (
            not re.fullmatch(r"[a-z]\w*", name)
            or names.count(name) != 1
            or row.get("kind") != "function"
            or not str(row.get("path", "")).endswith(".java")
            or not (kind := _literal(text, name))
        ):
            continue
        peers = [
            r for r, _ in fused if r.get("path") == row["path"] and r.get("scope") == row["scope"]
        ]
        rows[i] = _select(row, peers, name, kind)
