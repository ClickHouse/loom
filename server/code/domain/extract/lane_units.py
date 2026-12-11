"""What the lanes cut on their own symbol spans share.

The protobuf and Go-template lanes read their files with hand-written
scanners: `ParsedFile.tree` stays None, so `chunker.chunk_file` would fall
back to line windows and `edges_treesitter.extract_edges_and_misses` would
walk no call sites. The two helpers here give such a lane the shape the
grammar lanes get for free:

  * `span_chunks` — chunks cut on the lane's own symbol spans (one unit per
    top-level block, a file header, the leftovers as windows), in the
    chunker's `Chunk` shape and ordinal rule, so the chunk stage writes and
    key-diffs them like any other file's;
  * `bind_sites` — the reference binder: a lane lists (line, name, kind)
    sites, with the symbol each is read in when its tree knows it, names a
    rule per kind (edge kind, target symbol kinds, whether the
    repository-unique rung is allowed), and the reference ladder
    binds them — same-file unique at 1.0, repository-unique at 0.6, nothing
    when ambiguous or unknown.

Outside the extractor stamp with the lane modules: neither `chunker.py` nor
`edges_treesitter.py` changes for a new lane. That is why the Ruby lane, which
has a grammar, takes its chunks and edges from here too.
"""

from __future__ import annotations

import functools
import heapq
import io
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain.extract.chunker import (
    Chunk,
    _assign_ordinals,
    _doc_rows,
    _split_oversized,
)
from server.code.domain.extract.edges_treesitter import REPO_WIDE_CONFIDENCE, Edge
from server.code.domain.extract.lang_sql_model import STATEMENT_KIND
from server.code.domain.extract.treesitter import ParsedFile, Symbol

_MIN_CHUNK_CHARS = 40  # the chunker's floor for a body / leftover chunk
_HEADER_MIN_CHARS = 10  # and its lower floor for a header

Site = tuple[int, str, str]  # (1-indexed line, bare name, site kind)
# a site and the index in `pf.symbols` of the symbol its tree reads it in, -1 for none
OwnedSite = tuple[int, str, str, int]


@dataclass(frozen=True)
class SiteRule:
    """How one kind of site binds: the edge it records, the symbol kinds it may land on,
    whether a repository-unique definition counts, and whether the caller's own definition
    of the name makes a same-file one ambiguous."""

    edge_kind: str
    target_kinds: frozenset[str]
    allow_repo_wide: bool = True
    caller_counts: bool = False


def _top_level(symbols: list[Symbol], kinds: frozenset[str] | None = None) -> list[Symbol]:
    """The symbols of `kinds` (any kind when None) no other of them encloses, in file
    order. One that starts on the last line of the previous block and runs past it
    (`end; def b`) is a block of its own."""
    ordered = sorted(
        (s for s in symbols if kinds is None or s.kind in kinds),
        key=lambda s: (s.start_line, -s.end_line),
    )
    out: list[Symbol] = []
    end = 0
    for s in ordered:
        if s.start_line < end or s.end_line <= end:
            continue  # inside the previous top-level block
        out.append(s)
        end = s.end_line
    return out


def _lane_symbols(pf: ParsedFile) -> list[Symbol]:
    """The lane's own symbols: those of the SQL a file runs follow them, statements first
    (`ingest_parse._join_island_symbols`)."""
    own = next((i for i, s in enumerate(pf.symbols) if s.kind == STATEMENT_KIND), len(pf.symbols))
    return pf.symbols[:own]


def _comment_run_above(
    src_lines: list[str],
    start: int,
    leaders: tuple[str, ...],
    blocks: tuple[tuple[str, str], ...] = (),
) -> int:
    """First line (1-indexed) of the comment run directly above `start` —
    line comments by their leaders, block comments by their (opener,
    closer) pairs — or `start` when there is none."""
    i = start - 1  # 1-indexed line above
    while i >= 1:
        s = src_lines[i - 1].strip()
        if not s:
            break
        opener = next((o for o, c in blocks if s.endswith(c)), None)
        if opener is not None:
            j = i
            while j >= 1 and opener not in src_lines[j - 1]:
                j -= 1
            if j < 1:
                break
            i = j - 1
            continue
        if s.startswith(leaders):
            i -= 1
            continue
        break
    return i + 1


DEFAULT_COMMENT_LEADERS: tuple[str, ...] = ("//", "/*", "*")


def lane_leader(comment_leaders: Sequence[str]) -> str:
    """The leader a lane's continuation pieces are written with: its first comment leader."""
    return comment_leaders[0] if comment_leaders else "//"


