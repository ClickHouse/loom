"""A read by id over a namespace and its derived shadow answers the namespace's own row
where both hold the id at one version, on clickhouse-local against the production tables:
the conflict advice's reads, a duplicate page's references, the key of an id in the
history, the live revision of an id, a declared list's heads of both kinds, the newest
live versions and the statuses. A newer row under either name answers before an older one,
and an undeleted one before a deleted one where the read serves both. A newer row of the
shadow under a label set the reader does not hold answers only where the read tests no
label condition and its caller judges the row: the key of an id, a declared list's heads.
An id under two keys of the namespace, one of them deleted since, answers by its live key,
and is a conflict peer its reader may be named while the scope admits that key. A deleted
id stays such a peer while the scope admits a key's tombstone: that check tests no deleted
flag. `test_corrections.py` holds the picked entries the newest live versions leave
out."""

from __future__ import annotations

import uuid

import pytest

from server.core import label_scope, naming
from server.core.label_scope import AdmitContext, LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import conflicts, declassify, dedup, past_time, reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, TARGET, LABEL_SET = "o", "n", 7
SHADOW = naming.shadow_of(TARGET)
# The one entry of the shadow's label set, which the reader holds.
ENTRY = f"{TARGET}#1"
# A second set of the shadow, whose one entry the reader does not hold.
UNHELD_SET, UNHELD_ENTRY = 8, f"{TARGET}#2"
# `TIED`: both names hold it at one version. `AHEAD`: the shadow holds the newer version.
# `GONE`: the namespace's own row is the newer one and deleted, the shadow's is live.
# `UNREAD`: the shadow holds the newer version, under the set the reader does not hold.
# `MOVED`: the namespace holds it under two keys, as its restore into itself under another
# agent leaves an id, and the key it was first written under is deleted since: that key's
# tombstone is the id's newest version, and carries a removal entry its live key does not.
# `HIDDEN`: the namespace holds it under one key, whose row carries that removal entry.
# `DROPPED`: the namespace holds it under two keys, both deleted, and the tombstone of the
# key it was first written under alone carries that removal entry.
TIED, AHEAD, GONE, UNREAD, MOVED, HIDDEN, DROPPED = (
    str(uuid.UUID(int=i)) for i in (1, 2, 3, 12, 13, 14, 15)
)
# The removal entry, which a reader of the namespace holds or not.
REMOVAL = "finance#0:default_label"
# Each at one version under both names, the namespace's own a `high` row past its
# retention. Eight of them: a statement that names no order for an id's two rows returns
# them in the engine's own, which differs from one id to the next.
LAPSED = tuple(str(uuid.UUID(int=i)) for i in range(4, 12))
# Each id under a key of its own: the table keeps one row a key.
_KEY = {
    TIED: "tied",
    AHEAD: "ahead",
    GONE: "gone",
    UNREAD: "unread",
    MOVED: "moved",
    HIDDEN: "hidden",
    DROPPED: "dropped",
} | {mid: f"lapsed-{n}" for n, mid in enumerate(LAPSED)}
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " status, version, label_set_id, sensitivity, expires_at, tombstoned_at, reach_removed"
)
# A document of each kind of id, by its source.
TIED_URI, AHEAD_URI, UNREAD_URI = "kb://tied", "kb://ahead", "kb://unread"
_DOCUMENT_COLUMNS = "org, namespace, source_uri, content, version, label_set_id"


def _values(
    mid: str,
    namespace: str,
    version: int,
    *,
    lapsed: bool = False,
    deleted: bool = False,
    label_set: int = LABEL_SET,
    agent: str = "",
    removed: str = "",
) -> str:
    """One version of the id as SQL values: the namespace's own row under agent `a` with
    the status `conflicted`, its shadow's under agent `b` with the status `active` and
    `label_set`, by default the set the reader reads. `agent` names another agent, so
    another key; `removed` is a removal entry the version carries."""
    own = namespace == TARGET
    writer, status = ("a", "conflicted") if own else ("b", "active")
    retention = "'high', now() - INTERVAL 1 HOUR" if lapsed else "'', NULL"
    removals = f"['{removed}']" if removed else "[]"
    return (
        f"('{ORG}', '{namespace}', '{agent or writer}', '-', '-', '{_KEY[mid]}', '{mid}',"
        f" 'fact', 'v', '{status}', {version}, {0 if own else label_set}, {retention},"
        f" {'now()' if deleted else 'NULL'}, {removals})"
    )


def _document(uri: str, namespace: str, version: int, *, label_set: int = LABEL_SET) -> str:
    """One document of the source as SQL values, its shadow's with `label_set`, by default
    the set the reader reads."""
    return (
        f"('{ORG}', '{namespace}', '{uri}', 'v', {version},"
        f" {0 if namespace == TARGET else label_set})"
    )


