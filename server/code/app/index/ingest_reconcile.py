"""The key-diff writes of a file's ingest: a stage's derived rows against the file's
live rows, inserting what is new, re-emitting what moved and tombstoning what is gone."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from typing import Any, Literal

from server.code.app.index.cpu_gate import off_loop
from server.code.app.index.ingest_edges import _derive_edges, _with_deep_recursion
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.risk import CALLER_KINDS
from server.code.app.unit_risk import CallerMove
from server.code.domain.extract.edges_treesitter import Edge
from server.code.domain.extract.lang_sql_dialect import CONF_FOLDER, FACET_DIALECT
from server.code.domain.extract.lang_sql_model import SQL_LANG
from server.code.domain.extract.registrations import (
    FACTS_VERSION,
    FILE_ROLE,
    MAX_SOURCE_BYTES,
    UNREAD,
    Registration,
    registrations,
)
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.blame_range import sha_text
from server.code.store.index import CodeRepo, ScipSite, build_row, scip_site, version_above
from server.core.numbers import float32

logger = logging.getLogger("loom.code_index.ingest")


# Snapshot mode, the `snapshot` parameter of the diffs below. The records are then not
# what a parse of the file yields at `commit_sha` but another Loom instance's live rows of
# the path, shipped ready-made. Each carries `indexed_commit`, the commit its row was
# written at there, and a row written here takes that commit. A live row is kept only
# when every column the record carries agrees, the commit among them: reads compare a
# row's commit with its file's, and a shipped index is the instance's own, column for
# column.


def _commit(record: Any, commit_sha: str, snapshot: bool) -> str:
    """The commit a row written from `record` carries: the ingest's, or in snapshot
    mode the record's own."""
    return str(record.indexed_commit) if snapshot else commit_sha


def _at_other_commit(row: dict[str, Any], record: Any) -> bool:
    """Whether a live row was written at another commit than its record's. ClickHouse
    hands a FixedString back as bytes, or padded: compared as text."""
    return sha_text(row.get("indexed_commit")) != str(record.indexed_commit)


def _text(row: dict[str, Any], column: str) -> str:
    return str(row.get(column) or "")


def _same_symbol_row(row: dict[str, Any], s: Any) -> bool:
    """A doc edit can change the symbol preview without moving the definition."""
    return (
        str(row.get("kind")) == s.kind
        and int(row.get("start_line") or 0) == int(s.start_line)
        and int(row.get("end_line") or 0) == int(s.end_line)
        and str(row.get("signature") or "") == str(s.signature or "")
        and _text(row, "doc_comment") == s.doc_comment
        # A return type the parser now states re-versions the row; a row read without
        # the column (None) counts as unchanged
        and (
            row.get("return_type") is None
            or str(row.get("return_type") or "") == str(getattr(s, "return_type", "") or "")
        )
    )


def _symbol_as_shipped(row: dict[str, Any], s: Any) -> bool:
    """Snapshot mode: the live symbol row holds every column of the record."""
    return (
        _same_symbol_row(row, s) and _text(row, "name") == s.name and not _at_other_commit(row, s)
    )


async def _reconcile_symbols(
    repo: CodeRepo,
    org: str,
    ns: str,
    pf: ParsedFile,
    path: str,
    commit_sha: str,
    stats: FileIngestStats,
    *,
    run_symbol: bool,
) -> bool:
    """Reconcile the parsed symbols and report whether any row changed."""
    if not run_symbol:
        return False
    return await write_symbol_diff(repo, org, ns, path, pf.symbols, commit_sha, stats)


