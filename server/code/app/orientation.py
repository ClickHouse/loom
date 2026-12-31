"""Read a bounded repository tour at the map's indexed head."""

from __future__ import annotations

import asyncio
from itertools import zip_longest

from server.code.app.index import gitrepo
from server.code.app.index.mirrors import present_dir
from server.code.app.search.entries import declared_entries, repository_name
from server.code.domain import orientation as tour
from server.code.domain import package_tour as package
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.index.repos import repo_for_namespace
from server.code.store.index import CodeRepo
from server.observability import degradations
from server.settings import settings


def _parser_rows(rows: list[tour.Row]) -> list[tour.Row]:
    """The compiler indexes a branch tip independently of the parser's published head."""
    return [row for row in rows if row["tier"] == "treesitter"]


async def _roots(repo: CodeRepo, org: str, ns: str, declared: tuple[str, ...]) -> list[str]:
    files, _ = await repo.list_files(org, ns, glob_re=tour.ENTRY_FILES, limit=60)
    readers = []
    if not declared and len(files) > 3:
        readers = await repo.edges_for_symbols(
            org,
            ns,
            [file_symbol_id(f["path"]) for f in files],
            direction="callers",
            edge_kinds=["includes"],
            per_match=40,
            limit=2400,
            min_confidence=1.0,
        )
    return tour.roots(declared, files, _parser_rows(readers), repository=repository_name(org, ns))


async def _walk(
    repo: CodeRepo, org: str, ns: str, entries: list[str]
) -> tuple[list[str], list[tour.Row]]:
    paths = entries.copy()
    imports: list[tour.Row] = []
    frontier = entries
    for width in (16, 14, 10):
        rows = await repo.edges_for_symbols(
            org,
            ns,
            [file_symbol_id(p) for p in frontier],
            direction="callees",
            edge_kinds=["includes"],
            per_match=80,
            limit=500,
            min_confidence=0.8,
        )
        rows = _parser_rows(rows)
        imports.extend(rows)
        wanted = [r["to_qualified_name"] for r in rows if tour.source(r["to_qualified_name"])]
        files = await repo.file_rows_for_paths(org, ns, wanted)
        frontier = tour.neighbors(rows, set(paths), files, limit=width)
        if not frontier:
            break
        paths.extend(frontier)
    return paths, imports


async def _test_imports(repo: CodeRepo, org: str, ns: str, paths: list[str]) -> list[tour.Row]:
    tests = await repo.edges_for_symbols(
        org,
        ns,
        [file_symbol_id(p) for p in paths],
        direction="callers",
        edge_kinds=["includes"],
        tests_only=True,
        per_match=100,
        limit=1500,
        min_confidence=1.0,
    )
    tests = _parser_rows(tests)
    candidates_by_path = list(dict.fromkeys(r["path"] for r in tests))
    present: set[str] = set()
    for offset in range(0, len(candidates_by_path), 500):
        present.update(
            await repo.live_paths_present(org, ns, candidates_by_path[offset : offset + 500])
        )
    return [r for r in tests if r["path"] in present]


async def _examples(
    repo: CodeRepo, org: str, ns: str, paths: list[str], outlines: dict[str, list[tour.Row]]
) -> list[tour.Row]:
    tests = await _test_imports(repo, org, ns, paths)
    candidates, _ = await repo.list_files(org, ns, glob_re=tour.TEST_FILES, limit=1000)
    return tour.examples(tests, candidates, paths, outlines)


async def _source(repo: CodeRepo, org: str, ns: str, model: str, paths: list[str]) -> tour.Excerpts:
    """Use indexed blob ids, including declarations that have no retained body."""
    result: tour.Excerpts = {}
    directory = await present_dir(repo_for_namespace(org, ns))
    if directory:
        files = await repo.file_rows_for_paths(org, ns, paths)
        # A short go.mod can have an indexed blob without a retained chunk.
        ids = {
            p: row["blob_sha"]
            for p in paths
            if (row := files.get(p))
            and not row["index_error"]
            and (row["chunk_count"] or (p.rpartition("/")[2] == "go.mod" and row.get("blob_sha")))
        }
        try:
            blobs = await gitrepo.read_blobs(
                directory,
                list(ids.values()),
                max_bytes_each=min(settings.code_ingest_max_file_bytes or 512000, 512000),
                max_total=2_000_000,
            )
        except gitrepo.GitError as exc:
            degradations.partial("git_mirror", "source_unread", exc)
        else:
            for path, oid in ids.items():
                if (data := blobs.get(oid)) is None:
                    continue
                try:
                    result[path] = dict(enumerate(data.decode("utf-8").split("\n"), 1))
                except UnicodeDecodeError:
                    continue
    needed = [p for p in paths if p not in result]
    if needed:
        chunks = await repo.chunks_for_paths(org, ns, model, needed, source_only=True, per_path=32)
        result.update(tour.source_lines(chunks))
    return result


