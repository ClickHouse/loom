"""`knowledge.update_metadata` with `confirm` beside a metadata edit: the answer's open
marks are the ones the edit's effects read once they ran, the confirm's only when the
effects were deferred, and a row the head refuses writes nothing of the confirm. The
confirm's plan, its write and the effects are fakes over the in-memory document store,
but at a derived shadow address, where the confirm and the effects read the open marks on
clickhouse-local.

A defect these fail on: a mark the effects closed answered both cleared and open, a
confirm stored while the answer (or the 409) says nothing of the call was, or an answer
that names a mark the caller is not served."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_anchors import ConfirmIn, MarkRef
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import anchoring, document_effects, marks_confirm, source_claims
from server.knowledge.app import writes as kh
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan
from server.knowledge.app.marks_confirm import ConfirmPlan, ConfirmResult
from server.knowledge.domain import marks, sections
from server.knowledge.store import document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity, DocRow, EpisodeLabel
from server.knowledge.store.pg_documents import HeadMoved
from server.memory.domain.labels import Pair
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal
from tests.unit.test_knowledge_delete_looks_again import _upsert
from tests.unit.test_knowledge_guarded_writes import _postgres_at_the_row
from tests.unit.test_knowledge_write_claims import _Claimed
from tests.unit.test_knowledge_write_overtaken import URI
from tests.unit.test_marks_confirm import _change

SEEN = "a1b2c3d4e5f6"
AUTH = MarkRef(mark_id="m-auth", section="Auth", cause="code", parts=["src/auth.py#verify"])
# a mark on an automatic anchor, which the call's `auto_anchors: false` closes
BILLING = MarkRef(mark_id="m-billing", section="Billing", cause="code", parts=["charge"])
SHADOW_TEXT = "# Guide\n\n## Auth\n\nCall verify.\n"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """A document at revision 1, written before the test's write."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    return store


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[ConfirmPlan]:
    """The confirm clears Auth and leaves Billing open; the plans written are listed."""
    plan = ConfirmPlan(
        [ConfirmResult(0, "Auth", AUTH.mark_id, "cleared", state="changed")],
        False,
        cleared=[AUTH],
        still_open=[BILLING],
    )
    written: list[ConfirmPlan] = []

    async def plan_confirm(*_a: Any, **_k: Any) -> ConfirmPlan:
        return plan

    async def apply(p: ConfirmPlan | None) -> None:
        if p is not None:
            written.append(p)

    monkeypatch.setattr(marks_confirm, "plan_confirm", plan_confirm)
    monkeypatch.setattr(marks_confirm, "apply", apply)
    return written


def _confirm_and_switch_off(**more: Any) -> Any:
    body = KnowledgeUpdateMetadataInput(
        org="o",
        namespace="n",
        source_uri=URI,
        auto_anchors=False,
        confirm=[ConfirmIn(section="Auth", seen_commit=SEEN)],
        note="verify still checks the token first",
        **more,
    )
    return asyncio.run(kh.handle_knowledge_update_metadata(body))


