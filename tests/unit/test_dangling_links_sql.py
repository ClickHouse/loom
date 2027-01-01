"""`integrity.dangling_links` as real SQL on clickhouse-local: the live links whose end is a
memory that is gone, counted by relation, beside every link that only looks like one."""

from __future__ import annotations

import random
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from server.core import label_scope
from server.core.naming import shadow_of
from server.memory.app.link_ends import unserved_ends
from server.memory.store import integrity, reads
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

PAST, FUTURE = datetime(2020, 1, 1), datetime(2099, 1, 1)
GONE = {"tombstoned_at": PAST, "status": "tombstoned"}


def _id(n: int) -> str:
    return str(UUID(int=n))


def memory(key: str, n: int = 0, **over: Any) -> dict[str, Any]:
    row = {"org": "o", "namespace": "team", "agent": "a", "memory_key": key, "value": key}
    return row | ({"memory_id": _id(n)} if n else {}) | {"version": 1} | over


def link(from_key: str, to_key: str, relation: str = "depends_on", **over: Any) -> dict[str, Any]:
    row = {"org": "o", "namespace": "team", "from_key": from_key, "to_key": to_key}
    return row | {"relation": relation, "author": "ana", "created_at": PAST} | over


def digest(session: str, **over: Any) -> dict[str, Any]:
    row = {"org": "o", "namespace": "team", "agent": "a", "session_id": session, "version": 1}
    return row | {"summary_text": session, "embedding_model": "m", "created_at": PAST} | over


@pytest.fixture
def local(tmp_path: Path) -> KeptCH:
    return KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("operator_edges"),
        ddl_less_vector_codec("session_summaries"),
        ddl("label_sets"),
    )


async def _found(ch: KeptCH, **scope: Any) -> list[tuple[str, str, str, int]]:
    rows = await integrity.dangling_links(limit=20, ch=ch, **scope)
    return [(r["org"], r["namespace"], r["relation"], int(r["n"])) for r in rows]


async def test_a_link_counts_once_when_either_end_is_deleted_or_expired(local: KeptCH) -> None:
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("deleted", **GONE),
            memory("deleted-too", **GONE),
            memory("expired", expires_at=PAST),
        ],
    )
    await local.insert(
        "loom.operator_edges",
        [
            link("live", "deleted"),
            link("live", "deleted", author="bo"),  # the same link, a second author
            link("deleted", "live"),
            link("deleted", "deleted-too"),
            link("live", "expired", "caused"),
            link("live", "deleted", "related_to", tombstoned_at=PAST),  # removed already
        ],
    )
    assert await _found(local) == [("o", "team", "depends_on", 3), ("o", "team", "caused", 1)]


async def test_an_end_that_is_no_gone_memory_is_not_counted(local: KeptCH) -> None:
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("old-decision", status="superseded"),
            memory("demoted", expires_at=PAST, on_expire="demote"),
            memory("later", expires_at=FUTURE),
            # one writer deleted theirs, another's row stands
            memory("shared", **GONE),
            memory("shared", agent="b"),
            # the namespace's row is deleted, its derived shadow holds the key
            memory("derived", **GONE),
            memory("derived", namespace="team~derived"),
            # deleted, then written again
            memory("back", **GONE),
            memory("back", version=2),
        ],
    )
    ends = ("old-decision", "demoted", "later", "shared", "derived", "back")
    never_a_memory = ("Postgres", "summary:s1")
    await local.insert(
        "loom.operator_edges", [link("live", end) for end in (*ends, *never_a_memory)]
    )
    assert await _found(local) == []


async def test_a_deleted_memory_at_a_live_digests_key_leaves_the_digests_links_alone(
    local: KeptCH,
) -> None:
    """With no undeleted memory at `summary:<session>`, a link to the key names the digest."""
    sessions = ("s1", "s2", "s3", "s4")
    await local.insert("loom.memory", [memory(f"summary:{s}", **GONE) for s in sessions])
    await local.insert(
        "loom.session_summaries",
        [
            digest("s1"),
            digest("s2", tombstoned_at=PAST),  # deleted as well
            digest("s3", namespace="other"),
            digest("s4", org="p"),
            digest("s5"),
        ],
    )
    await local.insert("loom.operator_edges", [link("summary:s1", "summary:s5", "precedes")])
    assert await _found(local) == []
    assert await _found(local, org="o", namespace="team") == []

    gone = [link("summary:s5", f"summary:{s}", "precedes") for s in ("s2", "s3", "s4")]
    await local.insert("loom.operator_edges", gone)
    expected = [("o", "team", "precedes", 3)]
    assert await _found(local) == expected
    assert await _found(local, org="o", namespace="team") == expected


