"""The control state of a build from a base: one document per namespace.

A new branch built from a base keeps what it knows about the build in one control-state
document (`server/core/control_state.py`), key `seed/<org>:<namespace>`, version `rev`:

    phase         offered at `choose`, then `copy`, `heal`, `edges`, `dependents`, `finish`,
                  and `done` once the build ended or was given up; `giving_up` while a
                  give-up discards the copy
    candidates    the bases the add offered (`choose`)
    base          the base the build runs from; `differing` the files that differ from it
    chunk_id_seed the seed the branch's chunk ids are computed with (the base's), "" for none
    carried_from  the base whose owed state the branch holds
    copy_mark     the row version the copy landed at
    head, tries, unindexable, retired, through
                  where the heal and the edge pass stopped, for the head they reconciled
    full          why the branch takes the full build
    at            when the document was last written

Every change is one compare-and-set on `rev` (`advance`, `note`, `settle`, `offer`): a step
writes its intent, does the content work, which a repeat of the step can redo, and writes
the completion. A step that finds the document in another phase than it began in (a clear,
a give-up, another seeder) does not write and raises `SeedMoved`, so a stale seeder never
moves a cursor past a clear. `(epoch, rev)` is the publication generation
`common.bound_to_publication` binds a read to.

The document is also where a namespace's chunk-id seed lives for as long as the namespace
does: published branches keep a `done` document with their seed. A namespace that is gone
(erased, retired) has its document deleted with the rest of its rows
(`forget`; the leader's sweep takes one an erasure missed, `_is_dead`).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import Iterator
from typing import Any

from server.core import control_state as cs
from server.core.ttl_cache import TtlCache

PREFIX = "seed/"
CHOOSE, COPY, HEAL, EDGES, DEPENDENTS, FINISH = (
    "choose",
    "copy",
    "heal",
    "edges",
    "dependents",
    "finish",
)
GIVING_UP = "giving_up"
DONE = "done"
# The phases that hold copied rows no reader may see until the build publishes.
UNPUBLISHED = (COPY, HEAL, EDGES, DEPENDENTS, FINISH, GIVING_UP)
# The phases a step of the build runs in: only these may be advanced.
RUNNING = (COPY, HEAL, EDGES, DEPENDENTS, FINISH)
# What a change of phase keeps: the facts fixed when the base was chosen or copied.
_STABLE = ("epoch", "base", "differing", "chunk_id_seed", "carried_from", "copy_mark")
# A `done` document of a namespace with no `git_head` is swept after this long.
_GRACE_S = 3600
# How many namespaces' heads one sweep may read from ClickHouse before it stops checking
# and leaves the rest for the next window; each read is a point read, and a published
# namespace's head is cached for ten minutes so a sweep does not query every document.
_HEAD_QUERY_BUDGET = 32
_HEAD_QUERY_WINDOW_S = 60
_HEAD_CHECK_TTL_S = 600.0
_LIVE_HEADS: TtlCache[tuple[str, str], bool] = TtlCache(
    _HEAD_CHECK_TTL_S, name="code.seed_live", maxsize=4096
)
_HEAD_WINDOW = 0
_HEAD_QUERIES = 0


def _new_epoch() -> str:
    return secrets.token_hex(8)


def generation(doc: cs.Versioned | None) -> tuple[str, int]:
    """The publication generation of a seed document: its incarnation `epoch` and `rev`."""
    if doc is None:
        return ("", 0)
    return (str(doc.body.get("epoch") or ""), doc.rev)


def _check_held() -> None:
    """Raise `EntryLockLost` when the enclosing entry lease was lost (no-op outside one)."""
    from server.code.app.index import entry_lock

    entry_lock.check_held()


@contextlib.contextmanager
def _fenced_writes() -> Iterator[None]:
    """Fence every write attempt of the control-state change on the enclosing entry lease:
    a seeder whose lease moved writes no seed document, driver retries included."""
    from server.core.ch import checked_attempts

    _check_held()
    with checked_attempts(_check_held):
        yield


class SeedMoved(Exception):
    """The document is not in a phase the step may write from: the build was cleared, given
    up or taken by another seeder since the step read it."""


def key_for(org: str, ns: str) -> str:
    return f"{PREFIX}{org}:{ns}"


def _split(key: str) -> tuple[str, str]:
    org, _, ns = key[len(PREFIX) :].partition(":")
    return org, ns


async def read(org: str, ns: str) -> cs.Versioned | None:
    return await cs.control_state().read(key_for(org, ns))


async def body(org: str, ns: str) -> dict[str, Any]:
    """The namespace's document body, empty when it has none."""
    doc = await read(org, ns)
    return doc.body if doc else {}


