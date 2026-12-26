"""Exhaustive model: a working-memory block loses no write that committed across the full
stop that moves it to Postgres, and keeps one row across its two names there
(server/memory/app/working_memory.py `_write_block` and `_write_pg`,
server/memory/store/pg_working_memory.py, server/memory/app/working_memory_boot.py).

One block, stored under its namespace or, labelled, under the namespace's derived shadow.
First the earlier build serves alone: its writes run one at a time under the block's lease.
An append adds a new piece to the block's head, the newest row under either name (a live row
before a tombstone of its version), and stores its row under the name it writes, above every
row of the block; a second insert then tombstones a live row under the other name at that
version, and may be lost once the row landed, which leaves two live rows, the newer served.
A delete tombstones every live row. Each lands or stops before its first insert. Then the
boot copy runs with no process serving and copies each name's live head into Postgres, a
tombstone not at all. Then the Postgres build serves alone, statement by statement under
read committed, as Postgres runs them:

  INSERT ... ON CONFLICT (pk) DO UPDATE ... WHERE false (`upsert_lock`, what the build
      sends) on the block's row under its namespace, whichever name the write stores
      under: waits while another transaction owns the row; then inserts a placeholder
      (version 0) when no row is committed, else locks the committed row. A row deleted
      while it waited sends it back to the insert.
  INSERT ... ON CONFLICT DO NOTHING (`do_nothing`): waits while another transaction
      inserted, updated or deleted the row; a row only locked is a conflict at once.
  SELECT ... FOR UPDATE under both names: does not see another transaction's uncommitted
      insert; waits while another locked, updated or deleted a row; once that one ends, a
      deleted row is skipped and an updated one followed and locked.
  INSERT ... ON CONFLICT DO UPDATE (the row stored): waits while another transaction owns
      the row, then inserts it or updates the committed one.
  DELETE: skips another transaction's uncommitted insert and waits as SELECT ... FOR
      UPDATE does.

A Postgres write: its lock statements, then the change over the rows they read, the
placeholder left out, then COMMIT, which may land with its answer lost. An append stores the
head's pieces and its own above every row under the name it writes, and deletes the block
under the other name when it writes the shadow or read a row there (`_drop_other`). A delete
that reads no row rolls back and answers `deleted: false`; else it deletes the block under
both names. The change's statements run as one step, which waits while any of them would.
A writer may stop before COMMIT. Up to three Postgres writers, each an append under either
name or a delete.

Guarantees: no writer's lock statements end with no row to change (NOROW); a write's commit
leaves the block one row at most, a placeholder included (ONE); and at rest the block
Postgres holds, its newest row, is the replay, in commit order, of every write that
committed in either build (LOST): an append answered success is in it, and a delete answered
success removed what came before it. Variants that must fail: no copy (`no_copy`), a
tombstone copied as a live block (`copy_tombstone`), the placeholder insert followed by
`SELECT ... FOR UPDATE` (`do_nothing`: an append queued behind a delete finds no row),
`SELECT ... FOR UPDATE` alone (`no_placeholder`: two first appends both find none), a write
that keeps the block's row under the name it did not write (`keep_other`) or deletes it only
when it writes the shadow (`drop_from_shadow_only`: an append under the namespace keeps the
shadow's row it read), and the lock taken under the name the write stores under
(`lock_home`: two first writes under the two names do not queue, so each commits its row
(ONE), or the later one deletes the earlier one's row (LOST)). The search stops at the first
broken guarantee it reaches, so a variant that breaks two may report either.

Runs under `python3 -I tests/unit/test_working_memory_heads_model.py` as well as under
pytest.
"""

from __future__ import annotations

from collections import deque
from typing import NamedTuple, TypeGuard

OLD_WRITES = 2  # the earlier build's writes before the stop
PG_WRITERS = 3
NAMESPACE, SHADOW = NAMES = (0, 1)  # the block's namespace, then its derived shadow

NOROW = "NOROW: a write's lock statements ended with no row to change"
ONE = "ONE: a write's commit left the block more than one row"
LOST = "LOST: the block Postgres holds is not the replay of the writes that committed"

