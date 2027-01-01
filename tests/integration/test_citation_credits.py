"""Citation credits against a live server: a found citation of `knowledge.citations.check`
credits its document against the caller's run, and the run's other served documents take
none. The table refuses a mirror's name, an erasure takes the credits of its scope and
leaves the others with a census of none, a citation of a document the caller cannot read
credits nothing, users a token only names are stored unbound and count as one citer,
nothing is written while a live replica lacks the table, and no answer carries a credit.

Skips without LOOM_BASE_URL; reads and seeds rows through the suite's ClickHouse
(LOOM_CH_HOST).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.knowledge.store import citation_credits as store
from tests.integration import _erasure_counts as erasure_counts
from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

OP = "knowledge.citations.check"


def _nonce() -> str:
    return f"zqcredit{uuid.uuid4().hex[:10]}"


@dataclass
class Kb:
    """Two namespaces of a fresh org and a writer token for both."""

    base: str
    org: str
    ns: str
    other: str
    token: str
    mint: Callable[..., str]

    def post(
        self,
        op: str,
        body: dict[str, Any],
        *,
        token: str = "",
        namespace: str = "",
        run: str = "",
        request_id: str = "",
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        if request_id:
            headers["X-Request-Id"] = request_id
        return httpx.post(
            f"{self.base}/v1/{op}",
            json={"org": self.org, "namespace": namespace or self.ns, **body},
            headers=headers,
            timeout=60,
        )

    def ok(self, op: str, body: dict[str, Any], **kw: str) -> dict[str, Any]:
        r = self.post(op, body, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
        # No answer carries a credit or a count of them.
        assert "citation_credit" not in r.text and "credit_count" not in r.text
        return r.json()

    def add(self, nonce: str, n: int, *, namespace: str = "") -> tuple[str, str]:
        """A runbook at a fresh address and a quote of it."""
        uri = f"runbooks/{nonce}-{n}.md"
        text = f"Runbook {n} for {nonce}.\n\nThe sweep keeps every pinned row of {nonce}-{n}.\n"
        body = {"source_uri": uri, "content": text, "title": "Runbook"}
        self.ok("knowledge.add", body, namespace=namespace)
        return uri, f"keeps every pinned row of {nonce}-{n}"

    def person(self, email: str, namespaces: list[str], role: str = "writer") -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=[role],
            subject=email,
            is_service_account=False,
        )

    def erased(self, scope_type: str, scope_value: str) -> dict[str, Any]:
        """The receipt of an erasure of `scope_value`, sent again while a step left rows."""
        admin = self.mint(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        )
        body = {
            "org": self.org,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": "ops@example.com",
        }
        receipt: dict[str, Any] = {}
        for _ in range(3):
            r = httpx.post(
                f"{self.base}/v1/erasure.request",
                json=body,
                headers={"Authorization": f"Bearer {admin}"},
                timeout=180.0,
            )
            assert r.status_code == 200, r.text[:400]
            receipt = r.json()
            if receipt["status"] == "completed":
                break
        assert receipt["status"] == "completed", receipt
        return receipt


@pytest.fixture
def kb(control_plane_url: str, mint_test_token: Any) -> Kb:
    org = unique_org("credit")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="credit-writer")
    suffix = uuid.uuid4().hex[:8]
    return Kb(control_plane_url, org, f"kb-{suffix}", f"hr-{suffix}", token, mint_test_token)


class _Reads:
    """The store's reads through the suite's ClickHouse client."""

    def __init__(self, ch_client: Any) -> None:
        self.ch = ch_client

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        result = self.ch.query(sql, parameters=params or {})
        return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def _credits(ch_client: Any, org: str, **where: str) -> list[tuple[Any, ...]]:
    """The org's credits as (namespace, item_key, run_id, basis, actor), sorted, where each
    column of `where` equals its value."""
    return sorted(
        (r["namespace"], r["item_key"], r["run_id"], r["basis"], r["actor"])
        for r in _rows(ch_client, org, **where)
    )


def _rows(ch_client: Any, org: str, **where: str) -> list[dict[str, Any]]:
    """The org's credit rows, whole, where each column of `where` equals its value, sorted
    by namespace, key, request and user. The two columns no test can know are checked
    here and left out: `ts`, stamped within the last quarter hour on the store's clock,
    and `doc_version`, the stored version of the document row the check compared, which a
    found check always has."""
    clause = "".join(f" AND {column} = {{{column}:String}}" for column in where)
    result = ch_client.query(
        "SELECT *, dateDiff('second', ts, now()) AS age FROM loom.citation_credits"
        f" WHERE org = {{org:String}}{clause}",
        parameters={"org": org, **where},
    )
    rows = [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]
    for row in rows:
        age, _ts, doc_version = row.pop("age"), row.pop("ts"), row.pop("doc_version")
        assert 0 <= age < 900 and doc_version > 0, (age, doc_version)
    return sorted(
        rows, key=lambda r: (r["namespace"], r["item_key"], r["request_id"], r["user_id"])
    )


def _credit(
    kb: Kb,
    uri: str,
    *,
    run: str,
    request_id: str,
    actor: str,
    namespace: str = "",
    user_id: str = "-",
) -> dict[str, Any]:
    """The whole row a found check of `uri` at revision 1 writes, but `ts` and
    `doc_version`: a request that names no agent, session or user files `-`, and a user it
    only names is stored unbound."""
    return {
        "org": kb.org,
        "namespace": namespace or kb.ns,
        "kind": "document",
        "item_key": uri,
        "version": 1,
        "chunk_idx": -1,
        "run_id": run,
        "basis": "citation_check",
        "operation": OP,
        "request_id": request_id,
        "actor": actor,
        "source_class": "observed",
        "agent": "-",
        "user_id": user_id,
        "user_bound": 0,
        "session_id": "-",
    }


async def test_a_run_credits_the_documents_its_check_found_and_no_other(
    kb: Kb, ch_client: Any
) -> None:
    nonce, run = _nonce(), f"run-{uuid.uuid4().hex[:12]}"
    request_id = f"cc-{uuid.uuid4().hex[:12]}"
    docs = [kb.add(nonce, n) for n in range(5)]
    # The run is served each document: one read receipt each, under the run.
    for uri, _ in docs:
        assert kb.ok("knowledge.get", {"source_uri": uri}, run=run)["found"]
    citations = [{"ref": {"key": uri, "version": 1}, "quote": quote} for uri, quote in docs[:2]]
    out = kb.ok(OP, {"citations": citations}, run=run, request_id=request_id)
    assert [c["verdict"] for c in out["citations"]] == ["found", "found"]
    assert nonce not in json.dumps(out)

    writer = "process:credit-writer"
    cited = [_credit(kb, uri, run=run, request_id=request_id, actor=writer) for uri, _ in docs[:2]]
    assert wait_until(
        lambda: _rows(ch_client, kb.org) == cited or None, description="the run's credits"
    )
    counts = await store.credit_counts(
        kb.org,
        [("document", kb.ns, uri) for uri, _ in docs],
        days=30,
        ch=_Reads(ch_client),  # type: ignore[arg-type]
    )
    assert counts == {("document", kb.ns, uri): 1 for uri, _ in docs[:2]}


def test_the_table_refuses_a_mirrors_name(ch_client: Any) -> None:
    """Every row of an insert that holds one: a credit is never filed under a mirror."""
    row = [unique_org("credit-mirror"), "acl-" + "0" * 24, "document", "kb://acme/a.md", 1]
    columns = ["org", "namespace", "kind", "item_key", "version"]
    with pytest.raises(Exception, match="ordinary_namespaces_only"):
        ch_client.insert(store.TABLE, [row], column_names=columns)


def test_a_citation_of_a_document_the_caller_cannot_read_credits_nothing(
    kb: Kb, ch_client: Any
) -> None:
    nonce = _nonce()
    uri, quote = kb.add(nonce, 0, namespace=kb.other)
    viewer = kb.person(f"vi-{nonce}@example.com", [kb.ns], role="viewer")
    citation = {"ref": {"namespace": kb.other, "key": uri, "version": 1}, "quote": quote}
    [answer] = kb.ok(OP, {"citations": [citation]}, token=viewer)["citations"]
    assert answer["verdict"] == "unchecked"
    # The writer's check of the same document lands after it; the viewer's left nothing.
    r = kb.post(OP, {"citations": [citation]})
    assert r.status_code == 200, r.text
    request = r.headers["X-Request-Id"]
    expected = [
        _credit(
            kb,
            uri,
            run=f"req:{request}",
            request_id=request,
            actor="process:credit-writer",
            namespace=kb.other,
        )
    ]
    assert wait_until(
        lambda: _rows(ch_client, kb.org) == expected or None, description="the credit"
    )


async def test_one_token_naming_five_users_counts_one_citer(kb: Kb, ch_client: Any) -> None:
    """A whole-namespace token checks the same quote five times, naming another user to
    the transport each time: each credit stores the user it named, unbound, so erasure
    finds it and no credential vouched for the user, and the count of distinct citers is
    one."""
    nonce = _nonce()
    uri, quote = kb.add(nonce, 0)
    viewer = kb.mint(org=kb.org, namespaces=[kb.ns], roles=["viewer"], subject="credit-viewer")
    citation = {"ref": {"key": uri, "version": 1}, "quote": quote}
    named = [(f"u{n}-{nonce}@example.com", f"cc-{n}-{uuid.uuid4().hex[:10]}") for n in range(5)]
    for user, request_id in named:
        body = {"citations": [citation], "user_id": user}
        [answer] = kb.ok(OP, body, token=viewer, request_id=request_id)["citations"]
        assert answer["verdict"] == "found"
    expected = sorted(
        (
            _credit(
                kb,
                uri,
                run=f"req:{request_id}",
                request_id=request_id,
                actor="process:credit-viewer",
                user_id=user,
            )
            for user, request_id in named
        ),
        key=lambda r: (r["request_id"], r["user_id"]),
    )
    assert wait_until(
        lambda: _rows(ch_client, kb.org) == expected or None, description="five credits"
    )
    counts = await store.credit_counts(
        kb.org,
        [("document", kb.ns, uri)],
        days=30,
        ch=_Reads(ch_client),  # type: ignore[arg-type]
    )
    assert counts == {("document", kb.ns, uri): 1}


async def test_a_live_replica_below_the_tables_migration_gates_every_credit(
    kb: Kb, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a live replica runs a build older than the table's migration, whose erasure
    has no step for it, a found check writes no credit and counts it `gated`. The handler
    runs here as the transport runs it, in a request of its own against this process's
    stores, with the replica registry read as holding one such replica beside a current
    one."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import instances, request_work
    from server.core.logging_config import request_id_var
    from server.knowledge.api.models_citations import KnowledgeCitationsCheckInput
    from server.knowledge.app import citation_credits
    from server.knowledge.app.citations import handle_knowledge_citations_check
    from server.observability import metrics
    from server.operations.base import Role

    nonce = _nonce()
    uri, quote = kb.add(nonce, 0)
    live = [{"schema_version": store.MIGRATION}, {"schema_version": store.MIGRATION - 1}]
    monkeypatch.setattr(instances, "live_rows", lambda: live)
    queued: list[Any] = []
    monkeypatch.setattr(citation_credits.CREDITS, "enqueue", queued.append)
    ticks: list[dict[str, Any]] = []
    monkeypatch.setattr(metrics, "record_citation_credit", lambda **tick: ticks.append(tick))
    check = KnowledgeCitationsCheckInput.model_validate(
        {
            "org": kb.org,
            "namespace": kb.ns,
            "citations": [{"ref": {"key": uri, "version": 1}, "quote": quote}],
        }
    )

    async def call() -> Any:
        set_current_auth(
            AuthInfo(
                subject="credit-writer",
                org=kb.org,
                namespaces=(kb.ns,),
                roles=(Role.VIEWER,),
                is_service_account=True,
            )
        )
        request_id_var.set(f"cc-gate-{uuid.uuid4().hex[:10]}")
        with request_work.bind(request_work.RequestWork()):
            return await handle_knowledge_citations_check(check)

    async with _in_process.stores():
        out = await asyncio.create_task(call())
    assert [c.verdict for c in out.citations] == ["found"]
    assert queued == []
    assert ticks == [{"basis": "citation_check", "kind": "document", "outcome": "gated", "n": 1}]


def test_an_erasure_takes_the_credits_of_its_scope_and_leaves_the_others(
    kb: Kb, ch_client: Any
) -> None:
    """A user's erasure takes the credits of the citations they made, by the token that
    cited, and leaves another citer's of the same document; a namespace's takes every
    credit filed under it."""
    nonce = _nonce()
    uri, quote = kb.add(nonce, 0)
    other_uri, other_quote = kb.add(nonce, 1, namespace=kb.other)
    ada, bo = f"ada-{nonce}@example.com", f"bo-{nonce}@example.com"
    for email in (ada, bo):
        token = kb.person(email, [kb.ns, kb.other])
        for namespace, key, words in ((kb.ns, uri, quote), (kb.other, other_uri, other_quote)):
            citation = {"ref": {"namespace": namespace, "key": key, "version": 1}, "quote": words}
            kb.ok(OP, {"citations": [citation]}, token=token)

    def actors() -> list[tuple[str, str]]:
        return sorted({(r[0], r[4]) for r in _credits(ch_client, kb.org)})

    everyone = sorted((ns, f"human:{email}") for ns in (kb.ns, kb.other) for email in (ada, bo))
    assert wait_until(lambda: actors() == everyone or None, description="four credits")

    # Each receipt withholds its counts from its signed-in caller; the ledger row keeps them.
    receipt = kb.erased("user_id", ada)
    erasure_counts.withheld(receipt)
    assert erasure_counts.ledger_census(ch_client, receipt["erasure_id"])[store.TABLE] == 0
    assert actors() == sorted((ns, f"human:{bo}") for ns in (kb.ns, kb.other))
    receipt = kb.erased("namespace", kb.other)
    erasure_counts.withheld(receipt)
    assert erasure_counts.ledger_census(ch_client, receipt["erasure_id"])[store.TABLE] == 0
    assert actors() == [(kb.ns, f"human:{bo}")]
