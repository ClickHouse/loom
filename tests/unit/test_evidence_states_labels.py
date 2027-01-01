"""A skill's evidence state reads each memory under the request's label scope of the
namespace it is cited in (`evidence_states.memory_states`), the scope
`id_liveness.resolve_live` resolves it under. A memory stored in the namespace's derived
shadow answers its own state, its contradiction, upstream and out-of-date marks included,
to a reader whose scope reads its label set, and `gone` to one whose scope does not, with
the statements, the reads beside them, the withheld store figures and the audit-label
notes of a memory no row holds. A state is `gone` exactly where
`id_liveness.live_or_merged` finds nothing: for a version only an open publication request
lets in, and for an id held under two keys whose newer head is rejected or redacted or is
one the scope leaves out. The head reads are the store's own statements on
clickhouse-local over `loom.memory` (skipped without the binary), or, under the Postgres
authority, fakes of its two statements that apply the scope they are handed; the
corrections, upstream, code link and event reads are fakes that record what they are
asked.

A defect these fail on: a head read that reads no derived shadow, so a labelled memory its
reader's scope reads answers `gone` while `live_or_merged` finds it; a head read that
takes a row the scope leaves out, such as a newer head at a second key carrying a removal
the reader does not hold; a shadow head whose corrections are read under the shadow's name,
or whose contradiction, upstream or out-of-date mark is matched under the name it is
stored in and not the namespace it is cited in; a hidden memory whose statements, reads
beside, withheld store figures or audit-label notes differ from those of a memory that does
not exist; a version a publication request lets in that the liveness read finds and the
state read answers `gone`, under either authority; and an id that lives at one key and
reads `gone` from a newer rejected or redacted head at another.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.memory.app import code_state, event_ref_reads, evidence_states, id_liveness, upstream
from server.memory.app.code_link_reads import head_of
from server.memory.app.code_state import CodeStateOut
from server.memory.store import IdHead, code_links, pg_memory, reads
from server.memory.store import user_corrections as user_corrections_store
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
SET, OTHER_SET = 7, 8
SHA = "c" * 64
NOW = datetime(2030, 3, 1, 12, 0, 0)
REMOVAL = "finance#0:default_label"
# A memory of the namespace itself, and four labelled ones in its shadow: one superseded,
# one two people said is wrong, one whose upstream changed and one whose code link is stale.
PLAIN, SUPERSEDED, CONTRADICTED, UPSTREAM, STALE = (str(uuid.UUID(int=n)) for n in range(1, 6))
LABELLED = (SUPERSEDED, CONTRADICTED, UPSTREAM, STALE)
ASKED = [(NS, PLAIN), *((NS, mid) for mid in LABELLED)]
# An id held under two keys of the namespace: its older head lives, its newer one does not.
TWICE = str(uuid.UUID(int=6))

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _columns(
    mid: str,
    key: str,
    *,
    labelled: bool,
    status: str = "active",
    version: int = 1,
    removed: tuple[str, ...] = (),
    label: int = SET,
) -> dict[str, Any]:
    """A head's columns: in the shadow under `label` when `labelled`, else in the
    namespace, with the removal entries `removed`."""
    return {
        "org": ORG,
        "namespace": SHADOW if labelled else NS,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": mid,
        "memory_type": "semantic",
        "value": "text",
        "version": version,
        "status": status,
        "content_sha256": SHA,
        "input_namespaces": ["r#0:default_label"] if labelled else [],
        "label_set_id": label if labelled else 0,
        "reach_removed": list(removed),
    }


def _insert(mid: str, key: str, *, redacted: bool = False, **head: Any) -> str:
    row = _columns(mid, key, labelled=mid in LABELLED, **head)
    values = [str(v) if isinstance(v, int) else repr(v) for v in row.values()]
    values.append("now()" if redacted else "NULL")
    return (
        f"INSERT INTO loom.memory ({', '.join([*row, 'redacted_at'])}) VALUES ({', '.join(values)})"
    )


PLAIN_ROW = _insert(PLAIN, "k-plain")
LABELLED_ROWS = (
    _insert(SUPERSEDED, "k-superseded", status="superseded"),
    _insert(CONTRADICTED, "k-contradicted"),
    _insert(UPSTREAM, "k-upstream"),
    _insert(STALE, "k-stale"),
)


class _Beside:
    """The reads beside the heads, each recording what it is asked: corrections, stored
    under the namespace a session writes to, by two people of key `k-contradicted`; an
    upstream change at key `k-upstream`; a stale code link of the row at key `k-stale`;
    and no merged or closed PR or issue."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[tuple[str, Any]] = []

        async def contradicted(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
            self.asked.append(("corrections", namespace))
            if namespace != NS:
                return []
            return [
                {"memory_key": "k-contradicted", "memory_sha256": SHA, "author": who}
                | {"last_at": NOW, "first_at": NOW}
                for who in ("ana@example.com", "bo@example.com")
            ]

        async def notes(
            org: str, refs: Any, *, scope: Any, op: str = ""
        ) -> dict[upstream.RowRef, upstream.RowNotes]:
            self.asked.append(("upstream", sorted(refs)))
            return {
                ref: upstream.RowNotes("changed") for ref in refs if ref.memory_key == "k-upstream"
            }

        async def code(op: str, org: str, rows: Any, **_: Any) -> dict[str, CodeStateOut]:
            self.asked.append(("code", sorted((r.namespace, str(r.memory_id)) for r in rows)))
            stale = CodeStateOut("changed", "deadbeef", (), [], 0)
            return {
                code_links.stored_at(head_of(r)): stale for r in rows if r.memory_key == "k-stale"
            }

        async def events(org: str, rows: Any, **_: Any) -> list[Any]:
            self.asked.append(("events", sorted(r["memory_id"] for r in rows)))
            return [None] * len(rows)

        monkeypatch.setattr(user_corrections_store, "contradicted", contradicted)
        monkeypatch.setattr(upstream, "notes_for_rows", notes)
        monkeypatch.setattr(code_state, "read_states", code)
        monkeypatch.setattr(event_ref_reads, "guidance_event_flags", events)


class _Read:
    """One reader's states of the pairs asked, under a label scope: the states, what
    `live_or_merged` answers, the statements and parameters the state read sent, what it
    asked the reads beside, whether the request held its store figures back, whether it
    noted a labelled row and the labels it noted for its audit rows."""

    def __init__(
        self, states: dict[tuple[str, str], str], live: dict[tuple[str, str], bool]
    ) -> None:
        self.states, self.live = states, live
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.beside: list[tuple[str, Any]] = []
        self.withheld = self.noted = False
        self.labels: dict[tuple[str, str, str], list[dict[str, Any]]] = {}


async def _states(
    monkeypatch: pytest.MonkeyPatch,
    asked: list[tuple[str, str]],
    ch: RecordedCH | None = None,
    **scope: Any,
) -> _Read:
    """The states and liveness of `asked` under a scope of `scope`'s fields, over the
    store the test wired, with the request's marks and the statements the state read
    sent to `ch`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=ORG, **scope)

    async def labelled(org: str) -> bool:
        return True

    label_scope.install(load, labelled)
    beside = _Beside(monkeypatch)
    work = request_work.RequestWork()
    with request_work.bind(work):
        states = await evidence_states.memory_states(ORG, asked, strong=False)
    sent = [] if ch is None else [(sql, params) for sql, params, _ in ch.answers]
    out = _Read(states, await id_liveness.live_or_merged(ORG, asked, strong=False))
    out.statements, out.beside, out.withheld = sent, beside.asked, work.store_parts_withheld
    out.noted, out.labels = work.labelled_noted, dict(work.row_labels)
    return out


async def _read(
    monkeypatch: pytest.MonkeyPatch, *rows: str, asked: list[tuple[str, str]] = ASKED, **scope: Any
) -> _Read:
    """`_states` over a ClickHouse store holding `rows`."""
    ch = RecordedCH(ddl("memory"), *rows)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    return await _states(monkeypatch, asked, ch, **scope)


@needs_clickhouse
async def test_a_reader_of_the_label_set_reads_each_labelled_memory_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the head read reads no derived shadow: every labelled memory then reads
    `gone` though `live_or_merged` finds it. Fails too when a shadow head's corrections
    are read under the shadow's name, where no session records one, or when its marks are
    matched under the shadow's name and not the namespace it is cited in."""
    got = await _read(monkeypatch, PLAIN_ROW, *LABELLED_ROWS, shadows={SHADOW: (SET,)})
    assert got.states == {
        (NS, PLAIN): evidence_states.AVAILABLE,
        (NS, SUPERSEDED): evidence_states.SUPERSEDED,
        (NS, CONTRADICTED): evidence_states.CONTRADICTED,
        (NS, UPSTREAM): evidence_states.UPSTREAM_CHANGED,
        (NS, STALE): evidence_states.OUT_OF_DATE,
    }
    assert got.live == {pair: state != evidence_states.GONE for pair, state in got.states.items()}
    assert ("corrections", NS) in got.beside
    assert ("corrections", SHADOW) not in got.beside
    # The labelled heads it read are noted for the request's audit rows.
    assert got.noted
    assert {mid for _, _, mid in got.labels} >= set(LABELLED)


@needs_clickhouse
@pytest.mark.parametrize(
    "shadows",
    [{}, {SHADOW: (OTHER_SET,)}],
    ids=["reads no set of the shadow", "reads another set of the shadow"],
)
async def test_a_reader_without_the_label_set_reads_them_as_missing(
    monkeypatch: pytest.MonkeyPatch, shadows: dict[str, tuple[int, ...]]
) -> None:
    """Fails when the state of a memory the reader's scope leaves out, or the statements,
    the reads beside, the withheld store figures or the audit-label notes of its read,
    differ from those of a memory that does not exist."""
    hidden = await _read(monkeypatch, PLAIN_ROW, *LABELLED_ROWS, shadows=shadows)
    missing = await _read(monkeypatch, PLAIN_ROW, shadows=shadows)
    assert hidden.states == {
        (NS, PLAIN): evidence_states.AVAILABLE,
        **{(NS, mid): evidence_states.GONE for mid in LABELLED},
    }
    assert hidden.live == {pair: pair[1] == PLAIN for pair in ASKED}
    assert (hidden.states, hidden.live) == (missing.states, missing.live)
    assert hidden.statements == missing.statements
    assert hidden.beside == missing.beside
    assert hidden.withheld == missing.withheld
    assert (hidden.noted, hidden.labels) == (missing.noted, missing.labels) == (False, {})


@needs_clickhouse
async def test_a_version_only_a_publication_request_lets_in_reads_gone_to_both_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the liveness read lets in the version an open publication request names
    and the state read leaves it out: the evidence reads `gone` with `available` true
    from the publish's check. A skill's evidence is read beside the skill, where a request
    holder reads as any other reader does."""
    requested = {SHADOW: (RequestedRow(SUPERSEDED, SET, SHA, "elsewhere"),)}
    got = await _read(monkeypatch, PLAIN_ROW, *LABELLED_ROWS, requested=requested)
    assert got.states[(NS, SUPERSEDED)] == evidence_states.GONE
    assert got.live == {pair: state != evidence_states.GONE for pair, state in got.states.items()}


@needs_clickhouse
async def test_a_newer_head_the_scope_leaves_out_at_a_second_key_decides_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the state is read from a head the reader's scope leaves out: the id is
    held under two keys, and its newer head, superseded, carries a removal the reader does
    not hold. `resolve_live` finds the id through the older head, which the reader reads,
    so the state is that head's, as for a reader of a namespace where the newer key does
    not exist."""
    rows = (
        _insert(TWICE, "k-old"),
        _insert(TWICE, "k-new", status="superseded", version=2, removed=(REMOVAL,)),
    )
    got = await _read(monkeypatch, *rows, asked=[(NS, TWICE)], unheld={NS: (REMOVAL,)})
    alone = await _read(monkeypatch, rows[0], asked=[(NS, TWICE)], unheld={NS: (REMOVAL,)})
    assert got.states == alone.states == {(NS, TWICE): evidence_states.AVAILABLE}
    assert got.live == alone.live == {(NS, TWICE): True}


@needs_clickhouse
@pytest.mark.parametrize("ended", ["rejected", "redacted"])
async def test_an_id_that_lives_at_one_key_is_read_at_it(
    monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """Fails when an id held under two keys is classified by its newest head while that
    head is rejected or redacted and the older one lives: the state reads `gone` where
    `live_or_merged` finds the memory through the live key."""
    newer = {"status": "rejected"} if ended == "rejected" else {"redacted": True}
    rows = (_insert(TWICE, "k-old"), _insert(TWICE, "k-new", version=2, **newer))
    got = await _read(monkeypatch, *rows, asked=[(NS, TWICE)])
    assert got.states == {(NS, TWICE): evidence_states.AVAILABLE}
    assert got.live == {(NS, TWICE): True}


# The Postgres authority's heads: the namespace's memory, a labelled one under the set the
# reader reads, and a labelled one under a set only a publication request lets in.
REQUESTED = str(uuid.UUID(int=7))
PG_HEADS = (
    _columns(PLAIN, "k-plain", labelled=False),
    _columns(SUPERSEDED, "k-superseded", labelled=True, status="superseded"),
    _columns(REQUESTED, "k-requested", labelled=True, label=OTHER_SET),
)


async def test_under_the_postgres_authority_both_reads_take_the_scope_less_requested_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, under the Postgres authority, the liveness read or the state read binds
    a scope other than the request's less its requested versions: a labelled memory the
    reader's set reads must answer its own state, and a version only a publication request
    lets in must read `gone` to both, or the two disagree. The fakes apply the scope they
    are handed as their statements do: the liveness read binds the whole condition, and
    the head read returns the heads of the names the scope reads for `admits` to judge."""
    handed: list[tuple[str, LabelScope]] = []

    async def live_heads(
        org: str, ids: Any, label: LabelScope, *, own_actor: str = ""
    ) -> list[IdHead]:
        handed.append(("live_heads", label))
        return [
            IdHead(
                namespace=h["namespace"],
                memory_id=h["memory_id"],
                tombstoned_at=None,
                status=h["status"],
                redacted=False,
                label_set_id=h["label_set_id"],
                input_namespaces=tuple(h["input_namespaces"]),
                content_sha256=h["content_sha256"],
            )
            for h in PG_HEADS
            if h["memory_id"] in ids and label_scope.admits(h, label, table="loom.memory")
        ]

    async def scoped_heads_by_ids(
        org: str, namespace: str, label: LabelScope, ids: Any
    ) -> list[dict[str, Any]]:
        handed.append(("scoped_heads_by_ids", label))
        names = label_scope.read_names(label, table="loom.memory")
        return [
            h | {"confidence": 1.0, "pinned": False, "created_at": NOW}
            for h in PG_HEADS
            if h["memory_id"] in ids and h["namespace"] in names
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_heads", live_heads)
    monkeypatch.setattr(pg_memory, "scoped_heads_by_ids", scoped_heads_by_ids)
    requested = {SHADOW: (RequestedRow(REQUESTED, OTHER_SET, SHA, "elsewhere"),)}
    asked = [(NS, PLAIN), (NS, SUPERSEDED), (NS, REQUESTED)]
    got = await _states(monkeypatch, asked, shadows={SHADOW: (SET,)}, requested=requested)
    assert got.states == {
        (NS, PLAIN): evidence_states.AVAILABLE,
        (NS, SUPERSEDED): evidence_states.SUPERSEDED,
        (NS, REQUESTED): evidence_states.GONE,
    }
    assert got.live == {pair: state != evidence_states.GONE for pair, state in got.states.items()}
    # Each statement was handed the request's scope of the namespace, with its shadow set
    # and no requested version.
    assert {name for name, _ in handed} == {"live_heads", "scoped_heads_by_ids"}
    for _, label in handed:
        assert (label.targets, label.shadows, label.requested) == ((NS,), {SHADOW: (SET,)}, {})