async def _call_sites(
    repo: CodeRepo, org: str, ns: str, targets: dict[str, tour.Row]
) -> list[tour.Row]:
    """Follow one more layer beyond the import walk within a shared edge budget."""
    sites: list[tour.Row] = []
    frontier = list(targets)
    for _ in range(2):
        if not frontier or len(sites) >= 2048:
            break
        batch = await repo.edges_for_symbols(
            org,
            ns,
            frontier,
            direction="callees",
            edge_kinds=["calls"],
            min_confidence=0.8,
            own_first=True,
            per_match=16,
            limit=2048 - len(sites),
        )
        batch = _parser_rows(batch)
        sites.extend(batch)
        missing = list(
            dict.fromkeys(s["to_symbol_id"] for s in batch if s["to_symbol_id"] not in targets)
        )[:500]
        if not missing:
            break
        spans = await repo.symbol_spans_by_ids(org, ns, missing, source_only=True)
        targets.update((s["symbol_id"], s) for s in spans if tour.source(s["path"]))
        # Span reads are unordered. Keep the edge ranking for the next read.
        frontier = [
            sid
            for sid in missing
            if sid in targets and targets[sid]["end_line"] > targets[sid]["start_line"]
        ]
    return sites


async def _publishing(repo: CodeRepo, org: str, ns: str) -> bool:
    from server.code.app.index.bootstrap import CURSOR_KEY
    from server.code.app.index.pass_stream import SLICE_KEY
    from server.code.app.stable_head import indexed_state

    state = await indexed_state(repo, org, ns)
    # A first backfill writes files before it saves its first cursor.
    head = (state.get("git_head") or {}).get("value")
    if not head or (state.get(CURSOR_KEY) or {}).get("value"):
        return True
    marker = str((state.get(SLICE_KEY) or {}).get("value") or "")
    base, dots, _ = marker.partition("..")
    return bool(dots) and base == head


async def reading_list(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    token_budget: int,
    *,
    ranked: list[str] | None = None,
) -> list[str]:
    # The head check around the map catches completed advances. A paused
    # writer can expose some new files while the head still names the base.
    if not await _publishing(repo, org, ns):
        if ranked is None:
            lines = await _read_tour(repo, org, ns, model, token_budget)
        else:
            lines = await _ranked_example(repo, org, ns, model, ranked, token_budget)
        if not await _publishing(repo, org, ns):
            return lines
    degradations.partial("code_index", "tour_index_updating")
    return []


async def _ranked_example(
    repo: CodeRepo, org: str, ns: str, model: str, entries: list[str], token_budget: int
) -> list[str]:
    """Use a direct test link without walking the whole package graph."""
    if entries and package.production(entries[0]):
        return await _package_tour(repo, org, ns, model, token_budget, entries)
    links = await _test_imports(repo, org, ns, entries)
    tests = tour.examples(links, [], entries, {})
    if not tests:
        return []
    first = tests[0]
    paths = [first["to_qualified_name"], first["path"]]
    return tour.entry_example(first, await _source(repo, org, ns, model, paths))


async def _read_tour(repo: CodeRepo, org: str, ns: str, model: str, token_budget: int) -> list[str]:
    declared = tuple(await declared_entries(repo, org, ns, model))
    entries = await _roots(repo, org, ns, declared)
    if not entries:
        return await _package_tour(repo, org, ns, model, token_budget, None)
    paths, imports = await _walk(repo, org, ns, entries)
    outlines, _ = await repo.outline_rows_for_paths(
        org,
        ns,
        paths,
        kinds=("function", "class", "method"),
        max_rows=2500,
    )
    outlines = {path: _parser_rows(rows) for path, rows in outlines.items()}
    tests = await _examples(repo, org, ns, paths, outlines)
    excerpts = await _source(repo, org, ns, model, paths + [t["path"] for t in tests[:6]])
    usage = tour.test_calls(tests, excerpts)
    ids = [
        s["symbol_id"]
        for path in paths
        for s in outlines.get(path, [])
        if s["end_line"] > s["start_line"]
    ]
    counts = await repo.caller_counts(org, ns, {sid: sid for sid in ids[:800]})
    symbols = tour.definitions(outlines, paths, counts, usage)
    targets = {s["symbol_id"]: s for s in symbols}
    sites = await _call_sites(repo, org, ns, targets)
    return tour.render(
        entries,
        declared,
        paths,
        imports,
        symbols,
        sites,
        targets,
        tests,
        excerpts,
        usage,
        token_budget=token_budget,
    )


