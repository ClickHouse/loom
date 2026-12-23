"""code.symbol and code.outline over the files a request sent (`working_files`). A definition
of a sent file is the one its text holds: its lines, its signature, its body. The index row of
the same definition lends the ids that its history, tests and callers are kept under, and the
two together say what the edits changed.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from server.code.app.index import symbol_forms
from server.code.app.index.sent_text import SentFile, SentTree
from server.code.app.symbol.neighbours import _soft
from server.code.app.symbol.resolve import (
    NEAR_LIMIT,
    _is_compiler,
    _joined,
    _near_miss,
    _near_outline_names,
    _parse_file_symbol,
    _parse_location,
    _resolve_symbols,
    definition_key,
    definitions_at_head,
    definitions_at_lines,
    line_candidates,
    owning,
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
from server.code.store.index import CodeRepo
from server.code.store.index.symbol_rank import rank_named
from server.code.store.index.symbols import FUNCTION_KINDS

Row = dict[str, Any]
Place = tuple[str, int, str]  # (path, first line, qualified name) of a sent definition

# What a name finds after every definition of it, as `CodeRepo.symbols_by_name` sorts them
_AFTER_DEFINITIONS = frozenset({"suite", "statement", "section"})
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
    if in_file and in_file[0] in tree.files:
        found = await repo.symbols_by_name(org, ns, in_file[1], path=in_file[0])
    else:
        found = await _resolve_symbols(repo, org, ns, symbol_id=symbol_id, name=name)
    files = tree.files
    if at or in_file:  # a filename constrains the lookup
        paths = {in_file[0], *(str(r["path"]) for r in found)} if in_file else set()
        files = {p: f for p, f in files.items() if p in paths}
    local = in_file[1] if in_file else "" if at or symbol_id else name
    asked = replace(tree, files=files).named(local)
    if symbol_id and not found:  # one that only the text has
        asked = [f.row(s) for f in files.values() for s in f.symbols if s.id == symbol_id]
    elif local and not in_file:
        # a name of many definitions is read cut: the sent ones are found by their ids too
        seen = {sid for r in found for sid in walk_ids(r)}
        by_id = await repo.symbols_by_ids(org, ns, [r["symbol_id"] for r in asked])
        found = [*found, *(r for r in by_id if seen.isdisjoint(walk_ids(r)))]
    hidden = owning([r for r in found if tree.replaces(str(r["path"]))])
    names = {str(r["name"]) for r in hidden}
    forms = [f.row(s) for f in files.values() for s in f.symbols if s.name in names]
    twins = _twins(hidden, forms)
    sent = {_place(r): r for r in [*asked, *(r for r in forms if _place(r) in twins)]}
    rows = _served(tree, found, sent, twins, local)
    changes, known = _changes(tree, hidden, list(sent.values()), twins)
    near: list[Row] = []
    if not rows:
        near = [
            *await _renamed(repo, org, ns, tree, hidden),
            *_named_like(
                files or (tree.files if hidden else {}),
                {bare(local), *names} - {""},
                local if in_file else "",
            ),
        ]
    rows = symbol_forms.mark(rows, "file_symbol") if in_file else rows
    return SentLookup(tree, rows, twins, changes, known, near)


async def _at_line(
    repo: CodeRepo, org: str, ns: str, tree: SentTree, file: SentFile, line: int
) -> SentLookup:
    """The innermost definitions around `line` of a sent file, from its text alone. The index
    only lends them their ids."""
    here = [file.row(s) for s in file.symbols if s.kind in FUNCTION_KINDS]
    around = definitions_at_lines(here, [line])[line]
    if not around:
        return SentLookup(tree, [], {}, (), True, line_candidates(here, line))
    twins = _twins(await definitions_at_head(repo, org, ns, [file.path]), here)
    hidden = [twins[p] for r in around if (p := _place(r)) in twins]
    rows = [_lend_ids(r, twins) for r in around]
    return SentLookup(tree, rows, twins, *_changes(tree, hidden, around, twins))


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
        *(r for r in fresh if r["kind"] not in _AFTER_DEFINITIONS),
        *rows,
        *(r for r in fresh if r["kind"] in _AFTER_DEFINITIONS),
    ]
    return rank_named(rows, name if "::" in name else name.replace(".", "::")) if name else rows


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


def _changes(
    tree: SentTree, indexed: list[Row], sent: list[Row], twins: Mapping[Place, Row]
) -> tuple[tuple[OverlayChange, ...], bool]:
    """(what the edits did to the definitions `indexed`, whose sent forms are among `sent`;
    whether the text says it of each). Of one that only the compiler sees, such as a function
    a macro defines, a parse does not say that it is gone. A definition whose index row starts
    at the line of its name is compared by that line of the text, not by a decorator's or a
    return type's above it."""
    forms = {id(twins[p]): r for r in sent if (p := _place(r)) in twins}
    was: dict[str, list[Definition]] = defaultdict(list)
    now: dict[str, list[Definition]] = defaultdict(list)
    at_name: set[tuple[str, str]] = set()  # (path, name) of a sent definition
    known = True
    for old in indexed:
        new = forms.get(id(old))
        if new is None and _is_compiler(old) and not (_joined(old) or old.get("parsed")):
            known = False
            continue
        name = _definition(new or old).name  # the tiers can spell it differently
        was[str(old["path"])].append(replace(_definition(old), name=name))
        if new is not None and starts_at_name(old):
            at_name.add((str(new["path"]), name))
    for new in sent:
        path, form = str(new["path"]), _definition(new)
        if (path, form.name) in at_name:
            form = replace(form, start=tree.files[path].name_line(new))
        now[path].append(form)
    paths = sorted(was.keys() | now.keys())
    return tuple(c for p in paths for c in definition_changes(p, was[p], now[p])), known


def _definition(row: Row) -> Definition:
    return Definition(
        name=norm(str(row["qualified_name"])),
        symbol_id=str(row["symbol_id"]),
        kind=str(row["kind"]),
        start=int(row["start_line"]),
        end=int(row["end_line"]),
    )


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
        now = {_definition(r): r for r in map(file.row, file.symbols)}
        forms = counterparts(path, [_definition(r) for r in rows], now)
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


def outline_changes(
    tree: SentTree, indexed: list[Row], sent: list[Row]
) -> tuple[tuple[OverlayChange, ...], bool]:
    """`_changes` of the declarations of a replaced file: `indexed` and `sent` are its
    outline in the two versions. A compiler row the parser has no row at can be one of an older
    file, so it counts only where the parser has none at all."""
    was = [r for r in indexed if r["parsed"]] or indexed
    return _changes(tree, was, sent, _twins(was, sent))
