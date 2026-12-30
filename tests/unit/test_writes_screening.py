"""The write path's screening (`server/knowledge/app/screening.py`) and what reads it:
the policy that applies, the rollout gate, a detector failure, a refusal and what a sync
turn counts, what a write's body keeps, the held chunk rows, the hidden-text rules for a
held placeholder, a failed store's chunks and held rows (taken back in one cleanup a
repeated cancel does not cut, and only for a row known not to have landed), what follows
a stored write (its values counted once, the held rows its text dropped retired, on a
pending bulk write too, and a retirement that fails), a source's secret settings on a
source of any kind and their bounds, and the readers that answer them.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import ch, ifc, instances, pg, rmt_carry, shielded
from server.core.errors import LoomServerError, OverloadedError, SecretRefusedError
from server.core.pg_lease import PublicationPending
from server.insights.app import provider_rebuild_batch
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, KnowledgeUpsertInput
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import document_effects, screening, writes
from server.knowledge.app import sources as app
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.hidden_text import HiddenMarks, HiddenSpan
from server.knowledge.domain.source_controls import SCREEN_MIGRATION, Controls, StoredControls
from server.knowledge.store import chunks as chunk_store
from server.knowledge.store import held_items
from server.knowledge.store.documents import DocumentRow, build_document_row
from server.knowledge.store.pg_documents import HeadMoved
from server.settings import settings
from tests.unit._fleet import lowest_live
from tests.unit.ch_fake import no_connection, server_error
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.embedder_tokens import set_windows
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_assigned_source import _row as _worker_source
from tests.unit.test_crawl_source_handlers import _SOURCE as _CRAWL_SOURCE
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_writes import _Store as _Documents

CLOUD = "AKIA" + "Q7" * 8
SIG = "Qm9Lp2Xr8Tz4Vw6Yb3Nc5Df7"  # a link signature's shape
KEY = b"k" * 32


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The gate open, the hold key and the decisions stubbed, each read counted."""
    seen = {"key": 0, "decisions": 0}

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        seen["key"] += 1
        return KEY

    async def decisions(*_: Any, **__: Any) -> dict[str, str]:
        seen["decisions"] += 1
        return {}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    return seen


def _screen(content: str, **kw: Any) -> screening.Screened:
    args = {"org": ORG, "namespace": NS, "source_uri": "docs/a.md", "title": "", "description": ""}
    return asyncio.run(screening.screen_text(content=content, **(args | kw)))


def test_a_text_with_nothing_found_reads_neither_the_key_nor_the_decisions(
    reads: dict[str, int],
) -> None:
    s = _screen("plain words <!-- a note -->")
    assert reads == {"key": 0, "decisions": 0}
    assert s.content == "plain words <!-- a note -->" and not s.drop_original
    assert [x.reason for x in s.spans] == ["markup_comment"]


def test_the_deployment_default_masks_and_the_body_sends_no_original(
    reads: dict[str, int],
) -> None:
    s = _screen(f"key {CLOUD}", title=f"t {CLOUD}", description=CLOUD)
    assert s.content == "key [secret removed: cloud_key]" and s.masked == 1
    assert s.title == "t [secret removed: cloud_key]"
    assert s.description == "[secret removed: cloud_key]"
    assert s.drop_original and reads == {"key": 1, "decisions": 1}


def _held(value: str, kind: str = "cloud_key", uri: str = "docs/a.md") -> str:
    ref = screen.ref(screen.span_key(KEY, value), screen.document_key(ORG, NS, uri))
    return f"[secret held: {kind} {ref}]"


def test_a_held_value_is_sealed_and_its_placeholder_names_its_row(
    reads: dict[str, int],
) -> None:
    pol = screening.ScreenPolicy("hold", source_name="wiki")
    s = _screen(f"x {CLOUD} y", policy=pol)
    assert s.content == f"x {_held(CLOUD)} y"
    assert [h.kind for h in s.held] == ["cloud_key"] and len(s.sealed) == 1
    assert s.sealed[0] != CLOUD and s.source_name == "wiki"
    # a text that already holds the placeholder (a rechunk's) holds no value of its own
    again = _screen(s.content, policy=pol)
    assert again.content == s.content and again.held == ()
    assert [x.reason for x in again.spans] == [hidden_text.HELD]


def test_a_refusal_raises_with_the_kinds_and_a_sync_turn_counts_it(
    reads: dict[str, int],
) -> None:
    pol = screening.ScreenPolicy("refuse")
    with screening.sync_turn(pol) as counts:
        assert screening.turn_policy() is pol
        with pytest.raises(SecretRefusedError) as e:
            _screen(f"{CLOUD}", policy=pol)
        s = _screen(f"{CLOUD}", policy=screening.ScreenPolicy("redact"))
        assert (counts.refused, counts.masked) == (1, 0)  # screened, not yet stored
        asyncio.run(screening.after_stored(ORG, NS, {"docs/a.md": (s, None)}))
    assert screening.turn_policy() is None
    assert e.value.extra["kinds"] == ["cloud_key"] and e.value.status_code == 422
    assert (counts.refused, counts.masked, counts.held) == (1, 1, 0)


