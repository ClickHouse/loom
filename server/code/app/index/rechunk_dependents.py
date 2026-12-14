"""Durable dependency repair after an extractor's definition walk."""

from __future__ import annotations

import bisect
import json
import math
import time
from hashlib import sha256
from typing import Any

from server.code.app.index import rechunk_inputs
from server.core.ch import sequential_reads

KEY = "extractor_dependents"


def read(state: Any, key: str = KEY) -> dict[str, Any]:
    row = state.get(key) or {}
    try:
        detail = json.loads(str(row.get("detail") or "{}"))
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def pending(state: Any) -> bool:
    """A legacy completion cannot settle the separate dependency obligation."""
    if KEY not in state:
        return read(state, "extractor_stamp").get("completed") is True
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


def input_revision(
    hashes: dict[str, str], blobs: dict[str, str], paths: set[str], membership: bool
) -> str:
    snapshot = {
        "paths": [(p, hashes.get(p), blobs.get(p)) for p in sorted(paths)],
        "membership": sorted(hashes) if membership else None,
    }
    return sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


async def input_blobs(cfg: Any, head: str, paths: set[str]) -> dict[str, str]:
    from server.code.app.index.gitrepo import blob_ids_at

    if not paths or not getattr(cfg, "git_dir", "") or not head:
        return {}
    return (await blob_ids_at(cfg.git_dir, (head,), paths))[head]


async def sampled_blobs(
    cfg: Any, head: str, paths: set[str], detail: dict[str, Any]
) -> dict[str, str]:
    """Reuse verified presence or absence only at the same immutable Git pin."""
    if not getattr(cfg, "git_dir", "") or not head:
        detail.pop("input_blobs", None)
        return {}
    cached = detail.get("input_blobs") if detail.get("input_head") == head else {}
    cached = cached if isinstance(cached, dict) else {}
    missing = paths - cached.keys()
    found = await input_blobs(cfg, head, missing)
    # blob_ids_at verifies a complete response before omitted paths mean absence.
    sampled = {p: cached[p] if p in cached else found.get(p) for p in sorted(paths)}
    detail["input_blobs"] = sampled
    return {p: oid for p, oid in sampled.items() if oid is not None}


def clear_inputs(detail: dict[str, Any]) -> None:
    detail.update(through="", input_paths=[], git_input_paths=[], input_membership=False)
    detail.pop("input_revision", None)
    detail.pop("input_head", None)
    detail.pop("input_blobs", None)


def rewind_definitions(detail: dict[str, Any], paths: list[str], versions: dict[str, int]) -> bool:
    """An old writer can replace a healed file without changing its content hash."""
    recorded = detail.get("definition_versions")
    if not isinstance(recorded, dict):
        return False
    through = str(detail.get("definition_through") or "")
    checked = (
        paths
        if detail.get("phase") == "edges" or detail.get("completed")
        else [path for path in paths if path <= through]
    )
    changed = next((path for path in checked if recorded.get(path) != versions.get(path)), None)
    if changed is None:
        return False
    _rewind_to(detail, paths, changed)
    return True


def _rewind_to(detail: dict[str, Any], paths: list[str], changed: str) -> None:
    origins = detail.get("definition_origins", {})
    # Descending winners include collisions exposed by an earlier rewind.
    outputs = detail.get("definition_outputs", {})
    for key, output in sorted(outputs.items(), key=lambda item: item[1][0], reverse=True):
        if output[0] >= changed and key in origins:
            changed = min(changed, origins[key])
    position = bisect.bisect_left(paths, changed)
    through = paths[position - 1] if position else ""
    detail["definition_versions"] = {
        p: v for p, v in detail.get("definition_versions", {}).items() if p <= through
    }
    if "definition_outputs" in detail:
        detail["definition_outputs"] = {
            k: v for k, v in detail["definition_outputs"].items() if v[0] <= through
        }
        detail["definition_origins"] = {k: p for k, p in origins.items() if p <= through}
    detail["definition_through"] = through
    clear_inputs(detail)
    detail.update(phase="definitions", completed=False, hierarchy_dirty=False)


