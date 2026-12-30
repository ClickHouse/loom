"""One bounded team maintenance pass. A preview runs the same selection without writes."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import server.memory.store as store
from server.core import audit_label
from server.core.ch import sequential_reads
from server.identity.app import namespace_classification, registration
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app.sources import is_personal_namespace
from server.memory.api.models_apply import MemoryApplyInput
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import proposals
from server.memory.app.apply_ops import handle_memory_apply
from server.memory.app.curation import handle_memory_history
from server.memory.app.provenance import acting_as, hold_mark
from server.memory.app.query import handle_memory_list
from server.memory.domain import lock, protection
from server.memory.domain.proposal_policy import CuratorMaintenance, parse_policy
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator, protection_gate
from server.memory.store.key_write_lock import key_lock_for
from server.memory.store.rows import version_over
from server.observability import audit
from server.settings import settings
from server.tasks.api.models_run import RunListInput
from server.tasks.app.run import handle_run_list

_ACTOR = "process:curator"
_SHARED = {"agent": "*", "user_id": "-", "session_id": "-"}

_LIMIT = 200  # not a setting: the rows one page of the pass's own reads asks for


def _identity(org: str, namespace: str, entry: Any) -> dict[str, str]:
    return dict(
        _SHARED, org=org, namespace=namespace, agent=entry.agent, memory_key=entry.memory_key
    )


def _eligible(entry: Any, rule: CuratorMaintenance) -> bool:
    return (
        entry.user_id == entry.session_id == "-"
        and entry.agent not in ("", "*")
        and entry.fact_scope == "everywhere"
        and entry.memory_key.startswith(rule.key_prefix)
        and not entry.expires_at
        and not entry.sensitivity
        and bool(entry.content_sha256)
        and not any(
            tag.startswith(("private-to:", "window-expires:", "set-aside:", "clean-up:"))
            for tag in entry.tags
        )
    )


async def _head(org: str, namespace: str, entry: Any) -> Any:
    row = await store.get_by_id(
        entry.memory_id,
        org=org,
        namespace=namespace,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
    )
    if (
        row is None
        or lock.effective_mode(row)
        or row.namespace != namespace
        or row.agent != entry.agent
        or row.user_id != "-"
        or row.session_id != "-"
        or row.memory_key != entry.memory_key
        or row.version != entry.version
        or row.status != entry.status
    ):
        return None
    return row


async def _expire(org: str, ns: str, entry: Any, days: int, preview: bool) -> bool:
    scope = _identity(org, ns, entry)
    key = scope.pop("memory_key")
    reason = (
        entry.memory_type
        if entry.memory_type in ("preference", "episodic")
        else "bypassed proposal"
    )
    result = await handle_memory_apply(
        MemoryApplyInput.model_validate(
            {
                **scope,
                "action": "expire",
                "dry_run": preview,
                "reason": f"Team review - {reason}",
                "target": {"rows": [{"memory_key": key, "version": str(entry.version)}]},
                "expire": {"ttl_seconds": days * 86400, "on_expire": "demote"},
            }
        )
    )
    return (
        len(result.rows) == 1
        and result.rows[0].memory_id == entry.memory_id
        and (
            result.rows[0].status == ("would_apply" if preview else "applied")
            and not any((result.rows[0].verified, result.rows[0].pinned, result.rows[0].has_files))
        )
    )


async def _reject(org: str, ns: str, entry: Any) -> bool:
    key = entry.memory_key
    decisions = await proposals.decide(
        org,
        ns,
        [key],
        "reject",
        actor=_ACTOR,
        decider=proposals.INTERNAL,
        reason="Team maintenance rule for personal preferences",
        approved_sha256={key: entry.content_sha256},
        reviewed_heads={key: (entry.memory_id, entry.version)},
    )
    return len(decisions) == 1 and decisions[0].decided


async def _history(org: str, ns: str, entry: Any) -> list[Any]:
    result = await handle_memory_history(
        MemoryHistoryInput.model_validate({**_identity(org, ns, entry), "limit": 500})
    )
    rows = result.rows
    if (
        not rows
        or result.next_cursor
        or rows[0].version != entry.version
        or any(v.withheld or v.memory_id != entry.memory_id or not v.written_at for v in rows)
        or rows[-1].written_at is None
        or rows[-1].written_at.replace(microsecond=0) > entry.created_at.replace(microsecond=0)
    ):
        return []
    return list(rows)


async def _usage(
    org: str, namespace: str, entry: Any, now: datetime, days: int
) -> tuple[int, int] | None:
    sessions: set[str] = set()
    runs: set[str] = set()
    total = None
    for offset in range(0, 1000, _LIMIT):
        result = await handle_run_list(
            RunListInput.model_validate(
                {
                    "org": org,
                    "namespace": namespace,
                    **_SHARED,
                    "served_key": entry.memory_key,
                    "offset": offset,
                    "limit": _LIMIT,
                    "fields": ["run_id", "started_at", "session_id"],
                }
            )
        )
        if not result.coverage or not result.coverage.complete:
            return None
        if result.total is not None:
            total = result.total
        for run in result.runs:
            stamp = datetime.fromisoformat(run.started_at).replace(tzinfo=UTC)
            age = now - stamp
            if age > timedelta(days=30):
                return len(sessions), len(runs)
            if age >= timedelta(0):
                runs.add(run.run_id)
                if age <= timedelta(days=days) and run.session_id not in ("", "-"):
                    sessions.add(run.session_id)
        if total is not None and offset + len(result.runs) >= total:
            return len(sessions), len(runs)
        if len(result.runs) < _LIMIT:
            break
    return None


@dataclass
class _Pass:
    org: str
    ns: str
    rule: CuratorMaintenance
    check_stop: Callable[[], None]
    matched: int = 0
    changed: int = 0
    incomplete: bool = False

    async def current(self) -> bool:
        self.check_stop()
        # Read all write permissions together, without a cached classification.
        row = await registration.namespace_row(self.org, self.ns)
        return (
            settings.auth_actually_required()
            and row is not None
            and bool(row.get("active"))
            and row.get("kind") == "memory"
            and row.get("curator_mode") in ("findings", "assist")
            and row.get("classification") == "standard"
            and namespace_classification.config_classification(self.org, self.ns) == "standard"
            and not is_personal_namespace(
                self.ns, claimed_at_signup=row.get("owner_email") == self.ns
            )
            and parse_policy(row.get("proposal_policy")).maintenance == self.rule
        )

    async def consider(self, entry: Any) -> None:
        rule = self.rule
        if entry.status == "proposed":
            if entry.memory_type != "preference" or "reject_preferences" not in rule.actions:
                return
            if not await _head(self.org, self.ns, entry):
                return
            self.matched += 1
            if rule.mode == "apply" and await self.current():
                self.changed += int(await _reject(self.org, self.ns, entry))
            return

        if (
            entry.status != "active"
            or entry.pinned
            or entry.verified_by
            or entry.verification != "none"
        ):
            return
        action = "direct" if entry.memory_type in ("semantic", "fact") else entry.memory_type
        if action not in ("direct", "preference", "episodic") or action not in rule.actions:
            return
        if action == "direct":
            history = await _history(self.org, self.ns, entry)
            if not history or any(
                v.status != "active" or v.verified_by or v.pinned for v in history
            ):
                return
        head = await _head(self.org, self.ns, entry)
        if not head or str(head.expire_reason or "").startswith(
            "demoted on expiry: Team review - "
        ):
            return
        if not await _expire(self.org, self.ns, entry, rule.expiry_days, True):
            return
        self.matched += 1
        if rule.mode == "apply" and await self.current():
            if await _expire(self.org, self.ns, entry, rule.expiry_days, False):
                self.changed += 1
                await audit.emit(
                    "memory.apply",
                    org=self.org,
                    namespace=self.ns,
                    actor=_ACTOR,
                    subject={
                        "memory_id": entry.memory_id,
                        "content_sha256": entry.content_sha256,
                        "action": "expire",
                        **audit_label.subject_field(head),
                    },
                )

    async def pins(self, rows: list[Any]) -> None:
        rule = self.rule
        now = datetime.now(UTC)
        choices = []
        current = []
        for entry in rows:
            self.check_stop()
            if entry.status != "active" or entry.memory_type not in ("semantic", "fact"):
                continue
            if entry.pinned and "rotate" not in rule.actions:
                continue
            if len(entry.memory_key) > 2048:
                self.incomplete = True
                continue
            if not entry.pinned and (
                not entry.verified_by or entry.verification not in ("human", "process")
            ):
                continue
            history = await _history(self.org, self.ns, entry)
            if not history or (
                not entry.pinned and not any(v.status == "proposed" for v in history)
            ):
                continue
            usage = await _usage(self.org, self.ns, entry, now, rule.pin_days)
            if usage is None:
                self.incomplete = True
                continue
            sessions, runs = usage
            if not entry.pinned:
                if sessions >= rule.pin_sessions and await _head(self.org, self.ns, entry):
                    choices.append((-sessions, entry.memory_id, runs, entry))
            elif "rotate" in rule.actions:
                since = history[0].written_at
                for old in history:
                    if not old.pinned:
                        break
                    since = old.written_at
                if runs and now - since.replace(tzinfo=UTC) >= timedelta(days=rule.convert_days):
                    continue
                head = await _head(self.org, self.ns, entry)
                if head and head.pinned_by == protection.AGENT:
                    current.append((runs, entry.memory_id, entry))

        count = await self.pin_count()
        if count > rule.pin_cap:
            return
        current.sort(reverse=True)
        for _, _, runs, candidate in sorted(choices):
            if self.matched >= rule.max_changes:
                return
            old = None
            if count == rule.pin_cap:
                if not current or current[-1][0] >= runs:
                    continue
                old = current.pop()[2]
            self.matched += 1
            if rule.mode == "preview" or await self.pin(candidate, old, count):
                count += int(old is None)
                self.changed += int(rule.mode == "apply")

    async def pin_count(self) -> int:
        return len(
            await curator.pinned_rows(
                self.org, self.ns, statuses=SERVED_STATUSES, limit=self.rule.pin_cap + 1
            )
        )

    async def pin(self, candidate: Any, old: Any, count: int) -> bool:
        # A rotation carries both exact versions in one batch. Never lift a person's pin.
        if await hold_mark() != protection.AGENT:
            return False
        entries = [candidate] if old is None else [candidate, old]
        async with AsyncExitStack() as locks:
            for entry in sorted(entries, key=lambda e: e.memory_key):
                await locks.enter_async_context(
                    key_lock_for(
                        **_identity(self.org, self.ns, entry),
                        what="team maintenance",
                        operation="memory.pin",
                    )
                )
            heads = []
            changes = []
            for entry in entries:
                head = await _head(self.org, self.ns, entry)
                if not head or (entry is old and head.pinned_by != protection.AGENT):
                    return False
                heads.append(head)
                changes.append(
                    store.build_memory_version_row(
                        head,
                        version=version_over(head),
                        updated_at=store.written_now(),
                        pinned=entry is candidate,
                        pinned_by=protection.AGENT if entry is candidate else "",
                    )
                )
            if await self.pin_count() != count or not await self.current():
                return False

            async def record() -> None:
                for head, change in zip(heads, changes, strict=True):
                    await audit.emit(
                        "memory.pin" if change["pinned"] else "memory.unpin",
                        org=self.org,
                        namespace=self.ns,
                        actor=_ACTOR,
                        subject={
                            "memory_id": str(head.memory_id),
                            "version": str(change["version"]),
                            "content_sha256": head.content_sha256,
                            **audit_label.subject_field(head),
                        },
                    )

            await store.insert_versions_over_heads(changes, heads, exact=True, landed=record)
            return True

    async def scan(self) -> None:
        if not await self.current():
            return
        result = await handle_memory_list(
            MemoryListInput.model_validate(
                {
                    **_SHARED,
                    "org": self.org,
                    "namespace": self.ns,
                    "prefix": self.rule.key_prefix,
                    "include_proposed": True,
                    "limit": _LIMIT,
                }
            )
        )
        if result.truncated:
            self.incomplete = True
            return
        keys = Counter(e.memory_key for e in result.entries)
        entries = [e for e in result.entries if keys[e.memory_key] == 1 and _eligible(e, self.rule)]
        for entry in entries:
            self.check_stop()
            if self.matched >= self.rule.max_changes:
                return
            await self.consider(entry)
        if "pin" in self.rule.actions and self.matched < self.rule.max_changes:
            await self.pins(entries)


async def maintain(
    org: str, ns: str, seconds: float, check_stop: Callable[[], None]
) -> dict[str, int]:
    """Only the namespace lease holder calls this, inside the scheduled pass budget."""
    if seconds <= 0 or not settings.auth_actually_required():
        return {}
    rule = (await proposals.policy_for(org, ns, fresh=True)).maintenance
    if not rule or rule.mode == "paused":
        return {}
    work = _Pass(org, ns, rule, check_stop)
    with sequential_reads(), acting_as(_ACTOR), protection_gate.judged_as_agent():
        try:
            async with asyncio.timeout(seconds):
                await work.scan()
        except TimeoutError:
            work.incomplete = True
    return {
        "preview": int(rule.mode == "preview"),
        "matched": work.matched,
        "changed": work.changed,
        "skipped": work.matched - work.changed if rule.mode == "apply" else 0,
        "incomplete": int(work.incomplete),
    }
