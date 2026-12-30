"""memory.instructions_sync: which memories a repository's instruction files carry.

The store, the head read and the namespace checks are replaced by `World`, which keeps the
refs table in memory and reads it back as `FINAL` would (the newest version of each key),
and the request's label scope by the label sets of each derived shadow it reads.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import ValidationError
from server.core.label_scope import LabelScope
from server.core.naming import is_shadow, target_of
from server.core.request_work import RequestWork, bind, http_owner
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.api.models_instructions import InstructionMarker, InstructionsSyncInput
from server.memory.api.ops_instructions import memory_instructions_sync
from server.memory.app import instruction_hide, instructions
from server.memory.domain.instruction_lines import NIL_ID, id12, marker_for
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store import instructions as refs_store
from server.memory.store.instructions import Located, LocateTooBroad, MemoryRef, RefRow, RepoRefs
from server.observability import audit, degradations
from server.operations.base import Role
from server.transport import arg_check
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.clock_fake import ManualClock
from tests.unit.instruction_refs_fakes import refs_on_local

ORG = "acme"
TAG = "repo:0123456789"
REPO = "0123456789"
NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)
C1, C2, C3 = "1" * 40, "2" * 40, "3" * 40
T1, T2, T3 = int(NOW) - 300, int(NOW) - 200, int(NOW) - 100
H1, H2 = "a" * 8, "b" * 8
BOTH = ("claude-code", "codex")


def mid(i: int) -> str:
    return f"{i:08x}-aaaa-4bbb-8ccc-dddddddddddd"


def head(memory_id: str, *, status: str = "active", tagged: bool = True) -> dict[str, Any]:
    """A key's head as `guidance_heads` reads it."""
    return {
        "memory_id": memory_id,
        "status": status,
        "tags": [TAG] if tagged else [],
        "tombstoned_at": None,
    }


def marker(
    i: int, sha: str = H1, path: str = "AGENTS.md", loaded_by: Sequence[str] = BOTH
) -> InstructionMarker:
    return InstructionMarker(
        marker=marker_for(mid(i), sha + "0" * 56), path=path, loaded_by=list(loaded_by)
    )