_ROWS = {
    SHADOW: [
        _values(TIED, SHADOW, 3),
        _values(AHEAD, SHADOW, 5),
        _values(GONE, SHADOW, 3),
        _values(UNREAD, SHADOW, 5, label_set=UNHELD_SET),
        *(_values(mid, SHADOW, 3) for mid in LAPSED),
    ],
    TARGET: [
        _values(TIED, TARGET, 3),
        _values(AHEAD, TARGET, 4),
        _values(GONE, TARGET, 6, deleted=True),
        _values(UNREAD, TARGET, 4),
        _values(MOVED, TARGET, 9, deleted=True, removed=REMOVAL),
        _values(MOVED, TARGET, 5, agent="c"),
        _values(HIDDEN, TARGET, 4, removed=REMOVAL),
        _values(DROPPED, TARGET, 9, deleted=True, removed=REMOVAL),
        _values(DROPPED, TARGET, 5, agent="c", deleted=True),
        *(_values(mid, TARGET, 3, lapsed=True) for mid in LAPSED),
    ],
}
_DOCUMENTS = {
    SHADOW: [
        _document(TIED_URI, SHADOW, 3),
        _document(AHEAD_URI, SHADOW, 5),
        _document(UNREAD_URI, SHADOW, 5, label_set=UNHELD_SET),
    ],
    TARGET: [
        _document(TIED_URI, TARGET, 3),
        _document(AHEAD_URI, TARGET, 4),
        _document(UNREAD_URI, TARGET, 4),
    ],
}


@pytest.fixture(scope="module", params=["shadow first", "namespace first"])
def db(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """The rows of each name in an insert of their own, in either order, so the two rows of
    an id or of a source sit in two parts, except those of `MOVED` and of `DROPPED`, all
    the namespace's, which share one; the history holds the same versions."""
    kept = KeptCH(
        tmp_path_factory.mktemp("version-tie"),
        ddl("memory"),
        ddl("memory_versions"),
        ddl("documents"),
        ddl("label_sets"),
    )
    kept.create(
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces)"
        f" VALUES ('{ORG}', '{SHADOW}', {LABEL_SET}, ['{ENTRY}']),"
        f" ('{ORG}', '{SHADOW}', {UNHELD_SET}, ['{UNHELD_ENTRY}'])"
    )
    names = [SHADOW, TARGET]
    for name in names if request.param == "shadow first" else names[::-1]:
        for table in ("loom.memory", "loom.memory_versions"):
            kept.create(f"INSERT INTO {table} ({_COLUMNS}) VALUES {', '.join(_ROWS[name])}")
        kept.create(
            f"INSERT INTO loom.documents ({_DOCUMENT_COLUMNS}) VALUES {', '.join(_DOCUMENTS[name])}"
        )
    return kept


@pytest.fixture(autouse=True)
def _reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request reads the namespace and, in its shadow, the label sets whose every
    entry it holds. The shadow is capped, so a statement reads those sets from
    `loom.label_sets` and binds no array of set ids: the cases hold a capped shadow's
    sets as SQL judges them."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=(TARGET,),
            org=ORG,
            capped=frozenset({SHADOW}),
            admit=AdmitContext(allowed=frozenset({ENTRY})),
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.core.pg.enabled", lambda: False)


async def test_a_conflicts_target_is_the_namespaces_own_row(db: KeptCH) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the namespace's, the shadow's row is the target of
    `TIED`. Fails when the pick comes before the label condition: the condition then leaves
    out the shadow's row, and `UNREAD` has no target."""
    targets = {
        mid: await conflicts.lookup_target(
            ORG,
            TARGET,
            mid,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD, UNREAD)
    }
    assert {mid: t.status for mid, t in targets.items() if t is not None} == {
        TIED: "conflicted",
        AHEAD: "active",
        UNREAD: "conflicted",
    }


async def test_the_conflict_advice_compares_the_namespaces_own_row(db: KeptCH) -> None:
    """Fails when the advice's pick of one row an id orders the rows under the two names by
    version alone: with the shadow's rows stored after the namespace's, the shadow's row is
    the one the advice of `TIED` compares. Fails when the pick comes before the label
    condition: the condition then leaves out the shadow's row, and the advice of `UNREAD`
    compares none."""
    advised = {
        mid: await conflicts.revision_rows(
            ORG,
            TARGET,
            mid,
            peer_id=None,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD, UNREAD)
    }
    assert {mid: [(r["mid"], r["status"]) for r in rows] for mid, rows in advised.items()} == {
        TIED: [(TIED, "conflicted")],
        AHEAD: [(AHEAD, "active")],
        UNREAD: [(UNREAD, "conflicted")],
    }


