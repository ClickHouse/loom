"""Read one directed call chain inside the addressed code namespace."""

from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable

from server.code.api.models_common import _safe_path
from server.code.api.models_read import CodeReadRange
from server.code.api.models_symbol import EDIT_NAME_CHARS, CodeEditContextInput, CodeSymbolOutput
from server.code.app import shipments
from server.code.app.common import (
    new_trace_run_id,
    resolve_code_identity,
    schedule_code_trace,
)
from server.code.app.index.denylist import under_prefixes
from server.code.app.index.gitrepo import SOURCE_BYTES_PER_REQUEST
from server.code.app.read import fill_verified_ranges
from server.code.app.spans import code_span, set_code_span_attributes
from server.code.app.symbol.coverage import repair_state, shipment_publication
from server.code.app.symbol.edit_budget import _price, _too_small
from server.code.app.symbol.edit_calls import CALLEE_MIN_CONFIDENCE
from server.code.app.symbol.edit_reads import _revision
from server.code.app.symbol.edit_reads_gate import gather_edit_reads
from server.code.app.symbol.flow_evidence import FlowEvidence
from server.code.app.symbol.resolve import (
    _parse_location,
    _resolve_symbols,
    definition_key,
    symbol_body,
)
from server.code.domain.anchor import bare_name
from server.code.domain.extract import bounded_parse
from server.code.domain.flow import (
    MAX_EDGES,
    MAX_HOPS,
    MAX_NODES,
    MAX_SITES,
    Facts,
    Row,
    Walk,
    call_groups,
    inspect_body,
)
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.units import symbol_signature
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.code.store.index.symbols import FUNCTION_KINDS
from server.core import ch, request_work
from server.core.background import gather_pair_or_cancel
from server.core.ch import sequential_reads
from server.core.errors import ValidationError
from server.observability.budgets import effective_budget_ms
from server.settings.catalog import OP_BUDGETS_P99_MS

# Bound source reads and peer lookups independently of the graph. Each caller is parsed at
# most once. Past a bound the trace answers with what it read, so none is a capacity to raise.
_MAX_BODIES = 24  # not a setting: a bound on one trace's source reads and peer lookups
_MAX_SOURCE_CHARS = 64 * 1024  # not a setting: a bound on one body read, in characters
_MAX_SOURCE_LINES = 4000  # not a setting: a bound on one body read, in lines


def _pairs(rows: list[Row]) -> dict[str, str]:
    """A compiler declaration line must lie in one matching parser span and vice versa."""
    spans: dict[tuple[str, str], list[Row]] = defaultdict(list)
    points = []
    for row in rows:
        key = row["path"], definition_key(row)
        if row["tier"] == "treesitter":
            spans[key].append(row)
        elif row["tier"] == "scip":
            points.append((str(row["symbol_id"]), key, row["start_line"]))
    peers: dict[str, list[str]] = defaultdict(list)
    for sid, key, line in points:
        owners = [r for r in spans[key] if r["start_line"] <= line <= r["end_line"]]
        if len(owners) == 1:
            peers[str(owners[0]["symbol_id"])].append(sid)
    return {ids[0]: owner for owner, ids in peers.items() if len(ids) == 1 and ids[0] != owner}