@dataclass
class World:
    """The refs table, the memories a locate finds, and the namespaces the token reaches."""

    table: list[RefRow] = field(default_factory=list)
    located: list[Located] = field(default_factory=list)
    heads: dict[tuple[str, ...], Any] = field(default_factory=dict)
    locates: list[tuple[list[str], list[str]]] = field(default_factory=list)
    inserts: list[list[RefRow]] = field(default_factory=list)
    # The names and ids each read of the refs binds, and the names past its cap.
    ref_reads: list[tuple[list[str], list[str]]] = field(default_factory=list)
    refs_over: frozenset[str] = frozenset()
    reaches: list[tuple[str, Role]] = field(default_factory=list)
    too_broad: bool = False
    writable: set[str] = field(default_factory=lambda: {"P"})
    readable: set[str] = field(default_factory=set)
    unverified: set[str] = field(default_factory=set)
    taken_up: list[str] = field(default_factory=list)
    # The label sets of each derived shadow the request reads, and each memory's set.
    read_sets: dict[str, tuple[int, ...]] = field(default_factory=dict)
    labels: dict[tuple[str, ...], int] = field(default_factory=dict)
    # Each key's version and deletion as the label head read finds them, the removal
    # entries a memory carries, and those of each namespace the request does not hold.
    versions: dict[tuple[str, ...], int] = field(default_factory=dict)
    deleted: set[tuple[str, ...]] = field(default_factory=set)
    removed: dict[tuple[str, ...], tuple[str, ...]] = field(default_factory=dict)
    unheld: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # The versions a write deleted under the other name of their key when it moved it.
    moved: set[tuple[str, ...]] = field(default_factory=set)
    # The request's read scope: a token bounded to one user reads that user's rows alone.
    scope_read: ReadFilters = WHOLE_NAMESPACE

    # ---- setup

    def memory(
        self,
        i: int,
        ns: str = "P",
        *,
        status: str = "active",
        tagged: bool = True,
        label: int = 0,
        user: str = "u",
        memory_id: str = "",
    ) -> None:
        """A memory of `ns` tagged for the repository, as a locate and a head read find it;
        with `label`, a labelled memory of a derived shadow stored under that set. Its id is
        `mid(i)` unless `memory_id` names another."""
        memory_id = memory_id or mid(i)
        self.located.append(
            Located(
                namespace=ns,
                agent="a",
                user_id=user,
                session_id="-",
                memory_key=f"k{i}",
                memory_id=memory_id,
                tags=(TAG,),
                status="active",
                live=True,
                pinned=False,
                reinforcement_count=0,
                updated_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
        self.heads[(ORG, ns, "a", user, "-", f"k{i}")] = head(
            memory_id, status=status, tagged=tagged
        )
        self.labels[(ORG, ns, "a", user, "-", f"k{i}")] = label

    def move(self, i: int, frm: str, to: str, *, label: int = 0) -> None:
        """A write moves memory `i`'s key from `frm` to `to` under `label`, with its id:
        its version under `frm` is deleted, as a labelled write leaves it, and a locate and
        a head read find it under `to`."""
        old, new = (ORG, frm, "a", "u", "-", f"k{i}"), (ORG, to, "a", "u", "-", f"k{i}")
        self.deleted.add(old)
        self.moved.add(old)
        self.versions[old], self.versions[new] = 2, 3
        self.heads[old] = head(mid(i)) | {"tombstoned_at": datetime(2026, 12, 2, tzinfo=UTC)}
        self.heads[new] = head(mid(i))
        self.labels[new] = label
        self.located = [
            replace(r, namespace=to) if (r.namespace, r.memory_key) == (frm, f"k{i}") else r
            for r in self.located
        ]

    def reads(self, namespace: str, identity: tuple[str, ...]) -> bool:
        """Whether the request's label scope reads the memory: one of a namespace, or of a
        shadow under a set the request reads there, that carries no removal entry the
        request does not hold."""
        unheld = self.unheld.get(target_of(namespace), ())
        if any(e in unheld for e in self.removed.get(identity, ())):
            return False
        return not is_shadow(namespace) or self.labels.get(identity) in self.read_sets.get(
            namespace, ()
        )

    def ref(
        self, i: int, ns: str = "P", *, user: str = "u", memory_id: str = "", **kw: Any
    ) -> RefRow:
        row = RefRow(
            namespace=ns,
            memory_id=memory_id or mid(i),
            agent="a",
            user_id=user,
            session_id="-",
            memory_key=f"k{i}",
            **({"content_sha8": H1, "path": "AGENTS.md", "version": 1} | kw),
        )
        self.table.append(row)
        # A ref is of a memory that exists: a key no `memory` call set up is a namespace's.
        self.labels.setdefault((ORG, ns, "a", user, "-", f"k{i}"), 0)
        return row

    def watermark(self, ns: str, committed_at: int) -> None:
        self.table.append(
            RefRow(namespace=ns, memory_id=NIL_ID, state="synced", committed_at=committed_at)
        )

    def latest(self) -> dict[tuple[str, str], RefRow]:
        """The table as `FINAL` reads it: the newest version of each key."""
        out: dict[tuple[str, str], RefRow] = {}
        for r in self.table:
            if r.key not in out or r.version >= out[r.key].version:
                out[r.key] = r
        return out

    def row(self, i: int, ns: str = "P", memory_id: str = "") -> RefRow:
        return self.latest()[(ns, memory_id or mid(i))]

    # ---- the replaced store and checks

    async def refs_for_repo(
        self, org: str, repo_id: str, names: Sequence[str], *, ids: Sequence[str] = ()
    ) -> RepoRefs:
        """The refs under `names`, and those of any other name whose memory id starts with
        one of `ids`, as the store binds them."""
        assert (org, repo_id) == (ORG, REPO)
        self.ref_reads.append((list(names), list(ids)))
        return RepoRefs(
            {key: r for key, r in self.latest().items() if key[0] in names or key[1][:13] in ids},
            self.refs_over & frozenset(names),
        )

    async def insert_refs(self, org: str, repo_id: str, rows: Sequence[RefRow]) -> None:
        assert (org, repo_id) == (ORG, REPO)
        self.inserts.append(list(rows))
        self.table.extend(rows)

    async def locate_repo_keys(
        self,
        org: str,
        namespaces: Sequence[str],
        repo_tag: str,
        *,
        scope: Any,
        prefixes: Sequence[str] = (),
    ) -> list[Located]:
        self.locates.append((list(namespaces), list(prefixes)))
        if self.too_broad:
            raise LocateTooBroad("Code: 158. DB::Exception: Limit for rows exceeded")
        return [
            r
            for r in self.located
            if target_of(r.namespace) in namespaces
            and row_in_read_scope(scope, r.user_id, r.session_id)
            and self.reads(r.namespace, (ORG, r.namespace, r.agent, r.user_id, "-", r.memory_key))
            and r.memory_id[:13] in prefixes
            and repo_tag in r.tags
        ]

    async def read_heads(self, keys: Sequence[tuple[str, ...]]) -> dict[Any, Any]:
        """`guidance_heads`: a key's head, a tombstoned one included."""
        return {k: self.heads[k] for k in keys if k in self.heads}

    async def label_heads(self, keys: Sequence[tuple[str, ...]], **kw: Any) -> dict[Any, Any]:
        """`label_heads_by_identity_keys` with `include_tombstoned`: a key's namespace,
        version, label set and removals, whether it is deleted, and by what."""
        assert kw == {"include_tombstoned": True}
        return {
            k: {
                "namespace": k[1],
                "version": self.versions.get(k, 1),
                "label_set_id": self.labels[k],
                "input_namespaces": [],
                "reach_removed": list(self.removed.get(k, ())),
                "tombstoned_at": datetime(2026, 12, 2, tzinfo=UTC) if k in self.deleted else None,
                "source_trace": SUPERSEDED_TRACE if k in self.moved else "",
            }
            for k in keys
            if k in self.labels
        }

    async def scope(self, org: str, targets: tuple[str, ...] | None) -> LabelScope:
        """The request's label scope over `targets`: each target's shadow read under the
        sets `read_sets` names, and the removals of each it does not hold."""
        shadows = {s: ids for s, ids in self.read_sets.items() if target_of(s) in (targets or ())}
        unheld = {t: e for t, e in self.unheld.items() if t in (targets or ())}
        return LabelScope(targets=targets, shadows=shadows, unheld=unheld)

    async def row_reach(self, org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        self.reaches.append((ns, role))
        if ns in self.unverified:
            return None
        if role == Role.WRITER:
            return ns in self.writable
        return ns in self.writable or ns in self.readable

    async def taken(self, org: str, home: str) -> list[str]:
        return list(self.taken_up)

    def viewer_checks(self) -> list[str]:
        return [ns for ns, role in self.reaches if role == Role.VIEWER]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    monkeypatch.setattr(instructions, "store", w)
    monkeypatch.setattr(instructions, "guidance_heads", w.read_heads)
    monkeypatch.setattr(instructions, "label_heads_by_identity_keys", w.label_heads)
    monkeypatch.setattr(label_scope, "_loader", w.scope)
    monkeypatch.setattr(instructions, "row_reach", w.row_reach)
    monkeypatch.setattr(instructions, "request_scope", lambda: w.scope_read)
    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", w.taken
    )
    monkeypatch.setattr(instructions.time, "time", ManualClock(t=NOW).time)
    degradations.begin()
    return w


async def sync(**kw: Any) -> Any:
    body: dict[str, Any] = {"org": ORG, "repo": TAG, "namespaces": ["P"]} | kw
    return await instructions.handle_instructions_sync(InstructionsSyncInput(**body))


# ---- markers at a commit


async def test_present_written_with_server_version(world: World) -> None:
    world.memory(1)
    out = await sync(commit=C1, committed_at=T1, repo_name="o/app", markers=[marker(1)])
    assert (out.applied, out.present, out.unmatched, out.reason) == (True, 1, 0, "")
    row = world.row(1)
    assert row == RefRow(
        namespace="P",
        memory_id=mid(1),
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k1",
        repo_name="o/app",
        path="AGENTS.md",
        content_sha8=H1,
        state="present",
        loaded_by=BOTH,
        commit=C1,
        committed_at=T1,
        version=NOW_MS,
    )
    wm = world.latest()[("P", NIL_ID)]
    assert (wm.state, wm.commit, wm.committed_at, wm.user_id, wm.memory_key) == (
        "synced",
        C1,
        T1,
        "-",
        "",
    )


async def test_content_sha8_comes_from_the_marker(world: World) -> None:
    world.memory(1)
    await sync(commit=C1, committed_at=T1, markers=[marker(1, sha=H2)])
    assert world.row(1).content_sha8 == H2


async def test_missing_marker_declines(world: World) -> None:
    world.memory(1)
    await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    out = await sync(commit=C2, committed_at=T2, markers=[])
    assert (out.applied, out.declined) == (True, 1)
    row = world.row(1)
    assert (row.state, row.content_sha8, row.commit, row.loaded_by) == ("declined", H1, C2, BOTH)


async def test_watermark_is_per_namespace(world: World) -> None:
    """CI syncing T at C never stops a later sync of C from applying P."""
    world.writable = {"P", "T"}
    world.memory(1, "P")
    world.ref(2, "T", state="present")
    world.watermark("T", T1)
    out = await sync(
        namespaces=["P", "T"], commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
    )
    assert (out.applied, out.present, out.unmatched) == (True, 1, 0)
    assert world.row(1, "P").state == "present"
    assert [r.namespace for r in world.inserts[0]] == ["P", "P"]  # the ref and P's watermark


async def test_watermark_row_written_per_applied_namespace(world: World) -> None:
    world.writable = {"P", "Q"}
    out = await sync(namespaces=["P", "Q"], commit=C1, committed_at=T1)
    assert out.applied
    assert sorted(r.namespace for r in world.inserts[0] if r.memory_id == NIL_ID) == ["P", "Q"]


async def test_watermark_version_is_its_commit_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two syncs of P overlap: both read no watermark, and the one at the older commit
    lands last with the later clock. P's watermark stays at the newer commit."""
    before = world.latest()
    await sync(commit=C2, committed_at=T2)

    async def read_before(org: str, repo_id: str, names: Any, **_: Any) -> RepoRefs:
        return RepoRefs(before)

    monkeypatch.setattr(world, "refs_for_repo", read_before)
    monkeypatch.setattr(instructions.time, "time", ManualClock(t=NOW + 5).time)
    assert (await sync(commit=C1, committed_at=T1)).applied
    wm = world.latest()[("P", NIL_ID)]
    assert (wm.commit, wm.committed_at, wm.version) == (C2, T2, T2 * 1000)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_refs_of_a_namespace_that_sorts_first_push_none_of_the_calls_out(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Namespace A, which the caller cannot read, sorts before P and holds 5,000 refs of the
    repository, as many as one read keeps. P holds a kept ref of memory 1 and its
    watermark. The real statement still reads both: the sync of P at a newer commit that
    holds the marker leaves the kept ref as it is and writes only the watermark. Fails
    when the read keeps the first refs of the org in sort-key order: P's ref is missed,
    the marker is located and the ref is written again as present."""
    world.memory(1)
    kept = world.ref(1, "P", state="kept", loaded_by=BOTH)
    world.watermark("P", T1)
    stored = list(world.latest().values())
    ch = await refs_on_local(
        tmp_path, ORG, REPO, stored, crowd="A", n=refs_store.REFS_PER_NAMESPACE
    )
    monkeypatch.setattr(world, "refs_for_repo", functools.partial(refs_store.refs_for_repo, ch=ch))
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.applied, out.present, out.kept, out.unmatched) == (True, 0, 0, 0)
    assert world.locates == []
    assert [(r.namespace, r.memory_id) for r in world.inserts[0]] == [("P", NIL_ID)]
    assert world.row(1) == kept


async def test_the_read_binds_the_calls_names_and_the_ids_it_names(world: World) -> None:
    """The refs read binds the namespaces the call writes with their derived shadows, and
    the ids of its loaded markers, reviews and undone declines, with the watermark's
    all-zero id; a sync that names no id binds no id. Fails when the read binds no names,
    or leaves out an id the call matches against the refs."""
    world.writable = {"P", "Q"}
    await sync(
        namespaces=["P", "Q"],
        commit=C1,
        committed_at=T1,
        markers=[marker(1), marker(2, path="docs/notes.md")],
        declined=[marker(3)],
        undeclined=[id12(mid(4))],
    )
    await sync(namespaces=["Q"])
    prefixes = [mid(i)[:13] for i in (1, 3, 4)] + [NIL_ID[:13]]
    assert world.ref_reads == [
        (["P", "P~derived", "Q", "Q~derived"], prefixes),
        (["Q", "Q~derived"], []),
    ]


async def test_a_namespace_past_the_cap_is_left_out_of_the_call_and_said_so(world: World) -> None:
    """A namespace whose refs, or its shadow's, pass the read's cap applies no commit and
    gets no ref or watermark written, noted as a partial answer, while another namespace
    of the call applies as before; a call whose every namespace is past it writes nothing
    and, having resolved nothing, counts each loaded marker, decline, keep and undo it was
    sent unmatched. Fails when a sync acts on the refs it read in part."""
    world.writable = {"P", "Q"}
    world.memory(1, "P")
    world.memory(2, "Q")
    world.refs_over = frozenset({"Q~derived"})
    degradations.begin()
    out = await sync(
        namespaces=["P", "Q"], commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
    )
    assert (out.applied, out.present, out.unmatched) == (True, 1, 1)
    assert sorted(r.key for r in world.inserts[0]) == [("P", NIL_ID), ("P", mid(1))]
    assert degradations.current() == ["memory.instructions_sync: refs_over_cap (Q)"]
    world.refs_over = frozenset({"P", "Q"})
    out = await sync(
        namespaces=["P", "Q"],
        commit=C2,
        committed_at=T2,
        markers=[marker(1), marker(2, path="docs/notes.md")],
        declined=[marker(3)],
        undeclined=[id12(mid(4))],
    )
    assert out == type(out)(unmatched=3), "the loaded marker, the decline and the undo"
    assert len(world.inserts) == 1


async def test_a_call_whose_every_namespace_is_past_the_cap_still_names_unwritable_ones(
    world: World,
) -> None:
    """The call writes P and tries X, which the token reads and cannot write and which
    holds memory 1. With P past the read's cap the call resolves nothing, and still names
    X in `unwritable_namespaces`, as it does with P read whole. Fails when a call that
    leaves out every namespace skips that answer."""
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.memory(1, "X")
    answers = []
    for over in (frozenset(), frozenset({"P"})):
        world.refs_over = over
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        answers.append((out.unmatched, out.unwritable_namespaces))
    assert answers == [(1, ["X"]), (1, ["X"])]


def test_the_most_ids_a_sync_names_stay_below_the_refs_cap() -> None:
    """The refs of the ids a sync names sort first within each name, so the read's cut
    keeps them only while a sync can name fewer than the cap: every marker, decline, keep
    and undo the input allows, and the watermark's all-zero id. Fails when either bound
    moves past the other."""
    from server.memory.api.models_instructions import InstructionsSyncInput

    def most(field: str) -> int:
        info = InstructionsSyncInput.model_fields[field]
        return next(m.max_length for m in info.metadata if hasattr(m, "max_length"))

    ids = sum(most(f) for f in ("markers", "declined", "kept", "undeclined")) + 1
    assert ids == 2_601
    assert ids < refs_store.REFS_PER_NAMESPACE


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_ref_of_a_named_id_past_the_cut_still_holds_its_id(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P holds more refs than the read's cap (2 here), its ref of memory 9 sorting last,
    so P is left out of the call. Q, in the same call, holds a restored copy of memory 9
    and no ref of it. The real statement reads the refs of the ids the call names first
    within each name, so P's ref of 9 is read and still holds the id: the marker is not
    looked up and no second ref of 9 is written in Q. Fails when the cut drops the ref:
    the marker is located in Q and a ref of 9 is written there."""
    monkeypatch.setattr(refs_store, "REFS_PER_NAMESPACE", 2)
    world.writable = {"P", "Q"}
    for i in (1, 2, 9):
        world.memory(i, "P")
        world.ref(i, "P", state="present", loaded_by=BOTH)
    world.memory(9, "Q")
    stored = list(world.latest().values())
    ch = await refs_on_local(tmp_path, ORG, REPO, stored, crowd="A", n=0)
    monkeypatch.setattr(world, "refs_for_repo", functools.partial(refs_store.refs_for_repo, ch=ch))
    degradations.begin()
    out = await sync(namespaces=["P", "Q"], commit=C1, committed_at=T1, markers=[marker(9)])
    assert world.locates == []
    assert [r.key for r in world.inserts[0]] == [("Q", NIL_ID)]
    assert (out.applied, out.present, out.unmatched) == (True, 0, 1)
    assert degradations.current() == ["memory.instructions_sync: refs_over_cap (P)"]


async def test_unchanged_present_not_rewritten(world: World) -> None:
    world.memory(1)
    await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert out.present == 0
    assert [r.memory_id for r in world.inserts[1]] == [NIL_ID]


async def test_older_commit_not_applied(world: World) -> None:
    world.memory(1)
    world.memory(2)
    world.ref(2)
    world.watermark("P", T2)
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)], declined=[marker(2, sha=H2)])
    assert (out.applied, out.present, out.declined, out.unmatched) == (False, 0, 1, 0)
    assert (mid(1), "P") not in {(r.memory_id, r.namespace) for r in world.table}
    assert world.row(2).declined_sha8 == H2


