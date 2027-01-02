"""The retired-version purge on content shards
(docs/architecture/content-shards.md#the-retired-version-purge), main's
`knowledge_retired_purge` for content namespaces. Postgres mode only, as the masking pass:
ClickHouse-only and Loom Lite never import this module.

A pass runs once a day while `knowledge_retired_version_purge_seconds` is above 0. Each run
of a shard, on its writer service, over its active namespaces:

1. reads each namespace's legal holds: a namespace an active hold targets, or whose holds
   cannot be read, keeps every version this run and its watermarks, so the first run after
   the hold ends purges what it kept;
2. stages, in one insert into `pass_sets` under its run number, each version of an
   `imported` document whose newest head is `superseded` past the retirement window, or
   `deleted` past `DELETED_KEPT` (90 days), so `knowledge.restore` keeps
   main's 89, found by that head inserted since the namespace's watermark of its kind;
3. stores on each staged document's newest version the run leaves what it still needs of a
   staged one (`content_passes.carry_forward`): a person's decision on a held value, at
   that version's revision and under its writer, with no sealed value, and the rows of a
   snapshot its catalog names;
4. sends one lightweight delete per table of `content_passes.RETIRED_TABLES`, each reading
   the run's versions back, a patch part on `heads` and `vectors` (`content_passes.purge`),
   `heads` last: a run cut short before it finds the versions again by their heads;
5. once every delete has returned, drops the run's partition and advances the watermarks.

A run cut short advances nothing: the next stages the same versions again, and the
abandoned run's rows leave with the table's 30-day TTL. Versions of other classes stay, as
on main.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.core import ch, content_directory
from server.core.content_directory import Entry
from server.core.errors import HoldsUnreadableError
from server.erasure.app.content_masking import EPOCH, NO_NONCE, placements, within
from server.erasure.store import content_passes as store
from server.erasure.store.content_passes import RETIRED, RETIRED_DELETED, RETIRED_SUPERSEDED
from server.knowledge.app import content_holds
from server.knowledge.app.restore import RESTORE_WINDOW
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# A deleted version stays until a day past the restore window, as on main
# (`retired_purge.DELETED_KEPT`): `knowledge.restore` brings it back for 89 days.
DELETED_KEPT = RESTORE_WINDOW + timedelta(days=1)


@dataclass
class Result:
    shards: int = 0
    namespaces: int = 0
    # Namespaces an active hold, or holds that could not be read, kept whole this run.
    held: int = 0
    # Head rows staged (one a head row of each version), and the deletes sent.
    staged: int = 0
    deletes: int = 0
    # The shards whose run failed, which the worker runs again at its next look.
    failed: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def run(only: list[int] | None = None) -> Result:
    """One pass over every content shard no restore replaced, or over those of `only`."""
    result = Result()
    shards = await content_directory.serving_shards()
    for shard_id in shards if only is None else [s for s in shards if s in only]:
        pass_context.check_stop()
        try:
            await purge_shard(shard_id, result)
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content purge: shard %d left for the next look: %s", shard_id, e)
            pass_context.note_failure(e, f"content shard {shard_id}")
            result.failed.append(shard_id)
    return result


async def purge_shard(shard_id: int, result: Result) -> None:
    """One run of shard `shard_id` (steps 1 to 5)."""
    ch.set_query_tag("content_retired_purge")
    c = await content_directory.writer_client(shard_id)
    entries = [e for e in (await placements(c, shard_id)).active if not await _held(e, result)]
    if not entries:
        return
    result.namespaces += len(entries)
    now = await store.now(c)
    superseded_upto = now - timedelta(seconds=settings.knowledge_retired_version_purge_seconds)
    deleted_upto = now - DELETED_KEPT
    marks = await store.marks(c, [RETIRED_SUPERSEDED, RETIRED_DELETED])
    windows = [
        store.Retired(
            e.org_id,
            e.ns_id,
            _since(marks, e, RETIRED_SUPERSEDED),
            _since(marks, e, RETIRED_DELETED),
        )
        for e in entries
    ]
    run = store.new_run()
    with within():
        await store.stage_retired(
            c, run, windows, superseded_upto=superseded_upto, deleted_upto=deleted_upto
        )
        staged = (await store.staged(c, run)).get(RETIRED, 0)
    result.staged += staged
    if staged:
        with within():
            await store.carry_forward(c, run)
        for table in store.RETIRED_TABLES:
            pass_context.check_stop()
            with within():
                await store.purge(c, table, run)
            result.deletes += 1
    await store.drop_run(c, run)
    await store.write_marks(
        c,
        [
            store.mark_row(e.org_id, e.ns_id, _names(e), pass_, max(upto, since), NO_NONCE)
            for e, w in zip(entries, windows, strict=True)
            for pass_, upto, since in (
                (RETIRED_SUPERSEDED, superseded_upto, w.superseded_since),
                (RETIRED_DELETED, deleted_upto, w.deleted_since),
            )
        ],
    )


async def _held(entry: Entry, result: Result) -> bool:
    """Whether an active hold targets `entry`'s namespace, or its holds cannot be read:
    either keeps every version of it this run."""
    try:
        held = (await content_holds.read(entry)).any()
    except HoldsUnreadableError as e:
        log.warning("content purge: %s kept whole: %s", entry.namespace, e)
        held = True
    result.held += held
    return held


def _since(marks: dict[tuple[int, int, str], store.Mark], entry: Entry, pass_: str) -> datetime:
    mark = marks.get((entry.org_id, entry.ns_id, pass_))
    return EPOCH if mark is None else mark.watermark


def _names(entry: Entry) -> dict[str, str]:
    return {"org": entry.org, "namespace": entry.namespace}
