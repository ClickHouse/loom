"""The fill step of the ingest pass: the registration facts of the files that were indexed
before this build could read them, or under rules of a lower `FACTS_VERSION`.

A file's facts follow from its bytes, so they are read from the mirror by the blob its
`code_files` row names, and nothing else of the file is indexed again. Each file leaves its
`file` row, so a pass that was cut continues from those rows. One whose blob the mirror
lacks, or whose parse or extraction fails, leaves it with the version `UNREAD`: it is tried
again after a day, not in every pass until the step ends."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from server.code.app.index import orphans
from server.code.app.index.gitrepo import read_blobs
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.ingest_reconcile import read_registrations, registration_rows
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.domain.extract.registrations import (
    FACT_LANGS,
    FACTS_VERSION,
    MAX_SOURCE_BYTES,
    UNREAD,
    Registration,
)
from server.core.ch import query_tag
from server.core.errors import caller_text
from server.settings import settings

logger = logging.getLogger("loom.workers.code_ingest")

# When every file's facts were last found read: `<FACTS_VERSION>:<epoch seconds>`.
STATE_KEY = "registrations_filled"
_BATCH = 100  # not a setting: files one statement reads
_FILES_PER_PASS = 2_000  # not a setting: the pass budget is the operator's bound of the step
# not a setting: seconds between two looks at a filled namespace, and between two tries of a
# file that could not be read
_LOOK_EVERY_S = 24 * 3600
# not a setting: seconds a path's rows are kept without a file row, which the ingest writes last
_ORPHAN_GRACE_S = 3600


def _due(filled: str) -> bool:
    """Whether a look is owed: none ran under these rules or a later build's in a day."""
    version, _, at = filled.partition(":")
    return not (
        version.isdigit()
        and at.isdigit()
        and int(version) >= FACTS_VERSION
        and time.time() - int(at) < _LOOK_EVERY_S
    )


async def fill_registrations(
    repo: Any, cfg: Any, result: CodeIngestResult, *, budget: PassBudget | None = None
) -> None:
    """Read the facts of at most `_FILES_PER_PASS` files whose `file` row is missing, of
    another blob or of a lower `FACTS_VERSION`, then, once none is left, tombstone the
    rows of paths the index no longer holds. A spent budget ends the step without cutting
    the walk: nothing the pass owes waits for it. A failure is recorded and the next pass
    tries again."""
    if not settings.code_registration_facts:
        return
    org, ns = cfg.org, cfg.namespace
    try:
        with query_tag("code_ingest.registrations"):
            if not _due(await repo.get_state(org, ns, STATE_KEY)):
                return
            after = ""
            for _ in range(_FILES_PER_PASS // _BATCH):
                if budget is not None and budget.exhausted():
                    return
                files = await repo.files_without_registrations(
                    org, ns, FACT_LANGS, FACTS_VERSION, after, _BATCH, _LOOK_EVERY_S
                )
                if not files:
                    # the rows of paths without a live file row: a build that has no such
                    # table deleted the file, or the facts were off when it went
                    retired, done = await orphans.retire_orphan_rows(
                        repo,
                        org,
                        ns,
                        ("code_registrations",),
                        grace_s=_ORPHAN_GRACE_S,
                        limit=_FILES_PER_PASS,
                    )
                    if retired:
                        logger.info(
                            "code_ingest: %s: retired the registration facts of %d paths with "
                            "no file row",
                            cfg.label,
                            retired,
                        )
                    if done:
                        now = int(time.time())
                        await repo.set_state(org, ns, STATE_KEY, f"{FACTS_VERSION}:{now}")
                    return
                rows = await _rows_of(repo, cfg, files)
                await repo.insert_rows("code_registrations", rows)
                result.registration_files += len(files)
                result.registration_rows += len(rows)
                after = str(files[-1]["path"])
    except Exception as e:
        result.errors.append(f"{cfg.label}: registrations: {type(e).__name__}: {caller_text(e)}")
        logger.exception("code_ingest: registration facts failed for %s", cfg.label)


async def _rows_of(repo: Any, cfg: Any, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a batch of files writes, in one insert."""
    # a larger file is not asked for: the ingest reads none either, and its blob would end
    # the read of the ones after it
    cap = min(MAX_SOURCE_BYTES, settings.code_ingest_max_file_bytes or MAX_SOURCE_BYTES)
    wanted = [str(f["blob"]) for f in files if int(f["size"]) <= cap]
    blobs = await read_blobs(cfg.git_dir, wanted, max_bytes_each=cap, max_total=_BATCH * cap)
    paths = [str(f["path"]) for f in files]
    live = await repo.live_registrations_for_paths(cfg.org, cfg.namespace, paths)
    rows: list[dict[str, Any]] = []
    for f in files:
        path, blob = str(f["path"]), str(f["blob"])
        facts: list[Registration] = []
        version = FACTS_VERSION  # a file over MAX_SOURCE_BYTES states nothing: read
        if int(f["size"]) <= MAX_SOURCE_BYTES:
            facts, version = await _read(path, blobs.get(blob))
        rows.extend(
            registration_rows(
                cfg.org,
                cfg.namespace,
                path,
                str(f["lang"]),
                facts,
                live[path],
                blob,
                str(f["commit"]),
                version,
            )
        )
    return rows


async def _read(path: str, source: bytes | None) -> tuple[list[Registration], int]:
    """The facts `source` states and the version of the rules they were read under,
    `UNREAD` when there are no bytes or they could not be read."""
    if source is None:
        return [], UNREAD
    pf, error = await asyncio.to_thread(parse_for_ingest, path, source)
    if pf is None:
        return [], UNREAD
    return await read_registrations(pf, path, len(source), parsed=not error)