async def test_an_expired_memory_keeps_its_key_from_a_live_digest(local: KeptCH) -> None:
    await local.insert("loom.memory", [memory("summary:s1", expires_at=PAST)])
    await local.insert("loom.session_summaries", [digest("s1"), digest("s2")])
    await local.insert("loom.operator_edges", [link("summary:s1", "summary:s2", "precedes")])
    assert await _found(local) == [("o", "team", "precedes", 1)]


async def test_a_moved_memory_is_gone_only_with_the_row_it_moved_to(local: KeptCH) -> None:
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("moved", 1, duplicate_of=_id(2), **GONE),
            memory("moved-again", 2, duplicate_of=_id(3), **GONE),
            memory("new-name", 3),
            memory("moved-then-deleted", 4, duplicate_of=_id(5), **GONE),
            memory("deleted", 5, **GONE),
            # two gone rows that name each other end the walk
            memory("loop-a", 6, duplicate_of=_id(7), **GONE),
            memory("loop-b", 7, superseded_by=_id(6), **GONE),
        ],
    )
    await local.insert("loom.operator_edges", [link("live", "moved"), link("live", "moved-again")])
    assert await _found(local) == []
    await local.insert(
        "loom.operator_edges",
        [link("live", "moved-then-deleted", "caused"), link("live", "loop-a", "refines")],
    )
    assert await _found(local) == [("o", "team", "caused", 1), ("o", "team", "refines", 1)]


@pytest.mark.parametrize("elsewhere", [{"namespace": "other"}, {"org": "p"}])
async def test_a_moved_memory_is_followed_only_in_its_own_org_and_namespace(
    local: KeptCH, elsewhere: dict[str, str]
) -> None:
    """Two namespaces can hold one id. A copy that is present in the other one stands for
    no link here, whether the first gone row names it or one further along the walk does."""
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("moved", 1, duplicate_of=_id(2), **GONE),
            memory("new-name", 2, **GONE),
            memory("moved-twice", 3, duplicate_of=_id(1), **GONE),
            memory("new-name", 2, **elsewhere),
            # there, the first row's id leads to a present memory
            memory("moved", 1, duplicate_of=_id(2), **GONE, **elsewhere),
        ],
    )
    await local.insert(
        "loom.operator_edges",
        [
            link("live", "moved"),
            link("live", "moved-twice"),
            link("x", "moved", **elsewhere),
        ],
    )
    expected = [("o", "team", "depends_on", 2)]
    assert await _found(local) == expected
    assert await _found(local, org="o", namespace="team") == expected


async def test_a_memory_moved_into_the_derived_shadow_is_followed(local: KeptCH) -> None:
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("moved", 1, duplicate_of=_id(2), **GONE),
            memory("new-name", 2, namespace="team~derived"),
        ],
    )
    await local.insert("loom.operator_edges", [link("live", "moved")])
    assert await _found(local) == []


async def test_the_listing_keeps_orgs_and_namespaces_apart(local: KeptCH) -> None:
    await local.insert(
        "loom.memory",
        [
            memory("k", **GONE),
            memory("k", namespace="other"),
            memory("k", org="p"),
            memory("gone", org="p", **GONE),
        ],
    )
    await local.insert(
        "loom.operator_edges",
        [
            link("x", "k"),
            link("x", "k", namespace="other"),
            link("x", "k", org="p"),
            link("x", "gone", org="p"),
            link("y", "gone", org="p"),
        ],
    )
    assert await _found(local) == [("p", "team", "depends_on", 2), ("o", "team", "depends_on", 1)]
    assert await _found(local, org="o") == [("o", "team", "depends_on", 1)]
    assert await _found(local, org="o", namespace="other") == []
    assert await _found(local, org="p", namespace="team") == [("p", "team", "depends_on", 2)]
    assert len(await integrity.dangling_links(limit=1, ch=local)) == 1


