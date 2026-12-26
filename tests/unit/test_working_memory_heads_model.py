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
that keeps the block's row under the name it did not write (`keep_other`), and the lock
taken under the name the write stores under (`lock_home`: two first writes under the two
names do not queue, and the later one deletes the earlier one's row).

Runs under `python3 -I tests/unit/test_working_memory_heads_model.py` as well as under
pytest.
"""

from __future__ import annotations

from collections import deque

OLD_WRITES = 2  # the earlier build's writes before the stop
PG_WRITERS = 3
NAMESPACE, SHADOW = NAMES = (0, 1)  # the block's namespace, then its derived shadow
PLACEHOLDER = (0, frozenset())

NOROW = "NOROW: a write's lock statements ended with no row to change"
ONE = "ONE: a write's commit left the block more than one row"
LOST = "LOST: the block Postgres holds is not the replay of the writes that committed"

# Each broken variant, and the guarantee it must break.
BROKEN = {
    "no_copy": LOST,
    "copy_tombstone": LOST,
    "do_nothing": NOROW,
    "no_placeholder": NOROW,
    "keep_other": ONE,
    "lock_home": LOST,
}


def applied(value: frozenset[int] | None, op: tuple) -> frozenset[int] | None:
    """The block's pieces after the committed write `op` over `value`; None once deleted."""
    return (value or frozenset()) | {op[1]} if op[0] == "a" else None


def _with(t: tuple, i: int, item: object) -> tuple:
    return tuple(item if j == i else x for j, x in enumerate(t))


def _served(heads: tuple) -> tuple | None:
    """The earlier build's head over its rows by name, each (version, pieces, tombstoned):
    the newest, a live row before a tombstone of its version; None when that is a tombstone."""
    top = max((h for h in heads if h), key=lambda h: (h[0], not h[2]), default=None)
    return None if top is None or top[2] else top


def _old_writes(heads: tuple, op: tuple) -> list[tuple[tuple, bool]]:
    """The rows by name the earlier build's write `op` can leave over `heads`, each with
    whether it committed: an append's row lands with or without the tombstone of the other
    name's live row, and a delete tombstones every live row; either may stop before its
    first insert, and a delete of a missing block writes nothing."""
    version = max((h[0] for h in heads if h), default=0) + 1
    ends = [(heads, False)]
    if op[0] == "a":
        _, piece, name = op
        served = _served(heads)
        landed = _with(
            heads, name, (version, (served[1] if served else frozenset()) | {piece}, False)
        )
        ends.append((landed, True))  # the tombstone lost, or none to write
        other = heads[1 - name]
        if other and not other[2]:
            ends.append((_with(landed, 1 - name, (version, other[1], True)), True))
    elif any(h and not h[2] for h in heads):
        ends.append((tuple((version, h[1], True) if h and not h[2] else h for h in heads), True))
    return ends


def _old_build() -> set[tuple]:
    """Every (rows by name, replay of the committed writes) the earlier build can leave."""
    ends: set[tuple] = set()
    frontier: set[tuple] = {((None, None), None)}
    for n in range(OLD_WRITES):
        ends |= frontier
        ops = (*(("a", -1 - n, name) for name in NAMES), ("d",))
        frontier = {
            (after, applied(value, op) if committed else value)
            for heads, value in frontier
            for op in ops
            for after, committed in _old_writes(heads, op)
        }
    return ends | frontier


def _copied(heads: tuple, variant: str) -> tuple:
    """The rows by name the boot copy commits: (version, pieces), or None."""
    return tuple(
        None
        if h is None or variant == "no_copy" or (h[2] and variant != "copy_tombstone")
        else (h[0], h[1])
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


def _real(row: tuple | None) -> bool:
    return row is not None and row[0] != PLACEHOLDER[0]


def _held(rows: tuple) -> frozenset[int] | str | None:
    """The block Postgres holds at rest: its newest row's pieces, the placeholder left out."""
    real = [r[0] for r in rows if _real(r[0])]
    if not real:
        return None
    top = max(v for v, _ in real)
    newest = [pieces for v, pieces in real if v == top]
    return newest[0] if len(newest) == 1 else "two rows at one version"


def _released(rows: tuple, wid: int) -> tuple:
    """The rows once writer `wid` rolled back."""
    return tuple((r[0], None, None, None) if r[1] == wid else r for r in rows)


def _select(rs: list, me: int) -> tuple | None:
    """SELECT ... FOR UPDATE under both names by `me`, which locks each row it reads in
    `rs`: the rows it reads by name, or None while it waits."""
    seen = []
    for name, (committed, owner, kind, tent) in enumerate(rs):
        if owner == me:
            seen.append(tent)
        elif owner is None:
            if committed is not None:
                rs[name] = (committed, me, "lock", committed)
            seen.append(committed)
        elif kind == "ins":
            seen.append(None)  # another transaction's uncommitted insert
        else:
            return None
    return tuple(seen)


def _put(rs: list, name: int, me: int, row: tuple) -> bool:
    """INSERT ... ON CONFLICT DO UPDATE of the block under `name` by `me`; False while it
    waits."""
    committed, owner, kind, _ = rs[name]
    if owner not in (None, me):
        return False
    if owner == me:
        kind = "ins" if kind == "ins" else "upd"
    else:
        kind = "upd" if committed is not None else "ins"
    rs[name] = (committed, me, kind, row)
    return True


def _delete(rs: list, name: int, me: int) -> bool:
    """DELETE of the block under `name` by `me`; False while it waits."""
    committed, owner, kind, _ = rs[name]
    if owner == me:
        rs[name] = (committed, me, "ins" if kind == "ins" else "del", None)
    elif owner is None:
        if committed is not None:
            rs[name] = (committed, me, "del", None)
    elif kind != "ins":
        return False
    return True


def _change(variant: str, rs: list, me: int, op: tuple, seen: tuple) -> bool | None:
    """The write's statements after its read, on `rs`: False while one waits, None for a
    delete that read no row (it rolls back)."""
    real = [r for r in seen if _real(r)]
    if op[0] == "d":
        return None if not real else _delete(rs, NAMESPACE, me) and _delete(rs, SHADOW, me)
    _, piece, home = op
    head = max(real, key=lambda r: r[0], default=None)
    row = (max((r[0] for r in real), default=0) + 1, (head[1] if head else frozenset()) | {piece})
    if not _put(rs, home, me, row):
        return False
    if variant == "keep_other" or (home == NAMESPACE and not _real(seen[SHADOW])):
        return True
    return _delete(rs, 1 - home, me)


def _moved(s: tuple, rs: list, i: int, stage: str, read: tuple | None = None) -> tuple:
    """State `s` over the rows `rs`, its writer `i` at `stage` with the rows its read
    returned."""
    _, writers, value, started = s
    wid, op, _, _ = writers[i]
    return (tuple(rs), _with(writers, i, (wid, op, stage, read)), value, started)


def _explore(
    variant: str, start: tuple, value: frozenset[int] | None
) -> tuple[bool, str | None, int]:
    stmts = variant if variant in ("do_nothing", "no_placeholder") else "upsert_lock"
    first = {"upsert_lock": "lock", "do_nothing": "ins", "no_placeholder": "sel"}[stmts]
    # (rows, writers, replay, started): a row is (committed, owner, kind, tentative) by name,
    # committed and tentative (version, pieces) or None, kind what the owner did: ins (its
    # insert, which no other transaction sees), lock, upd or del; a writer is (id, op,
    # stage, the rows its read returned).
    init = (tuple((row, None, None, None) for row in start), (), value, 0)
    seen_states = {init}
    queue = deque([init])

    def steps(s: tuple) -> list[tuple]:
        rows, writers, value, started = s
        out: list[tuple] = []
        if started < PG_WRITERS:
            for op in (*(("a", started, name) for name in NAMES), ("d",)):
                out.append((rows, (*writers, (started, op, first, None)), value, started + 1))
        for i, (wid, op, stage, seen) in enumerate(writers):
            rest = writers[:i] + writers[i + 1 :]
            if stage != "commit":  # a stop before COMMIT rolls back
                out.append((_released(rows, wid), rest, value, started))
            rs = list(rows)
            if stage == "lock":
                name = op[2] if variant == "lock_home" and op[0] == "a" else NAMESPACE
                committed, owner, _, _ = rows[name]
                if owner is None:
                    rs[name] = (
                        (committed, wid, "lock", committed)
                        if committed is not None
                        else (None, wid, "ins", PLACEHOLDER)
                    )
                    out.append(_moved(s, rs, i, "sel"))
            elif stage == "ins":
                committed, owner, kind, _ = rows[NAMESPACE]
                if owner is None and committed is None:
                    rs[NAMESPACE] = (None, wid, "ins", PLACEHOLDER)
                    out.append(_moved(s, rs, i, "sel"))
                elif owner is None or kind == "lock":
                    out.append(_moved(s, rs, i, "sel"))
            elif stage == "sel":
                read = _select(rs, wid)
                if read is not None:
                    if all(r[1] != wid for r in rs):
                        out.append((NOROW,))
                    else:
                        out.append(_moved(s, rs, i, "change", read))
            elif stage == "change":
                done = _change(variant, rs, wid, op, seen)
                if done is None:  # deleted: false, rolls back
                    out.append((_released(rows, wid), rest, value, started))
                elif done:
                    out.append(_moved(s, rs, i, "commit"))
            else:  # COMMIT lands, its answer heard or lost
                rs = [(r[3], None, None, None) if r[1] == wid else r for r in rows]
                if sum(r[0] is not None for r in rs) > 1:
                    out.append((ONE,))
                else:
                    out.append((tuple(rs), rest, applied(value, op), started))
        return out

    while queue:
        s = queue.popleft()
        if len(s) == 1:  # a broken guarantee
            return False, s[0], len(seen_states)
        rows, writers, value, _ = s
        if not writers and _held(rows) != value:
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
    for variant, guarantee in BROKEN.items():
        ok, why, _ = run(variant)
        assert not ok and why == guarantee, (variant, why)


if __name__ == "__main__":
    holds, broken, n = run()
    print("design:", "PASS" if holds else f"FAIL {broken}", f"({n} states)")
    for v in BROKEN:
        vok, vwhy, vn = run(v)
        print(f"  {v}:", "holds" if vok else f"refuted ({vwhy})", f"({vn} states)")
