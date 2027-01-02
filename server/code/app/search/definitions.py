"""The definition leg: the definitions a query names, served directly after the first
unit of the ranking. They are the functions of the innermost stack frames of a pasted
Python traceback, read by file and name, and the definitions of the names the rest of
the query spells out as code, read from the symbol table: each name written with its
owner, then the first other name. Last come the functions that hold a literal the
text marks as code and no identifier rule reads, the id of a message or the name of
an option, read from chunk content: the tokenizer splits such a literal into its
words, and a table that declares it outscores the function that emits or reads it.
A name the text only calls in a fenced Python block names no method of a Python file.
The lexical leg scores a chunk that defines a name like any chunk that calls it. A
caller that searches with the opening of a longer text hands the leg the whole text
(`report`); when that text pastes a block and the query is long, a name the report
writes without an owner places no class, struct or record and no member function
named after one (`_nouns`)."""

from __future__ import annotations

import ast
import asyncio
import logging
import re
from collections.abc import Awaitable
from typing import Any

from server.code.app.search.called_helpers import _SCRIPT
from server.code.app.search.priors import _noise_path, asks_for_tests
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.trace import (
    names_python_frame,
    python_frame_paths,
    python_frames,
    text_outside_python_traces,
)
from server.code.domain.extract import py_member_reads
from server.code.domain.extract.name_scope import LANGUAGE_EXTENSIONS, root_python_path
from server.code.domain.idents import marked_literals, spelled_names
from server.code.domain.python_names import import_forms
from server.code.domain.search_scope import SearchScope
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo, is_noise_path
from server.core.ch import statement_timeout
from server.observability import degradations

logger = logging.getLogger(__name__)

# Names read from one query, and name-table keys read per name or qualified spelling.
_MAX_NAMES = 32  # not a setting: a bound on one query's reads, the same on every deployment
_SYMBOLS_PER_NAME = 32
# A name defined in more places than this does not say where: `get`, `save`. Each
# definition served takes one place after the first unit. The value is a judgement: no
# measurement separates it from one or two.
_MAX_DEFINITIONS_PER_NAME = 3  # not a setting: what an ambiguous name is, not a capacity
# The places after the first unit, shared by the frames and the names: they come out of
# the page the ranking fills.
_MAX_PLACES = _MAX_DEFINITIONS_PER_NAME
# A traceback is printed outermost frame first and the fix is most often in its last
# frames inside the repository: 32% of the innermost ones name a definition the fix
# changes, 14% of the next, under 9% of any deeper one (141 bug reports with such a frame).
_MAX_FRAME_DEFINITIONS = 2  # not a setting: where the measured rate falls off
# Python frames looked up for one query, the first traceback's innermost ones first,
# and the chunks one read returns for them.
_MAX_FRAMES = 64  # not a setting: a bound on one query's reads
_MAX_FRAME_CHUNKS = 400  # not a setting: the same bound, in chunks
# The symbol kinds a long report names as nouns ("a `Dataset` with a variable of type
# ..."): measured on Python classes; a struct, which is also what the C, C++ and Rust
# parsers write for a union, is the class of a language that has structs, as a Java
# record is a class of fields. The schema parsers write a struct symbol too, for a proto
# message, a Thrift struct, union or exception, a GraphQL object or input type and a
# FlatBuffers table or struct. The other kinds chunked as a skeleton, such as a
# constant, a macro, an interface, a trait, an enum, a type alias, a module or a Prisma
# model, are placed like any definition.
_NOUN_KINDS = frozenset({"class", "struct", "record"})
# Literals read from one query, and the chunks one read returns for each. A literal
# with that many chunks is held by more definitions than say where, or by one function
# that is a table of them.
_MAX_LITERALS = 8  # not a setting: a bound on one query's reads
_LITERAL_CHUNKS = 16  # not a setting: the same bound, in chunks
# How long the leg waits for the literal read. No key selects its chunks: it reads
# every chunk that holds a literal's n-grams, so a term the code is full of costs what
# the namespace does. Such a term says nothing about where, and the frames and the
# names, which the leg returns with it, wait no longer for it. On 3.8 million chunks
# a literal one function holds read in under 50 ms, and eight terms held by 2,000
# granules in about 200 ms.
_LITERAL_SECONDS = 0.5  # not a setting: the bound of an additive read
# Of a request's leg window, what the read may take: a leg still running at the end
# of the window is dropped whole, the frames and the names with it.
_LITERAL_WINDOW_SHARE = 0.5  # not a setting: the read ends well inside the window
# How a Python chunk after the first of a long definition starts
# (`server/code/domain/extract/chunker.py`; a unit test chunks one against this).
_CONTINUED = "# … continued from "
# Vendored trees inside a repository: crash sites in vendored dependencies must not
# displace library frames from the same traceback (issue #10558).
_VENDORED_PATH_RE = re.compile(
    r"(?:^|/)(?:vendor|_vendor|vendored|third[_-]party|contrib)(?:/|$)"
    r"|[^/]+/packages/[^/]+/.*\.py$",
    re.IGNORECASE,
)


