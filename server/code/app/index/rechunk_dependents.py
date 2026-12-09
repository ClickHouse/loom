"""Durable dependency repair after an extractor's definition walk."""

from __future__ import annotations

import bisect
import json
import time
from hashlib import sha256
from typing import Any

KEY = "extractor_dependents"


def read(state: Any) -> dict[str, Any]:
    row = state.get(KEY) or {}
    try:
        detail = json.loads(str(row.get("detail") or "{}"))
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def pending(state: Any) -> bool:
    """A legacy completion cannot settle the separate dependency obligation."""
    if KEY not in state:
        return False
    detail = read(state)
    return not (
        detail.get("target")
        and detail.get("completed") is True
        and (state[KEY].get("value") or "") == detail["target"]
        and detail.get("name_revision") == name_revision(state)
    )


async def write(repo: Any, cfg: Any, detail: dict[str, Any]) -> None:
    await repo.set_state(
        cfg.org, cfg.namespace, KEY, str(detail["target"]), detail=json.dumps(detail)
    )


def name_revision(state: Any) -> str:
    """Definition repairs can change resolution without changing indexed file content."""
    row = state.get("name_table") or {}
    return json.dumps(dict(row), sort_keys=True, default=str)


def file_revision(hashes: dict[str, str]) -> str:
    """The indexed corpus, independent of commits that leave its content unchanged."""
    return sha256(json.dumps(sorted(hashes.items())).encode()).hexdigest()


def prefix_revision(hashes: dict[str, str], through: str) -> str:
    return file_revision({p: h for p, h in hashes.items() if p <= through})


async def refresh_completed(repo: Any, cfg: Any, state: Any, detail: dict[str, Any]) -> None:
    from server.settings import settings

    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    checked_at = time.time()
    due = checked_at - float(detail.get("corpus_checked_at") or 0) >= (
        settings.code_reconcile_interval_seconds
    )
    if not pending(state) and detail.get("corpus_revision") == corpus and not due:
        return
    symbols = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    files = file_revision(await repo.live_file_hashes(cfg.org, cfg.namespace))
    if (
        pending(state)
        or detail.get("file_revision") != files
        or detail.get("symbol_revision", symbols) != symbols
    ):
        detail.update(phase="edges", through="", completed=False)
    detail.update(corpus_revision=corpus, corpus_checked_at=checked_at, symbol_revision=symbols)
    await write(repo, cfg, detail)


async def prepare(
    repo: Any,
    cfg: Any,
    state: Any,
    *,
    current: str,
    action: str,
    stages: frozenset[str],
    legacy: dict[str, Any],
) -> dict[str, Any]:
    detail = read(state)
    legacy_target = str(legacy.get("target") or "")
    foreign_heal = detail.get("phase") == "edges" and action == "heal" and legacy_target != current
    if detail.get("target") == current and not (
        foreign_heal or (detail.get("completed") and action == "heal" and "symbol" in stages)
    ):
        if detail.get("completed"):
            await refresh_completed(repo, cfg, state, detail)
        return detail
    # Completed symbol walks from builds without this row still owe an edge walk.
    historical = action == "converged" and legacy.get("completed") and not detail
    if action == "converged" and pending(state):
        detail.update(target=current, phase="edges", through="", completed=False)
        await write(repo, cfg, detail)
        return detail
    if (action == "heal" and ("symbol" in stages or pending(state))) or historical:
        detail = {
            "target": current,
            "phase": "edges" if historical else "definitions",
            "through": "",
        }
        await write(repo, cfg, detail)  # before any definition can change
        return detail
    return {}


async def repair(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    result: Any,
    budget: Any,
) -> bool:
    """Advance the contiguous completed prefix after its buffered writes flush."""
    from server.code.app.index.denylist import load_denylist
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.gitrepo import show_file
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    state = await repo.all_state(cfg.org, cfg.namespace)
    revision = name_revision(state)
    symbols = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    # The final definition page may have changed file rows after the caller's read.
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    checked_at = time.time()
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    files = file_revision(hashes)
    paths = sorted(hashes)
    through = str(detail.get("through") or "")
    if (
        detail.get("name_revision") != revision
        or detail.get("symbol_revision") != symbols
        or (through and detail.get("prefix_revision") != prefix_revision(hashes, through))
    ):
        through = ""
    detail.update(
        file_revision=files,
        name_revision=revision,
        symbol_revision=symbols,
        through=through,
        prefix_revision=prefix_revision(hashes, through),
    )
    detail["head"] = head
    detail["phase"] = "edges"
    detail.update(corpus_revision=corpus, corpus_checked_at=checked_at)
    await write(repo, cfg, detail)
    cursor = bisect.bisect_right(paths, through) if through else 0
    batch = paths[cursor : cursor + settings.code_extractor_rechunk_per_pass]
    forget_index_reads()  # definitions may have been repaired by another process
    result.files_planned += len(batch)
    repaired = await reextract_paths(
        repo,
        cfg.org,
        cfg.namespace,
        batch,
        commit_sha=head,
        git_dir=cfg.git_dir,
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model=get_embedder().model_name,
        denylist=await load_denylist(cfg, head, show_file),
        stop_after=budget.stop_after if budget is not None else None,
    )
    result.dependents_reingested += repaired.reingested
    result.files_done += repaired.reingested + repaired.skipped
    if repaired.errors:
        raise RuntimeError(f"dependency repair failed for {repaired.errors} files")
    retry_paths = set(repaired.retry_paths)
    completed = next((i for i, path in enumerate(batch) if path in retry_paths), len(batch))
    candidate = batch[completed - 1] if completed else through
    # Only changed resolution inputs or covered paths invalidate durable work.
    after = await repo.all_state(cfg.org, cfg.namespace)
    after_symbols = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    checked_at = time.time()
    after_hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    prefix = prefix_revision(hashes, candidate)
    if (
        name_revision(after) != revision
        or after_symbols != symbols
        or prefix_revision(after_hashes, candidate) != prefix
    ):
        detail["through"] = ""
        await write(repo, cfg, detail)
        return False
    detail.update(
        corpus_revision=corpus,
        corpus_checked_at=checked_at,
        file_revision=file_revision(after_hashes),
        through=candidate,
        prefix_revision=prefix,
    )
    await write(repo, cfg, detail)
    if repaired.retry_paths:
        result.cut(f"{cfg.namespace}:rechunk-dependents@{cursor + completed}/{len(paths)}", cfg=cfg)
        return False
    return not any(path > candidate for path in after_hashes)