async def test_a_duplicate_pages_reference_names_the_namespaces_own_row(db: KeptCH) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the namespace's, the shadow's row is the reference of
    `TIED`. Fails when the pick comes before the label condition: the condition then leaves
    out the shadow's row, and `UNREAD` has no reference."""
    refs = await dedup.canonical_refs(
        ORG,
        TARGET,
        [TIED, AHEAD, UNREAD],
        ch=db,  # type: ignore[arg-type]
    )
    assert {mid: (ref.identity[1], ref.version) for mid, ref in refs.items()} == {
        TIED: (TARGET, 3),
        AHEAD: (SHADOW, 5),
        UNREAD: (TARGET, 4),
    }


async def test_the_key_of_an_id_is_the_namespaces_own(db: KeptCH) -> None:
    """Fails when the history's versions of an id under the two names are ordered by
    version alone: with the shadow's rows stored after the namespace's, the shadow's key
    answers for `TIED`. The read names a key by the names alone, and its caller reads the
    key's versions under the label condition: the shadow's key answers for `UNREAD`.
    Fails when the read tests the label condition, which names the namespace's key for
    it."""
    keys = [
        await past_time.key_of_id(
            ORG,
            TARGET,
            mid,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD, UNREAD)
    ]
    assert keys == [
        ("a", "-", "-", "tied"),
        ("b", "-", "-", "ahead"),
        ("b", "-", "-", "unread"),
    ]


async def test_the_live_revision_of_an_id_is_the_namespaces_own(db: KeptCH) -> None:
    """An id under two keys, one in each name: each key keeps its row through the pick by
    key, and the pick by id chooses between them. Fails when that pick orders by version
    alone: with the shadow's rows stored after the namespace's, the shadow's key is cited
    for `TIED`. Fails when the pick comes before the label condition: the condition then
    leaves out the shadow's key, and none is cited for `UNREAD`."""
    rows = await reads.live_revisions(
        ORG,
        TARGET,
        scope=WHOLE_NAMESPACE,
        memory_ids=[TIED, AHEAD, UNREAD],
        identities=[],
        hash_max_bytes=0,
        ch=db,  # type: ignore[arg-type]
    )
    # A row stored under another name than the namespace says so.
    cited = {
        r["memory_id"]: (r.get("stored_namespace", TARGET), r["agent"], r["version"]) for r in rows
    }
    assert cited == {TIED: (TARGET, "a", 3), AHEAD: (SHADOW, "b", 5), UNREAD: (TARGET, "a", 4)}