def _is_vendored_path(path: str) -> bool:
    return bool(_VENDORED_PATH_RE.search(path))


def named_definitions(
    names: list[tuple[str, ...]],
    symbols: list[dict[str, Any]],
    *,
    pasted_calls: frozenset[tuple[str, ...]] = frozenset(),
    path_prefix: str = "",
    asks_tests: bool,
) -> list[list[tuple[str, str]]]:
    """The `(path, qualified name)` definitions of each of `names` that says where it is
    defined, from their symbol rows, in the order the query mentions the names. A name
    keeps its definitions outside test and vendored paths, or those ones when it has no
    other, and is dropped when more than `_MAX_DEFINITIONS_PER_NAME` remain under
    `path_prefix`. A definition on a path the noise penalty demotes is no candidate
    unless the query `asks_tests`: the place after the first unit would undo the
    penalty. The read bound is the namespace's: a name with `_SYMBOLS_PER_NAME` live
    keys there is dropped whatever the prefix. One of `pasted_calls`, the names the
    text only calls from pasted Python, then keeps the definitions such a call reaches
    (`_reached_by_bare_call`): the others are counted first, so a name that says
    nothing about where does not start to."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in symbols:
        by_name.setdefault(str(row["name"]), []).append(row)
    wanted: list[list[tuple[str, str]]] = []
    for name in names:
        rows = _matching(name, by_name.get(name[-1], []))
        if len(rows) >= _SYMBOLS_PER_NAME:
            continue  # the read stopped at its bound: more definitions than it returned
        named = {(str(r["path"]), str(r["qualified_name"])) for r in rows}
        found = sorted(
            d
            for d in named
            if d[0].startswith(path_prefix) and (asks_tests or not _noise_path(d[0]))
        )
        found = [d for d in found if not is_noise_path(d[0])] or found
        if len(found) > _MAX_DEFINITIONS_PER_NAME:
            continue
        if name in pasted_calls:
            found = [d for d in found if _reached_by_bare_call(*d)]
        if found:
            wanted.append(found)
    return wanted


def _matching(name: tuple[str, ...], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows `name` names: every row for a bare name, and for a qualified spelling
    those whose qualified name ends with its parts (`Query.combine` ->
    `pkg.query::Query::combine`). An owner the symbol table does not record for the
    member names nothing: a module of another library (`json.dumps()`), a variable
    (`qs.filter()`), a class that inherits the member."""
    if len(name) == 1:
        return rows

    def matches(row: dict[str, Any]) -> bool:
        qualified = str(row["qualified_name"])
        if qualified.startswith("/") and root_python_path(qualified.partition("::")[0]):
            forms = import_forms(str(row["path"]), qualified.split("::"))
            return any(tuple(form.split(".")[-len(name) :]) == name for form in forms)
        return tuple(re.split(r"::|\.", qualified)[-len(name) :]) == name

    return [row for row in rows if matches(row)]


def _reached_by_bare_call(path: str, qualified_name: str) -> bool:
    """Whether a call written without a receiver in pasted Python can be a call of
    the definition `qualified_name` in `path`. A definition of a file read as Python,
    a stub and a notebook among them, is one when it is a function or a class of its
    module (`pkg.signing::dumps`): a method is called on its object, and a function
    nested in another only inside it. `len(rows)` in a reproducer is the builtin, not
    the `len` method of a class of the repository. A definition in any other language
    stays: this reads how Python calls and how its qualified names are scoped."""
    python = path.lower().endswith(LANGUAGE_EXTENSIONS["python"])
    return not python or qualified_name.count("::") == 1


