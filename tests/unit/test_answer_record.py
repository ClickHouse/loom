"""The record a finished answer leaves: its hash, the namespaces it read, the items its
reads verified and its audience; written only once every live replica runs the table's
migration and while no erasure may have passed the answer, and never failing the answer.
The completion of `loom.done`, of the whole chat response and of `assistant.ask` says
whether it was written. CH-free (`tests/unit/ch_fake.py`)."""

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
from server.auth import aliases
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import instances
from server.erasure.app import ledger_reads
from server.llm.agent import CitationSpan, SearchResult
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG, HOME, READ = "acme", "support", "policies"
MIRROR = "acl-0123456789abcdef01234567"  # a mirror's name (`naming.is_mirror_name`)
ASKER = Labeler(key="ada@example.com", kind="person", user_id="ada@example.com", actor="human:ada")
ANSWERED = datetime(2026, 3, 1, 12, 0, 0, 125000)
ASKED_S = 1_772_366_000  # the wall-clock second the answer was asked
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


def _answer(
    text: str = TEXT,
    receipts: list[Receipt] | None = None,
    spans: list[CitationSpan] | None = None,
    **kw: Any,
) -> runtime.Answer:
    """An answer that streamed `text` after `receipts`, its final text checked against them
    and the provider citation `spans` as the answer's checks check it: the answer's
    citations, and the items the record reads."""
    read = list(RECEIPTS if receipts is None else receipts)
    checked = evidence.check(text, read, spans or [], unknown_names=[], require_quotes=False)
    kw.setdefault("answer_set", AnswerSet(HOME, (HOME, READ)))
    state = agent.State(receipts=read, checked=checked)
    return runtime.Answer(
        run_id=state.run_id, text=[text], state=state, citations=checked.citations, **kw
    )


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


class Ledger:
    """The erasure ledger as the record reads it: the erasures unfinished since the answer
    was asked (none until a test adds one), an abandoned one marked `abandoned`, and each
    second it was asked for; and the directory, which gives each person their own spelling
    alone. Either raises once a test names it in `down`."""

    def __init__(self) -> None:
        self.unfinished: list[dict[str, Any]] = []
        self.since: list[int] = []
        self.spelled: list[str] = []
        self.down: set[str] = set()

    async def unfinished_since(
        self,
        org: str,
        since_s: int,
        margin_s: int,
        *,
        limit: int | None = None,
        skip_abandoned: bool = False,
    ) -> list[dict[str, Any]]:
        assert (org, margin_s) == (ORG, ledger_reads.LEDGER_CLOCK_MARGIN_S)
        self.since.append(since_s)
        if "ledger" in self.down:
            raise RuntimeError("ledger down")
        kept = [r for r in self.unfinished if not (skip_abandoned and r.get("abandoned"))]
        return kept[:limit]

    async def spellings(self, org: str, subject: str, **_: Any) -> list[str]:
        self.spelled.append(subject)
        if "directory" in self.down:
            raise RuntimeError("directory down")
        return [subject]


@pytest.fixture(autouse=True)
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
    fake = Ledger()
    monkeypatch.setattr(ledger_reads, "unfinished_since", fake.unfinished_since)
    monkeypatch.setattr(aliases, "spellings", fake.spellings)
    return fake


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
    answer = _answer(spans=[span])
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
    assert await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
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
    assert not await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert ch.calls == []


async def test_a_citation_outside_the_reads_writes_nothing(
    ch: RecordingCH, fleet: list[bool]
) -> None:
    event = answer_record.finished_answer(_ticket(answer_set=AnswerSet(HOME, (HOME,))), _answer())
    with pytest.raises(ValueError, match="did not read") as refused:
        await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S)
    assert READ not in str(refused.value)
    assert ch.calls == []


@pytest.mark.parametrize(
    ("scope_type", "scope_value"),
    [
        ("namespace", READ),
        ("namespace_list", json.dumps({"namespaces": ["archive", READ]})),
        ("user_id", "Ada@Example.com"),
    ],
    ids=["read-namespace", "namespace-list", "asker"],
)
async def test_an_erasure_that_may_have_passed_the_answer_leaves_it_unrecorded(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger, scope_type: str, scope_value: str
) -> None:
    """Its step for the table may already have run, so a row written now would keep the
    names and item keys it erased."""
    ledger.unfinished.append({"scope_type": scope_type, "scope_value": scope_value})
    event = answer_record.finished_answer(_ticket(), _answer())
    assert not await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert ch.inserted(feedback_store.TABLE) == [] and ledger.since == [ASKED_S]


