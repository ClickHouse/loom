"""A read by id over a namespace and its derived shadow answers the namespace's own row
where both hold the id at one version, on clickhouse-local against the production tables:
the conflict advice's reads, a duplicate page's references, the key of an id in the
history, the live revision of an id, a declared list's heads of both kinds, the newest
live versions and the statuses. A newer row under either name answers before an older one,
and an undeleted one before a deleted one where the read serves both.
`test_corrections.py` holds the fold of the newest live versions."""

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
# `TIED`: both names hold it at one version. `AHEAD`: the shadow holds the newer version.
# `GONE`: the namespace's own row is the newer one and deleted, the shadow's is live.
TIED, AHEAD, GONE = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
# Each at one version under both names, the namespace's own a `high` row past its
# retention. Eight of them: a statement that names no order for an id's two rows returns
# them in the engine's own, which differs from one id to the next.
LAPSED = tuple(str(uuid.UUID(int=i)) for i in range(4, 12))
# Each id under a key of its own: the table keeps one row a key.
_KEY = {TIED: "tied", AHEAD: "ahead", GONE: "gone"} | {
    mid: f"lapsed-{n}" for n, mid in enumerate(LAPSED)
}
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " status, version, label_set_id, sensitivity, expires_at, tombstoned_at"
)
# A document of each kind of id, by its source.
TIED_URI, AHEAD_URI = "kb://tied", "kb://ahead"
_DOCUMENT_COLUMNS = "org, namespace, source_uri, content, version, label_set_id"


def _values(
    mid: str, namespace: str, version: int, *, lapsed: bool = False, deleted: bool = False
) -> str:
    """One version of the id as SQL values: the namespace's own row under agent `a` with
    the status `conflicted`, its shadow's under agent `b` with the status `active` and the
    label set the reader reads."""
    own = namespace == TARGET
    agent, status = ("a", "conflicted") if own else ("b", "active")
    retention = "'high', now() - INTERVAL 1 HOUR" if lapsed else "'', NULL"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{_KEY[mid]}', '{mid}', 'fact', 'v',"
        f" '{status}', {version}, {0 if own else LABEL_SET}, {retention},"
        f" {'now()' if deleted else 'NULL'})"
    )


def _document(uri: str, namespace: str, version: int) -> str:
    """One document of the source as SQL values, its shadow's with the label set the
    reader reads."""
    label_set = 0 if namespace == TARGET else LABEL_SET
    return f"('{ORG}', '{namespace}', '{uri}', 'v', {version}, {label_set})"


_ROWS = {
    SHADOW: [
        _values(TIED, SHADOW, 3),
        _values(AHEAD, SHADOW, 5),
        _values(GONE, SHADOW, 3),
        *(_values(mid, SHADOW, 3) for mid in LAPSED),
    ],
    TARGET: [
        _values(TIED, TARGET, 3),
        _values(AHEAD, TARGET, 4),
        _values(GONE, TARGET, 6, deleted=True),
        *(_values(mid, TARGET, 3, lapsed=True) for mid in LAPSED),
    ],
}
_DOCUMENTS = {
    SHADOW: [_document(TIED_URI, SHADOW, 3), _document(AHEAD_URI, SHADOW, 5)],
    TARGET: [_document(TIED_URI, TARGET, 3), _document(AHEAD_URI, TARGET, 4)],
}


