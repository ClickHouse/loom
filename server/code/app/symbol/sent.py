"""code.symbol and code.outline over the files a request sent (`working_files`). A definition
of a sent file is the one its text holds: its lines, its signature, its body. The index row of
the same definition lends the ids that its history, tests and callers are kept under, and the
two together say what the edits changed.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from server.code.app.index import pr_overlay as po
from server.code.app.index import symbol_forms
from server.code.app.index.sent_text import SentFile, SentTree
from server.code.app.symbol.neighbours import _soft
from server.code.app.symbol.resolve import (
    NEAR_LIMIT,
    _extent,
    _is_compiler,
    _joined,
    _near_miss,
    _near_outline_names,
    _parse_file_symbol,
    _parse_location,
    _resolve_symbols,
    definition_key,
    definitions_at_lines,
    is_partial_path,
    lent_definitions,
    line_candidates,
    starts_at_name,
    walk_ids,
)
from server.code.domain.index.overlay_merge import (
    Definition,
    OverlayChange,
    bare,
    counterparts,
    definition_changes,
    norm,
    one_target,
)
from server.code.domain.python_names import root_qualified_name
from server.code.store.index import CodeRepo
from server.code.store.index.symbol_rank import _prefer_scip, rank_named
from server.code.store.index.symbols import AFTER_DEFINITIONS, FUNCTION_KINDS, NAME_ROWS

Row = dict[str, Any]
Place = tuple[str, int, str]  # (path, first line, qualified name) of a sent definition

# What the index row of a definition lends to its sent form
_LENT = ("symbol_id", "tier_ids", "overload_ids", "resolved_by")


@dataclass(frozen=True, slots=True)
class SentLookup:
    """What a lookup finds in the checkout."""

    tree: SentTree
    rows: list[Row]  # the definitions, those of a sent file in tier `overlay`
    twins: Mapping[Place, Row]  # the index row of a sent definition that has one
    changes: tuple[OverlayChange, ...]
    known: bool  # the text said of each index row whether its definition is still there
    near: list[Row] = field(default_factory=list)  # sent candidates, when there are no rows

    def as_indexed(self, rows: list[Row]) -> list[Row]:
        """`rows` as the index holds them, for the reads of what is kept about indexed code
        (history, tests, uses). A definition only the text has stays as sent."""
        return [self.twins.get(_place(r), r) for r in rows]

    def candidates(self, indexed: list[Row]) -> list[Row]:
        """`near`, then the candidates the index gives in files the edits leave alone."""
        kept = [r for r in indexed if not self.tree.replaces(r["path"])]
        return list({_place(r): r for r in [*self.near, *kept]}.values())[:NEAR_LIMIT]


async def sent_lookup(
    repo: CodeRepo, org: str, ns: str, tree: SentTree, *, symbol_id: str, name: str
) -> SentLookup:
    """The definitions of `symbol_id` or `name` in the checkout: those of a replaced file from
    its text, any other from the index."""
    at = None if symbol_id else _parse_location(name)
    in_file = None if symbol_id or at else _parse_file_symbol(name)
    if at and at[0] in tree.files:
        return await _at_line(repo, org, ns, tree, tree.files[at[0]], at[1])
    path = (at or in_file or ("",))[0]
    if symbol_id:
        found = await _by_id(repo, org, ns, tree, symbol_id)
    elif in_file and path in tree.files:
        found = await repo.symbols_by_name(org, ns, in_file[1], path=path)
    else:
        found = await _resolve_symbols(repo, org, ns, symbol_id="", name=name)
    paths = {path, *(str(r["path"]) for r in found)}
    known = all(map(tree.compared, paths))
    scope = tree  # the replaced files the definition can be in: a filename constrains them
    if path:
        if in_file:
            ending, sure = await _sent_ending(repo, org, ns, tree, path, name)
            paths |= ending
            known = known and sure
        files = {p: f for p, f in tree.files.items() if p in paths}
        scope = replace(tree, files=files, deleted=tree.deleted & paths)
    local = in_file[1] if in_file else "" if at or symbol_id else name
    asked = scope.named(local)
    if symbol_id and not found:  # one that only the text has
        asked = [f.row(s) for f in tree.files.values() for s in f.symbols if s.id == symbol_id]
    elif asked and not in_file:
        # the text has the very name: what the index bound by a looser form is another's
        found = [r for r in found if not r.get("resolved_by")]
    if local and len(found) >= NAME_ROWS // 2:  # a row can stand for one of each tier
        found = await _uncut(repo, org, ns, scope, found, local)
        known = known and len(scope.deleted) <= po.DELETED_MAX
    hidden, doubtful = _definitions([r for r in found if tree.replaces(str(r["path"]))])
    names = {str(r["name"]) for r in hidden}
    forms = [f.row(s) for f in scope.files.values() for s in f.symbols if s.name in names]
    twins = _twins(hidden, forms)
    sent = {_place(r): r for r in [*asked, *(r for r in forms if _place(r) in twins)]}
    rows = _served(tree, found, sent, twins, local)
    changes, compared = await _changes(
        repo, org, ns, tree, hidden, doubtful, list(sent.values()), twins
    )
    near: list[Row] = []
    if not rows:
        near = [
            *await _renamed(repo, org, ns, tree, hidden),
            *_named_like(
                scope.files or (tree.files if hidden else {}),
                {bare(local), *names} - {""},
                local if in_file else "",
            ),
        ]
    rows = symbol_forms.mark(rows, "file_symbol") if in_file else rows
    return SentLookup(tree, rows, twins, changes, known and compared, near)


async def _at_line(
    repo: CodeRepo, org: str, ns: str, tree: SentTree, file: SentFile, line: int
) -> SentLookup:
    """The innermost definitions around `line` of a sent file, from its text alone. The index
    only lends them their ids. For a line in none, nothing is compared."""
    here = [file.row(s) for s in file.symbols if s.kind in FUNCTION_KINDS]
    around = definitions_at_lines(here, [line])[line]
    if not around:
        return SentLookup(tree, [], {}, (), False, line_candidates(here, line))
    indexed = await lent_definitions(repo, org, ns, [file.path], kinds=FUNCTION_KINDS)
    # with their namesakes: which of two overloads is new shows only beside the other
    names = {r["name"] for r in around}
    here = [r for r in here if r["name"] in names]
    hidden, doubtful = _definitions([r for r in indexed if r["name"] in names])
    twins = _twins(hidden, here)
    changes, known = await _changes(repo, org, ns, tree, hidden, doubtful, here, twins)
    asked = {norm(str(r["qualified_name"])) for r in around}
    changes = tuple(c for c in changes if c.callee in asked)
    return SentLookup(tree, [_lend_ids(r, twins) for r in around], twins, changes, known)


async def _by_id(repo: CodeRepo, org: str, ns: str, tree: SentTree, symbol_id: str) -> list[Row]:
    """The index rows of `symbol_id`. The id of the compiler tier finds that tier's row alone,
    so in a replaced file the definition is read by its name too, for the parser's half."""
    out: list[Row] = []
    for r in await repo.symbols_by_ids(org, ns, [symbol_id]):
        if _compiler_only(r) and tree.replaces(str(r["path"])):
            named = await repo.symbols_by_name(org, ns, str(r["name"]), path=str(r["path"]))
            r = next((n for n in named if symbol_id in walk_ids(n)), r)
        out.append(r)
    return out