class _Read:
    def __init__(self, repo: CodeRepo, org: str, ns: str) -> None:
        self.repo, self.org, self.ns = repo, org, ns
        self.evidence = FlowEvidence(repo, org, ns)
        cfg = repo_for_namespace(org, ns)
        self.prefixes = cfg.path_prefixes if cfg else ()
        self.nodes: dict[str, Row] = {}
        self.aliases: dict[str, str] = {}
        self.peer_paths: set[str] = set()
        self.peer_ids: dict[str, str] = {}
        self.blob_bytes_left = SOURCE_BYTES_PER_REQUEST
        self.seen: set[str] = set()
        self.files: dict[str, Row] = {}
        self.absent_files: set[str] = set()
        self.facts: dict[str, Facts] = {}
        self.gaps: dict[str, list[Row]] = defaultdict(list)
        self.edges_read = 0
        self.checked: set[str] = set()
        self.stale: set[str] = set()
        self.remaining_edges = MAX_EDGES
        self.stop = ""

    def allowed(self, path: str) -> bool:
        return _safe_path(path) and "\0" not in path and under_prefixes(self.prefixes, path)

    async def candidates(self, name: str) -> list[Row]:
        rows = await _resolve_symbols(self.repo, self.org, self.ns, symbol_id="", name=name)
        candidates = [r for r in rows if r["kind"] in FUNCTION_KINDS and self.allowed(r["path"])]
        location = _parse_location(name)
        if location and len(candidates) > 1:
            a, b = candidates[:2]
            if a["end_line"] - a["start_line"] < b["end_line"] - b["start_line"]:
                candidates = [a]
        return candidates

    async def endpoints(self, names: list[str]) -> list[list[str]]:
        # Resolve independently, then load both ends through the same bounded read.
        unique = list(dict.fromkeys(names))
        batches = await gather_edit_reads(unique, self.candidates)
        selected = dict(zip(unique, batches, strict=True))
        groups = {
            name: [[str(s) for s in r.get("tier_ids") or [r["symbol_id"]]] for r in rows]
            for name, rows in selected.items()
        }
        await self.load([sid for ends in groups.values() for group in ends for sid in group])
        return [self.endpoint(name, selected[name], groups[name]) for name in names]

    def endpoint(self, name: str, candidates: list[Row], groups: list[list[str]]) -> list[str]:
        location = _parse_location(name)
        # A joined definition can have a distinct parser ID. Never use the
        # compiler IDs lent to every overload by a location lookup.
        found = []
        for group, candidate in zip(groups, candidates, strict=True):
            matches = self.endpoint_ids(group, candidate)
            for sid in matches:
                node = self.nodes[sid]
                if not location or node["start_line"] <= location[1] <= node["end_line"]:
                    found.append(sid)
        return list(dict.fromkeys(found))

    def endpoint_ids(self, group: list[str], candidate: Row) -> list[str]:
        # A live parser supplies the span. When the compiler names this same
        # definition with its own ID, read both IDs and walk the span once.
        primary = str(candidate["symbol_id"])
        matches = [
            sid
            for sid in group
            if (node := self.nodes.get(sid))
            and node["path"] == candidate["path"]
            and (
                node["qualified_name"] == candidate["qualified_name"]
                or (
                    node["tier"] == "treesitter"
                    and sid != primary
                    and (
                        node["qualified_name"] == candidate.get("parser_name")
                        or (
                            candidate.get("parsed")
                            and definition_key(node) == definition_key(candidate)
                        )
                    )
                )
            )
        ]
        parsed = [sid for sid in matches if self.nodes[sid]["tier"] == "treesitter"]
        if len(parsed) == 1 and primary in matches and primary != parsed[0]:
            self.aliases[primary] = parsed[0]
        return parsed or [sid for sid in matches if sid == primary]

    async def load(self, ids: list[str], *, intermediate: bool = False) -> None:
        wanted = list(dict.fromkeys(sid for sid in ids if sid and sid not in self.seen))
        if not wanted:
            return
        room = MAX_NODES - len(self.seen)
        if len(wanted) > room:
            self.stop = "node_limit"
            wanted = wanted[:room]
        self.seen.update(wanted)
        rows = []
        for i in range(0, len(wanted), EDGE_READ_IDS_MAX):
            rows.extend(
                await self.repo.symbols_by_ids(
                    self.org, self.ns, wanted[i : i + EDGE_READ_IDS_MAX], collapse=False
                )
            )
        rows = [r for r in rows if r["kind"] in FUNCTION_KINDS and self.allowed(r["path"])]
        self.evidence.remember_definitions(rows)
        paths = sorted({r["path"] for r in rows} - self.files.keys())
        if paths:
            self.files.update(await self.repo.file_rows_for_paths(self.org, self.ns, paths))
        await self.current_compiler_paths(rows)
        live: dict[str, list[Row]] = defaultdict(list)
        for row in rows:
            sid = str(row["symbol_id"])
            file = self.files.get(row["path"])
            if (
                sid in wanted
                and file
                and not file["index_error"]
                and file["blob_sha"]
                and file["indexed_commit"]
                and self.current(row)
                and 1 <= row["start_line"] <= row["end_line"] <= file["loc"]
            ):
                live[sid].append(row)
        # A stale compiler row must never hide a current parser span. Join
        # only tiers of the same ID, qualified name and authorized file.
        for sid, matches in live.items():
            if len({(r["path"], r["qualified_name"]) for r in matches}) == 1:
                self.nodes[sid] = next(
                    (r for r in matches if r["tier"] == "treesitter"), matches[0]
                )

        if intermediate and not self.stop:
            counts = Counter(str(r["symbol_id"]) for r in rows)
            await self.pair_spans([sid for sid in wanted if sid in self.nodes and counts[sid] == 1])

    async def pair_spans(self, ids: list[str]) -> None:
        # Both bindings often arrive on the same edge read. An incoming call
        # recorded by just one tier needs its peer to find the next hop.
        pairs = _pairs([self.nodes[sid] for sid in ids])
        self.aliases.update(pairs)
        single = set(ids) - pairs.keys() - set(pairs.values())
        paths = {self.nodes[sid]["path"] for sid in single} - self.peer_paths - self.stale
        if paths:
            await self.lookup_peers(sorted(paths)[: _MAX_BODIES - len(self.peer_paths)])
        extras = [self.peer_ids[sid] for sid in sorted(single) if sid in self.peer_ids]
        if extras:
            await self.load(extras)
            self.aliases.update(
                _pairs([self.nodes[sid] for sid in single.union(extras) if sid in self.nodes])
            )

    async def lookup_peers(self, paths: list[str]) -> None:
        if not paths:
            return
        # One bounded metadata read per layer. A cut can hide an overload.
        self.peer_paths.update(paths)
        limit = max(MAX_NODES, 300 * len(paths))
        rows = await self.repo.functions_for_paths(
            self.org,
            self.ns,
            paths,
            with_revision=True,
            collapse=False,
            limit=limit,
            per_statement=_MAX_BODIES,
        )
        if len(rows) >= limit:
            return
        pairs = _pairs([r for r in rows if r["path"] in paths])
        self.peer_ids.update(pairs)
        self.peer_ids.update({v: k for k, v in pairs.items()})

    def current(self, row: Row) -> bool:
        # Ingest keeps a live parser row across file edits when the span or edge
        # is unchanged. Compiler rows can outlive the parse that produced them.
        revision = _revision(row)
        return bool(revision) and (
            row["tier"] == "treesitter"
            or (
                row["tier"] == "scip"
                and row["path"] not in self.stale
                and revision == self.files[row["path"]]["indexed_commit"]
            )
        )

    async def retained(self, sid: str) -> str:
        row = self.nodes[sid]
        if row["end_line"] - row["start_line"] >= _MAX_SOURCE_LINES:
            return ""
        return await symbol_body(
            self.repo,
            self.org,
            self.ns,
            {**row, "_extent_commit": _revision(row)},
            expected_commit=self.files[row["path"]]["indexed_commit"],
        )

    async def verify_missing(self, bodies: dict[str, str]) -> None:
        # An unchanged chunk can also predate the file. Accept only a complete
        # range from the blob whose hash and revision the index records.
        spans = {
            sid: CodeReadRange(
                path=row["path"],
                start_line=row["start_line"],
                end_line=row["end_line"],
                status="not_indexed",
            )
            for sid, body in bodies.items()
            if not body
            and (row := self.nodes[sid])["tier"] == "treesitter"
            and row["end_line"] - row["start_line"] < _MAX_SOURCE_LINES
        }
        if not spans:
            return
        pins = {r.path: self.files[r.path]["indexed_commit"] for r in spans.values()}
        spent = await fill_verified_ranges(
            self.repo,
            self.org,
            self.ns,
            list(spans.values()),
            expected_revisions=pins,
            max_source_bytes=self.blob_bytes_left,
        )
        self.blob_bytes_left -= spent
        for sid, span in spans.items():
            if span.status == "complete" and span.indexed_commit == pins[span.path]:
                bodies[sid] = span.windows[0].text

    async def sources(self, owners: list[str], fetched: dict[str, str] | None = None) -> None:
        missing = list(dict.fromkeys(s for s in owners if s not in self.facts))
        room = _MAX_BODIES - len(self.facts)
        if len(missing) > room:
            self.stop = self.stop or "source_limit"
            missing = missing[:room]

        async def fetch(sid: str) -> str:
            if fetched is not None and sid in fetched:
                return fetched[sid]
            return await self.retained(sid)

        retained = await gather_edit_reads(missing, fetch)
        bodies = dict(zip(missing, retained, strict=True))
        await self.verify_missing(bodies)

        async def parse(sid: str) -> Facts:
            body = bodies[sid]
            if not body or len(body) > _MAX_SOURCE_CHARS:
                return Facts()
            return await asyncio.to_thread(inspect_body, self.nodes[sid], body)

        answers = await gather_edit_reads(missing, parse)
        self.facts.update(zip(missing, answers, strict=True))

    def mandatory_caller(self, ids: list[str], rows: list[Row]) -> str:
        # Loading the target can join compiler IDs to parser spans. Only a
        # current parser caller with its own body slot is already certain.
        if len(ids) != 1 or len(rows) != 1:
            return ""
        sid, row = ids[0], rows[0]
        if (
            row["from_symbol_id"] == sid
            and sid not in self.aliases
            and sid not in self.facts
            and len(self.facts) < _MAX_BODIES
            and row["tier"] == "treesitter"
            and self.owns(row)
            and self.nodes[sid]["tier"] == "treesitter"
            and row["to_symbol_id"]
            and row["to_symbol_id"] not in self.seen
            and len(self.seen) < MAX_NODES
        ):
            return sid
        return ""

    async def edges(
        self,
        frontier: set[str],
        side: int,
        kind: str,
        *,
        expand: bool = True,
        fetched: dict[str, str] | None = None,
    ) -> list[Row]:
        ids = sorted(frontier | {sid for sid, owner in self.aliases.items() if owner in frontier})
        room = self.remaining_edges
        if kind == "overrides":
            room = min(room, 64)
        if not room or not ids:
            return []
        rows: list[Row] = []
        for offset in range(0, len(ids), EDGE_READ_IDS_MAX):
            rows.extend(
                await self.repo.edges_for_symbols(
                    self.org,
                    self.ns,
                    ids[offset : offset + EDGE_READ_IDS_MAX],
                    direction="callers" if side else "callees",
                    edge_kinds=[kind],
                    limit=room - len(rows),
                    with_revision=True,
                    with_sites=kind == "calls" and not side,
                )
            )
            if len(rows) == room:
                break
        self.remaining_edges -= len(rows)
        if len(rows) == room:
            self.stop = "edge_limit"
        scoped = [r for r in rows if r["edge_kind"] == kind and self.allowed(r["path"])]
        self.edges_read += len(scoped)
        # A truncated call list can hide a competing binding at the same site.
        if kind == "calls" and len(rows) == room:
            return []
        if kind == "calls" and not side:
            self.evidence.remember_calls(ids, rows)
        if expand:
            # The bindings in this very layer can introduce the two IDs of
            # one definition. Resolve them before selecting the compiler edge.
            caller = self.mandatory_caller(ids, scoped) if kind == "calls" and not side else ""
            load = self.load(
                [r["from_symbol_id" if side else "to_symbol_id"] for r in scoped],
                intermediate=kind == "calls",
            )
            if caller and fetched is not None and ch.pool_has_room(2):
                with ch.stops_when_cut():
                    _, fetched[caller] = await gather_pair_or_cancel(load, self.retained(caller))
            else:
                await load
        if not self.aliases:
            return scoped
        return [self.joined_edge(row) for row in scoped]

    def joined_edge(self, edge: Row) -> Row:
        # Validate the recorded spelling before translating it to the parser's.
        result = edge.copy()
        for side in ("from", "to"):
            key, name = f"{side}_symbol_id", f"{side}_qualified_name"
            sid = edge[key]
            if (owner := self.aliases.get(sid)) and self.nodes[sid]["qualified_name"] == edge[name]:
                result[key] = owner
                result[name] = self.nodes[owner]["qualified_name"]
        return result

    async def current_compiler_paths(
        self, rows: list[Row], *, bases: set[str] | None = None
    ) -> None:
        paths = {row["path"] for row in rows if row["tier"] == "scip"}
        if bases:
            # The compiler edge also depends on a base with only a parser span.
            paths.update(self.nodes[sid]["path"] for sid in bases)
        paths -= self.checked
        if paths:
            self.stale.update(await self.repo.scip_stale_paths(self.org, self.ns, sorted(paths)))
            self.checked.update(paths)

    def owns(self, edge: Row) -> bool:
        node = self.nodes.get(edge["from_symbol_id"])
        return bool(
            node
            and node["path"] == edge["path"]
            and node["qualified_name"] == edge["from_qualified_name"]
            and self.current(edge)
            and node["start_line"] <= edge["line"] <= node["end_line"]
        )

    async def layer(self, walk: Walk, side: int) -> list[Row]:
        fetched: dict[str, str] = {}
        rows = await self.edges(walk.front[side], side, "calls", fetched=fetched)
        if side:
            # Incoming rows alone hide another target at this same call site.
            # Inspect the caller's bindings before admitting a reverse hop.
            owners = {r["from_symbol_id"] for r in rows if self.owns(r)}
            rows = await self.edges(owners, 0, "calls", expand=False)
        await self.current_compiler_paths(rows)
        current = [r for r in rows if self.owns(r)]
        await self.sources([r["from_symbol_id"] for r in current], fetched)
        sites: dict[tuple[str, int, str], list[Row]] = defaultdict(list)
        for row in current:
            key = row["from_symbol_id"], row["line"], bare_name(row["to_qualified_name"])
            sites[key].append(row)
        hops = []
        groups = (
            (owner, line, group, witnessed)
            for (owner, line, name), same_line in sites.items()
            for group, witnessed in call_groups(self.facts.get(owner), (line, name), same_line)
        )
        for owner, line, group, witnessed in groups:
            # Resolve compiler precedence separately for each verified invocation.
            best = [r for r in group if r["tier"] == "scip"] or group
            edge = best[0]
            if side and edge["to_symbol_id"] not in walk.front[side]:
                continue
            reason = self.gap(best, owner, witnessed)
            if reason:
                self.gaps[owner].append(
                    dict(owner=owner, path=edge["path"], line=line, form=reason)
                )
            else:
                hops.append(
                    dict(
                        caller=owner,
                        callee=edge["to_symbol_id"],
                        path=edge["path"],
                        line=line,
                        tier=edge["tier"],
                        confidence=edge["confidence"],
                    )
                )
        return hops

    def gap(self, rows: list[Row], owner: str, witnessed: bool) -> str:
        if len({r["to_symbol_id"] for r in rows}) != 1:
            return "conflicting_targets"
        row = rows[0]
        target = self.nodes.get(row["to_symbol_id"])
        if not target or target["qualified_name"] != row["to_qualified_name"]:
            return "unresolved"
        minimum = 1.0 if row["tier"] == "scip" else CALLEE_MIN_CONFIDENCE
        if row["tier"] not in {"scip", "treesitter"} or row["confidence"] < minimum:
            return "weak_binding"
        facts = self.facts.get(owner)
        if facts is None or not facts.parsed:
            return "source_unverified"
        return "" if witnessed else "invocation_unverified"

    def span(self, sid: str) -> tuple[str, int, int]:
        node = self.nodes[sid]
        return node["path"], node["start_line"], node["end_line"]

    async def siblings(self, ids: list[str]) -> list[Row]:
        """One family per exact base declaration. Never traverse overrides as calls."""
        bases = set(ids)
        rows = [
            row
            for row in await self.edges(bases, 1, "overrides")
            if row["tier"] == "scip"
            and row["confidence"] == 1
            and row["to_symbol_id"] in bases
            and row["from_symbol_id"] != row["to_symbol_id"]
        ]
        await self.current_compiler_paths(rows, bases={r["to_symbol_id"] for r in rows})
        families: dict[str, dict[tuple[str, int, int], str]] = defaultdict(dict)
        for row in sorted(rows, key=lambda r: r["from_symbol_id"]):
            sid, base = row["from_symbol_id"], row["to_symbol_id"]
            if (
                self.owns(row)
                and self.nodes[base]["path"] not in self.stale
                and self.nodes[base]["qualified_name"] == row["to_qualified_name"]
                and self.span(sid) != self.span(base)
            ):
                families[base].setdefault(self.span(sid), sid)
        spine = {self.span(sid) for sid in ids}
        siblings: list[Row] = []
        for base, members in sorted(families.items()):
            for sid in sorted(members[span] for span in members.keys() - spine):
                if len(siblings) >= MAX_SITES:
                    self.stop = "sibling_limit"
                    return siblings
                siblings.append(
                    dict(
                        self.outline(sid),
                        overrides=base,
                        outline_only=len(members) >= 3,
                    )
                )
        return siblings

    def outline(self, sid: str) -> Row:
        row = self.nodes[sid]
        return dict(
            id=sid,
            name=row["qualified_name"],
            path=row["path"],
            start_line=row["start_line"],
            end_line=row["end_line"],
            indexed_commit=self.files[row["path"]]["indexed_commit"],
            signature=symbol_signature(row),
        )

    async def result(self, walk: Walk, *, preview_siblings: bool) -> Row:
        ids = [walk.start, *(hop["callee"] for hop in walk.chain)]
        if not walk.chain and walk.start != walk.end:
            ids.append(walk.end)
        flow: Row = dict(
            status="found" if walk.chain else "no_path",
            hops=walk.chain,
            symbols=[self.outline(sid) for sid in ids],
        )
        if walk.start == walk.end:
            flow["status"] = "same_endpoint"
        elif walk.chain:
            flow["shortest"] = not self.stop
            if not self.stop:
                flow["siblings"] = await self.siblings(ids)
        else:
            if walk.front[0] and not self.stop:
                self.stop = "depth_limit"
            leaves = sorted(walk.leaves | walk.front[0])
            flow["frontier"] = [self.outline(sid) for sid in leaves[:MAX_SITES]]
            flow["frontier_more"] = len(leaves[MAX_SITES:])
            ids += leaves[:MAX_SITES]
            if self.stop:
                flow["status"] = "limit"
        # The preview shares the source cap. It cannot change a completed walk.
        siblings = flow.get("siblings", []) if preview_siblings else []
        await self.sources([*ids, *(r["id"] for r in siblings if not r["outline_only"])])
        scoped = ids if walk.chain else list(walk.paths[0])
        boundaries = [
            dict(b, owner=sid)
            for sid in scoped
            if sid in self.facts
            for b in self.facts[sid].boundaries
        ]
        boundaries.extend(b for sid in scoped for b in self.gaps[sid])
        flow.update(
            boundaries=boundaries[:MAX_SITES],
            boundaries_more=len(boundaries[MAX_SITES:]),
            stop=self.stop,
            visited=len(self.nodes),
            edges_read=self.edges_read,
        )
        return flow

    async def find(self, input: CodeEditContextInput) -> Row:
        endpoints = await self.endpoints([input.name.strip(), input.flow_to.strip()])
        for role, ids in zip(("name", "flow_to"), endpoints, strict=True):
            if len(ids) != 1:
                return dict(
                    status="ambiguous" if ids else "missing_endpoint",
                    endpoint=role,
                    candidates=[self.outline(sid) for sid in ids[:4]],
                )
        walk = Walk(endpoints[0][0], endpoints[1][0])
        while (
            walk.start != walk.end
            and walk.front[0]
            and not walk.chain
            and not self.stop
            and walk.depths[0] < MAX_HOPS
        ):
            side = walk.side()
            walk.advance(side, await self.layer(walk, side))
        return await self.result(
            walk,
            preview_siblings=input.include_related_source and input.source_mode != "local_read",
        )