async def test_equal_committed_at_not_applied(world: World) -> None:
    world.memory(1)
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T1, markers=[marker(1)])
    assert not out.applied and world.inserts == []


async def test_future_committed_at_refused(world: World) -> None:
    world.memory(1)
    with pytest.raises(ValidationError, match="future"):
        await sync(commit=C1, committed_at=int(NOW) + 86_401, markers=[marker(1)])
    assert world.inserts == [] and world.reaches == []
    out = await sync(commit=C1, committed_at=int(NOW) + 86_400, markers=[marker(1)])
    assert out.present == 1


def test_commit_and_its_time_go_together() -> None:
    with pytest.raises(ValueError, match="go together"):
        InstructionsSyncInput(org=ORG, repo=TAG, commit=C1)
    with pytest.raises(ValueError, match="markers need the commit"):
        InstructionsSyncInput(org=ORG, repo=TAG, markers=[marker(1)])
    # A marker with no path would count as outside the loaded files and decline its ref.
    with pytest.raises(ValueError, match="markers need the path"):
        InstructionsSyncInput(
            org=ORG, repo=TAG, commit=C1, committed_at=T1, markers=[marker(1, path="")]
        )
    review = InstructionsSyncInput(
        org=ORG, repo=TAG, declined=[marker(1, path="")], kept=[marker(2, path="")]
    )
    assert (review.declined[0].path, review.kept[0].path) == ("", "")


async def test_markers_outside_loaded_paths_unmatched(world: World) -> None:
    world.memory(1)
    world.memory(2)
    out = await sync(
        commit=C1,
        committed_at=T1,
        markers=[marker(1, path="GEMINI.md"), marker(2, path=".claude/rules/db.md")],
    )
    assert (out.present, out.unmatched) == (1, 1)
    assert (mid(1), "P") not in {(r.memory_id, r.namespace) for r in world.table}


async def test_first_path_wins(world: World) -> None:
    world.memory(1)
    await sync(
        commit=C1,
        committed_at=T1,
        markers=[marker(1, sha=H2, path="sub/AGENTS.md"), marker(1, path="AGENTS.md")],
    )
    assert (world.row(1).path, world.row(1).content_sha8) == ("AGENTS.md", H1)


async def test_loaded_by_stored_and_compared(world: World) -> None:
    world.memory(1)
    await sync(commit=C1, committed_at=T1, markers=[marker(1, loaded_by=["codex"])])
    assert world.row(1).loaded_by == ("codex",)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1, loaded_by=["codex"])])
    assert out.present == 0
    out = await sync(
        commit=C3, committed_at=T3, markers=[marker(1, loaded_by=["codex", "claude-code"])]
    )
    assert out.present == 1 and world.row(1).loaded_by == BOTH


# ---- resolving a marker


async def test_unknown_prefix_located_once(world: World) -> None:
    world.memory(1)
    world.memory(2)
    world.memory(3)
    world.ref(3)
    await sync(commit=C1, committed_at=T1, markers=[marker(1), marker(2), marker(3)])
    assert world.locates == [(["P"], [mid(1)[:13], mid(2)[:13]])]
    assert {world.row(i).state for i in (1, 2, 3)} == {"present"}


async def test_no_locate_when_every_marker_has_a_ref(world: World) -> None:
    world.ref(1)
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unmatched == 0 and world.locates == []


@pytest.mark.parametrize("why", ["conflicted", "untagged", "tombstoned", "no_head", "restored"])
async def test_resolution_needs_active_tagged_head(world: World, why: str) -> None:
    world.memory(1, status="conflicted" if why == "conflicted" else "active")
    head_key = (ORG, "P", "a", "u", "-", "k1")
    if why == "untagged":
        world.heads[head_key]["tags"] = []
    if why == "tombstoned":  # deleted since: the head read keeps the tombstone
        world.heads[head_key]["tombstoned_at"] = datetime(2026, 12, 2, tzinfo=UTC)
    if why == "no_head":  # erased since
        del world.heads[head_key]
    if why == "restored":  # the key's head is another memory now
        world.heads[head_key]["memory_id"] = mid(9)
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.present, out.unmatched) == (0, 1)


async def test_a_prefix_two_memories_share_is_unmatched(world: World) -> None:
    world.memory(1)
    world.located.append(replace(world.located[0], memory_key="other"))
    world.heads[(ORG, "P", "a", "u", "-", "other")] = head(mid(1))
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.present, out.unmatched) == (0, 1)


async def test_restored_namespace_rows_apart(world: World) -> None:
    """A restore keeps memory ids: one id has a row in P and one in Q, and a sync of P
    touches only P's."""
    world.writable = {"P", "Q"}
    world.ref(1, "P")
    world.ref(1, "Q")
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unmatched == 0
    await sync(commit=C2, committed_at=T2, markers=[])
    assert (world.row(1, "P").state, world.row(1, "Q").state) == ("declined", "present")


async def test_a_marker_two_refs_share_declines_neither(world: World) -> None:
    """A restore keeps memory ids: with refs in P and Q, a sync of both at a commit that
    still holds the marker resolves it nowhere, and declines neither ref."""
    world.writable = {"P", "Q"}
    world.ref(1, "P", state="present")
    world.ref(1, "Q", state="kept")
    out = await sync(namespaces=["P", "Q"], commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.applied, out.declined, out.unmatched) == (True, 0, 1)
    assert (world.row(1, "P").state, world.row(1, "Q").state) == ("present", "kept")
    assert {r.memory_id for r in world.inserts[0]} == {NIL_ID}


async def test_markers_of_other_namespaces_not_located(world: World) -> None:
    """A team rule CI synced into T, which this token cannot write: unmatched, and no
    locate."""
    world.memory(2, "T")
    world.ref(2, "T")
    out = await sync(commit=C1, committed_at=T1, markers=[marker(2)])
    assert (out.applied, out.unmatched) == (True, 1)
    assert world.locates == []


async def test_unwritable_namespace_unmatched(world: World) -> None:
    """A memory in a namespace the token reads but cannot write answers as a random
    marker does, and nothing is written there."""
    world.readable = {"X"}
    world.memory(1, "X")
    out = await sync(namespaces=["P", "X"], commit=C1, committed_at=T1, markers=[marker(1)])
    random = await sync(namespaces=["P", "X"], commit=C2, committed_at=T2, markers=[marker(77)])
    assert (out.present, out.unmatched, out.reason) == (0, 1, "")
    assert (random.present, random.unmatched) == (0, 1)
    assert {r.namespace for r in world.table} == {"P"}
    # The marker resolves only in P; X is looked in only to name it to this reader.
    assert world.locates[0] == (["P"], [mid(1)[:13]])
    assert (out.unwritable_namespaces, random.unwritable_namespaces) == (["X"], [])


async def test_sync_locate_ceiling_answers_unmatched(world: World) -> None:
    world.memory(1)
    world.ref(2)
    world.too_broad = True
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1), marker(2)])
    assert (out.reason, out.applied, out.present, out.unmatched) == ("", True, 1, 1)
    assert (world.row(2).state, world.row(2).commit) == ("present", C1)
    assert any("locate_too_broad" in note for note in degradations.current())


# ---- reviews: declined, kept, undeclined


async def test_declines_apply_without_commit(world: World) -> None:
    world.memory(1)
    out = await sync(declined=[marker(1)])
    assert (out.applied, out.declined) == (False, 1)
    row = world.row(1)
    assert (row.state, row.content_sha8, row.commit, row.committed_at) == ("declined", H1, "", 0)


async def test_later_write_wins(world: World) -> None:
    """A line declined, then merged after a reopen: the later sync writes present at a
    newer version, whatever the commit dates."""
    world.memory(1)
    await sync(declined=[marker(1)])
    declined = world.row(1)
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.present == 1
    assert world.row(1).state == "present" and world.row(1).version > declined.version


async def test_kept_written(world: World) -> None:
    world.ref(1, state="present", loaded_by=("codex",))
    out = await sync(kept=[marker(1)])
    assert out.kept == 1
    row = world.row(1)
    assert (row.state, row.commit, row.loaded_by, row.path) == ("kept", "", ("codex",), "AGENTS.md")


async def test_kept_survives_present_sync(world: World) -> None:
    world.ref(1, state="kept")
    out = await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert world.row(1).state == "kept" and out.present == 0
    await sync(commit=C2, committed_at=T2, markers=[marker(1, sha=H2)])
    assert (world.row(1).state, world.row(1).content_sha8) == ("present", H2)


