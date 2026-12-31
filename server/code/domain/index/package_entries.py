"""Public entry files named by a repository's package.json manifests.

Import resolution already reads `main`, `exports` and `bin`. Search ranking reads
the same files so a question about where a repository starts is answered from
the root package and from published packages, ahead of tests and benchmarks.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterator
from typing import Any

from server.code.domain.extract.lang_typescript import IMPORT_EXTS
from server.code.domain.extract.lang_typescript_imports import (
    exports_candidates,
    import_candidates,
)

# not a setting: four packages' candidates fit one live_paths_present read, the same everywhere
_MAX_CANDIDATES = 50
_RUNTIME = ("import", "module", "default", "require", "node")


def grouped_entry_candidates(manifests: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """Root package first, then published packages outside dependency trees."""
    groups: list[tuple[str, list[str]]] = []
    for path, text in manifests:
        if "node_modules" in path.split("/") or posixpath.basename(path) != "package.json":
            continue
        data = _object(text)
        if not data or ("/" in path and data.get("private") is True):
            continue
        groups.append((path, _candidates(path, data)))
    return sorted(groups, key=lambda group: "/" in group[0])


def _object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _targets(node: Any) -> Iterator[str]:
    """Runtime exports in condition order, including package-specific source keys."""
    if isinstance(node, str):
        if node and not node.endswith((".d.ts", ".d.cts", ".d.mts", ".d.tsx")):
            yield node
    elif isinstance(node, list):
        for item in node:
            yield from _targets(item)
    elif isinstance(node, dict):
        for key in _RUNTIME:
            if key in node:
                yield from _targets(node[key])
        for key, value in node.items():
            if key not in _RUNTIME and key not in ("types", "typings"):
                yield from _targets(value)


def _source_rank(path: str) -> int:
    if path.endswith((".d.ts", ".d.cts", ".d.mts")):
        return 3
    if "/src/" in f"/{path}":
        return 0
    return 1 if path.endswith((".ts", ".tsx", ".mts", ".cts")) else 2


def _entry_target(data: dict[str, Any]) -> str:
    exports = data.get("exports")
    if isinstance(exports, dict) and any(key.startswith(".") for key in exports):
        exports = exports.get(".")
    target = min(_targets(exports), key=_source_rank, default="")
    if target:
        return target
    return next(_targets([data.get("module"), data.get("main")]), "")


def _candidates(path: str, data: dict[str, Any]) -> list[str]:
    """Probe the declared library before its CLI, even when a bin sorts first."""
    package = posixpath.dirname(path)
    target = _entry_target(data)
    name = str(data.get("name") or posixpath.basename(package) or "root")
    found = exports_candidates(name, package, (target, ""))
    if target in ("index.js", "./index.js"):
        found.extend(import_candidates(path, "./src/index.ts"))
    # For an explicit file, probe its sibling extensions before any CLI.
    stem, ext = posixpath.splitext(posixpath.basename(target))
    if ext in IMPORT_EXTS:
        names = {stem + suffix for suffix in IMPORT_EXTS}
        found = [p for p in found if posixpath.basename(p) in names]
    candidates = dict.fromkeys(sorted(found, key=_source_rank))
    bins = data.get("bin")
    for spec in bins.values() if isinstance(bins, dict) else [bins]:
        if len(candidates) >= _MAX_CANDIDATES:
            break
        if isinstance(spec, str) and spec:
            paths = import_candidates(path, "./" + spec)
            candidates.update(dict.fromkeys(sorted(paths, key=_source_rank)))
    return list(candidates)[:_MAX_CANDIDATES]


_CI_PATH_RE = re.compile(r"(?:^|/)(?:\.github/(?:workflows|actions)|ci)(?:/|$)")
_DOCS_TREE_RE = re.compile(
    r"(?:^|/)(?:docs|doc|documentation|website)(?:/|$)"
    r"|(?:^|/)(?:packages|apps)/[^/]*(?:docs|documentation)[^/]*(?:/|$)"
)
_PERIPHERAL_PKG = re.compile(
    r"(?:^|/)(?:bench|benchmarks|tests?|__tests__|__mocks__|fuzzers|examples?)(?:/|$)"
)


def is_ci_or_docs_path(path: str) -> bool:
    """A tour skips the same workflow and documentation trees that prose search demotes."""
    return bool(_CI_PATH_RE.search(path) or _DOCS_TREE_RE.search(path))


def ordered_lead_groups(
    manifests: list[tuple[str, str]], *, preferred: str = ""
) -> list[tuple[str, list[str]]]:
    """Prefer the root and the published package named for the repository.

    A private workspace can have a different name. Use the root manifest name
    when the repository name is unknown, then fall back to four published packages.
    """
    groups = [
        (path, cands)
        for path, cands in grouped_entry_candidates(manifests)
        if cands and not _PERIPHERAL_PKG.search(path) and not is_ci_or_docs_path(path)
    ]
    if not preferred:
        root = next((text for path, text in manifests if path == "package.json"), "")
        preferred = str((_object(root) or {}).get("name") or "")
    root_name = preferred.rsplit("/", 1)[-1]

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
