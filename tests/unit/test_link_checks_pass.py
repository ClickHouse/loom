"""The link target check pass over in-memory stores: a namespace's first visit backfills
its live links, page by page from its cursor, and the tail takes what is written later;
a declared scheme is stored `unresolvable` with no lookup, an address that spells it with
no `//` too; a retraction's tombstone stands above its live row whatever clock each insert
meets; the rotation looks the due unresolved rows up again, keeps its share of a turn and
rests after a lap, and its rewrites never outrank a later tombstone; a change of the declared schemes is applied to
the stored rows in a walk resumed across turns, which a further change restarts over the
rows it rewrote; the erasure fence withdraws what an erasure removed from any step's page,
and the next turn finishes a fence a failure cut after its insert; a page writes its fence
once, and a pass counts each row it wrote once; a turn keeps to its page budget, a
read's lookup batches included; every row carries its link's removals and a lookup its
target holders', a link row that may derive nothing gets no row, and nothing is written
until every replica runs the label columns' migration; and a cursor an older build wrote
last walks the namespace again, then replays the tail from where that build left it."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import governance_journal, org_registry
from server.core.ch import quorum_writes_var, sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.erasure.app import ledger_reads
from server.knowledge.app import gaps, item_links_read, item_links_write, source_profile
from server.knowledge.app import link_checks as lc
from server.knowledge.domain import link_checks as domain
from server.knowledge.domain.addresses import key
from server.knowledge.domain.link_checks import Holder, LinkEnd
from server.knowledge.domain.source_profile import ProfileUnreadable, SourceProfile, StoredProfile
from server.knowledge.store import link_checks as store
from server.knowledge.store import sources as source_store
from server.workers import pass_context, status

# The fence as the pass asks it, before the fixture stands in for it.
ERASURE_SINCE = gaps.erasure_since
ORG, NS = "acme", "eng"
CURSOR, FENCE = domain.cursor_key(ORG, NS), domain.fence_key(ORG, NS)
NOW = 1_800_000_000.0
OLD = int((NOW - 3_600) * 10**9)  # a link version past the settle delay
_PERSONAL = ("agent:", "person:")


LAPSED = "x#1:everyone"


def _link(
    owner: str,
    to: str,
    *,
    version: int = OLD,
    ns: str = NS,
    asserter: str = "field:refs",
    removed: bool = False,
    label_set_id: int = 0,
    reach_removed: tuple[str, ...] = (),
) -> LinkEnd:
    return LinkEnd(
        org=ORG,
        namespace=ns,
        owner_uri=owner,
        asserter=asserter,
        relation="mentions",
        to_key=key(ORG, to),
        from_key=key(ORG, owner),
        to_address=to,
        link_version=version,
        removed=removed,
        agent="sync",
        user_id="-",
        session_id="-",
        actor="process:sync",
        source_class="derived",
        label_set_id=label_set_id,
        reach_removed=reach_removed,
    )


def _stamped(state: dict[str, Any]) -> dict[str, Any]:
    """`state` as this build's cursor write stores it."""
    return state | {domain.STAMP: domain.stamp(state)}


@dataclass
class World:
    """The stores one pass reads and writes."""

    now: float = NOW
    namespaces: list[str] = field(default_factory=lambda: [NS])
    sources: list[str] = field(default_factory=lambda: ["tracker"])
    links: list[LinkEnd] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    owners: dict[str, str] = field(default_factory=dict)
    holders: dict[int, tuple[Holder, ...]] = field(default_factory=dict)
    schemes: dict[str, list[str]] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    cursors: dict[str, Any] = field(default_factory=dict)
    pass_cursor: str = ""
    erasing: bool = False
    # run once before the next insert: an erasure step, or another copy of the pass,
    # that writes during a page
    before_insert: Callable[[], None] | None = None
    # raised once right after the next insert's rows land: the process stopping
    after_insert: BaseException | None = None
    # raised once by the first write of a namespace's cursor after an insert
    cursor_write_fails: BaseException | None = None
    resolve_fails: list[BaseException] = field(default_factory=list)
    # (store call, its number in the test) -> what that call raises
    raises: dict[tuple[str, int], BaseException] = field(default_factory=dict)
    # how far the clock of the replica each next insert reaches is behind, in nanoseconds
    lags: list[int] = field(default_factory=list)
    calls: Counter[str] = field(default_factory=Counter)
    writes: Counter[str] = field(default_factory=Counter)  # each state row's writes
    looked_up: list[list[str]] = field(default_factory=list)
    reads: list[tuple[str, str]] = field(default_factory=list)
    # each check page's cursor and source fragment
    pages: list[tuple[domain.CheckKey, tuple[str, ...]]] = field(default_factory=list)
    behind: bool = False
    seq: int = 0

    def clock(self) -> int:
        """The clock of the replica the next insert reaches, in nanoseconds: rising within
        a pass, less that replica's lag (`lags`)."""
        self.seq += 1
        lag = self.lags.pop(0) if self.lags else 0
        return int(self.now * 10**9) + 1_000 * self.seq - lag

    def call(self, name: str) -> None:
        self.calls[name] += 1
        if (failure := self.raises.pop((name, self.calls[name]), None)) is not None:
            raise failure

    def current(self) -> list[dict[str, Any]]:
        """The newest version of each check row, in key order: the highest version, and
        of a tie the later insert, as FINAL keeps it."""
        newest: dict[tuple[str, domain.CheckKey], dict[str, Any]] = {}
        for c in sorted(self.checks, key=lambda c: c["version"]):
            newest[(c["namespace"], domain.check_key(c))] = c
        return [newest[k] for k in sorted(newest)]

    def row(self, to: str) -> dict[str, Any]:
        [row] = [c for c in self.current() if c["to_address"] == to]
        return row