async def write_symbol_diff(
    repo: CodeRepo,
    org: str,
    ns: str,
    path: str,
    symbols: Sequence[Any],
    commit_sha: str,
    stats: FileIngestStats,
    *,
    snapshot: bool = False,
    held_elsewhere: AbstractSet[tuple[str, str]] = frozenset(),
) -> bool:
    """Keep unchanged parser rows, rewrite changed ones and tombstone removed symbols.
    Of each symbol the diff reads `qualified_name`, `id`, `name`,
    `kind`, `signature`, `return_type`, `start_line`, `end_line` and `doc_comment`.
    Returns whether anything was written.

    `snapshot`: see the note on snapshot mode above. `held_elsewhere` names the
    (qualified name, id) keys other paths of the same round hold. A symbol's key has no
    path, so a function that moved to another file keeps its key: the file that lost it
    must not tombstone the row the file that gained it writes in the same round."""
    same = _symbol_as_shipped if snapshot else _same_symbol_row
    existing_syms = await repo.live_symbols_for_path(org, ns, path, "treesitter")
    existing_sym_keys = {(str(r["qualified_name"]), str(r["symbol_id"])): r for r in existing_syms}
    new_sym_keys = set()
    sym_rows = []
    for s in symbols:
        key = (s.qualified_name, s.id)
        if key in new_sym_keys:
            continue
        new_sym_keys.add(key)
        existing_row = existing_sym_keys.get(key)
        if existing_row is not None and same(existing_row, s):
            continue  # unchanged symbol — keep the live row
        if existing_row is not None:
            # The same symbol has a new span or metadata.
            stats.symbols_moved += 1
        else:
            stats.symbol_names_added.append(s.name)
        sym_rows.append(
            build_row(
                "code_symbols",
                org=org,
                namespace=ns,
                tier="treesitter",
                qualified_name=s.qualified_name,
                symbol_id=s.id,
                name=s.name,
                kind=s.kind,
                signature=s.signature,
                return_type=s.return_type,
                path=path,
                start_line=s.start_line,
                end_line=s.end_line,
                doc_comment=s.doc_comment,
                indexed_commit=_commit(s, commit_sha, snapshot),
            )
        )
    gone = {
        key: row
        for key, row in existing_sym_keys.items()
        if key not in new_sym_keys and key not in held_elsewhere
    }
    sym_tombstones = [CodeRepo.tombstone_of("code_symbols", row) for row in gone.values()]
    stats.symbols_new = len(sym_rows)
    stats.symbols_tombstoned = len(sym_tombstones)
    for key, row in gone.items():
        stats.symbol_names_removed.append(str(row.get("name") or key[0].split("::")[-1]))
        stats.symbols_tombstoned_ids.append(key[1])
    stats.symbol_summaries = [
        {
            "qualified_name": s.qualified_name,
            "signature": s.signature,
            "symbol_id": s.id,
            "path": path,
            "kind": s.kind,
        }
        for s in symbols
    ]
    await repo.insert_rows("code_symbols", sym_rows + sym_tombstones)
    return bool(sym_rows or sym_tombstones)


async def _reconcile_facets(
    repo: CodeRepo,
    org: str,
    ns: str,
    path: str,
    facets: Sequence[Any],
    commit_sha: str,
    *,
    table: Literal["code_test_facets", "code_contract_facets"],
    snapshot: bool = False,
) -> bool:
    """Key-diff one file's facet rows in `table` against the live ones: a (kind, name,
    ordinal) the parse still yields on the same line is kept, a moved or new one is
    written, a vanished one is tombstoned. Of each facet it reads `kind`, `name`,
    `ordinal`, `line` and `confidence`. Returns whether anything was written.

    `snapshot`: see the note on snapshot mode above. A snapshot holds the folder-inherited
    rows of the instance that built it, so a live row the records lack is always
    tombstoned, a folder-inherited one too."""
    test_facets = table == "code_test_facets"
    read = repo.live_facets_for_path if test_facets else repo.live_contracts_for_path
    live = await read(org, ns, path)
    live_by_key = {(str(r["facet_kind"]), str(r["name"]), int(r["ordinal"])): r for r in live}
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for f in facets:
        key = (f.kind, f.name, f.ordinal)
        if key in seen:
            continue
        seen.add(key)
        row = live_by_key.get(key)
        if (
            row is not None
            and int(row["line"]) == f.line
            and abs(float(row["confidence"]) - f.confidence) < 1e-6
            and not (snapshot and _at_other_commit(row, f))
        ):
            continue
        rows.append(
            build_row(
                table,
                org=org,
                namespace=ns,
                facet_kind=f.kind,
                name=f.name,
                path=path,
                ordinal=f.ordinal,
                line=f.line,
                confidence=f.confidence,
                indexed_commit=_commit(f, commit_sha, snapshot),
            )
        )
    # A folder-inherited dialect is a test facet; no contract row is kept that way
    parse_decided = any(f.kind == FACET_DIALECT for f in facets)
    rows.extend(
        CodeRepo.tombstone_of(table, row)
        for key, row in live_by_key.items()
        if key not in seen
        and (snapshot or not (test_facets and _folder_inherited(key, row, parse_decided)))
    )
    if rows:
        await repo.insert_rows(table, rows)
    return bool(rows)


