"""The coverage SQL of legal holds on `clickhouse local`, against the production tables:
what a hold covers is read from each document's head, so every case runs on unmerged
versions and again after `OPTIMIZE TABLE loom.documents FINAL` folds them. The unit
fakes compute coverage in Python; here the statements run, and with no hold the byte
step of a user's erasure runs to its end."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, label_scope
from server.core.label_scope import LabelScope
from server.knowledge.domain import legal_holds as d
from server.knowledge.domain.legal_holds import Target, target_key
from server.knowledge.store import documents
from server.knowledge.store import legal_holds as store
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG = "acme"
# Every version in one month, so one partition holds them and OPTIMIZE FINAL folds them.
_DOCUMENTS = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://a1', 'A1', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://u2', 'U2', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 2, '2026-12-02 10:00:00',
   '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'Old', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'New', ['source:c'], 2, NULL, '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://free', 'Free', ['team'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://a', 'A', ['source:a'], 1, NULL, '2026-12-01 10:00:00')
"""
_ROWS, _ADDRESSES = 10, 8
# In team: H-7 on source a and docs://u2, H-9 on source b, H-11 on docs://a1, and H-5,
# whose newer version released its source c. In other: H-1 on source b only.
_HOLDS = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 7, 'active', 'M', [('source', 'a', 'id-a'), ('document', 'docs://u2', '')],
   'human:ana@acme.com', '2026-12-03 09:30:00', 1),
  ('acme', 'team', 9, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 11, 'active', 'M', [('document', 'docs://a1', '')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'active', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'released', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 2),
  ('acme', 'other', 1, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1)
"""
# Records a deferred deletion keeps: (namespace, address, the source that deleted it).
_RECORDS = (
    "CREATE TABLE loom.records (namespace String, source_uri String, source_name String) "
    "ENGINE = MergeTree ORDER BY tuple()"
)
_RECORD_ROWS = """
INSERT INTO loom.records VALUES
  ('team', 'docs://ab', ''), ('team', 'docs://a1', ''), ('team', 'docs://gone', ''),
  ('team', 'docs://u2', ''), ('team', 'docs://dropped', ''), ('team', 'docs://purged', 'a'),
  ('team', 'docs://purged-b', 'b')
"""
# H-7 lets go of its source a.
_LET_GO_A = {"h": 7, "gone": [target_key(Target("source", "a"))]}


@pytest.fixture
def ch(tmp_path: Path) -> clickhouse_local.KeptCH:
    db = clickhouse_local.KeptCH(
        tmp_path,
        *(clickhouse_local.ddl(t) for t in ("documents", "legal_holds", "knowledge_mirrors")),
        _RECORDS,
    )
    for rows in (_DOCUMENTS, _HOLDS, _RECORD_ROWS):
        asyncio.run(db.execute(rows))
    return db


def _pairs(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(r["namespace"], r["source_uri"]) for r in rows}


async def _observe(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """Every coverage read over the fixture's rows."""
    held_ns = d.held_params(ORG, ["team", "other"], owners={})
    team = d.held_params(ORG, ["team"], owners={})
    covered_only_by_let_go = (
        f"SELECT namespace, source_uri FROM loom.records WHERE {d.covered_sql(d.LET_GO)} "
        f"AND NOT {d.covered_sql(d.AFTER)}"
    )
    page = await store.documents_page(ORG, "team", 9, after="", limit=10, ch=ch)  # type: ignore[arg-type]
    return {
        "held": _pairs(await ch.query_all(d.HELD_DOCUMENTS_SQL, held_ns)),
        "presence": await store.source_tags_of(
            ORG,
            "team",
            ["docs://dropped", "docs://gone", "docs://ab", "docs://none"],
            ch=ch,  # type: ignore[arg-type]
        ),
        "released": _pairs(await ch.query_all(d.released_sql(), team | _LET_GO_A)),
        "let_go": await store.let_go(ORG, "team", 7, _LET_GO_A["gone"], ch=ch),  # type: ignore[arg-type]
        "covered_only_by_let_go": _pairs(
            await ch.query_all(covered_only_by_let_go, team | _LET_GO_A)
        ),
        "by_source": {
            ns: await store.on_hold_by_source(ORG, ns, ch=ch)  # type: ignore[arg-type]
            for ns in ("team", "other")
        },
        "page": [r["source_uri"] for r in page],
    }


EXPECTED = {
    # Every source tag of the head counts (other's docs://ab under a hold on b alone), a
    # tombstone is a head, and a newer version that dropped source:a is out, as is a
    # released hold's source c.
    "held": {
        ("team", "docs://ab"),
        ("team", "docs://a1"),
        ("team", "docs://u2"),
        ("team", "docs://gone"),
        ("other", "docs://ab"),
    },
    "presence": {
        "docs://dropped": (frozenset({"c"}), "New"),
        "docs://gone": (frozenset({"a"}), "Gone"),
        "docs://ab": (frozenset({"a", "b"}), "AB"),
    },
    # Removing source:a from H-7 lets go of its source:a documents but docs://u2, which
    # the hold still names.
    "released": {("team", "docs://ab"), ("team", "docs://a1"), ("team", "docs://gone")},
    # H-9 keeps docs://ab by its source:b tag, H-11 keeps docs://a1 by its address.
    "let_go": (3, {9: 1, 11: 1}),
    # A record covered by the let-go target alone, by head tag or by the source recorded.
    "covered_only_by_let_go": {("team", "docs://gone"), ("team", "docs://purged")},
    "by_source": {
        "team": {"source:a": 4, "source:b": 1},
        "other": {"source:a": 1, "source:b": 1},
    },
    "page": ["docs://ab"],
}


def _rows(ch: clickhouse_local.KeptCH) -> int:
    return int(asyncio.run(ch.query_one("SELECT count() AS n FROM loom.documents"))["n"])


def test_coverage_reads_the_head_before_and_after_the_versions_fold(
    ch: clickhouse_local.KeptCH,
) -> None:
    assert _rows(ch) == _ROWS  # every version unmerged
    assert asyncio.run(_observe(ch)) == EXPECTED
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert _rows(ch) == _ADDRESSES
    assert asyncio.run(_observe(ch)) == EXPECTED


# A caller who does not hold a lapsed removal of team, and the hold that names an address
# where a head carrying it may be stored.
PARTIAL = LabelScope(targets=("team",), unheld={"team": ("hr#1:everyone",)})
_NAMES_HIDDEN = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 15, 'active', 'M', [('document', 'docs://hidden', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
"""
# The second world: a head of source b at that address, carrying the removal, and an
# older version of it that does not.
_HIDDEN = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, reach_removed, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://hidden', 'Old', ['source:b'], [], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://hidden', 'Hidden', ['source:b'], ['hr#1:everyone'], 2, NULL,
   '2026-12-02 10:00:00')
"""


async def _served(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """What the reads that judge heads by the caller's label scope answer under
    PARTIAL: H-9's page (source b), the held documents per source, and the titles of
    H-15's document target."""
    page = await store.documents_page(ORG, "team", 9, after="", limit=10, scope=PARTIAL, ch=ch)  # type: ignore[arg-type]
    return {
        "page": [r["source_uri"] for r in page],
        "by_source": await store.on_hold_by_source(ORG, "team", scope=PARTIAL, ch=ch),  # type: ignore[arg-type]
        "presence": await store.page_document_presence(
            ORG,
            [("team", 15)],
            admits=functools.partial(label_scope.admits, scope=PARTIAL),
            ch=ch,  # type: ignore[arg-type]
        ),
    }


def test_a_head_the_caller_is_not_served_is_counted_and_listed_nowhere(
    ch: clickhouse_local.KeptCH,
) -> None:
    """Fails when a held head carrying a removal the caller does not hold moves the page,
    the per-source count or a target's title read under the caller's label scope, before
    or after its versions fold; a read with no scope still counts it."""
    asyncio.run(ch.execute(_NAMES_HIDDEN))
    without = asyncio.run(_served(ch))
    assert without == {
        "page": ["docs://ab"],
        "by_source": {"source:a": 4, "source:b": 1},
        "presence": {},
    }
    asyncio.run(ch.execute(_HIDDEN))
    assert asyncio.run(_served(ch)) == without
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert asyncio.run(_served(ch)) == without
    assert asyncio.run(store.on_hold_by_source(ORG, "team", ch=ch))["source:b"] == 2  # type: ignore[arg-type]


def test_a_target_of_an_unknown_kind_fails_the_statement(ch: clickhouse_local.KeptCH) -> None:
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets, "
            "placed_by, placed_at, version) VALUES ('acme', 'team', 13, 'active', 'M', "
            "[('person', 'ana', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    with pytest.raises(AssertionError, match="legal hold target of an unknown kind"):
        asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, d.held_params(ORG, ["team"], owners={})))


# team's mirror, and other's, written deleted: its copies still wait for erasure. In the
# mirror, a copy of source a, one of source b, and one at the address team's H-7 names,
# tagged with a source no hold names. In team, a repository's document set, a document of
# another repository, and a source's document that only carries the repository's tag.
MIRROR, GONE_MIRROR = "acl-" + "a1" * 12, "acl-" + "b2" * 12
# What the mirror registry answers for them; it names no namespace for the third.
OWNERS = {MIRROR: "team", GONE_MIRROR: "other"}
UNKNOWN_MIRROR = "acl-" + "c3" * 12
RID, OTHER_RID = "0123456789", "abcdefabcd"
_ELSEWHERE = [
    f"""
INSERT INTO loom.knowledge_mirrors (org, namespace, mirror, deleted, version) VALUES
  ('acme', 'team', '{MIRROR}', false, 1), ('acme', 'other', '{GONE_MIRROR}', false, 1),
  ('acme', 'other', '{GONE_MIRROR}', true, 2)
""",
    f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', '{MIRROR}', 'drive://a', 'A', ['source:a', 'source-id:id-a'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{MIRROR}', 'drive://b', 'B', ['source:b', 'source-id:id-b'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{MIRROR}', 'docs://u2', 'U2', ['source:z', 'source-id:id-z'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{GONE_MIRROR}', 'drive://o', 'O', ['source:b', 'source-id:id-b'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:docs/a.md', 'a', ['source-kind:repo_file', 'repo:{RID}'],
   1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:README.md', 'r', ['source-kind:repo_file', 'repo:{RID}'],
   1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:README.md', 'r', ['source-kind:repo_file', 'repo:{RID}'],
   2, NULL, '2026-12-02 10:00:00'),
  ('acme', 'team', 'repo-doc:{OTHER_RID}:docs/a.md', 'o', ['repo:{OTHER_RID}'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://linked', 'L', ['repo:{RID}'], 1, NULL, '2026-12-01 10:00:00')
""",
    f"""
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 13, 'active', 'M', [('repository', '{RID}', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
""",
    f"""
INSERT INTO loom.records VALUES
  ('{MIRROR}', 'drive://a', ''), ('{MIRROR}', 'docs://u2', ''),
  ('team', 'repo-doc:{RID}:docs/a.md', 'repo:{RID}')
""",
]


async def _elsewhere(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """The reads of a mirror through its namespace's holds, and of a repository target."""

    def only(ns: list[str]) -> dict[str, Any]:
        return d.held_params(ORG, ns, owners=OWNERS)

    let_go_a = only([MIRROR]) | _LET_GO_A
    let_go_repo = only(["team"]) | {"h": 13, "gone": [target_key(Target("repository", RID))]}
    freed = (
        f"SELECT namespace, source_uri FROM loom.records WHERE {d.covered_sql(d.LET_GO)} AND NOT {d.covered_sql(d.AFTER)} "
        "AND namespace IN {held_ns:Array(String)}"
    )
    targets = await ch.query_all(d.HELD_TARGETS_SQL, only([MIRROR]))
    c = ch  # the store reads take the client as `ch`
    return {
        "targets": {(r["namespace"], r["hold_no"], r["kind"], r["value"]) for r in targets},
        # A mirror the registry names no namespace for reads no hold.
        "unpaired": _pairs(
            await ch.query_all(
                d.HELD_DOCUMENTS_SQL, d.held_params(ORG, [MIRROR, GONE_MIRROR], owners={})
            )
        ),
        "params": await store.held_params_of(
            ORG, ["team", MIRROR, GONE_MIRROR, UNKNOWN_MIRROR], ch=c
        ),  # type: ignore[arg-type]
        "mirror_held": _pairs(
            await ch.query_all(d.HELD_DOCUMENTS_SQL, only([MIRROR, GONE_MIRROR]))
        ),
        "team_repo_held": {
            u
            for ns, u in _pairs(await ch.query_all(d.HELD_DOCUMENTS_SQL, only(["team"])))
            if u.startswith("repo-doc:") or u == "docs://linked"
        },
        "freed_in_mirror": _pairs(await ch.query_all(freed, let_go_a)),
        "freed_repo": _pairs(await ch.query_all(freed, let_go_repo)),
        "active_in_mirror": sorted(
            r["hold_no"]
            for r in await store.active_rows(ORG, MIRROR, ch=c)  # type: ignore[arg-type]
        ),
        "namespaces": await store.active_namespaces(ORG, None, ch=c),  # type: ignore[arg-type]
        "named": await store.active_namespaces(ORG, [MIRROR, "nowhere"], ch=c),  # type: ignore[arg-type]
        "versions": await store.holds_versions([(ORG, MIRROR), (ORG, "team")], ch=c),  # type: ignore[arg-type]
        "counts": await store.repository_counts(ORG, "team", [RID, OTHER_RID], ch=c),  # type: ignore[arg-type]
        "page": await store.page_repository_counts(ORG, [("team", 13)], ch=c),  # type: ignore[arg-type]
    }


ELSEWHERE = {
    # The source targets of team's holds under the mirror's name; never H-7's document
    # target or H-13's repository target, which name addresses of team.
    "targets": {(MIRROR, 7, "source", "a"), (MIRROR, 9, "source", "b")},
    "unpaired": set(),
    "params": d.held_params(ORG, ["team", MIRROR, GONE_MIRROR, UNKNOWN_MIRROR], owners=OWNERS),
    # A deleted mirror still takes its namespace's holds (other's H-1 on source b), and a
    # copy at the address of team's document target is not held.
    "mirror_held": {(MIRROR, "drive://a"), (MIRROR, "drive://b"), (GONE_MIRROR, "drive://o")},
    # By address alone: a document carrying the repository's tag is not in its set.
    "team_repo_held": {f"repo-doc:{RID}:docs/a.md", f"repo-doc:{RID}:README.md"},
    "freed_in_mirror": {(MIRROR, "drive://a")},
    "freed_repo": {("team", f"repo-doc:{RID}:docs/a.md")},
    "active_in_mirror": [7, 9, 11, 13],
    "namespaces": {"team", "other", MIRROR, GONE_MIRROR, "team~derived", "other~derived"},
    "named": {MIRROR},
    "versions": {(ORG, MIRROR): 2, (ORG, "team"): 2},
    "counts": {RID: 2, OTHER_RID: 1},
    "page": {("team", RID): 2},
}


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_a_mirror_reads_its_namespaces_source_targets_and_a_repository_its_documents(
    ch: clickhouse_local.KeptCH,
) -> None:
    for rows in _ELSEWHERE:
        asyncio.run(ch.execute(rows))
    assert asyncio.run(_elsewhere(ch)) == ELSEWHERE
    for table in ("documents", "legal_holds", "knowledge_mirrors"):
        asyncio.run(ch.execute(f"OPTIMIZE TABLE loom.{table} FINAL"))
    assert asyncio.run(_elsewhere(ch)) == ELSEWHERE


def test_an_unknown_kind_on_a_namespaces_hold_fails_its_mirrors_read(
    ch: clickhouse_local.KeptCH,
) -> None:
    """A hold of a kind this build does not know is unread in the mirror too, never none."""
    asyncio.run(ch.execute(_ELSEWHERE[0]))
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets, "
            "placed_by, placed_at, version) VALUES ('acme', 'team', 13, 'active', 'M', "
            "[('person', 'ana', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    with pytest.raises(AssertionError, match="legal hold target of an unknown kind"):
        asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, d.held_params(ORG, [MIRROR], owners=OWNERS)))


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_an_erasure_reads_a_mirror_as_held_through_its_namespace(
    ch: clickhouse_local.KeptCH,
) -> None:
    """A person's erasure skips a held mirrored copy as any held document: the mirror is a
    held namespace, and its held set is its namespace's source targets alone."""
    from server.erasure.store import steps_held

    for rows in _ELSEWHERE:
        asyncio.run(ch.execute(rows))
    kept = asyncio.run(steps_held.held_namespaces(ORG, "user", "ana", ch=ch))  # type: ignore[arg-type]
    assert kept == sorted(["other", "team", MIRROR, GONE_MIRROR, "other~derived", "team~derived"])
    named = asyncio.run(steps_held.held_namespaces(ORG, "namespace_list", [MIRROR, "x"], ch=ch))  # type: ignore[arg-type]
    assert named == [MIRROR]
    params = asyncio.run(steps_held.held_params_of(ORG, [MIRROR, UNKNOWN_MIRROR, "team"], ch=ch))  # type: ignore[arg-type]
    assert params["held_mirrors"] == [(MIRROR, "team")]
    sets = asyncio.run(steps_held.held_sets(ORG, [MIRROR, "team"], ch=ch))  # type: ignore[arg-type]
    assert sets[MIRROR].sources == {"a": (7,), "b": (9,)}
    assert not sets[MIRROR].docs and not sets[MIRROR].repos
    assert sets["team"].repos == {RID: (13,)} and sets["team"].docs == {
        "docs://u2": (7,),
        "docs://a1": (11,),
    }


# team's derived shadow: a document at the address H-7 names, one of source a, one of the
# repository H-13 names, and one no hold names. A shadow holds no holds of its own: its
# documents are team's own, stored apart under a label, so every target of team's holds
# keeps them.
SHADOW = "team~derived"
_SHADOW_DOCUMENTS = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
VALUES
  ('acme', '{SHADOW}', 'docs://u2', 'U2', ['source:z'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', '{SHADOW}', 'docs://sa', 'SA', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', '{SHADOW}', 'repo-doc:{RID}:docs/b.md', 'b', ['repo:{RID}'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{SHADOW}', 'docs://free', 'F', ['source:z'], 1, NULL, '2026-12-01 10:00:00')
"""


@pytest.mark.legal_holds  # the store's and the erasure's own hold reads
def test_a_shadow_reads_every_target_of_its_targets_holds(ch: clickhouse_local.KeptCH) -> None:
    """Fails when a hold on a namespace keeps none of its shadow's documents: a labelled
    document would be erased or deleted whatever the hold names."""
    from server.erasure.store import steps_held

    for rows in (*_ELSEWHERE, _SHADOW_DOCUMENTS):
        asyncio.run(ch.execute(rows))
    params = d.held_params(ORG, [SHADOW, MIRROR], owners={**OWNERS, SHADOW: "team"})
    assert params["held_shadows"] == [(SHADOW, "team")]
    assert params["held_mirrors"] == [(MIRROR, "team")]
    held = asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, d.held_params(ORG, [SHADOW], owners={})))
    assert _pairs(held) == {
        (SHADOW, "docs://u2"),
        (SHADOW, "docs://sa"),
        (SHADOW, f"repo-doc:{RID}:docs/b.md"),
    }
    c = ch  # the store reads take the client as `ch`
    active = asyncio.run(store.active_rows(ORG, SHADOW, ch=c))  # type: ignore[arg-type]
    assert sorted(r["hold_no"] for r in active) == [7, 9, 11, 13]
    assert asyncio.run(store.holds_versions([(ORG, SHADOW)], ch=c)) == {(ORG, SHADOW): 2}  # type: ignore[arg-type]
    named = [SHADOW, "other~derived", "nowhere~derived"]
    assert asyncio.run(store.active_namespaces(ORG, named, ch=c)) == {SHADOW, "other~derived"}  # type: ignore[arg-type]
    scope = ["team", SHADOW, "nowhere~derived"]
    kept = asyncio.run(steps_held.held_namespaces(ORG, "namespace_list", scope, ch=ch))  # type: ignore[arg-type]
    assert kept == ["team", SHADOW]
    sets = asyncio.run(steps_held.held_sets(ORG, [SHADOW], ch=ch))  # type: ignore[arg-type]
    assert sets[SHADOW].sources == {"a": (7,), "b": (9,)}
    assert sets[SHADOW].docs == {"docs://u2": (7,), "docs://a1": (11,)}
    assert sets[SHADOW].repos == {RID: (13,)}


# Waiting rows of one erasure in team: two of the held repository's document set and one
# of another repository (none records a source), one at H-7's document target, and one
# recorded under source a.
ERASURE = "00000000-0000-0000-0000-0000000000e1"
_WAITS = f"""
INSERT INTO loom.erasure_hold_waits
  (org, namespace, erasure_id, source_uri, source_name, scope_type, reference, hold_ids,
   turns, state, version)
VALUES
  ('acme', 'team', '{ERASURE}', 'repo-doc:{RID}:docs/a.md', '', 'user_id', 'R-1', [13], 2,
   'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'repo-doc:{RID}:README.md', '', 'user_id', 'R-1', [13], 0,
   'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'repo-doc:{OTHER_RID}:docs/a.md', '', 'user_id', 'R-1', [5],
   0, 'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'docs://u2', '', 'user_id', 'R-1', [7], 0, 'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'docs://ab', 'a', 'user_id', 'R-1', [7], 1, 'waiting', 1)
"""


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_waiting_rows_in_a_held_repositorys_document_set_are_counted_by_the_repository(
    tmp_path: Path,
) -> None:
    """Fails when a waiting row of a repository target's document set is grouped with the
    rows no target names, which no hold's waiting erasures would then count, or when the
    rows are grouped by address past the holds' targets."""
    ch = clickhouse_local.KeptCH(
        tmp_path, *(clickhouse_local.ddl(t) for t in ("legal_holds", "erasure_hold_waits"))
    )
    for rows in (_HOLDS, _ELSEWHERE[2], _WAITS):
        asyncio.run(ch.execute(rows))
    got = asyncio.run(store.waiting_erasure_counts(ORG, ["team"], scope=None, ch=ch))  # type: ignore[arg-type]
    assert sorted(got) == sorted(
        [
            ("team", ERASURE, "R-1", "", "", RID, 2, 2),
            ("team", ERASURE, "R-1", "", "", "", 1, 0),
            ("team", ERASURE, "R-1", "", "docs://u2", "", 1, 0),
            ("team", ERASURE, "R-1", "a", "", "", 1, 1),
        ]
    )


def _o(letter: str) -> str:
    """A made-up hash of an original."""
    return letter * 64


# In team, ana's documents: docs://old-held, whose first version is a row of an older
# month, and docs://held, both under H-1, and docs://free, written twice in one month.
# docs://theirs is another writer's. An original's letter: o and h the two versions of
# docs://old-held, k docs://held's, r and f the two versions of docs://free, t docs://theirs's.
_USERS_DOCUMENTS = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, version, superseded_at, ingested_at, user_id, blob_path)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://old-held', 'Old', 1, '2026-12-01 10:00:00', '2026-10-01 10:00:00',
   'ana', '{_o("o")}'),
  ('acme', 'team', 'docs://old-held', 'New', 2, NULL, '2026-12-01 10:00:00', 'ana', '{_o("h")}'),
  ('acme', 'team', 'docs://held', 'Held', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("k")}'),
  ('acme', 'team', 'docs://free', 'First', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("r")}'),
  ('acme', 'team', 'docs://free', 'Second', 2, NULL, '2026-12-02 10:00:00', 'ana', '{_o("f")}'),
  ('acme', 'team', 'docs://theirs', 'Theirs', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("t")}')
"""
# ana's upload record of each of her originals, and of one no document names (u).
_USERS_UPLOADS = "INSERT INTO loom.blob_uploads (org, namespace, sha256, user_id) VALUES " + (
    ", ".join(f"('acme', 'team', '{_o(letter)}', 'ana')" for letter in "ohkrfu")
)
_USERS_HOLD = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 1, '{state}', 'M',
        [('document', 'docs://old-held', ''), ('document', 'docs://held', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', {version})
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_erasure_reads_their_originals_no_held_version_names(tmp_path: Path) -> None:
    """Beside a hold a user's erasure keeps the originals every stored version of a held
    document names, an older month's among them, and erases the user's others in the
    namespace: one a version of an unheld document names, one whose version merged away,
    one no document names. A census of the user's scope counts the upload records of
    exactly those others. Once the hold is released a user's runner maps both originals
    of the held document to it."""
    from server.erasure.store import steps_held
    from server.erasure.store.predicates import ORG_UID

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    # A user's release runner reads the user's uploads and ingestion jobs too.
    kept_tables = ("legal_holds", "knowledge_mirrors", "blob_uploads")
    unstored_tables = ("knowledge_uploads", "knowledge_ingestions")
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, *kept_tables, *unstored_tables)),
    )
    for rows in (_USERS_DOCUMENTS, _USERS_UPLOADS, _USERS_HOLD.format(state="active", version=1)):
        asyncio.run(ch.execute(rows))

    def scope() -> Any:
        return asyncio.run(
            steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
        )

    def counted(*unpublished: tuple[str, str]) -> list[str]:
        """The user's upload records a census of their scope counts, by original, where
        the held heads not yet published name the originals `unpublished`: the term and
        the list `bind_held` gives the count of a user's upload records."""
        term, bound = ch_params.one_of(
            "(namespace, toString(sha256))",
            sorted(unpublished),
            "held_unpublished",
            of="Tuple(String, String)",
        )
        rows = asyncio.run(
            ch.query_all(
                f"SELECT toString(sha256) AS sha FROM loom.blob_uploads WHERE {ORG_UID}"
                + steps_held.held_exclusion(
                    "loom.blob_uploads", "user_id", ["team"], unpublished=term
                )
                + " ORDER BY sha",
                {**d.held_params(ORG, ["team"], owners={}), "uid": "ana", **bound},
            )
        )
        return [str(r["sha"]) for r in rows]

    kept = tuple(("team", _o(letter)) for letter in "hko")
    erasable = tuple(("team", _o(letter)) for letter in "fru")
    held = scope()
    assert held.erasable_blobs == erasable
    assert [held.keeps_object(*o) for o in (*kept, *erasable)] == [True] * 3 + [False] * 3
    assert counted() == [sha for _, sha in erasable]
    # An original only a held head not yet published names is kept, and not counted.
    assert counted(("team", _o("r")), ("other", _o("f"))) == [_o("f"), _o("u")]
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert _rows(ch) == 5  # the first version of docs://free merged away
    held = scope()
    assert held.erasable_blobs == erasable
    assert [held.keeps_object(*o) for o in (*kept, *erasable)] == [True] * 3 + [False] * 3
    assert counted() == [sha for _, sha in erasable]

    asyncio.run(ch.execute(_USERS_HOLD.format(state="released", version=2)))
    keys = asyncio.run(
        steps_held.release_keys(ORG, "team", ["docs://old-held"], user_id="ana", ch=ch)  # type: ignore[arg-type]
    )
    assert keys.originals == {
        ("team", _o("h")): ("docs://old-held",),
        ("team", _o("o")): ("docs://old-held",),
    }


# bo's documents that name ana as their protector: in team, under H-1, docs://held and
# docs://held-later, protected before and after the cut, and docs://held-erased, whose
# name is rewritten; docs://free, under no hold; and in open, which has no hold,
# docs://held.
_NAMING = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, version, ingested_at, user_id, protected_by, protected_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://held', 'Held', 1, '2026-12-01 10:00:00', 'bo',
   'human:ana', '2026-12-01 11:00:00'),
  ('acme', 'team', 'docs://held-later', 'Later', 1, '2026-12-01 10:00:00', 'bo',
   'human:ana', '2026-12-05 11:00:00'),
  ('acme', 'team', 'docs://held-erased', 'Erased', 1, '2026-12-01 10:00:00', 'bo',
   '<erased>', '2026-12-01 11:00:00'),
  ('acme', 'team', 'docs://free', 'Free', 1, '2026-12-01 10:00:00', 'bo',
   'human:ana', '2026-12-01 11:00:00'),
  ('acme', 'open', 'docs://held', 'Open', 1, '2026-12-01 10:00:00', 'bo',
   'human:ana', '2026-12-01 11:00:00')
"""
_NAMING_HOLD = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 1, 'active', 'M',
        [('document', 'docs://held', ''), ('document', 'docs://held-later', ''),
         ('document', 'docs://held-erased', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_the_held_documents_that_still_name_a_user_are_the_versions_the_count_leaves_out(
    tmp_path: Path,
) -> None:
    """The read a name rewrite keeps held heads by answers, of the held documents of the
    user's scope, those with a stored version that names the user with a name set before
    the bound, and no other: not one named since, and no address outside the ones it is
    given. A document whose name is rewritten holds no row of the user, and one no hold
    covers or of a namespace with no hold is no held document of the scope. The count of
    the versions naming the user before the bound leaves out the documents ClickHouse
    lists as held and those at the addresses it is given: here ClickHouse lists every
    held document, so the count reads the same versions with the read's answer and
    without it, and shares no document with it."""
    from datetime import datetime

    from server.erasure.store import steps_held
    from server.erasure.store import steps_living_documents as living

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, "legal_holds", "knowledge_mirrors", "blob_uploads")),
    )
    for rows in (_NAMING, _NAMING_HOLD):
        asyncio.run(ch.execute(rows))
    cut = datetime(2026, 12, 3)
    held = asyncio.run(
        steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    addresses = sorted((ns, uri) for ns, uri, _ in held.docs)
    assert addresses == [("team", "docs://held"), ("team", "docs://held-later")]
    named = asyncio.run(
        living.held_documents_naming_before(ORG, ["ana"], addresses, before=cut, ch=ch)  # type: ignore[arg-type]
    )
    assert named == {("team", "docs://held")}
    for kept in ((), named):
        counted = asyncio.run(
            living.count_document_people_before(ORG, ["ana"], verified_at=cut, kept=kept, ch=ch)  # type: ignore[arg-type]
        )
        assert counted == 2  # team's docs://free and open's docs://held


# bo's documents in team that name ana as their protector since before the cut. H-1 holds
# the source plans: ClickHouse stores docs://listed under the source's tag, and
# docs://owed under none, since the head that brought it under the source is committed in
# Postgres and not yet published. docs://free is under no hold.
_OWED_NAMING = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, ingested_at, user_id, protected_by,
   protected_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://listed', 'Listed', ['source:plans'], 1, '2026-12-01 10:00:00',
   'bo', 'human:ana', '2026-12-01 11:00:00'),
  ('acme', 'team', 'docs://owed', 'Owed', [], 1, '2026-12-01 10:00:00',
   'bo', 'human:ana', '2026-12-01 11:00:00'),
  ('acme', 'team', 'docs://free', 'Free', [], 1, '2026-12-01 10:00:00',
   'bo', 'human:ana', '2026-12-01 11:00:00')
"""
_SOURCE_HOLD = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 1, 'active', 'M', [('source', 'plans', 'id-plans')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_name_rewrite_keeps_a_document_held_through_an_unpublished_head_that_still_names_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document held only through a head committed in Postgres and not yet published,
    with a stored ClickHouse version that names the user before the bound and no wait
    row, is in the filter by address of the re-verify and of the replay after a Postgres
    restore, beside the held document ClickHouse lists: the Postgres rewrite leaves out
    both, as ClickHouse's side of the rewrite does. A document no hold covers is in
    neither filter. The re-verify's count of ClickHouse's versions leaves out both held
    documents and reads the one no hold covers, and its run with `resume` rewrites that
    one and counts nothing left. The holds, the held scope, the wait rows and the named
    versions are read from ClickHouse; the heads and upload records Postgres holds are
    stand-ins."""
    from datetime import datetime

    from server.cli import hygiene
    from server.core import pg
    from server.erasure.app import replay, saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import hold_waits, steps_held, steps_pg
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_living_documents as living

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    kept_tables = ("legal_holds", "knowledge_mirrors", "blob_uploads", "erasure_hold_waits")
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, *kept_tables)),
    )
    for rows in (_OWED_NAMING, _SOURCE_HOLD):
        asyncio.run(ch.execute(rows))
    cut = datetime(2026, 12, 3)
    filters: list[DocFilter | None] = []

    async def no_mirror(_sql: str, *_args: Any) -> list[dict[str, Any]]:
        return []

    async def owed_heads(org: str, namespaces: Any, tags: Any, *_a: Any, **_k: Any) -> Any:
        # A user's scope reads the held namespace's derived shadow too.
        assert (org, list(namespaces), list(tags)) == (ORG, ["team", SHADOW], ["source:plans"])
        head = {"namespace": "team", "source_uri": "docs://owed", "tags": ["source:plans"]}
        named = {"mine": True, "theirs": False}  # bo's head names the user
        return [{**head, "blob_path": "", "artifact_sha256": "", **named}]

    async def no_upload_record(*_a: Any, **_k: Any) -> list[tuple[str, str]]:
        return []

    async def counted(org: str, spellings: Any, *, before: datetime) -> int:
        filters.append(erasure_mutations.current_doc_filter())
        return 0

    async def rewritten(org: str, spellings: Any, *, before: datetime) -> Any:
        filters.append(erasure_mutations.current_doc_filter())
        return steps_pg.ScrubbedHeads(0, [])

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", no_mirror)
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", owed_heads)
    monkeypatch.setattr(steps_pg, "uploaded_by", no_upload_record)
    monkeypatch.setattr(steps_pg, "count_pg_document_people", counted)
    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", rewritten)
    monkeypatch.setattr(replay, "folded_spellings", spellings)
    for module in (steps_held, hold_waits, living):
        monkeypatch.setattr(module, "_default_client", lambda: ch)

    row = {"org": ORG, "id": ERASURE}
    left = asyncio.run(
        hygiene._document_people_left(ch, row, "user_id", "ana", ["ana"], cut, resume=False)
    )
    assert left == 1  # docs://free alone: the count leaves out what the rewrite keeps
    asyncio.run(replay._scrub_restored_names(ORG, "ana", erasure_id=ERASURE, before=cut))
    assert len(filters) == 2
    for f in filters:
        assert f is not None and f.by_address and f.namespaces == ("team", SHADOW)
        assert sorted(f.docs) == [("team", "docs://listed"), ("team", "docs://owed")]

    def counted_versions(kept: Any) -> int:
        return asyncio.run(
            living.count_document_people_before(ORG, ["ana"], verified_at=cut, kept=kept, ch=ch)  # type: ignore[arg-type]
        )

    # The hold condition leaves out docs://listed alone; the filter's addresses take off
    # docs://owed, and an address the count did not read takes off nothing.
    assert counted_versions(()) == 2
    assert counted_versions([("team", "docs://listed")]) == 2
    assert filters[0] is not None and counted_versions(filters[0].docs) == 1

    async def no_copy(_org: str, _user: str) -> int:
        return 0

    async def no_directory(_org: str, _user: str) -> list[str]:
        raise AssertionError("the command hands its own spellings to both rewrites")

    monkeypatch.setattr(saga_steps, "folded_spellings", no_directory)
    monkeypatch.setattr(saga_steps, "forget_copy_by_user", no_copy)
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: ch)
    left = asyncio.run(
        hygiene._document_people_left(ch, row, "user_id", "ana", ["ana"], cut, resume=True)
    )
    assert left == 0  # the rewrite reached docs://free, and the count reads nothing else
    names = asyncio.run(
        ch.query_all("SELECT source_uri, protected_by FROM loom.documents ORDER BY source_uri")
    )
    assert {r["source_uri"]: r["protected_by"] for r in names} == {
        "docs://free": "<erased>",
        "docs://listed": "human:ana",
        "docs://owed": "human:ana",
    }


# A change to team's holds while a name rewrite runs: H-1 released, or H-2 placed on
# docs://late.
_HOLD_ROW = (
    "INSERT INTO loom.legal_holds "
    "(org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version) "
    "VALUES ('acme', 'team', {no}, '{state}', 'M', [{target}], 'human:ana@acme.com', "
    "'2026-12-03 09:30:00', {version})"
)
_HOLD_CHANGES = {
    "released": _HOLD_ROW.format(
        no=1, state="released", target="('source', 'plans', 'id-plans')", version=2
    ),
    "placed": _HOLD_ROW.format(
        no=2, state="active", target="('document', 'docs://late', '')", version=1
    ),
}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
@pytest.mark.parametrize("change", ["released", "placed"])
def test_the_reverify_name_rewrite_runs_in_both_stores_beside_one_read_of_the_held_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    """`loom erasure-re-verify --completed-since` with `resume` rewrites a user's name
    on other writers' documents in the Postgres heads and then on ClickHouse's versions
    beside one read of the user's held documents, made before the first of the two.
    Here the held documents fit one filter, and a hold released or placed between the
    two rewrites changes neither: the document the read holds keeps the name in both
    stores, the two it does not hold read `<erased>` in both, and the recount finds none
    left. The holds, the held scope, the named versions and ClickHouse's rewrite run on
    ClickHouse; the heads are a stand-in that leaves out the addresses of the filter it
    runs under."""
    from datetime import datetime

    from server.cli import hygiene
    from server.core import pg
    from server.erasure.app import saga_steps
    from server.erasure.store import hold_waits, steps_held, steps_pg
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_living_documents as living

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    kept_tables = ("legal_holds", "knowledge_mirrors", "blob_uploads", "erasure_hold_waits")
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, *kept_tables)),
    )
    # The rows of `_OWED_NAMING` with docs://late at its second address: H-1 holds
    # docs://listed alone, and every head names the user as ClickHouse's version does.
    for rows in (_OWED_NAMING.replace("docs://owed", "docs://late"), _SOURCE_HOLD):
        asyncio.run(ch.execute(rows))
    heads = dict.fromkeys(("docs://listed", "docs://late", "docs://free"), "human:ana")

    def reached() -> list[str]:
        f = erasure_mutations.current_doc_filter()
        kept = {uri for _ns, uri in f.docs} if f is not None else set()
        return [uri for uri, name in heads.items() if name == "human:ana" and uri not in kept]

    async def counted(org: str, spellings: Any, *, before: datetime) -> int:
        return len(reached())

    async def rewritten(org: str, spellings: Any, *, before: datetime) -> Any:
        uris = reached()
        heads.update(dict.fromkeys(uris, "<erased>"))
        await ch.execute(_HOLD_CHANGES[change])
        return steps_pg.ScrubbedHeads(len(uris), [("team", uri) for uri in uris])

    async def nothing(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_copy(_org: str, _user: str) -> int:
        return 0

    async def no_directory(_org: str, _user: str) -> list[str]:
        raise AssertionError("the command hands its own spellings to both rewrites")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", nothing)
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", nothing)
    monkeypatch.setattr(steps_pg, "uploaded_by", nothing)
    monkeypatch.setattr(steps_pg, "count_pg_document_people", counted)
    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", rewritten)
    monkeypatch.setattr(saga_steps, "forget_copy_by_user", no_copy)
    # The directory is not read: the command hands the held scope and its own spellings
    # to `held_by_address` and to `beside_holds`.
    monkeypatch.setattr(saga_steps, "folded_spellings", no_directory)
    for module in (steps_held, hold_waits, living, erasure_mutations):
        monkeypatch.setattr(module, "_default_client", lambda: ch)

    row = {"org": ORG, "id": ERASURE}
    cut = datetime(2026, 12, 3)
    left = asyncio.run(
        hygiene._document_people_left(ch, row, "user_id", "ana", ["ana"], cut, resume=True)
    )
    names = asyncio.run(ch.query_all("SELECT source_uri, protected_by FROM loom.documents"))
    assert {r["source_uri"]: r["protected_by"] for r in names} == heads
    assert heads == {
        "docs://listed": "human:ana",
        "docs://late": "<erased>",
        "docs://free": "<erased>",
    }
    assert left == 0
    assert "documents naming the user before the census: rewrote 4; left 0" in (
        capsys.readouterr().out
    )


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_namespace_erasure_keeps_the_records_of_an_original_a_held_head_names(
    tmp_path: Path,
) -> None:
    """No bytes row is stored for any original here. Beside a hold a namespace's erasure
    takes, in the held namespace, the upload records of the originals only erasable
    heads name, and its census counts those alone: the record of an original a held head
    names stays and is not counted, and so does one no head names. The walk of the
    namespace's catalog under the Postgres authority asks which of a page's hashes a
    held head names: the two the held heads name, and not the one an older version of a
    held document names."""
    from server.erasure.store import steps_held

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, "legal_holds", "knowledge_mirrors", "blob_uploads")),
    )
    for rows in (_USERS_DOCUMENTS, _USERS_UPLOADS, _USERS_HOLD.format(state="active", version=1)):
        asyncio.run(ch.execute(rows))
    in_team = "org = {org:String} AND namespace = 'team'"
    params = d.held_params(ORG, ["team"], owners={})

    def records(condition: str, bound: dict[str, Any]) -> list[str]:
        sql = f"SELECT toString(sha256) AS sha FROM loom.blob_uploads WHERE {in_team}{condition}"
        rows = asyncio.run(ch.query_all(sql + " ORDER BY sha", {**params, **bound}))
        return [str(r["sha"]) for r in rows]

    held = asyncio.run(steps_held.held_scope(ORG, "namespace", "team", ch=ch))  # type: ignore[arg-type]
    assert held.erasable_blobs == (("team", _o("f")), ("team", _o("t")))
    exclude = steps_held.exclusion(held)
    assert exclude is not None
    assert records(*exclude.predicate("blob")) == [_o("f")]
    counted = steps_held.held_exclusion("loom.blob_uploads", "namespace", ["team"])
    assert records(counted, {}) == [_o("f")]

    holds = asyncio.run(steps_held.namespace_holds(ORG, "team", ch=ch))  # type: ignore[arg-type]
    page = [_o(letter) for letter in "fhkortu"]
    kept = asyncio.run(steps_held.held_originals_among(ORG, "team", page, holds, ch=ch))  # type: ignore[arg-type]
    assert kept == {_o("h"), _o("k")}


# In team, where H-1 holds the source plans. ana wrote the only version ClickHouse stores
# at docs://owed-own and at docs://owed-theirs, each under no source tag: the head that
# brings each under the source is committed in Postgres and not yet published, hers at
# the first and bo's, which names nobody, at the second. docs://listed holds her first
# version, a row of an older month, and bo's second under the source's tag. docs://free
# is under no hold. An original's letter: m and t the versions stored at the two owed
# addresses, n and z the heads owed there, l and k the two versions of docs://listed, f
# docs://free's.
_OWED_COLUMNS = (
    "(org, namespace, source_uri, title, tags, version, superseded_at, ingested_at, user_id, "
    "blob_path)"
)
_OWED_DOCUMENTS = f"""
INSERT INTO loom.documents {_OWED_COLUMNS} SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://owed-own', 'Own', [], 1, NULL, '2026-12-01 10:00:00', 'ana',
   '{_o("m")}'),
  ('acme', 'team', 'docs://owed-theirs', 'Theirs', [], 1, NULL, '2026-12-01 10:00:00', 'ana',
   '{_o("t")}'),
  ('acme', 'team', 'docs://listed', 'Old', [], 1, '2026-12-01 10:00:00', '2026-10-01 10:00:00',
   'ana', '{_o("l")}'),
  ('acme', 'team', 'docs://listed', 'New', ['source:plans'], 2, NULL, '2026-12-01 10:00:00',
   'bo', '{_o("k")}'),
  ('acme', 'team', 'docs://free', 'Free', [], 1, NULL, '2026-12-01 10:00:00', 'ana',
   '{_o("f")}')
"""
# The two heads as the rows their deliveries publish.
_OWED_PUBLISHED = f"""
INSERT INTO loom.documents {_OWED_COLUMNS} SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://owed-own', 'Own', ['source:plans'], 2, NULL, '2026-12-02 10:00:00',
   'ana', '{_o("n")}'),
  ('acme', 'team', 'docs://owed-theirs', 'Theirs', ['source:plans'], 2, NULL,
   '2026-12-02 10:00:00', 'bo', '{_o("z")}')
"""
# ana's version at docs://owed-later, whose head the read answers as none of her scope's
# and no other writer's: what a replay's bound makes of a head its erasure did not cover.
_OWED_LATER = f"""
INSERT INTO loom.documents {_OWED_COLUMNS} SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://owed-later', 'Later', [], 1, NULL, '2026-12-01 10:00:00', 'ana',
   '{_o("v")}')
"""
# ana's upload records, which under the Postgres authority are Postgres rows too.
_OWED_UPLOADED = [("team", _o(letter)) for letter in "mtlf"]
_OWED_UPLOADS = "INSERT INTO loom.blob_uploads (org, namespace, sha256, user_id) VALUES " + (
    ", ".join(f"('acme', 'team', '{sha}', 'ana')" for _, sha in _OWED_UPLOADED)
)
_OWED_ADDRESSES = [("team", f"docs://{name}") for name in ("listed", "owed-own", "owed-theirs")]


def _owed_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[clickhouse_local.KeptCH, dict[str, Any]]:
    """The rows above in a local ClickHouse, under a Postgres authority whose heads and
    upload records are stand-ins: the client, and what the stand-in of the owed heads
    answers by, `published` (no head is owed) and `later` (the head at
    docs://owed-later is owed too, under a bound). A session outside the pool
    (`pg.dedicated`) is a stand-in whose reads answer no row, and `sessions` keeps, for
    each read, the keywords its session was opened with and what the read binds: the
    read of the heads an erasure covered runs as written on one."""
    from server.core import pg
    from server.erasure.store import hold_waits, steps_held, steps_pg

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    kept_tables = ("legal_holds", "knowledge_mirrors", "blob_uploads", "erasure_hold_waits")
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        # A census reads the memories that name its user from their versions: none here.
        *map(clickhouse_local.ddl, (*tables, *kept_tables, "memory_versions")),
    )
    for rows in (_OWED_DOCUMENTS, _OWED_UPLOADS, _SOURCE_HOLD):
        asyncio.run(ch.execute(rows))
    state: dict[str, Any] = {"published": False, "later": False, "sessions": []}

    async def no_mirror(_sql: str, *_args: Any) -> list[dict[str, Any]]:
        return []

    async def owed_heads(
        org: str, namespaces: Any, tags: Any, *_a: Any, spellings: Any = (), before: Any = None
    ) -> list[dict[str, Any]]:
        # A user's scope reads the held namespace's derived shadow too.
        assert (org, set(namespaces) - {SHADOW}, list(tags)) == (ORG, {"team"}, ["source:plans"])
        if state["published"]:
            return []
        head = {"namespace": "team", "tags": ["source:plans"], "artifact_sha256": ""}
        own = {**head, "source_uri": "docs://owed-own", "blob_path": _o("n")}
        other = {**head, "source_uri": "docs://owed-theirs", "blob_path": _o("z")}
        user = bool(spellings)
        heads = [
            {**own, "mine": True, "theirs": False},
            {**other, "mine": not user, "theirs": user, "users_delivery": False},
        ]
        if state["later"]:
            assert before is not None
            later = {**head, "source_uri": "docs://owed-later", "blob_path": _o("w")}
            heads.append({**later, "mine": False, "theirs": False})
        return heads

    async def uploaded_by(org: str, user_id: str, **_k: Any) -> list[tuple[str, str]]:
        return list(_OWED_UPLOADED) if (org, user_id) == (ORG, "ana") else []

    @contextlib.asynccontextmanager
    async def session(**opened: Any) -> AsyncIterator[Any]:
        async def fetch(_sql: str, *bound: Any) -> list[dict[str, Any]]:
            state["sessions"].append((opened, bound))
            return []

        yield SimpleNamespace(fetch=fetch)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", no_mirror)
    monkeypatch.setattr(pg, "dedicated", session)
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", owed_heads)
    monkeypatch.setattr(steps_pg, "uploaded_by", uploaded_by)
    for module in (steps_held, hold_waits, store):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    return ch, state


def _team(*letters: str) -> tuple[tuple[str, str], ...]:
    return tuple(("team", _o(letter)) for letter in letters)


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_erasure_keeps_what_the_address_of_an_unpublished_held_head_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beside a hold on a source, two documents of the namespace are held only through a
    head committed in Postgres and not yet published: one the user wrote, one another
    writer wrote that names nobody. ClickHouse stores the user's version at each address.
    Both are held documents of the user's scope beside the one ClickHouse lists. The
    originals those stored versions name are kept: the user's upload records of them are
    among the held uploads, the only erasable original is the one of the document no hold
    covers, the step's filter leaves the user's rows at both addresses out and its own
    read of the user's originals answers that one alone, the census's held addresses
    answer the three documents and the same held uploads, and the list a count of the
    user's upload records binds holds the originals of the stored versions with those of
    the two heads. Once both heads are published rows and none is owed, every value
    reads the same and that list is empty."""
    from server.erasure.store import mutations as erasure_mutations
    from server.erasure.store import steps_held, steps_memory

    ch, state = _owed_world(tmp_path, monkeypatch)

    def observe() -> dict[str, Any]:
        held = asyncio.run(
            steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
        )
        exclude = steps_held.exclusion(held)
        assert exclude is not None
        of_documents, bound = exclude.predicate("doc")
        reached = asyncio.run(
            ch.query_all(
                "SELECT source_uri FROM loom.documents WHERE org = {org:String} "
                f"AND user_id = {{uid:String}}{of_documents} ORDER BY source_uri",
                {"org": ORG, "uid": "ana", **bound},
            )
        )
        with erasure_mutations.doc_filter_scope(exclude):
            own, bound = steps_memory._users_own_originals(list(_OWED_UPLOADED))
        erased = asyncio.run(ch.query_all(own, {"org": ORG, "uid": "ana", **bound}))
        addresses = asyncio.run(
            steps_held.held_addresses(ORG, "user_id", "ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
        )
        counted: dict[str, Any] = {}
        asyncio.run(steps_held.bind_held(counted, ORG, "user_id", "ana", uploads=True, ch=ch))  # type: ignore[arg-type]
        return {
            "docs": sorted(held.docs),
            "erasable_blobs": held.erasable_blobs,
            "held_uploads": held.held_uploads,
            "reached": [r["source_uri"] for r in reached],
            "erased": sorted((r["namespace"], r["sha"]) for r in erased),
            "held_addresses": addresses,
            "bound": tuple(map(tuple, counted["held_unpublished"])),
        }

    kept = {
        "docs": [(ns, uri, "plans") for ns, uri in _OWED_ADDRESSES],
        "erasable_blobs": _team("f"),
        "held_uploads": _team("l", "m", "t"),
        "reached": ["docs://free"],
        "erased": list(_team("f")),
        "held_addresses": (["team", SHADOW], _OWED_ADDRESSES, list(_team("l", "m", "t"))),
    }
    assert observe() == {**kept, "bound": _team("m", "n", "t", "z")}
    asyncio.run(ch.execute(_OWED_PUBLISHED))
    state["published"] = True
    assert observe() == {**kept, "bound": ()}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_namespace_erasure_keeps_the_original_of_the_head_stored_at_an_unpublished_held_heads_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beside a hold on a source, a namespace's erasure keeps the originals the heads
    ClickHouse stores name at the addresses of the two documents held only through a
    head committed in Postgres and not yet published: its only erasable original is the
    one of the document no hold covers, the upload record of that one is the only record
    its filter reaches, and the bucket objects of the two stay. Once both heads are
    published rows and none is owed, every value reads the same."""
    from server.erasure.store import steps_held

    ch, state = _owed_world(tmp_path, monkeypatch)

    def observe() -> dict[str, Any]:
        held = asyncio.run(steps_held.held_scope(ORG, "namespace", "team", ch=ch))  # type: ignore[arg-type]
        exclude = steps_held.exclusion(held)
        assert exclude is not None
        of_originals, bound = exclude.predicate("blob")
        records = asyncio.run(
            ch.query_all(
                "SELECT toString(sha256) AS sha FROM loom.blob_uploads WHERE org = {org:String} "
                f"AND namespace = 'team'{of_originals} ORDER BY sha",
                {"org": ORG, **bound},
            )
        )
        return {
            "docs": sorted(held.docs),
            "erasable_blobs": held.erasable_blobs,
            "records": [r["sha"] for r in records],
            "kept_objects": [held.keeps_object("team", _o(letter)) for letter in "mt"],
        }

    kept = {
        "docs": [(ns, uri, "plans") for ns, uri in _OWED_ADDRESSES],
        "erasable_blobs": _team("f"),
        "records": [_o("f")],
        "kept_objects": [True, True],
    }
    assert observe() == kept
    asyncio.run(ch.execute(_OWED_PUBLISHED))
    state["published"] = True
    assert observe() == kept


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_erasure_records_a_wait_for_another_writers_unpublished_held_head_at_their_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of the held documents of a user's erasure writes a `waiting` row, with
    the source's name, for each document held only through a head committed in Postgres
    and not yet published at whose address ClickHouse stores a row of the user's: the
    one the user wrote and the one another writer wrote that names nobody. With a
    replay's bound it writes the same rows. A third such head, which the bounded read
    answers as none of the scope's and no other writer's, gets no row, and the original
    the version stored at its address names is not erasable. The record with no bound
    reads no covered head. Under the bound it reads them once, on a long session opened
    with no statement budget, binding the bound and the time the holds count from as
    UTC."""
    from datetime import UTC, datetime, timedelta

    from server.erasure.app import saga_steps
    from server.erasure.store import steps_held

    ch, state = _owed_world(tmp_path, monkeypatch)

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)

    def recorded(erasure_id: str) -> set[tuple[str, str, str]]:
        rows = asyncio.run(
            ch.query_all(
                "SELECT source_uri, source_name, state FROM loom.erasure_hold_waits FINAL "
                "WHERE org = {org:String} AND erasure_id = {eid:UUID}",
                {"org": ORG, "eid": erasure_id},
            )
        )
        return {(r["source_uri"], r["source_name"], r["state"]) for r in rows}

    waiting = {(uri, "plans", "waiting") for _, uri in _OWED_ADDRESSES}
    record = saga_steps.record_held_waits(ORG, "user_id", "ana", erasure_id=ERASURE, reference="")
    written = asyncio.run(record)
    assert written == 3 and recorded(ERASURE) == waiting
    assert state["sessions"] == []

    asyncio.run(ch.execute(_OWED_LATER))
    state["later"] = True
    replayed, bound = ERASURE[:-1] + "2", datetime(2026, 12, 3)
    written = asyncio.run(
        saga_steps.record_held_waits(
            ORG,
            "user_id",
            "ana",
            erasure_id=replayed,
            reference="",
            before=bound,
            in_force_from=bound - timedelta(minutes=1),
        )
    )
    assert written == 3 and recorded(replayed) == waiting
    aware = bound.replace(tzinfo=UTC)  # an aware time equals no naive one
    assert state["sessions"] == [
        ({"session_class": "long"}, (ORG, "ana", aware, aware - timedelta(minutes=1)))
    ]
    held = asyncio.run(
        steps_held.held_scope(
            ORG,
            "user_id",
            "ana",
            user_id="ana",
            spellings=["ana"],
            before=bound,
            ch=ch,  # type: ignore[arg-type]
        )
    )
    assert sorted((ns, uri) for ns, uri, _ in held.docs) == _OWED_ADDRESSES
    assert held.erasable_blobs == _team("f")


@pytest.mark.legal_holds  # the erasure's and the store's own hold reads
def test_a_hold_names_a_users_erasure_that_waits_on_it_by_its_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of the held documents of a user's erasure writes, on each wait row,
    the reference the erasure was requested with, and the hold that keeps the documents
    names the erasure by it: among its waiting erasures, among the erasures its release
    lets finish and as a document's waiting erasure."""
    from datetime import datetime

    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga, saga_steps
    from server.erasure.store import hold_waits
    from server.knowledge.api.models_legal_holds import WaitingErasure
    from server.knowledge.app import legal_holds

    _owed_world(tmp_path, monkeypatch)

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    request = ErasureRequestInput(
        org=ORG,
        scope_type="user_id",
        scope_value="ana",
        requester="ops",
        reference="req-made-up-1",
    )
    ledger_row = saga.request_row_template(
        erasure_id=ERASURE,
        input=request,
        actor="ops",
        requested_at=datetime(2026, 12, 3),
        attempts=1,
        reference=request.reference,
        detail="",
    )
    assert asyncio.run(saga._record_waits(ORG, "user_id", "ana", ledger_row)) == 3

    uris = [uri for _, uri in _OWED_ADDRESSES]
    stored = asyncio.run(hold_waits.stored_rows(ORG, "team", ERASURE, uris))
    assert sorted(stored) == uris
    row = stored["docs://listed"]
    assert row.pop("created_at") and int(row.pop("version")) > 0
    assert row == {
        "org": ORG,
        "namespace": "team",
        "erasure_id": ERASURE,
        "source_uri": "docs://listed",
        "source_name": "plans",
        "agent": "-",
        "user_id": "ana",
        "session_id": "-",
        "scope_type": "user_id",
        "reference": "req-made-up-1",
        "hold_ids": [1],
        "turns": 0,
        "suppression_entry": "",
        "decision_keys": [],
        "state": "waiting",
        "finished_at": None,
    }
    assert {r["reference"] for r in stored.values()} == {"req-made-up-1"}

    (hold,) = asyncio.run(legal_holds._active_holds(ORG, "team"))
    waiting = WaitingErasure(erasure_id=ERASURE, reference="req-made-up-1", documents=3, turns=0)
    assert asyncio.run(legal_holds.waiting_by_hold(ORG, [hold], None)) == {("team", 1): [waiting]}
    # A release of the hold: the erasure it lets finish, by its id, reference and documents.
    gone = [target_key(t) for t in hold.targets]
    ((eid, reference, documents, _),) = asyncio.run(
        store.would_run_erasures(ORG, "team", 1, gone, scope=None)
    )
    assert (eid, reference, documents) == (ERASURE, "req-made-up-1", 3)
    assert asyncio.run(store.waiting_erasure_of(ORG, ["team"], ["docs://listed"])) == {
        "docs://listed": "req-made-up-1"
    }


class _CensusCounts:
    """The client of a census whose reads of the holds run on the local ClickHouse and
    whose counts are kept as sent, each answering zero."""

    def __init__(self, ch: clickhouse_local.KeptCH) -> None:
        self.ch = ch
        self.counts: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return await self.ch.query_all(sql, params)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.counts.append((sql, dict(params or {})))
        return {"n": 0}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_census_counts_a_users_rows_at_the_address_of_an_unpublished_held_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The census count of a user's document rows leaves out the documents ClickHouse
    lists as held. While a head committed in Postgres and not yet published is what
    holds a document, the count reads the user's rows at its address with the one of
    the document no hold covers; once the heads are published rows it reads that one
    alone. The count is the statement the census sends for `loom.documents`, with what
    it binds, read here as the rows it counts."""
    from server.erasure.store import census

    ch, state = _owed_world(tmp_path, monkeypatch)
    counts_documents = "SELECT count() AS n FROM loom.documents WHERE "

    def counted() -> list[str]:
        sent = _CensusCounts(ch)
        asyncio.run(
            census.table_residue(ORG, "user_id", "ana", contact_keys=[], spellings=["ana"], ch=sent)
        )  # type: ignore[arg-type]
        [(count, bound)] = [c for c in sent.counts if c[0].startswith(counts_documents)]
        rows = count.replace("SELECT count() AS n", "SELECT source_uri", 1)
        listed = asyncio.run(ch.query_all(rows + " ORDER BY source_uri", bound))
        return [str(r["source_uri"]) for r in listed]

    assert counted() == ["docs://free", "docs://owed-own", "docs://owed-theirs"]
    asyncio.run(ch.execute(_OWED_PUBLISHED))
    state["published"] = True
    assert counted() == ["docs://free"]


# In the same namespace, a document no hold covers whose head names the bytes that the
# version stored at docs://owed-own names.
_OWED_SHARED = f"""
INSERT INTO loom.documents {_OWED_COLUMNS} SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://free-copy', 'Copy', [], 1, NULL, '2026-12-01 10:00:00', 'ana',
   '{_o("m")}')
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_namespace_erasure_keeps_a_stored_heads_original_that_an_erasable_head_also_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document no hold covers names, at its head, the bytes that the head ClickHouse
    stores at the address of a document held only through a head committed in Postgres
    and not yet published names. While that head is not published a namespace's erasure
    keeps the original: it is not among the erasable originals, the filter reaches no
    upload record of it, and its bucket object stays."""
    from server.erasure.store import steps_held

    ch, _ = _owed_world(tmp_path, monkeypatch)
    asyncio.run(ch.execute(_OWED_SHARED))
    # The heads of the documents ClickHouse does not list as held that name those bytes:
    # the one stored at the held address, and the one of the document no hold covers.
    naming = asyncio.run(
        ch.query_all(
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace IN {held_ns:Array(String)} AND blob_path = {sha:String} "
            f"AND (namespace, source_uri) NOT IN ({d.HELD_DOCUMENTS_SQL}) ORDER BY source_uri",
            {**d.held_params(ORG, ["team"], owners={}), "sha": _o("m")},
        )
    )
    assert [r["source_uri"] for r in naming] == ["docs://free-copy", "docs://owed-own"]

    held = asyncio.run(steps_held.held_scope(ORG, "namespace", "team", ch=ch))  # type: ignore[arg-type]
    assert held.erasable_blobs == _team("f")
    assert held.keeps_object("team", _o("m"))
    exclude = steps_held.exclusion(held)
    assert exclude is not None
    of_originals, bound = exclude.predicate("blob")
    records = asyncio.run(
        ch.query_all(
            "SELECT toString(sha256) AS sha FROM loom.blob_uploads WHERE org = {org:String} "
            f"AND namespace = 'team'{of_originals} ORDER BY sha",
            {"org": ORG, **bound},
        )
    )
    assert [r["sha"] for r in records] == [_o("f")]


# The chunk rows of the two versions of docs://listed and of the one of docs://free.
_COVERED_CHUNKS = """
INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, source_uri) VALUES
  ('acme', 'team', '', 101, 0, 'docs://listed'),
  ('acme', 'team', '', 102, 0, 'docs://listed'),
  ('acme', 'team', '', 103, 0, 'docs://free')
"""
# The head Postgres holds at docs://listed, as the read of the covered heads answers it.
_COVERED = ("team", "docs://listed", "plans", _o("k"), "")


# A second namespace under a hold of its own, which stays active: ana's document of
# the source it covers, with its original and its chunk row.
_COVERED_ELSEWHERE = (
    f"""
INSERT INTO loom.documents {_OWED_COLUMNS} SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'legal', 'docs://held', 'Held', ['source:cases'], 1, NULL, '2026-12-01 10:00:00',
   'ana', '{_o("h")}')
