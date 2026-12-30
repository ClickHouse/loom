"""A served row's trust, review and date fields come from its key's head as the request may
read it.

A labelled row is stored in its target's derived shadow (`naming.shadow_of`) under its key,
which holds one head there: a version written later under another label set replaces the
version a read served. memory.timeline, memory.related and search add each served row's
trust and review fields from its key's current head, read after the row
(`reads.guidance_heads`), and search dates a row for its window by that head
(`reads.row_dates`). That read takes the request's label condition: a head written under a
set the request does not read is not read, and the row answers as one whose head is gone,
with the same fields and in the same statements. A parked search page's label test reads
every head and judges each itself (`reads.judged_heads`).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.core.seal import SEALED
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.api.models_temporal import MemoryTimelineInput
from server.memory.app import curation, decision_trust, for_file
from server.memory.app.search import guidance
from server.memory.domain.fact_scope import ServeLine
from server.memory.store import reads
from server.memory.store.rows import IDENTITY_COLUMNS
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl
from tests.unit.memory_rows import sealed

_SHADOW = shadow_of("n")
_KEY = ("o", _SHADOW, "a", "-", "-", "d1")
_SHA = "a" * 64
_BEN = "human:ben"
# A removal entry of `n`'s rows the request does not hold.
_REMOVED = "e1#4:everyone"

# A head read's bound for clickhouse-local, which starts a process for each statement.
_SLOW = 60.0

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _version(
    version: int,
    set_id: int,
    *,
    key: str = "d1",
    namespace: str = _SHADOW,
    memory_id: str = "00000009-0000-0000-0000-000000000000",
    verified_by: str = "",
    actor: str = "",
    removed: tuple[str, ...] = (),
) -> str:
    """One version of the decision `key`, stored in `namespace` under the label set
    `set_id`, with the body `_SHA`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, content_sha256, label_set_id,"
        f" reach_removed, verified_by, actor) VALUES ('o', '{namespace}', 'a', '-', '-',"
        f" '{key}', '{memory_id}', 'decision', '{key}', {version}, 'active', '{_SHA}',"
        f" {set_id}, {list(removed)!r}, '{verified_by}', '{actor}')"
    )