async def _sent_ending(
    repo: CodeRepo, org: str, ns: str, tree: SentTree, path: str, written: str
) -> tuple[set[str], bool]:
    """(the one sent file that `path`, of the name `written`, is the end of: the index lacks a
    definition that only its text has, or the whole file; whether the lookup read every
    edited file `path` can mean). Of two files that end with it, in the text or in the index,
    none is taken, as without sent files."""
    edited = [*tree.files, *tree.deleted, *tree.unused, *tree.moved]
    ends = {p for p in edited if p.endswith(f"/{path}")}
    whole = not ends or path in tree.files
    if whole or not await is_partial_path(repo, org, ns, path, written=written):
        return set(), True
    sent = ends & tree.files.keys()
    indexed = (await repo.paths_by_suffix(org, ns, [path], limit=2)).get(path, [])
    if len(sent) > 1 or len(indexed) > 1:
        return set(), False
    return sent, all(map(tree.compared, ends))


async def _uncut(
    repo: CodeRepo, org: str, ns: str, scope: SentTree, found: list[Row], name: str
) -> list[Row]:
    """`found`, the index rows of a name so common that its read can have been cut, then the
    rows of `name` it lacks in the replaced files of `scope`. A row it has keeps its place."""
    paths = [*scope.files, *sorted(scope.deleted)[: po.DELETED_MAX]]
    compiler, parser = await asyncio.gather(
        repo.live_symbols_for_paths(org, ns, paths, "scip"),
        repo.live_symbols_for_paths(org, ns, paths, "treesitter"),
    )
    named = [
        r
        for tier in (compiler, parser)
        for rows in tier.values()
        for r in rows
        if _is_named(r, name)
    ]
    own = sorted(_prefer_scip(named), key=_place)
    # the cut can have left one tier's row of a definition: the row read here is of both
    whole = {(str(r["path"]), sid): r for r in own for sid in walk_ids(r)}
    kept = [whole.get((str(r["path"]), str(r["symbol_id"])), r) for r in found]
    return list({id(r): r for r in [*kept, *own]}.values())


