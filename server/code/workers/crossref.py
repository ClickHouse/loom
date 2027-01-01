"""SQL <-> C++ crossref for each C++ entry whose `git_head` moved since its last
run: `code_test_map` rows linking test queries to the files that register the
functions and settings they use. Reads the parser tier's chunks only, so it needs
no checkout and no indexer binary."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from server.code.app.index.bootstrap import CURSOR_KEY
from server.code.app.index.pass_stream import SLICE_KEY
from server.code.domain.index.state import SHIPMENT_KEY, SHIPMENT_UNFINISHED_KEY
from server.core import org_registry
from server.core.ch import sequential_reads
from server.workers import pass_context
from server.workers.status import log_pass_errors, record_pass

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_crossref")

WATERMARK = "crossref_commit"


def _settled(rows: Mapping[str, str], *, external: bool) -> tuple[str, str] | None:
    """The head the entry's rows are at and the shipment it applied last. None while they are
    of two commits: a shipment not applied to its end, a commit written on top of the head
    (its slice cursor names that base), or a backfill that has not ended."""
    head = rows.get("git_head", "")
    base, dots, _ = rows.get(SLICE_KEY, "").partition("..")
    if external:
        busy = bool(rows.get(SHIPMENT_UNFINISHED_KEY))
    else:
        busy = bool(rows.get(CURSOR_KEY)) or (bool(dots) and base == head)
    return None if busy or not head else (head, rows.get(SHIPMENT_KEY, ""))


@dataclass
class CodeCrossrefResult:
    repos_checked: int = 0
    passes_run: int = 0
    rows_written: int = 0
    errors: list[str] = field(default_factory=list)


async def _run_entry(repo: CodeRepo, cfg: RepoConfig, result: CodeCrossrefResult) -> None:
    from server.code.app.index.producer_inference import HEAD_KEYS, worker_owns
    from server.code.domain.extract.crossref import run_crossref_pass
    from server.code.domain.index.repos import externally_indexed
    from server.embedding.embedder import served_model_label
    from server.settings import settings

    org, ns, external = cfg.org, cfg.namespace, externally_indexed(cfg)
    keys = [*HEAD_KEYS, WATERMARK, SLICE_KEY, CURSOR_KEY, SHIPMENT_KEY, SHIPMENT_UNFINISHED_KEY]
    # one read: the head, the tree published with it and the watermark, so the tier is
    # judged on the head the pass records; a failed read fails this entry
    rows = await repo.get_states(org, ns, keys)
    if not await worker_owns(repo, cfg, "clang", at_head=True, rows=rows):
        return
    result.repos_checked += 1
    pass_context.set_namespace(ns)
    pass_context.check_stop()
    at = _settled(rows, external=external)
    if at is None or at[0] == rows.get(WATERMARK, ""):
        return  # nothing new, or rows of two commits: a later pass runs

    async def still() -> bool:
        return _settled(await repo.get_states(org, ns, keys), external=external) == at

    model = served_model_label(settings.embedding_model)
    res = await run_crossref_pass(repo, org, ns, model, still=still)
    if res.moved:
        return
    await repo.set_state(org, ns, WATERMARK, at[0])
    result.passes_run += 1
    result.rows_written += res.rows_written


async def run_pass() -> CodeCrossrefResult:
    from server.code.domain.index.repos import configured_repos
    from server.code.store.index import CodeRepo

    result = CodeCrossrefResult()
    with record_pass("code_crossref") as rec:
        repo = CodeRepo()
        refused = await org_registry.work_refused()
        for cfg in org_registry.taken(configured_repos(), refused, lambda c: c.org):
            try:
                # sequential: another process writes the rows and the marks they are judged by
                with sequential_reads():
                    await _run_entry(repo, cfg, result)
            except Exception as e:
                logger.exception("code_crossref: %s failed", cfg.namespace)
                result.errors.append(f"{cfg.namespace}: {type(e).__name__}: {e}")
                pass_context.note_failure(e, cfg.namespace)
        log_pass_errors(logger, "code_crossref", result.errors)
        rec.outcome = {
            "repos_checked": result.repos_checked,
            "passes_run": result.passes_run,
            "rows_written": result.rows_written,
            "errors": len(result.errors),
        }
    return result