""",
    """
INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, source_uri) VALUES
  ('acme', 'legal', '', 104, 0, 'docs://held')
""",
    """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'legal', 1, 'active', 'M', [('source', 'cases', 'id-cases')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
""",
)
_ELSEWHERE_RELEASED = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'legal', 1, 'released', 'M', [('source', 'cases', 'id-cases')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 2)
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
def test_a_head_handed_in_as_covered_is_a_held_document_of_the_scope_with_no_active_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """A held scope, a user's or one of two namespaces, is handed one head as `covered`,
    at an address ClickHouse lists in two versions, beside a second namespace whose own
    hold stays active. Under an active hold that lists the same address the scope holds
    the document once. With no active hold on its namespace the address is a held
    document of the scope all the same, beside the one the second namespace's hold
    keeps: both namespaces are held ones, the document has its key and the chunk
    versions stored there, the original the head names and the one the older version
    stored there names are kept, as the second namespace's is, and the erasable
    originals are the other ones of the head's namespace. With no head handed in the
    scope holds the second namespace alone, and once that hold is released too, the
    head's namespace alone with the head handed in and nothing without it."""
    from server.erasure.domain.held_scope import HeldScope
    from server.erasure.store import steps_held, steps_pg

    async def none_owed(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []  # the scope's only heads are handed in

    async def uploaded_by(org: str, user_id: str, *, namespaces: Any) -> list[tuple[str, str]]:
        # ana's upload records of the namespaces asked, as the statement cuts them.
        assert (org, user_id) == (ORG, "ana")
        return [(ns, sha) for ns, sha in _OWED_UPLOADED if ns in namespaces]

    ch, _ = _owed_world(tmp_path, monkeypatch)
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", none_owed)
    monkeypatch.setattr(steps_pg, "uploaded_by", uploaded_by)
    for rows in (_COVERED_CHUNKS, *_COVERED_ELSEWHERE):
        asyncio.run(ch.execute(rows))
    keys = asyncio.run(
        ch.query_all(
            "SELECT cityHash64('team', 'docs://listed') AS listed, "
            "cityHash64('legal', 'docs://held') AS held"
        )
    )[0]
    user = scope_type == "user_id"

    def named(*held: str) -> tuple[str, ...]:
        """The held namespaces of the scope: a user's reaches each one's derived shadow."""
        return tuple(sorted({*held, *(f"{ns}~derived" for ns in held)})) if user else held

    def paired(*held: str) -> tuple[tuple[str, str], ...]:
        """Each such shadow with the namespace whose holds it reads."""
        return tuple((f"{ns}~derived", ns) for ns in held) if user else ()

    def scope(*covered: tuple[str, str, str, str, str]) -> HeldScope:
        return asyncio.run(
            steps_held.held_scope(
                ORG,
                scope_type,
                "ana" if user else ["legal", "team"],
                user_id="ana" if user else "",
                spellings=["ana"] if user else (),
                covered=covered,
                ch=ch,  # type: ignore[arg-type]
            )
        )

    def read(*covered: tuple[str, str, str, str, str]) -> dict[str, Any]:
        held = scope(*covered)
        return {
            "namespaces": held.namespaces,
            "docs": sorted(held.docs),
            "doc_keys": held.doc_keys,
            "version_ids": held.version_ids,
            "held_uploads": held.held_uploads,
            "erasable_blobs": held.erasable_blobs,
            "kept_objects": [held.keeps_object("legal", _o("h"))]
            + [held.keeps_object("team", _o(letter)) for letter in "klf"],
        }

    uploads = _team("l") if user else ()  # a namespace's scope binds no upload record
    both = {
        "namespaces": named("legal", "team"),
        "docs": [("legal", "docs://held", "cases"), ("team", "docs://listed", "plans")],
        "doc_keys": tuple(sorted((int(keys["listed"]), int(keys["held"])))),
        "version_ids": (101, 102, 104),
        "held_uploads": uploads,
        "erasable_blobs": _team("f", "m", "t"),
        "kept_objects": [True, True, True, False],
    }
    assert read(_COVERED) == both  # the hold on the source lists the address too
    asyncio.run(ch.execute(_HOLD_CHANGES["released"]))
    # The head handed in holds its namespace alone: no hold of it reaches its shadow.
    assert read(_COVERED) == {**both, "namespaces": (*named("legal"), "team")}
    assert scope() == HeldScope(
        namespaces=named("legal"),
        mirrors=paired("legal"),
        docs=(("legal", "docs://held", "cases"),),
        doc_keys=(int(keys["held"]),),
        version_ids=(104,),
    )

    asyncio.run(ch.execute(_ELSEWHERE_RELEASED))
    kept = HeldScope(
        namespaces=("team",),
        docs=(("team", "docs://listed", "plans"),),
        doc_keys=(int(keys["listed"]),),
        version_ids=(101, 102),
        held_uploads=uploads,
        erasable_blobs=_team("f", "m", "t"),
    )
    assert scope(_COVERED) == kept
    assert not kept.keeps_object("team", _o("f"))
    assert all(kept.keeps_object("team", _o(letter)) for letter in "kl")
    assert scope() == HeldScope(namespaces=())


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_head_owed_under_an_active_hold_and_handed_in_as_covered_is_one_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head the user wrote is owed to ClickHouse under an active hold and is also
    handed to the user's held scope as `covered`: the scope holds its address once, and
    reads as it does with no head handed in."""
    from server.erasure.domain.held_scope import HeldScope
    from server.erasure.store import steps_held

    ch, _ = _owed_world(tmp_path, monkeypatch)

    def scope(*covered: tuple[str, str, str, str, str]) -> HeldScope:
        return asyncio.run(
            steps_held.held_scope(
                ORG,
                "user_id",
                "ana",
                user_id="ana",
                spellings=["ana"],
                covered=covered,
                ch=ch,  # type: ignore[arg-type]
            )
        )

    owed = ("team", "docs://owed-own", "plans", _o("n"), "")
    held = scope(owed)
    assert sorted(held.docs) == [(ns, uri, "plans") for ns, uri in _OWED_ADDRESSES]
    assert held == scope()


def _held_and_uploads(tmp_path: Path, *rows: str, more: tuple[str, ...] = ()) -> Any:
    """The tables a held scope and a release runner read, with `rows` stored."""
    from server.erasure.store import steps_held

    tables = [t.removeprefix("loom.") for t in steps_held.ADDRESS_TABLES]
    kept_tables = ("legal_holds", "knowledge_mirrors", "blob_uploads", *more)
    ch = clickhouse_local.KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        *map(clickhouse_local.ddl, (*tables, *kept_tables)),
    )
    for statement in rows:
        asyncio.run(ch.execute(statement))
    return ch


def _upload_records(*of: tuple[str, str]) -> str:
    """Upload records in team: each (user, letters of the originals)."""
    return "INSERT INTO loom.blob_uploads (org, namespace, sha256, user_id) VALUES " + ", ".join(
        f"('acme', 'team', '{_o(letter)}', '{user}')" for user, letters in of for letter in letters
    )


def _records_taken(ch: Any, f: Any, user: str = "ana") -> list[str]:
    """The originals of the user's upload records a delete under the filter `f` takes."""
    from server.erasure.store.predicates import ORG_UID

    condition, bound = f.predicate("blob")
    rows = asyncio.run(
        ch.query_all(
            f"SELECT toString(sha256) AS sha FROM loom.blob_uploads WHERE {ORG_UID}{condition} "
            "ORDER BY sha",
            {"org": ORG, "uid": user, **bound},
        )
    )
    return [str(r["sha"]) for r in rows]


# In team, bo's documents under H-1: docs://theirs (t), docs://plain (p) and docs://old,
# whose replaced version names o and whose head names n. ana's docs://free (f) is under
# no hold, and neither is bo's docs://loose, which names t too. ana has an upload record
# of t, f and o, bo of t and p.
_RECORDED_DOCUMENTS = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, version, superseded_at, ingested_at, user_id, blob_path)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://theirs', 'Theirs', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("t")}'),
  ('acme', 'team', 'docs://plain', 'Plain', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("p")}'),
  ('acme', 'team', 'docs://old', 'Old', 1, '2026-12-02 10:00:00', '2026-12-01 10:00:00',
   'bo', '{_o("o")}'),
  ('acme', 'team', 'docs://old', 'New', 2, NULL, '2026-12-02 10:00:00', 'bo', '{_o("n")}'),
  ('acme', 'team', 'docs://free', 'Free', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("f")}'),
  ('acme', 'team', 'docs://loose', 'Loose', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("t")}')
"""
_RECORDED_HOLD = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 1, 'active', 'M',
        [('document', 'docs://theirs', ''), ('document', 'docs://plain', ''),
         ('document', 'docs://old', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_held_document_that_names_an_original_of_a_users_upload_record_is_a_held_document_of_the_scope(
    tmp_path: Path,
) -> None:
    """Beside a hold on another writer's documents, the held documents of a user's scope
    are those with a stored version that names an original of the user's upload records,
    a replaced version among them, each with its key: not a held document whose original
    the user has no record of. The user's erasable originals are their own that no held
    version names, and the delete of their upload records under the filter takes the
    records of those alone."""
    from server.erasure.store import steps_held

    ch = _held_and_uploads(
        tmp_path,
        _RECORDED_DOCUMENTS,
        _upload_records(("ana", "tfo"), ("bo", "tp")),
        _RECORDED_HOLD,
    )
    held = asyncio.run(
        steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    named = [("team", "docs://old"), ("team", "docs://theirs")]
    assert sorted((ns, uri) for ns, uri, _ in held.docs) == named
    assert held.doc_keys == tuple(sorted(asyncio.run(steps_held._keys_of(ORG, named, ch=ch))))  # type: ignore[arg-type]
    assert held.erasable_blobs == (("team", _o("f")),)
    exclude = steps_held.exclusion(held)
    assert exclude is not None
    assert _records_taken(ch, exclude) == [_o("f")]


# In team, ana's docs://held (k), docs://held2 (j) and docs://held3 (m), under H-1, which
# is released. Each original is named by one more document: k by bo's docs://same, under
# no hold, j by bo's docs://kept, under H-2, and m by ana's docs://mine, under no hold.
# Each writer has an upload record of every original their documents name.
_SHARED_DOCUMENTS = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, version, superseded_at, ingested_at, user_id, blob_path)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://held', 'Held', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("k")}'),
  ('acme', 'team', 'docs://same', 'Same', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("k")}'),
  ('acme', 'team', 'docs://held2', 'Held 2', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("j")}'),
  ('acme', 'team', 'docs://kept', 'Kept', 1, NULL, '2026-12-01 10:00:00', 'bo', '{_o("j")}'),
  ('acme', 'team', 'docs://held3', 'Held 3', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("m")}'),
  ('acme', 'team', 'docs://mine', 'Mine', 1, NULL, '2026-12-01 10:00:00', 'ana', '{_o("m")}')
"""
_SHARED_HOLDS = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES
  ('acme', 'team', 1, 'released', 'M',
   [('document', 'docs://held', ''), ('document', 'docs://held2', ''),
    ('document', 'docs://held3', '')],
   'human:ana@acme.com', '2026-12-03 09:30:00', 2),
  ('acme', 'team', 2, 'active', 'M', [('document', 'docs://kept', '')],
   'human:ana@acme.com', '2026-12-03 09:30:00', 1)
"""
_SHARED_RELEASED = ["docs://held", "docs://held2", "docs://held3"]


def _shared_world(tmp_path: Path) -> Any:
    return _held_and_uploads(
        tmp_path,
        _SHARED_DOCUMENTS,
        _upload_records(("ana", "kjm"), ("bo", "kj")),
        _SHARED_HOLDS,
        more=("knowledge_uploads", "knowledge_ingestions"),
    )


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_release_takes_the_record_of_an_original_another_writers_unheld_document_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's release runner carries, of the originals its documents name, the one
    that only another writer's unheld document also names: not one a document still
    held names, nor one another document the user wrote names. Under its filter the
    delete of the user's upload records takes the record of that original, and the read
    of the user's own originals answers none, since another writer's live document
    names the bytes."""
    from server.core import pg
    from server.erasure.store import mutations, steps_held, steps_memory

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _shared_world(tmp_path)
    keys = asyncio.run(
        steps_held.release_keys(ORG, "team", _SHARED_RELEASED, user_id="ana", ch=ch)  # type: ignore[arg-type]
    )
    assert keys.originals == {("team", _o("k")): ("docs://held",)}
    assert _records_taken(ch, keys.filter) == [_o("k")]
    with mutations.doc_filter_scope(keys.filter):
        sql, bound = steps_memory._users_own_originals()
    assert asyncio.run(ch.query_all(sql, {"org": ORG, "uid": "ana", **bound})) == []


# bo's docs://same written again: its head names x, and its replaced version, whose
# row is still stored, names k.
_SAME_REPLACED = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, version, superseded_at, ingested_at, user_id, blob_path)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://same', 'Same again', 2, NULL, '2026-12-02 10:00:00', 'bo', '{_o("x")}')
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_release_erases_an_original_only_a_replaced_version_of_another_writers_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An original a released document of the user's names stays in the user's filter
    where the only other document that names it is another writer's unheld one, in a
    replaced version whose row is still stored. Under the filter the delete of the
    user's upload records takes the record, and the read of the user's own originals
    answers the original: no live document of another writer names the bytes, so they
    go with the record, as in the user's erasure with no hold."""
    from server.core import pg
    from server.erasure.store import mutations, steps_held, steps_memory

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _shared_world(tmp_path)
    asyncio.run(ch.execute(_SAME_REPLACED))
    stored = asyncio.run(
        ch.query_all(
            "SELECT blob_path FROM loom.documents WHERE source_uri = 'docs://same' ORDER BY version"
        )
    )
    assert [r["blob_path"] for r in stored] == [_o("k"), _o("x")]  # both versions stored
    keys = asyncio.run(
        steps_held.release_keys(ORG, "team", _SHARED_RELEASED, user_id="ana", ch=ch)  # type: ignore[arg-type]
    )
    assert keys.originals == {("team", _o("k")): ("docs://held",)}
    assert _records_taken(ch, keys.filter) == [_o("k")]
    with mutations.doc_filter_scope(keys.filter):
        sql, bound = steps_memory._users_own_originals()
    own = asyncio.run(ch.query_all(sql, {"org": ORG, "uid": "ana", **bound}))
    assert own == [{"namespace": "team", "sha": _o("k")}]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_namespaces_release_keeps_out_an_original_any_other_head_names(tmp_path: Path) -> None:
    """A namespace's release runner carries no original that the head of a document
    outside its own also names, whoever wrote that document and whether a hold covers
    it."""
    from server.erasure.store import steps_held

    ch = _shared_world(tmp_path)
    keys = asyncio.run(steps_held.release_keys(ORG, "team", _SHARED_RELEASED, ch=ch))  # type: ignore[arg-type]
    assert [uri for _, uri in keys.filter.docs] == _SHARED_RELEASED
    assert keys.originals == {} and keys.filter.blobs == ()


