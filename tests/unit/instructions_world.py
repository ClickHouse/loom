"""A world for memory.instructions_plan: `World` replaces the store, the head reads, the
served-days read, the out-of-date read, the embedder and the namespace checks, and keeps the
memories, their refs, their event flags and the token's reach in memory.

    from tests.unit.instructions_world import world as world  # the fixture

    async def test_x(world: World) -> None:
        world.memory(1)
        out = await plan()
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope
from server.core.naming import target_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.api.models_instructions import InstructionsPlanInput, InstructionsPlanOutput
from server.memory.app import instructions, instructions_plan
from server.memory.app.embedder_calibration import CalibrationResult
from server.memory.app.event_ref_reads import Marked, TrunkReach
from server.memory.app.reinforcement import Folded, FoldKey
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.instruction_lines import marker_for
from server.memory.store.instructions import LeftOutHead, Located, LocateTooBroad, RefRow, RepoRefs
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.operations.base import Role
from tests.unit.event_ref_fakes import marked_head

ORG = "acme"
TAG = "repo:0123456789"
USER = (TAG, "source:claude-code", "source_role:user")
ASSISTANT = (TAG, "source:claude-code", "source_role:assistant")
RULE = "Run make check before a push."
_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")


def mid(i: int) -> str:
    return f"{i:08x}-aaaa-4bbb-8ccc-dddddddddddd"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def mark(i: int, value: str) -> str:
    return marker_for(mid(i), sha(value))


def line(i: int, value: str) -> str:
    return f"- {value} <!-- {mark(i, value)} -->"


@dataclass
class World:
    """The memories a locate finds, their current versions, the refs, and the token."""

    located: list[Located] = field(default_factory=list)
    heads: dict[tuple[str, ...], MemoryRow] = field(default_factory=dict)
    refs: dict[tuple[str, str], RefRow] = field(default_factory=dict)
    served: dict[str, int] = field(default_factory=dict)
    readable: set[str] = field(default_factory=lambda: {"P"})
    unverified: set[str] = field(default_factory=set)
    taken_up: list[str] = field(default_factory=list)
    scope: ReadFilters = WHOLE_NAMESPACE
    too_broad: bool = False
    # The names whose refs pass the refs read's cap.
    refs_over: frozenset[str] = frozenset()
    fake_embedder: bool = True
    embed_error: Exception | None = None
    # The embedder's width. Axis 0 is shared by the texts in `same`; every other text keeps
    # the axis it first got (`axes`) in every later call, so a plan's calls, one per
    # namespace, answer in one space. 512 holds every text of a plan: at most 400 startup
    # lines and 30 rules (`MAX_RULE_LINES`; `limit` and `_LOOKAHEAD`).
    dim: int = 512
    axes: dict[str, int] = field(default_factory=dict)
    # Texts embedded to one shared vector: the close-match tier reads them as equal.
    same: set[str] = field(default_factory=set)
    # text -> its cosine with the shared vector of `same`
    near: dict[str, float] = field(default_factory=dict)
    # The calibration the plan resolves for every namespace; None: calibration is off.
    calibration: CalibrationResult | None = None
    embedded: list[list[str]] = field(default_factory=list)
    served_reads: list[list[str]] = field(default_factory=list)
    # The identity keys each read of heads by key asked for, and each read of their label
    # columns alone.
    head_reads: list[list[tuple[str, ...]]] = field(default_factory=list)
    label_reads: list[list[tuple[str, ...]]] = field(default_factory=list)
    # What changes the memories after a read of label columns: the first after the first
    # read, and so on.
    after_label_read: list[Callable[[], None]] = field(default_factory=list)
    # memory_key -> its folded score, the memory it was folded for and the name that memory
    # is stored in, and the keys each read of the scores asked for
    folded: dict[str, tuple[int, str, str]] = field(default_factory=dict)
    folded_reads: list[list[str]] = field(default_factory=list)
    outcomes: list[str] = field(default_factory=list)
    # The repository the refs belong to.
    tag: str = TAG
    # memory id -> the event that makes it out of date
    flags: dict[str, EventFlag] = field(default_factory=dict)
    # namespace -> how its out-of-date read fails: the exception it raises, or "full"
    # for a read that came back full ([], True)
    ood_failure: dict[str, Exception | str] = field(default_factory=dict)
    # each out-of-date read: (namespace, keys, limit, where)
    ood_reads: list[tuple[str, tuple[str, ...], int, Callable[[Mapping[str, Any]], bool]]] = field(
        default_factory=list
    )
    # The label sets each read of the rules left out for their items asked for.
    restricted_reads: list[dict[str, set[int]]] = field(default_factory=list)

    def memory(
        self,
        i: int,
        value: Any = RULE,
        *,
        ns: str = "P",
        tags: tuple[str, ...] = USER,
        status: str = "active",
        user_id: str = "-",
        session_id: str = "-",
        key: str = "",
        memory_id: str = "",
        located: bool = True,
        reinforcement: int = 0,
        updated_days_ago: int = 1,
        **head: Any,
    ) -> MemoryRow:
        """A memory of `ns`: as a locate finds it (unless `located` is false) and its head."""
        memory_id = memory_id or mid(i)
        key = key or f"rules/k{i}"
        row = MemoryRow(
            memory_id=memory_id,
            org=ORG,
            namespace=ns,
            agent="a",
            user_id=user_id,
            session_id=session_id,
            memory_key=key,
            memory_type=head.pop("memory_type", "preference"),
            value=value,
            confidence=1.0,
            version=1,
            pinned=head.pop("pinned", False),
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
            expires_at=head.pop("expires_at", None),
            tags=list(tags),
            status=status,
            content_sha256=sha(value) if isinstance(value, str) else "",
            source_class=head.pop("source_class", "asserted"),
            **head,
        )
        self.heads[(ORG, ns, "a", user_id, session_id, key)] = row
        if located:
            self.located.append(
                Located(
                    namespace=ns,
                    agent="a",
                    user_id=user_id,
                    session_id=session_id,
                    memory_key=key,
                    memory_id=memory_id,
                    tags=tags,
                    status=status,
                    live=status != "tombstoned",
                    pinned=row.pinned,
                    reinforcement_count=reinforcement,
                    updated_at=datetime(2026, 12, 10) - timedelta(days=updated_days_ago),
                )
            )
        return row

    def revise(self, i: int, ns: str = "P", **changes: Any) -> None:
        """A new current version of memory `i`."""
        key = next(k for k, r in self.heads.items() if r.memory_id == mid(i) and k[1] == ns)
        if "value" in changes:
            changes["content_sha256"] = sha(changes["value"])
        self.heads[key] = self.heads[key].model_copy(update=changes)

    def ref(self, i: int, value: str = RULE, *, ns: str = "P", **kw: Any) -> RefRow:
        head = next(r for r in self.heads.values() if r.memory_id == mid(i))
        row = RefRow(
            namespace=ns,
            memory_id=mid(i),
            agent="a",
            user_id=head.user_id,
            session_id="-",
            memory_key=head.memory_key,
            **({"content_sha8": sha(value)[:8], "path": "AGENTS.md", "version": 1} | kw),
        )
        self.refs[row.key] = row
        return row

    # ---- the replaced store, reads and checks

    async def locate_repo_keys(
        self, org: str, namespaces: list[str], tag: str, *, scope: ReadFilters, cap: int
    ) -> list[Located]:
        if self.too_broad:
            raise LocateTooBroad("Code: 158. DB::Exception: Limit for rows exceeded")
        return [
            r
            for r in self.located
            # A namespace's rows, and those of its derived shadow.
            if target_of(r.namespace) in namespaces
            and tag in r.tags
            and (not scope.narrowed or r.user_id == scope.user_id)
        ][:cap]

    async def locate_per_item_keys(
        self,
        org: str,
        sets: Mapping[str, frozenset[int]],
        tag: str,
        *,
        user_id: str,
        scope: ReadFilters,
        cap: int,
    ) -> list[LeftOutHead]:
        """The live, active heads of the shadows `sets` names, tagged `tag`, filed under the
        team or `user_id` and stored under one of their shadow's sets, with their label
        columns."""
        self.restricted_reads.append({s: set(ids) for s, ids in sets.items()})
        return [
            LeftOutHead(
                r.namespace, r.memory_key, str(r.memory_id), r.label_set_id, tuple(r.reach_removed)
            )
            for r in self.heads.values()
            if r.label_set_id in sets.get(r.namespace, ())
            and tag in r.tags
            and r.status == "active"
            and r.tombstoned_at is None
            and r.user_id in ("-", "", user_id)
        ][:cap]

    async def refs_for_repo(
        self, org: str, repo_id: str, names: Sequence[str], *, scope: ReadFilters | None = None
    ) -> RepoRefs:
        """The refs under `names` that `scope` reads, as the store binds them."""
        assert (org, repo_id) == (ORG, self.tag.removeprefix("repo:"))
        return RepoRefs(
            {
                key: ref
                for key, ref in self.refs.items()
                if key[0] in names
                and (scope is None or row_in_read_scope(scope, ref.user_id, ref.session_id))
            },
            self.refs_over & frozenset(names),
        )

    async def trunk_reach(self, org: str, namespaces: Sequence[str]) -> TrunkReach:
        """The repositories as `event_ref_reads.trunk_reach` reads them: none here, as
        `marked_memories` below decides the flags."""
        return TrunkReach({}, {}, {}, frozenset())

    async def marked_memories(
        self,
        org: str,
        ns: str,
        *,
        readable: Collection[str],
        keys: Sequence[str],
        limit: int,
        where: Callable[[Mapping[str, Any]], bool],
    ) -> tuple[list[Marked], bool]:
        """The flagged heads of `ns` under `keys` (any identity) that `where` keeps, as
        `event_ref_reads.marked_memories` gives them."""
        self.ood_reads.append((ns, tuple(keys), limit, where))
        failure = self.ood_failure.get(ns)
        if isinstance(failure, Exception):
            raise failure
        if failure == "full":
            return [], True
        heads = [
            marked_head(
                org=org,
                namespace=ns,
                agent=r.agent,
                user_id=r.user_id,
                memory_key=r.memory_key,
                mid=str(r.memory_id),
            )
            for r in self.heads.values()
            if r.namespace == ns and r.memory_key in keys and str(r.memory_id) in self.flags
        ]
        kept = [Marked({}, h, self.flags[h["mid"]]) for h in heads if where(h)]
        return kept[:limit], False

    async def heads_by_ids(self, org: str, ns: str, ids: list[str]) -> dict[str, MemoryRow]:
        """The live heads of `ids` in `ns` that its label scope admits, as the store's read
        by id serves them."""
        label = await label_scope.scope(org, [ns])
        return {
            r.memory_id: r
            for r in self.heads.values()
            if r.namespace == ns
            and r.memory_id in ids
            and r.tombstoned_at is None
            and label_scope.admits(r, label)
        }

    async def rows_by_keys(
        self,
        keys: list[tuple[str, ...]],
        *,
        include_tombstoned: bool = False,
        judged_under: label_scope.LabelScope | None = None,
    ) -> dict[tuple[str, ...], MemoryRow]:
        """Each key's head, as the store's read of them gives it: a deleted one only with
        `include_tombstoned`. `judged_under` decides only the request's store figures, which
        this world does not count."""
        if keys:  # the store sends no statement for no key
            self.head_reads.append(list(keys))
        return {
            k: self.heads[k]
            for k in keys
            if k in self.heads and (include_tombstoned or self.heads[k].tombstoned_at is None)
        }

    async def label_heads(
        self, keys: list[tuple[str, ...]], *, include_tombstoned: bool = False
    ) -> dict[tuple[str, ...], dict[str, Any]]:
        """Each key's head with its version and label columns alone, as the store's read of
        them gives it: a deleted one only with `include_tombstoned`."""
        if keys:  # the store sends no statement for no key
            self.label_reads.append(list(keys))
        columns = ("version", "input_namespaces", "label_set_id", "reach_removed", "tombstoned_at")
        found = {
            k: dict(zip(_IDENTITY, k, strict=True))
            | {c: getattr(self.heads[k], c) for c in columns}
            for k in keys
            if k in self.heads and (include_tombstoned or self.heads[k].tombstoned_at is None)
        }
        if self.after_label_read:
            self.after_label_read.pop(0)()
        return found

    async def served_days_of(
        self, org: str, rows: list[tuple[str, str]], *, window_days: int
    ) -> dict[str, int]:
        assert window_days == 14
        ids = [i for _ns, i in rows]
        self.served_reads.append(ids)
        return {i: self.served[i] for i in ids if i in self.served}

    async def fetch_folds(
        self, ch: Any, *, org: str, keys: Iterable[FoldKey]
    ) -> dict[FoldKey, Folded]:
        """`folded` names, by key, the one memory folded under each identity and the name it
        was folded under; the row is keyed by that memory's writer, as its head names it (the
        agent `a` and the user `-` with no head). A memory asked takes the score only when
        its whole key, name, agent, user, key and id, is the row's."""
        asked = list(keys)
        if not asked:
            return {}
        self.folded_reads.append([key for _ns, _agent, _user, key, _mid in asked])
        writers = {(m.namespace, m.memory_id): (m.agent, m.user_id) for m in self.heads.values()}
        rows: dict[FoldKey, int] = {}
        for key, (score, memory_id, name) in self.folded.items():
            agent, user = writers.get((name, memory_id), ("a", "-"))
            rows[(name, agent, user, key, memory_id)] = score
        clock = datetime(2026, 12, 9)
        return {own: Folded(rows[own], clock) for own in asked if own in rows}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.embedded.append(list(texts))
        if self.embed_error is not None:
            raise self.embed_error

        def vector(t: str) -> list[float]:
            v = [0.0] * self.dim
            if t in self.same:
                v[0] = 1.0
                return v
            axis = self.axes.setdefault(t, len(self.axes) + 1)
            assert axis < self.dim, f"the world embeds at most {self.dim - 1} distinct texts"
            # A text in `near` leans toward the shared axis by its cosine.
            lean = self.near.get(t, 0.0)
            v[0], v[axis] = lean, math.sqrt(1.0 - lean**2)
            return v

        return [vector(t) for t in texts]

    async def resolve_calibration(self, org: str, ns: str) -> CalibrationResult | None:
        return self.calibration

    async def row_reach(self, org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return None if ns in self.unverified else ns in self.readable

    async def taken(self, org: str, home: str) -> list[str]:
        return list(self.taken_up)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    plan_module = instructions_plan
    monkeypatch.setattr(plan_module, "store", w)
    monkeypatch.setattr(plan_module, "heads_by_ids", w.heads_by_ids)
    monkeypatch.setattr(plan_module, "memory_rows_by_identity_keys", w.rows_by_keys)
    monkeypatch.setattr(plan_module, "label_heads_by_identity_keys", w.label_heads)
    # The plan's judgement of what it located reads the heads as the sync does (`label_heads`).
    monkeypatch.setattr(instructions, "label_heads_by_identity_keys", w.label_heads)
    monkeypatch.setattr(plan_module, "served_days_of", w.served_days_of)
    monkeypatch.setattr(plan_module, "fetch_folds", w.fetch_folds)
    monkeypatch.setattr(plan_module, "get_client", lambda: None)
    monkeypatch.setattr(plan_module, "marked_memories", w.marked_memories)
    monkeypatch.setattr(plan_module, "trunk_reach", w.trunk_reach)
    monkeypatch.setattr(plan_module, "no_semantic_embedder", lambda: w.fake_embedder)
    monkeypatch.setattr(plan_module, "get_embedder", lambda: w)
    monkeypatch.setattr(plan_module, "request_scope", lambda: w.scope)
    monkeypatch.setattr(
        plan_module, "record_instruction_plan", lambda outcome: w.outcomes.append(outcome)
    )

    async def own(org: str, ns: str) -> bool:
        return ns == "P"

    async def threshold(org: str, ns: str, memory_type: str | None = None) -> float:
        return 0.9

    monkeypatch.setattr(plan_module, "namespace_is_own", own)
    monkeypatch.setattr(plan_module, "_resolve_threshold", threshold)
    monkeypatch.setattr(plan_module, "resolve_calibration", w.resolve_calibration)
    monkeypatch.setattr(instructions, "row_reach", w.row_reach)
    monkeypatch.setattr(instructions, "request_narrowed", lambda: w.scope.narrowed)
    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", w.taken
    )
    degradations.begin()
    return w


async def plan(files: dict[str, str] | None = None, **kw: Any) -> InstructionsPlanOutput:
    body: dict[str, Any] = {
        "org": ORG,
        "repo": TAG,
        "namespaces": ["P"],
        "client": "claude-code",
        "files": [{"path": p, "text": t} for p, t in (files or {}).items()],
    } | kw
    return await instructions_plan.handle_instructions_plan(InstructionsPlanInput(**body))


def added_ids(out: InstructionsPlanOutput) -> list[str]:
    return [a.memory_id for a in out.added]