async def read_many(pairs: list[tuple[str, str]]) -> list[cs.Versioned | None]:
    state = cs.control_state()
    return list(await asyncio.gather(*(state.read(key_for(o, n)) for o, n in pairs)))


async def read_all() -> dict[tuple[str, str], dict[str, Any]]:
    """Every namespace's document body."""
    return {_split(d.key): d.body for d in await cs.control_state().read_prefix(PREFIX)}


async def offer(org: str, ns: str, candidates: list[str]) -> None:
    """The bases a new branch may be built from, replacing what the name's last life left.
    No candidates deletes the document: a namespace name registered afresh starts its index
    in full, and a failed add's candidates must not answer for a later one."""
    if not candidates:
        await forget(org, ns)
        return

    async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
        have = cur.body if cur else {}
        if cur is not None:
            phase = str(have.get("phase") or "")
            if phase == CHOOSE and have.get("candidates") == candidates:
                return cs.keep(None)
            if phase in UNPUBLISHED:
                return cs.keep(None)
        epoch = str(have.get("epoch") or "") or _new_epoch()
        return cs.write(
            {
                "phase": CHOOSE,
                "candidates": candidates,
                "epoch": epoch,
                "at": int(time.time()),
            },
            None,
        )

    with _fenced_writes():
        await cs.mutate(cs.control_state(), key_for(org, ns), decide, before_write=_check_held)


async def advance(org: str, ns: str, phase: str, *, expect: tuple[str, ...], **detail: Any) -> int:
    """Enter `phase` with `detail`, keeping what the base choice and the copy fixed
    (`_STABLE`) and dropping the rest, when the document is in a phase of `expect`. Returns
    the new `rev`; raises `SeedMoved` otherwise."""

    def _merged(have: dict[str, Any]) -> dict[str, Any]:
        out = dict(detail)
        for k in ("tries", "unindexable", "retired"):
            if k not in out or k not in have:
                continue
            old, new = have[k], out[k]
            if k == "tries" and isinstance(old, dict) and isinstance(new, dict):
                out[k] = {
                    p: max(int(old.get(p, 0)), int(new.get(p, 0))) for p in set(old) | set(new)
                }
            elif k == "unindexable" and isinstance(old, dict) and isinstance(new, dict):
                out[k] = {**new, **old}
            elif k == "retired" and isinstance(old, list) and isinstance(new, list):
                out[k] = sorted(set(old) | set(new))
        return out

    async def decide(cur: cs.Versioned | None) -> cs.Change[bool]:
        have = cur.body if cur else {}
        have_phase = str(have.get("phase") or "")
        same_head = str(have.get("head") or "") == str(detail.get("head") or "")
        merged = _merged(have) if have_phase == phase and same_head else dict(detail)
        if have_phase == phase:
            if all(have.get(k) == v for k, v in merged.items()):
                return cs.keep(True)
            if phase not in expect:
                return cs.keep(False)
        elif have_phase not in expect:
            return cs.keep(False)
        kept = {k: have[k] for k in _STABLE if k in have}
        return cs.write({**kept, "phase": phase, **merged, "at": int(time.time())}, True)

    with _fenced_writes():
        done = await cs.mutate(
            cs.control_state(), key_for(org, ns), decide, before_write=_check_held
        )
    if not done.result:
        raise SeedMoved(f"{ns}: the build is no longer in {'/'.join(expect)}")
    return done.rev


