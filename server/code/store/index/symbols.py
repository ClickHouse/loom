"""Reads over loom.code_symbols and its name / id projections: symbol
lookup by name, id, signature or path, outlines, and the defining chunk
hash of a symbol.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from datetime import datetime
from itertools import batched, zip_longest
from typing import Any, NamedTuple

from clickhouse_connect.driver.binding import format_bind_value

from server.code.domain.index.compiler_tiers import (
    INDEXED_AT_TIERS,
    TIERS,
    applying_key,
    moved_by,
    named_detail_of,
    named_since,
    owned_suffixes,
    path_watermark_key,
)
from server.code.domain.index.state import REVISION_MARK, SCIP_STALE_PREFIX
from server.code.domain.index.test_gate import TEST_PATH_PATTERN
from server.code.domain.python_names import root_qualified_name
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import SYMBOL_KEY, _batched, _hex, like_contains
from server.code.store.index.symbol_rank import (
    SYMBOL_GENERATED_PATH_RE,
    SYMBOL_NOISE_PATH_RE,
    _bare_name,
    _prefer_scip,
    collapse_outline_rows,
    rank_named,
    return_type_from_signature,
)
from server.core.ch import decision_reads, own_write_reads
from server.core.ch_params import FIELD_BYTES, chunks, chunks_multi, rendered_width
from server.core.final_reads import keyed_by_index

NameCandidates = dict[str, list[tuple[str, str, str]]]
PendingSymbols = dict[str, list[dict[str, Any]]]


class LastRow(NamedTuple):
    """A file's newest compiler-tier row (`scip_last_rows`): the commit of the build that
    wrote it, its version, and whether it retires a symbol, whose key holds no path: where
    the symbol moved to another file, a merge keeps that file's row in its place."""

    commit: str
    version: int
    retired: bool


class UnorderedSymbols(Exception):
    """Only the store can settle a collision at the same version."""


def _live_groups(
    rows: list[dict[str, Any]], pending: PendingSymbols, keys: list[str], *, by_name: bool
) -> list[dict[str, Any]]:
    """Use the statement's grouping key and version order before dropping tombstones."""

    def group(r: dict[str, Any]) -> tuple[str, ...]:
        if by_name:
            return (r["name"], r["tier"], r["qualified_name"], r["symbol_id"])
        return (r["qualified_name"],)

    latest = {group(r): r for r in rows}
    for key in set(keys):
        for row in pending.get(key, ()):
            if not by_name and row["tier"] != "treesitter":
                continue
            identity = group(row)
            version = int(row["version"])
            current = latest.get(identity)
            if current is not None:
                previous = int(current["latest_version"])
                if version < previous:
                    continue
                if version == previous:
                    raise UnorderedSymbols
            latest[identity] = {
                **row,
                "latest_version": version,
                "is_live": row.get("tombstoned_at") is None,
                "rt": row.get("return_type"),
                "sig": row.get("signature"),
            }
    return [r for r in latest.values() if r["is_live"]]


# The kinds `functions_for_paths` reads unless asked for others.
FUNCTION_KINDS: tuple[str, ...] = ("function", "method", "fixture")
# not a setting: the paths one `functions_for_paths` call reads; it drops the rest
FUNCTION_PATHS = 200
# What can enclose a line that sits in no function; the lane languages' containers too
ENCLOSING_KINDS: tuple[str, ...] = (
    "class",
    "struct",
    "enum",
    "interface",
    "type",
    "const",
    "suite",
    "module",
    "trait",
    "impl",
    "type_extension",
    "model",
    "macro",
)
# What a name finds after every definition of it, as `symbols_by_name` sorts them
AFTER_DEFINITIONS = frozenset({"suite", "statement", "section"})
# not a setting: the rows of both tiers one `symbols_by_name` read takes, before it joins the
# two tiers' rows of one definition
NAME_ROWS = 50
# not a setting: how long one `type_candidates` read may run, which `namespace.tune`'s
# latency budget counts
TYPE_READ_S = 10
# not a setting: the keys one `type_rows_by_key` statement binds, CALLER_COUNT_IDS_MAX's
# size for the same reason
TYPE_ROW_KEYS_MAX = 800
# not a setting: the definitions one `ids_at_paths` statement asks for, fewer when they do not
# fit a field; the read asks for every place in as many statements as that takes
IDS_PLACES = 500
# not a setting: the ids one page of `ids_at_paths` returns; the read pages past it, so no
# answer depends on it
IDS_PAGE = 5_000

# The callers note names three marked paths; a bounded read returns one more, so the
# note can tell whether there are others.
STALE_SHOWN = 3
STALE_SAMPLE = STALE_SHOWN + 1
# Stands in the stale sample for the files of an apply a tier's `applying_key` names, its
# move not followed (`scip_stale_sample`): they read stale by `scip_stale_paths`, which
# binds the paths it reads them for, and naming them would scan the tier's rows.
UNMOVED_APPLY = "(an apply its move did not follow)"
# The watermarks of the tiers dated by indexed_at, which `scip_stale_paths` reads by age
# and commit (`INDEXED_AT_TIERS`)
_DATED_KEYS = [t.watermark_key for t in TIERS if t.producer in INDEXED_AT_TIERS]
# `owns_path` over a row's `path`, bound by `_owned`: `lower` folds ASCII letters only, as
# `path_tier` does.
_OWNED = "arrayExists(s -> endsWith(lower(path), s), {suffixes:Array(String)}) = {owned:Bool}"
# Paths whose rows spell a member after a `.` (Java's and Scala's `<scope>::Type.member`)
_DOT_MEMBER_PATH = r"\.(java|scala|sc)$"
# The kinds of a `.` member there, the JVM lanes': the objects and columns a Java file's
# SQL creates are named under the file's scope too (`<scope>::Analytics.events`), so a
# Scala type alias (`type`) is left out with SQL's `CREATE TYPE`; it has no callers to
# fold. A SQL `CREATE FUNCTION` is a `function` too, but its signature is
# `function <name>`, where a Java method's is its parameter list, a Scala method's its
# type and parameter lists (empty for `def total: Long`), and the compiler tier's a JVM
# descriptor
_DOT_MEMBER_KINDS = ("class", "interface", "enum", "record", "function")
# `name_scope.root_python_path` on the first segment of a qualified name.
_PYTHON_ROOT_RE = r"^/[^./:\\]+\.py::"


def _owned(tier: str) -> dict[str, Any]:
    """The parameters `_OWNED` binds to read the paths `tier` owns (`owned_suffixes`)."""
    suffixes, owned = owned_suffixes(tier)
    return {"suffixes": list(suffixes), "owned": owned}


def _marks_in_force(keys: str) -> str:
    """The paths of the non-empty `SCIP_STALE_PREFIX` rows whose `state_key` matches
    `keys`. Only a build that writes marks empties one, when its apply of the file has
    landed every round (`_mark_stale`), for a Go module it moved past without building,
    when a later run from that base builds the module (`scip_go_delta._end_unbuilt`), or
    for a row a build did not compile, when the row holds that build's bytes
    (`scip_delta.end_tied_marks`): a build that predates the marks leaves the mark
    counting, and it ends when this build applies the file."""
    return f"""
        -- `scip_stale:<tier>:<path>`; a path may hold ':' itself
        SELECT arrayStringConcat(arraySlice(splitByChar(':', state_key), 3), ':') AS path
        FROM loom.code_index_state FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND {keys} AND state_value != ''
    """


def _stale_read_groups(paths: list[str]) -> Iterator[list[str]]:
    """`paths` grouped so one statement's three list parameters each render within
    `FIELD_BYTES`: the paths, each path's watermark key, and every path's mark under each
    tier. The marks list is the larger — a mark a path for each tier, each prefixed — and
    it is the one a round of long paths pushes past the field's bound. All are cut together
    because a key and a mark answer for their own path: a mark bound in another statement
    reads that path fresh here."""
    return chunks_multi(
        paths,
        widths=lambda p: (
            rendered_width(p),
            rendered_width(path_watermark_key(p)),
            sum(rendered_width(f"{SCIP_STALE_PREFIX}{t.producer}:{p}") for t in TIERS),
        ),
    )


def _concat_key_parts(refs: list[str]) -> str:
    """Keep each concatenation small even for a name spanning thousands of fields."""
    while len(refs) > 1:
        groups = [refs[i : i + 64] for i in range(0, len(refs), 64)]
        refs = [f"concat({', '.join(group)})" if len(group) > 1 else group[0] for group in groups]
    return refs[0]


def _reconcile_key_match(keys: list[tuple[str, str]]) -> tuple[str, dict[str, Any]]:
    """Keep a large single key exact without putting it in one HTTP form field."""
    if len(keys) != 1 or len(format_bind_value(keys).encode()) <= FIELD_BYTES:
        return "(qualified_name, symbol_id) IN {keys:Array(Tuple(String, String))}", {"keys": keys}
    params: dict[str, Any] = {}
    columns: list[str] = []
    # Hex parts can split a UTF-8 sequence: concat restores its exact bytes before
    # the String comparison. Quotes still fit inside the field budget.
    part_bytes = FIELD_BYTES // 2 - 1
    for column, value in enumerate(keys[0]):
        raw = value.encode()
        refs: list[str] = []
        for i in range(0, max(1, len(raw)), part_bytes):
            name = f"rk{column}_{i // part_bytes}"
            params[name] = raw[i : i + part_bytes].hex()
            refs.append(f"unhex({{{name}:String}})")
        columns.append(_concat_key_parts(refs))
    return f"(qualified_name, symbol_id) = ({', '.join(columns)})", params


