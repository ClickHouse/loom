"""Point-in-time rollback of a namespace's memory heads.

Pure planning over two views of the same keys:

* the head each key has NOW (loom.memory FINAL), and
* the highest version each key had AT OR BEFORE the target instant
  (loom.memory_versions, `version <= version_at`).

`version` on loom.memory is a wall-clock epoch-ns stamp taken at write
time (`memory_repo.next_version`), so "the head as of T" is exactly "the
largest version ≤ T_ns", where T_ns is the last nanosecond of T's microsecond
(`server.core.past_time.record_bound_ns`). That is head-state rollback: each key returns to
the row it had at T. It is not exact-state rollback — derived aggregates
and embeddings are regenerated from the reinstated heads by
the existing workers, not restored byte-for-byte. The planner never sees
ClickHouse; the handler feeds it join rows and applies the plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from server.core.label_scope import label_identity
from server.memory.domain.labels import column, row_label


@dataclass(frozen=True)
class RollbackAction:
    """One key's move. `action` is `reinstate` (re-insert the version the
    key had at T as the new head) or `remove` (the key did not exist at T
    and is live now: tombstone it)."""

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


@dataclass
class RollbackPlan:
    reinstate: list[RollbackAction] = field(default_factory=list)
    remove: list[RollbackAction] = field(default_factory=list)
    # Keys whose versions exist at T but that have no head row now: the row
    # was hard-deleted (erasure) — a rollback must not resurrect it.
    skipped_no_head: int = 0
    # Keys created after T that are already tombstoned: nothing to do.
    skipped_already_gone: int = 0
    # Keys whose head only a person may change.
    skipped_protected: int = 0

    @property
    def changes(self) -> int:
        return len(self.reinstate) + len(self.remove)


def plan_rollback(rows: list[dict[str, Any]]) -> RollbackPlan:
    """Turn the FULL OUTER JOIN of heads-now and heads-at-T into a plan.

    Each row carries the identity tuple + memory_key and:
      version_now      head version now, 0 when the key has no head row
      tombstoned_now   1 when that head is a tombstone
      version_at       highest version ≤ T, 0 when the key did not exist at T
      protected_now    1 when only a person may change that head: the key stays
      protected        how many keys that differ are, on every row
    Rows where the two versions agree are already filtered by the query but
    are tolerated here.
    """
    plan = RollbackPlan(skipped_protected=int(rows[0].get("protected") or 0) if rows else 0)
    for r in rows:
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
        plan.reinstate.append(RollbackAction(*ident, "reinstate", v_now, v_at))
    return plan


def keeps_turn_links(historical: Any, head: Any) -> bool:
    """Whether a derived shadow's memory reinstated as `historical` over its key's `head`
    keeps its links to the turns a capture stored beside it in the shadow. A read follows
    a memory's links by its id and judges each turn by the version it reads, so a link a
    later capture wrote must not be read under an earlier version that admits more
    readers. A revision's label keeps every entry and removal of the version it replaces,
    so the head's label holds those of every label the memory's links were written under,
    and `historical` keeps them when its label holds every entry and removal of the head's
    and, where the head's label carries items, its label set too. It keeps none as a deletion,
    which no read serves but a later revision of the memory, under either name, would read
    them under its own label, nor as another memory than the head's, whose later versions
    are not read here."""
    if column(historical, "tombstoned_at") is not None:
        return False
    if str(column(historical, "memory_id")) != str(column(head, "memory_id")):
        return False
    (entries, removed), (held_entries, held_removed) = row_label(historical), row_label(head)
    if not (set(held_entries) <= set(entries) and set(held_removed) <= set(removed)):
        return False
    set_id = int(column(head, "label_set_id") or 0)
    carries_items = set_id != label_identity(held_entries, 0)
    return not carries_items or int(column(historical, "label_set_id") or 0) == set_id