# In team, where H-1 holds the source plans. ClickHouse stores bo's docs://owed under no
# source tag, naming w: the head that brings it under the source is committed in
# Postgres and not yet published, and names no original. ana's docs://mine, under no
# hold, names w too, and ana has an upload record of w.
_OWED_SAME_BYTES = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, ingested_at, user_id, blob_path)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://owed', 'Owed', [], 1, '2026-12-01 10:00:00', 'bo', '{_o("w")}'),
  ('acme', 'team', 'docs://mine', 'Mine', [], 1, '2026-12-01 10:00:00', 'ana', '{_o("w")}')
"""


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_release_keeps_what_a_version_stored_at_an_unpublished_held_heads_address_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document held only through a head committed in Postgres and not yet published
    is not among the documents ClickHouse lists as held. A user's release runner keeps
    out of its filter the original a version stored at that head's address names, though
    another writer wrote that version and a released document of the user's names the
    same bytes: the delete of the user's upload records under the filter takes none.
    The hold and the stored versions are read from ClickHouse; the head Postgres holds
    is a stand-in."""
    from server.core import pg
    from server.erasure.store import steps_held, steps_pg

    ch = _held_and_uploads(tmp_path, _OWED_SAME_BYTES, _upload_records(("ana", "w")), _SOURCE_HOLD)

    async def nothing(_sql: str, *_args: Any) -> list[dict[str, Any]]:
        return []  # no mirror, and no delivery that names an original

    async def owed_heads(org: str, namespaces: Any, tags: Any, *_a: Any, **_k: Any) -> Any:
        # A user's scope reads the held namespace's derived shadow too.
        assert (org, set(namespaces) - {SHADOW}, list(tags)) == (ORG, {"team"}, ["source:plans"])
        head = {"namespace": "team", "source_uri": "docs://owed", "tags": ["source:plans"]}
        answered = {"mine": True, "theirs": False, "users_delivery": False}
        return [{**head, "blob_path": "", "artifact_sha256": "", **answered}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", nothing)
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", owed_heads)
    keys = asyncio.run(
        steps_held.release_keys(ORG, "team", ["docs://mine"], user_id="ana", ch=ch)  # type: ignore[arg-type]
    )
    assert [uri for _, uri in keys.filter.docs] == ["docs://mine"]
    assert keys.originals == {}
    assert _records_taken(ch, keys.filter) == []


def _upload_of_k(user: str, *, org: str = ORG, ns: str = "team", expires: str = "+") -> str:
    """An upload of the original k, which expires a day ahead (`+`) or a day ago (`-`)."""
    return (
        "INSERT INTO loom.knowledge_uploads "
        "(org, namespace, upload_id, sha256, size, user_id, expires_at) VALUES "
        f"('{org}', '{ns}', generateUUIDv4(), '{_o('k')}', 1, '{user}', "
        f"now64(3) {expires} toIntervalDay(1))"
    )


def _job_of_k(
    state: str,
    version: int,
    *,
    user: str = "ana",
    org: str = ORG,
    ns: str = "team",
    names: str = "sha256",
) -> str:
    """One version of an ingestion job that names the original k: as the file it was
    uploaded with (`sha256`), or, uploaded with the file q, as the transcript it reads
    (`transcript_sha256`) or the artifact it stored (`artifact_sha256`)."""
    hashes = {"sha256": _o("q"), "transcript_sha256": "", "artifact_sha256": "", names: _o("k")}
    return (
        "INSERT INTO loom.knowledge_ingestions "
        "(org, namespace, ingestion_id, source_uri, upload_id, sha256, transcript_sha256, "
        "artifact_sha256, state, user_id, version) "
        "SETTINGS optimize_on_insert = 0 VALUES "
        f"('{org}', '{ns}', toUUID('00000000-0000-0000-0000-000000000001'), 'docs://later', "
        f"generateUUIDv4(), '{hashes['sha256']}', '{hashes['transcript_sha256']}', "
        f"'{hashes['artifact_sha256']}', '{state}', '{user}', {version})"
    )


def _ended_job_of_k(names: str = "sha256", *, user: str = "ana") -> tuple[str, str]:
    """A job of the user's in team that names k, stored open and then, in a newer
    version, ended."""
    return (
        _job_of_k("pending", 1, user=user, names=names),
        _job_of_k("ready", 2, user=user, names=names),
    )


# A write that names the original k and is no stored document version: its rows, the
# originals the read of ana's writes not yet stored answers in team (a release of ana's
# keeps k where k is one of them), and whether the read of ana's own originals answers k
# where the release does not keep it.
_UNSTORED_WRITES: dict[str, tuple[tuple[str, ...], str, bool]] = {
    "ana's unexpired upload": ((_upload_of_k("ana"),), "k", False),
    "ana's open job": ((_job_of_k("pending", 1),), "k", False),
    # An open job names the file it was uploaded with, the transcript it reads and the
    # artifact it stored.
    "ana's open job that reads k as its transcript": (
        (_job_of_k("pending", 1, names="transcript_sha256"),),
        "kq",
        False,
    ),
    "ana's open job that stored k as its artifact": (
        (_job_of_k("processing", 1, names="artifact_sha256"),),
        "kq",
        False,
    ),
    "ana's expired upload": ((_upload_of_k("ana", expires="-"),), "", True),
    "ana's ended job": (_ended_job_of_k(), "", True),
    "ana's ended job that read k as its transcript": (
        _ended_job_of_k("transcript_sha256"),
        "",
        True,
    ),
    "ana's upload in another namespace": ((_upload_of_k("ana", ns="other"),), "", True),
    "ana's upload in another org": ((_upload_of_k("ana", org="org-b"),), "", True),
    "ana's open job in another namespace": ((_job_of_k("pending", 1, ns="other"),), "", True),
    "ana's open job in another org": ((_job_of_k("pending", 1, org="org-b"),), "", True),
    # Another writer's unexpired upload or open job keeps the bytes, and not the user's
    # record: the job names its file, its transcript and its artifact, an ended one none.
    "another writer's upload": ((_upload_of_k("bo"),), "", False),
    "another writer's open job": ((_job_of_k("pending", 1, user="bo"),), "", False),
    "another writer's open job that reads k as its transcript": (
        (_job_of_k("pending", 1, user="bo", names="transcript_sha256"),),
        "",
        False,
    ),
    "another writer's open job that stored k as its artifact": (
        (_job_of_k("processing", 1, user="bo", names="artifact_sha256"),),
        "",
        False,
    ),
    "another writer's ended job that read k as its transcript": (
        _ended_job_of_k("transcript_sha256", user="bo"),
        "",
        True,
    ),
    "another writer's ended job that stored k as its artifact": (
        _ended_job_of_k("artifact_sha256", user="bo"),
        "",
        True,
    ),
}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
@pytest.mark.parametrize("write", list(_UNSTORED_WRITES))
def test_a_users_release_keeps_the_original_a_write_of_the_users_not_yet_stored_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A user's release runner keeps out of its filter an original that an unexpired
    upload or an open ingestion job of the user's in the runner's namespace names, the
    job as the file it was uploaded with, the transcript it reads or the artifact it
    stored: under the filter the delete of the user's upload records takes no record of
    it and the read of the user's own originals answers no row. An expired upload, a job
    whose latest version is ended, an upload or an open job of the user's in another
    namespace or org and another writer's upload or open job keep nothing out: the read
    of the user's writes not yet stored answers no row, the original is in the filter
    and the record is taken, and the bytes go but where another writer's unexpired
    upload names them or another writer's open job does, as the file it was uploaded
    with, the transcript it reads or the artifact it stored. Another writer's ended job
    names none."""
    from server.core import pg
    from server.erasure.store import mutations, steps_held, steps_memory

    rows, answered, own_bytes = _UNSTORED_WRITES[write]
    kept = "k" in answered
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _shared_world(tmp_path)
    for statement in (_SAME_REPLACED, *rows):
        asyncio.run(ch.execute(statement))
    unstored = asyncio.run(steps_held._users_unstored(ORG, "team", "ana", ch=ch))  # type: ignore[arg-type]
    assert unstored == {("team", _o(letter)) for letter in answered}
    keys = asyncio.run(
        steps_held.release_keys(ORG, "team", _SHARED_RELEASED, user_id="ana", ch=ch)  # type: ignore[arg-type]
    )
    with mutations.doc_filter_scope(keys.filter):
        sql, bound = steps_memory._users_own_originals()
    own = asyncio.run(ch.query_all(sql, {"org": ORG, "uid": "ana", **bound}))
    assert [uri for _, uri in keys.filter.docs] == _SHARED_RELEASED
    if kept:
        assert keys.originals == {}
        assert _records_taken(ch, keys.filter) == []
        assert own == []
    else:
        assert keys.originals == {("team", _o("k")): ("docs://held",)}
        assert _records_taken(ch, keys.filter) == [_o("k")]
        assert own == ([{"namespace": "team", "sha": _o("k")}] if own_bytes else [])


# In team, nine originals, each with one bytes row and an upload record of ana's and of
# bo's, and eight ingestion jobs at an address of their own, each uploaded with the file
# q but the first: (the original the job names, the hash that names it, the job's
# writer, org, namespace and state). No job names u.
_JOBS_OF_ORIGINALS: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("f", "sha256", "bo", ORG, "team", "pending"),
    ("t", "transcript_sha256", "bo", ORG, "team", "pending"),
    ("a", "artifact_sha256", "bo", ORG, "team", "processing"),
    ("r", "transcript_sha256", "bo", ORG, "team", "ready"),
    ("d", "artifact_sha256", "bo", ORG, "team", "failed"),
    ("m", "transcript_sha256", "ana", ORG, "team", "pending"),
    ("x", "transcript_sha256", "bo", "org-b", "team", "pending"),
    ("n", "transcript_sha256", "bo", ORG, "other", "pending"),
)
_ORIGINALS = "ftardmxnu"
# The originals an open job of bo's in team names: as its file, transcript and artifact.
_OPEN_JOB_OF_ANOTHER_NAMES = "aft"


def _jobs_of_originals() -> str:
    """The eight jobs, in one statement."""
    values = []
    for n, (letter, names, user, org, ns, state) in enumerate(_JOBS_OF_ORIGINALS, start=1):
        hashes = {
            "sha256": _o("q"),
            "transcript_sha256": "",
            "artifact_sha256": "",
            names: _o(letter),
        }
        values.append(
            f"('{org}', '{ns}', toUUID('00000000-0000-0000-0000-{n:012d}'), "
            f"'doc://made-up/{n}', generateUUIDv4(), '{hashes['sha256']}', "
            f"'{hashes['transcript_sha256']}', '{hashes['artifact_sha256']}', '{state}', "
            f"'{user}', 1)"
        )
    return (
        "INSERT INTO loom.knowledge_ingestions "
        "(org, namespace, ingestion_id, source_uri, upload_id, sha256, transcript_sha256, "
        "artifact_sha256, state, user_id, version) VALUES " + ", ".join(values)
    )


def test_a_users_erasure_keeps_the_bytes_another_writers_open_job_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's erasure with no hold, run to its end on the production tables: of the
    originals the user and another writer both uploaded, the bytes rows left are those
    an open ingestion job of the other writer's in the same org and namespace names, as
    the file it was uploaded with, the transcript it reads or the artifact it stored.
    An ended job, the erased user's own open job, an open job in another org or
    namespace and no job at all keep none. Every upload record of the user's goes,
    every one of the other writer's stays, and no job row changes."""
    from server.core import pg
    from server.erasure.store import steps_memory

    monkeypatch.setattr(pg, "enabled", lambda: False)
    bytes_rows = "INSERT INTO loom.document_blobs (org, namespace, sha256, data, size) VALUES " + (
        ", ".join(f"('acme', 'team', '{_o(letter)}', 'x', 1)" for letter in _ORIGINALS)
    )
    ch = _held_and_uploads(
        tmp_path,
        bytes_rows,
        _upload_records(("ana", _ORIGINALS), ("bo", _ORIGINALS)),
        _jobs_of_originals(),
        more=("knowledge_uploads", "knowledge_ingestions", "document_blobs"),
    )

    def column(sql: str, bound: dict[str, Any] | None = None) -> list[Any]:
        rows = asyncio.run(ch.query_all(sql, bound))
        return [next(iter(r.values())) for r in rows]

    jobs = (
        "SELECT (org, namespace, toString(ingestion_id), toString(sha256), transcript_sha256, "
        "artifact_sha256, state, user_id, version) FROM loom.knowledge_ingestions "
        "ORDER BY ingestion_id"
    )
    records = (
        "SELECT substring(toString(sha256), 1, 1) FROM loom.blob_uploads "
        "WHERE user_id = {uid:String} ORDER BY sha256"
    )
    before = column(jobs)
    assert len(before) == len(_JOBS_OF_ORIGINALS)

    asyncio.run(steps_memory.erase_blobs_by_user(ORG, "ana", ch=ch))

    left = column(
        "SELECT DISTINCT substring(toString(sha256), 1, 1) FROM loom.document_blobs ORDER BY sha256"
    )
    assert "".join(left) == _OPEN_JOB_OF_ANOTHER_NAMES
    assert column(records, {"uid": "ana"}) == []
    assert "".join(column(records, {"uid": "bo"})) == "".join(sorted(_ORIGINALS))
    assert column(jobs) == before


# One erasure waits on docs://u2 in team and on the shadow's document at the same address.
_SHADOW_WAITS = f"""
INSERT INTO loom.erasure_hold_waits
  (org, namespace, erasure_id, source_uri, source_name, scope_type, reference, hold_ids,
   turns, state, version)
VALUES
  ('acme', 'team', '{ERASURE}', 'docs://u2', '', 'namespace', '', [7], 0, 'waiting', 1),
  ('acme', '{SHADOW}', '{ERASURE}', 'docs://u2', '', 'namespace', '', [7], 0, 'waiting', 1)
"""


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_a_shadows_waiting_documents_count_on_its_namespaces_holds(
    ch: clickhouse_local.KeptCH,
) -> None:
    """Fails when a hold's waiting erasures, or the erasures its release lets finish, leave
    out a document of the namespace's derived shadow the hold keeps, or count it as the
    namespace's document at the same address."""
    for rows in (_SHADOW_DOCUMENTS, clickhouse_local.ddl("erasure_hold_waits"), _SHADOW_WAITS):
        asyncio.run(ch.execute(rows))
    got = asyncio.run(store.waiting_erasure_counts(ORG, ["team"], scope=None, ch=ch))  # type: ignore[arg-type]
    assert got == [("team", ERASURE, "", "", "docs://u2", "", 1, 0)] * 2
    gone = [target_key(t) for t in (Target("source", "a"), Target("document", "docs://u2"))]
    erasures = asyncio.run(store.would_run_erasures(ORG, "team", 7, gone, scope=None, ch=ch))  # type: ignore[arg-type]
    (x,) = asyncio.run(
        ch.query_all(
            "SELECT bitXor(cityHash64('docs://u2'), cityHash64({s:String}, 'docs://u2')) AS x",
            {"s": SHADOW},
        )
    )
    assert erasures == [(ERASURE, "", 2, int(x["x"]))]


# The shadow's documents under two label sets, and one erasure waiting on each and on the
# namespace's document at the first one's address.
_LABELLED_SHADOW = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, label_set_id, version, superseded_at, ingested_at)
VALUES
  ('acme', '{SHADOW}', 'docs://u2', 'U2', ['source:a'], 7, 1, NULL, '2026-12-01 10:00:00'),
  ('acme', '{SHADOW}', 'docs://u3', 'U3', ['source:a'], 9, 1, NULL, '2026-12-01 10:00:00')