def test_before_the_gate_hold_masks_and_a_detector_failure_refuses(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(screening, "screen_open", closed)
    s = _screen(f"{CLOUD} <!-- c -->", policy=screening.ScreenPolicy("hold"))
    assert s.content == "[secret removed: cloud_key] <!-- c -->" and s.spans == ()

    def broken(_: str) -> Any:
        raise RuntimeError("detector")

    monkeypatch.setattr(screen.sensitivity, "high_kind_spans", broken)
    with pytest.raises(OverloadedError) as e:
        _screen("anything")
    # retried: once every replica reads a held span, the retry holds the text
    assert e.value.extra["reason"] == "screen_failed" and e.value.status_code == 503
    assert e.value.extra["retry_after_s"] == 30


def test_after_the_gate_a_detector_failure_holds_the_whole_text(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: str) -> Any:
        raise RuntimeError("detector")

    monkeypatch.setattr(screen.sensitivity, "high_kind_spans", broken)
    s = _screen("a secret the detector could not read", title="a title")
    assert s.content == _held("a secret the detector could not read", "detector_error")
    assert len(s.held) == 1
    assert s.title == "[secret removed: detector_error]"


def test_the_settings_write_waits_for_every_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    lowest_live(monkeypatch, SCREEN_MIGRATION - 1)
    with pytest.raises(OverloadedError) as e:
        asyncio.run(screening.require_open())
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert e.value.extra["retry_after_s"] == 30


def test_the_screen_opens_on_the_first_fleet_read_after_one_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fleet that could not be read keeps the screen shut past that call,
    which would mask what it should hold until the answer expired."""
    answers: list[int | None] = [None, SCREEN_MIGRATION]

    async def read(_ch: Any) -> int | None:
        return answers.pop(0)  # a third read raises

    monkeypatch.setattr(instances, "fleet_schema_version", read)
    monkeypatch.setattr(instances, "get_client", lambda: None)
    assert asyncio.run(screening.screen_open()) is False
    assert asyncio.run(screening.screen_open()) is True
    assert asyncio.run(screening.screen_open()) is True


def test_a_sources_policy_wins_and_its_patterns_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "hold")
    assert screening.policy_for(None).policy == "hold"
    own = Controls(source_id="s1", secret_policy="refuse", secret_allow_patterns=("acme-\\d+",))
    pol = screening.policy_for(own, source_name="wiki")
    assert (pol.policy, pol.source_name) == ("refuse", "wiki")
    assert pol.allow[0].fullmatch("acme-12")
    assert screening.policy_for(Controls(source_id="s1")).policy == "hold"


def test_combined_marks_keep_an_extractions_spans_and_take_the_screens_again() -> None:
    text = "abc <!-- c --> def"
    low = HiddenSpan(hidden_text.passage_sha256("abc"), "low_contrast", "", 0, 3)
    stale = HiddenSpan(hidden_text.passage_sha256("def"), "markup_comment", "", 15, 18)
    fresh = screen.hidden_spans(text, "")
    out = screening.combined(HiddenMarks((low, stale), True), fresh, text)
    assert out is not None and out.checked
    assert [(s.reason, s.start) for s in out.spans] == [("low_contrast", 0), ("markup_comment", 4)]
    assert screening.combined(None, (), text) is None


def test_the_body_of_a_changed_text_sends_no_original(reads: dict[str, int]) -> None:
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        content=f"x {CLOUD}",
        original_bytes_b64="aGk=",
        original_filename="a.txt",
        blob_content_type="text/plain",
    )
    out, s = asyncio.run(writes.screened_body(body))
    assert s.drop_original and out.content == "x [secret removed: cloud_key]"
    assert (out.original_bytes_b64, out.original_filename) == (None, "")
    plain = body.model_copy(update={"content": "nothing"})
    kept, _ = asyncio.run(writes.screened_body(plain))
    assert kept.original_bytes_b64 == "aGk="


def test_a_held_chunk_is_stored_without_a_vector_keys_or_hash() -> None:
    held = hidden_text.ChunkMark(hidden_text.HELD, "p", 1)
    chunks = [Chunk(idx=0, text=_held(CLOUD)), Chunk(idx=1, text="plain")]
    rows = chunk_store.build_chunk_rows(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        title="",
        chunks=chunks,
        contexts=["", ""],
        embeddings=[[], [0.5, 0.5]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="markdown",
        embedding_model="m",
        embedding_dim=2,
        now=datetime(2026, 1, 1),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "external"},
        hidden=[held, hidden_text.VISIBLE],
        hidden_spans=1,
    )
    h, v = rows
    assert (h["embedding"], h["embedding_dim"], h["keys"], h["content_sha256"]) == ([], 0, [], "")
    assert h["embed_last_error"] == screen.HELD_UNEMBEDDED and h["hidden"] == 1
    assert v["embedding_dim"] == 2 and v["embed_last_error"] == "" and v["content_sha256"]
    assert '"hidden_spans": 1' in v["chunk_metadata"]
    # a provider rebuild never embeds it
    assert provider_rebuild_batch._unembedded({"embed_last_error": h["embed_last_error"]})
    assert not provider_rebuild_batch._unembedded({"embed_last_error": ""})


def test_a_held_placeholder_is_never_shown_and_never_new_since_a_review() -> None:
    held = HiddenSpan("p1", hidden_text.HELD, "cloud_key", 0, 24)
    comment = HiddenSpan("p2", "markup_comment", "comment", 30, 40)
    assert hidden_text.excluded(held, visible={"p1"})
    assert hidden_text.mark_for(hidden_text.HELD, "p1", visible={"p1"}).hidden == 1
    assert hidden_text.new_since_review([held, comment], reviewed=()) == ["p2"]
    (mark,) = hidden_text.chunk_marks([(20, 35)], [held, comment])
    assert (mark.reason, mark.hidden) == (hidden_text.HELD, 1)


# ---- a source's secret settings ----


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


@pytest.fixture
def controls(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> list[Controls]:
    """A source added, the gates open, its controls read and written as a list."""
    from server.knowledge.app import source_controls

    asyncio.run(app.handle_knowledge_source_add(_add()))
    written: list[Controls] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def stored(src: Any) -> StoredControls:
        return StoredControls(written[-1] if written else Controls(src.source_id), "")

    async def write(src: Any, c: Controls, **_: Any) -> None:
        written.append(c)

    monkeypatch.setattr(source_controls, "require_controls_fleet", nothing)
    monkeypatch.setattr(screening, "require_open", nothing)
    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    return written


def test_a_source_policy_and_patterns_are_written_and_the_same_value_writes_nothing(
    controls: list[Controls],
) -> None:
    asyncio.run(app.handle_knowledge_source_update(_update(secret_policy="hold")))
    assert controls[-1].secret_policy == "hold" and controls[-1].secret_allow_patterns == ()
    asyncio.run(app.handle_knowledge_source_update(_update(secret_allow_patterns=["acme-\\d+"])))
    last = controls[-1]
    assert (last.secret_policy, last.secret_allow_patterns) == ("hold", ("acme-\\d+",))
    asyncio.run(app.handle_knowledge_source_update(_update(secret_policy="hold")))
    assert len(controls) == 2


@pytest.mark.parametrize("built", [_worker_source, lambda: _CRAWL_SOURCE], ids=["worker", "crawl"])
def test_a_worker_and_a_crawl_source_take_a_policy_and_patterns(
    fake: _Store,
    controls: list[Controls],
    built: Any,
) -> None:
    src = dataclasses.replace(built(), org=ORG, namespace=NS)
    fake.rows[(ORG, NS, src.name)] = src
    body = KnowledgeSourceUpdateInput(
        org=ORG,
        namespace=NS,
        name=src.name,
        secret_policy="refuse",
        secret_allow_patterns=["acme-\\d+"],
    )
    asyncio.run(app.handle_knowledge_source_update(body))
    last = controls[-1]
    assert (last.source_id, last.secret_policy, last.secret_allow_patterns) == (
        src.source_id,
        "refuse",
        ("acme-\\d+",),
    )


def _chat_source(fake: _Store) -> Any:
    """The added source, held as a chat source."""
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], kind="slack")
    return fake.rows[key]


@pytest.fixture
def provenance_fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether every live replica runs the provenance migration, and the gates asked."""
    from server.auth import machines

    fleet: dict[str, Any] = {"ready": True, "asked": []}

    async def fleet_at(ch: Any, migration: int) -> bool:
        fleet["asked"].append(migration)
        return bool(fleet["ready"])

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return fleet


def test_a_chat_source_s_excluded_authors_are_written(
    fake: _Store, controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    src = _chat_source(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(exclude_authors=["U0123ABCD"])))
    assert (controls[-1].source_id, controls[-1].exclude_authors) == (src.source_id, ("U0123ABCD",))
    asyncio.run(app.handle_knowledge_source_update(_update(exclude_authors=[])))
    assert controls[-1].exclude_authors == ()
    assert provenance_fleet["asked"][-1] == ifc.PROVENANCE_MIGRATION


def test_excluded_authors_wait_for_every_replica_to_store_author_kinds(
    fake: _Store, controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    _chat_source(fake)
    provenance_fleet["ready"] = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(exclude_authors=["U0123ABCD"])))
    assert e.value.extra["reason"] == "rollout_incomplete" and controls == []
    # A secret policy alone is not held to that gate.
    asyncio.run(app.handle_knowledge_source_update(_update(secret_policy="hold")))
    assert controls[-1].secret_policy == "hold"