def _show(entry: Row, facts: Facts, focus: int, radius: int) -> Row:
    first, last = entry["start_line"], entry["end_line"]
    start, end = max(first, focus - radius), min(last, focus + radius)
    visible = dict(entry, source="".join(f"{n}\t{facts.lines[n]}" for n in range(start, end + 1)))
    visible["omitted_lines"] = [
        pair for pair in ([first, start - 1], [end + 1, last]) if pair[0] <= pair[1]
    ]
    return visible


def _pack(answer: CodeSymbolOutput, read: _Read, budget: int, related: bool) -> None:
    """Keep all hop witnesses together, then try one window per definition before full bodies."""
    flow = answer.flow
    symbols = flow.get("symbols", [])
    for entry in symbols + flow.get("siblings", []):
        if entry.get("outline_only"):
            continue
        facts = read.facts.get(entry["id"])
        entry["omitted_lines"] = [[entry["start_line"], entry["end_line"]]]
        if "overrides" in entry and (not related or flow.get("source_mode") == "local_read"):
            continue
        if not facts or not facts.lines:
            entry["source_unavailable"] = True
    for block in ("siblings", "frontier", "boundaries"):
        while flow.get(block) and _price(answer) > budget:
            flow[block].pop()
            flow[block + "_more"] = flow.get(block + "_more", 0) + 1
    if (needed := _price(answer)) > budget:
        raise _too_small(needed)
    if flow.get("source_mode") == "local_read":
        return
    focuses = {hop["caller"]: hop["line"] for hop in flow.get("hops", [])}
    rows = symbols + flow.get("siblings", [])
    if not related:
        rows = rows[:1]
    seen = set()
    choices = []
    for entry in rows:
        identity = (entry["path"], entry["indexed_commit"], entry["start_line"], entry["end_line"])
        if entry.get("outline_only") or entry.get("source_unavailable") or identity in seen:
            continue
        seen.add(identity)
        choices.append(
            (entry, read.facts[entry["id"]], focuses.get(entry["id"], entry["start_line"]))
        )
    # A body read spans at most _MAX_SOURCE_LINES lines, so that radius shows it whole.
    for radius in (0, 3, _MAX_SOURCE_LINES):
        for entry, facts, focus in choices:
            saved = entry.copy()
            entry.update(_show(entry, facts, focus, radius))
            if _price(answer) > budget:
                entry.update(saved)
                if "source" not in saved:
                    entry.pop("source")
    _price(answer)