"""
_LABELLED_WAITS = f"""
INSERT INTO loom.erasure_hold_waits
  (org, namespace, erasure_id, source_uri, source_name, scope_type, reference, hold_ids,
   turns, state, version)
VALUES
  ('acme', 'team', '{ERASURE}', 'docs://u2', 'a', 'namespace', '', [7], 0, 'waiting', 1),
  ('acme', '{SHADOW}', '{ERASURE}', 'docs://u2', 'a', 'namespace', '', [7], 0, 'waiting', 1),
  ('acme', '{SHADOW}', '{ERASURE}', 'docs://u3', 'a', 'namespace', '', [7], 0, 'waiting', 1)
"""


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_a_shadows_waiting_document_counts_only_where_the_caller_is_served_its_head(
    ch: clickhouse_local.KeptCH,
) -> None:
    """Fails when the waiting erasures of a caller's scope count a shadow document whose
    label set the scope does not read, though its label state hides nothing (set 9 is
    one this process has not loaded), or leave out one whose set it reads."""
    for rows in (_LABELLED_SHADOW, clickhouse_local.ddl("erasure_hold_waits"), _LABELLED_WAITS):
        asyncio.run(ch.execute(rows))
    whole = LabelScope(targets=("team",), shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})})
    assert label_scope.keeps_every_row(whole, "team")
    none = LabelScope(targets=("team",))

    def waiting(scope: LabelScope | None) -> int:
        got = asyncio.run(store.waiting_erasure_counts(ORG, ["team"], scope=scope, ch=ch))  # type: ignore[arg-type]
        return sum(n for *_, n, _turns in got)

    assert (waiting(None), waiting(whole), waiting(none)) == (3, 2, 1)
    gone = [target_key(t) for t in (Target("source", "a"), Target("document", "docs://u2"))]

    def finishing(scope: LabelScope | None) -> list[tuple[str, str, int, int]]:
        return asyncio.run(store.would_run_erasures(ORG, "team", 7, gone, scope=scope, ch=ch))  # type: ignore[arg-type]

    (x,) = asyncio.run(
        ch.query_all(
            "SELECT bitXor(cityHash64('docs://u2'), cityHash64({s:String}, 'docs://u2')) AS x",
            {"s": SHADOW},
        )
    )
    assert finishing(whole) == [(ERASURE, "", 2, int(x["x"]))]
    assert [n for _, _, n, _ in finishing(None)] == [3]
    assert [n for _, _, n, _ in finishing(none)] == [1]


# A document of source b a labelled write moved into the shadow under set 9: its tombstone
# left under team, with no label, at the version of the shadow's live row.
_MOVED = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, label_set_id, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://moved', 'Moved', ['source:b'], 0, 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://moved', 'Moved', ['source:b'], 0, 2, '2026-12-02 10:00:00',
   '2026-12-02 10:00:00'),
  ('acme', '{SHADOW}', 'docs://moved', 'Moved', ['source:b'], 9, 2, NULL, '2026-12-02 10:00:00')
"""
# A shared document of source b, deleted; and another person's kept version of it, of set
# 11, live in the shadow at a newer version.
_SHARED = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, label_set_id, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://shared', 'Shared', ['source:b'], 0, 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://shared', 'Shared', ['source:b'], 0, 2, '2026-12-02 10:00:00',
   '2026-12-02 10:00:00')