async def test_the_ends_are_a_served_memory_and_the_gone_one_it_is_linked_to(
    local: KeptCH,
) -> None:
    """A pair is listed once, from either direction; a retired, expired or missing memory
    at the other end lists none, nor does another namespace's or org's."""
    await local.insert(
        "loom.memory",
        [
            memory("live", status="active"),
            memory("disputed", status="conflicted"),
            memory("retired", status="superseded"),
            memory("expired", status="active", expires_at=PAST),
            memory("deleted", **GONE),
            memory("moved", 1, **GONE, duplicate_of=_id(2)),
            memory("new-home", 2, status="active"),
            memory("live", namespace="other", status="active"),
            memory("deleted", namespace="other", **GONE),
            memory("live", org="p", status="active"),
            memory("deleted", org="p", **GONE),
        ],
    )
    await local.insert(
        "loom.operator_edges",
        [
            link("live", "deleted"),
            link("live", "deleted", "caused", author="bo"),
            link("deleted", "live", "supports"),
            link("deleted", "disputed"),
            link("live", "expired"),
            link("retired", "deleted"),
            link("deleted", "expired"),
            link("an entity", "deleted"),
            link("live", "moved"),
            link("live", "never written"),
            link("new-home", "deleted", tombstoned_at=PAST),
            link("live", "deleted", namespace="other"),
            link("live", "deleted", org="p"),
        ],
    )
    served = ("active", "conflicted")
    found = await integrity.dangling_link_ends("o", "team", statuses=served, limit=20, ch=local)
    assert found == [("disputed", "deleted"), ("live", "deleted"), ("live", "expired")]
    cut = await integrity.dangling_link_ends("o", "team", statuses=served, limit=2, ch=local)
    assert cut == found[:2]


_SHADOW = shadow_of("team")
# A removal a caller does not hold: a row that carries it is left out.
_LAPSED = "ops#1:public"
_TEAM = ("team",)
_EVERY_ROW = label_scope.every_row("team", _SHADOW)
# Two label sets a capped shadow names by their entries, beside the sets 7 and 9.
_ENTRIES = {label_scope.label_identity([e], 0): [e] for e in ("r1#0", "r2#0")}
# What different callers read of the namespace and its derived shadow.
_CALLERS = {
    "one label set, a removal unheld": label_scope.LabelScope(
        targets=_TEAM, shadows={_SHADOW: (7,)}, unheld={"team": (_LAPSED,)}
    ),
    "the other label set": label_scope.LabelScope(targets=_TEAM, shadows={_SHADOW: (9,)}),
    "no label set": label_scope.LabelScope(targets=_TEAM),
    "a removal unheld alone": label_scope.LabelScope(targets=_TEAM, unheld={"team": (_LAPSED,)}),
    "a set on its own rows alone": label_scope.LabelScope(
        targets=_TEAM,
        shadows={_SHADOW: (7,)},
        own_only={_SHADOW: frozenset({9})},
        own_actor="sa:me",
    ),
    "the label state unread": label_scope.LabelScope(
        targets=_TEAM, shadows_unread=True, summary_unread=True
    ),
    "a set that carries items": label_scope.LabelScope(
        targets=_TEAM,
        shadows={_SHADOW: (7, 9)},
        per_item={_SHADOW: frozenset({9})},
        own_actor="sa:me",
    ),
    "a capped shadow": label_scope.LabelScope(
        targets=_TEAM,
        org="o",
        shadows={_SHADOW: ()},
        capped=frozenset({_SHADOW}),
        allowed=frozenset({"r1#0"}),
        admit=label_scope.AdmitContext(allowed=frozenset({"r1#0"})),
    ),
    "every row": _EVERY_ROW,
}


def _as_caller(monkeypatch: pytest.MonkeyPatch, held: label_scope.LabelScope) -> None:
    async def scope_of(_org: str, _targets: Iterable[str] | None) -> label_scope.LabelScope:
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def _pairs(ch: KeptCH, limit: int = 100_000) -> list[tuple[str, str]]:
    served = ("active", "conflicted")
    return await integrity.dangling_link_ends("o", "team", statuses=served, limit=limit, ch=ch)