async def test_declined_rewrite_survives_next_sync(world: World) -> None:
    """A decline of a memory whose line stays sets only `declined_sha8`; the next sync,
    which still finds the older line, keeps it."""
    world.ref(1, state="present")
    out = await sync(declined=[marker(1, sha=H2)])
    assert out.declined == 1
    row = world.row(1)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("present", H1, H2)
    await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    row = world.row(1)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("present", H1, H2)


async def test_declined_without_ref_then_present_keeps_declined_hash(world: World) -> None:
    """A rewrite declined before its older line was ever synced stays declined once the
    older line is."""
    world.memory(1)
    await sync(declined=[marker(1, sha=H2)])
    await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    row = world.row(1)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("present", H1, H2)


async def test_carried_columns_on_every_write(world: World) -> None:
    world.ref(1, state="present", loaded_by=("claude-code",), declined_sha8=H2, repo_name="o/a")
    await sync(kept=[marker(1, path="")])
    row = world.row(1)
    assert (row.loaded_by, row.declined_sha8, row.repo_name, row.path) == (
        ("claude-code",),
        H2,
        "o/a",
        "AGENTS.md",
    )
    await sync(commit=C1, committed_at=T1, markers=[])
    row = world.row(1)
    assert (row.state, row.loaded_by, row.declined_sha8) == ("declined", ("claude-code",), H2)


WITH_USER_INFO = "https://ci:made-up@git.example/acme/api.git"
NAMED = "https://git.example/acme/api.git"


async def test_a_repo_name_is_stored_carried_and_answered_without_the_user_info_of_a_url(
    world: World,
) -> None:
    """Fails when a sync stores the user info of the URL sent as `repo_name`, when a sync
    that sends none carries a stored one forward with its user info, or when a memory
    read answers a stored ref's `repo_name` with it."""
    world.memory(1)
    await sync(commit=C1, committed_at=T1, repo_name=WITH_USER_INFO, markers=[marker(1)])
    assert world.row(1).repo_name == world.latest()[("P", NIL_ID)].repo_name == NAMED

    world.ref(2, state="present", repo_name=WITH_USER_INFO)
    await sync(kept=[marker(2, path="")])
    assert (world.row(2).state, world.row(2).repo_name) == ("kept", NAMED)

    world.ref(3, state="declined", repo_name=WITH_USER_INFO)
    await sync(undeclined=[id12(mid(3))])
    assert world.row(3).repo_name == NAMED

    stored = MemoryRef(
        repo_id="0123456789",
        repo_name=WITH_USER_INFO,
        path="AGENTS.md",
        commit=C1,
        state="present",
        content_sha8=H1,
        declined_sha8="",
    )
    answered = instructions._instruction_ref(stored, H1)
    assert answered.repo_name == NAMED and "made-up" not in answered.model_dump_json()


@pytest.mark.parametrize(
    "refused",
    [
        "ci:made-up@git.example/acme/api",
        "https:///ci:made-up@git.example/acme/api",
        "https:///made-up@git.example/acme/api",
    ],
    ids=["no-scheme", "past-the-scheme", "login-after-an-empty-authority"],
)
async def test_a_stored_repo_name_the_type_refuses_is_answered_empty(
    world: World, refused: str
) -> None:
    """Fails when a memory read answers a stored ref's `repo_name` that the wire type of
    a repository reference refuses (a value that, as read, may still hold user info:
    with no scheme at its start, past the scheme it starts with, or after an empty
    authority) as written, when a sync that sends no name writes it to the ref's row,
    when a decline of a line that stays or an undecline, which copy the stored row,
    write it, or when a sync that sends a name and builds the row stores another name."""
    stored = MemoryRef(
        repo_id="0123456789",
        repo_name=refused,
        path="AGENTS.md",
        commit=C1,
        state="present",
        content_sha8=H1,
        declined_sha8="",
    )
    answered = instructions._instruction_ref(stored, H1)
    assert answered.repo_name == "" and "made-up" not in answered.model_dump_json()

    world.ref(2, state="present", repo_name=refused)
    await sync(kept=[marker(2, path="")])
    assert (world.row(2).state, world.row(2).repo_name) == ("kept", "")

    world.ref(3, state="present", repo_name=refused)
    await sync(repo_name="acme/api", declined=[marker(3, sha=H2)])
    assert (world.row(3).declined_sha8, world.row(3).repo_name) == (H2, "")
    world.ref(4, state="declined", declined_sha8=H2, repo_name=refused)
    await sync(repo_name="acme/api", undeclined=[id12(mid(4))])
    assert (world.row(4).declined_sha8, world.row(4).repo_name) == ("", "")

    world.ref(5, state="present", repo_name=refused)
    await sync(repo_name="acme/api", kept=[marker(5, path="")])
    assert (world.row(5).state, world.row(5).repo_name) == ("kept", "acme/api")


async def test_one_row_per_key_per_insert(world: World) -> None:
    world.memory(1)
    await sync(commit=C1, committed_at=T1, markers=[marker(1)], declined=[marker(1, sha=H2)])
    keys = [r.key for r in world.inserts[0]]
    assert len(keys) == len(set(keys)) == 2
    row = world.row(1)
    assert (row.state, row.declined_sha8) == ("present", H2)


async def test_undeclined_clears_decline(world: World) -> None:
    world.ref(1, state="declined", declined_sha8=H2)
    out = await sync(undeclined=[id12(mid(1))])
    assert (out.undeclined, out.unmatched) == (1, 0)
    row = world.row(1)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("declined", "", "")
    assert world.locates == []


async def test_undeclined_clears_declined_rewrite(world: World) -> None:
    world.ref(1, state="present", declined_sha8=H2)
    out = await sync(undeclined=[id12(mid(1))])
    assert out.undeclined == 1
    row = world.row(1)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("present", H1, "")


async def test_undeclined_without_ref_unmatched(world: World) -> None:
    world.memory(1)
    out = await sync(undeclined=[id12(mid(1))])
    assert (out.undeclined, out.unmatched) == (0, 1)
    assert world.inserts == [] and world.locates == []


# ---- a labelled memory, stored in its namespace's derived shadow

SHADOW = "P~derived"


async def test_a_labelled_memory_is_recorded_in_its_shadow_and_applies_with_its_namespace(
    world: World,
) -> None:
    """Fails when a sync records no ref of a labelled memory whose marker it finds, or a
    later commit without the marker leaves its ref present: the ref is stored under the
    shadow, the name loom.memory holds the memory under, and is the namespace's, which
    applies the commit and keeps the only watermark."""
    world.read_sets = {SHADOW: (21,)}
    world.memory(1, SHADOW, label=21)
    out = await sync(commit=C1, committed_at=T1, repo_name="o/app", markers=[marker(1)])
    assert (out.applied, out.present, out.unmatched) == (True, 1, 0)
    assert world.row(1, SHADOW) == RefRow(
        namespace=SHADOW,
        memory_id=mid(1),
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k1",
        repo_name="o/app",
        path="AGENTS.md",
        content_sha8=H1,
        state="present",
        loaded_by=BOTH,
        commit=C1,
        committed_at=T1,
        version=NOW_MS,
    )
    assert [r.namespace for r in world.table if r.memory_id == NIL_ID] == ["P"]
    out = await sync(commit=C2, committed_at=T2, markers=[])
    assert (out.applied, out.declined, out.unmatched) == (True, 1, 0)
    assert (world.row(1, SHADOW).state, world.row(1, SHADOW).commit) == ("declined", C2)


async def test_a_labelled_memorys_decline_is_undone_through_its_shadow_ref(world: World) -> None:
    """Fails when an undecline does not find the ref a decline wrote under the shadow."""
    world.read_sets = {SHADOW: (21,)}
    world.memory(1, SHADOW, label=21)
    out = await sync(declined=[marker(1, sha=H2)])
    assert (out.declined, out.unmatched) == (1, 0)
    out = await sync(undeclined=[id12(mid(1))])
    assert (out.undeclined, out.unmatched) == (1, 0)
    row = world.row(1, SHADOW)
    assert (row.state, row.content_sha8, row.declined_sha8) == ("declined", "", "")


@pytest.mark.parametrize("case", ["no-set", "another-set", "no-row"])
async def test_a_hidden_labelled_memorys_ref_answers_as_no_ref(world: World, case: str) -> None:
    """A ref of the shadow a caller who reads the memory's label set wrote. To a caller
    whose label scope leaves the memory out (it reads no set of the shadow, or another
    one), or for a key with no row under either name, the ref is not there: its marker
    stays unmatched, and is not located since the ref still holds its id, and its undo is
    unmatched. The commit applies to the ref, counted nowhere (`_apply_unread`): a commit
    with the marker finds it, and one without declines it, since the call moves the
    watermark past that commit. Fails when a sync resolves, counts or undoes through it,
    or leaves it present once its line is gone."""
    world.read_sets = {} if case == "no-set" else {SHADOW: (22 if case == "another-set" else 21,)}
    if case != "no-row":
        world.memory(1, SHADOW, label=21)
    stored = world.ref(1, SHADOW, state="present")
    if case == "no-row":
        del world.labels[(ORG, SHADOW, "a", "u", "-", "k1")]
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.applied, out.present, out.unmatched) == (True, 0, 1)
    assert world.locates == []
    assert world.row(1, SHADOW) == replace(
        stored, loaded_by=BOTH, commit=C2, committed_at=T2, version=NOW_MS
    )
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert (out.applied, out.declined) == (True, 0)
    out = await sync(undeclined=[id12(mid(1))])
    assert (out.undeclined, out.unmatched) == (0, 1)
    row = world.row(1, SHADOW)
    assert (row.state, row.content_sha8, row.commit) == ("declined", H1, C3)
    assert [r.memory_id for rows in world.inserts for r in rows if r.memory_id != NIL_ID] == [
        mid(1)
    ] * 2