# The lanes cut on their symbol spans and bound by their reference sites: those without a
# grammar, and Ruby, which stays out of the stamped chunker and edge walker
LANE_UNIT_LANGS: frozenset[str] = frozenset(
    {"proto", "thrift", "gotemplate", "hcl", "k8s", "jsonnet", "lua", "graphql", "ruby"}
)


def lane_module(lang: str) -> Any:
    """The lane module of a `LANE_UNIT_LANGS` lane: `parse_*`, `reference_sites`,
    `SITE_RULES`, `CHUNK_OPTIONS`, `wanted_paths` / `resolve_imports` for a lane with
    imports, and `facets` for one with facet rows."""
    from server.code.domain.extract import lang_gotemplate, lang_hcl, lang_k8s, lang_proto

    if lang == "hcl":
        return lang_hcl
    if lang == "k8s":
        return lang_k8s
    if lang == "jsonnet":
        from server.code.domain.extract import lang_jsonnet

        return lang_jsonnet
    if lang == "lua":
        from server.code.domain.extract import lang_lua

        return lang_lua
    if lang == "thrift":
        from server.code.domain.extract import lang_thrift

        return lang_thrift
    if lang == "graphql":
        from server.code.domain.extract import lang_graphql

        return lang_graphql
    if lang == "ruby":
        from server.code.domain.extract import lang_ruby

        return lang_ruby
    return lang_proto if lang == "proto" else lang_gotemplate


def lane_leaders() -> frozenset[str]:
    """The continuation leader of every `LANE_UNIT_LANGS` lane, from its `CHUNK_OPTIONS`."""
    return frozenset(
        lane_leader(lane_module(lang).CHUNK_OPTIONS.get("comment_leaders", DEFAULT_COMMENT_LEADERS))
        for lang in LANE_UNIT_LANGS
    )


def span_chunks(
    pf: ParsedFile,
    max_chars: int = 6000,
    *,
    comment_leaders: tuple[str, ...] = DEFAULT_COMMENT_LEADERS,
    comment_blocks: tuple[tuple[str, str], ...] = (("/*", "*/"),),
    header_prefixes: tuple[str, ...] = (),
    unit_kinds: frozenset[str] | None = None,
) -> list[Chunk]:
    """Chunks for a `LANE_UNIT_LANGS` file: one `function` chunk per top-level
    symbol block (its leading comment run attached, oversize blocks split
    on line boundaries), a `file_header` chunk for the leading run of
    header lines (`header_prefixes`, comments, blanks), and every leftover
    run of lines as an `other` chunk. Symbols that sit inside another
    symbol's span (a nested message, an rpc inside a service) ride the
    enclosing block's chunk and are listed in its `symbol_ids`. A block
    comment (`comment_blocks`: opener / closer pairs, `{{/* … */}}` for a
    template) directly above a unit rides the unit like a line comment. With
    `unit_kinds`, only symbols of those kinds are units (a Ruby method, not the
    class around it), and every other line with text is in a chunk: the lines
    between two units are one `other` chunk however short, blank lines inside
    it included."""
    text = pf.source.decode("utf-8", "replace")
    src_lines = list(io.StringIO(text, newline="\n"))  # Parser coordinates count LF.
    covered = [False] * (len(src_lines) + 2)
    leader = lane_leader(comment_leaders)
    chunks = _unit_chunks(
        pf,
        src_lines,
        covered,
        max_chars,
        leader,
        comment_leaders,
        comment_blocks,
        unit_kinds,
    )
    header = _header_chunk(pf, src_lines, covered, (*header_prefixes, *comment_leaders))
    if header is not None:
        chunks.append(header)
    keep_all = unit_kinds is not None
    chunks.extend(_leftover_chunks(pf, src_lines, covered, keep_all, max_chars, leader))
    chunks.sort(key=lambda c: (c.start_line, c.end_line))
    _assign_ordinals(chunks)
    return chunks


