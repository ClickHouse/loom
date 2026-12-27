"""Citation credits: one row per distinct item a citing call cited and checked, against
the citing run, written by the quote check's op, a recorded assistant answer's verified
quotes and a person's `correct` or `partly_correct` label. A mirror's item takes none,
nothing is written under private work or while a live replica lacks the table, a user
counts as a citer only where the credential vouches for it, and a credit never fails its
call. The statement cases run on clickhouse-local against the production table
definitions and skip without the `clickhouse` binary; the rest use a fake client
(`tests/unit/ch_fake.py`)."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.app import agent, evidence, runtime, search_results
from server.assistant.app.evidence import Checked
from server.assistant.app.feedback import Labeler, label_credits
from server.assistant.app.tools import Receipt
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.feedback import MAX_CITED_ITEMS, AnswerRecord, CitedItem
from server.assistant.store import feedback as feedback_store
from server.auth import authz, fail_closed
from server.auth import context as auth_context
from server.core import instances, label_scope, naming, pg, request_work
from server.core.diagnostics import private_work
from server.core.logging_config import request_id_var
from server.erasure.app import ledger_reads
from server.identity.app import request_scope as scope_mod
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.api.models_citations import (
    Citation,
    CitationAnswer,
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.app import citation_credits, citations, discussion_hits
from server.knowledge.domain.citation_credits import BASIS_OPERATION, CreditItem, distinct
from server.knowledge.store import citation_credits as store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import pg_documents
from server.llm.agent import CitationSpan
from server.memory.app import handlers
from server.memory.app import read_receipts as receipts_app
from server.memory.store import read_receipts as receipts_store
from server.observability import genai, metrics, run_context
from server.operations.base import Role
from tests.unit import bot_auth_shapes, clickhouse_local
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
ORG, HOME, READ = "acme", "support", "policies"
MIRROR = "acl-" + "0" * 24
DOC = CreditItem("document", HOME, "kb://acme/refunds.md", 4, 9, 2)
MEMORY = CreditItem("memory", READ, "refunds/window", 3)


@pytest.fixture
def ticks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, int]]:
    """Each `loom.citation.credits` tick: (basis, kind, outcome, n)."""
    seen: list[tuple[str, str, str, int]] = []

    def tick(*, basis: str, kind: str, outcome: str, n: int = 1) -> None:
        seen.append((basis, kind, outcome, n))

    monkeypatch.setattr(metrics, "record_citation_credit", tick)
    return seen


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """The batches `record` queues for the sender."""
    batches: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(citation_credits.CREDITS, "enqueue", batches.append)
    return batches


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether every live replica runs the credits table; the answer table always."""
    at = [True]

    def every_live_replica_at(migration: int) -> bool:
        if migration == feedback_store.ANSWER_FEEDBACK_MIGRATION:
            return True
        assert migration == store.MIGRATION
        return at[0]

    monkeypatch.setattr(instances, "every_live_replica_at", every_live_replica_at)
    return at


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Sets the request's token, the user its read scope binds (the token's pin with
    `pinned`) and what the request named to the transport; a person's token binding no
    user until a test says otherwise."""

    def set_caller(
        subject: str = "ada@example.com",
        *,
        service: bool = False,
        scope_user: str | None = None,
        pinned: bool = False,
        named: dict[str, str] | None = None,
    ) -> None:
        shape = bot_auth_shapes.service_token if service else bot_auth_shapes.person
        pin = {"read_scope": "own_user", "read_user_id": scope_user or ""} if pinned else {}
        token = shape(subject, token_id="tok-1", **pin)
        scope = ReadFilters(
            scope="own_user" if scope_user else "namespace", user_id=scope_user, session_id=None
        )
        monkeypatch.setattr(auth_context, "current_auth", lambda: token)
        monkeypatch.setattr(scope_mod, "request_scope", lambda: scope)
        monkeypatch.setattr(genai, "admitted_identity", lambda: dict(named or {}))

    set_caller()
    return set_caller


def _in_request(call: Callable[[], Any], *, run: str = "") -> Any:
    """`call` inside a request with id `req-1` bound to the ledger run `run`."""

    def go() -> Any:
        request_id_var.set("req-1")
        run_context.set_ledger_run(run)
        return call()

    return contextvars.copy_context().run(go)


def _record(*items: CreditItem, ledger_run: str = "", **kw: Any) -> int:
    return _in_request(
        lambda: citation_credits.record("citation_check", items, org=ORG, **kw), run=ledger_run
    )


# ------------------------------------------------------------------ the table and rows


def test_the_migration_constant_names_the_file_that_creates_the_table() -> None:
    (path,) = (ROOT / "schemas" / "migrations").glob("*_citation_credits.sql")
    assert int(path.name.split("_", 1)[0]) == store.MIGRATION
    assert f"CREATE TABLE IF NOT EXISTS {store.TABLE}" in path.read_text()
    assert store.RECEIPTS_TABLE == receipts_store.TABLE


def test_a_row_carries_the_identity_tuple_with_sentinel_defaults_and_is_observed() -> None:
    citer = store.Citer(
        org=ORG,
        operation="knowledge.citations.check",
        run_id="r1",
        request_id="req-1",
        actor="human:ada@example.com",
        agent="",
        user_id="",
        user_bound=False,
        session_id="",
    )
    (row,) = store.build_rows(citer, "citation_check", [DOC])
    assert isinstance(row.pop("ts"), datetime)
    assert row == {
        "org": ORG,
        "namespace": HOME,
        "kind": "document",
        "item_key": "kb://acme/refunds.md",
        "version": 4,
        "doc_version": 9,
        "chunk_idx": 2,
        "run_id": "r1",
        "basis": "citation_check",
        "operation": "knowledge.citations.check",
        "request_id": "req-1",
        "actor": "human:ada@example.com",
        "source_class": "observed",
        "agent": "-",
        "user_id": "-",
        "user_bound": 0,
        "session_id": "-",
    }


def test_distinct_keeps_the_first_of_equal_items_and_drops_an_unknown_version() -> None:
    again = CreditItem("document", HOME, "kb://acme/refunds.md", 5, 0, 7)
    unknown = CreditItem("memory", READ, "refunds/fees", 0)
    assert distinct([DOC, unknown, MEMORY, again]) == [DOC, MEMORY]


def test_each_basis_is_written_by_one_op() -> None:
    assert BASIS_OPERATION == {
        "quote_verified": "assistant.ask",
        "citation_check": "knowledge.citations.check",
        "person_label": "assistant.feedback.submit",
    }


# ------------------------------------------------------------------------ the writer


def test_a_mirror_item_is_dropped_and_counted_and_the_others_are_queued(
    caller: Any, fleet: list[bool], queued: list[Any], ticks: list[Any]
) -> None:
    """The table refuses a mirror's name with every row of its insert, so the item never
    reaches the queue; a shadow namespace's item is dropped the same way."""
    mirrored = CreditItem("document", MIRROR, "kb://acme/private.md", 1)
    shadowed = CreditItem("memory", naming.shadow_of(HOME), "refunds/window", 3)
    assert _record(mirrored, shadowed, DOC) == 1
    [[row]] = queued
    assert row["namespace"] == HOME
    assert ticks == [
        ("citation_check", "document", "mirror", 1),
        ("citation_check", "memory", "mirror", 1),
        ("citation_check", "document", "written", 1),
    ]