async def test_unwritable_names_a_namespace_whose_shadow_holds_a_memory_the_caller_reads(
    world: World,
) -> None:
    """A memory of Q's shadow the caller reads, found by a locate or by its stored ref,
    names Q, which the call could not write; one of a set the caller does not read names
    nothing. Fails when a shadow's memory is held under the shadow's own name."""
    world.writable, world.readable = {"P"}, {"Q"}
    world.read_sets = {"Q~derived": (21,)}
    world.memory(1, "Q~derived", label=21)
    world.memory(2, "Q~derived", label=22)
    world.memory(3, "Q~derived", label=21)
    world.ref(3, "Q~derived", state="present")
    world.memory(4, "Q~derived", label=22)
    world.ref(4, "Q~derived", state="present")
    for i, named in ((1, ["Q"]), (2, []), (3, ["Q"]), (4, [])):
        out = await sync(namespaces=["P", "Q"], commit=C1, committed_at=T1 + i, markers=[marker(i)])
        assert (out.unmatched, out.unwritable_namespaces) == (1, named), i


@pytest.mark.parametrize("reads", [True, False], ids=["reads-its-set", "reads-another-set"])
async def test_a_key_moved_into_the_shadow_keeps_its_ref_judged_where_it_lives(
    world: World, reads: bool
) -> None:
    """A ref a sync wrote under P while its memory was P's; a labelled write then moved the
    key into P's shadow under set 21 with its id, deleting P's version. The ref stays the
    memory's, under P: to a caller who reads set 21 the marker resolves through it and a
    commit without it declines it, and to one who does not it answers as no ref, which
    that commit declines counted nowhere. Fails when the ref is judged by P's deleted
    version, or not judged."""
    world.read_sets = {SHADOW: (21 if reads else 22,)}
    world.memory(1)
    world.ref(1, "P", state="present")
    world.watermark("P", T1)
    world.move(1, "P", SHADOW, label=21)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.present, out.unmatched) == ((1, 0) if reads else (0, 1))
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert out.declined == (1 if reads else 0)
    assert (world.row(1, "P").state, world.row(1, "P").commit) == ("declined", C3)
    assert {r.namespace for r in world.table if r.memory_id == mid(1)} == {"P"}


async def test_a_key_moved_back_out_of_the_shadow_keeps_its_shadow_ref(world: World) -> None:
    """A ref a sync wrote under P's shadow while its memory was labelled; a write then moved
    the key back into P with its id, deleting the shadow's version. To a caller who reads
    no set of the shadow the memory is P's and readable: its marker resolves through the
    shadow's ref with no locate, a commit without it declines that ref, and no second ref
    of the memory is written under P. Fails when a shadow's ref is judged by its own name,
    which leaves it out, locates the key in P and records the memory twice."""
    world.memory(1, SHADOW, label=21)
    world.ref(1, SHADOW, state="present")
    world.watermark("P", T1)
    world.move(1, SHADOW, "P")
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.present, out.unmatched) == (1, 0)
    assert world.locates == []
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert out.declined == 1
    assert {r.namespace for r in world.table if r.memory_id == mid(1)} == {SHADOW}
    assert world.row(1, SHADOW).state == "declined"


@pytest.mark.parametrize("why", ["unheld-removal", "no-row"])
async def test_a_namespace_memory_the_label_scope_leaves_out_answers_as_no_ref(
    world: World, why: str
) -> None:
    """A ref of P's own memory whose row carries a removal entry the caller does not hold
    (`LabelScope.unheld`), or whose key has no row under either name: its marker stays
    unmatched and is not located, the commit applies to it counted nowhere, and its undo
    is unmatched. Fails when a sync judges only a shadow's refs, or reads a ref
    whose memory has no row as one the caller reads."""
    world.memory(1)
    stored = world.ref(1, "P", state="present")
    identity = (ORG, "P", "a", "u", "-", "k1")
    if why == "no-row":
        world.located.clear()
        del world.labels[identity]
    else:
        world.removed[identity] = ("gone",)
        world.unheld = {"P": ("gone",)}
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.applied, out.present, out.unmatched) == (True, 0, 1)
    assert world.locates == []
    assert world.row(1, "P") == replace(
        stored, loaded_by=BOTH, commit=C2, committed_at=T2, version=NOW_MS
    )
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert (out.applied, out.declined) == (True, 0)
    out = await sync(undeclined=[id12(mid(1))])
    assert (out.undeclined, out.unmatched) == (0, 1)
    assert (world.row(1, "P").state, world.row(1, "P").commit) == ("declined", C3)


async def test_unwritable_names_a_namespace_only_for_a_memory_the_caller_is_served(
    world: World,
) -> None:
    """A stored ref of Q's own memory names Q, which the call could not write, while the
    caller's label scope serves the memory: not when its row carries a removal the caller
    does not hold, nor once a labelled write moved its key into Q's shadow under a set the
    caller does not read: those ids answer as ones no ref knows, located and found nowhere
    the caller reads. Fails when a ref of the namespace's own name holds it unjudged."""
    world.writable, world.readable = {"P"}, {"Q"}
    world.read_sets = {"Q~derived": (21,)}
    for i in (1, 2, 3):
        world.memory(i, "Q")
        world.ref(i, "Q", state="present")
    world.removed[(ORG, "Q", "a", "u", "-", "k2")] = ("gone",)
    world.unheld = {"Q": ("gone",)}
    world.move(3, "Q", "Q~derived", label=22)
    for i, named in ((1, ["Q"]), (2, []), (3, [])):
        out = await sync(namespaces=["P", "Q"], commit=C1, committed_at=T1 + i, markers=[marker(i)])
        assert (out.unmatched, out.unwritable_namespaces) == (1, named), i
    assert world.locates == [(["Q"], [mid(2)[:13]]), (["Q"], [mid(3)[:13]])]


async def test_unwritable_locates_an_id_whose_every_ref_is_hidden(world: World) -> None:
    """A restore keeps memory ids: one id's memory sits in B's shadow under a set the caller
    does not read, with a ref there, and in C, which the caller reads, with none. The hidden
    ref answers as no ref, so the id is located as one no ref knows and names C, as it does
    with no ref at all. Fails when a hidden ref still counts as found."""
    world.writable, world.readable = {"P"}, {"B", "C"}
    world.read_sets = {"B~derived": (21,)}
    world.memory(1, "B~derived", label=22)
    world.memory(1, "C")
    for with_ref in (False, True):
        if with_ref:
            world.ref(1, "B~derived", state="present")
        world.locates.clear()
        out = await sync(
            namespaces=["P", "B", "C"],
            commit=C1,
            committed_at=T1 + with_ref,
            markers=[marker(1)],
        )
        assert (out.unmatched, out.unwritable_namespaces) == (1, ["C"]), with_ref
        assert world.locates[-1] == (["B", "C"], [mid(1)[:13]]), with_ref


async def test_a_failed_head_read_after_the_writes_names_no_namespace_from_a_ref(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writes land before `unwritable_namespaces` judges the stored refs of the
    namespaces the call could not write: a failed head read there answers the sync with
    what it wrote, names nothing from those refs, and is noted. Fails when it fails the
    sync, or serves a ref it could not judge."""
    world.writable, world.readable = {"P"}, {"Q"}
    world.memory(1)
    world.memory(2, "Q")
    world.ref(2, "Q", state="present")
    reads = 0

    async def label_heads(keys: Sequence[tuple[str, ...]], **kw: Any) -> dict[Any, Any]:
        nonlocal reads
        reads += 1
        if reads > 1:  # the sync's own refs are judged first
            raise RuntimeError("ClickHouse unreachable")
        return await world.label_heads(keys, **kw)

    monkeypatch.setattr(instructions, "label_heads_by_identity_keys", label_heads)
    world.ref(3, "P", state="present")
    out = await sync(
        namespaces=["P", "Q"], commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
    )
    assert (out.present, out.declined, out.unmatched, out.unwritable_namespaces) == (1, 1, 1, [])
    assert world.row(1).state == "present" and world.row(3).state == "declined"
    assert world.locates == [(["P"], [mid(1)[:13]])]
    assert any("unwritable_labels_unread" in note for note in degradations.current())


@pytest.mark.parametrize("reads", [True, False], ids=["reads-its-set", "reads-another-set"])
async def test_a_kept_version_beside_its_shared_row_keeps_its_ref_to_who_reads_it(
    world: World, reads: bool
) -> None:
    """A person's kept version lives in P's shadow under set 21 beside the shared row of
    its key in P, with the same identity and memory id, both live; a sync by that person
    wrote its ref under the shadow. The shared row is the memory of no ref, and a caller
    who does not read set 21 does not read the kept version: to that caller the ref
    answers as no ref, its marker stays unmatched and is not located (the ref holds the
    id, which the shared row has too), and a commit without it declines it counted
    nowhere.
    Fails when the kept version's ref is judged by the shared row under the other name,
    which no move left."""
    world.read_sets = {SHADOW: (21 if reads else 22,)}
    world.memory(1, "P", tagged=False)
    world.memory(1, SHADOW, label=21)
    world.ref(1, SHADOW, state="present", loaded_by=("codex",))
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.present, out.unmatched) == ((1, 0) if reads else (0, 1))
    assert world.locates == []
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert out.declined == (1 if reads else 0)
    assert (world.row(1, SHADOW).state, world.row(1, SHADOW).commit) == ("declined", C3)
    assert {r.namespace for r in world.table if r.memory_id == mid(1)} == {SHADOW}


@pytest.mark.parametrize("fails", ["head-read", "label-scope"])
async def test_a_failed_judgement_before_the_writes_fails_the_sync_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The sync judges its stored refs (`_hidden_refs`) before it writes: a head read or a
    label scope load that fails there fails the call, and no ref and no watermark is
    written. Fails when a failed judgement serves the refs it could not judge, or hides
    them and writes past them."""
    world.memory(1)
    world.ref(1, "P", state="present")
    world.ref(2, "P", state="present")

    async def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("ClickHouse unreachable")

    if fails == "head-read":
        monkeypatch.setattr(instructions, "label_heads_by_identity_keys", broken)
    else:
        monkeypatch.setattr(label_scope, "_loader", broken)
    with pytest.raises(RuntimeError, match="ClickHouse unreachable"):
        await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert world.inserts == []


@pytest.mark.parametrize("change", ["re-added", "rewritten", "moved-file", "kept"])
async def test_a_commit_applies_to_a_hidden_ref_counted_nowhere(world: World, change: str) -> None:
    """A ref of a labelled memory the caller does not read, whose marker the commit holds:
    a line declined before and now back, a rewritten line, a line moved to another loaded
    file, a kept line. The commit applies to it as to a ref the caller reads (present at
    the marker's hash, path and loaded_by; kept stays kept at its hash), counted nowhere:
    the call moves the watermark past the commit, so a reader's sync would not apply it.
    The marker stays unmatched and is not located: the ref still holds its id.
    Fails when a hidden ref keeps what the reader's last sync left."""
    world.read_sets = {SHADOW: (22,)}
    world.memory(1, SHADOW, label=21)
    state = {"re-added": "declined", "kept": "kept"}.get(change, "present")
    world.ref(1, SHADOW, state=state, loaded_by=("codex",))
    world.watermark("P", T1)
    sha = H2 if change == "rewritten" else H1
    path = "CLAUDE.md" if change == "moved-file" else "AGENTS.md"
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1, sha=sha, path=path)])
    assert (out.applied, out.present, out.kept, out.declined, out.unmatched) == (
        True,
        0,
        0,
        0,
        1,
    )
    assert world.locates == []
    row = world.row(1, SHADOW)
    assert (row.state, row.content_sha8, row.path, row.loaded_by, row.commit) == (
        "kept" if change == "kept" else "present",
        sha,
        path,
        BOTH,
        C2,
    )