def _nouns(symbols: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """The `(path, qualified name)` definitions among `symbols` that a bare name of a
    long report does not place: a class, a struct or a record (`_NOUN_KINDS`), and the
    member function named after it, which the same word reaches. That is the constructor
    in C++ and Java, and in every other language a method named after its type, a Go
    `func (l *Quota) Quota()` among them: no language is read. The kind is the symbol's:
    a chunk's `class_skeleton` is also that of a constant or a macro. A function that
    shares its file and its qualified name with a struct, as C allows (`struct stat`,
    `stat()`), has the struct's key and is dropped with it."""
    types: dict[str, list[str]] = {}  # by its name, the qualified names of each type
    for row in symbols:
        if row["kind"] in _NOUN_KINDS:
            types.setdefault(str(row["name"]), []).append(_untemplated(str(row["qualified_name"])))
    return {
        (str(row["path"]), str(row["qualified_name"]))
        for row in symbols
        if row["kind"] in _NOUN_KINDS
        or (
            row["kind"] == "function"
            and _named_after_owner(_untemplated(str(row["qualified_name"])), types)
        )
    }


def _named_after_owner(function: str, types: dict[str, list[str]]) -> bool:
    """Whether the qualified name `function` is a member named after its type: a type of
    `types`, `::` or `.`, and that type's name. A member defined outside its type writes
    the type whole or without its leading namespaces, which a C++ file that opens them
    with `using namespace` leaves out (`Quota::Quota` of `DB::Quota`). Any other
    function whose owner is the type's name alone is spelled the same way, a Python
    function named after its top-level module (`Quota` of `Quota.py`) among them: each
    is dropped where a type of the name is indexed under no owner or behind `::` (a
    class nested in a Java class is joined with a dot and drops none). The owner is
    compared with the end of each type's name, so a name of many parts is read once and
    not once for each part."""
    for name, qualified in types.items():
        for sep in ("::", "."):
            if not function.endswith(sep + name):
                continue
            owner = function[: -len(sep + name)]
            if any(owner == q or q.endswith("::" + owner) for q in qualified):
                return True
    return False


def _untemplated(qualified_name: str) -> str:
    """`qualified_name` without its template argument lists, nested ones included:
    `Quota<std::vector<T>>::Quota` is the constructor of `Quota`. The C++ parser keeps
    the list in the owner of a member defined outside its class (`Quota<T>::Quota`),
    and in the qualified name of a class nested in a specialisation
    (`Outer<int>::Inner`). One pass over the name, whatever the nesting: a `>` takes
    the text back to the `<` it closes, and a `<` or `>` with no partner stays."""
    kept: list[str] = []
    opened: list[int] = []  # where each `<` not yet closed stands in `kept`
    for char in qualified_name:
        if char == ">" and opened:
            del kept[opened.pop() :]
            continue
        if char == "<":
            opened.append(len(kept))
        kept.append(char)
    return "".join(kept)


def _chunked_function(function: str) -> tuple[str, ...]:
    """The parts of the function that has the chunk a frame's code is in: the name a
    frame prints, up to the function a nested one is defined in
    (`cached.<locals>.wrapper` is in the chunk of `cached`). Empty for a frame of module
    level, and for a lambda or a comprehension outside a function, which no function's
    name stands for."""
    parts = function.split(".<locals>")[0].split(".")
    return () if parts[-1].startswith("<") else tuple(parts)


def _traces(query: str) -> tuple[list[list[dict[str, Any]]], str]:
    """The Python tracebacks of `query`, each from its innermost frame out, at most
    `_MAX_FRAMES` frames in all, and the query without their lines."""
    frames = python_frames(query.splitlines())
    by_trace: dict[int, list[dict[str, Any]]] = {}
    for f in frames:
        if _chunked_function(f["function"]):
            by_trace.setdefault(f["trace"], []).append(f)
    traces: list[list[dict[str, Any]]] = []
    room = _MAX_FRAMES
    for trace in by_trace.values():
        if room > 0:
            traces.append(trace[::-1][:room])
            room -= len(traces[-1])
    return traces, text_outside_python_traces(query, frames)


def _definitions_by_span(
    chunks: list[dict[str, Any]], asks_tests: bool
) -> dict[tuple[str, str, int], list[dict[str, Any]]]:
    """The chunks of each definition, keyed by path, qualified name and first line. A
    long function is several chunks, each after the first marked as a continuation;
    two definitions of one qualified name in a file (a property and its setter) are
    apart. The path gate is the name lookup's."""
    out: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    key = ("", "", 0)
    for row in sorted(
        chunks, key=lambda r: (str(r["path"]), str(r["scope"]), int(r["start_line"]))
    ):
        path, scope = str(row["path"]), str(row["scope"])
        if not asks_tests and _noise_path(path):
            continue
        if key[:2] != (path, scope) or not str(row["content"]).startswith(_CONTINUED):
            key = (path, scope, int(row["start_line"]))
        out.setdefault(key, []).append(row)
    return out


def _frame_chunk(frame: dict[str, Any], chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """The chunk of a definition a frame points into: the one that holds the source line
    printed under the frame, by its line number where several hold it, and the first
    chunk when none does. A function over the chunk size is several chunks, and the
    first is its signature and docstring."""
    held = [r for r in chunks if frame["code"] and frame["code"] in str(r["content"])]
    if len(held) > 1:
        held = [
            r for r in held if int(r["start_line"]) <= frame["line"] <= int(r["end_line"])
        ] or held
    return (held or chunks)[0]


def frame_definitions(
    traces: list[list[dict[str, Any]]],
    chunks: list[dict[str, Any]],
    *,
    asks_tests: bool,
    limit: int | None = _MAX_FRAME_DEFINITIONS,
) -> list[dict[str, Any]]:
    """One chunk of each of the first `limit` definitions the frames
    of one traceback name (`_frame_chunk`), innermost frame first: the first of `traces`
    with a frame that names one, preferring non-vendored library frames over vendored
    crash sites. A frame names the function of its name in its file: the
    longest tail of its printed path among the paths of `chunks`, the files that hold
    a function named like a frame of the query. Where the file defines the name more
    than once, the class the frame prints decides, then the source line printed
    under it, then its line number; a frame none of them settles is dropped. A nested
    function printed under its parent names the parent, and by its bare name nothing."""
    by_def = _definitions_by_span(chunks, asks_tests)
    paths = {d[0] for d in by_def}
    for trace in traces:
        found: dict[tuple[str, str, int], dict[str, Any]] = {}
        for frame in trace:
            name = _chunked_function(frame["function"])
            path = next((p for p in python_frame_paths(frame["path"]) if p in paths), "")
            named = [d for d in by_def if d[0] == path and names_python_frame(d[1], name)]
            if len(named) > 1 and frame["code"]:
                named = [
                    d for d in named if any(frame["code"] in str(r["content"]) for r in by_def[d])
                ] or named
            if len(named) > 1:
                named = [
                    d for d in named if d[2] <= frame["line"] <= int(by_def[d][-1]["end_line"])
                ]
            if len(named) == 1:
                found.setdefault(named[0], _frame_chunk(frame, by_def[named[0]]))
        if found:
            non_vendored = [r for k, r in found.items() if not _is_vendored_path(k[0])]
            ordered = non_vendored or list(found.values())
            return ordered if limit is None else ordered[:limit]
    return []


async def _frame_leg(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    traces: list[list[dict[str, Any]]],
    *,
    asks_tests: bool,
    path_prefix: str,
    scope: SearchScope | None,
    limit: int | None = _MAX_FRAME_DEFINITIONS,
) -> list[dict[str, Any]]:
    """The chunks the frames of `traces` name under `path_prefix`: one keyed read, in
    as many statements as the frames' candidate paths need."""
    frames = [frame for trace in traces for frame in trace]
    if not frames:
        return []
    chunks = await repo.function_chunks_in_files(
        org,
        ns,
        model,
        [p for f in frames for p in python_frame_paths(f["path"]) if p.startswith(path_prefix)],
        [_chunked_function(f["function"])[-1] for f in frames],
        limit=_MAX_FRAME_CHUNKS,
        scope=scope,
    )
    if len(chunks) >= _MAX_FRAME_CHUNKS:
        # read in path order: later files are missing, and the last definition may be cut
        logger.warning("code.search frame lookup read its bound of %d chunks", len(chunks))
        cut = (chunks[-1]["path"], chunks[-1]["scope"])
        chunks = [c for c in chunks if (c["path"], c["scope"]) != cut]
    return frame_definitions(traces, chunks, asks_tests=asks_tests, limit=limit)


def _enclosing_functions(
    wanted: list[tuple[str, str]], symbols: list[dict[str, Any]]
) -> dict[tuple[str, str], tuple[str, str]]:
    """Nested Python functions have symbol rows but share their enclosing chunk."""
    functions = {
        (str(s["path"]), str(s["qualified_name"])) for s in symbols if s["kind"] == "function"
    }
    parents = {}
    for path, name in wanted:
        if (
            path.lower().endswith(LANGUAGE_EXTENSIONS["python"])
            and name.count("::") >= 2
            and (path, name) in functions
        ):
            parents[path, name] = path, name.rpartition("::")[0]
            if len(parents) == _MAX_PLACES:
                break
    return parents


def _defines_inner(row: dict[str, Any], qualified: str) -> bool:
    scope, _, name = qualified.rpartition("::")
    if row["scope"] != scope:
        return False
    if row["kind"] != "function" or not (lines := retained_source_lines(row)):
        return False
    outer = python_function("".join(lines))
    if outer is None or outer.name != scope.rpartition("::")[2]:
        return False
    # A conditional declaration can replace a direct one in the same scope.
    statements = py_member_reads._binding_nodes(ast.Module(body=outer.body, type_ignores=[]))
    matches = [
        node
        for node in statements
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.name == name
    ]
    return (
        len(matches) == 1 and not isinstance(matches[0], ast.ClassDef) and matches[0] in outer.body
    )


async def _nested_chunks(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    parents: dict[tuple[str, str], tuple[str, str]],
    work: dict[str, int],
) -> dict[tuple[str, str], dict[str, Any]]:
    # A first chunk can parse even when a later one redefines the function.
    limit = _MAX_PLACES + 1
    pieces = await _or_nothing(
        "nested",
        repo.function_chunks_in_files(
            org,
            ns,
            model,
            sorted({path for path, _ in parents.values()}),
            sorted({name.rpartition("::")[2] for _, name in parents.values()}),
            limit=limit,
        ),
        work,
    )
    if len(pieces) >= limit:
        return {}
    found = {}
    for key, parent in parents.items():
        rows = [r for r in pieces if (r["path"], r["scope"]) == parent]
        if len(rows) == 1 and _defines_inner(rows[0], key[1]):
            found[key] = rows[0]
    return found


async def _name_leg(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    names: list[tuple[str, ...]],
    pasted_calls: frozenset[tuple[str, ...]],
    *,
    work: dict[str, int],
    asks_tests: bool,
    long_report: bool,
    path_prefix: str,
    scope: SearchScope | None,
    java_methods: dict[str, tuple[str, str] | None] | None = None,
    script_definitions: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The chunks that define the names of `names`: every name spelled with its owner
    (`Query.clone`), which says which definition is meant, then the first other name
    that has one (a field or a constant has a symbol row and no chunk of its own). One
    bare name, because the order of mention ranks nothing among them and each
    definition takes a place from the legs' answers. In a `long_report` a class, a
    struct or a record, and the member function named after it, are no definitions of a
    bare name (`_nouns`): the text names the type as a noun ("a `Dataset` with a
    variable of type ..."), and its skeleton does not say where the fault is. The name's
    other definitions were counted with them and stay. A name of `pasted_calls` is read
    as `named_definitions` reads one. Two keyed reads, plus a bounded read for nested
    functions. A constraint could hide a later piece, so only direct chunks qualify
    under a constraint."""
    if not names:
        return []
    symbols = await repo.symbols_named(
        org,
        ns,
        sorted({name[-1] for name in names}),
        qualified=sorted({".".join(name) for name in names if len(name) > 1}),
        per_name=_SYMBOLS_PER_NAME,
    )
    if java_methods is not None:
        _java_methods(symbols, java_methods)

    def wanted(spelled: list[tuple[str, ...]]) -> list[list[tuple[str, str]]]:
        return named_definitions(
            spelled,
            symbols,
            pasted_calls=pasted_calls,
            path_prefix=path_prefix,
            asks_tests=asks_tests,
        )

    owned = wanted([name for name in names if len(name) > 1])
    bare = wanted([name for name in names if len(name) == 1])
    if long_report:
        nouns = _nouns(symbols)
        bare = [[d for d in name if d not in nouns] for name in bare]
    keys = [d for name in owned + bare for d in name]
    found = await repo.definition_chunks(org, ns, model, keys, scope=scope)
    chunk = {(str(r["path"]), str(r["scope"])): r for r in found}
    if script_definitions is not None and scope is None and not path_prefix:
        # A call example can import other functions alongside the main entry.
        # Retain their existing rows without relaxing the one bare name rule.
        for group in bare[1:]:
            if len(group) != 1 or not (extra := chunk.get(group[0])):
                continue
            path, qualified = group[0]
            if (
                path.endswith(_SCRIPT)
                and qualified.count("::") == 1
                and extra["kind"] == "function"
                and len(extra.get("symbol_ids") or ()) == 1
                and sum(s["path"] == path and s["qualified_name"] == qualified for s in symbols)
                == 1
            ):
                script_definitions[qualified.split("::")[1]] = extra
                if len(script_definitions) == _MAX_PLACES - 1:
                    break
    if scope is None and (
        parents := _enclosing_functions([k for k in keys if k not in chunk], symbols)
    ):
        chunk.update(await _nested_chunks(repo, org, ns, model, parents, work))

    def hits(wanted_names: list[list[tuple[str, str]]]) -> list[list[dict[str, Any]]]:
        return [[chunk[d] for d in name if d in chunk] for name in wanted_names]

    rows = [row for hit in hits(owned) for row in hit]
    rows += next((hit for hit in hits(bare) if hit), [])
    # two spellings of one definition (`save_base`, `Model.save_base`) take one place
    rows = list({str(row["chunk_id"]): row for row in rows}.values())
    # A trait method and an inherent method can share a scope. The chunk
    # lookup keeps only the first declaration, even when both symbols matched.
    if len(rows) == 1 and rows[0]["path"].endswith((".py", ".rs")):
        row = rows[0]
        matches = sum(
            s["path"] == row["path"] and s["qualified_name"] == row["scope"] for s in symbols
        )
        if matches > 1:
            return [dict(row, ambiguous_scope=True)]
    return rows


def _java_methods(
    symbols: list[dict[str, Any]], methods: dict[str, tuple[str, str] | None]
) -> None:
    # Count every language before filtering. At the read limit a method
    # can have another owner beyond the rows we have.
    counts: dict[str, int] = {}
    found: dict[str, tuple[str, str] | None] = {}
    for row in symbols:
        name = str(row["name"])
        counts[name] = counts.get(name, 0) + 1
        path = str(row["path"])
        if row.get("kind") == "function" and path.endswith(".java"):
            found[name] = None if name in found else (path, str(row["qualified_name"]))
    for name, count in counts.items():
        if count >= _SYMBOLS_PER_NAME:
            methods[name] = None
        elif name in found:
            methods[name] = found[name]


def literal_definitions(literals: list[str], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One chunk of each function that holds one of `literals`, from the rows of the
    literal read, in the order the query mentions the literals: the first chunk of the
    function that holds it. A literal held by more than `_MAX_DEFINITIONS_PER_NAME`
    functions is dropped, as a name defined in as many places is, and so is one whose
    read stopped at its bound."""
    held: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: (str(r["path"]), str(r["scope"]), int(r["start_line"]))):
        held.setdefault(str(row["literal"]), []).append(row)
    found: dict[str, dict[str, Any]] = {}
    for literal in literals:
        chunks = held.get(literal, [])
        first: dict[tuple[str, str], dict[str, Any]] = {}
        for row in chunks:
            first.setdefault((str(row["path"]), str(row["scope"])), row)
        if len(chunks) < _LITERAL_CHUNKS and len(first) <= _MAX_DEFINITIONS_PER_NAME:
            for row in first.values():
                found.setdefault(str(row["chunk_id"]), row)
    return list(found.values())


async def _literal_leg(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    literals: list[str],
    *,
    seconds: float,
    work: dict[str, int],
    path_prefix: str,
    scope: SearchScope | None,
) -> list[dict[str, Any]]:
    """The chunks of the functions that hold one of `literals` as a whole token
    (`literal_definitions`), under `path_prefix`. A function, because a class body or a
    module-level table that holds the literal declares it. Outside test and vendored
    paths whatever the query asks for: a test that asserts on a message id is not where
    it is emitted. One read through the n-gram index that no key bounds, so the leg
    waits `seconds` for it and ClickHouse stops it after as long: the literals of a
    read that runs longer name nothing. That is an answer, not a fault of the store, so it
    is not noted; a slow store can cut a rare literal's read too, so the run counts it
    (`literal_read_cut`) and no cache keeps what it built (`degradations.unkeepable`)."""
    if not literals:
        return []
    try:
        # Entered before the statement: the wait for a client slot counts, and the
        # client's own wait of the same length, which reports a fault, ends later.
        async with asyncio.timeout(seconds) as bound:
            with statement_timeout(seconds):
                rows = await repo.literal_function_chunks(
                    org,
                    ns,
                    model,
                    literals,
                    per_literal=_LITERAL_CHUNKS,
                    path_prefix=path_prefix,
                    scope=scope,
                )
    except TimeoutError:
        if not bound.expired():
            raise
        logger.info("code.search literal lookup stopped at its bound of %g s", seconds)
        work["literal_read_cut"] = 1
        degradations.unkeepable()
        return []
    return literal_definitions(literals, rows)


def _literal_seconds(leg_ms: int | None) -> float:
    """How long the literal read may take: `_LITERAL_SECONDS`, and under a request
    budget no more than `_LITERAL_WINDOW_SHARE` of the leg window of `leg_ms`."""
    if not leg_ms:
        return _LITERAL_SECONDS
    return min(_LITERAL_SECONDS, leg_ms * _LITERAL_WINDOW_SHARE / 1000.0)


async def _or_nothing(
    lookup: str, read: Awaitable[list[dict[str, Any]]], work: dict[str, int]
) -> list[dict[str, Any]]:
    """The rows of one of the leg's lookups, none when it fails: each adds to an
    answer and none gates another. A failure counts `definition_leg_failed`, which
    makes the answer partial, as a failed content leg does."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — the definitions add to an answer, never gate it
        work["definition_leg_failed"] = 1
        degradations.partial("code_index", "definition_leg_dropped", e)
        logger.warning("code.search definition leg failed (%s lookup): %s", lookup, e)
        return []


async def _definition_leg(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    *,
    query: str,
    report: str = "",
    long_report: bool,
    run: bool,
    work: dict[str, int],
    path_prefix: str,
    scope: SearchScope | None,
    leg_ms: int | None = None,
    java_methods: dict[str, tuple[str, str] | None] | None = None,
    script_definitions: dict[str, dict[str, Any]] | None = None,
    frame_candidates: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The definition leg: the chunks of the definitions a text names, at most
    `_MAX_PLACES`. The text is `report` when the request sends one, else `query`. The
    frames of a pasted traceback come first, then the names spelled out as code
    (`_name_leg`), then the functions that hold a literal it marks as code
    (`_literal_leg`); each is read outside the traceback, whose first code-shaped name
    is its outermost frame. That holds whether or not a frame resolved: a traceback
    whose frames name nothing in the index adds no name of its own. `long_report` says
    the request's `report` pastes a block (`query_trim.pastes_block`) and its query is
    long enough to be an issue body (`priors._is_long`). A bare name then places no
    class, struct or record and no member function named after one (`_nouns`). Whether
    tests are asked for is read from `query`, as the ranking reads it: a place must not
    undo the noise penalty. Keyed reads and the literal read under its own bound, which
    a leg window of `leg_ms` shortens (`_literal_seconds`), no embedding; `scope` is the
    constraint's predicate, None when unconstrained."""
    if not run:
        return []
    traces, prose = _traces(report or query)
    names, pasted_calls = spelled_names(prose, _MAX_NAMES)
    literals = marked_literals(prose, _MAX_LITERALS)
    if not names and not traces and not literals:
        return []
    asks_tests = asks_for_tests(query)
    with code_span("search.definition_leg") as sp:
        frames, named, held = await asyncio.gather(
            _or_nothing(
                "frame",
                _frame_leg(
                    repo,
                    org,
                    ns,
                    model,
                    traces,
                    asks_tests=asks_tests,
                    path_prefix=path_prefix,
                    scope=scope,
                    limit=None if frame_candidates is not None else _MAX_FRAME_DEFINITIONS,
                ),
                work,
            ),
            _or_nothing(
                "name",
                _name_leg(
                    repo,
                    org,
                    ns,
                    model,
                    names,
                    pasted_calls,
                    work=work,
                    # A fluent call can need the same overload check as an assignment.
                    java_methods=java_methods if "=" in prose or ")." in prose else None,
                    script_definitions=script_definitions if "import" in prose else None,
                    asks_tests=asks_tests,
                    long_report=long_report,
                    path_prefix=path_prefix,
                    scope=scope,
                ),
                work,
            ),
            _or_nothing(
                "literal",
                _literal_leg(
                    repo,
                    org,
                    ns,
                    model,
                    literals,
                    seconds=_literal_seconds(leg_ms),
                    work=work,
                    path_prefix=path_prefix,
                    scope=scope,
                ),
                work,
            ),
        )
        if frame_candidates is not None:
            frame_candidates.extend(frames)
            frames = frames[:_MAX_FRAME_DEFINITIONS]
        rows: list[dict[str, Any]] = []
        for key, found in (
            ("frame_definitions", frames),
            ("named_definitions", named),
            ("literal_definitions", held),
        ):
            seen = {str(row["chunk_id"]) for row in rows}
            fresh = [row for row in found if str(row["chunk_id"]) not in seen]
            fresh = fresh[: _MAX_PLACES - len(rows)]
            if fresh:
                work[key] = len(fresh)
            rows += fresh
        span_attrs(sp, results=len(rows))
    return rows


def _lexical_frame_rank(
    row: dict[str, Any],
    by_id: dict[str, int],
    by_scope: dict[tuple[str, str], int],
    fallback: int,
) -> int:
    cid = str(row["chunk_id"])
    if cid in by_id:
        return by_id[cid]
    return by_scope.get((str(row["path"]), str(row["scope"])), fallback)


def prioritize_frame_definitions(
    definition_rows: list[dict[str, Any]],
    frame_candidates: list[dict[str, Any]],
    lexical_rows: list[dict[str, Any]],
    work: dict[str, int],
) -> list[dict[str, Any]]:
    """Order a traceback's matched frames so library frames the lexical leg ranked higher
    beat deeper crash frames that lexical ranked lower or missed (issue #10558). Preserves
    innermost-first order when the lexical leg found none of the frames."""
    frame_count = work.get("frame_definitions", 0)
    if frame_count <= 0 or len(frame_candidates) <= 1 or not lexical_rows:
        return definition_rows
    by_id: dict[str, int] = {}
    by_scope: dict[tuple[str, str], int] = {}
    for rank, row in enumerate(lexical_rows):
        by_id.setdefault(str(row["chunk_id"]), rank)
        by_scope.setdefault((str(row["path"]), str(row["scope"])), rank)
    absent = len(lexical_rows) + 1
    lex_matched = [
        (rank, idx, row)
        for idx, row in enumerate(frame_candidates)
        if (rank := _lexical_frame_rank(row, by_id, by_scope, absent)) < absent
    ]
    if not lex_matched:
        return definition_rows
    lex_matched.sort(key=lambda item: (item[0], item[1]))
    chosen = [row for _, _, row in lex_matched[:_MAX_FRAME_DEFINITIONS]]
    tail = definition_rows[frame_count:]
    rows = list(chosen)
    seen = {str(row["chunk_id"]) for row in rows}
    for row in tail:
        if len(rows) >= _MAX_PLACES:
            break
        cid = str(row["chunk_id"])
        if cid not in seen:
            seen.add(cid)
            rows.append(row)
    work["frame_definitions"] = len(chosen)
    return rows


def _held_definitions(rows: list[dict[str, Any]], ranked: list[CodeUnit]) -> list[CodeUnit]:
    """The units of the definition rows no other leg found, in the leg's order. They
    stay out of the stages that order the ranking, which read the whole pool, so the
    other units score as they do without the leg."""
    pooled = {u.unit_id for u in ranked}
    held = [unit_from_chunk(row) for row in rows if str(row["chunk_id"]) not in pooled]
    for u in held:
        u.via = "definition"
    return held


def _place_definitions(
    ranked: list[CodeUnit], held: list[CodeUnit], rows: list[dict[str, Any]]
) -> list[CodeUnit]:
    """Serve the named definitions directly after the first unit of `ranked`, at its
    score: those the ranking holds in its order, then `held`. A definition says what
    the query names, not what it asks about, so it is level with the best answer and
    never above it; one that is already first stays first. Run last in the ranking:
    the priors, the outcome boost, the reranker and the personal tie-break each order
    units by a score gap, and would move a definition placed before them past the
    first unit. So they order the ranking as they do without the leg, and a held
    definition is not read by them."""
    named = {str(row["chunk_id"]) for row in rows}
    if not named or not ranked:
        return ranked
    top, rest = ranked[0], ranked[1:]
    level = [u for u in rest if u.unit_id in named] + held
    return [
        top,
        *(u.model_copy(update={"score": top.score}) for u in level),
        *(u for u in rest if u.unit_id not in named),
    ]