def _loads(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    """A loader whose scope of any targets reads what `scope` names."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def reads_set_7(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request reads the set 7 of `n`'s shadow, and no other."""
    _loads(monkeypatch, LabelScope(targets=None, shadows={_SHADOW: (7,)}))


def _stored(monkeypatch: pytest.MonkeyPatch, *setup: str) -> RecordedCH:
    """`loom.memory` holding the rows `setup` inserts, as every head read finds it."""
    ch = RecordedCH(ddl("memory"), *setup)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    return ch


@needs_clickhouse
async def test_a_head_written_under_a_set_the_request_does_not_read_is_no_head(
    monkeypatch: pytest.MonkeyPatch, reads_set_7: None
) -> None:
    """The decision's version under the set 7 is its head, then a version under the set 9,
    which the request does not read, replaces it: the head read finds no head, as for a key
    with no row. A read with no label condition passes the new head on and fails on
    `[(2, 9, 'human:ben')] == []`."""
    ch = _stored(monkeypatch, _version(1, 7))
    heads = await reads.guidance_heads([_KEY])
    assert [(h["version"], h["label_set_id"]) for h in heads.values()] == [(1, 7)]
    assert list(await reads.row_dates([_KEY])) == [_KEY]
    ch.setup.append(_version(2, 9, verified_by=_BEN))
    heads = await reads.guidance_heads([_KEY])
    assert [(h["version"], h["label_set_id"], h["verified_by"]) for h in heads.values()] == []
    assert await reads.row_dates([_KEY]) == {}


@needs_clickhouse
async def test_the_head_read_keeps_the_request_s_own_rows_and_no_requested_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request reads the set 8 only on the rows it wrote (`own_only`), and an open
    publication request lets it read one version of `d2` under the set 5. The head read is
    on `loom.memory`'s rules, beside the rows an answer serves: it keeps the request's own
    row of the set 8 and leaves out the requested version, which no search or timeline
    serves. A read that names no table leaves out the own row too and fails on `[] ==
    ['d1']`; one that keeps the requested version, or takes no label condition, fails on
    `['d1', 'd2'] == ['d1']`."""
    ana = "human:ana"
    requested = RequestedRow("00000002-0000-0000-0000-000000000000", 5, _SHA, "n")
    _loads(
        monkeypatch,
        LabelScope(
            targets=None,
            own_only={_SHADOW: frozenset({8})},
            own_actor=ana,
            requested={_SHADOW: (requested,)},
        ),
    )
    _stored(
        monkeypatch,
        _version(3, 8, actor=ana),
        _version(4, 5, key="d2", memory_id=requested.memory_id),
    )
    keys = [_KEY, (*_KEY[:5], "d2")]
    assert sorted(k[-1] for k in await reads.guidance_heads(keys)) == ["d1"]


@needs_clickhouse
async def test_a_target_head_carrying_a_removal_the_request_does_not_hold_is_no_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of the target itself whose head carries a removal entry the request does not
    hold is left out too. A read with no label condition fails on `[('n', 'd1')] == []`."""
    _loads(monkeypatch, LabelScope(targets=None, unheld={"n": (_REMOVED,)}))
    _stored(monkeypatch, _version(1, 0, namespace="n", removed=(_REMOVED,)))
    key = ("o", "n", "a", "-", "-", "d1")
    assert [k[1::4] for k in await reads.guidance_heads([key])] == []


def _event() -> dict[str, Any]:
    """The decision `d1` as memory.timeline's read serves it: its version under the set 7,
    stored in `n`'s shadow."""
    return {
        "memory_key": "d1",
        "memory_type": "decision",
        "content_excerpt": "d1",
        "version": 1,
        "source_class": "",
        "valid_at": None,
        "created_at": datetime(2026, 1, 1),
        "namespace": _SHADOW,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "label_set_id": 7,
        "reach_removed": [],
        "total_matching": 1,
    }


async def _timeline(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    """memory.timeline of `d1`, its read serving `_event`: the answer's events and the
    (key, version, attestation) of each head its trust fields are computed from."""

    async def rows(**_: Any) -> list[dict[str, Any]]:
        return [_event()]

    async def no_per_item(*_: Any) -> Any:
        return curation._PerItemEvents()

    trusted: list[tuple[str, int, str]] = []

    async def apply_page_trust(org: str, pairs: Any, **_: Any) -> None:
        trusted.extend((r["memory_key"], int(r["version"]), r["verified_by"]) for _m, r in pairs)

    monkeypatch.setattr(curation, "fetch_timeline", rows)
    monkeypatch.setattr(curation, "_per_item_events", no_per_item)
    monkeypatch.setattr(decision_trust, "apply_page_trust", apply_page_trust)
    out = await curation.handle_memory_timeline(
        MemoryTimelineInput(org="o", namespace="n", agent="a", tags=["ops"])
    )
    return [e.model_dump() for e in out.events], trusted


@needs_clickhouse
async def test_a_timeline_event_takes_no_trust_field_from_a_head_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, reads_set_7: None
) -> None:
    """The timeline served the decision's version under the set 7; the key's head is now a
    version under the set 9, which a person attested. The event answers as it does when
    the key has no head: the same fields, the same statements. A head read with no label
    condition lends the event that version's attestation and fails on
    `[('d1', 2, 'human:ben')] == []`."""
    _stored(monkeypatch, _version(1, 7))
    _events, trusted = await _timeline(monkeypatch)
    assert trusted == [("d1", 1, "")]
    hidden = _stored(monkeypatch, _version(1, 7), _version(2, 9, verified_by=_BEN))
    events, trusted = await _timeline(monkeypatch)
    assert trusted == []
    missing = _stored(monkeypatch)
    assert await _timeline(monkeypatch) == (events, [])
    assert [sql for sql, _p, _r in hidden.answers] == [sql for sql, _p, _r in missing.answers]


def _hit() -> _MemorySearchHit:
    """A search hit of the decision `d1`'s version 1, whose row is stored in `n`'s shadow."""
    hit = _MemorySearchHit(
        memory_key="d1",
        memory_type="decision",
        content_excerpt="d1",
        distance=0,
        similarity=1,
        version=1,
    )
    hit._row_identity = ("a", "-", "-")
    hit._row_namespace = _SHADOW
    hit._row_content_sha256 = _SHA
    return hit


async def _served() -> list[_MemorySearchHit]:
    """The hits a fresh search of `n` keeps of `_hit` once its head is read."""
    asked = MemorySearchInput(org="o", namespace="n", query="d1")
    return await guidance.attach_search_guidance(
        asked, [_hit()], snapshot_only=True, timeout_s=_SLOW
    )


@needs_clickhouse
async def test_a_search_hit_whose_head_the_caller_cannot_read_answers_as_one_with_no_head(
    monkeypatch: pytest.MonkeyPatch, reads_set_7: None
) -> None:
    """Search served the decision's version under the set 7; its head is now a version of
    the same body under the set 9, which a person attested. The hit is dropped, as one
    whose head is gone is. A head read with no label condition keeps the hit on that
    version's evidence, its attestation and memory id among it, and fails on `[2] == []`."""
    _stored(monkeypatch, _version(1, 7))
    assert [h._guidance_head_version for h in await _served()] == [1]
    _stored(monkeypatch, _version(1, 7), _version(2, 9, verified_by=_BEN))
    assert [h._guidance_head_version for h in await _served()] == []
    _stored(monkeypatch)
    assert await _served() == []


@needs_clickhouse
async def test_a_parked_page_still_withholds_a_row_by_the_head_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parked page tests each fact row on its head under the reading caller's condition
    (`guidance._label_denied`), so it reads the head that condition leaves out: a target
    row whose head carries a removal the caller does not hold is withheld, a row whose
    stored version the hit does not name included, which no other check drops. A label test
    that read only the heads the caller may read would find no head and pass the target
    row, failing on `set() == {0}`, and serving the row, on `[0] == []`."""
    _loads(monkeypatch, LabelScope(targets=None, unheld={"n": (_REMOVED,)}))
    _stored(monkeypatch, _version(1, 0, namespace="n", removed=(_REMOVED,)))
    hit = _hit()
    hit._row_namespace, hit.version = "n", 0
    asked = MemorySearchInput(org="o", namespace="n", query="d1")
    assert await guidance.label_withheld(asked, [hit], timeout_s=_SLOW) == {0}
    page = await guidance.attach_search_guidance(
        asked, [hit], parked=True, snapshot_only=True, timeout_s=_SLOW
    )
    assert [h.version for h in page] == []


async def test_the_postgres_head_read_takes_the_request_s_condition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the head read adds the request's condition after the
    six key arrays, on `loom.memory`'s rules (the writer term of an own-only set) and with
    no requested version; the parked page's label test reads with none. A read with no
    condition fails on the first assertion."""
    sent: list[tuple[str, list[Any]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, list(args)))
        return []

    ana = "human:ana"
    requested = RequestedRow("00000002-0000-0000-0000-000000000000", 5, _SHA, "n")
    scope = LabelScope(
        targets=None,
        shadows={_SHADOW: (7,)},
        own_only={_SHADOW: frozenset({8})},
        own_actor=ana,
        requested={_SHADOW: (requested,)},
    )
    _loads(monkeypatch, scope)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    arrays: list[Any] = [[part] for part in _KEY]
    bound = list(arrays)
    where = label_scope.pg_namespaces(
        label_scope.without_requested(replace(scope, targets=("n",))),
        label_scope.binder(bound),
        alias="c",
        table="loom.memory",
    )
    assert "c.row->>'actor'" in where and "uuid[]" not in where
    assert await reads.guidance_heads([_KEY]) == {}
    (scoped, args) = sent.pop()
    assert scoped.endswith(f"WHERE {where}") and args == bound
    assert await reads.row_dates([_KEY]) == {}
    assert sent.pop() == (scoped, args)
    assert await reads.judged_heads([_KEY]) == {}
    (judged, judged_args) = sent.pop()
    assert "WHERE" not in judged.rsplit("USING", 1)[1] and judged_args == arrays


@needs_clickhouse
async def test_a_parked_page_withholds_a_row_whose_head_only_a_publication_request_lets_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request reads the set 7, and an open publication request lets it read the
    decision's version under the set 9, which is now the key's head. A fresh search reads
    no requested version, so it drops the hit as one whose head is gone; a parked page's
    label test judges the head it reads the same way (`label_scope.without_requested`). A
    test under the scope that lets the requested version in passes the row and fails on
    `set() == {0}`."""
    requested = RequestedRow("00000009-0000-0000-0000-000000000000", 9, _SHA, "n")
    _loads(
        monkeypatch,
        LabelScope(targets=None, shadows={_SHADOW: (7,)}, requested={_SHADOW: (requested,)}),
    )
    _stored(monkeypatch, _version(1, 7), _version(2, 9))
    assert await _served() == []
    asked = MemorySearchInput(org="o", namespace="n", query="d1")
    assert await guidance.label_withheld(asked, [_hit()], timeout_s=_SLOW) == {0}


def _requested_scope(monkeypatch: pytest.MonkeyPatch) -> str:
    """The request may read the decision's version an open publication request names, and
    nothing else of `n`'s shadow: that version's memory id."""
    requested = RequestedRow("00000002-0000-0000-0000-000000000000", 5, _SHA, "n")
    _loads(monkeypatch, LabelScope(targets=None, requested={_SHADOW: (requested,)}))
    return requested.memory_id


async def test_a_requested_version_memory_for_file_serves_keeps_its_row_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.for_file serves its holder a version an open publication request lets in, and
    under the Postgres authority checks each row it read against its key's head
    (`for_file.current_file_rows`) under the condition that read rendered: the requested
    version keeps its row and takes its head's columns. A head check that reads no
    requested version finds no head, drops the row as stale and fails on `([], 1)`; a read
    beside a code answer renders none, and its head check reads none."""
    mid = _requested_scope(monkeypatch)
    row = sealed({"memory_type": "decision", "status": "active", "verified_by": _BEN})
    del row[SEALED]
    head = {
        **dict(zip(IDENTITY_COLUMNS, _KEY, strict=True)),
        "memory_id": mid,
        "version": 3,
        "content_sha256": _SHA,
        "procedural": False,
        "row": row,
        "content_key": None,
    }

    async def fetch(sql: str, *args: Any) -> list[Any]:
        # Postgres finds the head only under a condition that names the requested version.
        return [head] if any(isinstance(a, list) and UUID(mid) in a for a in args) else []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    served = {
        **dict(zip(IDENTITY_COLUMNS[1:], _KEY[1:], strict=True)),
        "memory_id": mid,
        "version": 3,
        "content_sha256": _SHA,
        "status_text": "active",
    }
    kept, dropped = await for_file.current_file_rows("o", [served], requested=True)
    assert (dropped, [(r["memory_id"], r["verified_by"]) for r in kept]) == (0, [(mid, _BEN)])
    assert await for_file.current_file_rows("o", [served], requested=False) == ([], 1)


@needs_clickhouse
async def test_memory_for_file_hands_the_trust_read_its_rows_with_every_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.for_file reads each row from ClickHouse (`for_file._rows_for`) with every
    column a decision's trust fields are folded from, its status as `status_text`. The
    trust read takes the rows as read (`decision_trust._lacks_facts`), so it reads no head
    beside them, and a version an open publication request let in keeps its trust fields.
    A row handed over without `status` is read again at its key's head, which leaves that
    version out, and fails on `[True] == [False]`."""
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, content_sha256, files,"
        " verified_by, actor) VALUES ('o', 'n', 'a', '-', '-', 'd1',"
        " '00000009-0000-0000-0000-000000000000', 'decision', '\"d1\"', 1, 'active',"
        f" '{_SHA}', ['src/a.py'], '{_BEN}', '{_BEN}')",
    )
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    linked: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    linked.set_result({})
    asked = MemoryForFileInput(org="o", namespace="n", path="src/a.py")
    # the read takes a task; a settled future answers it the same
    rows = await for_file._rows_for(
        asked,
        "n",
        "src/a.py",
        [],
        linked,  # type: ignore[arg-type]
        line=ServeLine(),
    )
    assert [r["memory_key"] for r in rows] == ["d1"]
    lacking: list[bool] = []

    async def trust(org: str, rows: list[Any], **_: Any) -> dict[str, Any]:
        lacking.extend(decision_trust._lacks_facts(r) for r in rows)
        return {}

    monkeypatch.setattr(for_file, "trust_fields", trust)
    await for_file.guided_file_rows("o", rows)
    assert lacking == [False]