async def _python_entries(
    repo: CodeRepo, org: str, ns: str, model: str, ranked: list[str] | None
) -> list[tour.Row]:
    if ranked is None:
        files, _ = await repo.list_files(org, ns, glob_re=r"\.py$", limit=400)
        paths = [
            r["path"] for r in files if r["path"].endswith(".py") and package.production(r["path"])
        ]
        paths.sort(
            key=lambda p: (
                not p.endswith(("__main__.py", "/__init__.py", "/cli.py")),
                p.count("/"),
                p,
            )
        )
        paths = paths[:48]
    else:
        present = await repo.live_paths_present(org, ns, ranked)
        paths = [path for path in ranked if path in present]
        if not paths:
            return []
    manifests, _ = await repo.list_files(org, ns, glob_re=package.PYTHON_FILES, limit=12)
    names = [r["path"] for r in manifests]
    scripts: dict[str, dict[str, str]] = {}
    if names:
        sources = await _source(repo, org, ns, model, names)
        commands = await asyncio.to_thread(
            package.python_scripts, package.manifest_texts(names, sources)
        )
        if commands:
            probes = list(dict.fromkeys(p for command in commands for p in command.paths))[:500]
            live = await repo.live_paths_present(org, ns, probes)
            scripts = package.resolved_scripts(commands, live)
            if ranked is None:
                paths = list(dict.fromkeys([*scripts, *paths]))[:64]
    if not paths:
        return []
    outlines, _ = await repo.outline_rows_for_paths(
        org, ns, paths, kinds=("function", "method"), max_rows=2500
    )
    return package.entry_symbols(paths, outlines, scripts)


async def _go_entries(
    repo: CodeRepo, org: str, ns: str, model: str, ranked: list[str] | None
) -> list[tour.Row]:
    names = await repo.live_paths_named(org, ns, "go.mod", limit=12)
    if not names:
        return []
    sources = await _source(repo, org, ns, model, names)
    manifests = package.manifest_texts(names, sources)
    if ranked is None:
        files, total = await repo.list_files(org, ns, glob_re=r"\.go$", limit=400)
        paths = [r["path"] for r in files]
        if total > len(files) and (roots := package.go_roots_pattern(manifests)):
            # Generated and test files can fill the global page before the first module.
            local, _ = await repo.list_files(org, ns, glob_re=roots, limit=100)
            mains = await repo.live_paths_named(org, ns, "main.go", limit=48)
            paths = list(dict.fromkeys([*mains, *(r["path"] for r in local), *paths]))
    else:
        live = await repo.live_paths_present(org, ns, ranked)
        paths = [p for p in ranked if p in live]
    paths = package.go_paths(manifests, paths)
    if not paths:
        return []
    outlines, _ = await repo.outline_rows_for_paths(
        org, ns, paths, kinds=("function", "method"), max_rows=2500
    )
    return package.entry_symbols(paths, outlines, {})


async def _package_routes(
    repo: CodeRepo, org: str, ns: str, entries: list[tour.Row]
) -> list[package.Route]:
    ids = list(dict.fromkeys(r["symbol_id"] for r in entries))
    if not ids:
        return []
    sites = _parser_rows(
        await repo.edges_for_symbols(
            org,
            ns,
            ids,
            direction="callees",
            edge_kinds=["calls"],
            min_confidence=0.9,
            per_match=12,
            limit=1200,
        )
    )
    if not sites:
        return []
    targets = list(dict.fromkeys(r["to_symbol_id"] for r in sites))[:500]
    # A call can resolve to a variable with a callable type. Its declaration
    # does not locate the function that runs.
    rows = await repo.symbols_by_ids(org, ns, targets, collapse=False)
    spans = package.unique_spans(_parser_rows(rows))
    ends = list(dict.fromkeys(ids + list(spans)))[:500]
    uses = _parser_rows(
        await repo.edges_for_symbols(
            org,
            ns,
            ends,
            direction="callers",
            edge_kinds=["calls"],
            tests_only=True,
            min_confidence=0.9,
            per_match=8,
            limit=1000,
        )
    )
    if not uses:
        return []
    callers = list(dict.fromkeys(r["from_symbol_id"] for r in uses))[:500]
    rows = await repo.symbols_by_ids(org, ns, callers, collapse=False)
    tests = package.unique_spans(_parser_rows(rows))
    return package.routes(entries, sites, spans, uses, tests)


async def _package_tour(
    repo: CodeRepo, org: str, ns: str, model: str, token_budget: int, ranked: list[str] | None
) -> list[str]:
    groups = []
    for suffix, read in ((".py", _python_entries), (".go", _go_entries)):
        paths = None if ranked is None else [p for p in ranked if p.endswith(suffix)]
        if paths == []:
            continue
        groups.append(await read(repo, org, ns, model, paths))
    # Share one graph budget across the languages in a mixed repository.
    entries = [entry for pair in zip_longest(*groups) for entry in pair if entry is not None]
    routes = await _package_routes(repo, org, ns, entries[:300])
    selected: dict[str, package.Route] = {}
    for route in routes:
        selected.setdefault(route.entry["symbol_id"], route)
        if len(selected) == (4 if ranked else 10):
            break
    if not selected:
        return []
    paths = list(
        dict.fromkeys(
            r["path"]
            for route in selected.values()
            for r in (route.entry, route.target, route.test)
        )
    )
    live = await repo.live_paths_present(org, ns, paths)
    source = await _source(repo, org, ns, model, [p for p in paths if p in live])
    # Go verifies the selected spans with the bounded parser.
    candidates = list(selected.values())
    if any(route.entry["path"].endswith(".go") for route in candidates):
        return await asyncio.to_thread(
            package.render,
            candidates,
            source,
            compact=ranked is not None,
            token_budget=token_budget,
        )
    return package.render(candidates, source, compact=ranked is not None, token_budget=token_budget)