async def note(org: str, ns: str, **fields: Any) -> None:
    """Merge `fields` into the document, whatever its phase, creating it when there is none."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
        have = cur.body if cur else {}
        if cur is not None and all(have.get(k) == v for k, v in fields.items()):
            return cs.keep(None)
        if have.get("phase") == DONE and ("phase" in fields or "carried_from" in fields):
            return cs.keep(None)
        body = {**have, **fields, "at": int(time.time())}
        if cur is None:
            body["epoch"] = _new_epoch()
        return cs.write(body, None)

    with _fenced_writes():
        await cs.mutate(cs.control_state(), key_for(org, ns), decide, before_write=_check_held)


async def settle(org: str, ns: str, **fields: Any) -> None:
    """End the build: phase `done`, no seed, no carried state, no copy mark, the base kept as
    the record of where the branch came from, `fields` (why, from where) added. A namespace
    with no document, or one that already says it, is left alone."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
        if cur is None:
            return cs.keep(None)
        have = cur.body
        kept: dict[str, Any] = {k: have[k] for k in ("epoch", "base", "differing") if k in have}
        ended: dict[str, Any] = {**kept, "phase": DONE, **fields}
        if all(have.get(k) == v for k, v in ended.items()) and not (
            have.get("chunk_id_seed") or have.get("carried_from") or have.get("copy_mark")
        ):
            return cs.keep(None)
        return cs.write({**ended, "at": int(time.time())}, None)

    with _fenced_writes():
        await cs.mutate(cs.control_state(), key_for(org, ns), decide, before_write=_check_held)


async def complete(org: str, ns: str, **fields: Any) -> None:
    """The seed's own publication: phase `done`, the carried state released, the chunk-id
    seed and the base kept."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[bool]:
        if cur is None:
            return cs.keep(False)
        have = cur.body
        if have.get("phase") == DONE and all(have.get(k) == v for k, v in fields.items()):
            return cs.keep(True)
        if have.get("phase") not in RUNNING:
            return cs.keep(False)
        keep: dict[str, Any] = {
            k: have[k] for k in ("epoch", "base", "differing", "chunk_id_seed") if k in have
        }
        return cs.write({**keep, "phase": DONE, **fields, "at": int(time.time())}, True)

    with _fenced_writes():
        done = await cs.mutate(
            cs.control_state(), key_for(org, ns), decide, before_write=_check_held
        )
    if not done.result:
        raise SeedMoved(f"{ns}: the build ended before it could complete")


async def _delete_verified(state: cs.ControlStore, key: str, rev: int, gen: str) -> None:
    """Delete `key` at its revision and incarnation, re-reading and retrying a lost race;
    raise when it is still there after the retries, so the erasure step fails and is run
    again."""
    cur_rev = rev
    for _ in range(3):
        if await state.delete_if(key, cur_rev, gen):
            return
        cur = await state.read(key)
        if cur is None:
            return
        if cur.gen != gen:
            from server.core.errors import OverloadedError

            raise OverloadedError(
                f"seed document {key} is another incarnation; retry", retry_after_s=5
            )
        cur_rev = cur.rev
    if await state.read(key) is not None:
        from server.core.errors import OverloadedError

        raise OverloadedError(f"seed document {key} is still present; retry", retry_after_s=5)


async def forget(org: str, ns: str) -> None:
    """Delete the namespace's document, verifying it is gone (raising to retry otherwise)."""
    state = cs.control_state()
    if (doc := await state.read(key_for(org, ns))) is not None:
        await _delete_verified(state, doc.key, doc.rev, doc.gen)


async def forget_org(org: str) -> int:
    """Delete every seed document of `org`; the number deleted."""
    state = cs.control_state()
    docs = await state.read_prefix(f"{PREFIX}{org}:")
    for doc in docs:
        await _delete_verified(state, doc.key, doc.rev, doc.gen)
    return len(docs)


async def count_org(org: str) -> int:
    """How many seed documents `org` still has."""
    return len(await cs.control_state().read_prefix(f"{PREFIX}{org}:"))


