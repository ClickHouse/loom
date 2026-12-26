"""The record a finished answer leaves: its hash, the namespaces it read, the items its
reads verified and its audience; written only once every live replica runs the table's
migration, and never failing the answer. The answer's last event, the whole chat
response and `assistant.ask` say whether it was written. CH-free
(`tests/unit/ch_fake.py`)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.api.models import AssistantAskInput
from server.assistant.app import agent, answer_record, ask, completion, evidence, routes, runtime
from server.assistant.app.feedback import Labeler
from server.assistant.app.tools import Receipt
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.feedback import EPOCH, MAX_CITED_ITEMS, CitedItem, answer_digest
from server.assistant.store import feedback as feedback_store
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import instances
from server.llm.agent import CitationSpan, SearchResult
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG, HOME, READ = "acme", "support", "policies"
ASKER = Labeler(key="ada@example.com", kind="person", user_id="ada@example.com", actor="human:ada")
ANSWERED = datetime(2026, 3, 1, 12, 0, 0, 125000)
TEXT = (
    "The window is 30 days [memory:refunds/window@v3], per the policy "
    "[doc:kb://acme/refunds.md § Window, revision 4] and [memory:refunds/window@v3]."
)


def _receipt(op: str, arguments: dict[str, Any], result: dict[str, Any]) -> Receipt:
    return Receipt(op, arguments, result, "model_tool", 1)


RECEIPTS = [
    _receipt(
        "memory.get",
        {"namespace": READ, "memory_key": "refunds/window"},
        {"found": True, "memory_key": "refunds/window", "version": 3, "namespace": READ},
    ),
    _receipt(
        "knowledge.get",
        {"namespace": HOME, "source_uri": "kb://acme/refunds.md"},
        {
            "found": True,
            "source_uri": "kb://acme/refunds.md",
            "doc_id": "d-7",
            "revision": 4,
            "namespace": HOME,
            "sections": [{"section": "Window", "revision": 4}],
        },
    ),
]


def _ticket(**kw: Any) -> runtime.Ticket:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": HOME,
        "token": "t",
        "slot": 1,
        "asker": "",
        "answer_set": AnswerSet(HOME, (HOME, READ), audience="group:support-leads"),
        "reader_digest": "reader",
        "asker_labeler": ASKER,
    }
    return runtime.Ticket(**{**base, **kw})


def _answer(text: str = TEXT, receipts: list[Receipt] | None = None, **kw: Any) -> runtime.Answer:
    """An answer that streamed `text` after `receipts`, its citations checked as the
    answer's checks check them unless `kw` gives them."""
    read = list(RECEIPTS if receipts is None else receipts)
    # The record reads the receipts its final text was checked against.
    checked = evidence.Checked(citations=[], failures=[], unknown_names=[], receipts=tuple(read))
    state = agent.State(receipts=read, checked=checked)
    kw.setdefault("citations", evidence.verify(text, read))
    kw.setdefault("answer_set", AnswerSet(HOME, (HOME, READ)))
    return runtime.Answer(run_id=state.run_id, text=[text], state=state, **kw)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return RecordingCH().install(monkeypatch)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether every live replica runs the table's migration; True until a test says not."""
    at = [True]

    def every_live_replica_at(migration: int) -> bool:
        assert migration == feedback_store.ANSWER_FEEDBACK_MIGRATION
        return at[0]

    monkeypatch.setattr(instances, "every_live_replica_at", every_live_replica_at)
    return at


