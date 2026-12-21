"""The control state of a build from a base: one document per namespace.

A new branch built from a base keeps what it knows about the build in one control-state
document (`server/core/control_state.py`), key `seed/<org>:<namespace>` (`seed_document.key_for`
encodes each component), version `rev`:

    phase         offered at `choose`, then `copy`, `repair`, and `done` once the build
                  ended or was given up; `giving_up` while a give-up discards the copy
    candidates    the bases the add offered (`choose`); `named` when the add named the one
                  it offers
    head          the commit the branch is built at, fixed when the base was chosen
    base          the base the build runs from; `differing` the files that differ from it
    chunk_id_seed the seed the branch's chunk ids are computed with (the base's), "" for none
    full          why the branch takes the full build
    discard       whether a give-up discards copied rows and resets the file cursor
    at            when the document was last written

Every change is one compare-and-set on `rev`: a step writes its intent, does the content
work, which a repeat of the step can redo, and writes the completion. A step that finds the
document in another phase than it began in (a give-up, another seeder) does not write and
raises `SeedMoved`.

The document is also where a namespace's chunk-id seed lives for as long as the namespace
does: a branch built from a base keeps a `done` document with its seed. A namespace that is
gone (erased, retired) has its document deleted with the rest of its rows
(`forget`, `forget_org`).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from typing import Any

from server.code.app.index import id_seed
from server.code.domain.index.seed_document import key_for, org_prefix, split_key
from server.core import control_state as cs
from server.core.listed_names import quoted_name

CHOOSE, COPY, REPAIR = "choose", "copy", "repair"
GIVING_UP = "giving_up"
DONE = "done"
# The phases a step of the build runs in: only these may be advanced.
RUNNING = (COPY, REPAIR)
# What a change of phase keeps: the facts fixed when the base was chosen.
_STABLE = ("head", "base", "differing", "chunk_id_seed")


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


async def read(org: str, ns: str) -> cs.Versioned | None:
    return await cs.control_state().read(key_for(org, ns))


async def body(org: str, ns: str) -> dict[str, Any]:
    """The namespace's document body, empty when it has none."""
    doc = await read(org, ns)
    return doc.body if doc else {}


async def offer(org: str, ns: str, candidates: list[str], *, named: bool = False) -> None:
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
            if (phase, have.get("candidates"), bool(have.get("named"))) == (
                CHOOSE,
                candidates,
                named,
            ):
                return cs.keep(None)
            if phase in (*RUNNING, GIVING_UP):
                return cs.keep(None)
        return cs.write(
            {
                "phase": CHOOSE,
                "candidates": candidates,
                **({"named": True} if named else {}),
                "at": int(time.time()),
            },
            None,
        )

    with _fenced_writes():
        await cs.mutate(cs.control_state(), key_for(org, ns), decide, before_write=_check_held)


async def advance(
    org: str,
    ns: str,
    phase: str,
    *,
    expect: tuple[str, ...],
    **detail: Any,
) -> int:
    """Enter `phase` with `detail`, keeping what the base choice and the copy fixed
    (`_STABLE`) and dropping the rest, when the document is in a phase of `expect`. Returns
    the new `rev`; raises `SeedMoved` otherwise."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[bool]:
        have = cur.body if cur else {}
        have_phase = str(have.get("phase") or "")
        if have_phase == phase:
            if all(have.get(k) == v for k, v in detail.items()):
                return cs.keep(True)
            if phase not in expect:
                return cs.keep(False)
        elif have_phase not in expect:
            return cs.keep(False)
        kept = {k: have[k] for k in _STABLE if k in have}
        return cs.write({**kept, "phase": phase, **detail, "at": int(time.time())}, True)

    with _fenced_writes():
        done = await cs.mutate(
            cs.control_state(), key_for(org, ns), decide, before_write=_check_held
        )
    if not done.result:
        raise SeedMoved(f"{quoted_name(ns)}: the build is no longer in {'/'.join(expect)}")
    return done.rev


async def settle(org: str, ns: str, **fields: Any) -> None:
    """End the build: phase `done`, no seed, no carried state, no copy mark, the base kept as
    the record of where the branch came from, `fields` (why, from where) added. A namespace
    with no document, or one that already says it, is left alone."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
        if cur is None:
            return cs.keep(None)
        have = cur.body
        kept: dict[str, Any] = {k: have[k] for k in ("base", "differing") if k in have}
        ended: dict[str, Any] = {**kept, "phase": DONE, **fields}
        if all(have.get(k) == v for k, v in ended.items()) and not have.get("chunk_id_seed"):
            return cs.keep(None)
        return cs.write({**ended, "at": int(time.time())}, None)

    with _fenced_writes():
        await cs.mutate(cs.control_state(), key_for(org, ns), decide, before_write=_check_held)


async def complete(org: str, ns: str, **fields: Any) -> None:
    """The seed's own publication: phase `done`, the carried state released, the chunk-id
    seed and the base kept. Raises `SeedMoved` when the build has ended."""

    async def decide(cur: cs.Versioned | None) -> cs.Change[bool]:
        if cur is None:
            return cs.keep(False)
        have = cur.body
        if have.get("phase") == DONE and all(have.get(k) == v for k, v in fields.items()):
            return cs.keep(True)
        if have.get("phase") not in RUNNING:
            return cs.keep(False)
        keep: dict[str, Any] = {
            k: have[k] for k in ("base", "differing", "chunk_id_seed") if k in have
        }
        return cs.write({**keep, "phase": DONE, **fields, "at": int(time.time())}, True)

    with _fenced_writes():
        done = await cs.mutate(
            cs.control_state(), key_for(org, ns), decide, before_write=_check_held
        )
    if not done.result:
        raise SeedMoved(f"{quoted_name(ns)}: the build ended before it could complete")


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
    """Delete the namespace's document in every store, verifying it is gone (raising to retry
    otherwise), and the seed this process kept for it (`id_seed`)."""
    for state in cs.stores():
        if (doc := await state.read(key_for(org, ns))) is not None:
            await _delete_verified(state, doc.key, doc.rev, doc.gen)
    id_seed.remember(org, ns, "")


async def forget_org(org: str) -> int:
    """Delete every seed document of `org` in every store; the number deleted."""
    n = 0
    for state in cs.stores():
        docs = await state.read_prefix(org_prefix(org))
        for doc in docs:
            await _delete_verified(state, doc.key, doc.rev, doc.gen)
            id_seed.remember(org, split_key(doc.key)[1], "")
        n += len(docs)
    return n


async def count_org(org: str) -> int:
    """How many seed documents `org` still has."""
    return sum([len(await s.read_prefix(org_prefix(org))) for s in cs.stores()])


async def count_namespaces(
    org: str, namespaces: list[str] | tuple[str, ...], *, ch: Any = None
) -> int:
    """How many seed documents `org` still has for `namespaces`."""
    wanted = set(namespaces)
    n = 0
    for state in cs.stores(ch):
        docs = await state.read_prefix(org_prefix(org))
        n += sum(1 for doc in docs if split_key(doc.key)[1] in wanted)
    return n