def test_another_kind_refuses_excluded_authors(
    controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(exclude_authors=["U0123ABCD"])))
    assert (e.value.status_code, e.value.extra["reason"]) == (422, "exclude_authors")
    assert controls == [] and provenance_fleet["asked"] == []


def test_a_caller_who_is_no_admin_is_refused_before_the_kind_is_named(
    controls: list[Controls], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_admin(*_: Any) -> bool:
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", not_admin)
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(exclude_authors=["U0123ABCD"])))
    assert e.value.status_code == 403 and "chat" not in str(e.value)
    assert controls == []


def test_the_audit_counts_excluded_authors_and_names_none() -> None:
    body = _update(exclude_authors=["answer_app", "U0123ABCD"], secret_policy="hold")
    assert app._screening_audit(body) == {"secret_policy": "hold", "exclude_author_count": 2}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    import server.transport.http as http

    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    served = FastAPI()
    http.attach(served)
    return TestClient(served, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("patterns", "loc"),
    [(["acme-\\d+"] * 51, ["secret_allow_patterns"]), (["a" * 201], ["secret_allow_patterns", 0])],
    ids=["a-51st-pattern", "a-201-character-pattern"],
)
def test_allow_patterns_past_their_bounds_are_refused_before_the_handler(
    client: TestClient, patterns: list[str], loc: list[Any]
) -> None:
    body = {"org": ORG, "namespace": NS, "name": "design-decks", "secret_allow_patterns": patterns}
    r = client.post("/v1/knowledge.source.update", json=body)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["errors"][0]["loc"] == loc
    # the bounds themselves are taken
    at = ["a" * screen.ALLOW_PATTERN_CHARS_MAX] * screen.ALLOW_PATTERNS_MAX
    assert len(_update(secret_allow_patterns=at).secret_allow_patterns or ()) == 50


def test_a_source_policy_beside_another_change_or_a_bad_pattern_is_refused(
    controls: list[Controls],
) -> None:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(
            app.handle_knowledge_source_update(_update(secret_policy="hold", include=["pdf"]))
        )
    assert e.value.extra["reason"] == "screening_alone"
    with pytest.raises(LoomServerError):
        asyncio.run(app.handle_knowledge_source_update(_update(secret_allow_patterns=["(a"])))
    assert controls == []


def test_a_title_keeps_a_value_the_sources_allow_pattern_matches_whole(
    reads: dict[str, int],
) -> None:
    pol = screening.policy_for(Controls("s1", secret_allow_patterns=(re.escape(CLOUD),)))
    s = _screen(f"key {CLOUD}", title=f"t {CLOUD}", description=f"d {CLOUD}", policy=pol)
    assert (s.content, s.title, s.description) == (f"key {CLOUD}", f"t {CLOUD}", f"d {CLOUD}")
    assert screening.masked(f"t {CLOUD}") == "t [secret removed: cloud_key]"


def test_a_draft_masks_each_value_its_write_holds(reads: dict[str, int]) -> None:
    s = _screen(f"a {CLOUD} b {CLOUD} c", policy=screening.ScreenPolicy("hold"))
    assert (
        screening.draft_text(s) == "a [secret removed: cloud_key] b [secret removed: cloud_key] c"
    )
    plain = _screen("nothing held")
    assert screening.draft_text(plain) == "nothing held"


def _row(content: str) -> Any:
    return SimpleNamespace(content=content)