async def validate_definitions(
    repo: Any,
    cfg: Any,
    detail: dict[str, Any],
    *,
    force: bool = False,
    symbol_paths: list[str] | None = None,
) -> bool:
    from server.code.app.index.ingest_pass import _scope_paths
    from server.settings import settings

    if "definition_versions" not in detail:
        return False
    versions = await repo.live_file_publications(cfg.org, cfg.namespace)
    paths = _scope_paths(sorted(versions), frozenset(detail.get("definition_languages") or ()))
    if rewind_definitions(detail, paths, versions):
        return True
    if "definition_outputs" not in detail:
        return False
    hint = await repo.symbol_corpus_revision(cfg.org, cfg.namespace)
    now = time.time()
    if (
        not force
        and symbol_paths is None
        and hint == detail.get("definition_symbol_corpus_revision")
        and 0
        <= now - float(detail.get("definition_symbol_checked_at") or 0)
        < settings.code_reconcile_interval_seconds
    ):
        return False
    selected = symbol_paths if symbol_paths is not None else list(detail["definition_versions"])
    selected_set = set(selected)
    expected = {k: v for k, v in detail["definition_outputs"].items() if v[0] in selected_set}
    actual = await repo.live_definition_outputs(cfg.org, cfg.namespace, selected, list(expected))
    changed = next(
        (
            (actual.get(key) or expected[key])[0]
            for key in sorted(expected.keys() | actual.keys())
            if (expected.get(key) or [])[:2] != (actual.get(key) or [])[:2]
            and (actual.get(key) or expected[key])[0] in selected_set
        ),
        None,
    )
    if changed is not None:
        _rewind_to(detail, paths, changed)
        return True
    if hint != await repo.symbol_corpus_revision(cfg.org, cfg.namespace):
        raise RuntimeError("definition publications changed during validation")
    if symbol_paths is None:
        detail.update(definition_symbol_corpus_revision=hint, definition_symbol_checked_at=now)
    return False


async def validated_symbols(
    repo: Any, cfg: Any, detail: dict[str, Any], *, force: bool = False
) -> dict[str, Any]:
    """Return a validated tuple without changing the caller's comparison baseline."""
    from server.settings import settings

    before = await repo.symbol_corpus_revision(cfg.org, cfg.namespace)
    if getattr(repo, "unwritten", None):
        raise RuntimeError("dependency symbol writes remain unwritten")
    now = time.time()
    if not math.isfinite(now):
        raise RuntimeError("symbol validation clock unavailable")
    checked = detail.get("symbol_checked_at")
    valid = (
        isinstance(detail.get("symbol_revision"), str)
        and bool(detail["symbol_revision"])
        and type(detail.get("symbol_corpus_revision")) is int
        and detail["symbol_corpus_revision"] >= 0
        and isinstance(checked, (int, float))
        and not isinstance(checked, bool)
        and math.isfinite(checked)
        and 0 <= now - checked < settings.code_reconcile_interval_seconds
    )
    if not force and valid and before == detail["symbol_corpus_revision"]:
        return {
            key: detail[key]
            for key in ("symbol_revision", "symbol_corpus_revision", "symbol_checked_at")
        }
    digest = await repo.symbol_resolution_revision(cfg.org, cfg.namespace)
    if not isinstance(digest, str) or not digest:
        raise RuntimeError("symbol resolution revision unavailable")
    after = await repo.symbol_corpus_revision(cfg.org, cfg.namespace)
    if getattr(repo, "unwritten", None):
        raise RuntimeError("dependency symbol writes remain unwritten")
    if before != after:
        raise RuntimeError("symbol publications changed during validation")
    return {
        "symbol_revision": digest,
        "symbol_corpus_revision": before,
        "symbol_checked_at": now,
    }


async def refresh_completed(
    repo: Any, cfg: Any, state: Any, detail: dict[str, Any], head: str = ""
) -> None:
    with sequential_reads():
        await _refresh_completed(repo, cfg, state, detail, head)