_PRE_FILTER = r"\(org, namespace, \w+\) IN \(SELECT org, target, memory_key FROM admitted\)"


async def _every_pair(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The pairs of the same statement with its pre-filter taken out."""
    asked = ch.query_all

    async def unfiltered(sql: str, params: Any = None, **kw: Any) -> Any:
        sql, taken = re.subn(_PRE_FILTER, "1", sql)
        assert taken == 2, "the pre-filter is no longer the two terms this test takes out"
        return await asked(sql, params, **kw)

    with monkeypatch.context() as patched:
        patched.setattr(ch, "query_all", unfiltered)
        return await _pairs(ch)


async def test_an_end_no_caller_row_admits_takes_no_place_in_the_limit(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    labelled = {"namespace": _SHADOW, "label_set_id": 9}
    await local.insert(
        "loom.memory",
        [
            memory("live"),
            memory("open", **GONE),
            *(memory(f"hidden-{n}", **labelled, **GONE) for n in range(5)),
        ],
    )
    ends = ("open", *(f"hidden-{n}" for n in range(5)))
    await local.insert("loom.operator_edges", [link("live", end) for end in ends])
    _as_caller(monkeypatch, _CALLERS["no label set"])
    assert await _pairs(local, limit=1) == [("live", "open")]
    _as_caller(monkeypatch, _CALLERS["the other label set"])
    assert len(await _pairs(local)) == 6


def _random_rows(chance: random.Random, key: str, mostly_gone: bool) -> list[dict[str, Any]]:
    """One to three writers' rows of `key`: of the namespace or its shadow, under a label
    set or none, some carrying a removal, deleted or expired."""
    rows = []
    for agent in ("a", "b", "c")[: chance.choice((1, 1, 2, 3))]:
        over: dict[str, Any] = {"agent": agent, "status": "active"}
        if chance.random() < 0.45:
            label = chance.choice((7, 9, *_ENTRIES))
            over |= {"namespace": _SHADOW, "label_set_id": label}
            over["input_namespaces"] = _ENTRIES.get(label, [])
            over["actor"] = chance.choice(("sa:me", "sa:other"))
        if chance.random() < 0.2:
            over["reach_removed"] = [_LAPSED]
        if chance.random() < (0.8 if mostly_gone else 0.1):
            if chance.random() < 0.6:
                over |= GONE
            else:
                over["expires_at"] = PAST
        rows.append(memory(key, **over))
    return rows


@pytest.mark.parametrize("seed", [1, 2])
async def test_leaving_out_unadmitted_ends_keeps_every_pair_the_judge_shows(
    local: KeptCH, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Fails when the read drops a pair `unserved_ends` would show: the pairs each caller is
    shown are those of an unfiltered read under the same judge."""
    chance = random.Random(seed)
    held = [f"held-{n}" for n in range(60)]
    gone = [f"gone-{n}" for n in range(90)]
    await local.insert(
        "loom.memory",
        [r for k in held for r in _random_rows(chance, k, False)]
        + [r for k in gone for r in _random_rows(chance, k, True)],
    )
    await local.insert(
        "loom.operator_edges",
        [link(chance.choice(held + gone), chance.choice(gone)) for _ in range(400)],
    )
    await local.insert(
        "loom.label_sets",
        [
            {"org": "o", "namespace": _SHADOW, "label_set_id": i, "input_namespaces": e}
            for i, e in _ENTRIES.items()
        ],
    )
    monkeypatch.setattr(reads, "_default_client", lambda: local)
    _as_caller(monkeypatch, _EVERY_ROW)
    every_pair = await _every_pair(local, monkeypatch)
    left_out = 0
    for name, caller in _CALLERS.items():
        _as_caller(monkeypatch, caller)
        read = await _pairs(local)
        unserved = await unserved_ends("o", "team", {k for pair in every_pair for k in pair})
        shown = [pair for pair in every_pair if unserved.isdisjoint(pair)]
        assert shown, name
        assert [pair for pair in read if unserved.isdisjoint(pair)] == shown, name
        left_out += len(every_pair) - len(read)
    assert left_out > 0
