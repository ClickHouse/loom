"""Public entry files named by a repository's package.json manifests.

Import resolution already reads `main`, `exports` and `bin`. Search ranking reads
the same files so a question about where a repository starts is answered from
the root package and from published packages, ahead of tests and benchmarks.
"""

from __future__ import annotations

import json
import posixpath
import re
from typing import Any

from server.code.domain.extract.lang_typescript_imports import (
    exports_candidates,
    import_candidates,
)

_SOURCE_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def grouped_entry_candidates(manifests: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """`(manifest path, candidate paths)` for the root package.json and every
    published package, root first. A repository whose every package is private
    still contributes the root. Candidates name the implementation before a
    declaration. `node_modules` manifests are left out."""
    parsed: list[tuple[str, str, dict[str, Any]]] = []
    for path, text in manifests:
        if _skipped(path):
            continue
        data = _object(text)
        if data is None:
            continue
        parsed.append((path, text, data))
    root = [row for row in parsed if "/" not in row[0]]
    published = [row for row in parsed if row not in root and row[2].get("private") is not True]
    chosen = root + published or parsed
    return [(path, _candidates(path, text, data)) for path, text, data in chosen]


def entry_candidates(manifests: list[tuple[str, str]]) -> list[str]:
    """The candidate paths of `grouped_entry_candidates`, in lead order."""
    out: list[str] = []
    for _path, cands in grouped_entry_candidates(manifests):
        out.extend(c for c in cands if c not in out)
    return out


def _skipped(path: str) -> bool:
    return "node_modules/" in f"/{path}" or not path.endswith("package.json")


def _object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _candidates(path: str, text: str, data: dict[str, Any]) -> list[str]:
    name = str(data.get("name") or "pkg")
    pkg = posixpath.dirname(path)
    view = _implementation_view(data)
    found = exports_candidates(name, pkg, view)
    named = "" if view is None else view[0].get(".", "")
    if named and "/src/" not in named and not named.startswith(("./src/", "src/")):
        found.extend(exports_candidates(name, pkg, ({".": "./src/index.ts"}, "")))
    found.extend(_bin_candidates(path, data))
    return _source_first(found)


_IMPL_CONDITIONS = ("import", "module", "default", "require", "node")


def _implementation_view(data: dict[str, Any]) -> tuple[dict[str, str], str] | None:
    """The package's source entry, not its type declaration.

    A `src/` or TypeScript target wins over the published `./index.js`. Otherwise
    the runtime condition (`import`, `module`, `default`, `require`) wins, then
    `module` or `main`.
    """
    target = ""
    raw = data.get("exports")
    if isinstance(raw, dict):
        if "." in raw:
            target = _source_target(raw["."])
        elif not any(str(key).startswith(".") for key in raw):
            target = _source_target(raw)
    elif isinstance(raw, str):
        target = _impl_string(raw)
    if not target:
        for key in ("module", "main"):
            value = data.get(key)
            if isinstance(value, str) and not _declaration(value):
                target = value
                break
    if not target:
        return None
    return ({".": target}, "")


def _source_target(target: Any) -> str:
    """A TypeScript source path when the export lists one, else the runtime target.

    Published `import` conditions name `./index.js`, which the repository does
    not contain. A source condition (`./src/index.ts`) is the file the index holds.
    """
    leaves: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            if not _declaration(node):
                leaves.append(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key in ("types", "typings"):
                    continue
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(target)

    def rank(path: str) -> tuple[int, str]:
        if "/src/" in path or path.startswith(("./src/", "src/")):
            return (0, path)
        if path.endswith((".ts", ".tsx", ".mts", ".cts")):
            return (1, path)
        return (2, path)

    return sorted(leaves, key=rank)[0] if leaves else ""


def _impl_string(target: Any) -> str:
    if isinstance(target, str):
        return "" if _declaration(target) else target
    if isinstance(target, dict):
        for cond in _IMPL_CONDITIONS:
            if cond in target:
                picked = _impl_string(target[cond])
                if picked:
                    return picked
        for key, value in target.items():
            if key in _IMPL_CONDITIONS or key in ("types", "typings"):
                continue
            picked = _impl_string(value)
            if picked:
                return picked
    if isinstance(target, list):
        for item in target:
            picked = _impl_string(item)
            if picked:
                return picked
    return ""


def _declaration(target: str) -> bool:
    base = target.rsplit("/", 1)[-1]
    return base.endswith((".d.ts", ".d.cts", ".d.mts", ".d.tsx")) or ".d." in base


def _bin_candidates(path: str, data: dict[str, Any]) -> list[str]:
    raw = data.get("bin")
    specs: list[str] = []
    if isinstance(raw, str):
        specs = [raw]
    elif isinstance(raw, dict):
        specs = [str(v) for v in raw.values() if isinstance(v, str)]
    out: list[str] = []
    for spec in specs:
        rel = spec if spec.startswith(".") else "./" + spec.lstrip("/")
        out.extend(import_candidates(path, rel))
    return out


def _source_first(paths: list[str]) -> list[str]:
    def rank(path: str) -> tuple[int, str]:
        base = path.rsplit("/", 1)[-1]
        if base.endswith(".d.ts") or ".d." in base:
            return (3, path)
        if path.endswith((".ts", ".tsx")):
            return (0, path)
        if path.endswith((".mts", ".cts")):
            return (1, path)
        if path.endswith(_SOURCE_EXT):
            return (2, path)
        return (3, path)

    return sorted(dict.fromkeys(paths), key=rank)


_PERIPHERAL_PKG = re.compile(
    r"(?:^|/)(?:bench|benchmarks|docs|documentation|website|tests?|__tests__|examples?)(?:/|$)"
)


def ordered_lead_groups(
    manifests: list[tuple[str, str]], *, preferred: str = ""
) -> list[tuple[str, list[str]]]:
    """The root and the published package of the same name, when one exists.

    Otherwise up to four published packages. Benchmark, documentation and test
    packages are not where a repository starts. `preferred` is the repository
    name when the root manifest names no package.
    """
    groups = [
        (path, cands)
        for path, cands in grouped_entry_candidates(manifests)
        if cands and not _PERIPHERAL_PKG.search(path)
    ]
    root_name = preferred.rsplit("/", 1)[-1]
    for path, text in manifests:
        if "/" not in path:
            data = _object(text) or {}
            named = str(data.get("name") or "").rsplit("/", 1)[-1]
            if named:
                root_name = named
            break

    def key(item: tuple[str, list[str]]) -> tuple[int, str]:
        path = item[0]
        if "/" not in path:
            return (0, path)
        pkg = path[: -len("/package.json")].rsplit("/", 1)[-1]
        if root_name and pkg == root_name:
            return (1, path)
        return (2, path)

    ordered = sorted(groups, key=key)
    matched = [item for item in ordered if key(item)[0] <= 1]
    return (matched or ordered)[:4]