def _folder_inherited(key: tuple[str, str, int], row: dict[str, Any], parse_decided: bool) -> bool:
    """A file-level `dialect` row at the folder confidence was written by `loom code
    backfill --dialect-folder-pass`, not by this parse — the key-diff keeps it unless
    the parse now decides the dialect itself (then the parse's row replaces it)."""
    return (
        key[0] == FACET_DIALECT
        and key[2] == 0
        and not parse_decided
        and abs(float(row["confidence"]) - CONF_FOLDER) < 1e-6
    )


async def _reconcile_registrations(
    repo: CodeRepo,
    org: str,
    ns: str,
    pf: ParsedFile,
    path: str,
    source: bytes,
    commit_sha: str,
    *,
    parsed: bool,
) -> None:
    """Key-diff the registration facts of `path`, whose bytes are `source`, against its live
    rows. The facts follow from the bytes and the rules, so a path read at this blob is
    neither parsed for them nor written again."""
    blob = blob_sha(source)  # not of `pf.source`, which for a notebook is the lifted cells
    live = await repo.live_registrations_for_path(org, ns, path)
    if _facts_read(live, blob):
        return
    facts, version = await read_registrations(pf, path, len(source), parsed=parsed)
    rows = registration_rows(org, ns, path, pf.lang, facts, live, blob, commit_sha, version)
    await repo.insert_rows("code_registrations", rows)


async def read_registrations(
    pf: ParsedFile, path: str, size: int, *, parsed: bool
) -> tuple[list[Registration], int]:
    """The facts of `path`, a file of `size` bytes, and the version of the rules they were
    read under: none for one over `MAX_SOURCE_BYTES`; none and `UNREAD` when the parse
    (`parsed` False) or the extraction failed, so the blob is not recorded as read and a
    later try writes its facts."""
    if size > MAX_SOURCE_BYTES:
        return [], FACTS_VERSION
    if not parsed:
        return [], UNREAD
    try:
        facts = await _with_deep_recursion(lambda: off_loop(registrations, pf, path))
    except Exception as e:  # noqa: BLE001 — facts must not fail the file's ingest
        logger.warning("code ingest: registration facts failed for %s: %r", path, e)
        return [], UNREAD
    return facts, FACTS_VERSION


def _facts_read(live: Sequence[dict[str, Any]], blob: str) -> bool:
    """Whether the path's `file` row says its facts were read from `blob` under these rules
    or a later build's: two builds that serve side by side then never write each other's
    rows again."""
    return any(
        r["role"] == FILE_ROLE and r["symbol"] == blob and int(r["facts_version"]) >= FACTS_VERSION
        for r in live
    )


