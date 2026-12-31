"""A round's per-file resolution reads, served from round-wide statements.

`ingest_file` reads, per file, the path's live edges (`live_edges_for_path`) and the
name table its call sites resolve against (`name_candidates`). Those two dominate an
ingest pass's reads — one statement per file each, over a walk that already moves in
batches of 25 to 200 files.

`RoundReads` wraps the repository for one round of files: `prefetch` parses the round's
sources (the parse `ingest_file` would do; it is handed over so no file is parsed
twice), reads the live rows each path's key-diffs compare with (edges, symbols, declined
sites, caller guards, facets, and the contract and registration facts of the paths that
can state one, none in an edges-only round) in batches of 100 paths a statement (two for
the symbols), then the candidates of every call name in the round in one more, and answers
the per-file reads from memory. The declined-site table leads with `callee_name`, so a
per-path read scans the namespace's slice per file; the round pays that once. Anything
not prefetched delegates to the repository: a name the round did not collect (one a
header supplied) is read on the miss, a path outside the round is read per file, and
every other attribute is the repository's own. A `code_symbols` insert drops the names
it carries from the cache, so a later file in the round re-reads a name this round
redefined (headers before sources); a `code_edges` insert drops its paths and the classes
its `inherits` rows are from. Prefetch failures fail open to the per-file reads.

A file's SQL lane (`ingest_edges.sql_lane`: a SQL file's statements, or the SQL a Python,
Go, Java or Ruby file runs) asks the name table for the tables, views, functions and columns
it references. The prefetch builds each lane and reads its names with the call names, and
the edge stage takes the lane as the prefetch built it (`sql_lanes`), so it does not build
it again. The store sends a name read in parts that each fit one HTTP form field, so the
lanes' names never make the round's read too long for the server. Where a file's symbol rows
are written before its edges (a first index, or a commit that rewrites the row defining a
name), a name the file both defines and uses is read again, as a call name is.

A Python file's class hierarchy (`ingest_edges._py_class_bases`) climbs `inherits` rows a
level at a time; the prefetch reads each level for every file of the round at once
(`_prefetch_class_bases`), each class once.

The prefetch also reads the contract facts, registration facts and file rows that
`tombstone_file` reads, for the paths the round's parse left out (`parse_for_round` gives
none for a file the ingest refuses, or keeps for its declarations, before parsing) and,
outside an edges-only round, those no parser reads (`parse_for_ingest` gives no parse). A
refused path or one no parser reads that holds none of those rows sends no statement of its
own but its chunk read, which the round answers only with `embedding_model`.

With `embedding_model` the prefetch also reads the round's chunk index (an edges-only
round's only for the paths its parse left out), and with `reuse_from` the vectors that
namespace holds for the round's paths with no live chunk yet, up to
`code_ingest_round_write_rows` of them; a larger round reads them per file.

A round of paths whose rows arrive ready-made, an index another Loom instance ships,
opens with `prefetch_live` instead: the same reads of the live rows, every path's file
row and chunk index, the registration rows of the paths it retires, and nothing parsed.

The round's writes are buffered, and a read of this namespace writes the buffer first
when it could see a buffered row. `declared_types_for_symbols` and a callee read of
`edges_for_symbols` do only when an unwritten row carries one of their keys
(`_BufferedKeys`). `name_candidate_views` (and `name_candidates`, which goes through it)
and `return_types_for_qualified` wait only for a key whose write has started, and fold
a key that is still only buffered into that read, so a file that defines a name does
not write the round before the next file resolves it. A read called with a non-empty
`path` or a
`paths` argument writes only when it names a buffered path; any other read, such as
`symbols_by_name` without `path` or with an empty one, does whenever the round holds
an unwritten row.

Rows are the same either way: the round-wide edge read groups by the same full key with
`path` in it, and the name read groups per key with no LIMIT, so a name's candidates
restricted from the union equal its own read. A hierarchy read keeps every row of its
classes, which `ordered_edges` orders and cuts as a file's own statement does.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from server.code.domain.contracts import is_contract_path
from server.code.domain.extract.registrations import FACT_LANGS
from server.code.store.index.edges import EDGE_READ_IDS_MAX, ordered_edges
from server.code.store.index.symbol_rank import return_type_from_signature
from server.code.store.index.symbols import NameCandidates, NameGroup, views_from_name_groups

if TYPE_CHECKING:
    from server.code.app.index.ingest_edges import SqlLane

logger = logging.getLogger("loom.code_index.round_reads")

# The order the caller hands `ingest_file` (headers first) is kept; the round is a
# contiguous slice of it.
TIER = "treesitter"

# not a setting: the `inherits` rows a round's hierarchy read allows per class it binds; a
# read that returns as many may be cut, so its classes are read per file instead
BASE_ROWS_PER_CLASS = 20


def round_size() -> int:
    """`code_ingest_round_files`, 0 when the batched reads are off."""
    from server.settings import settings

    return max(0, int(settings.code_ingest_round_files))


def buffer_row_cap() -> int:
    """`code_ingest_round_write_rows`: a buffer this large is written early,
    so a round of large files never holds all its vectors at once, and a round
    reads no more reusable vectors than this in one statement."""
    from server.settings import settings

    return max(1, int(settings.code_ingest_round_write_rows))


def rounds(items: list[Any], size: int) -> list[list[Any]]:
    """Contiguous slices of `size` (the whole list as one round when size is
    0), so a cursor that advances by completed rounds stays exact."""
    if size <= 0 or not items:
        return [list(items)] if items else []
    return [items[i : i + size] for i in range(0, len(items), size)]


@dataclass
class _BufferedKeys:
    """What a set of unwritten rows is keyed by, for the reads that match on those
    keys: a read none of whose keys is here returns the same rows before the write."""

    names: set[str] = field(default_factory=set)
    qualified: set[str] = field(default_factory=set)
    symbols: set[tuple[str, str]] = field(default_factory=set)  # (qualified name, id)
    callees: set[tuple[str, str]] = field(default_factory=set)  # (edge kind, caller id)

    def add(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_symbols":
            for r in rows:
                qualified = str(r.get("qualified_name") or "")
                self.names.add(str(r.get("name") or ""))
                self.qualified.add(qualified)
                self.symbols.add((qualified, str(r.get("symbol_id") or "")))
        elif table == "code_edges":
            for r in rows:
                self.callees.add(
                    (str(r.get("edge_kind") or ""), str(r.get("from_symbol_id") or ""))
                )


class RoundReads:
    """The repository, with one round's per-file reads answered from memory. A round
    opens it with `async with`, which writes the buffered rows when the round ends."""

    def __init__(self, repo: Any, org: str, ns: str, *, tier: str = TIER) -> None:
        self._repo = repo
        self._org, self._ns, self._tier = org, ns, tier
        self.parsed: dict[str, Any] = {}
        # path -> the SQL lane the prefetch built from the round's parse of it
        self.sql_lanes: dict[str, SqlLane] = {}
        self._edges: dict[str, list[dict[str, Any]]] = {}
        self._symbols: dict[str, list[dict[str, Any]]] = {}
        self._misses: dict[str, list[dict[str, Any]]] = {}
        self._guards: dict[str, list[dict[str, Any]]] = {}
        self._facets: dict[str, list[dict[str, Any]]] = {}
        self._contracts: dict[str, list[dict[str, Any]]] = {}
        self._registrations: dict[str, list[dict[str, Any]]] = {}
        self._files: dict[str, list[dict[str, Any]]] = {}
        # The reuse namespace's vectors per path, and the (namespace, model) they are of.
        self._reuse: dict[str, list[dict[str, Any]]] = {}
        self._reuse_for: tuple[str, str] | None = None
        self._names: NameCandidates = {}
        self._read_names: NameCandidates = {}
        self._known: set[str] = set()
        # class id -> every live `inherits` row from it, for the round's hierarchy reads; a
        # `code_edges` insert drops the classes its `inherits` rows are from
        self._bases: dict[str, list[dict[str, Any]]] = {}
        # For the record and the tests: per-file reads answered here / sent on.
        self.hits = 0
        self.misses = 0
        self.statements = 0
        # The round's model answers, keyed by the exact call (round_models), and the
        # per-path reads the prefetch already made.
        self.describe_hints: dict[str, str] = {}
        self.embed_hints: dict[str, list[float]] = {}
        self._chunk_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._cards: dict[str, str] = {}
        self._cards_for: tuple[str, frozenset[str]] | None = None
        # The round's writes, one INSERT per table when a read could see them or the
        # round ends (`flush`) — not one per file.
        self._pending: dict[str, list[dict[str, Any]]] = {}
        # The buffered symbol rows by the keys the name and return-type reads fold on,
        # so those reads do not scan the whole buffer.
        self._by_name: dict[str, list[dict[str, Any]]] = {}
        self._by_qualified: dict[str, list[dict[str, Any]]] = {}
        self._pending_paths: set[str] = set()
        self._pending_rows = 0
        self.flushes = 0
        # table -> rows a failed flush did not write: the INSERT that raised and every
        # table queued behind it. The flush raises in whichever file's read or write
        # started it, so only this count says how much the round lost.
        self.unwritten: dict[str, int] = {}
        # The error of the first flush that dropped rows, which `check_landed` raises again:
        # the step that started the flush may have swallowed it.
        self._dropped: Exception | None = None
        # A flush in progress still counts as buffered: its paths are not yet
        # durable, so a concurrent reader (the dependents' tasks) waits on the
        # lock rather than read around it.
        self._flush_lock = asyncio.Lock()
        self._inflight_paths: set[str] = set()
        self._pending_keys = _BufferedKeys()
        self._inflight_keys = _BufferedKeys()
        # Return types by qualified name, for the round; a `code_symbols` insert drops
        # the names it carries (None = no type).
        self._return_types: dict[str, str | None] = {}
        # A header's chunks and a path's liveness, per round — otherwise every dependent
        # that includes one header reads it again. A code_chunks / code_files insert for
        # the path drops it.
        self._chunks_of: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._present: dict[str, bool] = {}

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._repo, name)
        if not self._unsettled() or not inspect.iscoroutinefunction(attr):
            return attr

        async def _read_after_flush(*args: Any, **kwargs: Any) -> Any:
            if self._may_see_pending(attr, args, kwargs):
                await self.flush()
            return await attr(*args, **kwargs)

        return _read_after_flush

    # -- the round's buffered writes ---------------------------------------------------

    def _may_see_pending(self, fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
        """Whether a repository read could return a row this round buffered.
        Only a read of THIS namespace scoped to paths none of which the buffer
        holds is known not to; anything else (a name lookup, a namespace-wide
        read, an unknown shape) flushes first, so it sees what it saw before.
        An empty `path` scopes nothing: a read whose path is optional
        (`symbols_by_name`, `symbols_fuzzy`) drops its path filter for it. An
        empty `paths` reads no file."""
        try:
            bound = inspect.signature(fn).bind(*args, **kwargs).arguments
        except (TypeError, ValueError):
            return True
        ns = bound.get("ns", bound.get("namespace"))
        if ns is not None and ns != self._ns:
            return False
        if "path" in bound:
            return not bound["path"] or self._holds(str(bound["path"]))
        if "paths" in bound and isinstance(bound["paths"], (list, tuple, set, frozenset)):
            return any(self._holds(str(p)) for p in bound["paths"])
        return True

    def _holds(self, path: str) -> bool:
        """Whether a row of `path` is buffered or being written."""
        return path in self._pending_paths or path in self._inflight_paths

    def _unsettled(self) -> bool:
        return bool(self._pending or self._inflight_paths)

    def _buffers(
        self, keyed_by: Literal["names", "qualified", "symbols", "callees"], keys: Iterable[Any]
    ) -> bool:
        """Whether a row buffered or being written carries one of `keys`."""
        wanted = keys if isinstance(keys, set) else set(keys)
        return not (
            wanted.isdisjoint(getattr(self._pending_keys, keyed_by))
            and wanted.isdisjoint(getattr(self._inflight_keys, keyed_by))
        )

    async def __aenter__(self) -> RoundReads:
        return self

    async def __aexit__(self, *exc: object) -> None:
        """A round's owner writes what the round buffered, whether it finished or raised."""
        await self.flush()

    async def flush(self) -> None:
        """Write the buffered rows, one INSERT per table in first-write order; returns once
        every earlier flush is durable too. An INSERT that raises ends the flush: its rows
        and the tables behind it are dropped and counted in `unwritten`, and the error is
        kept for `check_landed`."""
        async with self._flush_lock:
            pending, self._pending = self._pending, {}
            self._by_name.clear()
            self._by_qualified.clear()
            self._inflight_paths, self._pending_paths = self._pending_paths, set()
            self._inflight_keys, self._pending_keys = self._pending_keys, _BufferedKeys()
            self._pending_rows = 0
            written = 0
            try:
                for table, rows in pending.items():
                    await self._repo.insert_rows(table, rows)
                    written += 1
            except Exception as e:
                self._dropped = self._dropped or e
                raise
            finally:
                self._inflight_paths = set()
                self._inflight_keys = _BufferedKeys()
                for table, rows in list(pending.items())[written:]:
                    self.unwritten[table] = self.unwritten.get(table, 0) + len(rows)
            if pending:
                self.flushes += 1

    def check_landed(self) -> None:
        """Raise the error of a flush that dropped rows of the round. An owner calls it once
        the round's last flush is done: a step that swallows its own failures also swallows
        a flush it started, which can hold rows of any file of the round."""
        if self._dropped is not None:
            raise self._dropped

    # -- what the round's model prefetch read ------------------------------------------

    async def repo_read(self, method: str, *args: Any) -> Any:
        return await getattr(self._repo, method)(*args)

    def cache_chunk_index(self, path: str, model: str, rows: list[dict[str, Any]]) -> None:
        self._chunk_index[(path, model)] = list(rows)

    async def live_chunk_index_for_path(
        self, org: str, ns: str, path: str, embedding_model: str
    ) -> list[dict[str, Any]]:
        key = (path, embedding_model)
        if (org, ns) == (self._org, self._ns) and key in self._chunk_index:
            self.hits += 1
            return self._chunk_index.pop(key)
        if self._holds(path):
            await self.flush()
        rows: list[dict[str, Any]] = await self._repo.live_chunk_index_for_path(
            org, ns, path, embedding_model
        )
        return rows

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, embedding_model: str, *, with_embedding: bool = False
    ) -> list[dict[str, Any]]:
        """No statement for a path the round's chunk index shows without a live chunk:
        the tombstone read of a refused path that was never indexed."""
        if (org, ns) == (self._org, self._ns) and self._chunk_index.get(
            (path, embedding_model), None
        ) == []:
            self.hits += 1
            return []
        if self._holds(path):
            await self.flush()
        rows: list[dict[str, Any]] = await self._repo.live_chunks_for_path(
            org, ns, path, embedding_model, with_embedding=with_embedding
        )
        return rows

    async def embeddings_for_texts(
        self, org: str, ns: str, *, embedding_model: str, path: str, content_hashes: list[str]
    ) -> list[dict[str, Any]]:
        """A file's reusable vectors from the round's read of the reuse namespace, cut
        to `content_hashes` as the file's own statement cuts them; a path the round did
        not read is read per file."""
        if org == self._org and (ns, embedding_model) == self._reuse_for and path in self._reuse:
            self.hits += 1
            wanted = set(content_hashes)
            return [r for r in self._reuse.pop(path) if r["content_hash"] in wanted]
        rows: list[dict[str, Any]] = await self.__getattr__("embeddings_for_texts")(
            org, ns, embedding_model=embedding_model, path=path, content_hashes=content_hashes
        )
        return rows

    async def prefetch_cards(self, org: str, ns: str, model: str, paths: list[str]) -> None:
        """The round's file cards in one statement (only the `questions`
        prompt reads them); a failure leaves the per-file read."""
        from server.code.app.index.describe import describe_uses_cards

        if not paths or (org, ns) != (self._org, self._ns) or not describe_uses_cards():
            return
        try:
            self._cards = dict(await self._repo.cards_for_paths(org, ns, model, paths))
            self._cards_for = (model, frozenset(paths))
            self.statements += 1
        except Exception as exc:  # noqa: BLE001 — a missed prefetch: each file reads its own card
            logger.debug("round reads: card prefetch skipped (%s)", exc)

    async def cards_for_paths(
        self, org: str, ns: str, model: str, paths: list[str]
    ) -> dict[str, str]:
        covered = self._cards_for
        if (
            covered is not None
            and (org, ns) == (self._org, self._ns)
            and covered[0] == model
            and set(paths) <= covered[1]
        ):
            self.hits += 1
            return {p: self._cards[p] for p in paths if p in self._cards}
        out: dict[str, str] = await self.__getattr__("cards_for_paths")(org, ns, model, paths)
        return out

    # -- the round-wide reads --------------------------------------------------

    async def prefetch(
        self,
        sources: dict[str, bytes],
        denylist: Any = None,
        *,
        embedding_model: str = "",
        edges_only: bool = False,
        reuse_from: str = "",
        edge_stage: bool = True,
    ) -> None:
        """Parse the round's files (skipping what `ingest_file` would refuse before parsing)
        and run the round-wide reads: the live rows (`_read_live_rows`), with
        `embedding_model` the chunk rows (`_prefetch_chunk_rows`), and with `edge_stage` the
        class hierarchies (`_prefetch_class_bases`) and the names of the files' SQL lanes
        (`sql_lanes`). A round whose unchanged files run no edge stage (a heal scoped
        without it) passes `edge_stage=False`. Never raises."""
        from server.code.app.index.cpu_gate import off_loop
        from server.code.app.index.ingest_edges import has_sql_lane, sql_lane
        from server.code.app.index.ingest_parse import parse_for_round
        from server.code.domain.extract.edges_treesitter import collect_call_names

        if not sources:
            return
        names: set[str] = set()
        file_names: dict[str, set[str]] = {}
        for path, source in sources.items():
            parsed = await asyncio.to_thread(parse_for_round, path, source, denylist)
            if parsed is None:
                continue
            self.parsed[path] = parsed
            pf = parsed[0]
            if pf is None:
                continue
            try:
                file_names[path] = await off_loop(collect_call_names, pf, None)
            except Exception:  # noqa: BLE001 — the file's own ingest reports it
                continue
            names |= file_names[path]
            if not edge_stage or not has_sql_lane(pf):
                continue
            try:
                lane = await off_loop(sql_lane, pf)
            except Exception:  # noqa: BLE001 — the edge stage builds it and reports it
                continue
            self.sql_lanes[path] = lane
            names |= lane.names
        paths = list(sources)
        # the paths whose rows `tombstone_file` may read
        retired = [p for p in paths if p not in self.parsed]
        if not edges_only:
            retired += [p for p, (pf, _) in self.parsed.items() if pf is None]
        await self._read_live_rows(paths, edges_only=edges_only, retired=retired)
        if embedding_model:
            await self._prefetch_chunk_rows(
                paths, embedding_model, edges_only=edges_only, reuse_from=reuse_from
            )
        if not names:
            return
        try:
            self._names, self._read_names = await self._repo.name_candidate_views(
                self._org, self._ns, sorted(names)
            )
            self._known = set(names)
            self.statements += 1
        except Exception as exc:  # noqa: BLE001 — a missed prefetch: each file reads its own names
            logger.debug("round reads: name prefetch skipped (%s)", exc)
            self._names, self._read_names, self._known = {}, {}, set()
            return
        if edge_stage:
            await self._prefetch_class_bases(file_names)

    async def _prefetch_class_bases(self, file_names: dict[str, set[str]]) -> None:
        """The `inherits` rows the round's Python files' hierarchy reads ask for
        (`ingest_edges._py_class_bases`): each level's classes of every file in one read,
        each class read once. A file's classes come from the round's name table, kept to the
        names the file collected, as its own read takes them from its own table. A read
        whose classes are not all here when the file asks is sent per file."""
        from server.code.app.index.cpu_gate import off_loop
        from server.code.app.index.ingest_edges import (
            PY_BASES_DEPTH,
            PY_BASES_ROWS,
            py_base_ids,
            py_base_names,
            py_bases_level,
            py_bases_next,
        )
        from server.code.domain.extract.name_scope import gate_name_table

        level: dict[str, list[str]] = {}
        for path, (pf, _) in self.parsed.items():
            if pf is None or pf.lang != "python" or not pf.inherits:
                continue
            own = file_names.get(path, set()) & self._names.keys()
            table = {n: self._names[n] for n in py_base_names(pf) if n in own}
            level[path] = py_base_ids(pf, await off_loop(gate_name_table, table, pf.lang))
        seen: dict[str, set[str]] = {path: set() for path in level}
        for _ in range(PY_BASES_DEPTH):
            wanted = {p: w for p, ids in level.items() if (w := py_bases_level(ids, seen[p]))}
            if not wanted:
                return
            await self._read_bases([i for w in wanted.values() for i in w])
            level = {}
            for path, ids in wanted.items():
                seen[path].update(ids)
                if all(i in self._bases for i in ids):
                    rows = ordered_edges([r for i in ids for r in self._bases[i]], PY_BASES_ROWS)
                    level[path] = py_bases_next(rows)

    async def _read_bases(self, ids: list[str]) -> None:
        """Every live `inherits` row from the classes of `ids` not read yet, in reads of
        `PY_BASES_IDS` classes. A read that may have been cut at its limit leaves its
        classes to the per-file reads; a read that fails ends this level's reads, leaving
        every class not read yet to them."""
        from server.code.app.index.ingest_edges import PY_BASES_IDS

        todo = [i for i in dict.fromkeys(ids) if i not in self._bases]
        for start in range(0, len(todo), PY_BASES_IDS):
            chunk = todo[start : start + PY_BASES_IDS]
            limit = len(chunk) * BASE_ROWS_PER_CLASS
            try:
                rows = await self._repo.edges_for_symbols(
                    self._org,
                    self._ns,
                    chunk,
                    direction="callees",
                    edge_kinds=["inherits"],
                    limit=limit,
                )
            except Exception as exc:  # noqa: BLE001 — a missed prefetch: each file reads its own
                logger.debug("round reads: inherits prefetch skipped (%s)", exc)
                return
            self.statements += 1
            if len(rows) >= limit:
                continue
            got: dict[str, list[dict[str, Any]]] = {i: [] for i in chunk}
            for r in rows:
                got[str(r["from_symbol_id"])].append(r)
            self._bases.update(got)

    async def prefetch_live(
        self, paths: list[str], embedding_model: str, *, retired: list[str]
    ) -> None:
        """The round-wide reads for paths whose rows arrive ready-made: no parse and no
        name table; every path's contract facts, file row and chunk index besides
        `_read_live_rows`, and the registration facts of the `retired` ones, since no index
        ships any. Never raises: a read that fails leaves the per-file read."""
        if not paths:
            return
        # the contract and file reads below cover every path
        await self._read_live_rows(paths, edges_only=False, retired=[])
        self._contracts = await self._round_read("live_contracts_for_paths", paths)
        await self._prefetch_registrations(retired)
        self._files = await self._round_read("live_files_for_paths", paths)
        index = await self._round_read("live_chunk_index_for_paths", paths, embedding_model)
        for path, rows in index.items():
            self._chunk_index.setdefault((path, embedding_model), rows)

    async def _read_live_rows(
        self, paths: list[str], *, edges_only: bool, retired: list[str]
    ) -> None:
        """The round-wide reads of the live rows each path's key-diffs compare with: edges,
        symbols, declined sites, caller guards and facets, and outside an edges-only round
        the contract and registration facts of the parsed paths that can state one
        (`is_contract_path`, `FACT_LANGS`). The contract facts, registration facts and file
        rows of the `retired` paths, which `tombstone_file` reads, come with them."""
        self._edges = await self._round_read("live_edges_for_paths", paths, self._tier)
        self._symbols = await self._round_read("live_symbols_for_paths", paths, self._tier)
        self._misses = await self._round_read("live_call_misses_for_paths", paths)
        self._guards = await self._round_read("live_call_guards_for_paths", paths)
        self._facets = await self._round_read("live_facets_for_paths", paths)
        contract_paths, fact_paths = list(retired), list(retired)
        if not edges_only:
            parsed = [(p, pf) for p, (pf, _) in self.parsed.items() if pf is not None]
            contract_paths += [p for p, pf in parsed if is_contract_path(p, pf.lang)]
            fact_paths += [p for p, pf in parsed if pf.lang in FACT_LANGS]
        if contract_paths:
            self._contracts.update(
                await self._round_read("live_contracts_for_paths", contract_paths)
            )
        await self._prefetch_registrations(fact_paths)
        if retired:
            self._files.update(await self._round_read("live_files_for_paths", retired))

    async def _prefetch_registrations(self, paths: list[str]) -> None:
        from server.settings import settings

        if paths and settings.code_registration_facts:
            self._registrations.update(
                await self._round_read("live_registrations_for_paths", paths)
            )

    async def _prefetch_chunk_rows(
        self, paths: list[str], model: str, *, edges_only: bool, reuse_from: str
    ) -> None:
        """The chunk index each file's content-addressed reconcile compares on, and the
        vectors `reuse_from` holds for the paths with no live chunk yet (every chunk of
        those is new, so each would ask). An edges-only round reads no chunk index but that
        of a path the round did not parse (`parse_for_round` gave none), which `ingest_file`
        reads for one it tombstones."""
        refused = [p for p in paths if p not in self.parsed]
        indexed = refused if edges_only else paths
        if indexed:
            index = await self._round_read("live_chunk_index_for_paths", indexed, model)
            for path, rows in index.items():
                self._chunk_index.setdefault((path, model), rows)
        fresh = [p for p in self.parsed if self._chunk_index.get((p, model), None) == []]
        if edges_only or not fresh or not reuse_from or reuse_from == self._ns:
            return
        cap = buffer_row_cap()
        try:
            found = await self._repo.embeddings_for_paths(
                self._org, reuse_from, embedding_model=model, paths=fresh, limit=cap + 1
            )
        except Exception as exc:  # noqa: BLE001 — a missed prefetch: each file reads its own vectors
            logger.debug("round reads: reuse prefetch skipped (%s)", exc)
            return
        # as `_round_read` counts: one per 100 paths (a read cut at the cap sent fewer)
        self.statements += max(1, (len(fresh) + 99) // 100)
        if len(found) > cap:
            return  # more vectors than a round holds at once: each file reads its own
        self._reuse_for = (reuse_from, model)
        self._reuse = {p: [] for p in fresh}
        for r in found:
            self._reuse.setdefault(str(r["path"]), []).append(r)

    async def _round_read(self, method: str, paths: list[str], *args: Any) -> dict[str, Any]:
        """One round-wide read by name; a repository without it, or a failing
        statement, fails open to the per-file reads (an empty cache)."""
        try:
            out: dict[str, Any] = await getattr(self._repo, method)(
                self._org, self._ns, paths, *args
            )
            self.statements += max(1, (len(paths) + 99) // 100)
            return out
        except Exception as exc:  # noqa: BLE001 — fail open to the per-file read
            logger.debug("round reads: %s skipped (%s)", method, exc)
            return {}

    # -- the per-file reads `ingest_file` makes ----------------------------------

    async def _per_path(
        self,
        cache: dict[str, list[dict[str, Any]]],
        method: str,
        org: str,
        ns: str,
        path: str,
        *args: Any,
    ) -> list[dict[str, Any]]:
        if (org, ns) == (self._org, self._ns) and path in cache:
            self.hits += 1
            return cache.pop(path)
        self.misses += 1
        if (org, ns) == (self._org, self._ns) and self._holds(path):
            await self.flush()
        rows: list[dict[str, Any]] = await getattr(self._repo, method)(org, ns, path, *args)
        return rows

    async def live_edges_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        cache = self._edges if tier == self._tier else {}
        return await self._per_path(cache, "live_edges_for_path", org, ns, path, tier)

    async def live_symbols_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        cache = self._symbols if tier == self._tier else {}
        return await self._per_path(cache, "live_symbols_for_path", org, ns, path, tier)

    async def live_call_misses_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return await self._per_path(self._misses, "live_call_misses_for_path", org, ns, path)

    async def live_facets_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return await self._per_path(self._facets, "live_facets_for_path", org, ns, path)

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return await self._per_path(self._contracts, "live_contracts_for_path", org, ns, path)

    async def live_registrations_for_path(
        self, org: str, ns: str, path: str
    ) -> list[dict[str, Any]]:
        return await self._per_path(
            self._registrations, "live_registrations_for_path", org, ns, path
        )

    async def live_files_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return await self._per_path(self._files, "live_files_for_path", org, ns, path)

    async def live_call_guards_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return await self._per_path(self._guards, "live_call_guards_for_path", org, ns, path)

    async def name_candidates(self, org: str, ns: str, names: list[str]) -> NameCandidates:
        merged, _ = await self.name_candidate_views(org, ns, names)
        return merged

    async def name_candidate_views(
        self, org: str, ns: str, names: list[str]
    ) -> tuple[NameCandidates, NameCandidates]:
        if (org, ns) != (self._org, self._ns):
            other: tuple[NameCandidates, NameCandidates] = await self._repo.name_candidate_views(
                org, ns, names
            )
            return other
        missing = sorted({n for n in names if n not in self._known})
        if missing:
            self.misses += 1
            wanted = set(missing)
            # A name whose INSERT has started is not in the buffer to fold in, and the
            # read has to wait until that write is visible. The store read holds the
            # flush lock, so a flush cannot move a buffered row out from under the fold.
            while not wanted.isdisjoint(self._inflight_keys.names):
                await self.flush()
            async with self._flush_lock:
                # The store returns one kind per (name, tier, symbol, qualified name).
                # A double that only implements the collapsed views has no tier, so the
                # fold below cannot tell a parser kind from another tier's.
                groups_fn = getattr(self._repo, "name_candidate_groups", None)
                if groups_fn is not None:
                    groups = await groups_fn(org, ns, missing)
                    if not wanted.isdisjoint(self._pending_keys.names):
                        groups = self._fold_pending_groups(wanted, groups)
                    fetched, reads_fetched = views_from_name_groups(groups)
                else:
                    fetched, reads_fetched = await self._repo.name_candidate_views(org, ns, missing)
                    if not wanted.isdisjoint(self._pending_keys.names):
                        fetched, reads_fetched = self._fold_pending_names(
                            wanted, fetched, reads_fetched
                        )
            self._names.update(fetched)
            self._read_names.update(reads_fetched)
            self._known.update(missing)
        else:
            self.hits += 1
        return (
            {n: list(self._names[n]) for n in names if n in self._names},
            {n: list(self._read_names[n]) for n in names if n in self._read_names},
        )

    def _fold_pending_groups(self, names: set[str], groups: list[NameGroup]) -> list[NameGroup]:
        """The newest buffered row of a group replaces that group.

        The store keeps one kind per (name, tier, symbol, qualified name), the newest
        version's, so a kind change drops the stored kind of that tier. A tombstone
        drops the group. Another tier's group stays.
        """
        latest: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for name in names:
            for row in self._by_name.get(name, ()):
                # A row that names no symbol is not a group. It still drops the cached
                # read; the store's groups are what the re-read returns.
                symbol_id = str(row.get("symbol_id") or "")
                if not symbol_id:
                    continue
                key = (
                    name,
                    str(row.get("tier") or TIER),
                    symbol_id,
                    str(row.get("qualified_name") or ""),
                )
                latest[key] = row
        kept = [group for group in groups if (group[0], group[1], group[2], group[3]) not in latest]
        for (name, tier, symbol_id, qualified), row in latest.items():
            if row.get("tombstoned_at"):
                continue
            kept.append((name, tier, symbol_id, qualified, str(row.get("kind") or "")))
        return kept

    def _fold_pending_names(
        self,
        names: set[str],
        merged: NameCandidates,
        reads: NameCandidates,
    ) -> tuple[NameCandidates, NameCandidates]:
        """Live buffered symbols join a read that already collapsed the tiers.

        The newest buffered row of a key wins: a tombstone drops that kind, and a later
        live row replaces it. Kinds the buffer never wrote stay, because this read has
        no tier to name the group they belong to. The grouped read replaces the group."""
        live: dict[str, set[tuple[str, str, str]]] = {}
        preferred: dict[str, set[tuple[str, str, str]]] = {}
        # Kinds this round's tier replaced. The store groups by tier too, so a buffered
        # parser row must not drop another tier's candidate of the same symbol.
        replaced: dict[str, set[tuple[str, str, str]]] = {}
        for name in names:
            latest: dict[tuple[str, str], dict[str, Any]] = {}
            earlier: dict[tuple[str, str], set[str]] = {}
            for row in self._by_name.get(name, ()):
                symbol_id = str(row.get("symbol_id") or "")
                if not symbol_id:
                    continue
                key = (symbol_id, str(row.get("qualified_name") or ""))
                kind = str(row.get("kind") or "")
                if key in latest:
                    earlier.setdefault(key, set()).add(str(latest[key].get("kind") or ""))
                latest[key] = row
            if not latest:
                continue
            gone = replaced.setdefault(name, set())
            for key, row in latest.items():
                for kind in earlier.get(key, ()):
                    gone.add((*key, kind))
                if row.get("tombstoned_at"):
                    gone.add((*key, str(row.get("kind") or "")))
                    continue
                cand = (*key, str(row.get("kind") or ""))
                live.setdefault(name, set()).add(cand)
                if str(row.get("tier") or TIER) == TIER:
                    preferred.setdefault(name, set()).add(cand)
        folded: NameCandidates = {}
        folded_reads: NameCandidates = {}
        for name in names:
            covered = replaced.get(name, set())
            have = {c for c in merged.get(name, []) if c not in covered}
            have |= live.get(name, set())
            if not have:
                continue
            parser = preferred.get(name, set())
            parser_names = {c[1] for c in parser}
            folded[name] = sorted(have)
            if parser:
                folded_reads[name] = sorted(
                    c for c in have if c in parser or c[1] not in parser_names
                )
            else:
                kept = [c for c in reads.get(name, []) if c not in covered]
                folded_reads[name] = kept
        return folded, folded_reads

    def _fold_pending_return_types(self, names: set[str], got: dict[str, str]) -> dict[str, str]:
        """The newest buffered parser row for a name replaces the stored type.

        A tombstone or a row with no type drops the name, which is what the
        store's newest-version read does once that row is written."""
        latest: dict[str, dict[str, Any]] = {}
        for qualified in names:
            for row in self._by_qualified.get(qualified, ()):
                if str(row.get("tier") or TIER) != TIER:
                    continue
                latest[qualified] = row
        if not latest:
            return got
        folded = dict(got)
        for qualified, row in latest.items():
            if row.get("tombstoned_at"):
                folded.pop(qualified, None)
                continue
            typed = str(row.get("return_type") or "") or return_type_from_signature(
                str(row.get("signature") or "")
            )
            if typed:
                folded[qualified] = typed
            else:
                folded.pop(qualified, None)
        return folded

    async def return_types_for_qualified(
        self, org: str, ns: str, qualified_names: list[str]
    ) -> dict[str, str]:
        """One read per name per round, not one per call site. A name whose write has
        started is read after that write; a name still only buffered is folded in."""
        if (org, ns) != (self._org, self._ns):
            other: dict[str, str] = await self._repo.return_types_for_qualified(
                org, ns, qualified_names
            )
            return other
        missing = sorted({q for q in qualified_names if q not in self._return_types})
        if missing:
            self.misses += 1
            wanted = set(missing)
            while not wanted.isdisjoint(self._inflight_keys.qualified):
                await self.flush()
            async with self._flush_lock:
                got = await self._repo.return_types_for_qualified(org, ns, missing)
                if not wanted.isdisjoint(self._pending_keys.qualified):
                    got = self._fold_pending_return_types(wanted, got)
            for q in missing:
                self._return_types[q] = got.get(q)
        else:
            self.hits += 1
        return {q: t for q in qualified_names if (t := self._return_types.get(q))}

    async def declared_types_for_symbols(
        self, org: str, ns: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """Read after a write only when an unwritten symbol row has one of `keys`."""
        if (org, ns) == (self._org, self._ns) and self._buffers(
            "symbols", ((str(q), str(i)) for q, i in keys)
        ):
            await self.flush()
        out: dict[tuple[str, str], tuple[str, str]] = await self._repo.declared_types_for_symbols(
            org, ns, keys
        )
        return out

    async def edges_for_symbols(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        direction: str,
        edge_kinds: list[str] | None = None,
        **options: Any,
    ) -> list[dict[str, Any]]:
        """A file's hierarchy read (`inherits` callees, with only a limit) whose classes the
        round read is answered from those rows, ordered and cut as its own statement orders
        and cuts them. A callee read is read after a write only when an unwritten edge is
        one it could return: one of its kinds, from one of its symbols. A caller read writes
        whatever the round holds first."""
        if (
            (org, ns) == (self._org, self._ns)
            and direction == "callees"
            and edge_kinds == ["inherits"]
            and set(options) == {"limit"}
        ):
            ids = list(dict.fromkeys(str(s) for s in symbol_ids[:EDGE_READ_IDS_MAX]))
            if ids and all(i in self._bases for i in ids):
                self.hits += 1
                cached = [r for i in ids for r in self._bases[i]]
                return [dict(r) for r in ordered_edges(cached, int(options["limit"]))]
            self.misses += 1
        if (org, ns) == (self._org, self._ns) and self._unsettled():
            wanted = {(k, str(s)) for k in edge_kinds or ["calls"] for s in symbol_ids}
            if direction != "callees" or self._buffers("callees", wanted):
                await self.flush()
        rows: list[dict[str, Any]] = await self._repo.edges_for_symbols(
            org, ns, symbol_ids, direction=direction, edge_kinds=edge_kinds, **options
        )
        return rows

    async def chunks_of_path(
        self, org: str, ns: str, path: str, *, limit: int = 400
    ) -> list[dict[str, Any]]:
        if (org, ns) != (self._org, self._ns):
            other: list[dict[str, Any]] = await self._repo.chunks_of_path(
                org, ns, path, limit=limit
            )
            return other
        key = (path, int(limit))
        if key in self._chunks_of:
            self.hits += 1
            return [dict(r) for r in self._chunks_of[key]]
        self.misses += 1
        if self._holds(path):
            await self.flush()
        rows = await self._repo.chunks_of_path(org, ns, path, limit=limit)
        self._chunks_of[key] = [dict(r) for r in rows]
        return list(rows)

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        if (org, ns) != (self._org, self._ns):
            other: set[str] = await self._repo.live_paths_present(org, ns, paths)
            return other
        wanted = sorted({str(p) for p in paths if p})[:500]
        missing = [p for p in wanted if p not in self._present]
        if missing:
            self.misses += 1
            if any(self._holds(p) for p in missing):
                await self.flush()
            got = set(await self._repo.live_paths_present(org, ns, missing))
            for p in missing:
                self._present[p] = p in got
        else:
            self.hits += 1
        return {p for p in wanted if self._present.get(p)}

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        cache = {
            "code_symbols": self._symbols,
            "code_edges": self._edges,
            "code_call_sites_unresolved": self._misses,
            "code_caller_guards": self._guards,
            "code_files": self._files,
        }.get(table)
        if cache is not None:
            for r in rows:
                cache.pop(str(r.get("path") or ""), None)
        if table == "code_symbols":
            for r in rows:
                name = str(r.get("name") or "")
                qualified = str(r.get("qualified_name") or "")
                self._by_name.setdefault(name, []).append(r)
                self._by_qualified.setdefault(qualified, []).append(r)
                self._known.discard(name)
                self._names.pop(name, None)
                self._read_names.pop(name, None)
                self._return_types.pop(str(r.get("qualified_name") or ""), None)
        if table == "code_chunks":
            touched = {str(r.get("path") or "") for r in rows}
            for key in [k for k in self._chunks_of if k[0] in touched]:
                del self._chunks_of[key]
            for r in rows:
                self._chunk_index.pop(
                    (str(r.get("path") or ""), str(r.get("embedding_model") or "")), None
                )
        elif table == "code_files":
            for r in rows:
                self._present.pop(str(r.get("path") or ""), None)
        elif table == "code_edges":
            for r in rows:
                if r.get("edge_kind") == "inherits":
                    self._bases.pop(str(r.get("from_symbol_id") or ""), None)
        if not rows:
            return
        self._pending.setdefault(table, []).extend(rows)
        self._pending_paths.update(str(r.get("path") or "") for r in rows)
        self._pending_keys.add(table, rows)
        self._pending_rows += len(rows)
        if self._pending_rows >= buffer_row_cap():
            await self.flush()