async def test_a_hidden_ref_holds_its_id_against_a_restored_copy(world: World) -> None:
    """A restore keeps memory ids: Q holds a copy of memory 1, with no ref, beside the ref
    of memory 1 in P's shadow (set 21). A caller who reads set 22 does not read that ref,
    and its sync of P and Q at a commit that holds the marker locates nothing and writes
    no ref of Q's copy: the hidden ref holds the id, so its marker answers unmatched, as
    one whose refs sit elsewhere does, and the commit applies to the hidden ref uncounted.
    A reader of set 21 then still resolves the marker, at a rewritten line, to the one
    ref. Fails when the hidden ref is left out of the refs that decide whether a marker's
    id is known: the locate writes a second ref of the id under Q, and from then on the
    marker resolves nowhere, for every caller."""
    world.writable = {"P", "Q"}
    world.read_sets = {SHADOW: (22,)}
    world.memory(1, SHADOW, label=21)
    world.memory(1, "Q")
    world.ref(1, SHADOW, state="present", loaded_by=("codex",))
    world.watermark("P", T1)
    world.watermark("Q", T1)
    out = await sync(namespaces=["P", "Q"], commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.present, out.unmatched) == (0, 1)
    assert (world.locates, (("Q", mid(1)) in world.latest())) == ([], False)
    assert (world.row(1, SHADOW).commit, world.row(1, SHADOW).loaded_by) == (C2, BOTH)
    world.read_sets = {SHADOW: (21,)}
    out = await sync(namespaces=["P", "Q"], commit=C3, committed_at=T3, markers=[marker(1, H2)])
    assert (out.present, out.unmatched) == (1, 0)
    assert (world.row(1, SHADOW).commit, world.row(1, SHADOW).content_sha8) == (C3, H2)


# Memory ids whose first 12 hex digits are memory 1's, as a restore can leave them.
TWIN, TWIN2 = mid(1)[:13] + "-4bbb-8ccc-eeeeeeeeeeee", mid(1)[:13] + "-4bbb-8ccc-ffffffffffff"


@pytest.mark.parametrize("beside", ["two-hidden-refs", "served-refs-of-the-call"])
async def test_a_commit_leaves_a_hidden_ref_whose_marker_is_not_its_alone(
    world: World, beside: str
) -> None:
    """A hidden ref of memory 1 (P's shadow, set 21, which the caller does not read) whose
    marker the commit holds, where its 12 hex digits name more refs of the call: a second
    hidden ref, or two served refs of P. The marker resolves to none of them, so the
    commit leaves the hidden ref as it is, as `_apply_markers` leaves a ref whose marker
    did not resolve to it. Fails when the commit finds the hidden ref through a marker
    another ref shares."""
    world.read_sets = {SHADOW: (22,)}
    world.memory(1, SHADOW, label=21)
    hidden = world.ref(1, SHADOW, state="present", loaded_by=("codex",))
    if beside == "two-hidden-refs":
        world.memory(101, SHADOW, label=21, memory_id=TWIN)
        world.ref(101, SHADOW, memory_id=TWIN, state="present", loaded_by=("codex",))
    else:
        for i, twin in ((101, TWIN), (102, TWIN2)):
            world.memory(i, memory_id=twin)
            world.ref(i, "P", memory_id=twin, state="present", loaded_by=("codex",))
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
    assert (out.present, out.unmatched, world.locates) == (0, 1, [])
    assert world.row(1, SHADOW) == hidden


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-a-hidden-ref"])
@pytest.mark.parametrize("act", ["marker", "decline", "keep", "undo"])
async def test_a_served_ref_resolves_its_marker_beside_a_hidden_ref_of_the_id(
    world: World, act: str, beside: bool
) -> None:
    """A served ref of P (memory 101, whose id shares memory 1's 12 hex digits) and, in one
    case, a hidden ref of memory 1 in P's shadow (set 21, which the caller does not read)
    that shares the digits. A marker the commit holds, a decline, a keep and an undo of the
    id each resolve to the served ref with or without the hidden one, look nothing up, and
    leave the hidden ref as it is. Fails when a hidden ref counts toward the several refs
    that leave the id unmatched."""
    world.read_sets = {SHADOW: (22,)}
    world.memory(101, memory_id=TWIN)
    world.ref(
        101,
        "P",
        memory_id=TWIN,
        state="present",
        loaded_by=("codex",),
        declined_sha8=H2 if act == "undo" else "",
    )
    if beside:
        world.memory(1, SHADOW, label=21)
        hidden = world.ref(1, SHADOW, state="present", loaded_by=("codex",))
    world.watermark("P", T1)
    if act == "marker":
        out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
        written = (out.present, "commit", C2)
    elif act == "decline":
        out = await sync(declined=[marker(1, sha=H2)])
        written = (out.declined, "declined_sha8", H2)
    elif act == "keep":
        out = await sync(kept=[marker(1)])
        written = (out.kept, "state", "kept")
    else:
        out = await sync(undeclined=[id12(mid(1))])
        written = (out.undeclined, "declined_sha8", "")
    counted, column, value = written
    row = world.row(101, memory_id=TWIN)
    assert (counted, out.unmatched, world.locates, getattr(row, column)) == (1, 0, [], value)
    if act == "marker":
        assert row.loaded_by == BOTH
    if beside:
        assert world.row(1, SHADOW) == hidden


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-a-hidden-ref"])
async def test_a_marker_a_served_ref_resolves_beside_a_hidden_ref_names_no_unwritable_namespace(
    world: World, beside: bool
) -> None:
    """P is synced at the commit, so no namespace applies it, and a loaded marker that no
    single served ref of the call resolves is judged for `unwritable_namespaces`. X, which
    the call reads and cannot write, holds a ref of memory 1 and is older than the commit.
    P holds a served ref of memory 101, whose id shares memory 1's 12 hex digits, and in
    one case P's shadow holds a hidden ref of memory 1 (set 21, which the caller does not
    read). The served ref resolves the marker with or without the hidden one, so X is not
    named. Fails when the hidden ref counts toward the several refs that leave the marker
    unresolved."""
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.read_sets = {SHADOW: (22,)}
    world.watermark("P", T1)
    world.memory(1, "X")
    world.ref(1, "X")
    world.memory(101, memory_id=TWIN)
    world.ref(101, "P", memory_id=TWIN)
    if beside:
        world.memory(1, SHADOW, label=21)
        world.ref(1, SHADOW)
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.applied, out.unmatched, out.unwritable_namespaces) == (False, 0, [])
    assert world.inserts == []


@pytest.mark.parametrize("copy", ["Z", "W"], ids=["not-tried", "taken-up-unreadable"])
@pytest.mark.parametrize("applies", [True, False], ids=["applied", "not-applied"])
async def test_a_ref_of_a_namespace_the_token_does_not_read_names_no_fewer_unwritable(
    world: World, copy: str, applies: bool
) -> None:
    """X, which the call reads and cannot write, holds memory 1, whose marker no ref of the
    call resolves. A namespace the token does not read, a restored copy of X with the same
    memory ids, holds a ref of memory 1: Z, which the call neither names nor takes up, or
    W, which it takes up and cannot read. X is named in `unwritable_namespaces` with or
    without that ref, whether P applies the commit or is synced at it. Fails when the
    copy's ref counts as knowing the id, so the id is not looked up in X."""
    world.readable = {"X"}
    world.taken_up = ["X", "W"]
    world.memory(1, "X")
    answers = []
    for with_copy in (False, True):
        world.table = []
        if not applies:
            world.watermark("P", T1)
        if with_copy:
            world.ref(1, copy, state="present", loaded_by=("codex",))
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        answers.append((out.applied, out.unwritable_namespaces))
    assert answers == [(applies, ["X"])] * 2


