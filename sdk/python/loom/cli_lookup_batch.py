"""Suggest implementation files for a batch of questions at one indexed commit."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from loom import _checkout, cli_output
from loom.file_catalog import catalog_request, from_files
from loom.file_preview_lines import _display_files
from loom.file_selection import repository_path
from loom.file_sources import _FILE_BYTES, _TOTAL_BYTES, SourceCatalog

if TYPE_CHECKING:
    from loom.agent import Agent

_LIMIT = 32


def _git(root: str, *args: str, data: bytes = b"") -> bytes:
    # This read must stay local even in a partial clone.
    return subprocess.run(
        ["git", "--no-replace-objects", "--literal-pathspecs", *args],
        cwd=root,
        input=data,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        capture_output=True,
        timeout=_checkout.LIST_TIMEOUT_S,
        check=True,
    ).stdout


def _sources(root: str, commit: str, paths: tuple[str, ...]) -> dict[str, str]:
    """Read bounded regular blobs by object id. Never follow a checkout path."""
    if (
        not paths
        or not re.fullmatch("[0-9a-f]{40}", commit)
        or not all(map(repository_path, paths))
    ):
        return {}
    try:
        listing = _git(root, "ls-tree", "--full-tree", "-zl", commit, "--", *paths)
        entries: dict[str, tuple[bytes, int]] = {}
        for item in listing.removesuffix(b"\0").split(b"\0"):
            meta, path = item.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            if (
                mode not in (b"100644", b"100755")
                or kind != b"blob"
                or not re.fullmatch(b"[0-9a-f]{40}", oid)
            ):
                return {}
            name = path.decode()
            if name in entries or not 0 <= int(size) <= _FILE_BYTES:
                return {}
            entries[name] = oid, int(size)
        if set(entries) != set(paths) or sum(n for _, n in entries.values()) > _TOTAL_BYTES:
            return {}
        ids = b"".join(oid + b"\n" for oid, _ in entries.values())
        raw = _git(root, "cat-file", "--batch", data=ids)
        pos = 0
        texts = {}
        for name, (oid, length) in entries.items():
            header = oid + b" blob " + str(length).encode() + b"\n"
            if not raw.startswith(header, pos):
                return {}
            start = pos + len(header)
            end = start + length
            if raw[end : end + 1] != b"\n":
                return {}
            texts[name] = raw[start:end].decode()
            pos = end + 1
        return texts if pos == len(raw) else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


@dataclass(frozen=True)
class _Result:
    basis: str
    files: tuple[str, ...] = ()
    lines: tuple[tuple[int, ...], ...] = ()
    searched: bool = False


@dataclass(frozen=True)
class _Comparison(_Result):
    symbols: tuple[tuple[str, ...], ...] = ()


async def _inspect(
    agent: Agent,
    index: SourceCatalog,
    texts: Mapping[str, str],
    question: str,
    search: bool,
    notes: list[str],
) -> _Result:
    catalog = index.catalog
    ns, commit = catalog.namespace, catalog.commit
    paths = index.shortlist(question, expected_commit=commit)
    if paths:
        return _Result("catalog", paths)
    # A single lowercase identifier can also look like a topic to live search.
    if not search or " " not in question:
        return _Result("open")
    choice = await agent.code.file_selection(question, namespace=ns, sources=index)
    notes.extend(cli_output.notes(choice.definition))
    notes.extend(cli_output.notes(choice.preview))
    shown = _display_files(ns, choice.preview, commit, org=catalog.org) if choice.preview else {}
    if not shown.keys() <= texts.keys():
        return _Result("open", searched=True)
    if choice.shortlist:
        if shown and set(choice.shortlist) <= texts.keys():
            return _Result("preview", choice.shortlist, searched=True)
        return _Result("open", searched=True)
    pair, lines = choice.inspect_preview(
        question, sources=index, texts=texts, expected_commit=commit
    )
    if pair:
        return _Result(pair.basis, (pair.caller, pair.target), searched=True)
    if lines:
        return _Result(
            "compare", tuple(p for p, _ in lines), tuple(n for _, n in lines), searched=True
        )
    if question.count("?") == 2 and (
        evidence := choice.preview_evidence(
            question, sources=index, texts=texts, expected_commit=commit
        )
    ):
        return _Comparison(
            "compare",
            tuple(h.path for h in evidence),
            tuple(h.lines for h in evidence),
            searched=True,
            symbols=tuple(h.names for h in evidence),
        )
    # Keep low-risk alternatives for inspection even when no rule chooses them.
    if shown:
        return _Result("hits", tuple(shown), searched=True)
    return _Result("open", searched=True)


def _refuse(reason: str, code: int) -> int:
    print(f"loom lookup batch: {reason}", file=sys.stderr)
    return code


async def run(
    agent: Agent, namespace: str, checkout: _checkout.Checkout | None, args: argparse.Namespace
) -> int:
    from loom.cli_lookup import NOTHING

    if checkout is None:
        return _refuse("run inside the indexed Git checkout", 2)
    try:
        request = catalog_request(agent.org, namespace, "", args.extension)
    except ValueError as exc:
        return _refuse(str(exc), 2)
    questions = [q.strip() for q in args.target]
    if len(questions) > _LIMIT or not all(
        q.isprintable() and 1 <= len(q) <= 256 for q in questions
    ):
        return _refuse("pass up to 32 questions of 1 to 256 printable characters each", 2)
    commit = checkout.head_sha
    # Keep the reply for its notes when the catalog rejects an incomplete listing.
    request["include_links"] = True
    reply = await agent.transport.post("/v1/code.files", request)
    catalog = from_files(agent.org, namespace, reply, extension=args.extension, include_links=True)
    if not catalog or catalog.commit != commit or not catalog.source_paths:
        cli_output.print_notes(reply)
        return _refuse("no complete source catalog at HEAD for this scope", NOTHING)
    texts = _sources(checkout.root, commit, catalog.source_paths)
    index = catalog.with_sources(texts, expected_commit=commit)
    if index is None:
        return _refuse("could not verify the committed sources", NOTHING)
    notes: list[str] = []
    by_question = {
        q: await _inspect(agent, index, texts, q, args.search_misses, notes)
        for q in dict.fromkeys(questions)
    }
    results = [by_question[q] for q in questions]
    if args.json:
        print(
            json.dumps(
                {
                    "commit": commit,
                    "namespace": namespace,
                    "extension": args.extension,
                    "results": [asdict(r) for r in results],
                }
            )
        )
    else:
        print(f"commit {commit}")
        for i, result in enumerate(results, 1):
            print(f"{i}\t{result.basis}")
            for j, path in enumerate(result.files):
                suffix = (
                    ":" + ",".join(map(str, result.lines[j]))
                    if result.lines and result.lines[j]
                    else ""
                )
                if isinstance(result, _Comparison) and result.symbols[j]:
                    suffix += "\t" + ", ".join(result.symbols[j])
                print(f"\t{path}{suffix}")
    cli_output.print_note_lines(notes)
    return NOTHING if any(not r.files for r in results) else 0