@pytest.fixture
def lost(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    ticks: list[int] = []
    monkeypatch.setattr(metrics, "record_answer_record_failure", lambda: ticks.append(1))
    return ticks


def test_a_finished_answer_keeps_its_hash_reads_verified_citations_and_audience() -> None:
    answer = _answer()
    event = answer_record.finished_answer(_ticket(), answer)
    assert (event.org, event.home, event.run_id) == (ORG, HOME, answer.run_id)
    assert event.answer_sha256 == answer_digest(TEXT)
    assert event.namespaces_read == (HOME, READ)
    assert event.audience == "group:support-leads"
    assert event.citations == (
        CitedItem("memory", READ, "refunds/window", 3, -1, True),
        CitedItem("document", HOME, "kb://acme/refunds.md", 4, -1, True, "d-7"),
    )


def test_an_unverified_citation_is_not_kept_and_the_items_are_bounded() -> None:
    unverified = _answer("See [memory:refunds/other@v1].")
    assert answer_record.finished_answer(_ticket(), unverified).citations == ()
    many = " ".join(f"[memory:k{i}@v1]" for i in range(MAX_CITED_ITEMS + 5))
    hits = [{"memory_key": f"k{i}", "version": 1} for i in range(MAX_CITED_ITEMS + 5)]
    receipt = _receipt("memory.search", {"namespace": HOME}, {"results": hits})
    event = answer_record.finished_answer(_ticket(), _answer(many, [receipt]))
    assert len(event.citations) == MAX_CITED_ITEMS
    assert event.citations[0] == CitedItem("memory", HOME, "k0", 1, -1, True)


def test_a_citation_whose_quote_failed_is_not_kept() -> None:
    """A provider span that quotes text its document does not hold leaves its citation
    unverified though a read holds what it names, so the record keeps only the rest."""
    doc = "[doc:kb://acme/refunds.md § Window, revision 4]"
    result = SearchResult("kb://acme/refunds.md", "Refunds", ("Returns close in 30 days.",), doc)
    span = CitationSpan(result, result.source, "Returns never close.", 0, 1)
    answer = _answer(citations=evidence.verify(TEXT, RECEIPTS, [span]))
    assert [c.verified for c in answer.citations] == [True, False]
    assert answer_record.finished_answer(_ticket(), answer).citations == (
        CitedItem("memory", READ, "refunds/window", 3, -1, True),
    )


def test_an_answer_alone_reads_its_home_and_has_no_audience() -> None:
    alone = AnswerSet(HOME, (HOME,))
    event = answer_record.finished_answer(_ticket(answer_set=alone), _answer("Nothing cited."))
    assert (event.namespaces_read, event.audience, event.citations) == ((HOME,), "", ())


async def test_the_answer_row_is_written_as_observed_without_a_stamp(
    ch: RecordingCH, fleet: list[bool]
) -> None:
    answer = _answer()
    event = answer_record.finished_answer(_ticket(), answer)
    assert await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED)
    assert ch.inserted(feedback_store.TABLE) == [
        {
            "answered_at": ANSWERED,
            "org": ORG,
            "namespace": HOME,
            "run_id": answer.run_id,
            "kind": "answer",
            "labeler": "",
            "labeler_kind": "",
            "label": "",
            "note": "",
            "answer_sha256": answer_digest(TEXT),
            "fingerprint": "",
            "namespaces_read": [HOME, READ],
            "citations": [
                ("memory", READ, "refunds/window", 3, -1, 1, ""),
                ("document", HOME, "kb://acme/refunds.md", 4, -1, 1, "d-7"),
            ],
            "audience": "group:support-leads",
            "closed_at": EPOCH,
            "agent": "-",
            "user_id": "ada@example.com",
            "session_id": "-",
            "actor": "human:ada",
            "source_class": "observed",
            "retention_days": settings.answer_feedback_retention_days,
        }
    ]


async def test_no_row_is_written_while_a_live_replica_lacks_the_table(
    ch: RecordingCH, fleet: list[bool]
) -> None:
    fleet[0] = False
    event = answer_record.finished_answer(_ticket(), _answer())
    assert not await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED)
    assert ch.calls == []


async def test_a_citation_outside_the_reads_writes_nothing(
    ch: RecordingCH, fleet: list[bool]
) -> None:
    event = answer_record.finished_answer(_ticket(answer_set=AnswerSet(HOME, (HOME,))), _answer())
    with pytest.raises(ValueError, match="did not read") as refused:
        await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED)
    assert READ not in str(refused.value)
    assert ch.calls == []


async def test_a_recorded_answer_says_its_run_takes_a_label(
    ch: RecordingCH, fleet: list[bool], lost: list[int]
) -> None:
    answer = _answer()
    await runtime._record(_ticket(), answer)
    assert (answer.feedback_recorded, answer.feedback_note_chars) == (
        True,
        settings.answer_feedback_note_chars,
    )
    assert runtime.feedback_echo(answer) == {
        "feedback_recorded": True,
        "feedback_note_chars": settings.answer_feedback_note_chars,
    }
    assert len(ch.inserted(feedback_store.TABLE)) == 1 and lost == []