def _key(end: LinkEnd) -> domain.LinkKey:
    return end.link_key()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def yes() -> bool:
        return True

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def work_refused() -> list[str]:
        return []

    async def all_active_sources() -> list[Any]:
        return [
            SimpleNamespace(
                org=ORG, namespace=ns, name=name, source_id=f"id-{ns}-{name}", access="namespace"
            )
            for ns in w.namespaces
            for name in w.sources
        ]

    async def erasure_since(
        org: str, ns: str, since_s: int, askers: Any, *, links: bool = False
    ) -> bool:
        assert links  # a speaker erasure's entity step deletes mention links and checks too
        return w.erasing

    async def for_sources(org: str, keys: Any, *, ids: Any = None) -> dict[Any, StoredProfile]:
        # a replica behind a profile apply would answer the schemes before it
        assert sequential_reads_active()
        out = {}
        for ns, name in keys:
            if ns in w.unreadable:
                raise ProfileUnreadable("p_profile", "bad")
            schemes = w.schemes.get(name, [])
            out[(ns, name)] = StoredProfile(SourceProfile(unresolvable_schemes=schemes))
        return out

    class FakeCursor:
        def __init__(self, name: str, empty: Any, *, namespace: str) -> None:
            assert namespace == domain.CURSOR_NS
            self.name, self.empty = name, empty

        async def read(self) -> Any:
            assert sequential_reads_active()  # a cursor or fence just written is never missed
            return json.loads(json.dumps(w.cursors.get(self.name, self.empty)))

        async def write(self, value: Any) -> None:
            if not self.name.endswith(', "fence"]') and w.calls["insert"]:
                failure, w.cursor_write_fails = w.cursor_write_fails, None
                if failure is not None:
                    raise failure
            w.writes[self.name] += 1
            w.cursors[self.name] = json.loads(json.dumps(value))

        async def clear(self) -> None:
            w.cursors.pop(self.name, None)

    def sourced(e: LinkEnd) -> bool:
        return not e.asserter.startswith(_PERSONAL)

    async def backfill_links(
        org: str, ns: str, *, after: domain.LinkKey, before: int, n: int
    ) -> list[LinkEnd]:
        assert sequential_reads_active()  # the cursor is a high-water mark
        w.call("backfill_links")
        w.reads.append(("backfill", ns))
        newest: dict[domain.LinkKey, LinkEnd] = {}
        for e in sorted(w.links, key=lambda e: e.link_version):
            if e.namespace == ns:
                newest[_key(e)] = e
        live = [
            e
            for k, e in sorted(newest.items())
            if k > tuple(after) and e.link_version < before and not e.removed and sourced(e)
        ]
        return live[:n]

    async def new_links(
        org: str, ns: str, *, after: domain.TailKey, settled: int, n: int
    ) -> list[LinkEnd]:
        assert sequential_reads_active()
        w.call("new_links")
        w.reads.append(("tail", ns))
        rows = sorted(
            (
                e
                for e in w.links
                if e.namespace == ns
                and e.cursor() > tuple(after)
                and e.link_version < settled
                and sourced(e)
            ),
            key=LinkEnd.cursor,
        )
        return rows[:n]

    async def owner_sources(org: str, ns: str, owners: Sequence[str]) -> dict[str, str]:
        assert sequential_reads_active()
        return {o: w.owners[o] for o in owners if o in w.owners}

    async def check_page(
        org: str,
        ns: str,
        *,
        after: domain.CheckKey,
        n: int,
        sources: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        w.reads.append(("check_page", ns))
        w.pages.append((tuple(after), tuple(sources)))  # type: ignore[arg-type]
        # a rewrite of what it read: an older replica would bring a retracted row back
        assert sequential_reads_active()
        rows = [
            dict(c)
            for c in w.current()
            if c["namespace"] == ns
            and domain.check_key(c) > tuple(after)
            and (not sources or c["source_name"] in sources)
        ]
        return rows[:n]

    async def linked_keys(org: str, ns: str, keys: Sequence[domain.LinkKey]) -> set[domain.LinkKey]:
        assert sequential_reads_active()  # sees the erasure step's delete
        w.call("linked_keys")
        held = {_key(e) for e in w.links if e.namespace == ns}
        return {k for k in keys if k in held}

    async def delete_keys(org: str, ns: str, keys: Sequence[domain.CheckKey]) -> None:
        # the erasure fence's housekeeping, done once every active replica applied it
        assert governance_journal.ALL in governance_journal.scope_tables()
        assert quorum_writes_var.get()
        gone = set(keys)
        w.checks = [c for c in w.checks if c["namespace"] != ns or domain.check_key(c) not in gone]

    async def insert(rows: Sequence[dict[str, Any]]) -> None:
        w.call("insert")
        if w.before_insert is not None:
            step, w.before_insert = w.before_insert, None
            step()
        at = w.clock()
        for r in rows:
            # every column; a row without a version would take the clock of the replica
            # the insert reaches, the column's default
            assert set(r) | {"version"} == set(store.COLUMNS)
            w.checks.append({"version": at} | r)
        # the keys of the rows are in the fence before they land
        fence = w.cursors.get(domain.fence_key(ORG, rows[0]["namespace"]), [])
        assert {domain.check_key(r) for r in rows} <= set(domain.fence_keys(fence))
        if w.after_insert is not None:
            failure, w.after_insert = w.after_insert, None
            raise failure

    async def resolve_keys(org: str, ends: Sequence[Any]) -> dict[int, tuple[Holder, ...]]:
        if w.resolve_fails:
            raise w.resolve_fails.pop(0)
        w.looked_up.append([e.address for e in ends])
        return {e.key: w.holders[e.key] for e in ends if e.key in w.holders}

    def set_cursor(value: str) -> None:
        w.pass_cursor = value

    def mark_behind(*, despite_failures: bool = False) -> None:
        w.behind = True

    monkeypatch.setattr(lc.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(item_links_write, "links_open", yes)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: refused is not None)
    monkeypatch.setattr(source_store, "all_active_sources", all_active_sources)
    monkeypatch.setattr(gaps, "erasure_since", erasure_since)
    monkeypatch.setattr(source_profile, "for_sources", for_sources)
    monkeypatch.setattr(lc, "Cursor", FakeCursor)
    for name, fn in {
        "backfill_links": backfill_links,
        "new_links": new_links,
        "owner_sources": owner_sources,
        "check_page": check_page,
        "linked_keys": linked_keys,
        "delete_keys": delete_keys,
        "insert": insert,
    }.items():
        monkeypatch.setattr(store, name, fn)
    monkeypatch.setattr(item_links_read, "resolve_keys", resolve_keys)
    monkeypatch.setattr(lc, "_now_s", lambda: w.now)
    monkeypatch.setattr(lc, "_BACKOFF_S", 0.0)
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: w.pass_cursor)
    monkeypatch.setattr(pass_context, "set_cursor", set_cursor)
    monkeypatch.setattr(pass_context, "mark_behind", mark_behind)
    return w


DOC = "kb://docs/x.md"
LEGACY = "legacy://app/1"
ISSUE = "issue://example/app/99"