class SymbolsMixin(CodeRepoBase):
    """Symbol definitions, both tiers."""

    async def return_types_for_qualified(
        self,
        org: str,
        ns: str,
        qualified_names: list[str],
        *,
        pending: PendingSymbols | None = None,
    ) -> dict[str, str]:
        """qualified_name -> the type the function returns: the
        `return_type` column when the parser wrote one, else the return
        annotation carried in `signature` (`(o: Opts): ClickHouseClient`,
        `Promise<T>` → T). One keyed read on the sort prefix
        `(org, namespace, tier, qualified_name)`; newest version decides,
        tombstoned rows are out."""
        if not qualified_names:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT qualified_name, max(version) AS latest_version,
                   argMax(return_type, version) AS rt,
                   argMax(signature, version) AS sig,
                   argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_symbols
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tier = 'treesitter'
              AND qualified_name IN {qns:Array(String)}
            GROUP BY qualified_name
            HAVING is_live = 1 OR {buffered:Bool}
            """,
            {"org": org, "ns": ns, "qns": sorted(set(qualified_names)), "buffered": bool(pending)},
        )
        if pending:
            rows = _live_groups(rows, pending, qualified_names, by_name=False)
        out: dict[str, str] = {}
        for r in rows:
            rt = str(r["rt"] or "") or return_type_from_signature(str(r["sig"] or ""))
            if rt:
                out[str(r["qualified_name"])] = rt
        return out

    async def declared_types_for_symbols(
        self, org: str, ns: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """Declared types of the exact live parser-tier definitions selected by a binding."""
        out: dict[tuple[str, str], tuple[str, str]] = {}
        for batch in _batched(keys, 500):
            key_match, key_params = _reconcile_key_match(batch)
            rows = await self._ch.query_all(
                f"""
                SELECT qualified_name, symbol_id, path, return_type
                FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier = 'treesitter' AND {key_match}
                  AND tombstoned_at IS NULL AND return_type != ''
                """,
                {"org": org, "ns": ns, **key_params},
            )
            out.update(
                {
                    (str(r["qualified_name"]), str(r["symbol_id"])): (
                        str(r["path"]),
                        str(r["return_type"]),
                    )
                    for r in rows
                }
            )
        return out

    async def live_symbols_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        """The reconcile columns of one path's live symbols: key, span, kind,
        signature — what ingest compares a parse against.

        `path` is not in the sort key (org, namespace, tier, qualified_name,
        symbol_id). Under FINAL the path skip index selects its granules and
        ClickHouse then re-expands the selection to every granule that
        shares their key range (PrimaryKeyExpand), so a `SELECT * FINAL`
        reads 229k rows / 72 MB per file. Two reads instead: key
        discovery WITHOUT FINAL, where the skip index prunes for real (41k
        rows / 4 MB), then the authoritative FINAL read restricted to those
        keys, which the primary index serves from their granules (12.9 MB
        with every column; the pruning, not the column list, is the saving
        here). A key whose newest version is tombstoned or lives at
        another path drops out in the second read. Full rows: the ingest
        mirrors them into tombstones and moved versions."""
        cand = await self._ch.query_all(
            """
            SELECT DISTINCT qualified_name, symbol_id
            FROM loom.code_symbols
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tier = {tier:String} AND path = {path:String}
            """,
            {"org": org, "ns": ns, "path": path, "tier": tier},
        )
        keys = [(str(r["qualified_name"]), str(r["symbol_id"])) for r in cand]
        out: list[dict[str, Any]] = []
        for batch in _batched(keys, 1000):
            key_match, key_params = _reconcile_key_match(batch)
            out.extend(
                await self._ch.query_all(
                    f"""
                SELECT * FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier = {{tier:String}}
                  AND {key_match}
                  AND path = {{path:String}} AND tombstoned_at IS NULL
                """,
                    {"org": org, "ns": ns, "path": path, "tier": tier, **key_params},
                )
            )
        return out

    async def symbol_names_for_paths(
        self,
        org: str,
        ns: str,
        paths: list[str],
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """The names and kinds of the live symbols defined in `paths` — the
        repository's own vocabulary for the files the nearest cards point
        at. One read of two small columns, keyed by path; no bodies, no
        signatures. At most `limit` rows, in name order: the same rows on
        every read, and a name the cut keeps has its row from each file."""
        if not paths:
            return []
        # No FINAL — on SharedReplacingMergeTree a FINAL read keyed by a
        # non-key column (path; the key leads with tier and qualified_name)
        # scans the namespace's rows: 975k rows and 184 MB per call on the
        # ClickHouse repository against 9.5 MB for this shape, which picks
        # the latest version per symbol row itself with the null-safe
        # liveness idiom `argMax(tombstoned_at IS NULL, version)`.
        return await self._ch.query_all(
            """
            SELECT name, kind, path
            FROM (
                SELECT tier, qualified_name, symbol_id, name, kind, path,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_symbols
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND name != ''
                GROUP BY tier, qualified_name, symbol_id, name, kind, path
            )
            WHERE is_live = 1
            ORDER BY name, kind, path
            LIMIT {lim:UInt32}
            """,
            {"org": org, "ns": ns, "paths": sorted(set(paths)), "lim": int(limit)},
        )

    async def live_symbols_for_paths(
        self, org: str, ns: str, paths: list[str], tier: str
    ) -> dict[str, list[dict[str, Any]]]:
        """`live_symbols_for_path` for a round of paths: the same two reads —
        key discovery without FINAL over the path skip index,
        then the authoritative FINAL read of those keys — with the round's
        paths in both predicates, routed back by the row's live path. A key
        whose newest version lives at a path outside the round drops out, as
        it does per path; every requested path is present."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            cand = await self._ch.query_all(
                """
                SELECT DISTINCT qualified_name, symbol_id
                FROM loom.code_symbols
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tier = {tier:String} AND path IN {paths:Array(String)}
                """,
                {"org": org, "ns": ns, "paths": batch, "tier": tier},
            )
            keys = [(str(r["qualified_name"]), str(r["symbol_id"])) for r in cand]
            for kb in _batched(keys, 1000):
                key_match, key_params = _reconcile_key_match(kb)
                rows = await self._ch.query_all(
                    f"""
                    SELECT * FROM loom.code_symbols FINAL
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND tier = {{tier:String}}
                      AND {key_match}
                      AND path IN {{paths:Array(String)}} AND tombstoned_at IS NULL
                    """,
                    {"org": org, "ns": ns, "paths": batch, "tier": tier, **key_params},
                )
                for r in rows:
                    out.setdefault(str(r["path"]), []).append(r)
        return out

    async def scip_kinds_for_keys(
        self, org: str, ns: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """The compiler tier's live kind of each (qualified_name, symbol_id) key that has
        a row. The key is the table's sort key under the tier, so the primary index serves
        the read; a key with no live compiler-tier row is absent."""
        out: dict[tuple[str, str], str] = {}
        for batch in _batched(keys, 1000):
            key_match, key_params = _reconcile_key_match(batch)
            rows = await self._ch.query_all(
                f"""
                SELECT qualified_name, symbol_id, kind FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier = 'scip' AND {key_match} AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, **key_params},
            )
            for r in rows:
                out[(str(r["qualified_name"]), str(r["symbol_id"]))] = str(r["kind"])
        return out

    async def ids_defined_outside(
        self, org: str, ns: str, keys: list[tuple[str, str]], excluded: Collection[str]
    ) -> set[str]:
        """The symbol ids of `keys` ((qualified_name, symbol_id)) that either tier defines in
        a file not in `excluded`. The key is the table's sort key under the tier, so the
        primary index serves the read; it holds one path a tier for a key, so `excluded`,
        which can be thousands of deleted files, is compared here and never bound. Named
        `excluded`, not `paths`: `RoundReads` trusts a `paths` parameter to bound the files a
        read returns."""
        out: set[str] = set()
        for batch in _batched(keys, 500):
            key_match, key_params = _reconcile_key_match(batch)
            rows = await self._ch.query_all(
                f"""
                SELECT symbol_id, path FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier IN ('treesitter', 'scip') AND {key_match}
                  AND tombstoned_at IS NULL
                LIMIT 1000
                """,
                {"org": org, "ns": ns, **key_params},
            )
            out.update(str(r["symbol_id"]) for r in rows if str(r["path"]) not in excluded)
        return out

    async def name_candidates(self, org: str, ns: str, names: list[str]) -> NameCandidates:
        """Live name candidates across both tiers, including kind for fixture resolution."""
        merged, _ = await self.name_candidate_views(org, ns, names)
        return merged

    async def name_candidate_views(
        self, org: str, ns: str, names: list[str], *, pending: PendingSymbols | None = None
    ) -> tuple[NameCandidates, NameCandidates]:
        """Return merged and parser-preferred candidates from one name-keyed read, sent in
        parts that each fit one HTTP form field (`chunks`). A name's rows are grouped within
        its part, so the parts' rows are the one read's."""
        if not names:
            return {}, {}
        # Each part is one statement over `code_symbol_names`. The key (name, tier,
        # qualified_name, symbol_id) mirrors every version the main table ever
        # wrote for it, so the newest version decides: kind by argMax, liveness
        # by `argMax(tombstoned_at IS NULL, version)` (a NULL-skipping argMax
        # over tombstoned_at would read a tombstoned-then-re-inserted key as
        # dead). No FINAL: the ReplacingMergeTree collapse is an optimization
        # here, never what the answer depends on. The two tiers are folded
        # app-side.
        rows: list[dict[str, Any]] = []
        for part in chunks(list(dict.fromkeys(names))):
            rows += await self._ch.query_all(
                """
                SELECT name, tier, qualified_name, symbol_id, max(version) AS latest_version,
                       argMax(kind, version) AS kind,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_symbol_names
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND name IN {names:Array(String)}
                GROUP BY name, tier, qualified_name, symbol_id
                HAVING is_live = 1 OR {buffered:Bool}
                """,
                {"org": org, "ns": ns, "names": part, "buffered": bool(pending)},
            )
        if pending:
            rows = _live_groups(rows, pending, names, by_name=True)
        merged: dict[str, set[tuple[str, str, str]]] = {}
        parser: dict[str, set[tuple[str, str, str]]] = {}
        for r in rows:
            name = str(r["name"])
            cand = (str(r["symbol_id"]), str(r["qualified_name"]), str(r["kind"]))
            merged.setdefault(name, set()).add(cand)
            if r["tier"] == "treesitter":
                parser.setdefault(name, set()).add(cand)
        calls = {name: sorted(candidates) for name, candidates in merged.items()}
        reads: NameCandidates = {}
        for name, candidates in calls.items():
            preferred = parser.get(name, set())
            exact_parser_names = {candidate[1] for candidate in preferred}
            reads[name] = [
                candidate
                for candidate in candidates
                if candidate in preferred or candidate[1] not in exact_parser_names
            ]
        return calls, reads

    async def symbols_by_name(
        self,
        org: str,
        ns: str,
        name: str,
        *,
        limit: int = NAME_ROWS,
        path: str = "",
        path_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """Exact/suffix symbol lookup, both tiers. `name` may be bare
        (`insert`), qualified (`DB::IColumn::insert`), or partially
        qualified (`IColumn::insert`). The name index supplies the live read's
        keys. An explicit `path` binds both candidate and live reads before ranking.
        Callers prefer tier='scip' per (qualified_name, symbol_id)."""
        # Python surface form: agents write Cls.method / module.fn with
        # dots, the index stores :: — normalize before matching. Module
        # scopes contain dots INSIDE one component
        # (tests.integration.x.test::f), so this is a query-side
        # convenience only and never applied to stored names.
        path_filter = "AND path = {path:String}\n" if path else ""
        if path_prefix:
            path_filter += "AND startsWith(path, {path_prefix:String})\n"
        written = name
        if "." in name and "::" not in name:
            name = name.replace(".", "::")
        bare = _bare_name(written)
        # The bare-equality disjunct only applies to BARE queries: a
        # qualified lookup (IColumn::insert) must not also match unscoped
        # symbols that happen to share the method name (found on the real
        # ClickHouse corpus: example binaries' free insert() functions).
        # A Python import and a native namespace can have the same spelling.
        # Read both exact keys before the limit, including in the prefix probe.
        alternate = (
            "OR qualified_name = {bare:String}"
            if "::" not in name
            else "OR qualified_name = {python_root:String}"
        )
        # A SQL object is stored schema-qualified with a DOT inside its last
        # component (`mod::test.xml_dictionary_table`), so a bare
        # `xml_dictionary_table` matches on `.bare` and the written
        # `test.xml_dictionary_table` on `::test.xml_dictionary_table` — the
        # dotted form the caller typed, before the Python normalisation above.
        sql_clause = "OR endsWith(qualified_name, {dot_suffix:String})" if "::" not in name else ""

        # Source before test/example/fuzzer paths, then compiler tier, then
        # types over functions, then span. A Markdown section whose heading
        # is a bare symbol name is not a definition of it (a doc section
        # titled `Ballots` must not outrank the TLA operator
        # Recovery::Ballots), so sections sort with suites and statements,
        # after every definition. Test paths sort last because the compiler
        # tier records a class as a one-line span: on the ClickHouse index a
        # bare `Field` would otherwise return the 48-line Python helper
        # tests/integration/helpers/dictionary.py::Field above DB::Field on
        # size. The regex is bound as a parameter, never interpolated
        # (ClickHouse string literals eat backslashes). The path, the line
        # and the id close the order: overloads share a qualified name and a
        # span, and the caller serves the first rows.
        # A parser can key mod::Outer.Inner.run by run. Keep the dotted key
        # for SQL objects too. The qualified predicate still checks the scope.
        names = {bare, written.rsplit("::", 1)[-1]}
        local_clause = ""
        if "::" in name:
            # A quoted property can spell the same key without the lexical owner.
            names.add("::".join(name.rsplit("::", 2)[-2:]))
            local_clause = (
                "AND (name != {full:String} OR qualified_name = {full:String}"
                " OR kind = 'local_function')"
            )
        key_limit = 4000
        params: dict[str, Any] = {
            "org": org,
            "ns": ns,
            "names": sorted(names),
            "bare": bare,
            "full": name,
            "python_root": root_qualified_name(name) or name,
            "suffix": "::" + name,
            "sql_suffix": "::" + written,
            "dot_suffix": "." + bare,
            "path": path,
            "path_prefix": path_prefix,
            "noise": SYMBOL_NOISE_PATH_RE,
            "generated": SYMBOL_GENERATED_PATH_RE,
            "limit": limit,
            "key_limit": key_limit,
        }

        def candidates(condition: str) -> str:
            table = "loom.code_symbols" if condition else "loom.code_symbol_names"
            return f"""
                SELECT DISTINCT tier, qualified_name, symbol_id
                FROM {table}
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND name IN {{names:Array(String)}}
                  {local_clause}
                  {condition}
                  AND (qualified_name = {{full:String}}
                       OR endsWith(qualified_name, {{suffix:String}})
                       OR endsWith(qualified_name, {{sql_suffix:String}})
                       {alternate} {sql_clause})
            """

        # The name index has no path. A prefix needs path-scoped key discovery
        # only if the index overflows the cut. Otherwise reuse the probe's keys.
        keys = ""
        if path_prefix and not path:
            probe = await self._ch.query_all(
                candidates("") + " LIMIT {probe_limit:UInt32}",
                {**params, "probe_limit": key_limit + 1},
            )
            if not probe:
                return []
            if len(probe) <= key_limit:
                keys = "{keys:Array(Tuple(String, String, String))}"
                params["keys"] = [(r["tier"], r["qualified_name"], r["symbol_id"]) for r in probe]
        if not keys:
            # The compiler tier (scip = 2) precedes the parser (treesitter = 1).
            keys = f"""(
                {candidates(path_filter)}
                ORDER BY tier DESC, qualified_name, symbol_id LIMIT {{key_limit:UInt32}}
            )"""
        rows = await self._ch.query_all(
            f"""
            SELECT * FROM loom.code_symbols FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (tier, qualified_name, symbol_id) IN {keys}
              AND tombstoned_at IS NULL
              {path_filter}
            ORDER BY match(path, {{noise:String}}) ASC,
                     match(path, {{generated:String}}) ASC,
                     kind IN ('suite', 'statement', 'section') ASC,
                     kind IN ('field', 'method') ASC,
                     tier DESC,
                     kind IN ('class', 'struct', 'enum') DESC,
                     end_line - start_line DESC, qualified_name, path, start_line, symbol_id
            LIMIT {{limit:UInt32}}
            """,
            params,
        )
        return _prefer_scip(rank_named(rows, name))

    async def functions_for_paths(
        self,
        org: str,
        ns: str,
        paths: list[str],
        *,
        limit: int = 400,
        kinds: tuple[str, ...] = FUNCTION_KINDS,
        with_extent_only: bool = False,
        per_statement: int = 20,
        with_revision: bool = False,
        source_only: bool = False,
        collapse: bool = True,
    ) -> list[dict[str, Any]]:
        """Live functions in the given paths. Prefer the compiler unless `collapse=False`.
        With `source_only`, return only the parser rows, as the file names them.
        Powers code.ask mechanism expansion: match question
        terms against the symbol table of the retrieved files to find the implementing
        function whose chunk retrieval ranked below the context cutoff. `per_statement`
        paths share one statement, which reads their keys first (`keyed_by_index`); the risk
        builder passes `unit_risk.SYMBOL_PATHS_PER_STATEMENT`. The ORDER BY closes with
        (path, start_line, symbol_id): two single-line compiler rows tie on (tier, extent),
        and the row order decides which symbol's callees fill a chunk's risk hop first, so
        without the tie-break the same file read alone and read in a batch could give
        different callee lists."""
        if not paths:
            return []
        # Batched by path so a diff touching many files drops none of them and
        # one huge file cannot starve the rest of a shared LIMIT (Settings.cpp
        # alone has hundreds of methods).
        rows: list[dict[str, Any]] = []
        step = max(1, int(per_statement))
        revision_col = ", toString(indexed_commit) AS extent_commit" if with_revision else ""
        where = (
            "org = {org:String} AND namespace = {ns:String} AND path IN {paths:Array(String)}"
            " AND kind IN {kinds:Array(String)} AND tombstoned_at IS NULL"
            + (" AND end_line > start_line" if with_extent_only else "")
            + (" AND tier = 'treesitter'" if source_only else "")
        )
        keyed = keyed_by_index("loom.code_symbols", SYMBOL_KEY, where)
        for i in range(0, len(paths[:FUNCTION_PATHS]), step):
            batch = paths[i : i + step]
            rows.extend(
                await self._ch.query_all(
                    f"""
                SELECT symbol_id, qualified_name, name, signature, path,
                       start_line, end_line, tier, kind{revision_col}
                FROM loom.code_symbols FINAL
                WHERE 1{keyed}
                ORDER BY tier DESC, end_line - start_line DESC, path, start_line, symbol_id
                LIMIT {{limit:UInt32}}
                """,
                    {
                        "org": org,
                        "ns": ns,
                        "paths": batch,
                        "kinds": list(kinds),
                        "limit": max(limit, 300 * len(batch)),
                    },
                )
            )
        return rows if source_only or not collapse else _prefer_scip(rows)

    async def outline_for_path(
        self,
        org: str,
        ns: str,
        path: str,
        *,
        kinds: tuple[str, ...] = ("function", "method", "class", "struct", "fixture"),
        limit: int = 3000,
    ) -> list[dict[str, Any]]:
        """Every live declaration of the requested kinds in ONE file, in source order — the
        read behind code.outline ("what is in this file?"). One statement, which reads the
        file's keys first (`keyed_by_index`) as `functions_for_paths` does.

        Two-tier collapse, per declaration (qualified_name, start_line): the
        compiler tier records a one-line span for classes and for functions
        it saw only declared, the parser tier carries the body extent — an
        outline is line spans, so the row WITH an extent survives and the
        entry's `tier` says 'scip' when the compiler confirmed the
        declaration at that line. Class/struct rows without an extent
        (forward declarations, aliases) are dropped after the collapse.
        Tombstones are excluded; the caller budgets rows whole."""
        if not path:
            return []
        where = (
            "org = {org:String} AND namespace = {ns:String} AND path = {path:String}"
            " AND kind IN {kinds:Array(String)} AND tombstoned_at IS NULL"
        )
        keyed = keyed_by_index("loom.code_symbols", SYMBOL_KEY, where)
        rows = await self._ch.query_all(
            f"""
            SELECT symbol_id, qualified_name, name, signature, path,
                   start_line, end_line, tier, kind
            FROM loom.code_symbols FINAL
            WHERE 1{keyed}
            ORDER BY start_line ASC, end_line - start_line DESC, tier DESC
            LIMIT {{limit:UInt32}}
            """,
            {"org": org, "ns": ns, "path": path, "kinds": list(kinds), "limit": limit},
        )
        return collapse_outline_rows(rows)

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        """Paths the compiler tier has at least one live symbol in — the per-file coverage
        fact behind `epistemic: exact`. Read from the live symbol table, not from
        code_scip_parts: the parts are upload blobs keyed by batch with no path column and a
        seven-day TTL, so they cannot say which files the tier covers now. `tier` leads the
        sort key after the identity, so the read stays inside the compiler tier's rows, and
        it reads only the key columns, paths, versions and tombstones: reading the paths'
        keys first (`keyed_by_index`) would read all of them but the versions twice,
        which costs more than it saves past a few dozen paths. The paths travel in lists
        that each fit one HTTP form field (`chunks`), so a round of long paths is read in
        parts rather than refused whole."""
        if not paths:
            return set()
        covered: set[str] = set()
        for part in chunks(list(dict.fromkeys(paths))):
            rows = await self._ch.query_all(
                """
                SELECT DISTINCT path
                FROM loom.code_symbols FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tier = 'scip' AND path IN {paths:Array(String)}
                  AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, "paths": part},
            )
            covered |= {str(r["path"]) for r in rows}
        return covered

    async def scip_rowed_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        """Paths the compiler tier holds a live row for, a symbol or an edge from the file:
        the rows a revision mark keeps from reading as current (`scip_stale_paths`). A
        file can hold edges and no symbol (one of only `#include` lines), so the paths
        `scip_covered_paths` lacks are read again from the edges, the live version of
        each edge's key as `live_edges_for_paths` reads it, in lists that each fit one
        HTTP form field (`chunks`). Read with sequential consistency (`own_write_reads`): a
        compiler-tier pass marks, retires or rebuilds by the paths found, and its move
        vouches for the rows of the rest."""
        with own_write_reads():
            rowed = await self.scip_covered_paths(org, ns, paths)
            for part in chunks([p for p in dict.fromkeys(paths) if p not in rowed]):
                rows = await self._ch.query_all(
                    """
                    SELECT DISTINCT path
                    FROM (
                        SELECT path
                        FROM loom.code_edges
                        WHERE org = {org:String} AND namespace = {ns:String}
                          AND tier = 'scip' AND path IN {paths:Array(String)}
                        GROUP BY edge_kind, to_symbol_id, from_symbol_id, path, line
                        HAVING argMax(tombstoned_at IS NULL, version) = 1
                    )
                    """,
                    {"org": org, "ns": ns, "paths": part},
                )
                rowed |= {str(r["path"]) for r in rows}
        return rowed

    async def scip_marks_written_since(
        self, org: str, ns: str, tier: str, version: int, *, limit: int, after: str = ""
    ) -> list[str]:
        """The paths whose `tier` mark (`SCIP_STALE_PREFIX`) is ended, by a row written at
        `version` or later: the files an uploaded batch, or a native pass, whose move did not
        follow its apply may have ended the mark of without writing a compiler row, as an
        apply that finds a file's rows unchanged and writes none again may
        (`scip_delta._apply_file`, `entry_lock.mark_unmoved_rows`). The
        newest row of each mark is read (`FINAL`): a mark set since, or ended and set again,
        stands as it was written, with its own end. At most `limit`, in path order from past
        `after`: the last path of a full page is the next page's `after`."""
        rows = await self._ch.query_all(
            """
            SELECT path FROM (
                -- `scip_stale:<tier>:<path>`; a path may hold ':' itself
                SELECT DISTINCT
                    arrayStringConcat(arraySlice(splitByChar(':', state_key), 3), ':') AS path
                FROM loom.code_index_state FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND startsWith(state_key, {mark:String}) AND state_value = ''
                  AND version >= {since:UInt64}
            )
            WHERE path > {after:String}
            ORDER BY path
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "mark": f"{SCIP_STALE_PREFIX}{tier}:",
                "since": max(0, int(version)),
                "after": after,
                "limit": int(limit),
            },
        )
        return [str(r["path"]) for r in rows]

    async def scip_paths_written_since(
        self,
        org: str,
        ns: str,
        version: int,
        tier: str,
        *,
        limit: int,
        after: str = "",
    ) -> list[str]:
        """The paths `tier` owns (`owns_path`) that hold a compiler-tier row version, a
        symbol or an edge from the file, live or a tombstone, at `version` or later: the
        files an uploaded batch may have written since it named itself under its tier's
        `applying_key`, once the list of them went with its parts
        (`entry_lock.mark_unmoved_rows`). Read without `FINAL`: a version merged into a
        later one is read through it. At most `limit`, in path order from past `after`:
        the last path of a full page is the next page's `after`."""
        rows = await self._ch.query_all(
            f"""
            SELECT path FROM (
                SELECT DISTINCT path
                FROM loom.code_symbols
                WHERE org = {{org:String}} AND namespace = {{ns:String}} AND tier = 'scip'
                  AND version >= {{since:UInt64}} AND path > {{after:String}} AND {_OWNED}
                UNION DISTINCT
                SELECT DISTINCT path
                FROM loom.code_edges
                WHERE org = {{org:String}} AND namespace = {{ns:String}} AND tier = 'scip'
                  AND version >= {{since:UInt64}} AND path > {{after:String}} AND {_OWNED}
            )
            ORDER BY path
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "since": max(0, int(version)),
                **_owned(tier),
                "after": after,
                "limit": int(limit),
            },
        )
        return [str(r["path"]) for r in rows]

    async def scip_stale_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        """Paths a compiler-tier edge may not be read from as current: the fast tier
        wrote the file's row after the time the watermark of the tier that owns the file
        holds to (`path_watermark_key`; an unset or cleared one is no run), deleted the
        file, or holds no row for it, or a compiler tier marked it (a `SCIP_STALE_PREFIX`
        row, under any tier): its last delta for the file skipped its document, the Go
        watermark moved past a change to the file without applying it, a build found the
        row indexed past the build's commit with other bytes, or could not tie it to its
        commit (`scip_delta.uncovered_of`), or an uploaded batch that names the file failed
        after its apply began (`scip_apply._keep_stale`), or one that may have written its
        rows expired before its move (`entry_lock.mark_unmoved_rows`), or the apply its
        tier's `applying_key` names, which its move has not followed, may have written a
        row of the file or ended its mark (`_unmoved_paths`): an apply stopped before its
        move leaves rows of a commit the watermark does not vouch for, until the tier's
        next claim marks its files.
        The fast tier writes a file row when the file's bytes change, so a row newer than
        that time is content the compiler tier's build may not have seen; a deleted or unknown file
        is a tree the compiler tier's rows no longer describe; a marked file holds the rows
        of its earlier state, until this build applies the file again or builds its Go
        module from the base it was marked at (`_marks_in_force`).
        The lists travel in statements that each fit one HTTP form field, `paths` with its
        watermark keys and its marks under every tier cut together (`_stale_read_groups`).

        The watermark of a tier dated by indexed_at (`INDEXED_AT_TIERS`, the JVM's) holds
        to the second the fast tier reached the commit the build indexed, and a row of its
        file is current when written before that second or at that commit
        (`indexed_commit`): a row the fast tier wrote for a later commit while the build
        ran, in that same second too, is stale.

        Every read is sequential (`own_write_reads`): on a replica behind the writer, the
        key that names an unmoved apply, a row the apply wrote, or the mark a claim wrote
        before it gave the key up, could each be missing, and the file read current."""
        if not paths:
            return set()
        with own_write_reads():
            return await self._stale_of(org, ns, list(dict.fromkeys(paths)))

    async def _stale_of(self, org: str, ns: str, asked: list[str]) -> set[str]:
        """`scip_stale_paths` of `asked`, distinct paths, in the caller's read scope."""
        unmoved = await self._unmoved_applies(org, ns, {path_watermark_key(p) for p in asked})
        fresh: set[str] = set()
        for group in _stale_read_groups(asked):
            # the group's marks under every tier: point keys, never the whole prefix
            marks = [f"{SCIP_STALE_PREFIX}{t.producer}:{p}" for t in TIERS for p in group]
            rows = await self._ch.query_all(
                """
                WITH
                    (SELECT mapFromArrays(groupArray(state_key), groupArray(updated_at))
                     FROM loom.code_index_state FINAL
                     WHERE org = {org:String} AND namespace = {ns:String}
                       AND state_key IN {watermarks:Array(String)} AND state_value != '') AS ran_at,
                    (SELECT mapFromArrays(groupArray(state_key), groupArray(state_value))
                     FROM loom.code_index_state FINAL
                     WHERE org = {org:String} AND namespace = {ns:String}
                       AND state_key IN {dated:Array(String)} AND state_value != '') AS ran_on
                SELECT path
                FROM loom.code_files FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND tombstoned_at IS NULL
                  -- a key with no row, or one a full-run reset cleared, reads 1970
                  AND if(has({dated:Array(String)},
                             transform(path, {paths:Array(String)}, {watermarks:Array(String)},
                                       '') AS watermark),
                         created_at < ran_at[watermark]
                             OR (ran_on[watermark] != '' AND indexed_commit = ran_on[watermark]),
                         created_at <= ran_at[watermark])
                  AND path NOT IN ("""
                + _marks_in_force("state_key IN {marks:Array(String)}")
                + """)
                """,
                {
                    "org": org,
                    "ns": ns,
                    "paths": group,
                    "watermarks": [path_watermark_key(p) for p in group],
                    "dated": _DATED_KEYS,
                    "marks": marks,
                },
            )
            fresh |= {str(r["path"]) for r in rows}
        for watermark, since in unmoved.items():
            tier = next(t.producer for t in TIERS if t.watermark_key == watermark)
            owned = [p for p in asked if p in fresh and path_watermark_key(p) == watermark]
            fresh -= await self._unmoved_paths(org, ns, tier, since, owned)
        # the query names the FRESH paths; every other asked path is stale
        return set(asked) - fresh

    async def _unmoved_applies(self, org: str, ns: str, watermarks: set[str]) -> dict[str, int]:
        """Each of `watermarks` whose `applying_key` names an apply its move has not
        followed, with the version the rows of the attempt the key names are read from
        (`named_since`). The key is written before the apply's first row and given up once
        its move has landed, or by the claim that marks its files
        (`entry_lock._no_batch_unmoved`). A batch's move that landed names the batch and the
        digest of its attempt's parts beside its commit in the watermark's row
        (`moved_detail`, `scip_apply._moved`), and a native pass's names its apply
        (`entry_lock.pass_move_detail`), so a key whose give-up failed after it reads no
        file stale, and one that other parts under the ID named since does."""
        keys = {applying_key(w): w for w in sorted(watermarks)}
        rows = await self._ch.query_all(
            """
            SELECT state_key, state_value, detail, version FROM loom.code_index_state FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND state_key IN {keys:Array(String)}
            """,
            {"org": org, "ns": ns, "keys": [*keys, *keys.values()]},
        )
        state = {str(r["state_key"]): r for r in rows}
        unmoved: dict[str, int] = {}
        for key, watermark in keys.items():
            named = state.get(key)
            if named is None or not named["state_value"]:
                continue
            row = state.get(watermark)
            moved = {"value": row["state_value"], "detail": row["detail"]} if row else None
            commit, _, digest = named_detail_of(named["detail"])
            if moved_by(moved, commit, str(named["state_value"]), digest):
                continue
            unmoved[watermark] = named_since(int(named["version"]))
        return unmoved

    async def _unmoved_paths(
        self, org: str, ns: str, tier: str, since: int, paths: list[str]
    ) -> set[str]:
        """The `paths` holding a compiler-tier row version, a symbol or an edge, live or a
        tombstone, written at `since` or later, or whose mark of `tier` was ended by a row
        written then or later: of the files `entry_lock.mark_unmoved_rows` marks once a
        claim reads the apply its tier's `applying_key` names expired
        (`scip_paths_written_since`, `scip_marks_written_since`), those asked. The paths
        and their marks travel in statements that each fit one HTTP form field."""
        prefix = f"{SCIP_STALE_PREFIX}{tier}:"
        written: set[str] = set()
        groups = chunks_multi(
            paths, widths=lambda p: (rendered_width(p), rendered_width(prefix + p))
        )
        for group in groups:
            rows = await self._ch.query_all(
                """
                SELECT DISTINCT path FROM (
                    SELECT path FROM loom.code_symbols
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)} AND version >= {since:UInt64}
                    UNION ALL
                    SELECT path FROM loom.code_edges
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)} AND version >= {since:UInt64}
                    UNION ALL
                    -- `scip_stale:<tier>:<path>`; a path may hold ':' itself
                    SELECT arrayStringConcat(arraySlice(splitByChar(':', state_key), 3), ':')
                        AS path
                    FROM loom.code_index_state FINAL
                    WHERE org = {org:String} AND namespace = {ns:String}
                      AND state_key IN {marks:Array(String)} AND state_value = ''
                      AND version >= {since:UInt64}
                )
                """,
                {
                    "org": org,
                    "ns": ns,
                    "paths": group,
                    "marks": [prefix + p for p in group],
                    "since": max(0, since),
                },
            )
            written |= {str(r["path"]) for r in rows}
        return written

    async def paths_written_after(
        self,
        org: str,
        ns: str,
        watermark_key: str,
        tier: str,
        *,
        limit: int,
        after: str = "",
        since: datetime | None = None,
        until: datetime | None = None,
        other_than: str = "",
        held_to: datetime | None = None,
    ) -> list[str]:
        """The live paths `tier` owns (`owns_path`) whose `code_files` row is newer than
        the time `watermark_key` holds to (its `updated_at`), all of them while it is unset
        or cleared: the files of a tier that `scip_stale_paths` reads stale against its
        watermark by their rows' age. The fast tier writes the row when the file changes,
        and when it indexes the file again (a heal). At most `limit`, in path order from
        past `after`: the last path of a full page is the next page's `after`. With
        `held_to`, the time the watermark held to when the caller read it, the rows newer
        than the earlier of the two times; with `since`, only the rows written at or after
        it; with `until`, only those written at or before it; with `other_than`, only the
        rows indexed at another commit (`indexed_commit`)."""
        return await self._written_after(
            org,
            ns,
            watermark_key,
            _OWNED,
            _owned(tier),
            limit=limit,
            after=after,
            since=since,
            until=until,
            other_than=other_than,
            held_to=held_to,
        )

    async def module_files_written_after(
        self,
        org: str,
        ns: str,
        watermark_key: str,
        names: Sequence[str],
        *,
        limit: int,
        after: str = "",
        since: datetime | None = None,
        held_to: datetime | None = None,
    ) -> list[str]:
        """`paths_written_after` of the live files named one of `names` at any depth, as a
        Go module's `go.mod`, in place of a tier's files."""
        return await self._written_after(
            org,
            ns,
            watermark_key,
            "arrayExists(n -> path = n OR endsWith(path, concat('/', n)), {names:Array(String)})",
            {"names": list(names)},
            limit=limit,
            after=after,
            since=since,
            held_to=held_to,
        )

    async def _written_after(
        self,
        org: str,
        ns: str,
        watermark_key: str,
        owned: str,
        owned_params: dict[str, Any],
        *,
        limit: int,
        after: str,
        since: datetime | None,
        held_to: datetime | None,
        until: datetime | None = None,
        other_than: str = "",
    ) -> list[str]:
        # max() over no row is 1970, as the stale read takes a missing key
        stamp = """(
                  SELECT max(updated_at) FROM loom.code_index_state FINAL
                  WHERE org = {org:String} AND namespace = {ns:String}
                    AND state_key = {key:String} AND state_value != '')"""
        if held_to is not None:
            stamp = f"least({{held_to:DateTime}}, {stamp})"
        rows = await self._ch.query_all(
            f"""
            SELECT path
            FROM loom.code_files FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND tombstoned_at IS NULL
              AND path > {{after:String}} AND {owned}
              AND created_at > {stamp}
              {"AND created_at >= {since:DateTime}" if since is not None else ""}
              {"AND created_at <= {until:DateTime}" if until is not None else ""}
              {"AND indexed_commit != {other_than:String}" if other_than else ""}
            ORDER BY path
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "key": watermark_key,
                **owned_params,
                "after": after,
                "limit": limit,
                **({"since": since} if since is not None else {}),
                **({"until": until} if until is not None else {}),
                **({"other_than": other_than} if other_than else {}),
                **({"held_to": held_to} if held_to is not None else {}),
            },
        )
        return [str(r["path"]) for r in rows]

    async def scip_row_commits(self, org: str, ns: str, paths: list[str]) -> dict[str, set[str]]:
        """Path -> the commits of the newest version of each compiler-tier symbol and edge
        row at it, live or a tombstone, which an apply writes at the commit of the build
        that retired the row (`scip_delta`), for each of `paths` holding one. The paths
        travel in lists that each fit one HTTP form field (`chunks`)."""
        found: dict[str, set[str]] = {}
        for part in chunks(list(dict.fromkeys(paths))):
            rows = await self._ch.query_all(
                """
                SELECT path, groupUniqArray(toString(commit)) AS commits FROM (
                    SELECT path, argMax(indexed_commit, version) AS commit
                    FROM loom.code_symbols
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)}
                    GROUP BY qualified_name, symbol_id, path
                    UNION ALL
                    SELECT path, argMax(indexed_commit, version) AS commit
                    FROM loom.code_edges
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)}
                    GROUP BY edge_kind, to_symbol_id, from_symbol_id, path, line
                )
                GROUP BY path
                """,
                {"org": org, "ns": ns, "paths": part},
            )
            for r in rows:
                found[str(r["path"])] = {str(c or "").rstrip("\0") for c in r["commits"]}
        return found

    async def scip_last_rows(self, org: str, ns: str, paths: list[str]) -> dict[str, LastRow]:
        """Path -> the newest compiler-tier symbol or edge row at it, live or a tombstone
        (`scip_row_commits`), for each of `paths` holding one: a row of the last build that
        wrote the file, where the row of a key an earlier build retired still names that
        build's. The paths travel in lists that each fit one HTTP form field (`chunks`)."""
        found: dict[str, LastRow] = {}
        for part in chunks(list(dict.fromkeys(paths))):
            rows = await self._ch.query_all(
                """
                SELECT path, toString(argMax(commit, at)) AS commit, max(at) AS version,
                       argMax(gone, at) AS retired
                FROM (
                    SELECT path, argMax(indexed_commit, version) AS commit, max(version) AS at,
                           argMax(tombstoned_at IS NOT NULL, version) AS gone
                    FROM loom.code_symbols
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)}
                    GROUP BY path
                    UNION ALL
                    SELECT path, argMax(indexed_commit, version) AS commit, max(version) AS at,
                           0 AS gone
                    FROM loom.code_edges
                    WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
                      AND path IN {paths:Array(String)}
                    GROUP BY path
                )
                GROUP BY path
                """,
                {"org": org, "ns": ns, "paths": part},
            )
            for r in rows:
                commit = str(r["commit"] or "").rstrip("\0")
                found[str(r["path"])] = LastRow(commit, int(r["version"]), bool(r["retired"]))
        return found

    async def scip_newest_symbol(self, org: str, ns: str) -> int:
        """The newest version of the namespace's compiler-tier symbol rows, live or a
        tombstone, at any path; 0 for none. Reads the one column."""
        row = await self._ch.query_one(
            """
            SELECT max(version) AS newest FROM loom.code_symbols
            WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'scip'
            """,
            {"org": org, "ns": ns},
        )
        return int(row["newest"] or 0) if row else 0

    async def scip_key_commits(
        self, org: str, ns: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """(qualified_name, symbol_id) -> the commit of the newest version of the compiler
        tier's symbol row of that key, live or a tombstone, at any path, for each of `keys`
        holding one. The row's key holds no path: a build that moved a symbol to another
        file wrote the row that a delta of the file it left would replace."""
        out: dict[tuple[str, str], str] = {}
        for batch in _batched(sorted(set(keys)), 1000):
            key_match, key_params = _reconcile_key_match(batch)
            rows = await self._ch.query_all(
                f"""
                SELECT qualified_name, symbol_id,
                       toString(argMax(indexed_commit, version)) AS commit
                FROM loom.code_symbols
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier = 'scip' AND {key_match}
                GROUP BY qualified_name, symbol_id
                """,
                {"org": org, "ns": ns, **key_params},
            )
            for r in rows:
                key = (str(r["qualified_name"]), str(r["symbol_id"]))
                out[key] = str(r["commit"] or "").rstrip("\0")
        return out

    async def file_revisions(
        self, org: str, ns: str, paths: list[str], *, held_to: datetime | None = None
    ) -> dict[str, tuple[str, str]]:
        """Path -> the commit the fast tier indexed the live row of the file at
        (`indexed_commit`) and the row's blob (`blob_sha`), '' where the row holds none,
        for each of `paths` with a live row; with `held_to`, only the rows written no later
        than it. The paths travel in lists that each fit one HTTP form field (`chunks`)."""
        held = " AND created_at <= {held_to:DateTime}" if held_to is not None else ""
        found: dict[str, tuple[str, str]] = {}
        for part in chunks(list(dict.fromkeys(paths))):
            rows = await self._ch.query_all(
                """
                SELECT path, toString(indexed_commit) AS commit, toString(blob_sha) AS blob
                FROM loom.code_files FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND tombstoned_at IS NULL"""
                + held,
                {"org": org, "ns": ns, "paths": part}
                | ({"held_to": held_to} if held_to is not None else {}),
            )
            for r in rows:
                commit, blob = (str(r[k] or "").rstrip("\0") for k in ("commit", "blob"))
                found[str(r["path"])] = (commit, blob)
        return found

    async def scip_revision_marks(self, org: str, ns: str, tier: str) -> dict[str, str]:
        """Path -> commit of each `tier` mark a build wrote for a row it did not compile
        (`REVISION_MARK` and the build's commit, `scip_delta.uncovered_of`)."""
        rows = await self._ch.query_all(
            """
            SELECT arrayStringConcat(arraySlice(splitByChar(':', state_key), 3), ':') AS path,
                   substring(state_value, length({value:String}) + 1) AS commit
            FROM loom.code_index_state FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND startsWith(state_key, {mark:String}) AND startsWith(state_value, {value:String})
            """,
            {"org": org, "ns": ns, "mark": f"{SCIP_STALE_PREFIX}{tier}:", "value": REVISION_MARK},
        )
        return {str(r["path"]): str(r["commit"]) for r in rows}

    async def scip_stale_marks(
        self,
        org: str,
        ns: str,
        tier: str | None = None,
        *,
        value: str = "",
        value_prefix: str = "",
        paths: list[str] | None = None,
    ) -> set[str]:
        """The paths `tier` (every tier when None) holds marked stale
        (`SCIP_STALE_PREFIX`): its last delta for each skipped the file's document, the Go
        watermark moved past a change to the file without applying it, or a build found its
        row indexed past the build's commit, and this build has not ended the mark since
        (`_marks_in_force`). With `value`, only the marks that hold it; with `value_prefix`,
        only those whose value starts with it; with `paths`, only theirs, whose marks travel
        in lists that each fit one HTTP form field (`chunks`)."""
        prefix = f"{SCIP_STALE_PREFIX}{tier}:" if tier else SCIP_STALE_PREFIX
        keys = "startsWith(state_key, {mark:String})"
        if value:
            keys += " AND state_value = {value:String}"
        if value_prefix:
            keys += " AND startsWith(state_value, {value_prefix:String})"
        groups: list[list[str]] = [[]]
        if paths is not None:
            keys += " AND state_key IN {marks:Array(String)}"
            tiers = [tier] if tier else [t.producer for t in TIERS]
            marks = [f"{SCIP_STALE_PREFIX}{t}:{p}" for p in dict.fromkeys(paths) for t in tiers]
            groups = list(chunks(marks))
        marked: set[str] = set()
        for group in groups:
            rows = await self._ch.query_all(
                _marks_in_force(keys),
                {
                    "org": org,
                    "ns": ns,
                    "mark": prefix,
                    "value": value,
                    "value_prefix": value_prefix,
                    "marks": group,
                },
            )
            marked |= {str(r["path"]) for r in rows}
        return marked

    async def scip_stale_sample(
        self, org: str, ns: str, tier: str | None = None, *, limit: int = STALE_SAMPLE
    ) -> set[str]:
        """Up to `limit` of the paths `scip_stale_marks` would return, in a read the store
        stops at `limit`: the answer to "is any file marked stale" (a non-empty set) and
        the files a note can name, without fetching every mark of a namespace a full pass
        marked whole. An emptied mark is no row here either (`_marks_in_force`). A point
        read of the asked tiers' watermarks and keys comes first (`_unmoved_applies`): an
        apply one of those keys names, its move not followed, adds one entry beside the
        paths, `UNMOVED_APPLY`, as its files read stale, and a sample of one that holds it
        reads no mark. A claim marks such an apply's files before it gives the key up, and
        both reads are sequential (`own_write_reads`), so they see at least one of the two:
        a replica behind the mark cannot answer the second once the first saw the key
        given up."""
        tiers = {t.watermark_key for t in TIERS if tier in (None, t.producer)}
        with own_write_reads():
            sample = {UNMOVED_APPLY} if await self._unmoved_applies(org, ns, tiers) else set()
            if limit > 1 or not sample:
                prefix = f"{SCIP_STALE_PREFIX}{tier}:" if tier else SCIP_STALE_PREFIX
                rows = await self._ch.query_all(
                    _marks_in_force("startsWith(state_key, {mark:String})")
                    + " LIMIT {limit:UInt32}",
                    {"org": org, "ns": ns, "mark": prefix, "limit": limit},
                )
                sample |= {str(r["path"]) for r in rows}
        return sample

    async def live_scip_paths(self, org: str, ns: str) -> set[str]:
        """Every path holding a live compiler-tier symbol row: one namespace-wide
        distinct read, the symbol half of `live_scip_rowed_paths`, with sequential
        consistency, as `scip_rowed_paths` reads."""
        with own_write_reads():
            rows = await self._ch.query_all(
                """
                SELECT DISTINCT path
                FROM loom.code_symbols FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tier = 'scip' AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns},
            )
        return {str(r["path"]) for r in rows}

    async def live_scip_rowed_paths(self, org: str, ns: str) -> set[str]:
        """Every path holding a live compiler-tier row, a symbol or an edge from the file:
        what a full Go, TypeScript, Python or JVM run answers for. A symbol row is keyed
        by its qualified name and signature across the namespace, so two files that
        define one name (`x_linux.go` and `x_darwin.go`, each for its platform) share one
        row, which the file applied last holds, and the other keeps its edges alone.
        Beside `live_scip_paths`, one distinct read of the namespace's compiler-tier edge
        paths without `FINAL` (the `by_path` projection serves it), a superset, as an
        unmerged key's older live version can stand beside its tombstone; the paths that
        read alone found are confirmed by point reads (`scip_rowed_paths`). Every read is
        made with sequential consistency, as `scip_rowed_paths` reads."""
        with own_write_reads():
            rowed = await self.live_scip_paths(org, ns)
            rows = await self._ch.query_all(
                """
                SELECT DISTINCT path
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tier = 'scip' AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns},
            )
            if edged := sorted({str(r["path"]) for r in rows} - rowed):
                rowed |= await self.scip_rowed_paths(org, ns, edged)
        return rowed

    async def types_for_paths(
        self,
        org: str,
        ns: str,
        paths: list[str],
        *,
        limit: int = 400,
        with_revision: bool = False,
    ) -> list[dict[str, Any]]:
        """Class / struct / enum rows WITH a body extent in the given paths —
        the fallback scope for a line that sits in no function (a member
        declaration in a header). Single-line rows (forward declarations,
        compiler-only sightings) are excluded at the query: they cannot
        enclose anything but themselves."""
        return await self.functions_for_paths(
            org,
            ns,
            paths,
            limit=limit,
            kinds=ENCLOSING_KINDS,
            with_extent_only=True,
            with_revision=with_revision,
        )

    async def _tagged_chunk_hashes(self, org: str, ns: str, ids: list[str]) -> dict[str, str]:
        """The earliest live tagged chunk per id. One id needs no array expansion
        or grouping. An empty aggregate must leave the id for the line lookup."""
        if len(ids) == 1:
            rows = await self._ch.query_all(
                """
                SELECT argMin(content_hash, start_line) AS h
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tombstoned_at IS NULL AND has(symbol_ids, {id:String})
                HAVING count() > 0
                """,
                {"org": org, "ns": ns, "id": ids[0]},
            )
            return {ids[0]: _hex(rows[0]["h"])} if rows and rows[0].get("h") else {}
        tagged = await self._ch.query_all(
            """
            SELECT sid, argMin(content_hash, start_line) AS h
            FROM (
                SELECT arrayJoin(symbol_ids) AS sid, content_hash, start_line
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND tombstoned_at IS NULL
                  AND hasAny(symbol_ids, {ids:Array(String)})
            )
            WHERE sid IN {ids:Array(String)}
            GROUP BY sid
            """,
            {"org": org, "ns": ns, "ids": ids},
        )
        return {str(r["sid"]): _hex(r["h"]) for r in tagged if r.get("h")}

    async def chunk_hashes_for_symbols(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        """symbol_id -> content_hash of its defining retrieval chunk.

        Large declarations can span several chunks; classes have skeleton chunks.
        Memory links use complete normalized declaration fingerprints from
        `server.code.app.memory_links.parsed`.

        Two passes. (1) The lowest-start live chunk TAGGED with the id — but
        chunk symbol_ids come from the tree-sitter ingest, and the compiler
        tier hashes the same definition to a different id (parameter text vs
        scip overload hash), so a scip row matches nothing here. (2) For ids
        still unresolved, the tightest live chunk at the row's path that
        CONTAINS its start_line — the same fallback `symbol_body` uses.
        Pass `rows` (symbol rows with symbol_id/path/start_line) to enable
        pass 2. Ids resolved by neither are absent (unknown, not stale)."""
        ids = [s for s in symbol_ids if s][:200]
        if not ids:
            return {}
        out = await self._tagged_chunk_hashes(org, ns, ids)
        pending = [
            r
            for r in (rows or [])
            if str(r.get("symbol_id") or "") in ids
            and str(r["symbol_id"]) not in out
            and r.get("path")
            and int(r.get("start_line") or 0) > 0
        ]
        pending = pending[:20]
        if not pending:
            return out
        # One read of the pending rows' files, then the tightest chunk that
        # contains each row's line (ties: the earlier start), in Python.
        chunks = await self._ch.query_all(
            """
            SELECT path, start_line, end_line, content_hash FROM loom.code_chunks FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND path IN {paths:Array(String)} AND tombstoned_at IS NULL
              AND start_line <= {max_line:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "paths": sorted({str(r["path"]) for r in pending}),
                "max_line": max(int(r.get("start_line") or 0) for r in pending),
            },
        )
        by_path: dict[str, list[dict[str, Any]]] = {}
        for c in chunks:
            if c.get("content_hash"):
                by_path.setdefault(str(c["path"]), []).append(c)
        for r in pending:
            line = int(r.get("start_line") or 0)
            around = [
                c
                for c in by_path.get(str(r["path"]), [])
                if int(c["start_line"]) <= line <= int(c["end_line"])
            ]
            if around:
                best = min(
                    around,
                    key=lambda c: (int(c["end_line"]) - int(c["start_line"]), int(c["start_line"])),
                )
                out[str(r["symbol_id"])] = _hex(best["content_hash"])
        return out

    async def symbol_ids_for_names(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[str]]:
        """qualified_name -> live symbol ids across BOTH tiers. The one join
        key the chunk table (scope), the parser tier and the compiler tier
        share — ids differ per tier for the same definition."""
        want = [n for n in names if n][:100]
        if not want:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT qualified_name, symbol_id
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND qualified_name IN {names:Array(String)} AND tombstoned_at IS NULL
            LIMIT 2000
            """,
            {"org": org, "ns": ns, "names": want},
        )
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(str(r["qualified_name"]), []).append(str(r["symbol_id"]))
        return out

    async def symbols_named(
        self, org: str, ns: str, names: list[str], *, qualified: list[str], per_name: int
    ) -> list[dict[str, Any]]:
        """Live `(name, qualified_name, path, kind)` rows whose bare name is one of
        `names`, at most `per_name` live keys per name: a name with that many says
        nothing about where it is defined. `qualified` holds the dotted spellings a
        caller reads some of those names by (`Model.save`): the keys whose qualified
        name ends with one are bounded apart, so the one `save` a spelling names is not
        lost among the others. Keys come from the name-keyed side table (a point read
        per name) and the live rows from the full key, as in `symbols_by_name`. The side
        table keeps every version of a key and its dead keys, so the bound is taken
        after the newest version decides liveness, as in `name_candidate_views`: a
        caller that gets `per_name` rows for a name, or for a spelling, knows the read
        stopped there. Tree-sitter rows only: a chunk's scope is their qualified name
        (the compiler tier names some differently)."""
        if not names:
            return []
        rows: list[dict[str, Any]] = await self._ch.query_all(
            """
            SELECT name, qualified_name, path, kind
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
              AND (qualified_name, symbol_id) IN (
                  SELECT qualified_name, symbol_id
                  FROM (
                      SELECT name, qualified_name, symbol_id,
                             argMax(tombstoned_at IS NULL, version) AS is_live
                      FROM loom.code_symbol_names
                      WHERE org = {org:String} AND namespace = {ns:String}
                        AND name IN {names:Array(String)} AND tier = 'treesitter'
                      GROUP BY name, qualified_name, symbol_id
                      HAVING is_live = 1
                      LIMIT {per_name:UInt32} BY name, arrayMap(
                          spelling -> endsWith(
                              concat('.', replaceAll(
                                  if(startsWith(qualified_name, '/')
                                     AND match(qualified_name, {python_root_re:String}),
                                     replaceOne(substring(qualified_name, 2), '.py::', '::'),
                                     qualified_name),
                                  '::', '.')),
                              concat('.', spelling)
                          ),
                          {qualified:Array(String)}
                      )
                  )
              )
              AND tombstoned_at IS NULL
            """,
            {
                "org": org,
                "ns": ns,
                "names": names,
                "qualified": qualified,
                "per_name": per_name,
                "python_root_re": _PYTHON_ROOT_RE,
            },
        )
        return rows

    async def symbols_fuzzy(
        self,
        org: str,
        ns: str,
        needle: str,
        *,
        limit: int = 25,
        path: str = "",
        tests_only: bool = False,
        vote_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Symbols whose name contains `needle`, case-insensitively.
        A search vote needs only a single hit marker when a live symbol matches.

        The `lower(name) LIKE` gate is what the n-gram index
        on `lower(name)` answers per granule — the
        `positionCaseInsensitive` predicate alone is a namespace-wide scan
        under FINAL (855k rows, 119 MB per call on the ClickHouse repository)
        because the index on `name` is case-sensitive and
        `position` is not an indexed function. The position predicate stays
        for its exact semantics; the gate never excludes a row it accepts."""
        matches = (
            """
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND lower(name) LIKE {like:String}
              AND positionCaseInsensitive(name, {needle:String}) > 0
              AND tombstoned_at IS NULL
            """
            + ("AND path = {path:String}\n" if path else "")
            + ("AND match(path, {test_path_pattern:String})\n" if tests_only else "")
        )
        params = {
            "org": org,
            "ns": ns,
            "needle": needle,
            "like": like_contains(needle.lower()),
            "path": path,
            **({"test_path_pattern": TEST_PATH_PATTERN} if tests_only else {}),
        }
        if vote_only:
            # Sorting and merging tiers cannot change whether the match set is empty.
            with decision_reads():
                return await self._ch.query_all("SELECT 1 AS hit " + matches + " LIMIT 1", params)
        rows = await self._ch.query_all(
            "SELECT * "
            + matches
            + " ORDER BY tier DESC, length(name), qualified_name LIMIT {limit:UInt32}",
            {**params, "limit": limit},
        )
        return _prefer_scip(rows)

    async def members_of(
        self, org: str, ns: str, qualified_names: list[str], limit: int = 64
    ) -> list[dict[str, Any]]:
        """Direct members of container symbols: rows whose qualified name extends a
        seed's by exactly one `::` segment, or for a Java or Scala row one `.` member (a
        nested type `m::Outer.Inner` is a member of `m::Outer`, its method
        `m::Outer.Inner.run` is not). A `.` member is a type or a method a JVM lane or the
        compiler tier wrote, never an object or a column of the file's SQL
        (`_DOT_MEMBER_KINDS`). The key starts `(org, namespace, tier, qualified_name)`,
        and the key analysis reads no bound inside `arrayExists`: `lo` and `hi` hold every
        seed's members (`q::…` and `q.…` sort from `q` to below `q;`), so the read is one
        range per tier, from the least seed to the greatest. Each arm tests the prefix
        first and the path pattern last. The pattern is bound, never interpolated
        (ClickHouse string literals eat backslashes)."""
        if not qualified_names:
            return []
        seeds = qualified_names[:8]
        rows = await self._ch.query_all(
            """
            SELECT symbol_id, qualified_name, name, kind, path, tier, start_line
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
              AND qualified_name >= {lo:String} AND qualified_name < {hi:String}
              AND arrayExists(
                    q -> (startsWith(qualified_name, concat(q, '::'))
                          AND position(substring(qualified_name, length(q) + 3), '::') = 0)
                         OR (startsWith(qualified_name, concat(q, '.'))
                             AND position(substring(qualified_name, length(q) + 2), '.') = 0
                             AND has({dot_member_kinds:Array(String)}, kind)
                             AND NOT (kind = 'function' AND startsWith(signature, 'function '))
                             AND match(path, {dot_member_path:String})),
                    {qns:Array(String)})
            ORDER BY qualified_name
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "qns": seeds,
                "lo": min(seeds),
                # `;` sorts after both `:` and `.`, in bytes as in code points
                "hi": max(f"{q};" for q in seeds),
                "limit": int(limit),
                "dot_member_path": _DOT_MEMBER_PATH,
                "dot_member_kinds": list(_DOT_MEMBER_KINDS),
            },
        )
        return _prefer_scip(rows)

    async def parser_definitions(
        self,
        org: str,
        ns: str,
        *,
        names: list[str] | None = None,
        qualified_names: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Live tree-sitter definitions with a bare name in `names` or a qualified name in
        `qualified_names`. Tree-sitter rows only: their qualified name is the identity a
        memory's code link keys on (the compiler tier names some differently)."""
        if not names and not qualified_names:
            return []
        # a long list is read a slice at a time, names and qualified names apart
        found = []
        for part in chunks(sorted(set(names or ()))):
            found += await self._parser_definitions(org, ns, part, [])
        for part in chunks(sorted(set(qualified_names or ()))):
            found += await self._parser_definitions(org, ns, [], part)
        return list({(r["qualified_name"], r["symbol_id"], r["path"]): r for r in found}.values())

    async def _parser_definitions(
        self, org: str, ns: str, names: list[str], qualified_names: list[str]
    ) -> list[dict[str, Any]]:
        return await self._ch.query_all(
            """
            SELECT qualified_name, symbol_id, name, kind, path, start_line, end_line, signature
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
              AND (qualified_name IN {qns:Array(String)}
                   OR (qualified_name, symbol_id) IN (
                       SELECT qualified_name, symbol_id FROM loom.code_symbol_names
                       WHERE org = {org:String} AND namespace = {ns:String}
                         AND tier = 'treesitter' AND name IN {names:Array(String)}))
              AND tombstoned_at IS NULL
            """,
            {
                "org": org,
                "ns": ns,
                "names": names,
                "qns": qualified_names,
            },
        )

    async def symbol_definitions(
        self, org: str, ns: str, mention: str, *, file: str, limit: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """The live tree-sitter definitions `mention` names, of `file` unless it is '': the
        first `limit` rows in (path, qualified_name) order, and whether the read held more.
        Both filters run before the `LIMIT`, so it counts only those definitions, never
        every definition of the bare name: `anchor.names_symbol` (the qualified name, or
        its package's spelling in an `__init__.py`, is `mention` or ends in `.` + it, `::`
        read as `.`) and `anchor.path_matches`. Rows are counted as read, before the rows
        that name one definition twice (overloads, a property and its setter) collapse."""
        dotted = mention.replace("::", ".")
        rows = await self._ch.query_all(
            """
            WITH if(startsWith(qualified_name, '/')
                    AND match(qualified_name, {python_root_re:String}),
                    if(startsWith(qualified_name, concat('/', path, '::')),
                       replaceOne(substring(qualified_name, 2), '.py::', '::'), ''),
                    qualified_name) AS import_name
            SELECT qualified_name, symbol_id, name, kind, path, start_line, end_line, signature
            FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
              AND (qualified_name = {qn:String}
                   OR (qualified_name, symbol_id) IN (
                       SELECT qualified_name, symbol_id FROM loom.code_symbol_names
                       WHERE org = {org:String} AND namespace = {ns:String}
                         AND tier = 'treesitter' AND name = {name:String}))
              AND (replaceAll(qualified_name, '::', '.') = {dotted:String}
                   OR endsWith(concat('.', replaceAll(import_name, '::', '.')), {suffix:String})
                   OR (endsWith(path, '/__init__.py')
                       AND endsWith(concat('.', replaceAll(
                           replaceOne(import_name, '.__init__::', '::'), '::', '.')),
                           {suffix:String})))
              AND ({file:String} = '' OR path = {file:String}
                   OR endsWith(path, concat('/', {file:String}))
                   OR endsWith({file:String}, concat('/', path)))
              AND tombstoned_at IS NULL
            ORDER BY path, qualified_name
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "qn": mention,
                "dotted": dotted,
                "python_root_re": _PYTHON_ROOT_RE,
                "name": dotted.rsplit(".", 1)[-1],
                "suffix": "." + dotted,
                "file": file,
                "limit": limit + 1,  # one row past the bound says whether it cut
            },
        )
        return rows[:limit], len(rows) > limit

    async def file_parser_definitions(
        self, org: str, ns: str, path: str, *, names: list[str], qualified_names: list[str]
    ) -> list[dict[str, Any]]:
        """`parser_definitions` of the one file `path`, in `start_line` order, each with its
        `signature` cut at 500 characters. The keys are found without FINAL, where the
        path skip index prunes granules, then read under FINAL by key, so a bare name the
        whole repository defines (`get`, `run`) reads its rows in this file, not in every
        file that defines it. A key whose newest version is tombstoned or lives at another
        path drops out in the FINAL read."""
        found: list[dict[str, Any]] = []
        empty: list[str] = []
        # one statement unless a list outgrows its form field
        for by_name, by_qualified_name in zip_longest(
            chunks(sorted(set(names))), chunks(sorted(set(qualified_names))), fillvalue=empty
        ):
            found += await self._ch.query_all(
                """
                SELECT qualified_name, symbol_id, name, kind, path, start_line, end_line,
                       leftUTF8(signature, 500) AS signature
                FROM loom.code_symbols FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
                  AND (qualified_name, symbol_id) IN (
                      SELECT qualified_name, symbol_id FROM loom.code_symbols
                      WHERE org = {org:String} AND namespace = {ns:String}
                        AND tier = 'treesitter' AND path = {path:String}
                        AND (name IN {names:Array(String)}
                             OR qualified_name IN {qns:Array(String)}))
                  AND path = {path:String} AND tombstoned_at IS NULL
                """,
                {
                    "org": org,
                    "ns": ns,
                    "path": path,
                    "names": by_name,
                    "qns": by_qualified_name,
                },
            )
        # In line order across statements: a file's rows are few.
        found.sort(key=lambda r: int(r["start_line"]))
        return found

    async def type_candidates(
        self,
        org: str,
        ns: str,
        *,
        kinds: Sequence[str],
        schema_kinds: Sequence[str],
        schema_paths: str,
        record_kinds: Sequence[str],
        excluded_paths: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        """The live tree-sitter definitions of `kinds` with a name, outside the paths the
        regular expression `excluded_paths` matches: their key, `name`, `kind` and `path`,
        at most `limit`. Past `limit` the kept rows are those of `schema_kinds` or under
        `schema_paths` first, then those of `record_kinds`, then the rest in a hash order
        of the key: the same rows on every read, favouring no part of the alphabet.

        No FINAL: under FINAL a filter on kind or path, which are not in the sort key,
        re-expands to the namespace's every row. The newest version of each key wins
        through `argMax`, as in `symbol_names_for_paths`, and kind, name and path are
        filtered before the grouping, so only the type rows are aggregated. A key whose
        kind or path changed can pass on an older version: `type_rows_by_key` reads it
        again under FINAL."""
        return await self._ch.query_all(
            """
            SELECT qualified_name, symbol_id, last_name AS name, last_kind AS kind,
                   last_path AS path
            FROM (
                -- Aliases apart from the columns: one named `kind` would put the
                -- aggregate in the WHERE below.
                SELECT qualified_name, symbol_id,
                       argMax(name, version) AS last_name, argMax(kind, version) AS last_kind,
                       argMax(path, version) AS last_path,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_symbols
                WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
                  AND kind IN {kinds:Array(String)} AND name != ''
                  AND NOT match(path, {excluded:String})
                GROUP BY qualified_name, symbol_id
                HAVING is_live = 1
            )
            ORDER BY (kind IN {schema_kinds:Array(String)} OR match(path, {schema:String})) DESC,
                     kind IN {record_kinds:Array(String)} DESC,
                     cityHash64(qualified_name, symbol_id)
            LIMIT {lim:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "kinds": list(kinds),
                "schema_kinds": list(schema_kinds),
                "schema": schema_paths,
                "record_kinds": list(record_kinds),
                "excluded": excluded_paths,
                "lim": int(limit),
            },
            settings={"max_execution_time": TYPE_READ_S},
        )

    async def type_rows_by_key(
        self, org: str, ns: str, keys: Sequence[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        """The live tree-sitter rows of `keys` (qualified name, symbol id) as they are now:
        `kind`, `path` and the first 600 characters of `doc`. FINAL by key: every
        predicate ahead of the tombstone is a sort-key column, so FINAL merges only these
        keys' rows. A key whose newest version is tombstoned is absent."""
        out: list[dict[str, Any]] = []
        for batch in _batched(list(keys), TYPE_ROW_KEYS_MAX):
            key_match, key_params = _reconcile_key_match(batch)
            out += await self._ch.query_all(
                f"""
                SELECT qualified_name, symbol_id, kind, path, leftUTF8(doc_comment, 600) AS doc
                FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier = 'treesitter' AND {key_match}
                  AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, **key_params},
            )
        return out

    async def symbols_by_ids(
        self, org: str, ns: str, symbol_ids: list[str], *, collapse: bool = True
    ) -> list[dict[str, Any]]:
        """Rows by symbol id, both tiers. Use `collapse=False` to check each tier's
        freshness before choosing one definition. The id is the last component of the
        sort key, so a direct read scans the namespace (498k rows / 207 MB
        per call). Key discovery goes through the id-keyed side table
        `code_symbol_ids` (the same pattern as `symbols_by_name`, fed by a
        materialized view on every `code_symbols` insert) and the FINAL read
        then takes the main table by full key. That side table is sorted by id
        in granules of 8192 rows, so a few hundred scattered ids read most of
        the namespace's slice of it; a caller that holds the qualified names
        reads its key, name, kind, signature and span with `symbols_by_keys`."""
        return await self._rows_by_ids(org, ns, symbol_ids, spans=False, collapse=collapse)

    async def symbols_by_keys(
        self,
        org: str,
        ns: str,
        keys: Sequence[tuple[str, str]],
        *,
        independent: Collection[tuple[str, str]] = (),
    ) -> list[dict[str, Any]]:
        """The live rows of both tiers of `keys` ((qualified_name, symbol_id)) with the
        key, name, kind, signature and span, collapsed as `symbols_by_ids` collapses
        them. The key is the table's sort key under the tier, so the primary index serves
        the read and no side-table read finds the keys first. Collapse each independent
        key by itself. A new compiler method could otherwise absorb a parser
        field with the same name on the same line."""
        rows: list[dict[str, Any]] = []
        for batch in _batched(list(dict.fromkeys(keys)), 500):
            key_match, key_params = _reconcile_key_match(batch)
            rows += await self._ch.query_all(
                f"""
                SELECT tier, qualified_name, symbol_id, name, kind, signature, path,
                       start_line, end_line
                FROM loom.code_symbols FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tier IN ('treesitter', 'scip') AND {key_match}
                  AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, **key_params},
            )
        if not independent:
            return _prefer_scip(rows)
        apart: dict[tuple[str, str], list[dict[str, Any]]] = {k: [] for k in independent}
        main: list[dict[str, Any]] = []
        for row in rows:
            apart.get((row["qualified_name"], row["symbol_id"]), main).append(row)
        return _prefer_scip(main) + [r for group in apart.values() for r in _prefer_scip(group)]

    async def symbol_spans_by_ids(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        source_only: bool = False,
        collapse: bool = True,
    ) -> list[dict[str, Any]]:
        """Read only the span and the fields needed for the same tier collapse as
        `symbols_by_ids`. Source-only readers get parser extents with their revisions.
        `collapse=False` keeps every row."""
        return await self._rows_by_ids(
            org, ns, symbol_ids, spans=True, source_only=source_only, collapse=collapse
        )

    async def _rows_by_ids(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        spans: bool,
        collapse: bool,
        source_only: bool = False,
    ) -> list[dict[str, Any]]:
        if not symbol_ids:
            return []
        cols = "tier, qualified_name, symbol_id, name, path, start_line, end_line" if spans else "*"
        tier_filter = "AND tier = 'treesitter'" if source_only else ""
        if source_only:
            cols += ", toString(indexed_commit) AS extent_commit"
        params = {"org": org, "ns": ns, "ids": symbol_ids[:500]}
        # One statement: the subquery's keys prune the main read as bound keys would, so it
        # reads what the two reads sent apart read, less one round trip
        rows = await self._ch.query_all(
            f"""
            SELECT {cols} FROM loom.code_symbols FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              {tier_filter}
              AND (tier, qualified_name, symbol_id) IN (
                  SELECT tier, qualified_name, symbol_id
                  FROM loom.code_symbol_ids
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND symbol_id IN {{ids:Array(String)}}
                    {tier_filter}
              )
              AND tombstoned_at IS NULL
            """,
            params,
        )
        return rows if source_only or not collapse else _prefer_scip(rows)

    async def symbol_paths_for_ids(
        self, org: str, ns: str, symbol_ids: list[str]
    ) -> dict[str, str]:
        """{symbol_id: one live defining path} — dialect narrowing needs to
        know WHICH file defines each candidate table; the
        set-valued `symbol_paths_by_ids` cannot say. The first path in sort
        order wins for an id two files share (a header and its source)."""
        out: dict[str, str] = {}
        for batch in _batched(list(dict.fromkeys(s for s in symbol_ids if s)), 500):
            rows = await self._ch.query_all(
                """
                SELECT symbol_id, min(path) AS path FROM loom.code_symbols FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND symbol_id IN {ids:Array(String)} AND tombstoned_at IS NULL
                GROUP BY symbol_id
                """,
                {"org": org, "ns": ns, "ids": batch},
            )
            out.update({str(r["symbol_id"]): str(r["path"]) for r in rows if r.get("path")})
        return out

    async def symbol_paths_by_ids(self, org: str, ns: str, symbol_ids: list[str]) -> set[str]:
        """Every live path defining any of `symbol_ids` — the files a
        commit's risk refresh reaches. One column where
        `symbols_by_ids` reads them all: `symbol_id` is the sort key's last
        column, so the IN is a scan of the namespace's rows, and the bytes
        are the columns read (signature, doc_comment, decl_paths ... on
        `SELECT *`). A symbol id is (qualified name, signature), not path: a
        header's declaration and its source's definition share one, and both
        files' units carry the id — DISTINCT path names both, where the
        two-tier collapse kept one row per id. 500 ids a statement."""
        out: set[str] = set()
        for batch in _batched(list(dict.fromkeys(s for s in symbol_ids if s)), 500):
            rows = await self._ch.query_all(
                """
                SELECT DISTINCT path FROM loom.code_symbols FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND symbol_id IN {ids:Array(String)} AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, "ids": batch},
            )
            out |= {str(r["path"]) for r in rows if r.get("path")}
        return out

    async def ids_at_paths(
        self, org: str, ns: str, places: Sequence[tuple[str, str]], *, members: bool = False
    ) -> dict[tuple[str, str], list[str]]:
        """(path, qualified name) -> every symbol id either tier ever stored of the
        definitions at `places`; with `members`, of those declared inside them in the same
        file too. The pairs are matched whole, never a name of one in the path of another,
        and a pair read by two statements (one asked for and declared inside another) lists
        each id once, so the answer does not depend on which pairs share a statement. Two
        files' definitions under one id have one row once their parts merge, which names
        one of the files (the sort key holds no path), so the other file's pair has no id
        here; the read has no FINAL, so until then both rows come back. No liveness filter:
        an id holds the signature, and an unchanged caller's edge names the id its callee
        had before a change of signature. Read a page at a time: a class has an id for each
        signature its members ever had."""
        # The tuple IN prunes by the sort key's qualified_name and by the path skip index.
        # The OR that adds the members uses neither, and `path IN` gives the skip index back.
        asked = "(path, qualified_name) IN {places:Array(Tuple(String, String))}"
        if members:
            asked = f"""path IN {{paths:Array(String)}}
                AND ({asked}
                     OR arrayExists(
                         p -> p.1 = path
                              AND (startsWith(qualified_name, concat(p.2, '::'))
                                   OR startsWith(qualified_name, concat(p.2, '.'))),
                         {{places:Array(Tuple(String, String))}}))"""
        # (path, qualified name) -> its ids in the order read, each once
        out: dict[tuple[str, str], dict[str, None]] = {}
        # a pair renders wider than its path: the paths of a part that fits a field fit one
        for part in (p for some in batched(places, IDS_PLACES) for p in chunks(some)):
            after = "", "", ""
            while True:
                rows = await self._ch.query_all(
                    f"""
                    SELECT DISTINCT path, qualified_name, symbol_id FROM loom.code_symbols
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND {asked}
                      AND (path, qualified_name, symbol_id)
                          > {{after:Tuple(String, String, String)}}
                    ORDER BY path, qualified_name, symbol_id
                    LIMIT {{limit:UInt32}}
                    """,
                    {
                        "org": org,
                        "ns": ns,
                        "places": part,
                        "after": after,
                        "limit": IDS_PAGE,
                        **({"paths": sorted({path for path, _ in part})} if members else {}),
                    },
                )
                for r in rows:
                    after = str(r["path"]), str(r["qualified_name"]), str(r["symbol_id"])
                    out.setdefault(after[:2], {})[after[2]] = None
                if len(rows) < IDS_PAGE:
                    break
        return {place: list(ids) for place, ids in out.items()}

    async def symbols_by_signatures(
        self,
        org: str,
        ns: str,
        signatures: list[str],
    ) -> list[dict[str, Any]]:
        """Live symbols whose signature is one of `signatures` (an Angular
        selector is `selector:<name>` on its component class).
        Signature is not in the sort key: one namespace-range read, bounded
        by the small IN list; a namespace holds tens of thousands of rows."""
        if not signatures:
            return []
        return await self._ch.query_all(
            """
            SELECT symbol_id, qualified_name, signature, path FROM loom.code_symbols FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND signature IN {sigs:Array(String)} AND tombstoned_at IS NULL
            """,
            {"org": org, "ns": ns, "sigs": sorted(set(signatures))[:200]},
        )

    async def symbol_names_present(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[str]]:
        """Which of `names` (bare or `Cls::method`) this namespace defines —
        name → the qualified names that match, from the name-keyed side
        table (a point read by (org, namespace, name)) with suffix matching:
        a qualified name equals or is a suffix of
        the stored qualified name, a bare name matches any definition of it.
        One read per namespace for every name; no bodies."""
        wanted = [str(n).strip() for n in names if str(n).strip()][:64]
        if not wanted:
            return {}
        bares = sorted({n.split("::")[-1] for n in wanted})
        rows = await self._ch.query_all(
            """
            SELECT DISTINCT name, qualified_name
            FROM loom.code_symbol_names FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND name IN {bares:Array(String)} AND tombstoned_at IS NULL
            LIMIT 4000
            """,
            {"org": org, "ns": ns, "bares": bares},
        )
        by_bare: dict[str, set[str]] = {}
        for r in rows:
            bare_name = str(r.get("name") or "")
            by_bare.setdefault(bare_name, set()).add(str(r.get("qualified_name") or ""))
        out: dict[str, list[str]] = {}
        for n in wanted:
            bare = n.split("::")[-1]
            quals = by_bare.get(bare, set())
            if "::" in n:
                hits = sorted(q for q in quals if q == n or q.endswith("::" + n))
            else:
                hits = sorted(quals)
            if hits:
                out[n] = hits[:8]
        return out
