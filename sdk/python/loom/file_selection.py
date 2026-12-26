"""Resolve an implementation file before spending a model call on file selection."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from loom.pointers import implementation_path


@dataclass(frozen=True)
class FileSelection:
    """One indexed definition or a search preview for the caller to judge.

    Keep the original replies for inspection and outcome reporting. When path
    is None the preview may itself be partial or abstain.
    """

    path: str | None
    definition: dict[str, Any] | None
    preview: dict[str, Any] | None
    shortlist: tuple[str, ...]


def definition_request(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "include_body": False,
        "include_history": False,
        "include_relationships": False,
        "include_examples": False,
        "include_lessons": False,
        "lead": False,
    }


def preview_request(query: str) -> dict[str, Any]:
    return {
        "query": query,
        "bodies": "preview",
        "top_k": 8,
        "annotate": False,
        "include_lessons": False,
        "llm_legs": "none",
        "rerank": "none",
    }


def repository_path(path: str) -> bool:
    """A single repository-relative file name safe to display on its own line."""
    return (
        path.isprintable()
        and path == path.strip()
        and not path.startswith(("-", "~"))
        and "\\" not in path
        and ":" not in path
        and all(part not in ("", ".", "..", ".git") for part in path.split("/"))
    )


def looks_named(query: str) -> bool:
    """A single ordinary lowercase word is often a topic."""
    parts = query.replace("::", ".").split(".")
    return all(p.isidentifier() for p in parts) and (
        len(parts) > 1 or "_" in query or any(c.isupper() for c in query)
    )


def _complete(reply: Mapping[str, Any]) -> bool:
    coverage, state = reply.get("coverage", {}), reply.get("as_of", {})
    return (
        reply.get("epistemic") != "partial"
        and not any(
            reply.get(k) for k in ("partial", "fanout", "abstain", "truncated", "legs_timed_out")
        )
        and isinstance(coverage, Mapping)
        and coverage.get("complete") is not False
        and isinstance(state, Mapping)
        and not state.get("stale")
        and not state.get("failing_tiers")
        and state.get("status", "fresh") == "fresh"
    )


def exact_path(query: str, namespace: str, reply: Mapping[str, Any]) -> str | None:
    """Reject alternate resolutions, including a same-named symbol in another scope."""
    definitions = reply.get("definitions")
    if (
        not isinstance(definitions, list)
        or len(definitions) != 1
        or reply.get("ambiguous") is not False
        or not _complete(reply)
        or reply.get("candidates")
        or reply.get("resolved_by")
    ):
        return None
    row = definitions[0]
    if not isinstance(row, Mapping) or row.get("namespace") not in (None, "", namespace):
        return None
    path, name = row.get("path"), row.get("symbol")
    start, end = row.get("start_line"), row.get("end_line")
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or not repository_path(path)
        or not isinstance(name, str)
        or row.get("kind") != "symbol"
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end < 2**32
        or not implementation_path(path)
    ):
        return None
    requested = query.replace("::", ".")
    resolved = name.replace("::", ".")
    return path if resolved == requested or resolved.endswith("." + requested) else None


def _terms(text: str) -> set[str]:
    return {word.lower().removesuffix("s") for word in re.findall("[a-zA-Z]{3,}", text)}


def _named_files(anchors: set[str], candidates: dict[str, str]) -> tuple[str, ...]:
    """Use distinct source owners. An ambiguous member alone can't add a file."""
    matches = [
        {path for path, symbol in candidates.items() if f".{name}." in f".{symbol}."}
        for name in anchors
    ]
    owners = {next(iter(paths)) for paths in matches if len(paths) == 1}
    if len(owners) < 2 or not all(paths & owners for paths in matches):
        return ()
    return tuple(path for path in candidates if path in owners)


def _file_match(query: str, candidates: dict[str, str]) -> tuple[str, ...]:
    """A file has to win on both rank and name. Check competing directories too."""
    words = _terms(query)
    first = next(iter(candidates))
    stem = PurePosixPath(first).stem.strip("_")
    if not stem.isalpha() or not _terms(stem):
        return ()
    if not _terms(stem) <= words and not (
        len(stem) >= 4 and any(word.startswith(stem.lower()) for word in words)
    ):
        return ()
    root = set(PurePosixPath(first).parent.parts)
    for other in candidates:
        if other == first:
            continue
        file = PurePosixPath(other)
        if words & _terms(file.stem) or any(
            words & _terms(folder) for folder in set(file.parent.parts) - root
        ):
            return ()
    return (first,)


def preview_opening(row: Mapping[str, Any]) -> list[str] | None:
    """Check the preview wire bounds before printing source. Only LF ends a line."""
    start, end = row.get("start_line"), row.get("end_line")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end < 2**32:
        return None
    body, hint = row.get("body"), row.get("next")
    if row.get("granularity") == "card":
        return [] if row.get("elided") is True and body == "" and hint == "code.read" else None
    if (
        row.get("granularity") != "preview"
        or row.get("elided") is not False
        or not isinstance(hint, str)
        or not re.fullmatch(r"code\.read expected_commit=[0-9a-f]{40}", hint)
        or not isinstance(body, str)
    ):
        return None
    lines = []
    previous = start - 1
    for line in body.removesuffix("\n").split("\n", 3):
        match = re.fullmatch(r"([1-9][0-9]{0,9})\t(.{0,144})", line.removesuffix("\r"))
        if not match or not previous < (number := int(match[1])) <= min(end, start + 2):
            return None
        lines.append(f"{number}  {match[2]}")
        previous = number
    return lines