def test_nothing_is_queued_under_private_work_or_for_a_mirrored_session(
    caller: Any,
    fleet: list[bool],
    queued: list[Any],
    ticks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with private_work():
        assert _record(DOC, MEMORY) == 0
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    assert _record(DOC) == 0
    assert queued == []
    # The metric is public-only: under private work it counts nothing, and the stub here
    # sees each call.
    assert ticks == [
        ("citation_check", "document", "private", 1),
        ("citation_check", "memory", "private", 1),
        ("citation_check", "document", "private", 1),
    ]


def test_nothing_is_queued_while_a_live_replica_lacks_the_table(
    caller: Any,
    fleet: list[bool],
    queued: list[Any],
    ticks: list[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    fleet[0] = False
    with caplog.at_level(logging.WARNING, logger=citation_credits.__name__):
        assert _record(DOC) == 0
        assert _record(MEMORY) == 0
    assert queued == []
    assert ticks == [
        ("citation_check", "document", "gated", 1),
        ("citation_check", "memory", "gated", 1),
    ]
    # Once a minute: the second refusal is counted and not logged.
    assert [r.getMessage() for r in caplog.records] == [
        f"citation credits not written: a live replica is older than migration {store.MIGRATION}"
    ]


@pytest.mark.parametrize(
    ("declared", "ledger", "expected"),
    [("r-declared", "r-ledger", "r-declared"), ("", "r-ledger", "r-ledger"), ("", "", "req:req-1")],
    ids=["declared", "ledger", "request"],
)
def test_the_run_is_the_declared_one_then_the_ledger_run_then_the_request(
    caller: Any, fleet: list[bool], queued: list[Any], declared: str, ledger: str, expected: str
) -> None:
    assert _record(DOC, run_id=declared, ledger_run=ledger) == 1
    [[row]] = queued
    assert (row["run_id"], row["request_id"]) == (expected, "req-1")


def test_the_actor_is_the_tokens_principal_kind_and_subject(
    caller: Callable[..., None], fleet: list[bool], queued: list[Any]
) -> None:
    caller("sa:triage", service=True)
    _record(DOC)
    caller("Ada@example.com")
    _record(DOC)
    assert [batch[0]["actor"] for batch in queued] == ["process:sa:triage", "human:Ada@example.com"]


def test_a_user_is_bound_only_where_the_credential_vouches_for_it(
    caller: Callable[..., None], fleet: list[bool], queued: list[Any]
) -> None:
    """The user the token is pinned to is bound; one an unpinned `own_user` scope binds
    from the body, or a whole-namespace token names to the transport, is stored, unbound;
    a person the credential already vouched for is bound; an audience's scope, the rows of
    no one user, binds none."""
    caller(scope_user="u", pinned=True)
    _record(DOC)
    caller(scope_user="u")
    _record(DOC)
    caller(named={"user_id": "v", "session_id": "s1", "agent": "planner"})
    _record(DOC)
    caller(named={"user_id": "v"})
    _record(DOC, bound_user="p")
    caller("sa:triage", service=True, scope_user=naming.SENTINEL)
    _record(DOC)
    users = [(b[0]["user_id"], b[0]["user_bound"]) for b in queued]
    assert users == [("u", 1), ("u", 0), ("v", 0), ("p", 1), ("-", 0)]
    assert (queued[2][0]["session_id"], queued[2][0]["agent"]) == ("s1", "planner")


@pytest.mark.parametrize(
    ("claims", "body_user", "bound"),
    [
        ({}, "u1", 0),
        ({"read_scope": "own_user"}, "u1", 0),
        ({"read_user_id": "u1"}, "u1", 1),
        ({"read_user_id": "u1"}, "-", 1),
    ],
    ids=["whole namespace", "own_user without a pin", "pinned, named", "pinned, unnamed"],
)
def test_a_user_the_check_names_is_bound_only_under_the_tokens_pin(
    fleet: list[bool], queued: list[Any], claims: dict[str, Any], body_user: str, bound: int
) -> None:
    """The check's input names a user for a draft's memory citations, and the transport
    binds it as the read scope's user. A token without a pin may name any user, so the
    credit stores that user unbound; under a token pinned to the user, named in the body
    or not, the credit is bound."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates
    from tests.unit.principals import acting_as, principal

    token = principal("viewer", org=ORG, namespaces=(HOME,), subject="sa:triage", **claims)
    body = KnowledgeCitationsCheckInput(org=ORG, namespace=HOME, user_id=body_user)
    try:
        with acting_as(token):
            gates.read_scope(OPERATIONS_BY_NAME["knowledge.citations.check"], token, body)
            assert _record(DOC) == 1
    finally:
        bind_request_read_filters(None, WHOLE_NAMESPACE)
    [[row]] = queued
    assert (row["actor"], row["user_id"], row["user_bound"]) == ("process:sa:triage", "u1", bound)


def test_a_failure_is_counted_and_never_raised(
    caller: Any,
    fleet: list[bool],
    queued: list[Any],
    ticks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refused(*_: Any) -> Any:
        raise RuntimeError("kb://acme/refunds.md was not readable")

    monkeypatch.setattr(receipts_app, "receipt_reader", refused)
    with caplog.at_level(logging.WARNING, logger=citation_credits.__name__):
        assert _record(DOC) == 0
    assert queued == [] and ticks == [("citation_check", "", "error", 1)]
    # The log names the error's class, never a key or text.
    assert [r.getMessage() for r in caplog.records] == [
        "citation credits (citation_check) not recorded (non-fatal): RuntimeError"
    ]


# --------------------------------------------------------------------------- the reads


async def test_the_citer_count_counts_a_user_only_where_the_credential_vouched() -> None:
    ch = RecordingCH().on(
        "FROM", [{"kind": "document", "namespace": HOME, "item_key": "kb://a", "n": 2}]
    )
    items = [("document", HOME, "kb://a"), ("memory", READ, "k")]
    assert await store.credit_counts(ORG, items, days=190, ch=ch) == {
        ("document", HOME, "kb://a"): 2
    }
    (read,) = ch.statements()
    sql = " ".join(read.sql.split())
    # A user counts only under a service account's actor, and only where it is bound.
    assert (
        "uniqExact(actor, if(user_bound = 1 AND startsWith(actor, {service:String}),"
        " user_id, ''))" in sql
    )
    # The org first, then the sort-key prefix, within the receipts' window.
    assert "WHERE org = {org:String} AND (kind, namespace, item_key) IN" in sql
    assert "ts >= now() - toIntervalDay({days:UInt16})" in sql
    assert read.params == {"org": ORG, "items": items, "days": 190, "service": "process:"}
    assert await store.credit_counts(ORG, [], days=190, ch=ch) == {}
    assert len(ch.statements()) == 1


async def test_the_uncited_set_is_the_runs_receipts_less_its_credits() -> None:
    ch = RecordingCH().on("FROM", [{"kind": "document", "item_key": "kb://b"}])
    assert await store.uncited_for_run(ORG, HOME, "r1", ch=ch) == [("document", "kb://b")]
    (read,) = ch.statements()
    sql = " ".join(read.sql.split())
    assert sql.startswith("SELECT kind, item_key FROM loom.read_receipts WHERE org = {org:String}")
    assert (
        "HAVING (kind, item_key) NOT IN ( SELECT kind, item_key FROM loom.citation_credits" in sql
    )
    assert sql.count("run_id = {run:String}") == 2
    # Only the kinds a credit can name: a served list entry or skill is never uncited.
    assert "AND kind IN {kinds:Array(String)} GROUP BY kind, item_key" in sql
    assert read.params == {"org": ORG, "ns": HOME, "run": "r1", "kinds": ["document", "memory"]}


class _Local:
    """Runs each read on clickhouse-local in the database kept under `path`, `setup` first
    (`tests/unit/clickhouse_local.py`)."""

    def __init__(self, setup: list[str], path: Path) -> None:
        self.setup, self.path = setup, path

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        setup, self.setup = self.setup, []
        return clickhouse_local.run(setup, sql, params, path=self.path)


def _credit_values(*rows: tuple[str, str, str, int, str]) -> str:
    """(item_key, actor, user_id, user_bound, run_id) rows of documents in HOME."""
    return ", ".join(
        f"('{ORG}', '{HOME}', 'document', '{key}', 4, '{actor}', '{user}', {bound}, '{run}')"
        for key, actor, user, bound, run in rows
    )


_CREDIT_COLUMNS = "(org, namespace, kind, item_key, version, actor, user_id, user_bound, run_id)"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_one_token_naming_many_users_counts_once_on_clickhouse(tmp_path: Path) -> None:
    """Five credits under five users the request named count one citer; two users a
    service account's credential bound count two; a person who checks an item with their
    own token, which binds no user, and labels it as their folded self counts once."""
    named = [("kb://acme/a.md", "process:sa:bot", f"u{n}", 0, f"r{n}") for n in range(5)]
    bound = [("kb://acme/b.md", "process:sa:bot", user, 1, "r9") for user in ("ada", "bo")]
    person = [
        ("kb://acme/c.md", "human:bo@example.com", "-", 0, "r10"),
        ("kb://acme/c.md", "human:bo@example.com", "bo@example.com", 1, "r11"),
    ]
    insert = f"INSERT INTO {store.TABLE} {_CREDIT_COLUMNS} VALUES " + _credit_values(
        *named, *bound, *person
    )
    ch = _Local([clickhouse_local.ddl("citation_credits"), insert], tmp_path)
    keys = ("kb://acme/a.md", "kb://acme/b.md", "kb://acme/c.md")
    items = [("document", HOME, key) for key in keys]
    assert await store.credit_counts(ORG, items, days=190, ch=ch) == {  # type: ignore[arg-type]
        ("document", HOME, "kb://acme/a.md"): 1,
        ("document", HOME, "kb://acme/b.md"): 2,
        ("document", HOME, "kb://acme/c.md"): 1,
    }
    assert await store.credit_counts("other", items, days=190, ch=ch) == {}  # type: ignore[arg-type]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_uncited_set_on_clickhouse(tmp_path: Path) -> None:
    served = ", ".join(
        f"('{ORG}', '{HOME}', '{kind}', '{key}', 'knowledge.search', '{run}')"
        for kind, key, run in (
            ("document", "kb://acme/a.md", "r1"),
            ("document", "kb://acme/b.md", "r1"),
            ("document", "kb://acme/c.md", "r1"),
            ("document", "kb://acme/b.md", "r1"),
            ("document", "kb://acme/d.md", "r2"),
            ("memory", "refunds/window", "r1"),
            # Served, but of kinds no credit names.
            ("list_entry", "kb://acme/e.md", "r1"),
            ("skill", "triage", "r1"),
        )
    )
    setup = [
        clickhouse_local.ddl("read_receipts"),
        clickhouse_local.ddl("citation_credits"),
        "INSERT INTO loom.read_receipts (org, namespace, kind, item_key, operation, run_id) "
        f"VALUES {served}",
        f"INSERT INTO {store.TABLE} {_CREDIT_COLUMNS} VALUES "
        + _credit_values(("kb://acme/b.md", "human:ada", "ada", 1, "r1")),
    ]
    ch = _Local(setup, tmp_path)
    assert await store.uncited_for_run(ORG, HOME, "r1", ch=ch) == [  # type: ignore[arg-type]
        ("document", "kb://acme/a.md"),
        ("document", "kb://acme/c.md"),
        ("memory", "refunds/window"),
    ]


# ------------------------------------------------------------- the quote check's op


def _check_input(*refs: tuple[str, int]) -> KnowledgeCitationsCheckInput:
    """A check of one citation per (namespace, version) of `refs`, of `kb://acme/<n>.md`."""
    return KnowledgeCitationsCheckInput(
        org=ORG,
        namespace=HOME,
        citations=[
            Citation.model_validate(
                {
                    "ref": {"namespace": ns, "key": f"kb://acme/{n}.md", "version": version},
                    "quote": "Refunds are accepted within thirty days.",
                }
            )
            for n, (ns, version) in enumerate(refs)
        ],
    )


def _answer(
    verdict: str, revision: int = 0, version: int = 0, namespace: str = HOME
) -> CitationAnswer:
    """An answer compared with the row of `revision` stored as `version` in `namespace`."""
    answer = CitationAnswer.model_validate({"verdict": verdict})
    answer._doc_revision, answer._doc_version = revision, version
    answer._stored_at = (namespace, "kb://acme/stored.md")
    return answer


def _checked(*answers: CitationAnswer) -> Callable[..., Any]:
    async def check_citations(*_: Any, **__: Any) -> KnowledgeCitationsCheckOutput:
        return KnowledgeCitationsCheckOutput(citations=list(answers), verdict_counts={}, note="")

    return check_citations


@pytest.fixture
def credited(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[CreditItem], str]]:
    """Each `record` call of the quote check: (basis, items, org)."""
    calls: list[tuple[str, list[CreditItem], str]] = []

    def record(basis: str, items: Any, *, org: str, **_: Any) -> int:
        calls.append((basis, list(items), org))
        return 0

    async def no_discussion(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(citation_credits, "record", record)
    monkeypatch.setattr(discussion_hits, "attach_discussion", no_discussion)
    return calls


async def test_a_found_citation_credits_its_document_and_no_other_verdict_does(
    credited: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = (
        _answer("found", 7, 70),
        _answer("not_in_cited_revision", 3, 30, READ),
        _answer("found", 5, 50, READ),
    )
    monkeypatch.setattr(citations, "check_citations", _checked(*answers))
    out = await citations.handle_knowledge_citations_check(
        _check_input(("", 4), (READ, 3), (READ, 0))
    )
    assert [a.verdict for a in out.citations] == ["found", "not_in_cited_revision", "found"]
    # The cited revision when the reference names one, else the one compared; the
    # namespace of the row the check compared.
    assert credited == [
        (
            "citation_check",
            [
                CreditItem("document", HOME, "kb://acme/0.md", 4, 70),
                CreditItem("document", READ, "kb://acme/2.md", 5, 50),
            ],
            ORG,
        )
    ]


async def test_a_row_that_keeps_references_credits_nothing(
    credited: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`cite` and `recheck_pointers` check a stored reference through the same code, for
    the row and not for a run."""
    citing = _check_input((HOME, 1)).citations
    monkeypatch.setattr(citations, "check_citations", _checked(_answer("found", 1, 10)))
    monkeypatch.setattr(citations, "current_auth", lambda: None)
    await citations.cite(ORG, HOME, citing)
    token = {"ref": citing[0].ref.model_dump(), "recheck": "12:40:" + "a" * 64}
    monkeypatch.setattr(citations.citation_pointer, "rechecks", lambda _: [token])
    await citations.recheck_pointers(ORG, HOME, [{"stored": True}])
    assert credited == []


# --------------------------------------------------------------- an answer's quotes

ASKER = Labeler(key="ada@example.com", kind="person", user_id="ada@example.com", actor="human:ada")
WINDOW = "Refunds are accepted within thirty days of purchase, with a receipt."
QUOTED_TEXT = (
    'Thirty days [memory:refunds/window@v3 | "accepted within thirty days of purchase"], '
    'per [doc:kb://acme/refunds.md, revision 4 | "thirty days of purchase, with a receipt"], '
    "and no fee [memory:refunds/fees@v2]."
)


def _receipt(op: str, arguments: dict[str, Any], result: dict[str, Any]) -> Receipt:
    return Receipt(op, arguments, result, "model_tool", 1)


QUOTE_RECEIPTS = [
    _receipt(
        "memory.get",
        {"namespace": READ, "memory_key": "refunds/window"},
        {"found": True, "memory_key": "refunds/window", "version": 3, "value": WINDOW},
    ),
    _receipt(
        "memory.get",
        {"namespace": READ, "memory_key": "refunds/fees"},
        {"found": True, "memory_key": "refunds/fees", "version": 2, "value": "No fee applies."},
    ),
    _receipt(
        "knowledge.get",
        {"namespace": HOME, "source_uri": "kb://acme/refunds.md"},
        {"found": True, "source_uri": "kb://acme/refunds.md", "revision": 4, "content": WINDOW},
    ),
]


def _check_text(text: str, spans: Sequence[CitationSpan] = ()) -> Checked:
    return evidence.check(text, QUOTE_RECEIPTS, spans, unknown_names=[], require_quotes=False)


def _quoting_answer(
    text: str = QUOTED_TEXT, spans: Sequence[CitationSpan] = (), **kw: Any
) -> runtime.Answer:
    """An answer whose final text quoted two of its reads, checked as the answer's checks
    check it."""
    checked = _check_text(text, spans)
    kw.setdefault("answer_set", AnswerSet(HOME, (HOME, READ)))
    state = agent.State(receipts=list(QUOTE_RECEIPTS), checked=checked)
    return runtime.Answer(
        run_id=state.run_id, text=[text], state=state, citations=checked.citations, **kw
    )


def _quoting_ticket(**kw: Any) -> runtime.Ticket:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": HOME,
        "token": "t",
        "slot": 1,
        "asker": "",
        "answer_set": AnswerSet(HOME, (HOME, READ)),
        "reader_digest": "reader",
        "asker_labeler": ASKER,
    }
    return runtime.Ticket(**{**base, **kw})


@pytest.fixture
def recordable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An answer's record is written to a recording client, with no erasure unfinished."""
    RecordingCH().install(monkeypatch)

    async def no_erasure(
        org: str,
        since_s: int,
        margin_s: int,
        *,
        limit: int | None = None,
        skip_abandoned: bool = False,
    ) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(ledger_reads, "unfinished_since", no_erasure)


async def test_a_recorded_answer_credits_the_items_it_quoted_under_its_asker(
    caller: Any, fleet: list[bool], queued: list[Any], recordable: None
) -> None:
    answer = _quoting_answer()
    assert await runtime._record(_quoting_ticket(), answer)
    [rows] = queued
    assert [(r["kind"], r["namespace"], r["item_key"], r["version"]) for r in rows] == [
        ("memory", READ, "refunds/window", 3),
        ("document", HOME, "kb://acme/refunds.md", 4),
    ]
    assert {(r["basis"], r["operation"], r["run_id"]) for r in rows} == {
        ("quote_verified", "assistant.ask", answer.run_id)
    }
    assert {(r["user_id"], r["user_bound"]) for r in rows} == {("ada@example.com", 1)}


async def test_a_document_its_provider_span_quoted_is_credited(
    caller: Any, fleet: list[bool], queued: list[Any], recordable: None
) -> None:
    """On a route that sends reads as search results, the answer writes the document's
    marker with no quote, and the provider span that holds on it is the quote."""
    read = QUOTE_RECEIPTS[2]
    (result,), _ = search_results.documents(read.op, read.result)
    text = f"Thirty days {result.marker}."
    span = CitationSpan(result, result.source, "thirty days of purchase", 0, 1)
    answer = _quoting_answer(text, [span])
    assert await runtime._record(_quoting_ticket(), answer)
    [[row]] = queued
    assert (row["kind"], row["namespace"], row["item_key"], row["version"]) == (
        "document",
        HOME,
        "kb://acme/refunds.md",
        4,
    )
    assert row["basis"] == "quote_verified"


async def test_an_unrecorded_or_mirrored_answer_credits_nothing(
    caller: Any, queued: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    RecordingCH().install(monkeypatch)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _: False)
    gated = await runtime._record(_quoting_ticket(), _quoting_answer())
    mirrored = await runtime._record(
        _quoting_ticket(mirrored=True, asker_labeler=None), _quoting_answer(mirrored=True)
    )
    assert (gated, mirrored, queued) == (False, False, [])


def test_an_item_cited_bare_then_quoted_is_quoted() -> None:
    text = (
        "Thirty days [memory:refunds/window@v3], "
        'as [memory:refunds/window@v3 | "accepted within thirty days of purchase"] says.'
    )
    checked = _check_text(text)
    delivered = {c.text for c in checked.citations}
    (item,) = evidence.cited_items(checked, home=HOME, delivered=delivered)
    assert (item.item_key, item.quoted) == ("refunds/window", True)


def test_past_the_cap_a_new_item_is_left_out_and_a_held_one_is_still_quoted() -> None:
    quote = '"accepted within thirty days of purchase"'
    bare = " ".join(f"[memory:k{i}@v1]" for i in range(MAX_CITED_ITEMS))
    text = f"{bare} [memory:k{MAX_CITED_ITEMS}@v1 | {quote}] [memory:k0@v1 | {quote}]"
    hits = [
        {"memory_key": f"k{i}", "version": 1, "value": WINDOW} for i in range(MAX_CITED_ITEMS + 1)
    ]
    read = _receipt("memory.search", {"namespace": HOME}, {"results": hits})
    checked = evidence.check(text, [read], (), unknown_names=[], require_quotes=False)
    delivered = {c.text for c in checked.citations}
    items = evidence.cited_items(checked, home=HOME, delivered=delivered)
    assert [item.item_key for item in items] == [f"k{i}" for i in range(MAX_CITED_ITEMS)]
    assert [item.item_key for item in items if item.quoted] == ["k0"]


# ----------------------------------------------------------------- a person's label


def _record_of(*citations: CitedItem, read: tuple[str, ...]) -> AnswerRecord:
    return AnswerRecord(
        org=ORG,
        home=HOME,
        run_id="assistant-" + "a" * 32,
        answered_at=datetime(2026, 3, 1, 12, 0),
        answer_sha256="c" * 64,
        namespaces_read=read,
        citations=citations,
        audience="",
        user_id="ada@example.com",
        actor="human:ada@example.com",
        retention_days=365,
    )


async def test_a_label_credits_only_what_the_labeler_reads_now_in_the_namespaces_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored citation is never credited as it stands: its namespace must be one the
    answer read, the labeler must read it as a viewer now, its version be known, and a
    read now find the item."""
    gone = CitedItem("document", HOME, "kb://acme/gone.md", 2, -1, True)
    kept = CitedItem("document", HOME, "kb://acme/refunds.md", 4, 3, True)
    unknown = CitedItem("memory", HOME, "refunds/draft", 0, -1, True)
    unread = CitedItem("memory", READ, "refunds/window", 3, -1, True)
    unverified = CitedItem("memory", "billing", "refunds/fees", 2, -1, True)
    outside = CitedItem("memory", "elsewhere", "refunds/other", 1, -1, True)
    reach: dict[str, bool | None] = {HOME: True, READ: False, "billing": None, "elsewhere": True}
    asked: list[tuple[str, list[CreditItem]]] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        assert (org, role) == (ORG, Role.VIEWER)
        return reach[namespace]

    async def live_items(org: str, namespace: str, items: Any) -> set[tuple[str, str]]:
        asked.append((namespace, list(items)))
        return {(i.kind, i.item_key) for i in items if i.item_key != "kb://acme/gone.md"}

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(citation_credits, "live_items", live_items)
    request_work.begin()
    record = _record_of(
        gone, kept, unknown, unread, unverified, outside, read=(HOME, READ, "billing")
    )
    assert await label_credits(ORG, record) == [
        CreditItem("document", HOME, "kb://acme/refunds.md", 4, chunk_idx=3)
    ]
    # One read in the one namespace the labeler reads, without the unknown version.
    assert asked == [
        (
            HOME,
            [
                CreditItem("document", HOME, "kb://acme/gone.md", 2),
                CreditItem("document", HOME, "kb://acme/refunds.md", 4, chunk_idx=3),
            ],
        )
    ]
    # A reach that could not be verified credits nothing and leaves the label answered.
    assert not fail_closed.answered_unverified()


async def test_live_items_reads_each_kind_once_for_the_kinds_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[tuple[str, str, list[str]]] = []

    async def admitted_heads(
        org: str, namespace: str, uris: list[str], *, columns: Sequence[str] = ()
    ) -> dict[str, Any]:
        # the label columns alone (`admitted_heads` adds them), never a title or metadata
        assert columns == ()
        reads.append(("documents", namespace, uris))
        return {"kb://acme/refunds.md": {}}

    async def rows_by_keys(org: str, namespace: str, keys: list[str]) -> list[Any]:
        reads.append(("memory", namespace, keys))
        return [SimpleNamespace(memory_key="refunds/window")]

    monkeypatch.setattr(documents_repo, "admitted_heads", admitted_heads)
    monkeypatch.setattr(handlers, "rows_by_keys", rows_by_keys)
    items = [
        CreditItem("document", HOME, "kb://acme/refunds.md", 4),
        CreditItem("document", HOME, "kb://acme/gone.md", 2),
        CreditItem("memory", HOME, "refunds/window", 3),
        CreditItem("memory", HOME, "refunds/fees", 1),
    ]
    assert await citation_credits.live_items(ORG, HOME, items) == {
        ("document", "kb://acme/refunds.md"),
        ("memory", "refunds/window"),
    }
    assert reads == [
        ("documents", HOME, ["kb://acme/refunds.md", "kb://acme/gone.md"]),
        ("memory", HOME, ["refunds/window", "refunds/fees"]),
    ]
    reads.clear()
    assert await citation_credits.live_items(ORG, HOME, items[:1]) == {
        ("document", "kb://acme/refunds.md")
    }
    assert [kind for kind, _, _ in reads] == ["documents"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_document_is_live_for_a_label_only_where_its_label_scope_admits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace's own live documents the labeler's label scope admits, as the citation
    check reads them: not one carrying a removed entry the labeler does not hold, a
    deleted one, a readable shadow's row at the same address or another namespace's."""
    shadow = naming.shadow_of(HOME)

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        assert (org, list(targets)) == (ORG, [HOME])
        return label_scope.LabelScope(
            targets=(HOME,), unheld={HOME: ("user:bo@example.com",)}, shadows={shadow: (0,)}
        )

    monkeypatch.setattr(label_scope, "scope", scope)
    rows = ", ".join(
        f"('{ORG}', '{ns}', 'kb://acme/{key}.md', 'Refunds.', {version}, {gone}, {removed})"
        for ns, key, version, gone, removed in (
            (HOME, "a", 1, "NULL", "[]"),
            (HOME, "b", 1, "NULL", "['user:bo@example.com']"),
            (HOME, "c", 2, "now()", "[]"),
            (shadow, "d", 1, "NULL", "[]"),
            (READ, "e", 1, "NULL", "[]"),
        )
    )
    ch = _Local(
        [
            clickhouse_local.ddl("documents"),
            "INSERT INTO loom.documents"
            " (org, namespace, source_uri, content, version, superseded_at, reach_removed)"
            f" VALUES {rows}",
        ],
        tmp_path,
    )
    uris = [f"kb://acme/{key}.md" for key in "abcde"]
    admitted = await documents_repo.admitted_heads(ORG, HOME, uris, columns=(), ch=ch)  # type: ignore[arg-type]
    assert set(admitted) == {"kb://acme/a.md"}
    assert await documents_repo.admitted_heads(ORG, HOME, [], columns=(), ch=ch) == {}  # type: ignore[arg-type]


async def test_a_document_is_live_for_a_label_as_the_postgres_head_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the newer of a source's head and its ClickHouse row
    answers, as the citation check reads it: a commit ClickHouse does not hold yet is
    live, a deleted head hides ClickHouse's older live row, a head carrying a removed
    entry the labeler does not hold is not admitted, and a source with no head is read
    from ClickHouse."""

    def row(
        key: str, version: int, *, gone: bool = False, removed: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        return {
            "source_uri": f"kb://acme/{key}.md",
            "version": version,
            "superseded_at": datetime(2026, 1, 5) if gone else None,
            "label_set_id": 0,
            "reach_removed": list(removed),
        }

    heads = {
        "kb://acme/new.md": row("new", 1),
        "kb://acme/deleted.md": row("deleted", 3, gone=True),
        "kb://acme/held.md": row("held", 2, removed=("user:bo@example.com",)),
    }

    async def read_heads(
        org: str, ns: str, uris: list[str], *, columns: tuple[str, ...] = ()
    ) -> dict[str, pg_documents.Head]:
        # the head's state and label alone, never its text
        assert (org, ns) == (ORG, HOME)
        assert columns == (
            "source_uri",
            "version",
            "superseded_at",
            "label_set_id",
            "reach_removed",
        )
        # each delivery still owed: ClickHouse is behind, not erased
        return {u: pg_documents.Head(heads[u], owed=True) for u in uris if u in heads}

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=(HOME,), unheld={HOME: ("user:bo@example.com",)})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", read_heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    ch = (
        RecordingCH()
        .on("FROM loom.documents FINAL", [row("deleted", 2), row("held", 1), row("settled", 4)])
        # no privacy removal is purged at an owed head's address
        .on("FROM loom.document_removals FINAL", [])
    )
    uris = [f"kb://acme/{key}.md" for key in ("new", "deleted", "held", "settled")]
    admitted = await documents_repo.admitted_heads(ORG, HOME, uris, columns=(), ch=ch)  # type: ignore[arg-type]
    assert set(admitted) == {"kb://acme/new.md", "kb://acme/settled.md"}