def _seed(w: World) -> None:
    """Three links of the tracker's item kb://t/1 and kb://t/2 to a held document, a
    legacy ticket and a missing issue; a link to a person, an agent's link, a link of an
    item no source wrote and a retracted link, which get no row."""
    w.owners = {"kb://t/1": "tracker", "kb://t/2": "tracker", "kb://t/3": "tracker"}
    w.holders = {key(ORG, DOC): (Holder(NS, False), Holder("mirror-a", True))}
    w.links = [
        _link("kb://t/1", DOC),
        _link("kb://t/1", LEGACY),
        _link("kb://t/2", ISSUE),
        _link("kb://t/2", "entity:person/ana"),
        _link("kb://t/2", "kb://docs/y.md", asserter="agent:bot"),
        _link("kb://other/9", DOC),
        _link("kb://t/3", "kb://docs/z.md", version=OLD - 5),
        _link("kb://t/3", "kb://docs/z.md", removed=True),
    ]


def _later(w: World, seconds: float) -> None:
    w.now += seconds
    w.looked_up.clear()
    w.reads.clear()
    w.pages.clear()


def _outcome() -> dict[str, Any]:
    """The last pass's outcome on the worker's status row."""
    return dict(status.get_registry().snapshot()[lc.WORKER]["last_outcome"])


def _erase(w: World, to: str) -> Callable[[], None]:
    """An erasure step that deletes the link to `to` while a page is written."""

    def step() -> None:
        w.links = [e for e in w.links if e.to_address != to]
        w.erasing = True

    return step


def _legacy_links(w: World, n: int) -> None:
    """`n` links of the tracker's item kb://t/1 to legacy tickets, an hour old."""
    w.owners = {"kb://t/1": "tracker"}
    w.links = [_link("kb://t/1", f"legacy://app/{i}") for i in range(n)]


def _speaker_erasure(
    w: World, monkeypatch: pytest.MonkeyPatch, *, namespaces: list[str], reach: str
) -> None:
    """The ledger answers an open speaker erasure of `namespaces` while `w.erasing`, in the
    form its fence read builds, and the pass's fence reads it."""
    value = json.dumps(
        {"v": "speaker:fence", "namespaces": namespaces, "decisions_reach": reach, "mirrors": {}}
    )

    async def unfinished_reaching(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [{"scope_type": "speaker", "scope_value": value}] if w.erasing else []

    monkeypatch.setattr(gaps, "erasure_since", ERASURE_SINCE)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", unfinished_reaching)


async def test_a_speaker_erasures_entity_step_fences_the_check_of_a_link_it_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page reads the mention link of a person's entity address, and the entity step of a
    speaker erasure confirmed org-wide deletes the link before the page's insert, though
    the erasure's scope names another namespace: the fence withdraws the row, which would
    otherwise keep the address in the unresolved references report."""
    _seed(world)
    ada = "entity:employee/ada"
    world.links.append(_link("kb://t/1", ada))
    _speaker_erasure(world, monkeypatch, namespaces=["sales"], reach="org")
    world.before_insert = _erase(world, ada)
    await lc.run_pass()
    assert ada not in {c["to_address"] for c in world.current()}
    assert _outcome()["fenced"] == 1


async def test_a_speaker_erasure_holds_only_the_namespaces_its_entity_step_reaches(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(world)
    world.erasing = True
    _speaker_erasure(world, monkeypatch, namespaces=["sales"], reach="scope")
    await lc.run_pass()
    assert {c["to_address"] for c in world.current()} == {DOC, LEGACY, ISSUE}
    _later(world, 60)
    written = len(world.checks)
    _speaker_erasure(world, monkeypatch, namespaces=[NS], reach="scope")
    out = await lc.run_pass()
    assert world.reads == [] and len(world.checks) == written and out["namespaces"] == 0
    assert _outcome()["erasure_waits"] == 1


async def test_a_closed_fleet_gate_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed(_ch: Any, _migration: int) -> bool:
        return False

    monkeypatch.setattr(lc.machines, "fleet_at", closed)
    _seed(world)
    assert await lc.run_pass() == {}
    assert world.reads == [] and world.checks == []


async def test_a_first_visit_checks_the_live_links_and_skips_a_declared_scheme(
    world: World,
) -> None:
    _seed(world)
    world.schemes = {"tracker": ["legacy"]}
    out = await lc.run_pass()
    assert {(c["to_address"], c["state"]) for c in world.current()} == {
        (DOC, "resolved"),
        (LEGACY, "unresolvable"),
        (ISSUE, "unresolved"),
    }
    # the declared scheme is never looked up
    assert world.looked_up == [[DOC, ISSUE]]
    doc = world.row(DOC)
    assert (doc["holders"], doc["mirrored"], doc["source_name"]) == ([NS], 1, "tracker")
    assert out == {
        "resolved": 1,
        "unresolved": 1,
        "unresolvable_skipped": 1,
        "rechecked": 0,
        "retracted": 0,
        "failed": 0,
        "namespaces": 1,
    }
    state = world.cursors[CURSOR]
    settled = int(NOW * 10**9) - lc.SETTLE_NS
    # the backfill ended: the tail starts at its bound, and the empty lap rests
    assert "backfill" not in state and state["after"] == [settled, "", "", "", 0, 0]
    assert state["lap_at"] == int(NOW)
    assert world.pass_cursor == "[]"
    assert FENCE not in world.cursors  # each insert passed its check: the fence is cleared


async def test_the_tail_checks_new_links_and_tombstones_a_retraction(world: World) -> None:
    _seed(world)
    await lc.run_pass()
    _later(world, 600)
    world.links += [
        _link("kb://t/3", "kb://docs/new.md", version=int((world.now - 400) * 10**9)),
        _link("kb://t/1", DOC, version=int((world.now - 390) * 10**9), removed=True),
        # younger than the settle delay: the next pass takes it
        _link("kb://t/3", "kb://docs/late.md", version=int((world.now - 10) * 10**9)),
    ]
    out = await lc.run_pass()
    assert (out["unresolved"], out["retracted"]) == (1, 1)
    assert world.row("kb://docs/new.md")["state"] == "unresolved"
    assert world.row(DOC)["removed"] == 1
    assert not [c for c in world.checks if c["to_address"] == "kb://docs/late.md"]
    # the rotation rests: its lap ended less than RECHECK_AFTER_S ago
    assert ("check_page", NS) not in world.reads
    _later(world, 400)
    await lc.run_pass()
    assert world.row("kb://docs/late.md")["state"] == "unresolved"


async def test_a_retraction_stays_above_its_live_row_whatever_the_insert_clocks(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link's live version and its retraction fall in two batches of one tail read,
    and the second insert reaches a replica whose clock is a millisecond behind the
    first's: the tombstone stands above the live row, as the link's versions do."""
    monkeypatch.setattr(lc, "CHECK_PAGE", 1)
    world.owners = {"kb://t/1": "tracker"}
    await lc.run_pass()  # the first visit: nothing to backfill
    _later(world, 1_000)
    live = _link("kb://t/1", ISSUE, version=int((world.now - 600) * 10**9))
    world.links += [live, replace(live, link_version=live.link_version + 1, removed=True)]
    world.lags = [0, 10**6]
    out = await lc.run_pass()
    assert (out["unresolved"], out["retracted"], world.calls["insert"]) == (1, 1, 2)
    assert world.row(ISSUE)["removed"] == 1


async def test_a_declared_scheme_covers_an_address_with_no_slashes(world: World) -> None:
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", "legacy:42"), _link("kb://t/1", ISSUE)]
    world.schemes = {"tracker": ["legacy"]}
    out = await lc.run_pass()
    legacy = world.row("legacy:42")
    assert (legacy["scheme"], legacy["state"]) == ("legacy", "unresolvable")
    # the declared scheme is never looked up
    assert world.looked_up == [[ISSUE]]
    assert out["unresolvable_skipped"] == 1


async def test_a_tail_page_goes_in_batches_and_keeps_its_cursor_per_batch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "TAIL_PAGE", 3)
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    world.owners = {"kb://t/1": "tracker"}
    await lc.run_pass()  # the first visit: nothing to backfill
    _later(world, 1_000)
    new = [
        _link("kb://t/1", f"kb://docs/{i}.md", version=int((world.now - 600) * 10**9) + i)
        for i in range(5)
    ]
    world.links += new
    await lc.run_pass()
    assert len(world.current()) == 5
    # two tail reads, the first of two lookup batches
    assert [len(batch) for batch in world.looked_up] == [2, 1, 2]
    assert world.cursors[CURSOR]["after"] == list(new[-1].cursor())