"""
_KEPT = f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, label_set_id, version, superseded_at, ingested_at)
VALUES
  ('acme', '{SHADOW}', 'docs://shared', 'Kept', ['source:b'], 11, 3, NULL, '2026-12-03 10:00:00')
"""
# An admin who reads every row of team and set 7 of its shadow, but not set 9 nor the kept
# set 11; and one who reads set 9 too.
_OTHER_SET = LabelScope(
    targets=("team",),
    shadows={SHADOW: (7,)},
    loaded={SHADOW: frozenset({7, 9, 11})},
    kept={SHADOW: frozenset({11})},
)
_MOVED_SET = dataclasses.replace(_OTHER_SET, shadows={SHADOW: (7, 9)})


async def _heads_served(
    ch: clickhouse_local.KeptCH, scope: LabelScope, *, deleted_heads: bool = True
) -> dict[str, Any]:
    """H-9's page of documents (source b) and the held documents per source, under `scope`
    with the shadow's judgement of a deleted head (`deleted_heads`)."""
    page = await store.documents_page(
        ORG,
        "team",
        9,
        after="",
        limit=10,
        scope=scope,
        deleted_heads=deleted_heads,
        ch=ch,  # type: ignore[arg-type]
    )
    by_source = await store.on_hold_by_source(
        ORG,
        "team",
        scope=scope,
        deleted_heads=deleted_heads,
        ch=ch,  # type: ignore[arg-type]
    )
    return {"page": [r["source_uri"] for r in page], "by_source": by_source}