# Each broken variant, and the guarantees it may break.
BROKEN = {
    "no_copy": {LOST},
    "copy_tombstone": {LOST},
    "do_nothing": {NOROW},
    "no_placeholder": {NOROW},
    "keep_other": {ONE},
    "drop_from_shadow_only": {ONE},
    "lock_home": {ONE, LOST},
}

Pieces = frozenset[int]


class Op(NamedTuple):
    """A write: an append ("a") of a new `piece` stored under `name`, or a delete ("d")."""

    kind: str
    piece: int = 0
    name: int = NAMESPACE


DELETE = Op("d")


class Head(NamedTuple):
    """The earlier build's row of the block under one name."""

    version: int
    pieces: Pieces
    tombstoned: bool


class Stored(NamedTuple):
    """What a Postgres row of the block holds."""

    version: int
    pieces: Pieces


PLACEHOLDER = Stored(0, frozenset())


class Row(NamedTuple):
    """The block's Postgres row under one name: the committed row, or None; the transaction
    that owns it and what it did (`kind`): "ins" its insert, which no other transaction
    sees, "lock", "upd" or "del"; and the row its commit leaves, or None."""

    committed: Stored | None
    owner: int | None = None
    kind: str | None = None
    tentative: Stored | None = None


class Writer(NamedTuple):
    """A Postgres writer: its id, its write, the stage it is at and the rows by name its
    read returned."""

    wid: int
    op: Op
    stage: str
    read: tuple[Stored | None, ...] = ()


class State(NamedTuple):
    """The rows by name, the writers running, the replay of the writes that committed, and
    how many writers have started."""

    rows: tuple[Row, ...]
    writers: tuple[Writer, ...]
    replay: Pieces | None
    started: int


def applied(value: Pieces | None, op: Op) -> Pieces | None:
    """The block's pieces after the committed write `op` over `value`; None once deleted."""
    return (value or frozenset()) | {op.piece} if op.kind == "a" else None


def _with[T](t: tuple[T, ...], i: int, item: T) -> tuple[T, ...]:
    return tuple(item if j == i else x for j, x in enumerate(t))


def _served(heads: tuple[Head | None, ...]) -> Head | None:
    """The earlier build's head over its rows by name: the newest, a live row before a
    tombstone of its version; None when that is a tombstone."""
    top = max((h for h in heads if h), key=lambda h: (h.version, not h.tombstoned), default=None)
    return None if top is None or top.tombstoned else top


def _old_writes(
    heads: tuple[Head | None, ...], op: Op
) -> list[tuple[tuple[Head | None, ...], bool]]:
    """The rows by name the earlier build's write `op` can leave over `heads`, each with
    whether it committed: an append's row lands with or without the tombstone of the other
    name's live row, and a delete tombstones every live row; either may stop before its
    first insert, and a delete of a missing block writes nothing."""
    version = max((h.version for h in heads if h), default=0) + 1
    ends = [(heads, False)]
    if op.kind == "a":
        served = _served(heads)
        pieces = (served.pieces if served else frozenset()) | {op.piece}
        landed = _with(heads, op.name, Head(version, pieces, False))
        ends.append((landed, True))  # the tombstone lost, or none to write
        other = heads[1 - op.name]
        if other and not other.tombstoned:
            ends.append((_with(landed, 1 - op.name, Head(version, other.pieces, True)), True))
    elif any(h and not h.tombstoned for h in heads):
        tombstoned = [Head(version, h.pieces, True) if h and not h.tombstoned else h for h in heads]
        ends.append((tuple(tombstoned), True))
    return ends


def _old_build() -> set[tuple[tuple[Head | None, ...], Pieces | None]]:
    """Every (rows by name, replay of the committed writes) the earlier build can leave."""
    ends: set[tuple[tuple[Head | None, ...], Pieces | None]] = set()
    frontier: set[tuple[tuple[Head | None, ...], Pieces | None]] = {((None, None), None)}
    for n in range(OLD_WRITES):
        ends |= frontier
        ops = (*(Op("a", -1 - n, name) for name in NAMES), DELETE)
        frontier = {
            (after, applied(value, op) if committed else value)
            for heads, value in frontier
            for op in ops
            for after, committed in _old_writes(heads, op)
        }
    return ends | frontier