async def test_the_rotation_rechecks_due_unresolved_rows_only(world: World) -> None:
    _seed(world)
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()
    _later(world, lc.RECHECK_AFTER_S + 60)
    world.holders[key(ORG, ISSUE)] = (Holder("ops", False),)
    out = await lc.run_pass()
    # the resolved row and the declared scheme are not looked up
    assert world.looked_up == [[ISSUE]]
    assert out["rechecked"] == 1
    issue = world.row(ISSUE)
    assert (issue["state"], issue["holders"]) == ("resolved", ["ops"])
    assert world.cursors[CURSOR]["lap_at"] == int(world.now)


async def test_a_row_checked_less_than_recheck_after_ago_waits(world: World) -> None:
    _seed(world)
    await lc.run_pass()
    state = world.cursors[CURSOR]
    world.cursors[CURSOR] = _stamped(state | {"lap_at": 0})  # a lap is due, no row is old enough
    _later(world, 60)
    out = await lc.run_pass()
    assert ("check_page", NS) in world.reads
    assert world.looked_up == [] and out["rechecked"] == 0


async def test_a_declared_scheme_change_is_applied_to_the_stored_rows(world: World) -> None:
    _seed(world)
    await lc.run_pass()
    assert world.row(LEGACY)["state"] == "unresolved"
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    out = await lc.run_pass()
    assert world.row(LEGACY)["state"] == "unresolvable"
    assert world.looked_up == [] and out["unresolvable_skipped"] == 1
    assert world.cursors[CURSOR]["schemes"] == {"tracker": ["legacy"]}
    _later(world, 60)
    world.schemes = {}
    out = await lc.run_pass()
    assert world.row(LEGACY)["state"] == "unresolved"
    assert world.looked_up == [[LEGACY]] and out["rechecked"] == 1
    assert world.cursors[CURSOR]["schemes"] == {}


async def test_an_open_erasure_holds_the_namespace(world: World) -> None:
    _seed(world)
    world.erasing = True
    out = await lc.run_pass()
    assert world.reads == [] and world.checks == [] and out["namespaces"] == 0
    assert _outcome()["erasure_waits"] == 1


async def test_the_fence_withdraws_the_rows_an_erasure_removed_during_a_page(
    world: World,
) -> None:
    _seed(world)

    def erase_issue_link() -> None:
        world.links = [e for e in world.links if e.to_address != ISSUE]
        world.erasing = True

    world.before_insert = erase_issue_link
    out = await lc.run_pass()
    assert {c["to_address"] for c in world.current()} == {DOC, LEGACY}
    # the turn ended at the fence, its page not past: the next one reads it again, and
    # counts its rows then
    assert "after" not in world.cursors[CURSOR]
    assert out["namespaces"] == 1 and _outcome()["fenced"] == 1
    assert (out["resolved"], out["unresolved"]) == (0, 0)
    world.erasing = False
    _later(world, 60)
    out = await lc.run_pass()
    assert {c["to_address"] for c in world.current()} == {DOC, LEGACY}
    assert ("backfill", NS) in world.reads and "after" in world.cursors[CURSOR]
    assert (out["resolved"], out["unresolved"]) == (1, 1)


@pytest.mark.parametrize("fails", ["after_insert", "cursor_write_fails"])
async def test_a_retried_turn_counts_each_row_it_wrote_once(world: World, fails: str) -> None:
    """A transient failure right after a backfill page's insert, or in the cursor write
    after it: the retry writes the page again, and the pass counts its rows once."""
    _seed(world)
    world.schemes = {"tracker": ["legacy"]}
    setattr(world, fails, BackendUnavailableError("down"))
    out = await lc.run_pass()
    assert world.calls["insert"] == 2
    assert out == {
        "resolved": 1,
        "unresolved": 1,
        "unresolvable_skipped": 1,
        "rechecked": 0,
        "retracted": 0,
        "failed": 0,
        "namespaces": 1,
    }


def test_the_status_row_keeps_every_count_the_pass_declares() -> None:
    assert set(lc.Counts().public()) == status.PUBLIC_COUNTS[lc.WORKER]


async def test_an_unreadable_profile_skips_its_namespace(world: World) -> None:
    _seed(world)
    world.namespaces = [NS, "ops"]
    world.unreadable = {NS}
    out = await lc.run_pass()
    assert ("backfill", NS) not in world.reads and ("backfill", "ops") in world.reads
    assert out["namespaces"] == 1 and _outcome()["profile_unreadable"] == 1
    assert NS not in {c["namespace"] for c in world.checks}
    assert CURSOR not in world.cursors


async def test_a_pass_keeps_to_its_pages_and_resumes_at_the_next_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "PASS_PAGES", 3)
    world.namespaces = [f"ns{i}" for i in range(5)]
    for ns in world.namespaces:  # each visited before, its rotation resting
        world.cursors[domain.cursor_key(ORG, ns)] = _stamped(
            {"after": [0, "", "", "", 0, 0], "lap_at": int(NOW)}
        )
    await lc.run_pass()
    assert world.reads == [("tail", "ns0"), ("tail", "ns1"), ("tail", "ns2")]
    assert world.behind and json.loads(world.pass_cursor) == [ORG, "ns2"]
    world.reads.clear()
    world.behind = False
    await lc.run_pass()
    assert world.reads == [("tail", "ns3"), ("tail", "ns4")]
    assert not world.behind and world.pass_cursor == "[]"