@pytest.fixture
def labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """An org that may hold a labelled row."""

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_labels_possible", possible)


def test_a_moved_documents_tombstone_is_listed_and_counted_only_for_a_reader_of_its_set(
    ch: clickhouse_local.KeptCH, labelled: None
) -> None:
    """Fails when a hold's page of documents or its held documents per source, read for an
    admin who reads every row of the namespace but not the label set a labelled write moved
    a document into the derived shadow under, answer otherwise than with nothing at that
    address, before or after the versions fold: the tombstone the move left carries no
    label and no removal entry, and judged by them alone it is listed with its title and
    counted. Or when an admin who reads that set is not served it, or when a deleted shared
    document is left out because another person kept a version the admin does not read."""
    asyncio.run(ch.execute(_SHARED))
    before = asyncio.run(_heads_served(ch, _OTHER_SET))
    assert before == {
        "page": ["docs://ab", "docs://shared"],
        "by_source": {"source:a": 4, "source:b": 2},
    }
    asyncio.run(ch.execute(_MOVED))
    asyncio.run(ch.execute(_KEPT))
    assert asyncio.run(_heads_served(ch, _OTHER_SET)) == before
    assert asyncio.run(_heads_served(ch, _MOVED_SET)) == {
        "page": ["docs://ab", "docs://moved", "docs://shared"],
        "by_source": {"source:a": 4, "source:b": 3},
    }
    # Judged by its removal entries alone, the tombstone is served.
    plain = asyncio.run(_heads_served(ch, _OTHER_SET, deleted_heads=False))
    assert "docs://moved" in plain["page"]
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert asyncio.run(_heads_served(ch, _OTHER_SET)) == before