async def _refresh_completed(
    repo: Any, cfg: Any, state: Any, detail: dict[str, Any], head: str
) -> None:
    from server.settings import settings

    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    symbol_inputs = await validated_symbols(repo, cfg, detail)
    checked_at = time.time()
    due = checked_at - float(detail.get("corpus_checked_at") or 0) >= (
        settings.code_reconcile_interval_seconds
    )
    selected = set(detail.get("input_paths", [])) | set(detail.get("git_input_paths", []))
    changed_head = bool(selected and head != detail.get("input_head"))
    if (
        not pending(state)
        and detail.get("corpus_revision") == corpus
        and "hierarchy_revision" in detail
        and all(detail.get(key) == value for key, value in symbol_inputs.items())
        and not due
        and not changed_head
    ):
        return
    symbols = symbol_inputs["symbol_revision"]
    hierarchy = await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    files = file_revision(hashes)
    blobs = await sampled_blobs(cfg, head, selected, detail)
    if await validate_definitions(repo, cfg, detail):
        await write(repo, cfg, detail)
        return
    if (
        pending(state)
        or detail.get("file_revision") != files
        or detail.get("symbol_revision") != symbols
        or detail.get("hierarchy_revision") != hierarchy
        or (due and "input_revision" not in detail)
        or (
            "input_revision" in detail
            and detail["input_revision"]
            != input_revision(hashes, blobs, selected, bool(detail.get("input_membership")))
        )
    ):
        clear_inputs(detail)
        detail.update(phase="edges", completed=False, hierarchy_dirty=False)
    elif "input_revision" in detail:
        detail["input_head"] = head
    detail.update(corpus_revision=corpus, corpus_checked_at=checked_at, **symbol_inputs)
    detail["hierarchy_revision"] = hierarchy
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
    head: str = "",
) -> dict[str, Any]:
    detail = read(state)
    legacy_target = str(legacy.get("target") or "")
    foreign_heal = detail.get("phase") == "edges" and action == "heal" and legacy_target != current
    if detail.get("target") == current and not (
        foreign_heal or (detail.get("completed") and action == "heal" and "symbol" in stages)
    ):
        if detail.get("completed"):
            await refresh_completed(repo, cfg, state, detail, head)
        return detail
    # A legacy completion or a receipt for another target still owes the edge walk.
    if action == "converged" and (detail or pending(state)):
        clear_inputs(detail)
        detail.update(target=current, phase="edges", completed=False)
        await write(repo, cfg, detail)
        return detail
    if action == "heal" and ("symbol" in stages or detail or pending(state)):
        detail = {
            "target": current,
            "phase": "definitions",
            "through": "",
        }
        await write(repo, cfg, detail)  # before any definition can change
        return detail
    return {}


async def _checkpoint(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
) -> tuple[dict[str, str], str, str]:
    state = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    revision = name_revision(state)
    symbol_inputs = await validated_symbols(repo, cfg, detail)
    symbols = symbol_inputs["symbol_revision"]
    hierarchy = await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)
    # The final definition page may have changed file rows after the caller's read.
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    checked_at = time.time()
    hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    selected = set(detail.get("input_paths", [])) | set(detail.get("git_input_paths", []))
    blobs = await sampled_blobs(cfg, head, selected, detail)
    files = file_revision(hashes)
    through = str(detail.get("through") or "")
    if (
        detail.get("name_revision") != revision
        or detail.get("symbol_revision") != symbols
        or (through and detail.get("prefix_revision") != prefix_revision(hashes, through))
        or "input_revision" not in detail
        or detail["input_revision"]
        != input_revision(hashes, blobs, selected, bool(detail.get("input_membership")))
    ):
        clear_inputs(detail)
        detail["hierarchy_dirty"] = False
        selected = set()
        through = ""
    if through and detail.get("hierarchy_revision") != hierarchy:
        detail["hierarchy_dirty"] = True
    detail.update(
        file_revision=files,
        name_revision=revision,
        **symbol_inputs,
        hierarchy_revision=hierarchy,
        through=through,
        prefix_revision=prefix_revision(hashes, through),
        input_paths=detail.get("input_paths", []),
        git_input_paths=detail.get("git_input_paths", []),
        input_membership=bool(detail.get("input_membership")),
        input_revision=input_revision(
            hashes, blobs, selected, bool(detail.get("input_membership"))
        ),
        input_head=head,
    )
    detail["head"] = head
    detail["phase"] = "edges"
    detail.update(corpus_revision=corpus, corpus_checked_at=checked_at)
    await write(repo, cfg, detail)
    return hashes, revision, symbols


async def repair(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    result: Any,
    budget: Any,
) -> bool:
    """Advance the contiguous completed prefix after its buffered writes flush."""
    with sequential_reads():
        return await _repair_page(repo, cfg, head, detail, result, budget)