async def test_a_transient_failure_is_retried_and_another_fails_one_namespace(
    world: World,
) -> None:
    _seed(world)
    world.resolve_fails = [BackendUnavailableError("down")]
    out = await lc.run_pass()
    assert out["failed"] == 0 and world.row(ISSUE)["state"] == "unresolved"
    assert out["namespaces"] == 1  # one namespace, however often it was tried

    world.checks.clear()
    world.cursors.clear()
    world.pass_cursor = ""
    world.namespaces = [NS, "ops"]
    world.links += [replace(e, namespace="ops") for e in world.links]
    world.resolve_fails = [RuntimeError("bug")]
    out = await lc.run_pass()
    assert out["failed"] == 1
    assert {c["namespace"] for c in world.current()} == {"ops"}


async def test_a_transient_failure_with_no_pages_left_is_not_tried_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _seed(world)
    world.resolve_fails = [BackendUnavailableError("down")]
    out = await lc.run_pass()
    # the rotation's page and the backfill's used the pass: no attempt reads a third
    assert world.reads == [("check_page", NS), ("backfill", NS)]
    assert (out["failed"], out["namespaces"]) == (1, 1)


async def test_an_org_that_takes_no_work_is_not_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: False)
    _seed(world)
    out = await lc.run_pass()
    assert world.reads == [] and world.checks == [] and out["namespaces"] == 0
    assert world.pass_cursor == "[]"