def _is_named(row: Row, name: str) -> bool:
    """Whether `CodeRepo.symbols_by_name` finds the index row `row` by `name`."""
    scoped = _scoped(name)
    if row["qualified_name"] == scoped:
        return True
    if (root := root_qualified_name(scoped)) and row["qualified_name"] == root:
        return True
    if not po.scoped_key_matches(row["name"], row.get("kind", ""), scoped):
        return False
    ends = f"::{name}", f"::{scoped}"
    return row["name"] == name or f"::{row['qualified_name']}".endswith(ends)


def _scoped(name: str) -> str:
    """`name` as the index separates its parts; a Python name can be written with dots."""
    return name if "::" in name else name.replace(".", "::")


def _served(
    tree: SentTree,
    found: list[Row],
    sent: Mapping[Place, Row],
    twins: Mapping[Place, Row],
    name: str,
) -> list[Row]:
    """The definitions in the index's order, each sent one in its index row's place and those
    only the text has before them, ranked as the lookup ranks a name."""
    places = {id(old): place for place, old in twins.items()}
    rows: list[Row] = []
    for r in found:
        if id(r) in places:
            rows.append(_lend_ids(sent[places[id(r)]], twins))
        elif not tree.replaces(str(r["path"])):
            rows.append(r)
    fresh = [r for place, r in sent.items() if place not in twins]
    rows = [
        *(r for r in fresh if r["kind"] not in AFTER_DEFINITIONS),
        *rows,
        *(r for r in fresh if r["kind"] in AFTER_DEFINITIONS),
    ]
    return rank_named(rows, _scoped(name)) if name else rows


def _place(row: Row) -> Place:
    return str(row["path"]), int(row["start_line"]), str(row["qualified_name"])


def _lend_ids(row: Row, twins: Mapping[Place, Row]) -> Row:
    old = twins.get(_place(row), {})
    return {**row, **{k: old[k] for k in _LENT if old.get(k)}}


# ---- the two versions of a definition ------------------------------------------


def _twins(indexed: Iterable[Row], sent: Iterable[Row]) -> dict[Place, Row]:
    """The index row of each of `sent` that is a definition of the index too: the row of its
    name and signature, else of its qualified name, in its own file, else one of the very
    same name in another."""
    olds: dict[str, list[Row]] = defaultdict(list)
    news: dict[str, list[Row]] = defaultdict(list)
    for r in sorted(indexed, key=lambda r: int(r["start_line"])):
        olds[str(r["name"])].append(r)
    for r in sorted(sent, key=lambda r: int(r["start_line"])):
        news[str(r["name"])].append(r)
    out: dict[Place, Row] = {}
    for name, left in olds.items():
        free = news[name]
        for same in (_same_id, _same_name):
            for near in (_same_file, _very_name):
                unpaired = []
                for old in left:
                    alike = (r for r in free if near(old, r) and same(old, r))
                    if (new := next(alike, None)) is None:
                        unpaired.append(old)
                    else:
                        free.remove(new)
                        out[_place(new)] = old
                left = unpaired
    return out


def _same_file(old: Row, new: Row) -> bool:
    return bool(old["path"] == new["path"])