async def count_namespaces(
    org: str, namespaces: list[str] | tuple[str, ...], *, ch: Any = None
) -> int:
    """How many seed documents `org` still has for `namespaces`."""
    wanted = set(namespaces)
    state = cs.control_state(ch)
    docs = await state.read_prefix(f"{PREFIX}{org}:")
    return sum(1 for doc in docs if _split(doc.key)[1] in wanted)


def _head_query_allowed(now: float) -> bool:
    global _HEAD_WINDOW, _HEAD_QUERIES
    window = int(now // _HEAD_QUERY_WINDOW_S)
    if window != _HEAD_WINDOW:
        _HEAD_WINDOW, _HEAD_QUERIES = window, 0
    if _HEAD_QUERIES >= _HEAD_QUERY_BUDGET:
        return False
    _HEAD_QUERIES += 1
    return True


async def _is_dead(doc: cs.Versioned) -> bool:
    """A `done` document of a namespace that holds no index head, untouched for an hour: the
    namespace was erased or never finished its first index, and its seed names no rows. A
    live namespace's head is cached and the fresh head reads are bounded per minute, so a
    sweep does not query ClickHouse once per done document every time."""
    if doc.body.get("phase") != DONE or time.time() - int(doc.body.get("at") or 0) < _GRACE_S:
        return False
    org, ns = _split(doc.key)
    if _LIVE_HEADS.get((org, ns)):
        return False
    now = time.monotonic()
    if not _head_query_allowed(now):
        return False
    from server.code.store.index import CodeRepo

    if await CodeRepo().get_state(org, ns, "git_head"):
        _LIVE_HEADS.put((org, ns), True)
        return False
    return True


cs.register_dead(PREFIX, _is_dead)

_loaded_earlier = False


async def load_earlier(repo: Any) -> None:
    """Bring the seed state a build kept in `loom.code_index_state` rows
    (`seed_cursor`, `seed_from`, `seed_carried_from`, `chunk_id_seed`) into documents, once
    per process: a namespace with no document gets one, made by a strict create, so a repeat
    and a second process change nothing. A branch published from a base keeps its seed. A
    build the rows left in a running phase, and no head, is given up: its copy is discarded
    and the branch takes the full build, which costs the copy and loses no row, where
    finishing it would need the code that wrote the rows. A branch another build finished
    (it has a head and a running cursor), a `choose` the add never completed and a seed that
    names the namespace itself leave no document."""
    global _loaded_earlier
    if _loaded_earlier:
        return
    snapshot_s = int(time.time())
    keys = ["chunk_id_seed", "seed_cursor", "seed_from", "seed_carried_from", "git_head"]
    rows = await repo.state_values_for_keys(keys)
    state = cs.control_state()
    from server.code.app.index import erasing

    for (org, ns), seed in rows["chunk_id_seed"].items():
        if not seed or seed == ns:
            continue
        cursor = rows["seed_cursor"].get((org, ns), "")
        head = rows["git_head"].get((org, ns), "")
        base = {
            "base": rows["seed_from"].get((org, ns), ""),
            "epoch": _new_epoch(),
            "at": int(time.time()),
        }
        if head and cursor in ("", FINISH):  # published (a crash before the cursor cleared)
            doc = {**base, "phase": DONE, "chunk_id_seed": seed}
        elif cursor not in ("", CHOOSE) and not head:
            carried = rows["seed_carried_from"].get((org, ns), "")
            doc = {**base, "phase": GIVING_UP, "carried_from": carried, "full": "an earlier build"}
        else:
            continue
        if await erasing.erased_since(org, ns, snapshot_s):
            continue
        if await state.create(key_for(org, ns), doc) and await erasing.erased_since(
            org, ns, snapshot_s
        ):
            await forget(org, ns)
    _loaded_earlier = True


def reset() -> None:
    """Test hook: load the earlier rows again and clear the head cache."""
    global _loaded_earlier, _HEAD_WINDOW, _HEAD_QUERIES
    _loaded_earlier = False
    _LIVE_HEADS.clear()
    _HEAD_WINDOW, _HEAD_QUERIES = 0, 0