async def test_the_backfill_resumes_from_its_key_after_a_crash(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", f"kb://docs/{i}.md") for i in range(5)]
    first_page = sorted(world.links, key=LinkEnd.link_key)[:2]
    world.raises[("backfill_links", 2)] = RuntimeError("the process stopped")
    out = await lc.run_pass()
    assert out["failed"] == 1
    # the first page's rows are written, and its key kept after their insert
    state = world.cursors[CURSOR]
    assert state["backfill"]["key"] == list(first_page[-1].link_key())
    assert {c["to_address"] for c in world.checks} == {e.to_address for e in first_page}
    _later(world, 60)
    await lc.run_pass()
    # the next pass reads on from the key: every link is checked once
    assert len(world.checks) == len(world.current()) == 5
    assert "backfill" not in world.cursors[CURSOR]


async def test_the_rotation_keeps_a_quarter_of_a_turn_during_a_backfill(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "RECHECK_PAGE", 1)
    monkeypatch.setattr(lc, "CHECK_PAGE", 1)
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", f"kb://docs/{i:03}.md") for i in range(100)]
    # rows checked a minute ago, none due, and a backfill that could use every page
    at = lc._at(NOW - 60)
    for e in world.links[:20]:
        row = domain.check_row(
            e, source_name="tracker", state="unresolved", holders=(), mirrored=False, at=at
        )
        world.checks.append(row)
    world.cursors[CURSOR] = _stamped(
        {"backfill": {"to": int(NOW * 10**9), "key": list(domain.LINK_KEY_ZERO)}}
    )
    await lc.run_pass()
    share = lc.PASS_PAGES // lc.RECHECK_SHARE
    assert world.reads.count(("check_page", NS)) == share
    assert world.reads.count(("backfill", NS)) == lc.PASS_PAGES - share


async def test_a_reconcile_walk_resumes_from_its_key_in_the_next_turn(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_links(world, 5)
    await lc.run_pass()  # first checks, all unresolved; the empty lap rests
    monkeypatch.setattr(lc, "RECHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()
    # two pages of two rows: the walk stopped after the fourth key
    walked = [c for c in world.current() if c["state"] == "unresolvable"]
    state = world.cursors[CURSOR]
    assert len(walked) == 4 and "schemes" not in state
    assert state["reconcile"]["key"] == list(domain.check_key(walked[-1]))
    _later(world, 60)
    await lc.run_pass()
    # the next turn reads on from that key, so no key is read twice, and ends the walk
    assert world.pages[0] == (tuple(state["reconcile"]["key"]), ("tracker",))
    assert {c["state"] for c in world.current()} == {"unresolvable"}
    assert world.looked_up == []
    state = world.cursors[CURSOR]
    assert state["schemes"] == {"tracker": ["legacy"]} and "reconcile" not in state


async def test_a_change_of_the_declared_sets_during_a_reconcile_walk_restarts_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_links(world, 5)
    await lc.run_pass()
    monkeypatch.setattr(lc, "RECHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()  # the walk stops after its second page
    _later(world, 60)
    world.schemes = {"tracker": ["issue", "legacy"]}
    await lc.run_pass()
    assert world.pages[0] == (domain.CHECK_KEY_ZERO, ("tracker",))
    assert world.cursors[CURSOR]["reconcile"]["sets"] == {"tracker": ["issue", "legacy"]}


async def test_a_withdrawal_during_a_reconcile_walk_looks_up_the_rows_it_rewrote(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy_links(world, 5)
    await lc.run_pass()
    monkeypatch.setattr(lc, "RECHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()  # four rows unresolvable, then the walk stops
    walked = [c["to_address"] for c in world.current() if c["state"] == "unresolvable"]
    assert len(walked) == 4
    _later(world, 60)
    world.schemes = {}  # back to the sets last applied
    monkeypatch.setattr(lc, "PASS_PAGES", 50)
    out = await lc.run_pass()
    assert world.pages[0] == (domain.CHECK_KEY_ZERO, ("tracker",))
    assert {c["state"] for c in world.current()} == {"unresolved"}
    assert world.looked_up == [walked[:2], walked[2:]] and out["rechecked"] == 4
    state = world.cursors[CURSOR]
    assert state["schemes"] == {} and "reconcile" not in state


async def test_a_restarted_reconcile_walk_keeps_the_sources_the_walk_before_it_rewrote(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wiki's walk rewrites rows, then the wiki's declaration is withdrawn while the
    tracker's is added: the walk restarts over both, and a turn that resumes it still
    looks up the wiki's rows, though the wiki's set is back to the one last applied."""
    world.sources = ["tracker", "wiki"]
    world.owners = {"kb://t/1": "tracker", "kb://w/1": "wiki"}
    world.links = [_link("kb://t/1", f"issue://example/app/{i}") for i in range(5)]
    world.links += [_link("kb://w/1", f"legacy://app/{i}") for i in range(5)]
    await lc.run_pass()
    monkeypatch.setattr(lc, "RECHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _later(world, 60)
    world.schemes = {"wiki": ["legacy"]}
    await lc.run_pass()  # four of the wiki's rows unresolvable
    walked = sorted(c["to_address"] for c in world.current() if c["state"] == "unresolvable")
    assert len(walked) == 4
    _later(world, 60)
    world.schemes = {"tracker": ["issue"]}
    await lc.run_pass()  # four of the tracker's rows unresolvable
    rec = world.cursors[CURSOR]["reconcile"]
    assert world.pages[0] == (domain.CHECK_KEY_ZERO, ("tracker", "wiki"))
    assert rec["sources"] == ["tracker", "wiki"]
    _later(world, 60)
    monkeypatch.setattr(lc, "PASS_PAGES", 50)
    await lc.run_pass()
    assert world.pages[0] == (tuple(rec["key"]), ("tracker", "wiki"))
    states = {(c["source_name"], c["state"]) for c in world.current()}
    assert states == {("tracker", "unresolvable"), ("wiki", "unresolved")}
    assert sorted(a for batch in world.looked_up for a in batch) == walked
    state = world.cursors[CURSOR]
    assert state["schemes"] == {"tracker": ["issue"]} and "reconcile" not in state


async def test_a_reconcile_walk_cut_in_its_first_page_restarts_when_the_sets_go_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change of the declared schemes flips the issue rows and looks the legacy rows up
    in one page, whose lookups run out of pages; the schemes go back before the next pass,
    which walks the rows again, so every row ends as the schemes give it."""
    world.owners = {"kb://t/1": "tracker"}
    legacy = [f"legacy://app/{i}" for i in range(5)]
    issues = [f"issue://example/app/{i}" for i in range(2)]
    world.links = [_link("kb://t/1", to) for to in legacy + issues]
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()  # the legacy rows unresolvable, the issue rows unresolved
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    _later(world, 60)
    world.schemes = {"tracker": ["issue"]}
    await lc.run_pass()
    # the page's two lookup batches ran, the third had no page left
    assert [len(batch) for batch in world.looked_up] == [2, 2]
    assert {c["state"] for c in world.current() if c["to_address"] in issues} == {"unresolvable"}
    rec = world.cursors[CURSOR]["reconcile"]
    assert (rec["sets"], rec["key"]) == ({"tracker": ["issue"]}, list(domain.CHECK_KEY_ZERO))
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}  # back to the sets last applied
    monkeypatch.setattr(lc, "PASS_PAGES", 50)
    await lc.run_pass()
    assert {c["to_address"]: c["state"] for c in world.current()} == {
        **dict.fromkeys(legacy, "unresolvable"),
        **dict.fromkeys(issues, "unresolved"),
    }
    state = world.cursors[CURSOR]
    assert state["schemes"] == {"tracker": ["legacy"]} and "reconcile" not in state


async def test_the_fence_withdraws_a_rotation_batch_and_keeps_the_rotation_cursor(
    world: World,
) -> None:
    _seed(world)
    await lc.run_pass()
    before = dict(world.cursors[CURSOR])
    _later(world, lc.RECHECK_AFTER_S + 60)
    world.before_insert = _erase(world, ISSUE)
    await lc.run_pass()
    # every version of the erased link's check row is gone; the other recheck stays
    assert ISSUE not in {c["to_address"] for c in world.checks}
    assert world.row(LEGACY)["checked_at"] == lc._at(world.now)
    state = world.cursors[CURSOR]
    assert (state["recheck"], state["lap_at"]) == (before["recheck"], before["lap_at"])
    assert ("tail", NS) not in world.reads  # the turn ended at the fence
    world.erasing = False
    _later(world, lc.RECHECK_AFTER_S + 60)
    await lc.run_pass()
    assert ISSUE not in {c["to_address"] for c in world.checks}
    assert world.cursors[CURSOR]["lap_at"] == int(world.now)


async def test_the_fence_withdraws_a_reconcile_page_and_the_walk_reads_it_again(
    world: World,
) -> None:
    _seed(world)
    await lc.run_pass()
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    world.before_insert = _erase(world, LEGACY)
    await lc.run_pass()
    assert LEGACY not in {c["to_address"] for c in world.checks}
    # the walk was kept before its page, which the fence cut: the next turn reads it again
    state = world.cursors[CURSOR]
    assert "schemes" not in state and state["reconcile"]["key"] == list(domain.CHECK_KEY_ZERO)
    world.erasing = False
    _later(world, 60)
    await lc.run_pass()
    assert world.pages[0] == (domain.CHECK_KEY_ZERO, ("tracker",))
    assert LEGACY not in {c["to_address"] for c in world.checks}
    assert world.cursors[CURSOR]["schemes"] == {"tracker": ["legacy"]}


async def test_a_rewrite_never_outranks_a_tombstone_written_after_its_read(
    world: World,
) -> None:
    """Two copies of a pass overlap for a moment, during a lease handover: one rechecks
    a row while the other's tail retracts its link, whose writer, on a clock behind,
    wrote the retraction one nanosecond above the version it replaced. The tombstone,
    written after the recheck read the row, stays the newest version."""
    _seed(world)
    await lc.run_pass()
    _later(world, lc.RECHECK_AFTER_S + 60)
    read = world.row(ISSUE)
    [end] = [e for e in world.links if e.to_address == ISSUE]
    retraction = replace(end, link_version=end.link_version + 1, removed=True)

    def other_copy_retracts() -> None:
        at = lc._at(world.now)
        world.checks.append(domain.tombstone_row(retraction, source_name="tracker", at=at))

    world.before_insert = other_copy_retracts
    await lc.run_pass()
    assert world.row(ISSUE)["removed"] == 1
    # the recheck came last, at the version it read, below the tombstone
    written = [(c["version"], c["removed"]) for c in world.checks if c["to_address"] == ISSUE]
    assert written == [(read["version"], 0), (read["version"] + 1, 1), (read["version"], 0)]


async def test_a_failed_withdrawal_is_finished_by_the_retry(world: World) -> None:
    """An erasure removes a link while its page is written, and the read that would
    withdraw the link's row fails: the retry's turn first finishes the fence the insert
    left, so the row goes though no page reads the erased link again."""
    _seed(world)
    world.before_insert = _erase(world, ISSUE)
    world.raises[("linked_keys", 1)] = BackendUnavailableError("down")
    out = await lc.run_pass()
    assert ISSUE not in {c["to_address"] for c in world.checks}
    assert {c["to_address"] for c in world.current()} == {DOC, LEGACY}
    assert world.calls["linked_keys"] == 2 and FENCE not in world.cursors
    assert out["failed"] == 0 and _outcome()["fenced"] == 1
    assert _outcome()["erasure_waits"] == 1  # the retry found the erasure open


async def test_a_turn_cut_after_its_insert_has_the_next_pass_finish_its_fence(
    world: World,
) -> None:
    """The process stops right after a page's insert lands, before its fence asks the
    ledger, and an erasure removed one of the page's links: the next pass finishes the
    fence before it reads, so the erased link's row goes."""
    _seed(world)
    world.before_insert = _erase(world, ISSUE)
    world.after_insert = RuntimeError("the process stopped")
    out = await lc.run_pass()
    assert out["failed"] == 1 and world.cursors[FENCE]
    assert ISSUE in {c["to_address"] for c in world.current()}
    world.erasing = False  # the erasure ended
    _later(world, 60)
    await lc.run_pass()
    assert ISSUE not in {c["to_address"] for c in world.checks}
    assert {c["to_address"] for c in world.current()} == {DOC, LEGACY}
    assert FENCE not in world.cursors and _outcome()["fenced"] == 1


async def test_a_read_looks_up_only_the_batches_its_turn_has_pages_for(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten due rows in one rotation read, looked up two at a time, in a pass of three
    pages: a read's first batch runs within its page and no further batch starts
    without a page left, so the pass uses its three pages; the rotation keeps its cursor
    before the read, whose rewritten rows are no longer due, and later passes end the
    lap."""
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 3)
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", f"issue://example/app/{i}") for i in range(10)]
    at = lc._at(NOW - 3_600)
    for e in world.links:
        row = domain.check_row(
            e, source_name="tracker", state="unresolved", holders=(), mirrored=False, at=at
        )
        world.checks.append(row)
    world.cursors[CURSOR] = _stamped({"after": [int(NOW * 10**9), "", "", "", 0, 0]})
    await lc.run_pass()
    assert _outcome()["pages"] == lc.PASS_PAGES
    # the rotation's share, the tail, and the rotation again with the page left
    assert world.reads == [("check_page", NS), ("tail", NS), ("check_page", NS)]
    assert [len(batch) for batch in world.looked_up] == [2, 2]
    assert "recheck" not in world.cursors[CURSOR] and "lap_at" not in world.cursors[CURSOR]
    for _ in range(2):
        _later(world, 60)
        await lc.run_pass()
        assert _outcome()["pages"] <= lc.PASS_PAGES
    assert all(c["checked_at"] > at for c in world.current())
    assert world.cursors[CURSOR]["lap_at"] == int(world.now)


async def test_a_page_writes_its_keys_to_the_fence_once_before_its_inserts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", f"issue://example/app/{i}") for i in range(5)]
    at = lc._at(NOW - 3_600)
    for e in world.links:
        row = domain.check_row(
            e, source_name="tracker", state="unresolved", holders=(), mirrored=False, at=at
        )
        world.checks.append(row)
    world.cursors[CURSOR] = _stamped({"after": [int(NOW * 10**9), "", "", "", 0, 0]})
    out = await lc.run_pass()
    # one rotation read rechecks five rows in three inserts behind one fence write
    assert out["rechecked"] == 5 and world.reads.count(("check_page", NS)) == 1
    assert (world.calls["insert"], world.writes[FENCE]) == (3, 1)
    assert FENCE not in world.cursors


async def test_a_tail_page_starts_no_batch_past_the_turns_pages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lc, "TAIL_PAGE", 6)
    monkeypatch.setattr(lc, "CHECK_PAGE", 2)
    monkeypatch.setattr(lc, "PASS_PAGES", 2)
    world.owners = {"kb://t/1": "tracker"}
    world.cursors[CURSOR] = _stamped({"after": [0, "", "", "", 0, 0], "lap_at": int(NOW)})
    new = [_link("kb://t/1", f"kb://docs/{i}.md", version=OLD + i) for i in range(6)]
    world.links = new
    await lc.run_pass()
    # the read's first batch and one more page: the tail's cursor stands after the second
    assert [len(batch) for batch in world.looked_up] == [2, 2] and _outcome()["pages"] == 2
    assert world.cursors[CURSOR]["after"] == list(new[3].cursor())
    _later(world, 60)
    await lc.run_pass()
    assert len(world.current()) == 6 and world.cursors[CURSOR]["after"] == list(new[5].cursor())


async def test_nothing_is_written_until_every_replica_runs_the_label_columns(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older build rewrites a check row without its removals: the pass idles while one
    runs, though every replica runs the check table's migration."""
    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return migration < domain.LINK_CHECK_LABELS_MIGRATION

    monkeypatch.setattr(lc.machines, "fleet_at", fleet_at)
    _seed(world)
    assert await lc.run_pass() == {}
    assert world.reads == [] and world.checks == [] and world.writes == Counter()
    assert asked == [domain.LINK_CHECK_LABELS_MIGRATION]


async def test_every_row_carries_its_links_removals_and_a_lookup_its_holders(
    world: World,
) -> None:
    """A backfill row, a tail row, a tombstone, a rotation's recheck and a reconcile
    rewrite each carry the link row's removals; a lookup records the removals of the rows
    that hold the target apart from them."""
    world.owners = {"kb://t/1": "tracker"}
    world.links = [
        _link("kb://t/1", ISSUE, reach_removed=(LAPSED,)),
        _link("kb://t/1", LEGACY, reach_removed=(LAPSED,)),
        _link("kb://t/1", "kb://docs/plain.md"),
    ]
    await lc.run_pass()
    assert world.row(ISSUE)["reach_removed"] == [LAPSED]
    assert world.row("kb://docs/plain.md")["reach_removed"] == []
    assert {c["label_set_id"] for c in world.current()} == {0}
    _later(world, 600)
    world.links += [
        _link("kb://t/1", DOC, version=int((world.now - 400) * 10**9), reach_removed=(LAPSED,)),
        _link(
            "kb://t/1",
            "kb://docs/plain.md",
            version=int((world.now - 390) * 10**9),
            removed=True,
            reach_removed=(LAPSED,),
        ),
    ]
    await lc.run_pass()
    assert world.row(DOC)["reach_removed"] == [LAPSED]
    gone = world.row("kb://docs/plain.md")
    assert (gone["removed"], gone["reach_removed"], gone["holder_removed"]) == (1, [LAPSED], [])
    # the rotation finds the issue held, by a row that carries a removal of its own
    _later(world, lc.RECHECK_AFTER_S + 60)
    world.holders[key(ORG, ISSUE)] = (Holder("ops", False, ("y#2:public",)),)
    await lc.run_pass()
    issue = world.row(ISSUE)
    assert (issue["state"], issue["holders"]) == ("resolved", ["ops"])
    assert (issue["reach_removed"], issue["holder_removed"]) == ([LAPSED], ["y#2:public"])
    _later(world, 60)
    world.schemes = {"tracker": ["legacy"]}
    await lc.run_pass()
    legacy = world.row(LEGACY)
    assert (legacy["state"], legacy["reach_removed"], legacy["holder_removed"]) == (
        "unresolvable",
        [LAPSED],
        [],
    )


async def test_a_link_row_that_may_derive_nothing_gets_no_row_and_is_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link row that carries a label set derives no check row: the backfill leaves it
    out, the tail tombstones the row an earlier version derived, and each is counted in
    `loom.labels.derivation_skipped`."""
    skipped: list[tuple[str, int]] = []
    monkeypatch.setattr(
        lc.metrics, "count_labels_derivation_skipped", lambda w, n: skipped.append((w, n))
    )
    world.owners = {"kb://t/1": "tracker"}
    world.links = [_link("kb://t/1", ISSUE), _link("kb://t/1", LEGACY, label_set_id=7)]
    await lc.run_pass()
    assert [c["to_address"] for c in world.current()] == [ISSUE]
    assert skipped == [(lc.WORKER, 1)]
    _later(world, 600)
    world.links.append(_link("kb://t/1", ISSUE, version=int((world.now - 400) * 10**9)))
    world.links[-1] = replace(world.links[-1], label_set_id=7)
    out = await lc.run_pass()
    assert world.row(ISSUE)["removed"] == 1 and out["retracted"] == 1
    assert skipped == [(lc.WORKER, 1), (lc.WORKER, 1)]


async def test_a_cursor_this_build_wrote_walks_no_more(world: World) -> None:
    _seed(world)
    await lc.run_pass()
    state = world.cursors[CURSOR]
    assert state[domain.STAMP] == domain.stamp(state)
    _later(world, 60)
    await lc.run_pass()
    assert ("backfill", NS) not in world.reads and "resume_after" not in world.cursors[CURSOR]


async def test_an_empty_cursor_walks_once_as_a_first_visit(world: World) -> None:
    _seed(world)
    await lc.run_pass()
    state = world.cursors[CURSOR]
    settled = int(NOW * 10**9) - lc.SETTLE_NS
    assert state["after"] == [settled, "", "", "", 0, 0] and "resume_after" not in state
    assert world.reads.count(("backfill", NS)) == 1


async def _turn_of_no_pages() -> None:
    """One namespace's turn with no page to read: it writes what it restarts, and the
    rotation reads one page unless it rests."""
    await lc._namespace_turn(ORG, NS, {"tracker": "id"}, 0, lc.Counts())


async def test_a_cursor_an_older_build_wrote_restarts_the_walk_and_keeps_the_rest(
    world: World,
) -> None:
    """The walk position alone is replaced: the declared sets, the rotation's key, its last
    lap and the tail position to replay from are kept."""
    old_after = [OLD + 10, "kb://t/1", "field:refs", "mentions", 1, 2]
    kept = {"schemes": {"tracker": ["legacy"]}, "recheck": ["tracker", "", "", "", 0, 0]}
    world.schemes = {"tracker": ["legacy"]}
    world.cursors[CURSOR] = {"after": old_after, "lap_at": int(NOW), **kept}
    await _turn_of_no_pages()
    assert world.reads == []
    state = world.cursors[CURSOR]
    settled = int(NOW * 10**9) - lc.SETTLE_NS
    assert state["backfill"] == {"to": settled, "key": list(domain.LINK_KEY_ZERO)}
    assert state["resume_after"] == old_after and "after" not in state
    assert state["lap_at"] == int(NOW) and {k: state[k] for k in kept} == kept
    assert state[domain.STAMP] == domain.stamp(state)


async def test_a_cursor_an_older_build_left_mid_backfill_replays_from_its_bound(
    world: World,
) -> None:
    bound = OLD + 50
    world.cursors[CURSOR] = {
        "backfill": {"to": bound, "key": ["kb://t/1", "", "", 0, 0]},
        "lap_at": int(NOW),
    }
    await _turn_of_no_pages()
    state = world.cursors[CURSOR]
    assert state["resume_after"] == [bound, "", "", "", 0, 0]
    assert state["backfill"]["key"] == list(domain.LINK_KEY_ZERO)


async def test_an_earlier_restarts_replay_point_is_kept(world: World) -> None:
    """An older build ran again during a restarted walk and moved the cursor on: the replay
    still starts where the first older build left it."""
    first = [OLD + 10, "", "", "", 0, 0]
    later = [OLD + 90, "", "", "", 0, 0]
    world.cursors[CURSOR] = _stamped(
        {
            "backfill": {"to": OLD + 80, "key": list(domain.LINK_KEY_ZERO)},
            "resume_after": first,
            "lap_at": int(NOW),
        }
    )
    # the older build ends the walk, keeping the key it does not know, and its stamp stays
    moved = world.cursors[CURSOR] | {"after": later}
    del moved["backfill"]
    world.cursors[CURSOR] = moved
    await _turn_of_no_pages()
    state = world.cursors[CURSOR]
    assert state["resume_after"] == first and "after" not in state and "backfill" in state


async def test_a_restarted_walk_replays_the_tail_from_where_the_older_build_left_it(
    world: World,
) -> None:
    """The backfill reads live links alone, so a link retracted after the older build's
    last tail position is tombstoned only by the replay; the walk rewrites the rest with
    their link's removals."""
    world.owners = {"kb://t/1": "tracker"}
    kept_link = _link("kb://t/1", DOC, reach_removed=(LAPSED,))
    gone = _link("kb://t/1", ISSUE)
    world.holders = {key(ORG, DOC): (Holder(NS, False),)}
    at = lc._at(NOW - 60)
    for e in (kept_link, gone):
        row = domain.check_row(
            e, source_name="tracker", state="resolved", holders=(NS,), mirrored=False, at=at
        )
        world.checks.append(row | {"reach_removed": []})  # as the older build wrote it
    # the older build's tail stood here; the link is retracted after it
    old_after = [OLD + 10, "", "", "", 0, 0]
    world.links = [kept_link, gone, replace(gone, link_version=OLD + 20, removed=True)]
    world.cursors[CURSOR] = {"after": old_after, "lap_at": int(NOW)}
    await lc.run_pass()
    assert world.reads[:2] == [("backfill", NS), ("tail", NS)]
    assert world.row(DOC)["reach_removed"] == [LAPSED]
    assert world.row(ISSUE)["removed"] == 1
    state = world.cursors[CURSOR]
    assert "backfill" not in state and "resume_after" not in state
    assert state["after"] == list(world.links[-1].cursor())