async def test_held_rows_are_retired_only_when_the_text_drops_a_placeholder_the_head_held(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes: list[dict[str, Any]] = []

    async def retire(org: str, ns: str, kept: Any, **_: Any) -> None:
        deletes.append(dict(kept))

    monkeypatch.setattr(held_items, "retire_absent", retire)
    hold = screening.ScreenPolicy("hold")
    first = await screening.screen_text(
        org=ORG,
        namespace=NS,
        source_uri="a",
        content=f"x {CLOUD}",
        title="",
        description="",
        policy=hold,
    )
    # a first hold over a head that held nothing, and a text that keeps the head's place
    await screening.retire_dropped(ORG, NS, {"a": (first, None), "b": (first, _row("plain"))})
    await screening.retire_dropped(ORG, NS, {"a": (first, _row(first.content))})
    assert deletes == []
    dropped = await screening.screen_text(
        org=ORG, namespace=NS, source_uri="a", content="x", title="", description="", policy=hold
    )
    await screening.retire_dropped(ORG, NS, {"a": (dropped, _row(first.content))})
    assert deletes == [{"a": ()}]


async def test_a_held_write_takes_back_the_rows_of_the_documents_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[tuple[list[str], list[str]]] = []

    async def restore(inserted: Any, replaced: Any, **_: Any) -> None:
        taken.append(([r["source_uri"] for r in inserted], [r["source_uri"] for r in replaced]))
        if len(taken) > 1:
            raise RuntimeError("down")

    monkeypatch.setattr(held_items, "restore", restore)
    rows = [{"source_uri": "a"}, {"source_uri": "b"}]
    w = screening.HeldWrite(rows, [{"source_uri": "b"}])
    await w.undo({"b"})
    await w.undo()  # a failed take-back is logged: the write's own error answers
    assert taken == [(["b"], ["b"]), (["a", "b"], ["b"])]


_URI, _OTHER = "docs/a.md", "docs/b.md"
_DROPPED = ("drop", [(_URI, 5)])  # the chunks of the row's version
_REPLACED = [{"source_uri": _URI, "match_hmac": "h0"}]  # the stored row of the value
_TAKEN_BACK = ("restore", (["h1"], _REPLACED))
_STORED = [("insert", ["h1"])]  # the held rows, before the document row


def _attempt(refusal: BaseException, how: str) -> None:
    """Raise `refusal` from the document insert as the client ends an attempt `how`:
    `none` before its first attempt (the regression suites' refusal), `wrote-nothing`
    after an attempt the tally counts as having written nothing, `refused` after an
    attempt whose answer the tally reads (`ch._count_refusal`), `sent` after a send the
    server left unanswered, which may have landed, `answered` after a send the server
    answered with `refusal` (`ch._note_answered`), or `cancelled` as that send is cut by
    a cancel, which the store marks in flight as `documents.insert_many` does."""
    if how != "none":
        ch._count_attempt("write")
    if how == "wrote-nothing":
        ch._count_nothing_written()
    elif how == "refused":
        ch._count_refusal(refusal, "loom.documents", resent=0)
    elif how in ("sent", "answered", "cancelled"):
        rmt_carry.note_send("loom-carry/a-send")
    if how == "answered":
        ch._note_answered("loom-carry/a-send", [], refusal)
    if how == "cancelled":
        assert isinstance(refusal, asyncio.CancelledError)
        pg.mark_commit_in_flight(refusal)
    raise refusal


def _storing(
    monkeypatch: pytest.MonkeyPatch,
    refusal: BaseException,
    *,
    attempt: str = "none",
    live: dict[str, int] | Exception | None = None,
) -> tuple[list[tuple[str, Any]], Callable[[str], Awaitable[None]]]:
    """A store of one row at version 5 whose document insert raises `refusal` as an
    attempt `attempt` ends it (`_attempt`), and what it records: its held rows' insert,
    the settle's wait for its unanswered sends and its read of the live versions (which
    answers `live`, or raises it), the drop of its chunks and its held rows' take-back.
    The store runs as a single write (`writes._store_text`) or as a bulk one
    (`writes._insert_bulk`, `bulk-guarded`: its entry guarded, its head moved)."""
    seen: list[tuple[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def insert_held(rows: Any, **_: Any) -> None:
        seen.append(("insert", [r["match_hmac"] for r in rows]))

    async def drop(org: str, ns: str, own: Any, *_: Any) -> None:
        seen.append(("drop", own))

    async def restore(inserted: Any, replaced: Any, **_: Any) -> None:
        seen.append(("restore", ([r["match_hmac"] for r in inserted], replaced)))

    async def insert(*_: Any, **__: Any) -> None:
        _attempt(refusal, attempt)

    async def over(_ch: Any, ids: list[str], _at: float, **_: Any) -> bool:
        seen.append(("wait", ids))
        return True

    async def live_versions(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, int]:
        seen.append(("read", (uris, ch.sequential_reads_active(), ch.decision_reads_var.get())))
        if isinstance(live, Exception):
            raise live
        return dict(live or {})

    monkeypatch.setattr(writes.chunk_writes, "insert_chunks", nothing)
    monkeypatch.setattr(writes, "_drop_own_chunks", drop)
    monkeypatch.setattr(writes.documents_repo, "insert_one", insert)
    monkeypatch.setattr(writes.documents_repo, "insert_many", insert)
    monkeypatch.setattr(writes.documents_repo, "live_versions", live_versions)
    monkeypatch.setattr(rmt_carry, "unanswered_over", over)
    monkeypatch.setattr(held_items, "insert_held", insert_held)
    monkeypatch.setattr(held_items, "restore", restore)
    body = SimpleNamespace(org=ORG, namespace=NS, source_uri=_URI)
    now, embedder = datetime(2026, 1, 1), SimpleNamespace(model_name="m")
    doc = build_document_row(
        prior=None, org=ORG, namespace=NS, source_uri=_URI, content="text", version=5
    )
    held = screening.HeldWrite([{"source_uri": _URI, "match_hmac": "h1"}], _REPLACED)

    async def store(how: str) -> None:
        if how == "single":
            p = SimpleNamespace(body=body, now=now, embedder=embedder)
            await writes._store_text(
                p,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                doc,
                [],
                None,
                None,
                built_from="",
                row=writes._RowSent(),
                held=held,
            )
            return
        guarded = 1 if how == "bulk-guarded" else None
        b = _bulk_write(body, now, embedder)
        stored = [_bulk_entry(_URI, doc, guarded)]
        await writes._insert_bulk(
            b,
            stored,
            {},
            {_URI: None},
            held,
            row=writes._RowSent(),
        )

    return seen, store


def _bulk_write(body: Any, now: datetime, embedder: Any) -> Any:
    return SimpleNamespace(
        source=None,
        input=body,
        now=now,
        embedder=embedder,
        admission=None,
        outcomes={},
        scope=None,
        screens={},
    )


def _bulk_entry(uri: str, doc: Any, guarded: int | None) -> Any:
    entry = SimpleNamespace(source_uri=uri, expected_revision=guarded)
    return SimpleNamespace(
        entry=entry,
        doc_row=doc,
        chunk_rows=[],
        chunks=[SimpleNamespace(content_class="")],
        over=0,
        built_from="",
    )


def _denied() -> BaseException:
    grant = "default: Not enough privileges. To execute this query, it's necessary to have the "
    return server_error(f"{grant}grant INSERT ON loom.documents. (ACCESS_DENIED)", 497)


@pytest.mark.parametrize("how", ["single", "bulk"])
@pytest.mark.parametrize(
    ("refusal", "attempt"),
    [
        pytest.param(lambda: HeadMoved(_URI), "none", id="moved head"),
        pytest.param(
            lambda: RuntimeError("the regression suites did not admit the text"),
            "none",
            id="refused before its first attempt",
        ),
        pytest.param(lambda: RuntimeError("a write deadline"), "wrote-nothing", id="unsent"),
        pytest.param(_denied, "refused", id="grant refused"),
        pytest.param(
            # The 503 ClickHouse answers 202 with, which the driver raises as it is.
            lambda: server_error("Too many simultaneous queries. Maximum: 100", 202, status=503),
            "refused",
            id="too busy to admit it",
        ),
        pytest.param(
            lambda: server_error(f"{ch.FENCE_MESSAGE}: while executing 'FUNCTION throwIf'"),
            "refused",
            id="its guard's throwIf",
        ),
        pytest.param(no_connection, "refused", id="no connection"),
    ],
)
async def test_the_chunks_and_held_rows_of_a_row_that_did_not_land_are_taken_back(
    monkeypatch: pytest.MonkeyPatch, how: str, refusal: Callable[[], BaseException], attempt: str
) -> None:
    """Fails when a store whose row is known not to have landed keeps its chunks, which
    search would serve for a version no document has, or its held rows, which replaced
    the stored rows of the same values: a moved head, a refusal before the first attempt,
    an attempt the tally counts as having written nothing, and the answers the tally reads
    as such (`ch._count_refusal`), each with no read of the rows."""
    error = refusal()
    seen, store = _storing(monkeypatch, error, attempt=attempt)
    with pytest.raises(type(error)):
        await store(how)
    assert seen == [*_STORED, _DROPPED, _TAKEN_BACK]


@pytest.mark.parametrize("how", ["single", "bulk"])
@pytest.mark.parametrize(
    ("live", "kept"),
    [
        pytest.param({_URI: 5}, True, id="found"),
        pytest.param({_URI: 3}, False, id="absent"),
        pytest.param(RuntimeError("the read failed"), True, id="unread"),
    ],
)
async def test_a_row_that_may_have_landed_is_settled_by_a_read_of_its_version(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
    live: Any,
    kept: bool,
) -> None:
    """Fails when a store whose insert was sent and left unanswered keeps its chunks and
    held rows without settling whether its row landed, so search serves the text of a
    write that failed, or drops them before the send can no longer run, or without a
    read of its version with sequential consistency as a decision. A row found at its
    version keeps both; one found absent loses both; a read that fails keeps both, and
    says so in the log."""
    seen, store = _storing(
        monkeypatch, RuntimeError("the answer was lost"), attempt="sent", live=live
    )
    with pytest.raises(RuntimeError):
        await store(how)
    settled = [("wait", ["loom-carry/a-send"]), ("read", ([_URI], True, True))]
    assert seen == [*_STORED, *settled, *([] if kept else [_DROPPED, _TAKEN_BACK])]
    unread = [r for r in caplog.records if "keep their chunks unread" in r.getMessage()]
    assert len(unread) == (1 if isinstance(live, Exception) else 0)


@pytest.mark.parametrize("how", ["single", "bulk"])
@pytest.mark.parametrize(
    ("live", "kept"), [({_URI: 5}, True), ({_URI: 3}, False)], ids=["found", "absent"]
)
async def test_a_store_answered_unknown_status_of_insert_waits_then_reads(
    monkeypatch: pytest.MonkeyPatch, how: str, live: dict[str, int], kept: bool
) -> None:
    """Fails when a store whose insert ClickHouse answered 319 (UNKNOWN_STATUS_OF_INSERT:
    Keeper was lost as the part was committed, and the part may still be served) takes
    that answer for the end of its write and reads at once, or keeps or drops its chunks
    unread. The send stays among those the server left unanswered (`ch._note_answered`
    notes it `unsettled`, which the settle's claim keeps), so the settle waits for it and
    then reads the row at its version: a row found keeps its chunks and held rows, one
    found absent loses both. Another answered error is read at once, with no wait."""
    unknown = server_error("Unknown status, client must retry. Reason: Connection loss", 319)
    seen, store = _storing(monkeypatch, unknown, attempt="answered", live=live)
    with pytest.raises(type(unknown)):
        await store(how)
    settled = [("wait", ["loom-carry/a-send"]), ("read", ([_URI], True, True))]
    assert seen == [*_STORED, *settled, *([] if kept else [_DROPPED, _TAKEN_BACK])]
    other = server_error("Memory limit (for query) exceeded", 241)
    seen, store = _storing(monkeypatch, other, attempt="answered", live=live)
    with pytest.raises(type(other)):
        await store(how)
    assert seen[: len(_STORED) + 1] == [*_STORED, ("read", ([_URI], True, True))]


@pytest.mark.parametrize("how", ["single", "bulk"])
async def test_a_row_in_or_a_commit_that_may_have_committed_keeps_its_chunks_unread(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a store reads back, or drops the chunks and held rows of, a row that is
    in and still to publish, or one whose Postgres commit may have committed: under the
    Postgres authority ClickHouse is sent nothing before the commit."""
    from server.core import pg

    lost = pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)
    for refusal in (PublicationPending(), lost):
        seen, store = _storing(monkeypatch, refusal, attempt="sent", live={})
        monkeypatch.setattr(pg, "enabled", lambda: True)
        with pytest.raises(type(refusal)):
            await store(how)
        assert seen == _STORED


async def test_a_bulk_write_settles_on_its_last_insert_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bulk write judges its rows by the commit a moved head refused rather
    than by the insert it sent after it: a guarded entry whose head moved is dropped and
    its held rows taken back, and the other entry's insert, then sent and left
    unanswered, keeps its chunks and held rows (under the Postgres authority, no read)."""
    from server.core import pg

    seen, _ = _storing(monkeypatch, RuntimeError("unused"))
    sends: list[set[str]] = []

    async def commits(rows: Any, **_: Any) -> None:
        sends.append({str(r["source_uri"]) for r in rows})
        if len(sends) == 1:
            raise HeadMoved(_URI)
        _attempt(RuntimeError("the answer was lost"), "sent")

    async def settled(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(outcome="conflict")

    async def scope(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(writes.documents_repo, "insert_many", commits)
    monkeypatch.setattr(writes, "_settled_after_head_moved", settled)
    monkeypatch.setattr(writes, "_entry_settled", lambda uri, s: s)
    monkeypatch.setattr(writes.label_scope, "scope", scope)
    body = SimpleNamespace(org=ORG, namespace=NS)
    now, embedder = datetime(2026, 1, 1), SimpleNamespace(model_name="m")
    docs = {
        uri: build_document_row(
            prior=None, org=ORG, namespace=NS, source_uri=uri, content="text", version=5
        )
        for uri in (_URI, _OTHER)
    }
    other = [{"source_uri": _OTHER, "match_hmac": "h9"}]
    rows = [{"source_uri": _URI, "match_hmac": "h1"}, {"source_uri": _OTHER, "match_hmac": "h2"}]
    held = screening.HeldWrite(rows, [*_REPLACED, *other])
    stored = [_bulk_entry(_URI, docs[_URI], 1), _bulk_entry(_OTHER, docs[_OTHER], None)]
    with pytest.raises(RuntimeError, match="answer was lost"):
        await writes._insert_bulk(
            _bulk_write(body, now, embedder),
            stored,
            {},
            {_URI: None, _OTHER: None},
            held,
            row=writes._RowSent(),
        )
    assert sends == [{_URI, _OTHER}, {_OTHER}]
    assert seen == [("insert", ["h1", "h2"]), _DROPPED, _TAKEN_BACK]


@pytest.mark.parametrize("how", ["single", "bulk"])
@pytest.mark.parametrize("room", [True, False], ids=["room in its window", "no room"])
async def test_a_store_cancelled_at_its_insert_is_settled_within_its_claims_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, how: str, room: bool
) -> None:
    """Fails when a store cancelled as its insert was sent (a client gone, which the store
    marks in flight) keeps its chunks unread under the ClickHouse authority, though its row
    may not have landed: it is settled as any unanswered send. Fails too when one whose
    claim leaves no room for the read and the cleanup before the claim's last send waits,
    reads or drops: it keeps its chunks and held rows, logged at once."""
    seen, store = _storing(monkeypatch, asyncio.CancelledError(), attempt="cancelled", live={})
    if not room:  # the real wait, which answers at once
        monkeypatch.setattr(rmt_carry, "unanswered_over", _UNANSWERED_OVER)
    end = time.monotonic() + (60 if room else -60)
    with (
        ch.statement_timeout(9.0),  # the source claim's statement bound
        rmt_carry.under_lease(end),
        pytest.raises(asyncio.CancelledError),
    ):
        await store(how)
    settled = [("wait", ["loom-carry/a-send"]), ("read", ([_URI], True, True))]
    expected = [*settled, _DROPPED, _TAKEN_BACK] if room else []
    assert seen == [*_STORED, *expected]
    kept = [r for r in caplog.records if "no verdict can come" in r.getMessage()]
    assert len(kept) == (0 if room else 1)


_UNANSWERED_OVER = rmt_carry.unanswered_over
_AT = 1000.0  # when the store fails, on the test's clock


def _window(*, verdict_by: float) -> float:
    """The lease end whose settle must have its verdict `verdict_by` seconds after the
    store failed (`writes._settle_by`)."""
    last_start = rmt_carry._TRANSIT_S - rmt_carry._RELEASE_MARGIN_S
    return _AT + verdict_by - last_start + ch.write_limit_s()


@pytest.mark.asyncio(loop_scope="function")  # its clock drives the loop
@pytest.mark.parametrize(
    ("window", "running", "verdict", "reads", "at"),
    [
        # Due past the sends' bound (29 s): the processes say when they ended, or the bound.
        pytest.param(40.0, [1, 0], "read", 2, 16.0, id="ended, seen on the processes"),
        pytest.param(40.0, [None], "read", 14, 29.0, id="unread processes, to its bound"),
        # Due between the start deadline (15 s) and the bound.
        pytest.param(17.0, [None], "kept", 1, 15.0, id="unread processes, past the window"),
        pytest.param(17.0, [1], "kept", 2, 17.0, id="still running at the window's end"),
        pytest.param(17.0, [0], "read", 1, 15.0, id="ended before the window's end"),
        # Due before the start deadline: nothing to wait for.
        pytest.param(10.0, [0], "kept", 0, 0.0, id="no room for the start deadline"),
    ],
)
async def test_a_settle_waits_for_its_sends_only_within_its_claims_window(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    window: float,
    running: list[int | None],
    verdict: str,
    reads: int,
    at: float,
) -> None:
    """Fails when a settle under a claim waits past the claim's last send less the read
    and the cleanup's room, so its cleanup's guarded sends would be refused and its chunks
    stay anyway, or gives up before it must: the real `unanswered_over` from the store's
    failure, its sends' start deadline (`_TRANSIT_S`) and release time (`send_bound_s`),
    and the processes it reads (`_still_running`, None when unread). A settle that cannot
    have its verdict in time keeps the chunks and held rows, logged once it is known."""
    clock = ManualClock(t=_AT)
    seen, store = _storing(
        monkeypatch, RuntimeError("the answer was lost"), attempt="sent", live={}
    )
    monkeypatch.setattr(rmt_carry, "unanswered_over", _UNANSWERED_OVER)
    monkeypatch.setattr(rmt_carry, "time", clock)
    monkeypatch.setattr(writes, "time", clock)
    asked: list[float] = []
    told = iter(running)

    async def still_running(_ch: Any, ids: list[str]) -> int | None:
        assert ids == ["loom-carry/a-send"]
        asked.append(clock.t)
        return next(told, running[-1])

    monkeypatch.setattr(rmt_carry, "_still_running", still_running)
    with (
        idle_time(asyncio.get_running_loop(), clock),
        ch.statement_timeout(9.0),  # the source claim's statement bound
        rmt_carry.under_lease(_window(verdict_by=window)),
    ):
        assert (rmt_carry._TRANSIT_S, rmt_carry.send_bound_s()) == (15.0, 29.0)
        with pytest.raises(RuntimeError, match="answer was lost"):
            await store("single")
    # The processes are read only between the start deadline and the bound.
    assert len(asked) == reads and all(_AT + 15.0 <= t < _AT + 29.0 for t in asked)
    # The verdict comes when it is known, and the store waits no longer.
    assert clock.t == _AT + at <= _AT + window
    kept = [r for r in caplog.records if "no verdict can come" in r.getMessage()]
    settled = [("read", ([_URI], True, True)), _DROPPED, _TAKEN_BACK]
    if verdict == "kept":
        assert (seen, len(kept)) == (_STORED, 1)
    else:
        assert (seen, kept) == ([*_STORED, *settled], [])


@pytest.mark.asyncio(loop_scope="function")  # its clock drives the loop
async def test_a_cleanup_past_its_blocks_end_still_sends_before_the_claims_last_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the claim's own timeout, firing at the block's end while the settle
    waits, cuts the cleanup, or when the cleanup's sends start past the latest a send
    under the claim can start (the lease's end plus the transit allowance, less the clock
    reading's error), where their guard refuses them. The store's send is still running
    at the first look past its start deadline; the block ends during the next wait, and
    the cleanup runs on (`finish_cleanup`): it finds the send ended, reads for the whole
    statement bound, and drops the chunks and takes back the held rows after the block's
    end and before the claim's last start. The caller's timeout is raised only then."""
    clock = ManualClock(t=_AT)
    seen, store = _storing(
        monkeypatch, RuntimeError("the answer was lost"), attempt="sent", live={}
    )
    monkeypatch.setattr(rmt_carry, "unanswered_over", _UNANSWERED_OVER)
    monkeypatch.setattr(rmt_carry, "time", clock)
    monkeypatch.setattr(writes, "time", clock)
    told = iter([1, 0])

    async def still_running(_ch: Any, ids: list[str]) -> int | None:
        return next(told)

    monkeypatch.setattr(rmt_carry, "_still_running", still_running)
    read, drop = writes.documents_repo.live_versions, writes._drop_own_chunks
    restore = held_items.restore
    sent_at: list[float] = []

    async def slow_read(*args: Any, **kw: Any) -> dict[str, int]:
        await asyncio.sleep(ch.write_limit_s())  # the read takes the statement's bound
        return await read(*args, **kw)

    async def timed_drop(*args: Any) -> None:
        sent_at.append(clock.t)
        await drop(*args)

    async def timed_restore(*args: Any, **kw: Any) -> None:
        sent_at.append(clock.t)
        await restore(*args, **kw)

    monkeypatch.setattr(writes.documents_repo, "live_versions", slow_read)
    monkeypatch.setattr(writes, "_drop_own_chunks", timed_drop)
    monkeypatch.setattr(held_items, "restore", timed_restore)
    end = _AT + 16.0  # the block's end: its last second's look finds the send ended
    with (
        idle_time(asyncio.get_running_loop(), clock),
        ch.statement_timeout(9.0),  # the source claim's statement bound
        rmt_carry.claim_writes(end),
    ):
        last, bound = rmt_carry.lease_last_start(), ch.write_limit_s()
        assert last == end + rmt_carry._TRANSIT_S - rmt_carry._RELEASE_MARGIN_S
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(end - clock.t):  # the claim's block (`_claim_block`)
                await store("single")
    settled = [("read", ([_URI], True, True)), _DROPPED, _TAKEN_BACK]
    assert seen == [*_STORED, *settled]
    assert sent_at == [end + bound] * 2 and end < sent_at[0] <= last
    assert clock.t == sent_at[-1]  # the timeout waited for the cleanup


class _Replicas:
    """A replicated cluster as `replica_versions.versions_on_replicas` reads it: the row of
    how many servers the cluster lists, then a row per replica that answers with the
    (index, version) of each source asked whose live version it holds. With `engine`,
    `loom.memory`'s, it answers the listing's reads too (`unconfirmed.read_listing`), as a
    deployment whose `LOOM_CH_CLUSTER` lists no host."""

    def __init__(self, listed: int, held: list[dict[str, int]], engine: str = "") -> None:
        self.listed, self.held, self.engine = listed, held, engine
        self.sent: list[tuple[str, dict[str, Any], bool, bool]] = []
        self.listing_reads = 0

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        if self.engine and "FROM system." in sql:
            self.listing_reads += 1
            if "system.tables" in sql:
                return [{"name": "memory", "engine": self.engine, "partition_key": ""}]
            return []  # system.clusters lists no host; system.databases names no cluster
        self.sent.append((sql, params, ch.sequential_reads_active(), ch.decision_reads_var.get()))
        uris = list(params["uris"])
        out = [{"t": "", "h": "", "p": 0, "seen": [(self.listed, 0)]}]
        for n, held in enumerate(self.held):
            seen = [(uris.index(uri) + 1, v) for uri, v in held.items() if uri in uris]
            out.append({"t": params["t0"], "h": f"replica-{n}", "p": 9000, "seen": seen})
        return out


@pytest.mark.parametrize("how", ["single", "bulk"])
@pytest.mark.parametrize(
    ("deployment", "answered", "verdict"),
    [
        pytest.param("one server", [], "dropped", id="one server"),
        pytest.param("shared", [], "dropped", id="SharedMergeTree"),
        pytest.param("replicated", [{_URI: 5}, {}], "kept", id="one replica holds it"),
        pytest.param("replicated", [{_URI: 3}, {_OTHER: 5}], "dropped", id="no replica holds it"),
        pytest.param("replicated", [{}], "unread", id="a replica did not answer"),
        pytest.param("too few listed", [], "unread", id="a cluster that lists too few"),
        pytest.param("shared, no cluster", [], "unread", id="SharedMergeTree with no cluster"),
    ],
)
async def test_a_settle_on_a_replicated_cluster_asks_every_replica(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
    deployment: str,
    answered: list[dict[str, int]],
    verdict: str,
) -> None:
    """Fails when a settle on a self-hosted replicated cluster takes a row for absent from
    one replica's read, a sequentially consistent one included, which waits only for
    quorum inserts: a replica the insert has not reached yet would drop the chunks and
    held rows of a document that landed. There every replica the cluster lists is asked,
    in one decision statement through `clusterAllReplicas` with no sequential
    consistency, and the row is absent only when no replica holds it; a replica that does
    not answer keeps both, logged, and so does a cluster that lists too few replicas, at
    once, since the listing is read before the wait. On one server and on SharedMergeTree
    a read with sequential consistency sees every acknowledged insert, and settles it. On
    SharedMergeTree the wait before it asks every replica's running queries, so a
    `LOOM_CH_CLUSTER` of no host keeps both too: the wait would ask only the server it
    reaches, and miss an insert still running on another replica."""
    from server.core import unconfirmed

    seen, store = _storing(
        monkeypatch, RuntimeError("the answer was lost"), attempt="sent", live={}
    )
    shared_unlisted = deployment == "shared, no cluster"
    servers = _Replicas(2, answered, "SharedReplacingMergeTree" if shared_unlisted else "")
    monkeypatch.setattr(writes, "get_client", lambda: servers)
    if shared_unlisted:  # the listing is read, from a cluster of no host
        from server.settings import settings

        monkeypatch.setattr(settings, "ch_cluster", "")
        monkeypatch.setattr(unconfirmed, "_listing", unconfirmed._UNREAD)
    elif deployment == "too few listed":

        async def refused(_ch: Any = None) -> None:
            raise unconfirmed.ListingMissing("the cluster lists 1 of the 2 replicas")

        monkeypatch.setattr(unconfirmed, "listing", refused)
    elif deployment != "one server":
        listing = unconfirmed.Listing("loom", deployment == "shared", {})
        monkeypatch.setattr(unconfirmed, "_listing", listing)
    with pytest.raises(RuntimeError, match="answer was lost"):
        await store(how)
    one_read = [("read", ([_URI], True, True))] if deployment in ("one server", "shared") else []
    dropped = [_DROPPED, _TAKEN_BACK] if verdict == "dropped" else []
    # The listing is read before the wait: one that refuses keeps the rows at once.
    refusing = deployment in ("too few listed", "shared, no cluster")
    waited = [] if refusing else [("wait", ["loom-carry/a-send"])]
    assert seen == [*_STORED, *waited, *one_read, *dropped]
    asked = [(p["cluster"], p["uris"], seq, decision) for _, p, seq, decision in servers.sent]
    if deployment == "replicated":
        [(sql, *_)] = servers.sent
        assert "clusterAllReplicas({cluster:String}, view(" in sql and "FINAL" in sql
        assert "skip_unavailable_shards = 0" in sql
        assert asked == [("loom", [_URI], False, True)]
    else:
        assert asked == []
    unread = [r for r in caplog.records if "keep their chunks unread" in r.getMessage()]
    assert len(unread) == (1 if verdict == "unread" else 0)
    if shared_unlisted:
        # The refusal's own text, which names the setting to change, not its type alone.
        logged = unread[0].getMessage()
        assert servers.listing_reads > 0 and "LOOM_CH_CLUSTER (unset) lists no replica" in logged
    elif deployment == "too few listed":
        assert unread[0].getMessage().endswith("the cluster lists 1 of the 2 replicas")


@pytest.mark.parametrize("how", ["single", "bulk", "bulk-guarded"])
async def test_a_store_cancelled_again_and_again_still_takes_back_its_held_rows(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a store whose row did not land, cancelled again at each await of its
    cleanup (an anyio cancel scope), stops waiting at the drop of its chunks: its held
    rows are never taken back, and the drop runs with no one waiting for it, past the
    source claim and the drain. The store unwinds only once both steps are done, and the
    drain waits for them. A store is cancelled while it waits to send its row; a guarded
    bulk entry whose head moved, while its own chunks are dropped."""
    import anyio

    seen, store = _storing(monkeypatch, HeadMoved(_URI))  # a guarded entry's moved head
    inserting, dropping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drop = writes._drop_own_chunks

    async def hangs(*_: Any, **__: Any) -> None:
        inserting.set()
        await asyncio.Event().wait()  # cancelled here, before the row is sent

    async def drop_waits(*args: Any) -> None:
        dropping.set()
        await release.wait()
        await drop(*args)

    guarded = how == "bulk-guarded"  # its head moves at the commit
    if not guarded:
        monkeypatch.setattr(writes.documents_repo, "insert_one", hangs)
        monkeypatch.setattr(writes.documents_repo, "insert_many", hangs)
    monkeypatch.setattr(writes, "_drop_own_chunks", drop_waits)
    scopes: list[anyio.CancelScope] = []

    async def cancelled() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await store(how)

    task = asyncio.create_task(cancelled())
    await asyncio.wait_for((dropping if guarded else inserting).wait(), 5)
    scopes[0].cancel()
    await asyncio.wait_for(dropping.wait(), 5)
    for _ in range(50):  # the scope cancels the store again at each of its awaits
        await asyncio.sleep(0)
    draining = asyncio.create_task(shielded.drain())
    await asyncio.sleep(0)
    early = (task.done(), draining.done())
    release.set()
    await asyncio.wait_for(task, 5)
    taken = [*_STORED, _DROPPED, _TAKEN_BACK]
    assert (early, await draining, seen) == ((False, False), [], taken)


# ---- what follows a stored write ----


def _head(content: str) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        doc_id="00000000-0000-0000-0000-000000000001",
        content=content,
        version=3,
        revision=1,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def retired(reads: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Chunk windows sized, every held-row statement stubbed, and each retirement
    recorded by the source_uris it names."""
    out: list[dict[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> Any:
        return []

    async def retire(org: str, ns: str, kept: Any, **_: Any) -> None:
        out.append(dict(kept))

    set_windows(monkeypatch, 300, 0.83)
    monkeypatch.setattr(held_items, "held_by_ref", nothing)
    monkeypatch.setattr(held_items, "stored_rows", nothing)
    monkeypatch.setattr(held_items, "insert_held", nothing)
    monkeypatch.setattr(held_items, "retire_absent", retire)
    return out


def _upsert(content: str, **kw: Any) -> Any:
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri="docs/a.md", content=content, **kw
    )
    return asyncio.run(writes.handle_knowledge_upsert(body))


def test_a_value_is_counted_once_its_revision_is_stored_and_not_for_a_write_it_settles(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the screen counts a value as it reads it, so a write that settles
    unchanged, as a source worker's put of an unchanged document does, counts its values
    on every turn."""
    store = _Documents(monkeypatch)
    with screening.sync_turn(screening.ScreenPolicy("redact")) as counts:
        _upsert(f"key {CLOUD}")
        assert _upsert(f"key {CLOUD}", expected_revision=1).outcome == "unchanged"
    assert len(store.documents) == 1 and (counts.masked, counts.held) == (1, 0)


def test_a_link_that_loses_a_credentials_signature_counts_as_a_masked_value(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the screen takes a credential out of a link and counts nothing: every
    link it unsigns holds a value the detector read as a credential."""
    store = _Documents(monkeypatch)
    link = "https://files.example.com/a.pdf?X-Store-Signature=" + SIG + "&page=2"
    with screening.sync_turn(screening.ScreenPolicy("redact")) as counts:
        _upsert(f"see {link} now")
    assert store.documents[-1]["content"] == "see https://files.example.com/a.pdf?page=2 now"
    assert (counts.masked, counts.held) == (1, 0)


def test_a_retirement_that_fails_leaves_the_write_and_its_effects(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[str] = []

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("the store is down")

    real = document_effects.after_publish

    async def after_publish(ctx: Any) -> Any:
        published.append(ctx.source_uri)
        return await real(ctx)

    store = _Documents(monkeypatch, _head(f"x {_held(CLOUD)} y"))
    monkeypatch.setattr(held_items, "retire_absent", down)
    monkeypatch.setattr(document_effects, "after_publish", after_publish)
    _upsert("x y")
    assert store.documents[-1]["content"] == "x y" and published == ["docs/a.md"]


def test_a_bulk_write_left_pending_retires_the_held_values_its_text_dropped(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when only a bulk write that commits retires: one the delivery worker
    publishes leaves the held rows of the values its text dropped held for good."""
    store = _Documents(monkeypatch, _head(f"x {_held(CLOUD)} y"))

    async def pending(batch: Any, **_: Any) -> None:
        store.documents.extend(batch)
        raise PublicationPending()

    monkeypatch.setattr(writes.documents_repo, "insert_many", pending)
    entries = [{"source_uri": "docs/a.md", "content": "x y"}]
    with pytest.raises(PublicationPending):
        asyncio.run(
            writes.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=entries)
            )
        )
    assert retired == [{"docs/a.md": ()}]