def _unit_chunks(
    pf: ParsedFile,
    src_lines: list[str],
    covered: list[bool],
    max_chars: int,
    leader: str,
    comment_leaders: tuple[str, ...],
    comment_blocks: tuple[tuple[str, str], ...],
    unit_kinds: frozenset[str] | None,
) -> list[Chunk]:
    """One `function` chunk per top-level symbol block, comment run attached."""
    n = len(src_lines)
    chunks: list[Chunk] = []
    by_start = sorted(pf.symbols, key=lambda s: s.start_line)
    starts = [s.start_line for s in by_start]
    prev_end = 0
    for top in _top_level(_lane_symbols(pf), unit_kinds):
        start = _comment_run_above(src_lines, top.start_line, comment_leaders, comment_blocks)
        # a comment above a unit that starts on the previous one's last line is that unit's
        start = max(1, min(max(start, prev_end + 1), top.start_line))
        end = min(top.end_line, n)
        prev_end = top.end_line
        if end < start:
            continue
        # units share a line at most, so each symbol is read for two units at most
        held = by_start[bisect_left(starts, top.start_line) : bisect_right(starts, top.end_line)]
        inner = [s.id for s in held if s is not top and s.end_line <= top.end_line]
        ids = [top.id, *dict.fromkeys(inner)]
        content = "".join(src_lines[start - 1 : end])
        for i in range(start, end + 1):
            covered[i] = True
        header = src_lines[top.start_line - 1]
        pieces = (
            [(content, start, end)]
            if len(content) <= max_chars
            else _split_oversized(content, header, start, max_chars, leader=leader)
        )
        # the comment run this chunk attached above the unit is the unit's doc: the record
        # a calibration probe reads, so it never has to guess a comment from the text
        run = (start, top.start_line - 1) if top.doc_comment.strip() else (0, 0)
        for index, (piece, s_ln, e_ln) in enumerate(pieces):
            chunks.append(
                Chunk(
                    path=pf.path,
                    scope=top.qualified_name,
                    kind="function",
                    start_line=s_ln,
                    end_line=e_ln,
                    content=piece,
                    symbol_ids=ids,
                    doc_lines=_doc_rows("", s_ln, e_ln, span=run, continuation=index > 0),
                )
            )
    return chunks


def _header_chunk(
    pf: ParsedFile,
    src_lines: list[str],
    covered: list[bool],
    prefixes: tuple[str, ...],
) -> Chunk | None:
    """The leading run of header / comment / blank lines, stopping at the
    first line a unit already covers (a unit's doc comment is the unit's)."""
    header_end = 0
    for i, ln in enumerate(src_lines):
        s = ln.strip()
        if covered[i + 1]:
            break
        if s == "" or s.startswith(prefixes):
            header_end = i + 1
            if header_end > 200:
                break
        else:
            break
    if not header_end or covered[1]:
        return None
    head = "".join(src_lines[:header_end])
    if len(head.strip()) < _HEADER_MIN_CHARS:
        return None
    for i in range(1, header_end + 1):
        covered[i] = True
    return Chunk(
        path=pf.path, scope="", kind="file_header", start_line=1, end_line=header_end, content=head
    )


def _leftover_chunks(
    pf: ParsedFile,
    src_lines: list[str],
    covered: list[bool],
    keep_all: bool,
    max_chars: int,
    leader: str,
) -> list[Chunk]:
    """Every uncovered run of non-blank lines as an `other` chunk of at least the floor;
    with `keep_all`, every uncovered run with text, blank lines inside it included."""
    n = len(src_lines)
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for i in range(1, n + 1):
        uncovered = not covered[i] and (keep_all or src_lines[i - 1].strip() != "")
        if uncovered and run_start is None:
            run_start = i
        boundary = (not uncovered) or i == n
        if run_start is not None and boundary:
            runs.append((run_start, i if (uncovered and i == n) else i - 1))
            run_start = None
    chunks: list[Chunk] = []
    for a, b in runs:
        while a <= b and not src_lines[a - 1].strip():
            a += 1
        while b >= a and not src_lines[b - 1].strip():
            b -= 1
        content = "".join(src_lines[a - 1 : b])
        if a > b or (len(content.strip()) < _MIN_CHUNK_CHARS and not keep_all):
            continue
        pieces = (
            [(content, a, b)]
            if len(content) <= max_chars
            else _split_oversized(content, src_lines[a - 1], a, max_chars, leader=leader)
        )
        for piece, s_ln, e_ln in pieces:
            chunks.append(
                Chunk(
                    path=pf.path,
                    scope="",
                    kind="other",
                    start_line=s_ln,
                    end_line=e_ln,
                    content=piece,
                )
            )
    return chunks


def _enclosing_by_line(pf: ParsedFile, lines: set[int]) -> dict[int, Symbol]:
    """The innermost symbol around each line (the first of two alike spans), in one sweep.
    The SQL a file runs gives none: a call written in it is its method's."""
    starts = sorted((s.start_line, i) for i, s in enumerate(_lane_symbols(pf)))
    open_spans: list[tuple[int, int]] = []  # (span length, index in pf.symbols)
    out: dict[int, Symbol] = {}
    k = 0
    for line in sorted(lines):
        while k < len(starts) and starts[k][0] <= line:
            s = pf.symbols[starts[k][1]]
            heapq.heappush(open_spans, (s.end_line - s.start_line, starts[k][1]))
            k += 1
        while open_spans and pf.symbols[open_spans[0][1]].end_line < line:
            heapq.heappop(open_spans)
        if open_spans:
            out[line] = pf.symbols[open_spans[0][1]]
    return out