@pytest.fixture(scope="module", params=["shadow first", "namespace first"])
def db(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """The rows of each name in an insert of their own, in either order, so the two rows of
    an id or of a source sit in two parts; the history holds the same versions."""
    kept = KeptCH(
        tmp_path_factory.mktemp("version-tie"),
        ddl("memory"),
        ddl("memory_versions"),
        ddl("documents"),
        ddl("label_sets"),
    )
    kept.create(
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces)"
        f" VALUES ('{ORG}', '{SHADOW}', {LABEL_SET}, ['{ENTRY}'])"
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
    `loom.label_sets` and binds no array of set ids: the binary stops on a test against
    such an array where its address space is limited (`ulimit -v`)."""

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
    `TIED`."""
    targets = {
        mid: await conflicts.lookup_target(
            ORG,
            TARGET,
            mid,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD)
    }
    assert {mid: t.status for mid, t in targets.items() if t is not None} == {
        TIED: "conflicted",
        AHEAD: "active",
    }


async def test_the_conflict_advice_compares_the_namespaces_own_row(db: KeptCH) -> None:
    """Fails when the advice's pick of one row an id orders the rows under the two names by
    version alone: with the shadow's rows stored after the namespace's, the shadow's row
    is the one the advice of `TIED` compares."""
    advised = {
        mid: await conflicts.revision_rows(
            ORG,
            TARGET,
            mid,
            peer_id=None,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD)
    }
    assert {mid: [(r["mid"], r["status"]) for r in rows] for mid, rows in advised.items()} == {
        TIED: [(TIED, "conflicted")],
        AHEAD: [(AHEAD, "active")],
    }


async def test_a_duplicate_pages_reference_names_the_namespaces_own_row(db: KeptCH) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the namespace's, the shadow's row is the reference of
    `TIED`."""
    refs = await dedup.canonical_refs(
        ORG,
        TARGET,
        [TIED, AHEAD],
        ch=db,  # type: ignore[arg-type]
    )
    assert {mid: (ref.identity[1], ref.version) for mid, ref in refs.items()} == {
        TIED: (TARGET, 3),
        AHEAD: (SHADOW, 5),
    }


async def test_the_key_of_an_id_is_the_namespaces_own(db: KeptCH) -> None:
    """Fails when the history's versions of an id under the two names are ordered by
    version alone: with the shadow's rows stored after the namespace's, the shadow's key
    answers for `TIED`."""
    keys = [
        await past_time.key_of_id(
            ORG,
            TARGET,
            mid,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD)
    ]
    assert keys == [("a", "-", "-", "tied"), ("b", "-", "-", "ahead")]


async def test_the_live_revision_of_an_id_is_the_namespaces_own(db: KeptCH) -> None:
    """An id under two keys, one in each name: each key keeps its row through the pick by
    key, and the pick by id chooses between them. Fails when that pick orders by version
    alone: with the shadow's rows stored after the namespace's, the shadow's key is cited
    for `TIED`."""
    rows = await reads.live_revisions(
        ORG,
        TARGET,
        scope=WHOLE_NAMESPACE,
        memory_ids=[TIED, AHEAD],
        identities=[],
        hash_max_bytes=0,
        ch=db,  # type: ignore[arg-type]
    )
    # A row stored under another name than the namespace says so.
    cited = {
        r["memory_id"]: (r.get("stored_namespace", TARGET), r["agent"], r["version"]) for r in rows
    }
    assert cited == {TIED: (TARGET, "a", 3), AHEAD: (SHADOW, "b", 5)}


async def test_a_declared_lists_head_is_the_targets_own(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the target's, the shadow's row is listed for `TIED`."""
    monkeypatch.setattr(declassify.ch, "get_client", lambda: db)
    heads = await declassify.write_heads(ORG, TARGET, memory_ids={TIED, AHEAD}, uris=set())
    assert {mid: (head.namespace, head.version) for mid, head in heads.items()} == {
        TIED: (TARGET, 3),
        AHEAD: (SHADOW, 5),
    }


async def test_a_declared_lists_document_is_the_targets_own(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the documents of a source under the two names are ordered by version
    alone: with the shadow's documents stored after the target's, the shadow's document is
    listed for `TIED_URI`."""
    monkeypatch.setattr(declassify.ch, "get_client", lambda: db)
    heads = await declassify.write_heads(ORG, TARGET, memory_ids=set(), uris={TIED_URI, AHEAD_URI})
    assert {uri: (head.namespace, head.version) for uri, head in heads.items()} == {
        TIED_URI: (TARGET, 3),
        AHEAD_URI: (SHADOW, 5),
    }


async def test_the_newest_live_version_is_that_of_the_row_a_read_by_id_picks(db: KeptCH) -> None:
    """The namespace's own row of each of `LAPSED` is the one a read by id picks and serves
    to nobody, so the id is absent, and the live row of `GONE` is its shadow's. Fails when
    the statement names no order for the two names' rows of an id: where the shadow's row
    comes back first it is the one kept, and answers for that id of `LAPSED`."""
    found = await reads.versions_by_ids(
        ORG,
        TARGET,
        [TIED, AHEAD, GONE, *LAPSED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    assert found == {TIED: 3, AHEAD: 5, GONE: 3}


async def test_the_statuses_hold_one_entry_an_id(db: KeptCH) -> None:
    """Each id answers with one entry, that of the row a read by id picks between the two
    names: the namespace's own at one version, the newer one, and the shadow's live row
    before the namespace's deleted one, which is newer. Fails when the statement keeps an
    entry a name: every id here then answers with two, in either order of the inserts."""
    found = await reads.statuses_by_ids(
        ORG,
        TARGET,
        [TIED, AHEAD, GONE, *LAPSED],
        scope=WHOLE_NAMESPACE,
        ch=db,  # type: ignore[arg-type]
    )
    entries = sorted((r["memory_id"], r["status"], r["expired"]) for r in found)
    assert entries == sorted(
        [
            (TIED, "conflicted", False),
            (AHEAD, "active", False),
            (GONE, "active", False),
            *((mid, "conflicted", True) for mid in LAPSED),
        ]
    )
