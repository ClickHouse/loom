"""An input schema without empty strings in `enum` or `const`: some model APIs refuse a
tool whose schema holds one. The server still accepts the empty string."""

from __future__ import annotations

from typing import Any


def _only_empty(node: Any) -> bool:
    return isinstance(node, dict) and (node.get("const") == "" or node.get("enum") == [""])


def without_empty_values(schema: Any) -> Any:
    """A copy of `schema` in which no `enum`, `const` or `default` is `""`. A branch that
    allowed only `""` goes, and a single branch left is merged into its parent. A property
    named after a keyword is kept: its value is a schema, never a string or a list."""
    if isinstance(schema, list):
        return [without_empty_values(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    node = dict(schema)
    for key in ("anyOf", "oneOf"):
        branches = node.get(key)
        if isinstance(branches, list) and any(map(_only_empty, branches)):
            kept = [b for b in branches if not _only_empty(b)]
            del node[key]
            if len(kept) == 1 and isinstance(kept[0], dict):
                node = {**kept[0], **node}
            elif kept:
                node[key] = kept
    enum = node.get("enum")
    if isinstance(enum, list) and "" in enum:
        node["enum"] = [v for v in enum if v != ""]
        if not node["enum"]:
            del node["enum"]
    for key in ("const", "default"):
        if node.get(key) == "":
            del node[key]
    return {k: without_empty_values(v) for k, v in node.items()}
