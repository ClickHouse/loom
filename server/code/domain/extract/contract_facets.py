"""The contract facts of one file as facet rows for `loom.code_contract_facets`.

Dispatch by the parse's language and the file's name:

| Input | Facts |
|---|---|
| TypeScript / JavaScript | HTTP calls, IDL references, GraphQL literals, package imports |
| Python | HTTP calls, IDL references, GraphQL literals, package imports |
| Go | HTTP calls, IDL references, package imports |
| `.proto`, `.thrift` | IDL definitions |
| GraphQL | schema definitions and the operations' root fields |
| `package.json`, `pyproject.toml`, `go.mod` | the published package |

A file over 512 KiB, a generated stub (`_pb2.py`, `.pb.go`, `_connect.ts`, …) and a file
under `node_modules/`, `vendor/` or `dist/` state nothing: a stub repeats the IDL file it
is generated from, and a vendored copy is another repository's code.

Rows are numbered 1..n per kind in source order, at most `MAX_FACETS_PER_FILE` per file
and `MAX_IMPORTS_PER_FILE` of them imports, each name at most `MAX_NAME` characters (a
longer one is dropped: a cut name would be a key nothing states).

Outside the extractor stamp: an index gains these rows through
`loom code backfill --contract-facets`, never through a heal.
"""

from __future__ import annotations

import dataclasses
import posixpath
from collections import Counter

from server.code.domain.contracts import (
    MANIFESTS,
    MAX_FACETS_PER_FILE,
    MAX_IMPORTS_PER_FILE,
    MAX_NAME,
    PKG_IMPORT,
)
from server.code.domain.extract import http_calls, idl_keys, package_keys
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile

MAX_SOURCE_BYTES = 512 * 1024  # not a setting: a larger file states no contract fact
_GENERATED = (
    "_pb2.py",
    "_pb2_grpc.py",
    "_pb.ts",
    "_pb.js",
    "_pb.d.ts",
    "_grpc_pb.js",
    "_connect.ts",
    ".pb.go",
    "_grpc.pb.go",
    "ttypes.py",
)
_VENDORED = frozenset({"node_modules", "vendor", "dist"})
_TS_LANGS = frozenset({"typescript", "javascript"})


def _skipped(path: str, size: int) -> bool:
    return (
        size > MAX_SOURCE_BYTES
        or path.endswith(_GENERATED)
        or not _VENDORED.isdisjoint(path.split("/")[:-1])
    )


def _found(pf: ParsedFile, path: str, text: str) -> list[Facet]:
    if posixpath.basename(path) in MANIFESTS:
        return package_keys.manifest_export(path, text)
    if pf.lang in _TS_LANGS:
        ts = package_keys.ts_import_bindings(text)
        return [
            *http_calls.ts_calls(text, ts),
            *idl_keys.ts_refs(text, ts),
            *idl_keys.graphql_literals(text),
            *package_keys.ts_imports(text, ts),
        ]
    if pf.lang == "python":
        py = package_keys.py_import_bindings(text)
        return [
            *http_calls.py_calls(text),
            *idl_keys.py_refs(text, py),
            *idl_keys.graphql_literals(text),
            *package_keys.py_imports(text, py),
        ]
    if pf.lang == "go":
        go = package_keys.go_import_bindings(text)
        return [
            *http_calls.go_calls(text),
            *idl_keys.go_refs(text, go),
            *package_keys.go_imports(text, go),
        ]
    if pf.lang == "proto":
        return idl_keys.proto_defs(pf)
    if pf.lang == "thrift":
        return idl_keys.thrift_defs(pf, text)
    if pf.lang == "graphql":
        return [*idl_keys.graphql_defs(pf, text), *idl_keys.graphql_ops(text)]
    return []


def contract_facets(pf: ParsedFile, path: str) -> list[Facet]:
    """The contract facts of one file, ordinals 1..n per kind in source order, capped."""
    if _skipped(path, len(pf.source)):
        return []
    found = _found(pf, path, pf.source.decode("utf-8", "replace"))
    seen: set[tuple[str, str, int]] = set()
    ordinals: Counter[str] = Counter()
    out: list[Facet] = []
    for f in sorted(found, key=lambda f: f.line):  # stable: same-line facts keep their order
        key = (f.kind, f.name, f.line)
        if len(f.name) > MAX_NAME or key in seen:
            continue
        if f.kind == PKG_IMPORT and ordinals[PKG_IMPORT] >= MAX_IMPORTS_PER_FILE:
            continue
        seen.add(key)
        ordinals[f.kind] += 1
        out.append(dataclasses.replace(f, ordinal=ordinals[f.kind]))
        if len(out) == MAX_FACETS_PER_FILE:
            break
    return out