async def test_a_failed_head_read_looks_up_an_id_only_an_unread_namespace_knows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X, which the call reads and cannot write, holds memory 1 with no ref, and a ref of
    memory 2, so `unwritable_namespaces` reads the heads of X's refs; that read fails. W,
    which the call takes up and cannot read, holds a ref of memory 1 in one case. No head
    read judged W's ref, so memory 1 is looked up and X is named with or without it.
    Fails when an id that only an unjudged ref knows is left unlooked up on a failed read."""
    world.readable = {"X"}
    world.taken_up = ["X", "W"]
    world.memory(1, "X")
    world.memory(2, "X")

    async def label_heads(keys: Sequence[tuple[str, ...]], **kw: Any) -> dict[Any, Any]:
        raise RuntimeError("ClickHouse unreachable")

    monkeypatch.setattr(instructions, "label_heads_by_identity_keys", label_heads)
    answers = []
    for with_ref in (False, True):
        world.table = []
        world.watermark("P", T1)
        world.ref(2, "X", state="present")
        if with_ref:
            world.ref(1, "W", state="present")
        out = await sync(
            include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
        )
        answers.append(out.unwritable_namespaces)
    assert answers == [["X"], ["X"]]
    assert any("unwritable_labels_unread" in note for note in degradations.current())


async def test_an_undo_whose_only_ref_sits_in_an_unread_namespace_checks_the_same_reach(
    world: World,
) -> None:
    """An undo of memory 1, which no ref of the call holds, always counts, so the namespaces
    the call takes up are checked for reach whether or not W, which the call takes up and
    cannot read, holds a ref of memory 1. Fails when W's ref decides whether the reach
    checks run."""
    world.readable = {"X"}
    world.taken_up = ["X", "W"]
    seen = []
    for with_ref in (False, True):
        world.table = []
        world.reaches.clear()
        if with_ref:
            world.ref(1, "W", state="declined")
        out = await sync(include_taken_up=True, undeclined=[id12(mid(1))])
        seen.append((out.unmatched, out.unwritable_namespaces, world.viewer_checks()))
    assert seen == [(1, [], ["X", "W"])] * 2


async def test_a_ref_of_an_unread_namespace_leaves_its_marker_unresolved_and_judged(
    world: World,
) -> None:
    """P applies the commit and holds memory 1, as does X, a restored copy the call takes
    up and reads but cannot write. W, which the call takes up and cannot read, holds a ref
    of memory 1 in one case. Without it the marker is looked up in P and recorded there,
    and `unwritable_namespaces` checks no reach. With it the marker's id is held by a ref,
    so it is not looked up and stays unmatched, as a ref of any other namespace leaves it,
    and `unwritable_namespaces` then checks reach on X and W, looks the id up and names X.
    It pins that stated behaviour; fails when either answer changes."""
    world.readable = {"X"}
    world.taken_up = ["X", "W"]
    world.memory(1, "P")
    world.memory(1, "X")
    seen = []
    for with_ref in (False, True):
        world.table = []
        world.reaches.clear()
        if with_ref:
            world.ref(1, "W", state="present")
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        answer = (out.present, out.unmatched, out.unwritable_namespaces, world.viewer_checks())
        seen.append(answer)
    assert seen == [(1, 0, [], []), (0, 1, ["X"], ["X", "W"])]


async def test_refs_of_a_namespace_the_call_does_not_name_change_no_sync_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync reads the repository's refs of the namespaces it writes and, for the ids it
    names, of every namespace. Its answer, the statements, rows and bytes it counts and its
    ledger columns are the same with or without a ref of another memory (memory 2, where
    the marker names memory 1) in a namespace the call does not name, beside a ref of P or
    none. A ref of the marker's own id there skips the lookup of its id, which the ledger
    row still counts. Each read of the refs is noted as one statement of 100 bytes a ref
    it selects, and one more once the sync has judged which it serves. Fails when the
    request counts the read, or none past it."""
    from server.core import request_work
    from server.observability.event_args import request_work_columns

    def note(n: int) -> None:
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})

    stored, hidden_refs = world.refs_for_repo, instructions._hidden_refs

    async def counted(org: str, repo_id: str, names: Any, **kw: Any) -> RepoRefs:
        refs = await stored(org, repo_id, names, **kw)
        note(len(refs.refs))
        return refs

    async def then_counted(*a: Any) -> Any:
        hidden = await hidden_refs(*a)
        note(0)
        return hidden

    monkeypatch.setattr(world, "refs_for_repo", counted)
    monkeypatch.setattr(instructions, "_hidden_refs", then_counted)
    world.memory(1)
    seen: dict[tuple[bool, bool], tuple[Any, ...]] = {}
    for mine in (False, True):
        for other in (False, True):
            world.table = []
            world.watermark("P", T1)
            if mine:
                world.ref(1, "P", state="present", loaded_by=("codex",))
            if other:
                world.ref(2, "Z", state="present", loaded_by=("codex",))
            bag = RequestWork()
            with http_owner({}), bind(bag):
                out = await sync(commit=C2, committed_at=T2, markers=[marker(1)])
            work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
            assert work == (1, 0, 0), (mine, other)
            seen[(mine, other)] = (out.model_dump(), work, request_work_columns(bag))
    assert seen[(False, False)] == seen[(False, True)]
    assert seen[(True, False)] == seen[(True, True)]


async def test_the_syncs_refs_read_runs_unseen_with_its_op_alone_in_its_log_comment(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sync's read of the repository's refs covers the refs of the ids it names in every
    namespace, so it runs as private work: its `log_comment` holds the op alone
    (`ch.op_named`), the request
    id is in neither `log_comment` nor `query_id`, its statement counts nowhere, and a
    record it logs is held until it ends. Fails when the read carries the request id or
    counts, or when its record is logged at once or dropped."""
    import logging

    from server.core import ch, request_work

    comments: list[str] = []
    query_ids: list[str | None] = []
    stored = world.refs_for_repo

    def logged() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage() == "refs past the cap"]

    async def read(org: str, repo_id: str, names: Any, **kw: Any) -> RepoRefs:
        comments.append(ch.query_settings()["log_comment"])
        query_ids.append(ch.statement_settings("SELECT 1").get("query_id"))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        logging.getLogger("server.memory.store.instructions").warning("refs past the cap")
        assert logged() == [], "held until the read ends"
        return await stored(org, repo_id, names, **kw)

    monkeypatch.setattr(world, "refs_for_repo", read)
    world.memory(1)
    bag = RequestWork()
    with http_owner({}), bind(bag), ch.query_tag("memory.instructions_sync req-123"):
        await sync(commit=C1, committed_at=T1, markers=[marker(1)])
    assert comments == ["memory.instructions_sync"]
    assert query_ids and not any(q and "req-123" in q for q in query_ids)
    assert bag.ch_statements == 0
    assert logged() == ["refs past the cap"]


async def test_a_ref_outside_the_requests_read_scope_answers_as_no_ref(world: World) -> None:
    """A token bounded to user v reads v's rows alone: the ref of u's memory answers as no
    ref, its marker stays unmatched and a commit without it declines it counted nowhere,
    while the ref of v's memory resolves and is counted. Fails when a ref is judged by its
    label alone."""
    world.scope_read = ReadFilters(scope="own", user_id="v", session_id=None)
    world.memory(1)
    world.ref(1, "P", state="present", loaded_by=BOTH)
    world.memory(2, user="v")
    world.ref(2, "P", user="v", state="present", loaded_by=("codex",))
    world.watermark("P", T1)
    out = await sync(commit=C2, committed_at=T2, markers=[marker(1), marker(2)])
    assert (out.present, out.unmatched) == (1, 1)
    out = await sync(commit=C3, committed_at=T3, markers=[])
    assert out.declined == 1
    assert world.row(1).state == world.row(2).state == "declined"


async def test_a_sync_withholds_its_store_parts_whatever_its_refs(world: World) -> None:
    """The statements a sync runs depend on refs whose memories the caller does not read
    (their heads are read, their markers located), so its answer's `Server-Timing` leaves
    out the statements and the bytes read, with refs and without. Fails when a sync
    answers them."""
    for with_ref in (False, True):
        if with_ref:
            world.ref(1, SHADOW, state="present")
        bag = RequestWork()
        with bind(bag):
            await sync(commit=C1, committed_at=T1 + with_ref, markers=[marker(1)])
        assert bag.store_parts_withheld, with_ref


# ---- namespaces


async def test_no_namespace(world: World) -> None:
    out = await sync(namespaces=["Z"], commit=C1, committed_at=T1)
    assert (out.reason, out.refused_namespace) == ("no_namespace", "")
    assert world.inserts == []


async def test_not_writable_reason(world: World) -> None:
    world.readable = {"X"}
    out = await sync(namespaces=["Z", "X"], commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.reason, out.refused_namespace) == ("not_writable", "X")
    assert world.inserts == []


async def test_unverified_reach_fails_closed(world: World) -> None:
    world.unverified = {"P"}
    out = await sync(commit=C1, committed_at=T1)
    assert out.reason == "no_namespace" and world.inserts == []


async def test_optional_namespace_refused_is_skipped(world: World) -> None:
    world.readable = {"X"}
    out = await sync(optional_namespaces=["X", "Q"], commit=C1, committed_at=T1)
    assert (out.reason, out.applied) == ("", True)
    out = await sync(namespaces=["Z"], optional_namespaces=["P"], commit=C2, committed_at=T2)
    assert (out.reason, out.applied) == ("", True)


async def test_too_many_namespaces(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.writable = {f"n{i}" for i in range(17)}

    async def mine(org: str) -> list[str]:
        return sorted(world.writable)

    monkeypatch.setattr("server.auth.context.resolve_my_namespaces", mine)
    out = await sync(namespaces=[], commit=C1, committed_at=T1)
    assert out.reason == "too_many_namespaces" and world.inserts == []
    world.writable.discard("n0")
    out = await sync(namespaces=[], commit=C1, committed_at=T1)
    assert out.reason == "" and len(world.inserts[0]) == 16


async def test_a_soft_deleted_namespace_is_never_written_unasked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token may write all 17, but `namespace.delete` soft-deleted `n0`: a call that
    names none neither counts it toward the limit nor writes it."""
    world.writable = {f"n{i}" for i in range(17)}

    async def mine(org: str) -> list[str]:
        return sorted(world.writable)

    async def deleted(org: str) -> frozenset[str]:
        return frozenset({"n0"})

    monkeypatch.setattr("server.auth.context.resolve_my_namespaces", mine)
    monkeypatch.setattr("server.identity.app.namespace_kinds.deleted", deleted)
    out = await sync(namespaces=[], commit=C1, committed_at=T1)
    assert out.reason == "" and len(world.inserts[0]) == 16
    assert "n0" not in {r.namespace for r in world.inserts[0]}


async def test_taken_up_namespaces_written_when_writable(world: World) -> None:
    world.writable = {"P", "T"}
    world.taken_up = ["T"]
    world.memory(1, "T")
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.present == 1 and world.row(1, "T").state == "present"


async def test_sync_reports_unwritable_taken_up_namespace(world: World) -> None:
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.memory(1, "X")
    world.memory(2, "P")
    out = await sync(
        include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
    )
    assert (out.reason, out.applied, out.present, out.unmatched) == ("", True, 1, 1)
    assert out.unwritable_namespaces == ["X"]
    assert {r.namespace for r in world.table} == {"P"}

    # X synced at the commit by a writer: its markers are recorded there.
    world.watermark("X", T1)
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unwritable_namespaces == []


async def test_unwritable_from_an_undecline_needs_no_locate(world: World) -> None:
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.ref(1, "X", state="declined")
    world.watermark("X", T3)
    out = await sync(include_taken_up=True, undeclined=[id12(mid(1))])
    assert (out.unmatched, out.unwritable_namespaces) == (1, ["X"])
    assert world.locates == []


@pytest.mark.parametrize("why", ["not_readable", "unverified"])
async def test_an_unreadable_taken_up_namespace_is_never_named(world: World, why: str) -> None:
    world.taken_up = ["X"]
    if why == "unverified":
        world.unverified = {"X"}
    world.memory(1, "X")
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.unmatched, out.unwritable_namespaces) == (1, [])