def registration_rows(
    org: str,
    ns: str,
    path: str,
    lang: str,
    facts: Sequence[Registration],
    live: Sequence[dict[str, Any]],
    blob: str,
    commit_sha: str,
    facts_version: int,
) -> list[dict[str, Any]]:
    """The rows that make `facts`, read from `blob`, the live rows of `path`: the new and
    the changed ones, a tombstone for each that vanished and the path's `file` row, which
    share one insert so the `file` row never stands for facts that were not written."""
    held = {(r["key"], r["role"], int(r["line"]), int(r["ordinal"])): r for r in live}
    rows: list[dict[str, Any]] = []
    for f in (*facts, Registration(FILE_ROLE, "", 0, symbol=blob)):
        row = held.pop((f.key, f.role, f.line, f.ordinal), None)
        values = {"symbol": f.symbol, "container": f.container, "receiver": f.receiver}
        if row is None or f.role == FILE_ROLE or any(row[k] != v for k, v in values.items()):
            rows.append(
                build_row(
                    "code_registrations",
                    org=org,
                    namespace=ns,
                    key=f.key,
                    role=f.role,
                    path=path,
                    line=f.line,
                    ordinal=f.ordinal,
                    lang=lang,
                    facts_version=facts_version,
                    indexed_commit=commit_sha,
                    **values,
                )
            )
    rows.extend(CodeRepo.tombstone_of("code_registrations", row) for row in held.values())
    return rows


async def _reconcile_edges_and_misses(
    repo: CodeRepo,
    org: str,
    ns: str,
    pf: ParsedFile,
    path: str,
    commit_sha: str,
    stats: FileIngestStats,
    *,
    write_guards: bool = True,
) -> list[Edge]:
    """Derive this parse's edges and declined sites against the CURRENT name
    table. Keep unchanged rows, refresh moved sites, insert new keys and
    tombstone those that vanished. Shared
    by the full ingest and the edges-only dependents path; returns the edges
    so the guard stage can derive its records from them. `write_guards`
    keeps the guard diff here (the dependents path, which re-resolves edges
    and so re-derives their guards); `ingest_file` runs the guard stage
    itself, scoped by the heal."""
    edges, misses = await _derive_edges(repo, org, ns, pf, path, stats)
    if stats.edges_only and stats.error:
        # The content did not change: the live rows the last ingest derived are kept,
        # not retired by an extraction that failed.
        return []
    await write_edge_diff(repo, org, ns, path, edges, commit_sha, stats)

    if write_guards:
        await _maybe_write_call_guards(repo, org, ns, pf, path, commit_sha, edges, stats)

    try:
        # A SQL file never records a declined call site (a table nobody creates in the
        # tree is the norm, not a miss), so its live rows are known empty — skip the
        # per-path read, about 1.4 MB a file
        await write_miss_diff(
            repo, org, ns, path, misses, commit_sha, stats, known_empty=pf.lang == SQL_LANG
        )
    except Exception as miss_exc:  # noqa: BLE001 — a disclosure table must never fail an ingest
        logger.warning("code ingest: declined-call rows failed for %s: %s", path, miss_exc)
    return edges


def _edge_as_shipped(row: dict[str, Any], e: Any) -> bool:
    """Snapshot mode also checks the endpoint names and the original commit."""
    return (
        _text(row, "from_qualified_name") == e.from_qualified_name
        and _text(row, "to_qualified_name") == e.to_qualified_name
        and not _at_other_commit(row, e)
    )