def _preview_files(rows: list[Any], namespace: str, commit: str) -> dict[str, str]:
    candidates: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            return {}
        path, symbol = row.get("path"), row.get("symbol")
        if (
            row.get("namespace") not in (None, "", namespace)
            or not isinstance(path, str)
            or len(path) > 1024
            or not repository_path(path)
            or not isinstance(symbol, str)
            or path in seen
            or not preview_opening(row)
            or row.get("next") != f"code.read expected_commit={commit}"
        ):
            return {}
        seen.add(path)
        if implementation_path(path):
            candidates[path] = symbol.replace("::", ".")
    return candidates


def _anchors(query: str) -> set[str]:
    # Check identifier continuations too. Splitting at a combining mark can
    # turn the suffix of an unrelated name into a requested declaration.
    text = "".join(c if c in ".:" or ("a" + c).isidentifier() else " " for c in query)
    names = (word.strip(".:").replace("::", ".") for word in text.split())
    return {
        name
        for name in names
        if all(part.isidentifier() for part in name.split("."))
        and (
            "_" in name
            or "." in name
            or (not name.isupper() and any(c.isupper() for c in name[1:]))
        )
    }


def _declarations(
    query: str, anchors: set[str], rows: list[Any], files: dict[str, str]
) -> tuple[str, ...]:
    """A bare verb can name both an API function and an implementation method."""
    if query.isidentifier():
        matches = tuple(
            row["path"]
            for row in rows
            if row["path"] in files
            and row.get("kind") in ("function", "method")
            and files[row["path"]].rsplit(".", 1)[-1] == query
        )
        return matches if len(matches) >= 2 else ()
    if len(rows) != 1 or len(anchors) != 1 or looks_named(query):
        return ()
    path, symbol = next(iter(files.items()))
    if rows[0].get("kind") not in ("function", "method", "class", "class_skeleton"):
        return ()
    return (path,) if ("." + symbol).endswith("." + next(iter(anchors))) else ()


def _checked_files(namespace: str, preview: Mapping[str, Any]) -> dict[str, str]:
    state = preview.get("as_of")
    rows = preview.get("results")
    if (
        preview.get("retrieval_risk") != "low"
        or preview.get("pick_confidence") == "low"
        or not _complete(preview)
        or not isinstance(state, Mapping)
        or state.get("status") != "fresh"
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 3
    ):
        return {}
    commit = state.get("commit")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        return {}
    return _preview_files(rows, namespace, commit)


def _choices(query: str, rows: list[Any], files: dict[str, str]) -> tuple[str, ...]:
    anchors = _anchors(query)
    chosen = _declarations(query, anchors, rows, files)
    if not chosen:
        chosen = _named_files(anchors, files) if anchors else _file_match(query, files)
    if any(r["path"] in chosen and r.get("via") != "both" for r in rows):
        return ()
    return chosen


def shortlist(query: str, namespace: str, preview: Mapping[str, Any]) -> tuple[str, ...]:
    """Suggest implementation files for triage. The caller keeps the full preview."""
    files = _checked_files(namespace, preview)
    return _choices(query, preview["results"], files) if files else ()


def _first_file(
    topic: str, rows: list[Any], files: dict[str, str], choices: tuple[str, ...]
) -> str | None:
    if len(files) == 1 and len(choices) == 1:
        return choices[0]
    if not topic.isidentifier():
        return None
    # Match the module declaration itself, including case and indentation.
    name = re.escape(topic)
    declaration = re.compile(rf"[0-9]+\t(?:(?:async )?def {name}[ \t]*\(|class {name}[ \t]*[(:])")
    if not any(row["symbol"] for row in rows):
        # A blank anonymous opening has no source that can distinguish the files.
        if any(line.partition("\t")[2].strip() for r in rows for line in r["body"].split("\n")):
            return None
        matches = [r for r in rows if r.get("via") != "vector"]
    else:
        matches = [
            r
            for r in rows
            if r["path"].endswith(".py")
            and r.get("kind") in ("function", "class", "class_skeleton")
            and files.get(r["path"], "").rsplit(".", 1)[-1] == topic
            and declaration.match(r["body"])
        ]
    if len(matches) == 1 and matches[0].get("via") == "both" and matches[0]["path"] in files:
        return str(matches[0]["path"])
    return None


def tool_files(
    topic: str, namespace: str, preview: Mapping[str, Any]
) -> tuple[str | None, tuple[str, ...]]:
    """Choose display order and hints from the same verified server ranking."""
    files = _checked_files(namespace, preview)
    if not files:
        return None, ()
    rows = preview["results"]
    choices = _choices(topic, rows, files)
    first = _first_file(topic, rows, files, choices)
    return first, choices if not first or first in choices else ()
