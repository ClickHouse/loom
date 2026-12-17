"""Publishing a pinned member into its repository's store.

A pinned member keeps chunk rows of its own, written by the ordinary ingest and read with
no join. Publishing keeps its repository's store in step with them, for the members that
read through the store (an unpinned branch built from it adopts the store's rows, and
embeds only what the store lacks):

1. member rows (`loom.code_chunk_members`) naming the member's live chunks, with its own
   lines, kind and commit;
2. the store rows (`loom.code_chunks`, the prefix twin and each model's vector table) the
   store lacks, vectors copied, never embedded again;
3. tombstoned member rows for the chunks the member no longer holds.

A row not yet embedded is published as it is, without a vector; the store's embed pass
(`code_embed_recovery`) fills it from the pinned namespace by content hash, as any copy of
a vector (`embed_reuse`).

A member that is not eligible to share (`content_store.member_eligible`, the rule the
writers and the sweep apply) publishes nothing and keeps its own rows only. One that stops
being eligible after it published is withdrawn by the sweep (`store_sweep.withdraw_member`:
its member rows released, its mark reset) and published whole again once it is eligible.

The member's chunk ids already are the store's when the store was created from the member's
own seed (`repo_admin.convert_to_store`), and a member computes its ids with the store's
seed from its registration on (`id_seed.seed_for`). A member indexed on its own before the
store existed (an index of another branch of the repository, found when the store was
created) numbered its chunks with its own seed: publishing recomputes each id with the
store's seed (`chunk_id.chunk_id_for`: path, scope, content hash and ordinal; the embedding
model is no part of it, each model's vector table is keyed by the id), copies the vectors
by the recomputed id and names it in the member row. The member's own rows keep their ids
and keep serving; nothing is embedded again.

A publication of the whole member (no `paths`) is resumable and bounded: it persists a
cursor after each batch of paths (`store_publish_cursor`: the last path done, and the
since, cut, head and top version it began at), stops after
`code_store_publish_batches_per_pass` batches, and continues from the cursor on the next
call. Only when every batch has landed and its gap check has passed does it record the
member's published marker (`store_published`: the commit the member's index stood at, and
the newest version of its own rows, when the publication began). A reader of the member's
rows in the store (a branch built from it, `seed`) relies on them only while the marker
still names the member's current commit and newest version (`published_at_head`): a member
that advanced since, or whose publication was cut, is not a base until the next
publication.

The publication shares the settled-base rule of the seed (`seed.settled_index_refusal`: a
`git_head`, no commit mid-slices, no first index or build under way):

1. it neither starts nor stamps its marker while the member's index is not settled, and
   `published_at_head` is False for such a member;
2. on every resume of a cursor, and just before it stamps the marker, it reads the
   member's `(git_head, top version)` again: when either is not the pair the cursor began
   at, the source advanced during the publication, nothing is stamped, and the cursor is
   reset to publish again, from the start, what changed since the last stamp, at the new
   commit. A publication therefore stamps a pair that held from its first batch to its last,
   and a reader that sees the marker sees one commit's rows.

The publication contract (`store_sweep`) holds as the writers hold it: the batch's paths
are pinned as intents, the statements run under the store's lease, a store row at or below
an open generation's mark that the member does not name is written fresh above it; a store
row is re-versioned only to put its vector above an open mark in place of a member's stub,
and is never deleted here. A pass publishes what changed since its
last publish: the paths with a chunk row written after the member's published mark
(`store_publish_mark`), whichever writer wrote it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from server.code.domain.index import stores
from server.code.store.index.rows import version_now
from server.code.store.index.store_publish import Remap
from server.core.ch import sequential_reads
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.ttl_cache import TtlCache

logger = logging.getLogger("loom.code_index.store_publish")

# The member's state row: the version its last publish read up to, less the overlap.
MARK_KEY = "store_publish_mark"
# The member's published marker: {"commit", "top"} of the last publication that completed.
MARKER_KEY = "store_published"
# A publication of the whole member in progress: {"after", "since", "cut", "top", "commit"}.
CURSOR_KEY = "store_publish_cursor"
# Paths per batch: each batch is pinned, then published under one hold of the lease.
_BATCH_PATHS = 200  # not a setting: the size of one pin-and-publish batch under one lease hold
# A row written just before a publish read may land just after it; the mark trails the
# read by this long, so the next publish sees it (publishing a row twice is harmless).
_OVERLAP_NS = 120 * 1_000_000_000
# not a setting: the lease takeover protocol between replicas
# Ordinals tried past a chunk's identical siblings when numbering an id back to its parts.
_ORDINAL_SLACK = 4


class NotPinnedError(ValueError):
    """The namespace is not a pinned member of a store: nothing is published for it."""


class ErasedError(RuntimeError):
    """The member is being erased: nothing more is published for it."""


class PublishIncompleteError(RuntimeError):
    """A batch left the member's rows and the store's apart (another writer was writing the
    member's chunks); its mark did not move and the next publish repeats it."""


@dataclass
class Published:
    """What one publish wrote."""

    paths: int = 0
    store_rows: int = 0
    member_rows: int = 0
    tombstoned: int = 0
    # False when the call stopped at its batch budget with paths still owed, or did not
    # stamp because the member's index moved or is not settled.
    done: bool = True
    # Why the member is not published now: its index is not settled (the text of
    # `seed.settled_index_refusal`); '' otherwise.
    refused: str = ""


def _pinned_store(org: str, ns: str) -> str:
    m = stores.member(org, ns)
    if m is None or not m.pinned or stores.store(org, m.repository) is None:
        raise NotPinnedError(f"{ns} is not a pinned member of a store")
    return m.repository


def _parse(raw: str) -> dict[str, Any]:
    try:
        d = json.loads(raw) if raw and raw.startswith("{") else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


# The members this process has said it skips, so the line is written once per member (and
# again when the member becomes eligible and then ineligible, or after a day).
_skipped_said: TtlCache[tuple[str, str], bool] = TtlCache(
    86400.0, name="code.store_publish_skipped", maxsize=1024
)


def _say_skipped(org: str, ns: str, store: str) -> None:
    if (org, ns) in _skipped_said:
        return
    _skipped_said.put((org, ns), True)
    logger.info(
        "store publish: %s/%s is not published into %s: it is restricted or not org-readable "
        "(a store is shared only among org-readable indexes), or a grant outside the org rule "
        "reaches it; the member keeps reading its own content",
        org,
        ns,
        store,
    )


async def publish(
    org: str,
    ns: str,
    paths: list[str] | None = None,
    *,
    full: bool = False,
    repo: Any | None = None,
    max_batches: int | None = None,
) -> Published:
    """Publish pinned member `ns` into its store. `paths` names the paths to publish;
    without it, the paths whose chunk rows changed since the member's last publish, or
    every path with `full` (a store created from the namespace), resuming a publication
    that was cut. `max_batches` bounds the batches of one call (None: no bound); a call
    that stops at it returns `done` False and the next one continues. Raises
    `NotPinnedError`, `ErasedError`, `PublishIncompleteError`, and a lease error when the
    store's lease stays busy past `code_store_lease_wait_seconds`; the published mark and
    marker move only when every batch landed."""
    from server.code.app.index.seed import settled_index_refusal
    from server.code.store.index import CodeRepo
    from server.code.store.index.content_store import member_eligible

    repo = repo or CodeRepo()
    store = _pinned_store(org, ns)
    if not await member_eligible(org, ns):
        # A restricted or not org-readable member, or one an outside grant reaches, never
        # shares content: its siblings' readers would see its chunks through the store.
        _say_skipped(org, ns, store)
        return Published(done=False, refused="not eligible to share")
    _skipped_said.pop((org, ns))
    tables = await repo.store_chunk_tables()
    cursor: dict[str, Any] = {}
    if paths is None:
        if why := await settled_index_refusal(repo, org, ns):
            # Neither a start nor a stamp while the index is mid-commit or first-building:
            # a cursor left from before waits, and meets the source's move on its resume.
            logger.info("store publish: %s/%s waits: %s", org, ns, why)
            return Published(done=False, refused=why)
        stand = await _stand(repo, org, ns, tables)
        cursor = _parse(await repo.get_state(org, ns, CURSOR_KEY))
        if not cursor or _began_at(cursor) != stand:
            # No publication under way, or the source advanced since the cursor was
            # written: publish again from the start what changed since the last stamp,
            # at the commit it stands at now.
            cursor = await _new_cursor(
                repo,
                org,
                ns,
                stand,
                since=0
                if full
                else (
                    int(cursor["since"])
                    if cursor
                    else int(await repo.get_state(org, ns, MARK_KEY) or 0)
                ),
            )
        todo = await repo.publish_changed_paths(org, ns, int(cursor["since"]), tables)
        todo = [p for p in todo if p > str(cursor["after"])]
    else:
        todo = sorted(set(paths))
    served = _served_table()
    out = Published(paths=len(todo))
    keep = int(max_batches) if max_batches else 0
    for n, start in enumerate(range(0, len(todo), _BATCH_PATHS), 1):
        batch = todo[start : start + _BATCH_PATHS]
        await _publish_batch(repo, org, ns, store, batch, served, tables, out)
        if paths is not None:
            continue
        cursor["after"] = batch[-1]
        await repo.set_state(org, ns, CURSOR_KEY, json.dumps(cursor))
        if keep and n >= keep and start + _BATCH_PATHS < len(todo):
            out.done = False
            logger.info(
                "store publish: %s/%s → %s cut at its batch budget: %s", org, ns, store, out
            )
            return out
    if paths is None and not await _stamp(repo, org, ns, store, tables, cursor, out):
        return out
    if out.paths:
        logger.info("store publish: %s/%s → %s: %s", org, ns, store, out)
    return out


async def _stamp(
    repo: Any,
    org: str,
    ns: str,
    store: str,
    tables: list[str],
    cursor: dict[str, Any],
    out: Published,
) -> bool:
    """Record the published mark and marker of a publication whose batches have all landed;
    False, with `out` saying why, when the member's index is not settled or moved since the
    cursor began (the cursor is then reset to publish again from the start)."""
    from server.code.app.index import erasing
    from server.code.app.index.seed import settled_index_refusal

    # Just before the stamp: the source must still stand where the cursor began.
    if why := await settled_index_refusal(repo, org, ns):
        out.done, out.refused = False, why
        logger.info("store publish: %s/%s → %s not stamped, %s: %s", org, ns, store, why, out)
        return False
    stand = await _stand(repo, org, ns, tables)
    if _began_at(cursor) != stand:
        await _new_cursor(repo, org, ns, stand, since=int(cursor["since"]))
        out.done = False
        logger.info(
            "store publish: %s/%s → %s not stamped, its index advanced during the "
            "publication; it publishes again from the start: %s",
            org,
            ns,
            store,
            out,
        )
        return False
    # The batches check the erasure under the store's lease; the state rows below are
    # written after the last of them, so an erasure recorded since gets no mark, marker or
    # cursor back for its namespace.
    if await erasing.being_erased(org, ns):
        raise ErasedError(f"{ns} is being erased")
    await repo.set_state(org, ns, MARK_KEY, str(max(0, int(cursor["cut"]) - _OVERLAP_NS)))
    marker = {"commit": str(cursor["commit"] or ""), "top": int(cursor["top"])}
    await repo.set_state(org, ns, MARKER_KEY, json.dumps(marker))
    await repo.set_state(org, ns, CURSOR_KEY, "")
    return True


async def _stand(repo: Any, org: str, ns: str, tables: list[str]) -> tuple[str, int]:
    """Where the member's index stands: its `git_head` and the newest version of its own
    chunk rows. A publication is of one such pair. Read with sequential consistency, as
    every decision read of the contract is: a replica behind the ingest's last insert
    would return the pair the cursor already holds, and the marker would be stamped over a
    source that has moved."""
    with sequential_reads():
        return (
            str(await repo.get_state(org, ns, "git_head") or ""),
            int(await repo.own_top_version(org, ns, tables)),
        )


def _began_at(cursor: dict[str, Any]) -> tuple[str, int]:
    """The `(git_head, top version)` a cursor's publication began at."""
    return str(cursor.get("commit") or ""), int(cursor.get("top") or 0)


async def _new_cursor(
    repo: Any, org: str, ns: str, stand: tuple[str, int], *, since: int
) -> dict[str, Any]:
    """A cursor at the start for a publication of what changed since `since`, at `stand`;
    persisted, so a call cut before its first batch resumes it."""
    cursor: dict[str, Any] = {
        "after": "",
        "since": int(since),
        "cut": version_now(),
        "top": stand[1],
        "commit": stand[0],
    }
    await repo.set_state(org, ns, CURSOR_KEY, json.dumps(cursor))
    return cursor


async def published_at_head(org: str, ns: str, *, repo: Any | None = None) -> bool:
    """Whether the member's rows in its store are the member as it stands: its index is
    settled (`seed.settled_index_refusal`) and its published marker names the commit it is
    at and the newest version of its own rows."""
    from server.code.app.index.seed import settled_index_refusal
    from server.code.store.index import CodeRepo

    repo = repo or CodeRepo()
    if await settled_index_refusal(repo, org, ns):
        return False
    with sequential_reads():  # the base a branch is built from is read as it stands
        marker = _parse(await repo.get_state(org, ns, MARKER_KEY))
        if not marker or marker.get("commit") != await repo.get_state(org, ns, "git_head"):
            return False
        top = await repo.own_top_version(org, ns, await repo.store_chunk_tables())
    # A member that holds no chunk rows is stamped at the version 0: a value. A marker with
    # no `top` names none.
    return marker.get("top") is not None and top == int(marker["top"])


async def awaiting_publication(org: str, ns: str, *, repo: Any | None = None) -> bool:
    """Whether `ns` is a pinned member that shares what it holds and has not yet published
    it as it stands: the store it belongs to is still being seeded from it, or it advanced
    since. A member that cannot share is never waited for."""
    from server.code.store.index.content_store import member_eligible

    if not stores.is_pinned(org, ns) or not await member_eligible(org, ns):
        return False
    return not await published_at_head(org, ns, repo=repo)


def _served_table() -> str:
    """The table of the served model's chunk rows: where the member's chunks are counted."""
    from server.core.vectors.code_tables import code_vector_table
    from server.embedding.embedder import get_embedder

    return code_vector_table(get_embedder().model_name)


async def _remap(
    repo: Any, org: str, ns: str, store: str, batch: list[str], served: str
) -> dict[str, Remap] | None:
    """The member's chunk ids on `batch` that are not the store's, and the store's id for
    each, by path: None when its ids are numbered with the store's seed. Each row's id is
    numbered back to its parts (path, scope, content hash, ordinal) under the member's own
    seed and recomputed under the store's; a row numbered under neither (not derivable)
    keeps its id, shared with no other member."""
    from server.code.app.index import seed_state
    from server.code.domain.index.chunk_id import chunk_id_for

    head = stores.store(org, store)
    own = str((await seed_state.body(org, ns)).get("chunk_id_seed") or ns)
    seed = head.id_seed if head is not None else own
    if own == seed:
        return None
    rows = [
        r for run in chunks(batch) for r in await repo.own_chunk_identities(org, ns, run, served)
    ]
    siblings: dict[tuple[str, str, str], int] = {}
    for r in rows:
        key = (str(r["path"]), str(r["scope"]), str(r["content_hash"])[:16])
        siblings[key] = siblings.get(key, 0) + 1
    by_path: dict[str, Remap] = {}
    unknown = 0
    for r in rows:
        path, scope, digest = str(r["path"]), str(r["scope"]), str(r["content_hash"])
        have = str(r["chunk_id"])
        span = siblings[(path, scope, digest[:16])] + _ORDINAL_SLACK
        for ordinal in range(span):
            if chunk_id_for(seed, path, scope, digest, ordinal) == have:
                break  # already the store's
            if chunk_id_for(own, path, scope, digest, ordinal) == have:
                old, new = by_path.setdefault(path, ([], []))
                old.append(have)
                new.append(chunk_id_for(seed, path, scope, digest, ordinal))
                break
        else:
            unknown += 1
    if unknown:
        logger.warning(
            "store publish: %s/%s: %d chunk ids on %d paths are numbered with neither seed; "
            "they are published as they are",
            org,
            ns,
            unknown,
            len(batch),
        )
    return by_path or None


def _slices(
    batch: list[str], remap: dict[str, Remap] | None
) -> list[tuple[list[str], Remap | None]]:
    """`batch` cut into runs of paths, each with its own slice of the remap, so that no
    statement binds a list over one form field (`ch_params`). The statements that copy
    rows run through the driver's command path, which sends every bound parameter in the
    URL, and ClickHouse refuses a URL over `http_max_uri_size` (1 MiB): "HTTP request URI
    invalid or too long". A batch of long paths, or of paths holding many chunk ids to
    remap, binds more than that. A path whose ids alone pass the bound is a run by itself."""

    def widths(path: str) -> list[int]:
        out = [rendered_width(path)]
        if remap is not None:
            old, new = remap.get(path, ([], []))
            out += [sum(map(rendered_width, old)), sum(map(rendered_width, new))]
        return out

    runs: list[tuple[list[str], Remap | None]] = []
    for paths in chunks_multi(batch, widths=widths):
        old: list[str] = []
        new: list[str] = []
        for path in paths:
            o, n = (remap or {}).get(path, ([], []))
            old += o
            new += n
        runs.append((paths, (old, new) if old else None))
    return runs


async def _publish_batch(
    repo: Any,
    org: str,
    ns: str,
    store: str,
    batch: list[str],
    served: str,
    tables: list[str],
    out: Published,
) -> None:
    from server.code.app.index import erasing
    from server.code.app.index.store_control import code_store_control

    # The intents first, as a writer pins before it reads: a store row on these paths is
    # live for the grace whatever a sweep finds.
    control = code_store_control(repo)
    await control.pin_paths(org, store, batch)
    async with control.store_lock(org, store):
        # Under the lease, where the erasure's release (`store_sweep.release_member`) also
        # works: a batch that finds the namespace being erased writes nothing, and one that
        # began before the erasure was recorded is cleaned up by that release.
        if await erasing.being_erased(org, ns):
            raise ErasedError(f"{ns} is being erased")
        mark = await repo.store_mark(org, store)
        floor = mark.mark_version if mark.open else 0
        # Above the mark whichever host's clock wrote it: a row at or below it that no member
        # names yet is reclaimable.
        version = max(version_now(), floor + 1)
        runs = _slices(batch, await _remap(repo, org, ns, store, batch, served))
        # Store rows first: a member row never names a chunk the store does not hold.
        for table in tables:
            for paths, remap in runs:
                out.store_rows += await repo.publish_store_rows(
                    org, ns, store, paths, table, floor=floor, version=version, remap=remap
                )
        for paths, remap in runs:
            out.member_rows += await repo.publish_member_rows(
                org, ns, store, paths, served, version=version, remap=remap
            )
        for paths, remap in runs:
            out.tombstoned += await repo.publish_member_tombstones(
                org, ns, store, paths, served, version=version, remap=remap
            )
        gaps: dict[str, int] = {}
        for paths, remap in runs:
            for key, n in (
                await repo.publish_gaps(org, ns, store, paths, served, remap=remap, tables=tables)
            ).items():
                gaps[key] = gaps.get(key, 0) + n
    if any(gaps.values()):
        raise PublishIncompleteError(f"{ns}: {len(batch)} paths published with gaps {gaps}")