async def write_edge_diff(
    repo: CodeRepo,
    org: str,
    ns: str,
    path: str,
    edges: Sequence[Any],
    commit_sha: str,
    stats: FileIngestStats,
    *,
    snapshot: bool = False,
) -> None:
    """Key-diff the edges `path` should hold against its live parser-tier rows: an
    existing key is refreshed when its site ranges or stored confidence change.
    A new key is inserted and one the file no longer holds is tombstoned.
    Of each edge it reads `edge_kind`, `from_symbol_id`,
    `to_symbol_id`, `path`, `line`, `from_qualified_name`, `to_qualified_name` and
    `confidence` and optional `site_ranges`.

    `snapshot`: see the note on snapshot mode above. An existing key whose row differs
    from its record is then written again from the record."""
    existing_edges = await repo.live_edges_for_path(org, ns, path, "treesitter")

    def edge_key(r: dict[str, Any]) -> tuple[str, str, str, str, int]:
        return (
            str(r["edge_kind"]),
            str(r["from_symbol_id"]),
            str(r["to_symbol_id"]),
            str(r["path"]),
            int(r["line"]),
        )

    existing_edge_keys = {edge_key(r): r for r in existing_edges}
    new_edge_keys: set[tuple[str, str, str, str, int]] = set()
    kept: set[tuple[str, str, str, str, int]] = set()
    edge_rows = []
    for e in edges:
        ekey = (e.edge_kind, e.from_symbol_id, e.to_symbol_id, e.path, e.line)
        new_edge_keys.add(ekey)
        held = existing_edge_keys.get(ekey)
        ranges = list(getattr(e, "site_ranges", ()))
        if (
            held is not None
            and ranges == held.get("site_ranges", [])
            and float32(held["confidence"]) == float32(e.confidence)
            and (not snapshot or _edge_as_shipped(held, e))
        ):
            kept.add(ekey)
            continue
        edge_rows.append(
            build_row(
                "code_edges",
                org=org,
                namespace=ns,
                tier="treesitter",
                edge_kind=e.edge_kind,
                to_symbol_id=e.to_symbol_id,
                from_symbol_id=e.from_symbol_id,
                path=e.path,
                line=e.line,
                from_qualified_name=e.from_qualified_name,
                to_qualified_name=e.to_qualified_name,
                confidence=e.confidence,
                site_ranges=ranges,
                indexed_commit=_commit(e, commit_sha, snapshot),
                version=version_above(held) if held is not None else None,
            )
        )
    edge_tombstones = [
        CodeRepo.tombstone_of("code_edges", row)
        for ekey, row in existing_edge_keys.items()
        if ekey not in new_edge_keys
    ]
    stats.edges_new = len(edge_rows)
    stats.edges_tombstoned = len(edge_tombstones)
    replaced = [row for ekey, row in existing_edge_keys.items() if ekey not in kept]
    stored = edge_rows + [existing_edge_keys[ekey] for ekey in kept]
    note_risk_moves(stats, existing_edges, stored, edge_rows + replaced)
    await repo.insert_rows("code_edges", edge_rows + edge_tombstones)


def _caller_group(r: dict[str, Any]) -> tuple[str, str, str]:
    return (str(r["edge_kind"]), str(r["from_qualified_name"]), str(r["to_symbol_id"]))


def note_risk_moves(
    stats: FileIngestStats,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    moved: list[dict[str, Any]],
) -> None:
    """What the commit's risk refresh needs from this file's edge diff. `caller_moves`: for
    each caller-kind (edge kind, caller name, target) with a row the diff wrote or replaced,
    the sites of its rows before the write and after it (`unit_risk.amp_moved_targets`).
    `call_sources`: the callers of the `calls` rows it wrote or replaced, whose callee lists
    those rows feed in every file holding the caller's id (a header holding its source's
    ids). `before` and `after` are the file's stored rows on either side of the write. A
    deleted file passes its rows as `before` and `moved`."""
    touched = {
        _caller_group(r) for r in moved if str(r["edge_kind"]) in CALLER_KINDS and r["to_symbol_id"]
    }
    sites: dict[tuple[str, str, str], tuple[set[ScipSite], set[ScipSite]]] = {
        group: (set(), set()) for group in touched
    }
    for side, rows in enumerate((before, after)):
        for r in rows:
            if (group := _caller_group(r)) in sites:
                sites[group][side].add(scip_site(r))
    stats.caller_moves = sorted(
        CallerMove(group[2], tuple(sorted(was)), tuple(sorted(now)))
        for group, (was, now) in sites.items()
    )
    stats.call_sources = sorted(
        {
            str(r["from_symbol_id"])
            for r in moved
            if str(r["edge_kind"]) == "calls" and r["from_symbol_id"]
        }
    )


def _miss_as_shipped(row: dict[str, Any], m: Any) -> bool:
    """Snapshot mode also checks the caller name and commit."""
    return _text(row, "from_qualified_name") == m.from_qualified_name and not _at_other_commit(
        row, m
    )