@pytest.mark.parametrize("deferred", [False, True])
def test_the_open_marks_are_the_effects_unless_they_were_deferred(
    store: _Claimed,
    applied: list[ConfirmPlan],
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    """The effects close Billing (`auto_anchors_off`) after the confirm left it open: it
    is answered cleared and not open. Deferred effects closed nothing, so the marks are
    as the confirm left them."""
    effects = (
        AnchorOutcome(deferred=True)
        if deferred
        else AnchorOutcome(marks_cleared=[BILLING], marks_open=[])
    )

    async def after_publish_many(ctxs: Any) -> list[AnchorOutcome]:
        return [effects for _ in ctxs]

    monkeypatch.setattr(document_effects, "after_publish_many", after_publish_many)
    out = _confirm_and_switch_off()
    assert (out.outcome, out.written, out.updated, out.auto_anchors) == (
        "updated",
        True,
        True,
        False,
    )
    assert [r.result for r in out.confirm_results] == ["cleared"]
    assert len(applied) == 1 and store.documents[URI].auto_anchors_off
    if deferred:
        assert (out.marks_cleared, out.marks_open) == ([AUTH], [BILLING])
    else:
        assert (out.marks_cleared, out.marks_open) == ([AUTH, BILLING], [])


@pytest.mark.parametrize("guarded", [True, False])
def test_a_row_the_head_refuses_writes_nothing_of_the_confirm(
    store: _Claimed,
    applied: list[ConfirmPlan],
    monkeypatch: pytest.MonkeyPatch,
    guarded: bool,
) -> None:
    """A writer that takes no claim moves the head as the row is committed: the guarded
    call answers a `conflict` that stored nothing, the unguarded one 409, and in both the
    confirm's marks and anchors are not written."""
    _postgres_at_the_row(store, monkeypatch)
    if guarded:
        out = _confirm_and_switch_off(expected_revision=1)
        assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
        assert (out.confirm_results, out.marks_cleared, out.marks_open) == ([], [], [])
    else:
        with pytest.raises(HeadMoved):
            _confirm_and_switch_off()
    assert applied == []
    assert store.documents[URI].revision == 2 and not store.documents[URI].auto_anchors_off


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.document_anchors
def test_a_confirm_beside_an_edit_at_a_shadow_address_answers_no_mark_its_caller_is_not_served(
    store: _Claimed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A labelled document of set 7, stored in the derived shadow, whose Auth section
    holds an open mark of the document of set 9 it was written over, which its writer,
    who reads both sets, rewrote under set 7: the wave carried the mark through the new
    parse, its episode withheld with set 9. A caller of set 7 alone confirms Auth and
    changes the title in one `knowledge.update_metadata`: the confirm, over the real open
    marks' read on clickhouse-local, answers `not_open`; the edit is stored and its
    effects plan over the same read, which holds the mark, and the answer leaves it out of
    `marks_open` and `marks_cleared`. Fails when the stored edit answers the effects' list
    of every open row at the address: the id, section and parts of the mark the confirm
    just said was not open."""
    shadow = naming.shadow_of("n")
    asyncio.run(_upsert(SHADOW_TEXT))
    doc = store.documents[URI].model_copy(update={"namespace": shadow, "label_set_id": 7})
    store.documents[URI] = doc
    kept = KeptCH(tmp_path, ddl("document_open_marks"), ddl("document_marks"))
    RecordingCH(strict=False).install(monkeypatch)
    monkeypatch.setattr(document_marks, "_default_client", lambda: kept)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (7,)})

    async def pair(org: str, namespace: str, uri: str) -> Pair[Any]:
        return Pair(served=store.documents[URI], hidden=(), live=(store.documents[URI],))

    async def no_records(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}  # no parse record: the confirm keys the text as a parse keys it

    planned: list[list[str]] = []

    async def revision(row: Any, *, wave: anchoring.WaveReads, **_: Any) -> RevisionPlan:
        held = wave.open_marks(row.org, row.namespace, row.source_uri)
        planned.append([m.mark_id for m in held])
        refs = [MarkRef(mark_id=m.mark_id, section=m.section_key, cause=m.cause) for m in held]
        outcome = AnchorOutcome(marks_open=refs)  # the edit leaves every open mark open
        return RevisionPlan(row.namespace, row.source_uri, anchors=[], parse=None, outcome=outcome)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(source_claims, "document_pair", pair)
    monkeypatch.setattr(document_parses, "records", no_records)
    monkeypatch.setattr(anchoring, "plan_revision", revision)
    left = marks.raise_parts(
        None,
        [_change("verify")],
        namespace=shadow,
        source_uri=URI,
        cause="code",
        section_key=sections.keyed(URI, SHADOW_TEXT, [])[1].key,
        section_path=("Guide", "Auth"),
        section_sha256="h",
        at=datetime(2026, 12, 1, 9, 0),
        mark_id="00000000-0000-4000-8000-0000000000c1",
    )
    assert left is not None
    withheld = DocRow(
        "o", DocIdentity("-", "-", "-"), "human:hal", {}, 1, EpisodeLabel((9, ()), True)
    )
    for table, row in (
        (document_marks.EPISODES, document_marks.mark_row(left, withheld)),
        (document_marks.OPEN, document_marks.open_row(left, withheld)),
    ):
        asyncio.run(document_marks.insert(table, [row]))
    body = KnowledgeUpdateMetadataInput(
        org="o",
        namespace="n",
        source_uri=URI,
        title="Guide, revised",
        confirm=[ConfirmIn(section="Auth", seen_commit=SEEN)],
        note="verify still checks the token first",
    )
    with acting_as(principal("writer", org="o", namespaces=("n",))):
        out = asyncio.run(kh.handle_knowledge_update_metadata(body))
    assert (out.outcome, out.written) == ("updated", True)
    assert [(r.result, r.mark_id) for r in out.confirm_results] == [("not_open", "")]
    assert planned == [[left.mark_id]]  # the effects ran, and planned over the mark
    assert (out.marks_open, out.marks_cleared) == ([], [])