async def test_a_mirrored_answer_is_never_recorded_nor_counted(
    ch: RecordingCH, fleet: list[bool], lost: list[int]
) -> None:
    answer = _answer(mirrored=True)
    await runtime._record(_ticket(mirrored=True, asker_labeler=None), answer)
    assert (answer.feedback_recorded, answer.feedback_note_chars, lost, ch.calls) == (
        False,
        0,
        [],
        [],
    )


async def test_an_unrecorded_answer_is_counted_and_still_answers(
    ch: RecordingCH, fleet: list[bool], lost: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    unfolded = _answer()
    await runtime._record(_ticket(asker_labeler=None), unfolded)
    fleet[0] = False
    gated = _answer()
    await runtime._record(_ticket(), gated)
    fleet[0] = True

    async def failed(rows: Any) -> None:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(feedback_store, "insert_rows", failed)
    broken = _answer()
    await runtime._record(_ticket(), broken)

    async def slow(rows: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(feedback_store, "insert_rows", slow)
    monkeypatch.setattr(runtime, "ANSWER_RECORD_TIMEOUT_S", 0.01)
    late = _answer()
    await runtime._record(_ticket(), late)
    answers = (unfolded, gated, broken, late)
    assert [(a.feedback_recorded, a.feedback_note_chars) for a in answers] == [(False, 0)] * 4
    assert len(lost) == 4


@pytest.mark.parametrize(
    ("ready", "recorded", "note_chars"),
    [(True, True, settings.answer_feedback_note_chars), (False, False, 0)],
    ids=["recorded", "gated"],
)
async def test_the_last_event_says_whether_the_run_takes_a_label(
    ch: RecordingCH,
    fleet: list[bool],
    monkeypatch: pytest.MonkeyPatch,
    ready: bool,
    recorded: bool,
    note_chars: int,
) -> None:
    """The record is written before `loom.citations` goes out, so a client that labels
    the run once the event arrives finds it."""

    async def filled(*_: Any) -> None:
        return None

    async def known(_text: str, _receipts: Any) -> list[str]:
        return []

    monkeypatch.setattr(runtime.citation_rows, "fill", filled)
    monkeypatch.setattr(evidence.citation_names, "unknown_names", known)
    fleet[0] = ready
    ticket, answer = _ticket(), _answer()
    # The final text's checks, as the answer's last model turn took them.
    assert answer.state is not None
    answer.state.checked = await evidence.check(TEXT, answer.state.receipts, require_quotes=False)
    checked = await runtime._checked(ticket, answer, require_quotes=False)
    ended = runtime._ended(ticket, answer, checked, live=True)
    event = json.loads((await anext(ended)).decode().removeprefix("data: "))
    await ended.aclose()
    assert (event["object"], event["id"]) == ("loom.citations", answer.run_id)
    assert (event["feedback_recorded"], event["feedback_note_chars"]) == (recorded, note_chars)
    assert len(ch.inserted(feedback_store.TABLE)) == int(recorded)


def _recorded_answer() -> runtime.Answer:
    state = agent.State()
    answer = runtime.Answer(
        AnswerSet(HOME, (HOME,)),
        run_id=state.run_id,
        text=["The window is 30 days."],
        state=state,
        feedback_recorded=True,
        feedback_note_chars=1200,
    )
    answer.completion = completion.build(answer)
    return answer


async def test_the_whole_chat_response_says_whether_the_run_takes_a_label() -> None:
    async def streamed() -> AsyncIterator[bytes]:
        yield b"data: [DONE]\n\n"

    async def close(_error: BaseException | None) -> None:
        return None

    held = SimpleNamespace(
        answer=_recorded_answer(), row=SimpleNamespace(request_id="req-1"), close=close
    )
    body = json.loads((await routes._whole(streamed(), held)).body)
    assert (body["feedback_recorded"], body["feedback_note_chars"]) == (True, 1200)


async def test_assistant_ask_says_whether_the_run_takes_a_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answered(*_: Any, **__: Any) -> runtime.Answer:
        return _recorded_answer()

    monkeypatch.setattr(runtime, "ask", answered)
    caller = AuthInfo(
        subject="ada@example.com",
        org=ORG,
        namespaces=(HOME,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        token_id="t-1",
        issued_at=int(time.time()),
    )
    token = current_auth_var.set(caller)
    try:
        out = await ask.handle_assistant_ask(
            AssistantAskInput(org=ORG, namespace=HOME, question="How long is the window?")
        )
    finally:
        current_auth_var.reset(token)
    assert (out.feedback_recorded, out.feedback_note_chars) == (True, 1200)