def test_a_moved_documents_tombstone_stays_out_while_the_moved_row_waits_on_its_publication(
    ch: clickhouse_local.KeptCH, labelled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the row a labelled write moved into the derived shadow
    can wait on its publication to ClickHouse after the tombstone it left under the
    namespace landed there. Fails when a hold's page of documents or its held documents
    per source, read for an admin who does not read set 9, list or count that tombstone
    by ClickHouse's rows alone, which hold no shadow row at the address yet: the hold
    answers as once the moved row lands. An admin who reads set 9 is served the tombstone
    while the row waits, as ClickHouse holds it."""
    from datetime import datetime

    asyncio.run(ch.execute(_SHARED))
    before = asyncio.run(_heads_served(ch, _OTHER_SET))
    tombstone, moved = _MOVED.rsplit("),", 1)
    assert SHADOW in moved
    asyncio.run(ch.execute(f"{tombstone})"))
    owed = {
        "version": 2,
        "superseded_at": None,
        "label_set_id": 9,
        "reach_removed": [],
        "input_namespaces": [],
    }
    left = {**owed, "superseded_at": datetime(2026, 12, 2, 10), "label_set_id": 0}

    async def heads_owed_among(
        org: str, namespaces: list[str], *, limit: int
    ) -> list[tuple[str, str, int, bool]]:
        return [(SHADOW, "docs://moved", 2, False)] if SHADOW in namespaces else []

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        row = left if namespace == "team" else owed
        return {u: {**row, "source_uri": u} for u in uris if u == "docs://moved"}

    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents, "heads_owed_among", heads_owed_among)
    monkeypatch.setattr(documents, "_newest_rows", newest_rows)
    assert asyncio.run(_heads_served(ch, _OTHER_SET)) == before
    assert "docs://moved" in asyncio.run(_heads_served(ch, _MOVED_SET))["page"]


@pytest.mark.parametrize("cause", ["unavailable", "busy", "past the cap"])
def test_a_hold_whose_moved_addresses_cannot_be_judged_refuses_its_page_and_leaves_counts_out(
    ch: clickhouse_local.KeptCH, labelled: None, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Under the Postgres authority, for an admin who does not read set 9, while the
    shadow's owed heads cannot be read, or number more than `MAX_SHADOW_OWED`. Fails when
    the hold's page of documents answers from ClickHouse's rows alone, which would list the
    tombstone of a move whose row waits, rather than 503 (the Postgres error's class, or
    `BACKEND_UNAVAILABLE` with reason `shadow_owed_too_many`); or when its held documents
    per source are answered rather than left out (None) and noted in `degraded`
    (`hold_counts_unread`)."""
    from server.core import pg
    from server.core.errors import BackendUnavailableError, LoomServerError
    from server.knowledge.app import legal_holds as app
    from server.observability import degradations

    asyncio.run(ch.execute(_SHARED))
    tombstone, _ = _MOVED.rsplit("),", 1)
    asyncio.run(ch.execute(f"{tombstone})"))
    errors: dict[str, type[Exception]] = {
        "unavailable": pg.PostgresUnavailableError,
        "busy": pg.PgPoolBusyError,
    }

    async def heads_owed_among(
        org: str, namespaces: list[str], *, limit: int
    ) -> list[tuple[str, str, int, bool]]:
        if cause in errors:
            raise errors[cause]("Postgres did not answer")
        return [(SHADOW, f"docs://owed/{n:05d}", 2, False) for n in range(limit)]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(documents, "heads_owed_among", heads_owed_among)
    with pytest.raises(errors.get(cause, BackendUnavailableError)) as refused:
        asyncio.run(_heads_served(ch, _OTHER_SET))
    assert isinstance(refused.value, LoomServerError) and refused.value.status_code == 503
    if cause == "past the cap":
        assert refused.value.extra["reason"] == "shadow_owed_too_many"
    monkeypatch.setattr(store, "_default_client", lambda: ch)

    async def counts() -> tuple[dict[str, int] | None, list[str]]:
        with degradations.scoped():
            held = d.HeldSet(sources={"b": (9,)}, docs={})
            found = await app.documents_on_hold(ORG, "team", held, _OTHER_SET)
            return found, degradations.current()

    found, degraded = asyncio.run(counts())
    assert found is None
    assert any("hold_counts_unread" in note for note in degraded)


def test_an_org_that_holds_no_labelled_row_sends_the_statement_judged_by_removals_alone(
    ch: clickhouse_local.KeptCH,
) -> None:
    """Fails when, in an org whose label state says no row carries a label, the shadow's
    judgement of a deleted head is added to a hold's reads: no shadow row can outrank a
    tombstone there, and the statement is decided by the org's label state alone."""
    asyncio.run(ch.execute(_MOVED))
    params: dict[str, Any] = {"org": ORG}
    assert asyncio.run(documents.deleted_heads_and(ORG, "team", _OTHER_SET, params)) == ""
    assert params == {"org": ORG}
    assert asyncio.run(_heads_served(ch, _OTHER_SET)) == asyncio.run(
        _heads_served(ch, _OTHER_SET, deleted_heads=False)
    )


# A document of source b at one address under both names, each row (name, version, deleted,
# label set), and whether an admin who reads neither set 9 nor 11 is served the address in
# a hold's page: the newest row under each name decides, a live one first, else the newer,
# the shadow's at one version.
_BOTH_NAMES = {
    "moved, then deleted under the set": (
        [("team", 1, False, 0), ("team", 2, True, 0), (SHADOW, 2, False, 9), (SHADOW, 3, True, 9)],
        False,
    ),
    "deleted under the set, then written and deleted plainly": (
        [(SHADOW, 1, False, 9), (SHADOW, 2, True, 9), ("team", 3, False, 0), ("team", 4, True, 0)],
        True,
    ),
    "deleted under both names at one version": (
        [("team", 1, False, 0), ("team", 2, True, 0), (SHADOW, 2, True, 9)],
        False,
    ),
    "deleted beside a readable shadow row": (
        [("team", 1, False, 0), ("team", 2, True, 0), (SHADOW, 3, True, 7)],
        True,
    ),
}


@pytest.mark.parametrize("case", list(_BOTH_NAMES))
def test_a_deleted_head_is_judged_by_the_newest_row_under_either_name(
    ch: clickhouse_local.KeptCH, labelled: None, case: str
) -> None:
    """Fails when a hold's page or its per-source counts judge a deleted head of the
    namespace otherwise than `label_hidden` with `deleted_heads` judges its address, on
    unmerged versions and after they fold: a deleted shadow row at the tombstone's version
    or newer, of a set the admin does not read, hides it; an older one does not; and a
    shadow row the admin reads serves it."""
    rows, served = _BOTH_NAMES[case]
    values = ", ".join(
        f"('acme', '{ns}', 'docs://later', 'Later', ['source:b'], {label}, {version}, "
        f"{'toDateTime(' + repr(f'2026-12-0{version} 10:00:00') + ')' if gone else 'NULL'}, "
        f"'2026-12-0{version} 10:00:00')"
        for ns, version, gone, label in rows
    )
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.documents (org, namespace, source_uri, title, tags, label_set_id,"
            f" version, superseded_at, ingested_at) SETTINGS optimize_on_insert = 0 VALUES {values}"
        )
    )
    for _ in range(2):
        got = asyncio.run(_heads_served(ch, _OTHER_SET))
        assert ("docs://later" in got["page"], got["by_source"]["source:b"]) == (
            served,
            1 + served,
        )
        assert "docs://later" in asyncio.run(_heads_served(ch, _MOVED_SET))["page"]
        asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
