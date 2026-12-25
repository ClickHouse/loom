"""Citation credits against a live server: a found citation of `knowledge.citations.check`
credits its document against the caller's run, so a run's served documents split into the
ones it cited and the rest. The table refuses a mirror's name, an erasure takes the
credits of its scope and leaves the others, a citation of a document the caller cannot
read credits nothing, and no answer carries a credit.

Skips without LOOM_BASE_URL; reads and seeds rows through the suite's ClickHouse
(LOOM_CH_HOST).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.knowledge.store import citation_credits as store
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
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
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

    def erased(self, scope_type: str, scope_value: str) -> None:
        """An erasure of `scope_value`, sent again while a step left rows."""
        admin = self.mint(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        )
        body = {
            "org": self.org,
            "scope_type": scope_type,
            "scope_value": scope_value,
            "requester": "ops@example.com",
        }
        status = ""
        for _ in range(3):
            r = httpx.post(
                f"{self.base}/v1/erasure.request",
                json=body,
                headers={"Authorization": f"Bearer {admin}"},
                timeout=180.0,
            )
            assert r.status_code == 200, r.text[:400]
            status = r.json()["status"]
            if status == "completed":
                return
        assert status == "completed", body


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
    clause = "".join(f" AND {column} = {{{column}:String}}" for column in where)
    return sorted(
        ch_client.query(
            "SELECT namespace, item_key, run_id, basis, actor FROM loom.citation_credits"
            f" WHERE org = {{org:String}}{clause}",
            parameters={"org": org, **where},
        ).result_rows
    )


async def test_a_run_credits_the_documents_its_check_found_and_the_rest_stay_uncited(
    kb: Kb, ch_client: Any
) -> None:
    nonce, run = _nonce(), f"run-{uuid.uuid4().hex[:12]}"
    docs = [kb.add(nonce, n) for n in range(5)]
    # The run is served each document: one read receipt each, under the run.
    for uri, _ in docs:
        assert kb.ok("knowledge.get", {"source_uri": uri}, run=run)["found"]
    citations = [{"ref": {"key": uri, "version": 1}, "quote": quote} for uri, quote in docs[:2]]
    out = kb.ok(OP, {"citations": citations}, run=run)
    assert [c["verdict"] for c in out["citations"]] == ["found", "found"]
    assert nonce not in json.dumps(out)

    cited = sorted(
        (kb.ns, uri, run, "citation_check", "process:credit-writer") for uri, _ in docs[:2]
    )
    assert wait_until(
        lambda: _credits(ch_client, kb.org) == cited or None, description="the run's credits"
    )
    uncited = sorted(("document", uri) for uri, _ in docs[2:])
    reads = _Reads(ch_client)

    async def left() -> list[tuple[str, str]]:
        return await store.uncited_for_run(kb.org, kb.ns, run, ch=reads)  # type: ignore[arg-type]

    assert sorted(await left()) == uncited
    counts = await store.credit_counts(
        kb.org,
        [("document", kb.ns, uri) for uri, _ in docs],
        days=30,
        ch=reads,  # type: ignore[arg-type]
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
    expected = [(kb.other, uri, f"req:{request}", "citation_check", "process:credit-writer")]
    assert wait_until(
        lambda: _credits(ch_client, kb.org) == expected or None, description="the credit"
    )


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

    kb.erased("user_id", ada)
    assert actors() == [(kb.ns, f"human:{bo}"), (kb.other, f"human:{bo}")]
    kb.erased("namespace", kb.other)
    assert actors() == [(kb.ns, f"human:{bo}")]