async def test_a_user_erasure_counts_only_for_a_person_the_row_names(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger
) -> None:
    """Fails when an unfinished erasure of any user in the org leaves every answer
    unrecorded: the user step deletes only the rows that name its user (the asker, the
    writer or a `user:` audience), so another person's erasure cannot pass this one."""
    ledger.unfinished.append({"scope_type": "user_id", "scope_value": "bo@example.com"})
    event = answer_record.finished_answer(_ticket(), _answer())
    assert await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    # The asker by their folded person and by their token's subject.
    assert sorted(ledger.spelled) == ["ada", "ada@example.com"]
    for_bo = _ticket(answer_set=AnswerSet(HOME, (HOME, READ), audience="user:bo@example.com"))
    event = answer_record.finished_answer(for_bo, _answer())
    assert not await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert len(ch.inserted(feedback_store.TABLE)) == 1


async def test_a_full_page_of_unfinished_erasures_leaves_the_answer_unrecorded(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger
) -> None:
    ledger.unfinished.extend(
        {"scope_type": "namespace", "scope_value": f"archive-{i}"} for i in range(200)
    )
    event = answer_record.finished_answer(_ticket(), _answer())
    assert not await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert ch.inserted(feedback_store.TABLE) == []


@pytest.mark.parametrize("down", ["ledger", "directory"])
async def test_an_unread_ledger_or_directory_raises_and_writes_nothing(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger, down: str
) -> None:
    """Fails when an erasure ledger or a directory that cannot be read lets the row be
    written: an erasure it would have named may have passed the answer. The directory is
    read for an open user erasure."""
    ledger.down = {down}
    ledger.unfinished.append({"scope_type": "user_id", "scope_value": "bo@example.com"})
    event = answer_record.finished_answer(_ticket(), _answer())
    with pytest.raises(RuntimeError, match=f"{down} down"):
        await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S)
    assert ch.inserted(feedback_store.TABLE) == []


async def test_an_abandoned_erasure_leaves_the_answer_recorded(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger
) -> None:
    """Fails when a saga the recovery worker gave up on fences the record: it stays
    unfinished for good, so no answer reading its namespace, or asked by its user, would be
    recorded again. Resumed, it is in progress again and fences as any other."""
    ledger.unfinished.extend(
        [
            {"scope_type": "namespace", "scope_value": READ, "abandoned": True},
            {"scope_type": "user_id", "scope_value": "ada@example.com", "abandoned": True},
        ]
        + [
            {"scope_type": "namespace", "scope_value": f"archive-{i}", "abandoned": True}
            for i in range(200)
        ]
    )
    event = answer_record.finished_answer(_ticket(), _answer())
    assert await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert len(ch.inserted(feedback_store.TABLE)) == 1


def _person_erasure(*namespaces: str) -> dict[str, str]:
    """A person erasure's ledger row as a ledger read returns it, in the fence form
    (`ledger_sql.FENCE_SCOPE_VALUE`)."""
    fence = {"v": "speaker:fence", "namespaces": list(namespaces), "decisions_reach": "scope"}
    return {"scope_type": "speaker", "scope_value": json.dumps({**fence, "mirrors": {}})}


@pytest.mark.parametrize(
    "erasure",
    [
        _person_erasure(HOME),
        _person_erasure("archive", READ),
        {"scope_type": "speaker", "scope_value": "{}"},
    ],
    ids=["home", "a namespace read", "unreadable"],
)
async def test_a_person_erasure_of_a_namespace_the_answer_read_leaves_it_unrecorded(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger, erasure: dict[str, str]
) -> None:
    """Fails when the fence lets a person erasure through: its receipts step deletes the
    rows of an answer asked in or reading its namespaces that name its person by an
    address that is no Loom account, so a row written after the step ran would outlive
    the saga. A scope that cannot be read may cover every namespace. No user erasure is
    open, so no directory is read."""
    ledger.unfinished.append(erasure)
    event = answer_record.finished_answer(_ticket(), _answer())
    assert not await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert ch.inserted(feedback_store.TABLE) == [] and ledger.spelled == []


