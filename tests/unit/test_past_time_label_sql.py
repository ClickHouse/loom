"""The reads of memory's version history judge the version they resolve by its label columns,
on clickhouse-local against the production table.

A key holds three versions an hour apart, the middle one carrying a removal entry the
reader does not hold. A read at a bound reads all three, so the caller judges the version
that decides there (`app.past_time.judge`). A change read judges the version each bound
resolves to: a key whose later version is hidden is not listed, and one whose earlier
version is hidden compares as a key with no version then; a key whose head is hidden is
neither listed nor counted, and a key whose heads in the namespace and a shadow the
reader reads are both readable is listed, counted and judged once, by the head a read by
key serves. A wildcard read widens to an identity whose version at the bound the reader
may read. The upstream rule's ladder ends an identity's list under each name above a
hidden version and reads it as cut there under both names, a list a hidden head ends
answering as missing, and a target's ladder lists the versions of its shadow the reader
may read; the chain's ladder cuts each name's list apart, and reads each row's oldest
version the reader may read past that limit. None of them lets a hidden version give its
time to the version below it (docs/architecture/labels.md).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import chain
from server.memory.app.past_time import Window, head_verdict, served_head
from server.memory.store import past_time, upstream_reads
from server.memory.store.past_time import ChangeQuery, Head
from server.memory.store.upstream_reads import OldestVersion
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

ORG, NS, KEY = "acme", "team", "plan"
ENTRY = "finance#0:default_label"
HIDING = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
START = datetime(2026, 1, 1, tzinfo=UTC)
# Three versions an hour apart, the middle one hidden from a reader who lacks `ENTRY`.
V1, V2, V3 = (int((START + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in (0, 1, 2))
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, tombstoned_at, reach_removed"
)


def _version(
    version: int, value: str, *, agent: str = "a", hidden: bool = False, deleted: bool = False
) -> str:
    deleted_at = "'2026-01-01 01:00:00'" if deleted else "NULL"
    removed = f"['{ENTRY}']" if hidden else "[]"
    return (
        f"('{ORG}', '{NS}', '{agent}', '-', '-', '{KEY}',"
        f" '00000000-0000-0000-0000-00000000000{agent}', 'semantic', '{value}',"
        f" '{value.lower() * 64}', {version}, '2026-01-01 00:00:00', {deleted_at}, {removed})"
    )


def _history(*versions: str) -> LocalCH:
    """The `versions` in the history, and each key's head, the newest of them, in
    `loom.memory` (which `FINAL` reduces to the newest version)."""
    values = ", ".join(versions)
    return LocalCH(
        ddl("memory_versions"),
        ddl("memory"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {values}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {values}",
    )


def _middle_hidden(*, deleted: bool = False) -> LocalCH:
    return _history(
        _version(V1, "A"), _version(V2, "B", hidden=True, deleted=deleted), _version(V3, "C")
    )


@pytest.fixture
def hiding(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A loader whose scope of the namespace leaves out the versions carrying `ENTRY`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield


def _between(a: int, b: int) -> int:
    return (a + b) // 2


async def test_a_read_at_a_bound_holds_the_hidden_version_for_its_caller_to_judge(
    hiding: None,
) -> None:
    """Fails when the versions at a bound leave out the hidden one: the caller would then
    decide on the version below it (`app.past_time.judge` judges the one that decides)."""
    ch = _middle_hidden()
    key = ("a", "-", "-", KEY)
    at = await past_time.versions_at(ORG, NS, [key], _between(V2, V3), scope=WHOLE_NAMESPACE, ch=ch)
    rows = at[key]
    assert [r.version for r in rows] == [V2, V1]
    assert rows[0].reach_removed == [ENTRY] and not label_scope.admits(rows[0], HIDING)
    ladder, cut = await past_time.ladder(ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch)
    assert [(v.version, v.readable) for v in ladder[KEY]] == [(V3, True), (V2, False), (V1, True)]
    assert cut == {}


async def test_a_wildcard_read_widens_to_an_identity_it_may_read(
    hiding: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holder a wildcard read widens to is one whose version at the bound
    the reader may not read, while another identity holds one it may: the key would answer
    as missing."""
    ch = _history(_version(V1, "A", agent="b"), _version(V2, "B", agent="c", hidden=True))
    at = _between(V2, V3)
    hidden = await past_time.holders_at(
        ORG, NS, [KEY], at, user_id=None, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert hidden == {KEY: ("b", "-", "-", KEY)}
    monkeypatch.setattr(label_scope, "_loader", None)
    held = await past_time.holders_at(
        ORG, NS, [KEY], at, user_id=None, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert held == {KEY: ("c", "-", "-", KEY)}


def _query(since: int, until: int) -> ChangeQuery:
    return ChangeQuery(
        org=ORG,
        namespace=NS,
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=since,
        until_ns=until,
        now_s=int(START.timestamp()) + 86_400,
    )


async def _changes(since: int, until: int, ch: LocalCH) -> dict[str, tuple[str, int | None, int]]:
    page = await past_time.changed_keys(
        _query(since, until), scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    )
    assert page is not None
    return {c.key[3]: (c.kind, c.version_before, c.versions_in_window) for c in page.keys}


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_change_read_judges_the_version_each_bound_resolves_to(
    deleted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a window that ends on the hidden version the key is not listed, where the reader
    would otherwise read the version below it, or a delete of it, as the change. Over one
    that starts on it the key compares as one with no version then. Over one that holds it
    the change runs between the readable versions and counts only those. A reader who holds
    the entry reads every change. Fails when a hidden version is dropped before the bounds
    resolve, or its change is listed."""
    ch = _middle_hidden(deleted=deleted)
    before, middle, after = _between(0, V1), _between(V1, V2), _between(V2, V3)
    end = V3 + 1
    plain = {
        (middle, after): {KEY: ("deleted" if deleted else "revised", V1, 1)},
        (after, end): {KEY: ("restored" if deleted else "revised", V2, 1)},
        (before, end): {KEY: ("added", None, 3)},
    }
    for (since, until), listed in plain.items():
        assert await _changes(since, until, ch) == listed, (since, until)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await _changes(middle, after, ch) == {}
    assert await _changes(after, end, ch) == {KEY: ("added", None, 1)}
    assert await _changes(before, end, ch) == {KEY: ("added", None, 2)}
    counts = await past_time.change_counts(_query(middle, after), scope=WHOLE_NAMESPACE, ch=ch)
    assert counts == {}


async def test_a_change_read_leaves_out_a_key_whose_head_the_reader_may_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key whose versions in the window the reader may read, and whose head it may not,
    has no entry and is in no count: a read by key would not serve it, and a count of it
    would tell the reader that a key it cannot read changed. Fails when the change
    statement judges the versions alone."""
    ch = _history(_version(V1, "A"), _version(V2, "B"), _version(V3, "C", hidden=True))
    window = (_between(V1, V2), _between(V2, V3))
    assert await _changes(*window, ch) == {KEY: ("revised", V1, 1)}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await _changes(*window, ch) == {}
    assert await past_time.change_counts(_query(*window), scope=WHOLE_NAMESPACE, ch=ch) == {}


SHADOW = naming.shadow_of(NS)
# The label set of the shadow's rows, which the shadowed reader may read.
SHADOW_SET = 7


def _held(
    namespace: str,
    version: int,
    value: str,
    *,
    deleted: bool = False,
    expires: str = "NULL",
    kind: str = "semantic",
    label_set: int | None = None,
    row: int | None = None,
    removed: tuple[str, ...] = (),
    high: bool = False,
) -> str:
    """A version of `KEY` in `namespace`, carrying the shadow's label set there unless
    `label_set` names another, of the row its set names unless `row` does, with the
    removal entries `removed`; a hypothesis refuted when `kind` is one; `high` when
    `high` says so."""
    if label_set is None:
        label_set = SHADOW_SET if namespace == SHADOW else 0
    deleted_at = "'2026-01-02 00:00:00'" if deleted else "NULL"
    tags = "['kind-status:refuted']" if kind == "hypothesis" else "[]"
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}',"
        f" '00000000-0000-0000-0000-00000000000{label_set if row is None else row}', '{kind}',"
        f" '{value}', '{value.lower() * 64}', {version}, '2026-01-01 00:00:00', {deleted_at},"
        f" {list(removed)}, {label_set}, {expires}, {tags}, '{'high' if high else ''}')"
    )


def _shadowed(history: tuple[str, ...], heads: tuple[str, ...]) -> LocalCH:
    """`history` in `loom.memory_versions` and `heads` in `loom.memory`, which `FINAL`
    reduces to the newest of each namespace."""
    columns = f"{_COLUMNS}, label_set_id, expires_at, tags, sensitivity"
    return LocalCH(
        ddl("memory_versions"),
        ddl("memory"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({columns}) VALUES {', '.join(history)}",
        f"INSERT INTO loom.memory ({columns}) VALUES {', '.join(heads)}",
    )


@pytest.fixture
def shadow_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader whose scope of the namespace reads its shadow's label set too."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (SHADOW_SET,)})

    monkeypatch.setattr(label_scope, "_loader", load)


async def _judged_once(
    ch: LocalCH, change: tuple[str, int | None, int] = ("revised", V1, 2)
) -> Head:
    """The change over the window from between `V1` and `V2` to past `V3`, as the change
    statement lists and counts it, and of the heads `bounds_and_heads` returns under each
    name the one a read by key serves (`served_head`): the key is listed once with
    `change`, its kind, its version before and its versions in the window (by default
    revised from `V1` with two), and counted once."""
    key = ("a", "-", "-", KEY)
    window = _query(_between(V1, V2), V3 + 1)
    page = await past_time.changed_keys(
        window, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    )
    assert page is not None and not page.more
    assert [(c.key, c.kind, c.version_before, c.versions_in_window) for c in page.keys] == [
        (key, *change)
    ]
    counts = await past_time.change_counts(window, scope=WHOLE_NAMESPACE, ch=ch)
    assert counts == {change[0]: 1}
    bounds, heads, _ = await past_time.bounds_and_heads(
        ORG, NS, [key], V3 + 1, scope=WHOLE_NAMESPACE, ch=ch
    )
    assert max(b.newest for b in bounds[key].values()) == V3
    picked = served_head(heads[key], datetime.fromtimestamp(window.now_s, UTC))
    assert picked is not None
    return picked[1]


@pytest.mark.parametrize("newer_in", [NS, SHADOW])
async def test_a_key_held_in_the_namespace_and_a_shadow_it_reads_is_judged_once(
    newer_in: str, shadow_read: None
) -> None:
    """A key holds a head in the namespace and one in its shadow, both readable, and its
    history holds the versions of both. The change statement lists it once and counts it
    once, and the head a read by key serves of those `bounds_and_heads` returns is the
    newer, in whichever namespace it is. Fails when the change statement's heads join
    keeps a row per namespace: it then names the key twice."""
    older = SHADOW if newer_in == NS else NS
    rows = (_held(older, V1, "A"), _held(older, V2, "B"), _held(newer_in, V3, "C"))
    head = await _judged_once(_shadowed(rows, rows))
    assert head.version == V3


async def test_a_served_shadow_head_is_judged_before_a_newer_one_an_erasure_stamped(
    shadow_read: None,
) -> None:
    """The namespace's head is the key's newest version, stamped deleted by an erasure
    (its history holds that version live), and the shadow holds an older live head. A
    read by key serves the shadow's head, a served head before a newer one
    (`reads.WILDCARD_KEY_ORDER`): the change statement lists and counts the key, and
    `served_head` picks that head of those `bounds_and_heads` returns. The erasure drops
    the key under the namespace, so a read by key at the window's start, which only the
    namespace's `V1` held, serves nothing: the key is added, with the shadow's one version
    in the window. Fails when the heads are ordered by version alone: the stamped head
    then drops the key; or when the dropped name's versions count: the key then reads as
    revised from `V1`."""
    history = (_held(NS, V1, "A"), _held(SHADOW, V2, "B"), _held(NS, V3, "C"))
    heads = (*history[:2], _held(NS, V3, "C", deleted=True))
    head = await _judged_once(_shadowed(history, heads), ("added", None, 1))
    assert (head.version, head.tombstoned_at) == (V2, None)


async def test_a_key_whose_served_head_the_history_lacks_is_not_listed(
    shadow_read: None,
) -> None:
    """The namespace's head is the key's newest version, live, and its history row has
    not landed; the shadow holds an older head and its history. A read by key serves the
    namespace's head, whose history is behind (`pending`), so the change statement
    neither lists nor counts the key. Fails when a name whose history holds no row is
    left out of the heads the statement judges: the shadow's version then lists the key
    as added."""
    ch = _shadowed((_held(SHADOW, V2, "B"),), (_held(SHADOW, V2, "B"), _held(NS, V3, "C")))
    window = _query(_between(V1, V2), V3 + 1)
    page = await past_time.changed_keys(
        window, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    )
    assert page is not None and page.keys == []
    assert await past_time.change_counts(window, scope=WHOLE_NAMESPACE, ch=ch) == {}


def _utc(at: object) -> datetime:
    return datetime.fromisoformat(str(at)).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("expired_in", "stamped", "judged"),
    [
        (NS, True, (V2, "serve")),
        (SHADOW, True, (V2, "not_retained")),
        (NS, False, (V2, "serve")),
    ],
    ids=["stamped_head_expired", "served_shadow_head_expired", "newer_head_expired"],
)
async def test_a_retention_window_judges_the_head_a_read_by_key_serves(
    expired_in: str, stamped: bool, judged: tuple[int, str], shadow_read: None
) -> None:
    """Under a retention window, the namespace holds the key's newest version and the
    shadow an older live head, and one of the two is past its own expiry. The change
    statement lists and counts the key when the head check on the head a read by key
    serves (`head_verdict`) serves it, and leaves it out when that head answers
    `not_retained`. Where an erasure stamped the namespace's head deleted, as above, the
    shadow's head is served: the key is listed, as added, when the stamped version
    expired, and left out when the shadow's did. Where the namespace's newer head is not
    deleted but past its expiry, the live read leaves it out and serves the shadow's: the
    key is listed, as added. Fails when the window is judged by the history's newest
    version, or by a head the live read leaves out."""
    expired = "'2026-01-01 12:00:00'"
    in_ns, in_shadow = (expired, "NULL") if expired_in == NS else ("NULL", expired)
    history = (
        _held(NS, V1, "A"),
        _held(SHADOW, V2, "B", expires=in_shadow),
        _held(NS, V3, "C", expires=in_ns),
    )
    heads = (*history[:2], _held(NS, V3, "C", deleted=stamped, expires=in_ns))
    ch = _shadowed(history, heads)
    key = ("a", "-", "-", KEY)
    window = replace(_query(_between(V1, V2), V3 + 1), retention_days=30)
    bounds, held, _ = await past_time.bounds_and_heads(
        ORG, NS, [key], V3 + 1, scope=WHOLE_NAMESPACE, ch=ch
    )
    # clickhouse-local answers a time as its text.
    timed = {
        name: replace(
            head,
            expires_at=None if head.expires_at is None else _utc(head.expires_at),
            created_at=_utc(head.created_at),
        )
        for name, head in held[key].items()
    }
    now = datetime.fromtimestamp(window.now_s, UTC)
    picked = served_head(timed, now)
    assert picked is not None
    name, head = picked
    verdict = head_verdict(head, bounds[key][name], Window(days=30, may_have_removed=False), now)
    assert (head.version, verdict) == judged
    listed = verdict == "serve"
    page = await past_time.changed_keys(
        window, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    )
    assert page is not None
    # The erasure drops the key under the namespace, so the shadow's version adds it.
    assert [(c.key, c.kind) for c in page.keys] == ([(key, "added")] if listed else [])
    counts = await past_time.change_counts(window, scope=WHOLE_NAMESPACE, ch=ch)
    assert counts == ({"added": 1} if listed else {})


async def test_a_high_key_whose_newest_head_expired_is_listed_by_its_live_head(
    shadow_read: None,
) -> None:
    """The key is `high`. The namespace's head is live and changed in the window; the
    shadow holds the key's newest head, past its own expiry and not yet swept. The live
    read leaves out a head past its expiry, so a read by key serves the namespace's head,
    and the change statement lists and counts the key by that name. Fails when the head a
    read by key serves today is picked among expired heads too: the shadow's name then
    drops the key, and it is neither listed nor counted."""
    expired = "'2026-01-01 12:00:00'"
    history = (
        _held(NS, V1, "A", high=True),
        _held(NS, V2, "B", high=True),
        _held(SHADOW, V3, "C", high=True, expires=expired),
    )
    ch = _shadowed(history, history[1:])
    window = _query(_between(V1, V2), V3 + 1)
    page = await past_time.changed_keys(
        window, scope=WHOLE_NAMESPACE, kinds=(), after=None, limit=10, ch=ch
    )
    assert page is not None
    assert [(c.key, c.kind) for c in page.keys] == [(("a", "-", "-", KEY), "revised")]
    counts = await past_time.change_counts(window, scope=WHOLE_NAMESPACE, ch=ch)
    assert counts == {"revised": 1}


async def test_the_upstream_ladder_of_a_target_reads_the_shadow_rows_it_admits(
    shadow_read: None,
) -> None:
    """A key holds a version in the namespace, one in its shadow of the label set the reader
    reads, and one there of a set it does not, another identity's only version. The
    upstream notes and the marks of a replaced decision read a served shadow row under the
    shadow's target (`upstream.RowRef.under_target`). Fails when the target's ladder leaves
    out the readable shadow version, lists the hidden one, or reads its identity as cut: a
    list a hidden head ends answers as missing, as the live read leaves the row out."""

    def held(agent: str, namespace: str, label_set: int, version: int, value: str) -> str:
        return (
            f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{KEY}',"
            f" '00000000-0000-0000-0000-00000000000{agent}', 'semantic', '{value}',"
            f" '{value.lower() * 64}', {version}, '2026-01-01 00:00:00', NULL, [],"
            f" {label_set}, NULL, [], '')"
        )

    rows = (
        held("a", NS, 0, V1, "A"),
        held("b", SHADOW, SHADOW_SET, V2, "B"),
        held("c", SHADOW, SHADOW_SET + 1, V3, "C"),
    )
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=_shadowed(rows, rows)
    )
    assert sorted((v.agent, v.version) for v in versions[KEY]) == [("a", V1), ("b", V2)]
    assert cut == set()


