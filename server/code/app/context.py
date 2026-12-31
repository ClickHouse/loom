"""code.context_pack / code.context_packs / code.map handlers."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from server.code.api.models_context import (
    CodeContextPackInput,
    CodeContextPackOutput,
    CodeContextPackRow,
    CodeContextPacksInput,
    CodeContextPacksOutput,
    CodeMapInput,
    CodeMapOutput,
)
from server.code.api.models_search import CodeSearchInput
from server.code.app import task_hits
from server.code.app.common import (
    new_trace_run_id,
    require_code_intel,
    resolve_code_identity,
    schedule_code_trace,
)
from server.code.app.index_status import _s, _ts_or_empty
from server.code.app.spans import code_span, set_code_span_attributes, span_attrs
from server.code.app.stable_head import at_stable_head, indexed_head, kept_under
from server.code.store.index import CodeRepo
from server.core.ch import current_query_tag, set_query_tag
from server.core.ttl_cache import TtlCache
from server.memory.app import search_pages
from server.observability import degradations

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _MapArtifact:
    text: str
    commit_sha: str


_MAP_CACHE: TtlCache[tuple[str, str, str, int, str], _MapArtifact] = TtlCache(
    900.0, name="code.map", maxsize=200
)


async def handle_code_context_pack(input: CodeContextPackInput) -> CodeContextPackOutput:
    from server.code.app.index.packs import estimate_tokens, fit_pack_budget, stored_pack_served
    from server.code.app.index.task_pack import build_task_pack, task_title
    from server.code.app.search.priors import is_orientation_query

    require_code_intel()
    started = time.monotonic()
    org, ns = resolve_code_identity(input.org, input.namespace)
    repo = CodeRepo()

    def _trace(*, route: str, ids: list[str], tokens: int) -> str:
        trace_run_id = new_trace_run_id()
        schedule_code_trace(
            org=org,
            ns=ns,
            op="code.context_pack",
            query=(
                f"pr:{input.pr_number}"
                if input.pr_number
                else f"task:{task_title(input.task)}"
                if input.task.strip()
                else "orientation"
            ),
            route=route,
            returned_ids=ids,
            returned_paths=[],
            returned_scores=[],
            top_k=1,
            tokens_returned=tokens,
            abstain=not ids,
            retrieval_risk="low" if ids else "abstain",
            embedding_model="",
            started_monotonic=started,
            trace_run_id=trace_run_id,
            consumer=input.consumer,
            agent=input.agent,
            user_id=input.user_id,
        )
        set_code_span_attributes(
            route=route,
            source=route.removeprefix("pack_"),
            results=len(ids),
            tokens_returned=tokens,
            abstain=not ids,
            consumer=input.consumer,
        )
        return trace_run_id

    if input.pr_number:
        with code_span("context_pack.precomputed") as sp:
            row = await repo.context_pack(org, ns, input.pr_number)
            span_attrs(sp, results=int(row is not None))
        if row is not None:
            # a stored pack is served without its tracker section over a tracker on Loom's store
            pack = await stored_pack_served(org, ns, str(row["pack"]))
            if input.sections:
                from server.code.app.index.packs import filter_sections

                pack = filter_sections(pack, list(input.sections))
            pack, truncated = fit_pack_budget(pack, input.token_budget)
            tokens = estimate_tokens(pack)
            return CodeContextPackOutput(
                context=pack,
                tokens_used=tokens,
                source="precomputed",
                truncated=truncated,
                merge_commit_sha=_s(row.get("merge_commit_sha")),
                trace_run_id=_trace(
                    route="pack_precomputed", ids=[f"pr:{input.pr_number}"], tokens=tokens
                ),
            )
        # A generic repository map does not answer a request about this PR.
        # The pack may simply lag the merge; say so within a tiny response.
        logger.info("code.context_pack: no precomputed pack for PR %s", input.pr_number)
        context = (
            f"No precomputed context pack for PR #{input.pr_number} in {ns}. "
            "The PR may not be indexed yet. Inspect its diff with code.impact "
            "or retry after indexing."
        )
        context, _ = fit_pack_budget(context, input.token_budget)
        tokens = estimate_tokens(context)
        return CodeContextPackOutput(
            context=context,
            tokens_used=tokens,
            source="unavailable",
            merge_commit_sha="",
            trace_run_id=_trace(route="pack_unavailable", ids=[], tokens=tokens),
        )

    searched: task_hits.Searched | None = None
    # A replay of a cut briefing is traced under its own route, as a code.search page is,
    # so the calls that searched are told apart from their pages.
    replay = ""
    # A client can put a whole-repository question in task. A page
    # always replays its saved search, even if the intent rules change.
    if input.task.strip() and (input.page or not is_orientation_query(input.task)):
        if input.page:
            # A replay of a cut briefing: its hits as the first call's search found them,
            # read again by key, with no search.
            hits = await task_hits.read_hits(repo, org, ns, input.page)
            if hits is None:
                search_pages.note_page_expired(task_hits.OP)
                return CodeContextPackOutput(
                    context="",
                    tokens_used=0,
                    source="task",
                    trace_run_id=_trace(route="pack_page_expired", ids=[], tokens=0),
                )
            replay = "_page"
        else:
            hits = await _task_hits(org, ns, input)
            searched = task_hits.Searched(org, ns, hits)
        if hits:
            with code_span("context_pack.task_build"):
                text, named = await build_task_pack(
                    repo, org, ns, task=input.task, hits=hits, token_budget=input.token_budget
                )
            tokens = estimate_tokens(text)
            out = CodeContextPackOutput(
                context=text,
                tokens_used=tokens,
                source="task",
                merge_commit_sha="",
                trace_run_id=_trace(route=f"pack_task{replay}", ids=named[:50], tokens=tokens),
            )
            out._paths = named
            out._searched = searched
            return out

    map_text = await _orientation_text(repo, org, ns, input.token_budget)
    tokens = estimate_tokens(map_text)
    out = CodeContextPackOutput(
        context=map_text,
        tokens_used=tokens,
        source="orientation",
        merge_commit_sha="",
        trace_run_id=_trace(
            route=f"pack_orientation{replay}", ids=["map"] if map_text else [], tokens=tokens
        ),
    )
    # A task whose search found nothing is answered the map: a cut parks the empty list,
    # so its replays serve the map with no search.
    out._searched = searched
    return out


async def _orientation_text(repo: CodeRepo, org: str, ns: str, token_budget: int) -> str:
    from server.code.app.index.packs import estimate_tokens, fit_pack_budget

    # Leave room for the revision. Clipping a full map again after adding
    # its header drops a second set of lines and repeats the cut notice.
    budget = token_budget
    if budget:
        budget = max(1, budget - estimate_tokens(f"Indexed commit {'0' * 40}\n"))
    with code_span("context_pack.orientation"):
        artifact = await _render_map(repo, org, ns, "", budget)
    text = artifact.text
    if artifact.commit_sha:
        text = f"Indexed commit {artifact.commit_sha}\n{text}"
    map_text = await _with_repo_docs(org, ns, text, token_budget)
    map_text, _ = fit_pack_budget(map_text, token_budget)
    return map_text


async def _task_hits(org: str, ns: str, input: CodeContextPackInput) -> list[dict[str, Any]]:
    """The hits of one code.search for the task, best first, which the briefing is built
    around; none when the search finds nothing in the index (the orientation map answers
    then)."""
    from server.code.app.search.handler import handle_code_search

    with code_span("context_pack.task_search"):
        found = await handle_code_search(
            CodeSearchInput(
                org=org,
                namespace=ns,
                query=input.task.strip(),
                top_k=12,
                bodies="none",
                consumer=input.consumer,
                agent=input.agent,
                user_id=input.user_id,
            )
        )
    return [r if isinstance(r, dict) else r.model_dump() for r in (found.results or [])]


async def _with_repo_docs(org: str, ns: str, text: str, token_budget: int) -> str:
    """Append repository document pointers within an optional total context cap."""
    from server.code.app.index.packs import estimate_tokens
    from server.knowledge.app.repo_docs import docs_section, list_repo_docs

    room = max(1, token_budget - estimate_tokens(text)) if token_budget else 0
    if room and room < 40:
        return text
    from server.knowledge.app import source_publication

    listing = await list_repo_docs(org, ns)
    section = docs_section(listing.namespace, listing.docs, room)
    if not section:
        return text
    joined = f"{text}\n\n{section}" if text else section
    # A notice for the remaining documents also takes space. Don't let a
    # final cut remove files from the map to make room for the notice.
    if token_budget and estimate_tokens(joined) > token_budget:
        return text
    source_publication.retain(listing.proof)
    return joined


async def handle_code_map(input: CodeMapInput) -> CodeMapOutput:
    from server.code.app.index.packs import estimate_tokens

    require_code_intel()
    started = time.monotonic()
    org, ns = resolve_code_identity(input.org, input.namespace)
    repo = CodeRepo()
    with code_span("map.render"):
        artifact = await _render_map(repo, org, ns, input.module_prefix, input.token_budget)
    text = artifact.text
    tokens = estimate_tokens(text)
    # the header line alone means no module cards matched the prefix
    entries = max(0, text.count("\n- **")) + text.count("\n- `")
    trace_run_id = new_trace_run_id()
    schedule_code_trace(
        org=org,
        ns=ns,
        op="code.map",
        query=input.module_prefix or "/",
        route="map_render",
        returned_ids=[input.module_prefix or "/"] if entries else [],
        returned_paths=[input.module_prefix] if input.module_prefix else [],
        returned_scores=[],
        top_k=1,
        tokens_returned=tokens,
        abstain=not entries,
        retrieval_risk="low" if entries else "abstain",
        embedding_model="",
        started_monotonic=started,
        trace_run_id=trace_run_id,
        consumer=input.consumer,
        agent=input.agent,
        user_id=input.user_id,
    )
    set_code_span_attributes(
        route="map_render",
        results=entries,
        tokens_returned=tokens,
        abstain=not entries,
        consumer=input.consumer,
    )
    return CodeMapOutput(
        map=text,
        tokens_used=tokens,
        commit_sha=artifact.commit_sha,
        trace_run_id=trace_run_id,
    )


async def _render_map(
    repo: CodeRepo, org: str, ns: str, module_prefix: str, token_budget: int
) -> _MapArtifact:
    set_query_tag(current_query_tag() or "code.map")
    key = (org, ns, module_prefix, token_budget)
    head = await indexed_head(repo, org, ns)
    if (cached := _MAP_CACHE.get((*key, kept_under(org, ns, head)))) is not None:
        return cached

    async def build(at: str) -> _MapArtifact:
        text = await _build_map_text(repo, org, ns, module_prefix, token_budget)
        return _MapArtifact(text=text, commit_sha=at)

    artifact, head, kept = await at_stable_head(
        repo, org, ns, build, what="rendering the map", head=head
    )
    if kept:  # a map a read left smaller is served, not kept
        _MAP_CACHE.put((*key, kept_under(org, ns, head)), artifact)
    return artifact


async def _build_map_text(
    repo: CodeRepo, org: str, ns: str, module_prefix: str, token_budget: int
) -> str:

    from server.code.app import fan_in as code_fan_in
    from server.code.app.index.packs import estimate_tokens, fit_pack_budget
    from server.embedding.embedder import get_embedder

    model = ""
    try:
        model = get_embedder().model_name
    except Exception as exc:  # noqa: BLE001 — summaries read with no model
        degradations.partial("code_index", "map_summaries_dropped", exc)
    rows = await repo.top_summaries(org, ns, model, module_prefix=module_prefix, limit=60)
    callers, cards = await _call_graph_hubs(repo, org, ns, model, module_prefix)
    lines = ["# Repo map (include-graph and call-graph hubs; per-merge fresh)"]
    if not module_prefix and model and not rows and not callers:
        from server.code.app.orientation import reading_list

        try:
            room = max(1, token_budget - estimate_tokens(lines[0] + "\n")) if token_budget else 0
            lines.extend(await reading_list(repo, org, ns, model, room))
        except Exception as exc:  # noqa: BLE001 — weekly symbol stats can still answer
            degradations.partial("code_index", "entry_modules_dropped", exc)
    entries = blend_map_entries(rows, callers, cards)
    for entry in entries:
        lines.append(entry)
        text = "\n".join(lines)
        if token_budget and estimate_tokens(text) > token_budget:
            lines.pop()
            break
    # Most-called symbols under the prefix: a symbol-level section from the weekly stats, tests
    # excluded.
    try:
        hubs = await code_fan_in.top_under(repo, org, ns, module_prefix, limit=10)
    except Exception as e:  # noqa: BLE001 — the file cards stand alone
        degradations.partial("code_index", "most_called_dropped", e)
        hubs = []
    if hubs:
        from server.code.domain.package_tour import CALL_NOTE

        # An empty weekly section must not trim a complete package example.
        keep_tour = len(lines) > 2 and lines[2] == CALL_NOTE
        start = len(lines)
        head = "## Most-called symbols" + (f" under {module_prefix}" if module_prefix else "")
        lines.extend(["", head + " (non-test call sites; weekly)"])
        for h in hubs:
            lines.append(
                f"- `{h['qualified_name']}` — {int(h['fan_in_nontest'])} call sites in "
                f"{int(h['caller_files'])} files ({h['path']})"
            )
            if token_budget and estimate_tokens("\n".join(lines)) > token_budget:
                lines.pop()
                if keep_tour and len(lines) == start + 2:
                    del lines[start:]
                break
    text, cut = fit_pack_budget("\n".join(lines), token_budget)
    end = 1 + len(entries)
    if (
        model
        and not module_prefix
        and entries
        and not cut
        and lines[1:end] == entries
        and degradations.keepable()
    ):
        example = await _map_example(repo, org, ns, model, entries, rows, callers, cards)
        if example:
            return "\n".join([lines[0], *example, *lines[end:]])
    return text


async def _map_example(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    entries: list[str],
    rows: list[dict[str, Any]],
    callers: list[dict[str, Any]],
    cards: dict[str, str],
) -> list[str]:
    """Spend only the space saved by shorter count labels on an indexed example."""
    if any(str(r.get("summary") or "").strip() for r in rows) or any(
        s.strip() for s in cards.values()
    ):
        return []

    from server.code.app.orientation import reading_list
    from server.code.domain.orientation import ranked_entries
    from server.code.domain.units import reply_chars

    roots = ranked_entries(_include_hubs(rows, callers), callers)
    if not roots:
        return []
    compact = [
        "## Incoming includes and calling files",
        *blend_map_entries(rows, callers, cards, compact=True),
    ]
    original = "\n".join(entries)
    # Skip the graph read when there is little room even for the paths and test.
    labels = "\n".join(compact)
    savings = len(original) - len(labels)
    if savings < 160:
        return []
    try:
        room = min(savings - 1, reply_chars(original) - reply_chars(labels) - 2)
        example = await reading_list(repo, org, ns, model, max(1, room // 4), ranked=roots)
    except Exception as exc:  # noqa: BLE001 — the ranked files still answer
        degradations.partial("code_index", "entry_modules_dropped", exc)
        return []
    if not example or not degradations.keepable():
        return []
    combined = [*example, *compact]
    text = "\n".join(combined)
    if len(text) > len(original) or reply_chars(text) > reply_chars(original):
        return []
    return combined


async def _call_graph_hubs(
    repo: CodeRepo, org: str, ns: str, model: str, module_prefix: str
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The files most other files call into, with their
    cards. Fail-soft: the include-graph map stands alone."""
    try:
        callers = await repo.top_files_by_callers(org, ns, path_prefix=module_prefix, limit=20)
        paths = [str(r["path"]) for r in callers]
        cards = await repo.cards_for_paths(org, ns, model, paths) if paths else {}
    except Exception as e:  # the include-graph map is served without the call-graph hubs
        logger.info("code map: call-graph hubs unavailable for %s/%s", org, ns, exc_info=True)
        degradations.partial("code_index", "call_graph_hubs_dropped", e)
        return [], {}
    return callers, cards


