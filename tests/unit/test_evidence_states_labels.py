"""A skill's evidence state reads each memory under the request's label scope of the
namespace it is cited in (`evidence_states.memory_states`), the scope
`id_liveness.resolve_live` resolves it under. A memory stored in the namespace's derived
shadow answers its own state, its contradiction, upstream and out-of-date marks included,
to a reader whose scope reads its label set, and `gone` to one whose scope does not, with
the statements, the reads beside them and the withheld store figures of a memory no row
holds. A state is `gone` exactly where `id_liveness.live_or_merged` finds nothing, for a
version only an open publication request lets in too. The head reads are the store's own
statements on clickhouse-local over `loom.memory` (skipped without the binary); the
corrections, upstream, code link and event reads are fakes that record what they are
asked.

A defect these fail on: a head read that reads no derived shadow, so a labelled memory its
reader's scope reads answers `gone` while `live_or_merged` finds it; a head read that
takes a row the scope leaves out; a shadow head whose corrections are read under the
shadow's name, or whose contradiction, upstream or out-of-date mark is matched under the
name it is stored in and not the namespace it is cited in; a hidden memory whose
statements, reads beside or withheld store figures differ from those of a memory that does
not exist; and a version a publication request lets in that the liveness read finds and
the state read answers `gone`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.memory.app import code_state, event_ref_reads, evidence_states, id_liveness, upstream
from server.memory.app.code_state import CodeStateOut
from server.memory.store import reads
from server.memory.store import user_corrections as user_corrections_store
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
SET, OTHER_SET = 7, 8
SHA = "c" * 64
NOW = datetime(2030, 3, 1, 12, 0, 0)
# A memory of the namespace itself, and four labelled ones in its shadow: one superseded,
# one two people said is wrong, one whose upstream changed and one whose code link is stale.
PLAIN, SUPERSEDED, CONTRADICTED, UPSTREAM, STALE = (str(uuid.UUID(int=n)) for n in range(1, 6))
LABELLED = (SUPERSEDED, CONTRADICTED, UPSTREAM, STALE)
ASKED = [(NS, PLAIN), *((NS, mid) for mid in LABELLED)]


def _insert(mid: str, key: str, *, status: str = "active") -> str:
    labelled = mid != PLAIN
    namespace, entries, label = (SHADOW, ["r#0:default_label"], SET) if labelled else (NS, [], 0)
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, content_sha256, input_namespaces,"
        f" label_set_id) VALUES ('{ORG}', '{namespace}', 'a', '-', '-', '{key}', '{mid}',"
        f" 'semantic', 'text', 1, '{status}', '{SHA}', {entries!r}, {label})"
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
            return {str(r.memory_id): stale for r in rows if r.memory_key == "k-stale"}

        async def events(org: str, rows: Any, **_: Any) -> list[Any]:
            self.asked.append(("events", sorted(r["memory_id"] for r in rows)))
            return [None] * len(rows)

        monkeypatch.setattr(user_corrections_store, "contradicted", contradicted)
        monkeypatch.setattr(upstream, "notes_for_rows", notes)
        monkeypatch.setattr(code_state, "read_states", code)
        monkeypatch.setattr(event_ref_reads, "guidance_event_flags", events)


class _Read:
    """One reader's states of `ASKED` over a store holding `rows`, under a label scope of
    `scope`'s fields: the states, what `live_or_merged` answers, the statements and
    parameters the state read sent, what it asked the reads beside, and whether the
    request held its store figures back."""

    def __init__(
        self, states: dict[tuple[str, str], str], live: dict[tuple[str, str], bool]
    ) -> None:
        self.states, self.live = states, live
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.beside: list[tuple[str, Any]] = []
        self.withheld = False


async def _read(monkeypatch: pytest.MonkeyPatch, *rows: str, **scope: Any) -> _Read:
    ch = RecordedCH(ddl("memory"), *rows)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, org=ORG, **scope)

    async def labelled(org: str) -> bool:
        return True

    label_scope.install(load, labelled)
    beside = _Beside(monkeypatch)
    work = request_work.RequestWork()
    with request_work.bind(work):
        states = await evidence_states.memory_states(ORG, ASKED, strong=False)
    statements = [(sql, params) for sql, params, _ in ch.answers]
    out = _Read(states, await id_liveness.live_or_merged(ORG, ASKED, strong=False))
    out.statements, out.beside, out.withheld = statements, beside.asked, work.store_parts_withheld
    return out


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


@pytest.mark.parametrize(
    "shadows",
    [{}, {SHADOW: (OTHER_SET,)}],
    ids=["reads no set of the shadow", "reads another set of the shadow"],
)
async def test_a_reader_without_the_label_set_reads_them_as_missing(
    monkeypatch: pytest.MonkeyPatch, shadows: dict[str, tuple[int, ...]]
) -> None:
    """Fails when the state of a memory the reader's scope leaves out, or the statements,
    the reads beside or the withheld store figures of its read, differ from those of a
    memory that does not exist."""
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