def _copied(heads: tuple[Head | None, ...], variant: str) -> tuple[Stored | None, ...]:
    """The rows by name the boot copy commits."""
    return tuple(
        None
        if h is None or variant == "no_copy" or (h.tombstoned and variant != "copy_tombstone")
        else Stored(h.version, h.pieces)
        for h in heads
    )


def run(variant: str = "design") -> tuple[bool, str | None, int]:
    """Explore every interleaving; (holds, the broken guarantee, states)."""
    total = 0
    for heads, value in sorted(_old_build(), key=repr):
        ok, why, n = _explore(variant, _copied(heads, variant), value)
        total += n
        if not ok:
            return False, why, total
    return True, None, total


def _real(stored: Stored | None) -> TypeGuard[Stored]:
    return stored is not None and stored.version != PLACEHOLDER.version


def _held(rows: tuple[Row, ...]) -> Pieces | str | None:
    """The block Postgres holds at rest: its newest row's pieces, the placeholder left out."""
    real = [r.committed for r in rows if _real(r.committed)]
    if not real:
        return None
    top = max(s.version for s in real)
    newest = [s.pieces for s in real if s.version == top]
    return newest[0] if len(newest) == 1 else "two rows at one version"


def _released(rows: tuple[Row, ...], wid: int) -> tuple[Row, ...]:
    """The rows once writer `wid` rolled back."""
    return tuple(Row(r.committed) if r.owner == wid else r for r in rows)


def _select(rs: list[Row], me: int) -> tuple[Stored | None, ...] | None:
    """SELECT ... FOR UPDATE under both names by `me`, which locks each row it reads in
    `rs`: the rows it reads by name, or None while it waits."""
    seen = []
    for name, row in enumerate(rs):
        if row.owner == me:
            seen.append(row.tentative)
        elif row.owner is None:
            if row.committed is not None:
                rs[name] = Row(row.committed, me, "lock", row.committed)
            seen.append(row.committed)
        elif row.kind == "ins":
            seen.append(None)  # another transaction's uncommitted insert
        else:
            return None
    return tuple(seen)


def _put(rs: list[Row], name: int, me: int, stored: Stored) -> bool:
    """INSERT ... ON CONFLICT DO UPDATE of the block under `name` by `me`; False while it
    waits."""
    row = rs[name]
    if row.owner not in (None, me):
        return False
    if row.owner == me:
        kind = "ins" if row.kind == "ins" else "upd"
    else:
        kind = "upd" if row.committed is not None else "ins"
    rs[name] = Row(row.committed, me, kind, stored)
    return True


def _delete(rs: list[Row], name: int, me: int) -> bool:
    """DELETE of the block under `name` by `me`; False while it waits."""
    row = rs[name]
    if row.owner == me:
        rs[name] = row._replace(kind="ins" if row.kind == "ins" else "del", tentative=None)
    elif row.owner is None:
        if row.committed is not None:
            rs[name] = Row(row.committed, me, "del")
    elif row.kind != "ins":
        return False
    return True


def _change(variant: str, rs: list[Row], w: Writer) -> bool | None:
    """Writer `w`'s statements after its read, on `rs`: False while one waits, None for a
    delete that read no row (it rolls back)."""
    me, op = w.wid, w.op
    real = [r for r in w.read if _real(r)]
    if op.kind == "d":
        return None if not real else _delete(rs, NAMESPACE, me) and _delete(rs, SHADOW, me)
    head = max(real, key=lambda r: r.version, default=PLACEHOLDER)  # none: empty, version 0
    if not _put(rs, op.name, me, Stored(head.version + 1, head.pieces | {op.piece})):
        return False
    # `_drop_other`: the write stores under the shadow, or read a row there.
    drops = op.name == SHADOW or (variant != "drop_from_shadow_only" and _real(w.read[SHADOW]))
    if variant == "keep_other" or not drops:
        return True
    return _delete(rs, 1 - op.name, me)