async def _snapshot(read: _Read, operation: Callable[[], Awaitable[Row | None]]) -> Row:
    repo, org, ns = read.repo, read.org, read.ns
    async with shipments.fan_out_round(repo, org, [ns]) as shipment:
        if shipment is None:
            with sequential_reads():
                return await _stable_read(read, operation, None)
        before = shipment.watch(ns)
        if before.unread or before.unfinished:
            return dict(status="drift", stop="shipment_unfinished")
        with sequential_reads():
            flow = await _stable_read(read, operation, shipment)
        if not flow:
            return {}
        # An early stop can precede the final generation check.
        if ns not in shipment.after:
            await shipment.settle([ns])
        after = shipments.watch_of(shipment.latest(ns))
        if after.unread or before.moved(after) or ("head" in flow and flow["head"] != after.head):
            return dict(status="drift", stop="shipment_changed")
        return flow


async def _publication(
    read: _Read, shipment: shipments.Round | None, *, final: bool
) -> tuple[int, str, str]:
    repo, org, ns = read.repo, read.org, read.ns
    if shipment is None:
        generation, (head, gap) = await asyncio.gather(
            repo.state_generation(org, ns), repair_state(repo, org, ns, with_head=True)
        )
        return generation, head, gap
    # The shipment watch spans both generation reads. Its state includes the repair
    # queues but omits per-file stale marks, so it cannot supply the generation.
    generation = await repo.state_generation(org, ns)
    if final:
        await shipment.settle([ns])
    state = shipment.latest(ns)
    if state is None:
        return 0, "", "shipment_changed"
    head, gap = shipment_publication(state)
    return generation, head, gap