def _very_name(old: Row, new: Row) -> bool:
    """Whether two rows of different files have one name as written: `definition_key` and the
    parser's id do not say which file a file-local name is of."""
    return norm(str(old["qualified_name"])) == norm(str(new["qualified_name"]))


def _same_id(old: Row, new: Row) -> bool:
    return new["symbol_id"] in walk_ids(old)


def _same_name(old: Row, new: Row) -> bool:
    """Whether two rows of a file have one qualified name, which the tiers can spell
    differently."""
    if norm(definition_key(old)) == norm(definition_key(new)):
        return True
    return _is_compiler(old) and one_target(str(old["qualified_name"]), str(new["qualified_name"]))


def _compiler_only(row: Row) -> bool:
    """An index row that stands for no parser row. It can be of an older file than the
    parser's rows are, or of a definition no parse shows, such as one a macro makes."""
    return _is_compiler(row) and not (_joined(row) or row.get("parsed"))


def _definitions(rows: list[Row]) -> tuple[list[Row], list[Row]]:
    """(the index rows `rows` with one per definition: a compiler row beside the parser's of
    its name is left out; those left out that can be of a definition no parse shows)."""
    parsed: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in rows:
        if not _compiler_only(r):
            parsed[str(r["path"]), str(r["name"])].append(r)
    kept: list[Row] = []
    doubtful: list[Row] = []
    for r in rows:
        named = parsed.get((str(r["path"]), str(r["name"])), []) if _compiler_only(r) else []
        beside = [p for p in named if _same_name(r, p)]
        if not beside:
            kept.append(r)
        elif not any(_is_of(r, p) for p in beside):
            doubtful.append(r)
    return kept, doubtful


def _is_of(compiled: Row, parsed: Row) -> bool:
    """Whether the compiler row `compiled` is surely of the definition `parsed` of its name:
    both tiers gave it one id, or the row's line is in it. Any other row can be of an older
    file or of an overload that a macro makes."""
    first, last = _extent(parsed)
    shared = parsed.get("tier_ids") or [parsed["symbol_id"]]
    return shared == [compiled["symbol_id"]] or first <= _extent(compiled)[0] <= last


async def _changes(
    repo: CodeRepo,
    org: str,
    ns: str,
    tree: SentTree,
    indexed: list[Row],
    doubtful: list[Row],
    sent: list[Row],
    twins: Mapping[Place, Row],
) -> tuple[tuple[OverlayChange, ...], bool]:
    """(what the edits did to the definitions `indexed`, whose sent forms are among `sent`;
    whether the text says it of each). It does not of one the index can have only in another
    file (`_held_elsewhere`), nor of a `_compiler_only` one that is gone or on another line,
    nor of a `doubtful` one (`_definitions`), which a sent one without an index row can be.
    A definition whose index row starts at the line of its name is compared by that line of
    the text, not by a decorator's or a return type's above it."""
    now = {_place(r): po.row_definition(r) for r in sent}
    unsure = await _held_elsewhere(repo, org, ns, tree, sent, twins)
    unsure |= {
        p
        for r in sent
        if (p := _place(r)) not in twins
        and any(d["name"] == r["name"] and _same_file(d, r) and _same_name(d, r) for d in doubtful)
    }
    forms = {id(twins[p]): r for r in sent if (p := _place(r)) in twins}
    was: dict[str, list[Definition]] = defaultdict(list)
    lost = False  # a definition the text does not show, whether it is there or not
    for old in indexed:
        path, form, new = str(old["path"]), po.row_definition(old), forms.get(id(old))
        if new is None:
            if _compiler_only(old):
                lost = True
            else:
                was[path].append(form)
            continue
        place = _place(new)
        if starts_at_name(old):
            now[place] = replace(now[place], start=tree.files[place[0]].name_line(new))
        if _compiler_only(old) and (path, form.start) != (place[0], now[place].start):
            unsure.add(place)
        else:  # the tiers can spell its name differently
            was[path].append(replace(form, name=now[place].name))
    text: dict[str, list[Definition]] = defaultdict(list)
    for place, form in now.items():
        if place not in unsure:
            text[place[0]].append(form)
    paths = sorted(was.keys() | text.keys())
    changes = (c for p in paths for c in definition_changes(p, was[p], text[p]))
    return tuple(changes), not (lost or unsure or doubtful)