def _moved(
    s: State, rs: list[Row], i: int, stage: str, read: tuple[Stored | None, ...] = ()
) -> State:
    """State `s` over the rows `rs`, its writer `i` at `stage` with the rows its read
    returned."""
    w = s.writers[i]._replace(stage=stage, read=read)
    return s._replace(rows=tuple(rs), writers=_with(s.writers, i, w))


def _explore(
    variant: str, start: tuple[Stored | None, ...], value: Pieces | None
) -> tuple[bool, str | None, int]:
    stmts = variant if variant in ("do_nothing", "no_placeholder") else "upsert_lock"
    first = {"upsert_lock": "lock", "do_nothing": "ins", "no_placeholder": "sel"}[stmts]
    init = State(tuple(Row(stored) for stored in start), (), value, 0)
    seen_states: set[State | str] = {init}
    queue: deque[State | str] = deque([init])

    def steps(s: State) -> list[State | str]:
        """The states one statement on from `s`, or the guarantee it breaks."""
        out: list[State | str] = []
        if s.started < PG_WRITERS:
            for op in (*(Op("a", s.started, name) for name in NAMES), DELETE):
                writer = Writer(s.started, op, first)
                out.append(s._replace(writers=(*s.writers, writer), started=s.started + 1))
        for i, w in enumerate(s.writers):
            rest = s.writers[:i] + s.writers[i + 1 :]
            if w.stage != "commit":  # a stop before COMMIT rolls back
                out.append(s._replace(rows=_released(s.rows, w.wid), writers=rest))
            rs = list(s.rows)
            if w.stage == "lock":
                name = w.op.name if variant == "lock_home" and w.op.kind == "a" else NAMESPACE
                row = s.rows[name]
                if row.owner is None:
                    rs[name] = (
                        Row(row.committed, w.wid, "lock", row.committed)
                        if row.committed is not None
                        else Row(None, w.wid, "ins", PLACEHOLDER)
                    )
                    out.append(_moved(s, rs, i, "sel"))
            elif w.stage == "ins":
                row = s.rows[NAMESPACE]
                if row.owner is None and row.committed is None:
                    rs[NAMESPACE] = Row(None, w.wid, "ins", PLACEHOLDER)
                    out.append(_moved(s, rs, i, "sel"))
                elif row.owner is None or row.kind == "lock":
                    out.append(_moved(s, rs, i, "sel"))
            elif w.stage == "sel":
                read = _select(rs, w.wid)
                if read is not None:
                    if all(r.owner != w.wid for r in rs):
                        out.append(NOROW)
                    else:
                        out.append(_moved(s, rs, i, "change", read))
            elif w.stage == "change":
                done = _change(variant, rs, w)
                if done is None:  # deleted: false, rolls back
                    out.append(s._replace(rows=_released(s.rows, w.wid), writers=rest))
                elif done:
                    out.append(_moved(s, rs, i, "commit"))
            else:  # COMMIT lands, its answer heard or lost
                rs = [Row(r.tentative) if r.owner == w.wid else r for r in s.rows]
                if sum(r.committed is not None for r in rs) > 1:
                    out.append(ONE)
                else:
                    out.append(State(tuple(rs), rest, applied(s.replay, w.op), s.started))
        return out

    while queue:
        s = queue.popleft()
        if isinstance(s, str):  # a broken guarantee
            return False, s, len(seen_states)
        if not s.writers and _held(s.rows) != s.replay:
            return False, LOST, len(seen_states)
        for nxt in steps(s):
            if nxt not in seen_states:
                seen_states.add(nxt)
                queue.append(nxt)
    return True, None, len(seen_states)


def test_the_design_holds() -> None:
    ok, why, states = run()
    assert ok, why
    assert states > 1000


def test_each_broken_variant_breaks_its_guarantee() -> None:
    for variant, guarantees in BROKEN.items():
        ok, why, _ = run(variant)
        assert not ok and why in guarantees, (variant, why)


if __name__ == "__main__":
    holds, broken, n = run()
    print("design:", "PASS" if holds else f"FAIL {broken}", f"({n} states)")
    for v in BROKEN:
        vok, vwhy, vn = run(v)
        print(f"  {v}:", "holds" if vok else f"refuted ({vwhy})", f"({vn} states)")