async def test_the_upstream_ladder_ends_above_a_hidden_version(hiding: None) -> None:
    """Fails when the rule's ladder drops a hidden version and lists the one below it, which
    would then stand for its time: the identity's list ends above the hidden version and
    reads as cut, so the rule answers unknown where it needs the versions below. A hidden
    head leaves the identity no version under its name and answers as missing rather than
    cut, as the live read leaves the row out. A write's plain filter lists every version."""
    ch = _middle_hidden()
    key = ("a", "-", "-", KEY)
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [v.version for v in versions[KEY]] == [V3] and cut == {key}
    head = _history(_version(V1, "A"), _version(V2, "B", hidden=True))
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=head
    )
    assert versions[KEY] == [] and cut == set()
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, label=label_scope.every_row(NS), ch=ch
    )
    assert [v.version for v in versions[KEY]] == [V3, V2, V1] and cut == set()


@pytest.mark.parametrize("kind", ["semantic", "hypothesis"])
async def test_the_chain_ladder_limits_each_name_s_list_apart(
    kind: str, shadow_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two versions under the shadow are newer than the one under the target, all of one
    identity, and the ladder lists one version of each list. Fails when the statement
    limits an identity's versions under both names together, so the shadow's crowd the
    target's out: the ladder lists the target's version and cuts the shadow's list alone,
    and the states read holds a state of each name's newest kind version."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 1)
    rows = (
        _held(NS, V1, "A", kind=kind),
        _held(SHADOW, V2, "B", kind=kind),
        _held(SHADOW, V3, "C", kind=kind),
    )
    ch: Any = _shadowed(rows, rows)  # answers as the read's client does
    key = ("a", "-", "-", KEY)
    read = await upstream_reads.ladder_versions_by_name(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [(v.namespace, v.version) for v in read.versions[KEY]] == [(SHADOW, V3), (NS, V1)]
    assert read.cut == {(SHADOW, key)}
    # The oldest admitted version of each row, the one below the shadow's cut included.
    assert {(ns, mid[-1]): (v.version, v.label_set_id) for (ns, mid), v in read.oldest.items()} == {
        (NS, "0"): (V1, 0),
        (SHADOW, str(SHADOW_SET)): (V2, SHADOW_SET),
    }
    if kind == "hypothesis":
        states = await upstream_reads.version_states(ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch)
        assert sorted((mid[-1], v) for mid, v in states) == [("0", V1), (str(SHADOW_SET), V3)]


async def test_a_row_reads_as_cut_by_an_older_version_of_its_id_the_reader_can_read(
    shadow_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds two versions of the target row's id under a set the reader does
    not hold, more than the ladder's statement reads of that list. Fails when the target
    row reads as cut: how many versions the reader cannot read sit there would change its
    answer. An older version of the id the reader can read under the shadow, past the
    statement's limit, cuts it: the row's claim may have started there."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 1)
    before = V1 - 3_600_000_000_000
    target = _held(NS, V3, "C")
    hidden = [_held(SHADOW, v, "K", label_set=9, row=0) for v in (V1, V2)]
    for older in ([], [_held(SHADOW, before, "A", row=0)]):
        ch: Any = _shadowed((target, *hidden, *older), (target,))  # as the read's client
        read = await upstream_reads.ladder_versions_by_name(
            ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
        )
        ((row, versions),) = [((v.namespace, v.memory_id), [v]) for v in read.versions[KEY]]
        assert row == (NS, "00000000-0000-0000-0000-000000000000")
        cutting = OldestVersion(SHADOW, before, SHADOW_SET, ())
        assert read.oldest == {
            row: OldestVersion(NS, V3, 0, ()),
            **({(SHADOW, row[1]): cutting} if older else {}),
        }
        cut = ({row}, {row: cutting}) if older else (set(), {})
        assert chain._cut_rows({row: versions}, read) == cut


async def test_the_chain_ladder_reads_the_label_columns_of_each_row_s_oldest_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shadow holds two versions of the target row's id the reader may read, both
    older than the target row, under two sets, the older one carrying a removal entry.
    Fails when the oldest-version read takes the label columns of another version than the
    oldest: the record would note a set or removals the version that cuts the row lacks."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (SHADOW_SET, SHADOW_SET + 1)})

    monkeypatch.setattr(label_scope, "_loader", load)
    target = _held(NS, V3, "C")
    rows = (
        _held(SHADOW, V1, "A", row=0, removed=(ENTRY,)),
        _held(SHADOW, V2, "B", label_set=SHADOW_SET + 1, row=0),
        target,
    )
    ch: Any = _shadowed(rows, (target,))  # answers as the read's client does
    read = await upstream_reads.ladder_versions_by_name(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    shadow_row = (SHADOW, "00000000-0000-0000-0000-000000000000")
    assert read.oldest[shadow_row] == OldestVersion(SHADOW, V1, SHADOW_SET, (ENTRY,))


async def test_the_upstream_ladder_limits_each_name_and_cuts_both_at_a_list_s_end(
    shadow_read: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upstream rule's ladder limits an identity's list under each name apart, and a
    list that ends past the limit cuts the identity under both names. The target holds
    three versions and the shadow two, one newer than all of the target's and one older.
    Fails when the limit counts both names' versions together, so the shadow's newest
    crowds the target's second out, or when the shadow's older version, which its own list
    holds, is listed below where the target's list ended: it would stand for a time the
    target's unlisted version held."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 2)
    hour = 3_600_000_000_000
    older, newest = V1 - hour, V3 + hour
    rows = (
        _held(SHADOW, older, "S"),
        _held(NS, V1, "A"),
        _held(NS, V2, "B"),
        _held(NS, V3, "C"),
        _held(SHADOW, newest, "D"),
    )
    ch: Any = _shadowed(rows, rows)  # answers as the read's client does
    versions, cut, _ = await upstream_reads.ladder_versions(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    )
    assert [(v.namespace, v.version) for v in versions[KEY]] == [
        (SHADOW, newest),
        (NS, V3),
        (NS, V2),
    ]
    assert cut == {("a", "-", "-", KEY)}