async def test_unwritable_reads_nothing_when_the_refs_answer(world: World) -> None:
    """Every marker resolved, or a team marker no namespace tried can hold (its ref sits in
    X, synced at the commit): no viewer check and no locate."""
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.ref(1, "P")
    world.ref(2, "X")
    world.watermark("X", T1)
    out = await sync(
        include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1), marker(2)]
    )
    assert (out.unmatched, out.unwritable_namespaces) == (1, [])
    assert world.viewer_checks() == [] and world.locates == []


@pytest.mark.parametrize("ref_in", ["", "X", "X~derived", "W"])
async def test_an_id_no_tried_namespace_can_hold_is_never_looked_up(
    world: World, ref_in: str
) -> None:
    """P, X (read, not writable) and W (taken up, not read) are synced at the commit, so no
    namespace the call tried can hold memory 1's marker, which no ref of the call resolves.
    It checks no reach and looks nothing up, with a ref of the id in X, a hidden one in
    X's shadow (set 21, where the caller reads 22), one in W, or none. Fails when a ref of
    the id decides whether the lookup runs."""
    world.readable = {"X"}
    world.taken_up = ["X", "W"]
    world.read_sets = {"X~derived": (22,)}
    world.memory(1, "X")
    for ns in ("P", "X", "W"):
        world.watermark(ns, T1)
    if ref_in:
        if ref_in == "X~derived":
            world.memory(1, ref_in, label=21)
        world.ref(1, ref_in, state="present")
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert (out.applied, out.unwritable_namespaces) == (False, [])
    assert world.viewer_checks() == [] and world.locates == []


async def test_an_id_whose_only_ref_sits_in_a_readable_namespace_not_tried_is_looked_up(
    world: World,
) -> None:
    """Y, which the token reads and the call neither names nor takes up, holds a ref of
    memory 1, and X, which the call reads and cannot write, holds memory 1. The id has no
    ref in a namespace the call tried, so it is looked up and X is named, with or without
    Y's ref. Fails when Y's ref counts as knowing the id."""
    world.readable = {"X", "Y"}
    world.taken_up = ["X"]
    world.memory(1, "X")
    world.memory(1, "Y")
    answers = []
    for with_ref in (False, True):
        world.table = []
        world.watermark("P", T1)
        if with_ref:
            world.ref(1, "Y", state="present")
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        answers.append(out.unwritable_namespaces)
    assert answers == [["X"], ["X"]]


async def test_a_hidden_ref_of_a_tried_namespace_that_cannot_hold_the_id_leaves_it_looked_up(
    world: World,
) -> None:
    """X and V are read, not writable, and tried; X is synced at the commit, so it cannot
    hold memory 1's marker, and V is older. X's shadow holds a hidden ref of memory 1 (set
    21, where the caller reads 22), and V holds memory 1. The hidden ref does not know the
    id, so the id is looked up and V is named, with or without it. Fails when the hidden
    ref counts as knowing the id."""
    world.readable = {"X", "V"}
    world.taken_up = ["X", "V"]
    world.read_sets = {"X~derived": (22,)}
    world.memory(1, "V")
    world.memory(1, "X~derived", label=21)
    answers = []
    for with_ref in (False, True):
        world.table = []
        world.watermark("P", T1)
        world.watermark("X", T1)
        if with_ref:
            world.ref(1, "X~derived", state="present")
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        answers.append(out.unwritable_namespaces)
    assert answers == [["V"], ["V"]]


async def test_sync_reports_unwritable_when_own_namespace_current(world: World) -> None:
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.watermark("P", T1)
    world.memory(1, "X")
    for _ in range(2):  # a same-commit retry gets the same answer
        world.locates.clear()
        out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
        assert (out.reason, out.applied, out.unmatched) == ("", False, 0)
        assert out.unwritable_namespaces == ["X"]
        assert world.locates == [(["X"], [mid(1)[:13]])]
    assert world.inserts == []

    # The marker's ref sits in X and X's watermark is older: named with no locate.
    world.ref(1, "X")
    world.locates.clear()
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unwritable_namespaces == ["X"] and world.locates == []

    # X synced at the commit: nothing named, no viewer check, no locate.
    world.watermark("X", T1)
    world.reaches.clear()
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unwritable_namespaces == []
    assert world.viewer_checks() == [] and world.locates == []


async def test_a_marker_whose_ref_sits_here_is_never_unwritable(world: World) -> None:
    world.readable = {"X"}
    world.taken_up = ["X"]
    world.watermark("P", T1)
    world.ref(1, "P")
    out = await sync(include_taken_up=True, commit=C1, committed_at=T1, markers=[marker(1)])
    assert out.unwritable_namespaces == [] and world.viewer_checks() == []


# ---- the op


def test_repo_given_as_a_remote_url_is_its_tag() -> None:
    from server.code.domain.index.remote import reference_tag

    url = "https://ci:made-up@git.example/Acme/Api.git"
    assert instructions.normalise_repo(url) == reference_tag(url) == "repo:f838eeb29e"
    assert instructions.normalise_repo(TAG) == TAG
    with pytest.raises(ValidationError) as e:
        instructions.normalise_repo("not a repository")
    assert "not a repository" not in str(e.value)


def test_a_login_that_holds_an_at_sign_gives_the_repository_its_own_tag() -> None:
    """Fails when a `repo` whose login holds an `@` is refused, or gives the repository
    another tag than its own."""
    login = "first.last@corp.example@git.example:acme/api.git"
    assert instructions.normalise_repo(login) == "repo:f838eeb29e"


def test_a_repo_whose_reduction_holds_an_at_sign_in_a_part_is_refused() -> None:
    """Fails when a `repo` whose reduction holds an `@` in a part is given a tag, or when
    its refusal holds a part of the value."""
    for repo in ("https://git.example/acme/api@v2", "ci:made/up/more@git.example/acme/api"):
        with pytest.raises(ValidationError) as e:
            instructions.normalise_repo(repo)
        assert "git.example" not in str(e.value) and "made" not in str(e.value)


def test_a_repo_that_is_a_path_on_the_machine_is_refused() -> None:
    """Fails when a `repo` that is a path on the machine, plain or as a `file` URL, is
    given a tag from its folders, or when its refusal holds a part of the value."""
    for repo in ("/srv/git/acme/api.git", "file:///srv/git/acme/api.git"):
        with pytest.raises(ValidationError) as e:
            instructions.normalise_repo(repo)
        assert "srv" not in str(e.value) and "acme" not in str(e.value)


def test_the_audit_row_counts_what_the_call_wrote_from_the_answer_the_transport_passes() -> None:
    """Fails when the subject the transport writes for a sync is not built from the answer
    as both transports pass it, its JSON dump (`arg_check.served`): a builder that reads
    the handler's model raises there, and the row stores `{}`. The row holds counts, never
    the markers or the remote URL."""
    url = "https://user:secret@github.com/owner/app.git"
    body = InstructionsSyncInput(
        org=ORG, repo=url, commit=C1, committed_at=T1, markers=[marker(1)], declined=[marker(2)]
    )
    # The answer's counts differ from the input's lists: the list counts come from the
    # input, `rows` from the answer.
    out = instructions.InstructionsSyncOutput(
        applied=True, present=3, declined=2, kept=4, undeclined=1
    )
    _, answer = arg_check.served(out)
    subject = audit.op_subject(memory_instructions_sync, body, answer)
    assert subject == {
        "repo": instructions.normalise_repo(url),
        "commit": C1,
        "markers": 1,
        "declined": 1,
        "kept": 0,
        "undeclined": 0,
        "applied": True,
        "rows": 10,
    }
    assert "secret" not in str(subject) and "loom:" not in str(subject)


def test_the_op_is_a_row_scoped_audited_write() -> None:
    """The transport asks for VIEWER so that a token that writes nowhere is answered
    `not_writable`; the handler checks WRITER on each namespace it records in."""
    op = memory_instructions_sync
    assert (op.required_role, op.audit, op.writes, op.idempotent) == (Role.VIEWER, True, True, True)
    assert op.skip_namespace_authz and op.row_scoped and not op.session_content
    assert op.maturity == "experimental" and not op.read_only


async def test_forget_called(world: World) -> None:
    nothing = instruction_hide._TargetRefs({}, over=False)
    instruction_hide._ORG.put(ORG, False)
    instruction_hide._PRESENT.put((ORG, REPO, "P"), nothing)
    instruction_hide._PRESENT.put(("other", REPO, "P"), nothing)
    await sync(commit=C1, committed_at=T1)
    assert instruction_hide._ORG.get(ORG) is True
    assert (ORG, REPO, "P") not in instruction_hide._PRESENT
    assert ("other", REPO, "P") in instruction_hide._PRESENT