@pytest.mark.parametrize(
    ("read", "recorded"),
    [(MIRROR, False), ("archive", True)],
    ids=["a mirror", "an ordinary namespace"],
)
async def test_a_person_erasure_counts_for_any_mirror_the_answer_read(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger, read: str, recorded: bool
) -> None:
    """Fails when the fence reads a mirror's name as its scope's alone: the receipts step
    deletes in every mirror its namespaces have had, those removed or left out of the
    request too (`mirrors_of`), and a mirror's name does not say whose it is. The answer
    was asked outside the erasure's namespace and read one other namespace: a mirror
    holds the record off, an ordinary namespace does not."""
    ledger.unfinished.append(_person_erasure("ledgers"))
    answer_set = AnswerSet(HOME, (HOME, read))
    event = answer_record.finished_answer(
        _ticket(answer_set=answer_set), _answer("Nothing cited.", answer_set=answer_set)
    )
    assert event.namespaces_read == (HOME, read)
    assert (
        await answer_record.record_answer(event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S)
        is recorded
    )
    assert len(ch.inserted(feedback_store.TABLE)) == int(recorded) and ledger.spelled == []


async def test_an_erasure_that_reaches_none_of_the_reads_leaves_the_record_alone(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger
) -> None:
    ledger.unfinished.extend(
        [{"scope_type": "namespace", "scope_value": "archive"}, _person_erasure("archive")]
    )
    event = answer_record.finished_answer(_ticket(), _answer())
    assert await answer_record.record_answer(
        event, asker=ASKER, answered_at=ANSWERED, asked_s=ASKED_S
    )
    assert len(ch.inserted(feedback_store.TABLE)) == 1


async def test_the_record_is_fenced_from_the_second_the_request_arrived(
    ch: RecordingCH, fleet: list[bool], ledger: Ledger, lost: list[int]
) -> None:
    before = time.time()
    assert await runtime._record(_ticket(received=time.perf_counter() - 30), _answer())
    (asked,) = ledger.since
    assert before - 31 <= asked <= time.time() - 29
    assert len(ch.inserted(feedback_store.TABLE)) == 1 and lost == []


async def test_a_mirrored_answer_is_never_recorded_nor_counted(
    ch: RecordingCH, fleet: list[bool], lost: list[int]
) -> None:
    mirrored = _ticket(mirrored=True, asker_labeler=None)
    assert not await runtime._record(mirrored, _answer(mirrored=True))
    assert (lost, ch.calls) == ([], [])


async def _failed(rows: Any) -> None:
    raise RuntimeError("insert refused")


async def _slow(rows: Any) -> None:
    await asyncio.sleep(60)


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer's checks with no document row to fill and no unknown name."""

    async def filled(*_: Any) -> None:
        return None

    async def known(_text: str, _receipts: Any) -> list[str]:
        return []

    monkeypatch.setattr(runtime.citation_rows, "fill", filled)
    monkeypatch.setattr(runtime.citations, "unknown_names", known)


async def _ended_events(ticket: runtime.Ticket, answer: runtime.Answer) -> list[Any]:
    """Every event `_ended` yields once the answer's checks ran, in order: each event's
    data, and `[DONE]` as the string."""
    await runtime._verify(ticket, answer, require_quotes=False)
    checked = runtime._citations_event(answer, held=False)
    events: list[Any] = []
    async for chunk in runtime._ended(ticket, answer, checked, progress=True):
        data = chunk.decode().removeprefix("data: ").strip()
        events.append(data if data == "[DONE]" else json.loads(data))
    return events


# Each way an answer's record is or is not written: (recorded, failures counted).
RECORDS = {
    "recorded": (True, 0),
    "unfolded": (False, 1),
    "gated": (False, 1),
    "erased": (False, 1),
    "failed": (False, 1),
    "timed-out": (False, 1),
    "mirrored": (False, 0),
}