async def _stable_read(
    read: _Read, operation: Callable[[], Awaitable[Row | None]], shipment: shipments.Round | None
) -> Row:
    repo, org, ns = read.repo, read.org, read.ns
    generation, head, gap = await _publication(read, shipment, final=False)
    if gap:
        return dict(status="drift", stop=gap)
    if not generation or not head:
        return dict(status="drift", stop="unpublished")
    flow = await operation()
    # An optional scan can explicitly discard its result. Every published
    # answer, including a missing path, still needs a stable snapshot.
    if flow is None:
        return {}
    stop = await read.evidence.check(
        flow, read.aliases, read.checked, read.stale, read.remaining_edges
    )
    if stop:
        return dict(status="drift" if stop == "index_changed" else "limit", stop=stop)
    paths = sorted(read.files.keys() | read.absent_files)
    files = await repo.file_rows_for_paths(org, ns, paths)
    if files != read.files:
        return dict(status="drift", stop="index_changed")
    # Two replicas can hold different head or queue values at the same version sum.
    settled, latest, gap = await _publication(read, shipment, final=True)
    if gap:
        return dict(status="drift", stop=gap)
    if settled != generation or latest != head:
        return dict(status="drift", stop="index_changed")
    return dict(flow, head=head, epistemic="lower_bound")