def bind_sites(
    pf: ParsedFile,
    sites: Sequence[Site | OwnedSite],
    name_table: dict[str, list[tuple[str, str, str]]],
    rules: dict[str, SiteRule],
) -> list[Edge]:
    """Edges for the sites under `rules`: from an `OwnedSite`'s owner or a `Site`'s innermost
    enclosing symbol, to the lane's same-file unique definition of a target kind at 1.0 (one
    qualified name, which a file may write twice, as Ruby reopens a class),
    else the repository-unique candidate (`name_table`: bare name →
    [(symbol_id, qualified_name, kind)], already gated to the lane's
    language class) at `REPO_WIDE_CONFIDENCE` when the rule allows it,
    else nothing. A site with no enclosing symbol, a name that stays
    ambiguous, a self-reference and a repeat of one (edge, source, target,
    line) record nothing. An object the file's SQL creates is no target."""
    own = _lane_symbols(pf)
    sql_ids = {s.id for s in pf.symbols[len(own) :]}
    local: dict[str, list[Symbol]] = {}
    for s in own:
        local.setdefault(s.name, []).append(s)
    edges: list[Edge] = []
    seen: set[tuple[str, str, str, int]] = set()
    callers = _enclosing_by_line(pf, {site[0] for site in sites if len(site) == 3})
    for site in sites:
        line, name, site_kind = site[0], site[1], site[2]
        rule = rules.get(site_kind)
        if len(site) == 3:
            src = callers.get(line)
        else:
            src = pf.symbols[site[3]] if site[3] >= 0 else None
        if rule is None or src is None:
            continue
        mine = [
            s
            for s in local.get(name, [])
            if s.kind in rule.target_kinds
            and (rule.caller_counts or s.qualified_name != src.qualified_name)
        ]
        if len({s.qualified_name for s in mine}) == 1:
            to_id, to_qn, conf = mine[0].id, mine[0].qualified_name, 1.0
        elif mine:
            continue  # several same-file definitions: ambiguous
        elif rule.allow_repo_wide:
            # nothing inherits from itself: `class Admin::User < ::User` names another User
            cands = [
                c
                for c in name_table.get(name, [])
                if c[2] in rule.target_kinds
                and c[0] not in sql_ids
                and not (rule.edge_kind == "inherits" and c[1] == src.qualified_name)
            ]
            if len({c[1] for c in cands}) != 1:
                continue
            to_id, to_qn, conf = cands[0][0], cands[0][1], REPO_WIDE_CONFIDENCE
        else:
            continue
        if to_qn == src.qualified_name:
            continue
        key = (rule.edge_kind, src.id, to_id, line)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            Edge(rule.edge_kind, src.id, to_id, src.qualified_name, to_qn, pf.path, line, conf)
        )
    return edges


# The directories a specifier is tried under, the file's own and its nearest ancestors,
# before the repository root
# not a setting: each adds a candidate per import; changing it changes the stored edges
MAX_ANCESTOR_DIRS = 32


def ancestor_candidates(from_path: str, spec: str) -> list[str]:
    """The repository paths a root-relative specifier may name when the
    lane's include root is unknown (protobuf's `-I` roots, a chart's
    template directory): the importing file's directory + spec, then each
    ancestor directory + spec, `MAX_ANCESTOR_DIRS` directories in all, then the bare
    spec — nearest first, duplicates dropped."""
    spec = spec.strip().lstrip("/")
    if not spec:
        return []
    bases = (*ancestor_dirs(from_path), "")
    return list(dict.fromkeys(f"{base}/{spec}" if base else spec for base in bases))


@functools.lru_cache(maxsize=256)
def ancestor_dirs(from_path: str) -> tuple[str, ...]:
    """The file's directory and its ancestors, nearest first, `MAX_ANCESTOR_DIRS` of them
    at most counting the file's own, the root left out; read once per file."""
    parts = from_path.split("/")[:-1]
    depths = range(len(parts), max(len(parts) - MAX_ANCESTOR_DIRS, 0), -1)
    return tuple("/".join(parts[:depth]) for depth in depths)


__all__ = [
    "MAX_ANCESTOR_DIRS",
    "OwnedSite",
    "Site",
    "SiteRule",
    "ancestor_candidates",
    "ancestor_dirs",
    "bind_sites",
    "span_chunks",
]