async def test_a_declared_lists_head_is_the_targets_own(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the target's, the shadow's row is listed for `TIED`.
    The read tests no label condition, and the list titles a row only where the caller's
    scope admits it: the shadow's row is listed for `UNREAD`. Fails when the read leaves
    out a label set, which lists the target's row for it."""
    monkeypatch.setattr(declassify.ch, "get_client", lambda: db)
    heads = await declassify.write_heads(ORG, TARGET, memory_ids={TIED, AHEAD, UNREAD}, uris=set())
    assert {mid: (head.namespace, head.version) for mid, head in heads.items()} == {
        TIED: (TARGET, 3),
        AHEAD: (SHADOW, 5),
        UNREAD: (SHADOW, 5),
    }


async def test_a_declared_lists_document_is_the_targets_own(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the documents of a source under the two names are ordered by version
    alone: with the shadow's documents stored after the target's, the shadow's document is
    listed for `TIED_URI`. The read tests no label condition: the shadow's document is
    listed for `UNREAD_URI`. Fails when the read leaves out a label set, which lists the
    target's document for it."""
    monkeypatch.setattr(declassify.ch, "get_client", lambda: db)
    heads = await declassify.write_heads(
        ORG, TARGET, memory_ids=set(), uris={TIED_URI, AHEAD_URI, UNREAD_URI}
    )
    assert {uri: (head.namespace, head.version) for uri, head in heads.items()} == {
        TIED_URI: (TARGET, 3),
        AHEAD_URI: (SHADOW, 5),
        UNREAD_URI: (SHADOW, 5),
    }


async def test_the_newest_live_version_is_that_of_the_row_a_read_by_id_picks(db: KeptCH) -> None:
    """The namespace's own row of each of `LAPSED` is the one a read by id picks and serves
    to nobody, so the id is absent, and the live row of `GONE` is its shadow's. Fails when
    the statement names no order for the two names' rows of an id: where the shadow's row
    comes back first it is the one kept, and answers for that id of `LAPSED`. Fails when
    the statement keeps both rows: the shadow's then answers for each id of `LAPSED`, whose
    own the read leaves out. Fails when the pick comes before the label condition: the
    condition then leaves out the shadow's version, and `UNREAD` is absent."""
    found = await reads.versions_by_ids(
        ORG,
        TARGET,
        [TIED, AHEAD, GONE, UNREAD, *LAPSED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    assert found == {TIED: 3, AHEAD: 5, GONE: 3, UNREAD: 4}


async def test_the_statuses_hold_one_entry_an_id(db: KeptCH) -> None:
    """Each id answers with one entry, that of the row a read by id picks between the two
    names: the namespace's own at one version, the newer one, and the shadow's live row
    before the namespace's deleted one, which is newer. Fails when the statement keeps an
    entry a name: every id here but `UNREAD` then answers with two, in either order of the
    inserts. Fails when the pick comes before the label condition: the shadow's entry is
    then the one of `UNREAD`, which the condition leaves out, and the id is absent."""
    found = await reads.statuses_by_ids(
        ORG,
        TARGET,
        [TIED, AHEAD, GONE, UNREAD, *LAPSED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    entries = sorted((r["memory_id"], r["status"], r["expired"]) for r in found)
    assert entries == sorted(
        [
            (TIED, "conflicted", False),
            (AHEAD, "active", False),
            (GONE, "active", False),
            (UNREAD, "conflicted", False),
            *((mid, "conflicted", True) for mid in LAPSED),
        ]
    )


async def test_the_statuses_answer_by_the_live_key_of_an_id_under_two_keys(db: KeptCH) -> None:
    """A read by id finds `MOVED` under its live key, and the statuses answer with that
    key's row. Fails when the statement judges an id by its newest version under any key
    of a name: that version is the deleted key's tombstone, and the id reads `deleted`."""
    row = await reads.get_by_id(
        MOVED,
        scope=WHOLE_NAMESPACE,
        org=ORG,
        namespace=TARGET,
        ch=db,  # type: ignore[arg-type]
    )
    assert row is not None and (row.agent, row.version) == ("c", 5)
    found = await reads.statuses_by_ids(
        ORG,
        TARGET,
        [MOVED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    assert [(r["memory_id"], r["status"]) for r in found] == [(MOVED, "conflicted")]


async def test_the_newest_live_version_is_that_of_the_live_key_of_an_id_under_two_keys(
    db: KeptCH,
) -> None:
    """The newest live version of `MOVED` is its live key's, the version of the row a read
    by id finds. Fails when the statement judges an id by its newest version under any key
    of a name: that version is the deleted key's tombstone, and the id is absent."""
    found = await reads.versions_by_ids(
        ORG,
        TARGET,
        [MOVED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    assert found == {MOVED: 5}


async def test_a_conflict_peer_under_two_keys_is_in_scope_by_the_key_the_scope_admits(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader does not hold the removal entry the tombstone of `MOVED` carries. A read
    by id finds the id under its live key, which carries none, and the scope check of a
    conflict's peers keeps it; `HIDDEN`, whose one key carries the entry, is left out.
    Fails when the statement judges an id by its newest version under any key of a name:
    that version is the tombstone, which the label condition leaves out, and `MOVED` is
    reported as a peer the reader may not be named."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=(TARGET,), unheld={TARGET: (REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    row = await reads.get_by_id(
        MOVED,
        scope=WHOLE_NAMESPACE,
        org=ORG,
        namespace=TARGET,
        ch=db,  # type: ignore[arg-type]
    )
    assert row is not None and (row.agent, row.version) == ("c", 5)
    visible = await conflicts.ids_in_scope(
        db,  # type: ignore[arg-type]
        ORG,
        TARGET,
        [MOVED, HIDDEN],
        WHOLE_NAMESPACE,
    )
    assert visible == {MOVED}


async def test_a_deleted_conflict_peer_is_in_scope_by_a_tombstone_the_scope_admits(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope check of a conflict's peers tests no deleted flag. The reader does not
    hold the removal entry, and each key of `DROPPED` is deleted: the tombstone under its
    second key carries no entry, so the label condition admits it and the check keeps the
    id, as it keeps `GONE`, deleted under its one key of the namespace. A read by id
    serves no deleted row and finds neither. Fails when the check leaves a deleted row
    out: a deleted peer is then reported as one the reader may not be named."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=(TARGET,), unheld={TARGET: (REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    for mid in (DROPPED, GONE):
        row = await reads.get_by_id(
            mid,
            scope=WHOLE_NAMESPACE,
            org=ORG,
            namespace=TARGET,
            ch=db,  # type: ignore[arg-type]
        )
        assert row is None
    visible = await conflicts.ids_in_scope(
        db,  # type: ignore[arg-type]
        ORG,
        TARGET,
        [DROPPED, GONE, HIDDEN],
        WHOLE_NAMESPACE,
    )
    assert visible == {DROPPED, GONE}