async def _held_elsewhere(
    repo: CodeRepo,
    org: str,
    ns: str,
    tree: SentTree,
    sent: list[Row],
    twins: Mapping[Place, Row],
) -> set[Place]:
    """Those of `sent` that the index has only in another file, when that does not say whether
    they are new. A C or C++ name holds no file: of the files that each define a `main` or a
    `static` of one signature, the index has a row for one. So a definition that can be its
    file's own (`SentFile.file_local`) is unsure beside a row of any other file. Another
    definition is unsure while the row's file still has it: once it has not, it moved."""
    here = {_in_file(r) for r in sent if (old := twins.get(_place(r))) and _same_file(old, r)}
    moved = {_in_file(r) for r in sent if _place(r) in twins} - here
    fresh = [r for r in sent if _in_file(r) not in here]
    if not fresh:
        return set()
    local = {
        _in_file(r)
        for path, file in tree.files.items()
        for r in file.file_local([r for r in fresh if r["path"] == path])
    }
    rest = [r for r in fresh if _in_file(r) not in local | moved]
    ids = {r["symbol_id"] for r in rest}
    left = {p for p, f in tree.files.items() if ids.isdisjoint(s.id for s in f.symbols)}
    anywhere, held = await asyncio.gather(
        repo.ids_defined_outside(org, ns, _keys(r for r in fresh if _in_file(r) in local), ()),
        repo.ids_defined_outside(org, ns, _keys(rest), left | tree.deleted),
    )
    unsure = local & moved | {k for k in local if k[1] in anywhere}
    unsure |= {_in_file(r) for r in rest if r["symbol_id"] in held}
    return {_place(r) for r in fresh if _in_file(r) in unsure}


def _in_file(row: Row) -> tuple[str, str]:
    """What a definition and its repeats in one file share."""
    return str(row["path"]), str(row["symbol_id"])


def _keys(rows: Iterable[Row]) -> list[tuple[str, str]]:
    return list({(str(r["qualified_name"]), str(r["symbol_id"])) for r in rows})


async def _renamed(repo: CodeRepo, org: str, ns: str, tree: SentTree, gone: list[Row]) -> list[Row]:
    """As candidates, the sent definitions that stand where those of `gone` stood."""
    paths = list(dict.fromkeys(p for r in gone if (p := str(r["path"])) in tree.files))
    if not paths:
        return []
    ids = {sid for r in gone for sid in walk_ids(r)}
    indexed = await _soft(repo.live_symbols_for_paths(org, ns, paths, "treesitter"), {})
    out: list[Row] = []
    for path, rows in indexed.items():
        file = tree.files[path]
        now = {po.row_definition(r): r for r in map(file.row, file.symbols)}
        forms = counterparts(path, map(po.row_definition, rows), now)
        out += [_near_miss(now[new]) for old, new in forms.items() if old.symbol_id in ids]
    return out


def _named_like(files: Mapping[str, SentFile], names: set[str], written: str) -> list[Row]:
    """As candidates, the definitions of `files` whose name holds one of `names`, the shortest
    first; without one, those spelled nearly as `written`."""
    wanted = [n.casefold() for n in names]
    every = [(f, s) for f in files.values() for s in f.symbols]
    held = [f.row(s) for f, s in every if any(n in s.name.casefold() for n in wanted)]
    held.sort(key=lambda r: (len(r["name"]), r["qualified_name"]))
    if not held and written:
        held = _near_outline_names([f.row(s) for f, s in every], written, limit=NEAR_LIMIT)
    return [_near_miss(r) for r in held[:NEAR_LIMIT]]


# ---- an outline ----------------------------------------------------------------


async def outline_changes(
    repo: CodeRepo, org: str, ns: str, tree: SentTree, indexed: list[Row], sent: list[Row]
) -> tuple[tuple[OverlayChange, ...], bool]:
    """`_changes` of the declarations of a replaced file: `indexed` and `sent` are its
    outline in the two versions."""
    was, doubtful = _definitions(indexed)
    return await _changes(repo, org, ns, tree, was, doubtful, sent, _twins(was, sent))