async def edit_flow(input: CodeEditContextInput) -> CodeSymbolOutput:
    started = time.monotonic()
    org, ns = resolve_code_identity(input.org, input.namespace)
    if (
        input.clues
        or input.names
        or input.diff
        or input.at_commit
        or not input.flow_to.strip()
        or not 0 < len(input.name.strip()) <= EDIT_NAME_CHARS
    ):
        raise ValidationError(
            "flow_to needs one name at the indexed head without names, clues or diff"
        )
    op = "code.edit_context"
    wall = effective_budget_ms(op, OP_BUDGETS_P99_MS[op]) / 1000
    remaining = max(0.0, wall - request_work.age_s())
    read = _Read(CodeRepo(), org, ns)
    budget = input.token_budget or 2000
    if input.reply_chars:
        budget = min(budget, max(1, (input.reply_chars - 3) // 4))
    run = new_trace_run_id()
    wait = bounded_parse.LOCK_WAIT.set(bounded_parse.LockWait(remaining))
    try:
        with code_span("edit_context.flow"):
            async with asyncio.timeout(remaining):
                flow = await _snapshot(read, lambda: read.find(input))
                if input.source_mode == "local_read" and "symbols" in flow:
                    flow["source_mode"] = "local_read"
                answer = CodeSymbolOutput(
                    definitions=[],
                    flow=flow,
                    trace_run_id=run,
                    ambiguous=flow["status"] == "ambiguous",
                )
                _pack(answer, read, budget, input.include_related_source)
                if time.monotonic() - started >= remaining:
                    raise TimeoutError
    except TimeoutError:
        answer = CodeSymbolOutput(
            definitions=[], flow=dict(status="deadline", stop="deadline"), trace_run_id=run
        )
        _pack(answer, read, budget, False)
    finally:
        bounded_parse.LOCK_WAIT.reset(wait)
    flow = answer.flow
    symbols = flow.get("symbols", [])
    found = flow["status"] == "found"
    set_code_span_attributes(
        route="edit_context_flow",
        results=len(symbols),
        reason=flow["status"],
        tokens_returned=answer.tokens_returned,
        abstain=not found,
    )
    schedule_code_trace(
        org=org,
        ns=ns,
        op=op,
        query=f"{input.name} -> {input.flow_to}",
        route="edit_context_flow",
        returned_ids=[s["id"] for s in symbols],
        returned_paths=[s["path"] for s in symbols],
        returned_scores=[],
        top_k=len(symbols),
        tokens_returned=answer.tokens_returned,
        abstain=not found,
        retrieval_risk="low" if found else "abstain",
        embedding_model="",
        started_monotonic=started,
        trace_run_id=run,
        consumer=input.consumer,
        agent=input.agent,
        user_id=input.user_id,
        reason=flow["status"],
        args=dict(
            edges_read=flow.get("edges_read", 0),
            visited=flow.get("visited", 0),
            token_budget=budget,
        ),
    )
    return answer