async def _repair_page(
    repo: Any,
    cfg: Any,
    head: str,
    detail: dict[str, Any],
    result: Any,
    budget: Any,
) -> bool:
    from server.settings import settings

    hashes, revision, symbols = await _checkpoint(repo, cfg, head, detail)
    symbol_publications = detail["symbol_corpus_revision"]
    paths = sorted(hashes)
    through = str(detail["through"])
    cursor = bisect.bisect_right(paths, through) if through else 0
    batch = paths[cursor : cursor + settings.code_extractor_rechunk_per_pass]
    result.files_planned += len(batch)
    repaired, inputs = await _reextract_batch(repo, cfg, head, batch, budget)
    result.dependents_reingested += repaired.reingested
    result.files_done += repaired.reingested + repaired.skipped
    if repaired.errors:
        raise RuntimeError(f"dependency repair failed for {repaired.errors} files")
    retry_paths = set(repaired.retry_paths)
    completed = next((i for i, path in enumerate(batch) if path in retry_paths), len(batch))
    candidate = batch[completed - 1] if completed else through
    # A definition can disappear during resolution and be restored before validation.
    after = await repo.all_state_for_repair(cfg.org, cfg.namespace)
    after_hierarchy = await repo.hierarchy_resolution_revision(cfg.org, cfg.namespace)
    corpus = await repo.file_corpus_revision(cfg.org, cfg.namespace)
    checked_at = time.time()
    after_hashes = await repo.live_file_hashes(cfg.org, cfg.namespace)
    # Deleting a suffix can make this the final page while its work is running.
    finished = not any(path > candidate for path in after_hashes)
    symbol_inputs = await validated_symbols(repo, cfg, detail, force=finished)
    after_symbols = symbol_inputs["symbol_revision"]
    text_paths = set(detail["input_paths"]) | inputs.text_paths
    git_paths = set(detail["git_input_paths"]) | inputs.git_paths | set(batch[:completed])
    selected = text_paths | git_paths
    membership = detail["input_membership"] or inputs.membership
    blobs = await sampled_blobs(cfg, head, selected, detail)
    inputs_before = input_revision(hashes, blobs, selected, membership)
    prefix = prefix_revision(hashes, candidate)
    if await validate_definitions(repo, cfg, detail, force=finished):
        await write(repo, cfg, detail)
        return False
    if (
        name_revision(after) != revision
        or after_symbols != symbols
        or symbol_inputs["symbol_corpus_revision"] != symbol_publications
        or prefix_revision(after_hashes, candidate) != prefix
        or input_revision(after_hashes, blobs, selected, membership) != inputs_before
    ):
        clear_inputs(detail)
        detail["completed"] = False
        if (
            after_symbols != symbols
            or symbol_inputs["symbol_corpus_revision"] != symbol_publications
        ):
            # Replay validates definitions again before resolving the first caller.
            detail.pop("symbol_checked_at", None)
        await write(repo, cfg, detail)
        return False
    detail.update(
        **symbol_inputs,
        corpus_revision=corpus,
        corpus_checked_at=checked_at,
        file_revision=file_revision(after_hashes),
        through=candidate,
        prefix_revision=prefix,
        input_paths=sorted(text_paths),
        git_input_paths=sorted(git_paths),
        input_membership=membership,
        input_revision=inputs_before,
        input_head=head,
        hierarchy_revision=after_hierarchy,
        hierarchy_dirty=(
            bool(detail.get("hierarchy_dirty")) or after_hierarchy != detail["hierarchy_revision"]
        ),
    )
    replay = finished and detail["hierarchy_dirty"]
    if replay:
        # Finish repairing bases before replaying callers, so small pages reach every base.
        clear_inputs(detail)
        detail["hierarchy_dirty"] = False
    await write(repo, cfg, detail)
    if repaired.retry_paths:
        result.cut(f"{cfg.namespace}:rechunk-dependents@{cursor + completed}/{len(paths)}", cfg=cfg)
        return False
    return finished and not replay


async def _reextract_batch(
    repo: Any, cfg: Any, head: str, batch: list[str], budget: Any
) -> tuple[Any, rechunk_inputs.Inputs]:
    from server.code.app.index.denylist import load_denylist
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.gitrepo import file_at
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.embedding.embedder import get_embedder

    forget_index_reads()  # definitions may have been repaired by another process
    with rechunk_inputs.capture() as inputs:
        repaired = await reextract_paths(
            rechunk_inputs.MembershipRepo(repo),
            cfg.org,
            cfg.namespace,
            batch,
            commit_sha=head,
            git_dir=cfg.git_dir,
            show_file=file_at,
            ingest_file=ingest_file,
            embedding_model=get_embedder().model_name,
            denylist=await load_denylist(cfg, head, file_at),
            stop_after=budget.stop_after if budget is not None else None,
        )
    return repaired, inputs
