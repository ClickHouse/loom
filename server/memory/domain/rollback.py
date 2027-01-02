"""Point-in-time rollback of a namespace's memory heads.

Pure planning over two views of the same keys:

* the head each key has NOW (loom.memory FINAL), and
* the version each key had AT the target instant (loom.memory_versions): its
  highest version AT OR BEFORE it (`version <= version_at`), or, where an
  `anonymize` expiry wrote a version of the key after that one, the newest
  version that carries the expiry's marker, the marker a read as of the
  instant answers for the key.

`version` on loom.memory is a wall-clock epoch-ns stamp taken at write
time (`memory_repo.next_version`), so "the head as of T" is exactly "the
largest version ≤ T_ns", where T_ns is the last nanosecond of T's microsecond
(`server.core.past_time.record_bound_ns`). That is head-state rollback: each key returns to
the row it had at T, or to the version an `anonymize` expiry wrote of it
since. A key whose row at T holds text that such an expiry covers under the
key's other name, the namespace or its derived shadow, is left as it is
(`withheld_then`). It is not exact-state rollback — derived aggregates and
embeddings are regenerated from the reinstated heads by the existing
workers, not restored byte-for-byte. The planner never sees ClickHouse; the
handler feeds it join rows and applies the plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RollbackAction:
    """One key's move. `action` is `reinstate` (re-insert the key's version
    at T as the new head: the one it had then, or the one an `anonymize` expiry
    wrote of it since) or `remove` (tombstone the live head under its
    own label: the key did not exist at T as the caller reads it, or its version
    then is a delete the caller reads under a head it does not)."""

    agent: str
    user_id: str
    session_id: str
    memory_key: str
    action: str
    version_from: int
    version_to: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_key": self.memory_key,
            "agent": self.agent,
            "action": self.action,
            "version_from": self.version_from,
            "version_to": self.version_to,
        }


# A key of a namespace's memory, as its tables sort it after the namespace: (agent,
# user_id, session_id, memory_key).
Key = tuple[str, str, str, str]


@dataclass(frozen=True)
class Page:
    """The keys of a pass over the keys of a name whose rows the caller may not read whole
    (`namespace_rollback.roll_back_apart`) that one read takes, in key order: those past
    `after` (None: from the first) up to and including `upto` (None: to the last)."""

    after: Key | None = None
    upto: Key | None = None


@dataclass
class RollbackPlan:
    reinstate: list[RollbackAction] = field(default_factory=list)
    remove: list[RollbackAction] = field(default_factory=list)
    # Keys of a name whose rows the caller may not read whole that come into its reads,
    # the version at T read and the head not, each a reinstate with no version it replaces,
    # written apart by their history.
    seen: list[RollbackAction] = field(default_factory=list)
    # How many keys come into the caller's reads, every one the read counted, those past
    # its bound too (`seen` names those it returned).
    seen_reinstate: int = 0
    # Keys whose versions exist at T but that have no head row now: the row
    # was hard-deleted (erasure) — a rollback must not resurrect it.
    skipped_no_head: int = 0
    # Keys created after T that are already tombstoned: nothing to do. Of a name whose
    # rows the caller may not read whole, also a key whose head the caller reads is a
    # delete over a version then it does not read. And a key whose version then an
    # `anonymize` expiry covers under the key's other name, left as it is, where the
    # change read returns it (`withheld_then`).
    skipped_already_gone: int = 0
    # Keys whose head only a person may change.
    skipped_protected: int = 0

    @property
    def changes(self) -> int:
        return len(self.reinstate) + len(self.remove)

    def shown(self, action: str) -> int:
        """The keys the caller sees take `action`: those the call writes, and those that
        come into its reads (`seen_reinstate`)."""
        if action == "reinstate":
            return len(self.reinstate) + self.seen_reinstate
        return len(self.remove)


def plan_rollback(
    rows: list[dict[str, Any]], *, limit: int | None = None, as_seen: bool = True
) -> RollbackPlan:
    """Turn the FULL OUTER JOIN of heads-now and heads-at-T into a plan of its first
    `limit` rows (every row without), with the counts each row carries over the whole read,
    taken from its first row: those past the limit count too.

    Each row carries the identity tuple + memory_key and:
      version_now      head version now, 0 when the key has no head row
      tombstoned_now   1 when that head is a tombstone
      version_at       the key's version at T: its highest version ≤ T, or the newest
                       version above it that carries an `anonymize` expiry's marker;
                       0 when the key did not exist at T, or was a delete at T under
                       such a version, which is of a life begun since
      protected_now    1 when only a person may change that head: the key stays
      protected        how many keys that differ are, on every row
      tombstoned_then  1 when the version then is a tombstone
      seen_now, seen_at  of a name whose rows the caller may not read whole, whether
                       it reads the head and the version then; a key with both rows of
                       which it reads the version then is one that comes into its reads
                       (`seen`), and one of which it reads the head is one created after
                       T to it: removed under its head's label, or gone already when the
                       head is a delete
      seen_reinstate   how many keys of which the caller reads the version then alone
                       come into its reads, on every row
      withheld_then    1 when the version then is live, carries no marker and is at or
                       below a version that carries one under the key's other name: the
                       key is left as it is, counted with the keys gone already
    Without `as_seen` (the pass that writes the keys apart, whose heads the caller does
    not read), a key is planned by its history, but one whose version then is a delete the
    caller reads: its head is removed under its own label, since that delete written again
    would be a row the caller reads of a key it is not told of.
    Rows where the two versions agree are already filtered by the query but
    are tolerated here.
    """
    first = rows[0] if rows else {}
    plan = RollbackPlan(
        skipped_protected=int(first.get("protected") or 0),
        seen_reinstate=int(first.get("seen_reinstate") or 0),
    )
    for r in rows[:limit]:
        if r.get("protected_now"):
            continue
        v_now = int(r.get("version_now") or 0)
        v_at = int(r.get("version_at") or 0)
        tomb_now = bool(int(r.get("tombstoned_now") or 0))
        ident = (
            str(r.get("agent") or ""),
            str(r.get("user_id") or "-"),
            str(r.get("session_id") or "-"),
            str(r.get("memory_key") or ""),
        )
        if v_at == v_now:
            continue
        if r.get("withheld_then"):
            # A read of the past withholds the version then: no plan puts it back.
            plan.skipped_already_gone += 1
            continue
        if v_at == 0:
            # Did not exist at T.
            if v_now == 0 or tomb_now:
                plan.skipped_already_gone += 1
                continue
            plan.remove.append(RollbackAction(*ident, "remove", v_now, 0))
            continue
        if v_now == 0:
            plan.skipped_no_head += 1
            continue
        seen_now, seen_at = bool(r.get("seen_now")), bool(r.get("seen_at"))
        if as_seen and "seen_now" in r and seen_now != seen_at:
            if seen_at:
                # Back into the caller's reads: the pass writes it by the head it does not
                # read, and the shown move names no version it replaces.
                plan.seen.append(RollbackAction(*ident, "reinstate", 0, v_at))
            elif tomb_now:
                # A delete over a version the caller does not read: gone already, as a key
                # created after T and deleted since is.
                plan.skipped_already_gone += 1
            else:
                # Out of the caller's reads: a key created after T to it, tombstoned under
                # the head's label as one is. Its version then is not written back over a
                # head the caller reads: the key's head would be one it does not read, which
                # drops the key from its history where a key created since lists the delete.
                plan.remove.append(RollbackAction(*ident, "remove", v_now, 0))
            continue
        if not as_seen and seen_at and int(r.get("tombstoned_then") or 0):
            plan.remove.append(RollbackAction(*ident, "remove", v_now, 0))
            continue
        plan.reinstate.append(RollbackAction(*ident, "reinstate", v_now, v_at))
    return plan