def _include_hubs(
    rows: list[dict[str, Any]], callers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not callers:
        return rows
    return [
        r for r in rows if float(r.get("pagerank") or 0.0) > 0.0 or int(r.get("in_degree") or 0) > 0
    ]


def blend_map_entries(
    pagerank_rows: list[dict[str, Any]],
    caller_rows: list[dict[str, Any]],
    cards: dict[str, str],
    *,
    compact: bool = False,
) -> list[str]:
    """The map's file lines, alternating the include graph's hubs (pagerank) with the call
    graph's (files called from the most other files). A language whose imports the include
    graph does not carry — a Python tree scores pagerank 0 on every file — still gets a map
    instead of losing it to the frontend's includes. A file on both lists shows once, first
    where it ranks higher; a pagerank-0 card is not an include hub."""
    from server.code.domain.draft_doc import code

    by_include = [
        (
            str(r["scope_path"]),
            int(r.get("in_degree") or 0),
            str(r.get("summary") or "").strip(),
        )
        for r in _include_hubs(pagerank_rows, caller_rows)
    ]
    by_calls = [
        (
            str(r["path"]),
            int(r.get("callers") or 0),
            cards.get(str(r["path"]), "").strip(),
        )
        for r in caller_rows
    ]
    out: list[str] = []
    seen: set[str] = set()
    for i in range(max(len(by_include), len(by_calls))):
        for lane in (by_include, by_calls):
            if i >= len(lane) or lane[i][0] in seen:
                continue
            path, count, summary = lane[i]
            seen.add(path)
            if compact and not summary:
                noun = "include" if lane is by_include else "caller"
                out.append(f"- {code(path)} {count} {noun}{'' if count == 1 else 's'}")
                continue
            why = f"(included by {count})" if lane is by_include else f"(called from {count} files)"
            out.append(f"- **{path}** {why}" + (f" — {summary}" if summary else ""))
    return out


async def handle_code_context_packs(input: CodeContextPacksInput) -> CodeContextPacksOutput:
    """List the stored per-PR context packs of a repository, optionally for one PR."""
    require_code_intel()
    org, ns = resolve_code_identity(input.org, input.namespace)
    rows, total = await CodeRepo().list_context_packs(
        org,
        ns,
        limit=input.limit,
        offset=input.offset,
        pr_number=input.pr_number,
    )
    set_code_span_attributes(results=total, consumer=input.consumer)
    return CodeContextPacksOutput(
        rows=[
            CodeContextPackRow(
                pr_number=int(r["pr_number"]),
                merge_commit_sha=_s(r.get("merge_commit_sha")),
                pack_tokens=int(r.get("pack_tokens") or 0),
                created_at=str(r.get("created_at") or ""),
                title=str(r.get("title") or ""),
                author=str(r.get("author") or ""),
                merged_at=_ts_or_empty(r.get("merged_at")),
            )
            for r in rows
        ],
        total=total,
    )