@pytest.mark.usefixtures("checks")
@pytest.mark.parametrize("case", list(RECORDS))
async def test_loom_done_says_whether_the_run_takes_a_label_however_the_record_went(
    ch: RecordingCH,
    fleet: list[bool],
    ledger: Ledger,
    lost: list[int],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """The record is written after `loom.citations` and before `loom.done`, whose
    completion says whether the run takes a label, so a client that labels the run once
    `loom.done` arrives finds it. A record that is not written, raised or ran out of time
    still ends the stream with `loom.done` and `[DONE]`, and is counted once."""
    recorded, failures = RECORDS[case]
    ticket, answer = _ticket(), _answer()
    if case == "unfolded":
        ticket = _ticket(asker_labeler=None)
    elif case == "gated":
        fleet[0] = False
    elif case == "erased":
        ledger.unfinished.append({"scope_type": "namespace", "scope_value": READ})
    elif case == "failed":
        monkeypatch.setattr(feedback_store, "insert_rows", _failed)
    elif case == "timed-out":
        monkeypatch.setattr(feedback_store, "insert_rows", _slow)
        monkeypatch.setattr(runtime, "ANSWER_RECORD_TIMEOUT_S", 0.01)
    elif case == "mirrored":
        ticket, answer = _ticket(mirrored=True, asker_labeler=None), _answer(mirrored=True)
    events = await _ended_events(ticket, answer)
    assert [e if e == "[DONE]" else e["object"] for e in events] == [
        "loom.citations",
        "loom.done",
        "[DONE]",
    ]
    assert not {"feedback_recorded", "feedback_note_chars"} & set(events[0])
    done = events[1]["completion"]
    note_chars = settings.answer_feedback_note_chars if recorded else 0
    assert (done["feedback_recorded"], done["feedback_note_chars"]) == (recorded, note_chars)
    assert answer.completion is not None and answer.completion.feedback_recorded is recorded
    assert len(ch.inserted(feedback_store.TABLE)) == int(recorded) and len(lost) == failures


@pytest.mark.usefixtures("checks")
async def test_a_stream_cancelled_while_the_record_is_written_keeps_its_completion(
    ch: RecordingCH, fleet: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a client that leaves once `loom.citations` arrived, its stream cancelled
    while the record is written, leaves the answer with no completion: its ledger row would
    lose the cost status and outcome, and `loom.assistant.cost_status` would miss it."""
    monkeypatch.setattr(feedback_store, "insert_rows", _slow)
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_cost_status", counted.append)
    ticket, answer = _ticket(), _answer()
    await runtime._verify(ticket, answer, require_quotes=False)
    checked = runtime._citations_event(answer, held=False)
    sent: list[bytes] = []

    async def read() -> None:
        async for chunk in runtime._ended(ticket, answer, checked, progress=True):
            sent.append(chunk)

    reading = asyncio.create_task(read())
    for _ in range(1000):
        if b"loom.citations" in b"".join(sent):
            break
        await asyncio.sleep(0)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    assert sent == [checked]
    assert answer.completion is not None and counted == [answer.completion.cost_status]


def _recorded_answer() -> runtime.Answer:
    state = agent.State()
    answer = runtime.Answer(
        AnswerSet(HOME, (HOME,)), run_id=state.run_id, text=["The window is 30 days."], state=state
    )
    answer.completion = completion.build(answer).model_copy(
        update={"feedback_recorded": True, "feedback_note_chars": 1200}
    )
    return answer


async def test_the_whole_chat_responses_completion_says_whether_the_run_takes_a_label() -> None:
    async def streamed() -> AsyncIterator[bytes]:
        yield b"data: [DONE]\n\n"

    async def close(_error: BaseException | None) -> None:
        return None

    held = SimpleNamespace(
        answer=_recorded_answer(), row=SimpleNamespace(request_id="req-1"), close=close
    )
    body = json.loads((await routes._whole(streamed(), held)).body)
    done = body["completion"]
    assert (done["feedback_recorded"], done["feedback_note_chars"]) == (True, 1200)
    assert "feedback_recorded" not in body


async def test_assistant_asks_completion_says_whether_the_run_takes_a_label(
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
    assert (out.completion.feedback_recorded, out.completion.feedback_note_chars) == (True, 1200)
    assert "feedback_recorded" not in out.model_dump()