async def write_miss_diff(
    repo: CodeRepo,
    org: str,
    ns: str,
    path: str,
    misses: Sequence[Any],
    commit_sha: str,
    stats: FileIngestStats,
    *,
    known_empty: bool = False,
    snapshot: bool = False,
) -> None:
    """Key-diff the declined call sites `path` should hold against its live rows: the
    same per-path tombstone diff as the edges, so a re-ingest that resolves a former miss
    retires its row. Of each site it reads `callee_name`, `path`, `line`,
    `from_symbol_id`, `from_qualified_name`, `call_text`, `disposition` and `candidates`.
    `known_empty` says the path has no live row, and the diff then reads none.

    `snapshot`: see the note on snapshot mode above. A live row is then refreshed in
    place also when only its commit or its caller's name differs. All modes refresh
    the call text and ranges together."""
    existing_misses = [] if known_empty else await repo.live_call_misses_for_path(org, ns, path)

    def miss_key(r: dict[str, Any]) -> tuple[str, str, int, str]:
        return (str(r["callee_name"]), str(r["path"]), int(r["line"]), str(r["from_symbol_id"]))

    existing_miss_keys = {miss_key(r): r for r in existing_misses}
    new_miss_keys: set[tuple[str, str, int, str]] = set()
    miss_rows = []
    refreshed = 0
    for m in misses:
        mkey = (m.callee_name, m.path, m.line, m.from_symbol_id)
        new_miss_keys.add(mkey)
        ranges = list(getattr(m, "site_ranges", ()))
        live = existing_miss_keys.get(mkey)
        if live is not None:
            # The key is the site; the verdict is not. A definition that appeared or
            # vanished in ANOTHER file flips `unresolved` <-> `ambiguous` or moves
            # the candidate count, and the dependents pass re-derives this path
            # exactly to refresh it — same ReplacingMergeTree key, newer version, no
            # tombstone.
            cands = min(m.candidates, 65535)
            if (
                str(live.get("disposition") or "") != m.disposition
                or int(live.get("candidates") or 0) != cands
                or ranges != live.get("site_ranges", [])
                or _text(live, "call_text") != m.call_text
                or (snapshot and not _miss_as_shipped(live, m))
            ):
                miss_rows.append(
                    CodeRepo.moved_of(
                        "code_call_sites_unresolved",
                        live,
                        disposition=m.disposition,
                        candidates=cands,
                        site_ranges=ranges,
                        indexed_commit=_commit(m, commit_sha, snapshot),
                        call_text=m.call_text,
                        from_qualified_name=m.from_qualified_name,
                    )
                )
                refreshed += 1
            continue
        miss_rows.append(
            build_row(
                "code_call_sites_unresolved",
                org=org,
                namespace=ns,
                callee_name=m.callee_name,
                path=m.path,
                line=m.line,
                from_symbol_id=m.from_symbol_id,
                from_qualified_name=m.from_qualified_name,
                call_text=m.call_text,
                disposition=m.disposition,
                candidates=min(m.candidates, 65535),
                site_ranges=ranges,
                indexed_commit=_commit(m, commit_sha, snapshot),
            )
        )
    miss_tombstones = [
        CodeRepo.tombstone_of("code_call_sites_unresolved", row)
        for mkey, row in existing_miss_keys.items()
        if mkey not in new_miss_keys
    ]
    stats.misses_new = len(miss_rows) - refreshed
    stats.misses_refreshed = refreshed
    stats.misses_tombstoned = len(miss_tombstones)
    await repo.insert_rows("code_call_sites_unresolved", miss_rows + miss_tombstones)


async def _maybe_write_call_guards(
    repo: CodeRepo,
    org: str,
    ns: str,
    pf: ParsedFile,
    path: str,
    commit_sha: str,
    edges: list[Edge],
    stats: FileIngestStats,
) -> None:
    """The conditions that guard each caller's call sites: same per-path tombstone diff as the
    edges, written from the SAME pass so a guard row never outlives or predates its edges, and
    never a reason an ingest fails."""
    try:
        await _with_deep_recursion(
            lambda: _reconcile_call_guards(repo, org, ns, pf, path, commit_sha, edges, stats)
        )
    except Exception as guard_exc:  # noqa: BLE001 — a disclosure table must never fail an ingest
        logger.warning("code ingest: call-guard rows failed for %s: %s", path, guard_exc)


async def _reconcile_call_guards(
    repo: CodeRepo,
    org: str,
    ns: str,
    pf: ParsedFile,
    path: str,
    commit_sha: str,
    edges: list[Edge],
    stats: FileIngestStats,
) -> None:
    """Derive the caller-guard records of this parse's call edges and key-diff them
    against the live rows of the path: a caller whose record is unchanged is kept, one
    whose guards or sites changed is re-emitted under its key (newer version, no
    tombstone), new callers inserted, vanished ones tombstoned. A caller none of whose
    calls is conditional has no record and so no row — the table is sparse."""
    from server.code.domain.extract.call_guards import extract_call_guards

    # The walk reads the whole parse — seconds of CPU on a large file — so it runs in a
    # worker thread and the loop keeps serving. The deep-limit retry around this stage
    # still binds the walk: a recursion limit belongs to the interpreter, not to the
    # thread that recurses, and Python-to-Python frames cost no C stack, so a worker
    # thread's stack carries the walk as deep as the tree nests.
    records = await off_loop(extract_call_guards, pf, edges)
    await write_guard_diff(repo, org, ns, path, records, commit_sha, stats)


async def write_guard_diff(
    repo: CodeRepo,
    org: str,
    ns: str,
    path: str,
    records: Sequence[Any],
    commit_sha: str,
    stats: FileIngestStats,
    *,
    snapshot: bool = False,
) -> None:
    """Key-diff the caller-guard records `path` should hold against its live rows: an
    unchanged record is kept, one whose guards or sites changed is re-emitted under its
    key, a new caller is inserted, one the file no longer holds is tombstoned. Of each
    record it reads `from_symbol_id`, `path`, `guards`, `guard_kinds`, `sites`,
    `site_callees` and `site_guards`.

    `snapshot`: see the note on snapshot mode above. A live row is then re-emitted also
    when only its commit differs."""
    existing = await repo.live_call_guards_for_path(org, ns, path)

    def gkey(r: dict[str, Any]) -> tuple[str, str]:
        return (str(r["from_symbol_id"]), str(r["path"]))

    def content(r: dict[str, Any]) -> tuple[Any, ...]:
        return (
            [str(x) for x in r.get("guards") or []],
            [str(x) for x in r.get("guard_kinds") or []],
            [int(x) for x in r.get("sites") or []],
            [int(x) for x in r.get("site_callees") or []],
            [[int(i) for i in x] for x in r.get("site_guards") or []],
        )

    existing_keys = {gkey(r): r for r in existing}
    new_keys: set[tuple[str, str]] = set()
    rows: list[dict[str, Any]] = []
    for g in records:
        key = (g.from_symbol_id, g.path)
        new_keys.add(key)
        fields = {
            "guards": list(g.guards),
            "guard_kinds": list(g.guard_kinds),
            "sites": list(g.sites),
            "site_callees": list(g.site_callees),
            "site_guards": [list(x) for x in g.site_guards],
        }
        live = existing_keys.get(key)
        commit = _commit(g, commit_sha, snapshot)
        if live is not None:
            if content(live) == content(fields) and not (snapshot and _at_other_commit(live, g)):
                continue
            rows.append(
                CodeRepo.moved_of("code_caller_guards", live, indexed_commit=commit, **fields)
            )
            continue
        rows.append(
            build_row(
                "code_caller_guards",
                org=org,
                namespace=ns,
                from_symbol_id=g.from_symbol_id,
                path=g.path,
                indexed_commit=commit,
                **fields,
            )
        )
    tombstones = [
        CodeRepo.tombstone_of("code_caller_guards", row)
        for key, row in existing_keys.items()
        if key not in new_keys
    ]
    stats.guards_new = len(rows)
    stats.guards_tombstoned = len(tombstones)
    await repo.insert_rows("code_caller_guards", rows + tombstones)
