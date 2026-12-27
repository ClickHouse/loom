"""The citation prior against a live server: `citation_prior` on `knowledge.search` and on
`search.query`'s knowledge section reorders the served document hits by how many distinct
callers cited each document. Without the field, at 0, and over documents nobody cited,
the answer's hits are the same; one citer counts once however often it checks and
whichever users it names; a credit in another namespace or another org moves nothing;
`loom call` serves the order HTTP serves; and no answer carries a credit.

Skips without LOOM_BASE_URL; reads credit rows through the suite's ClickHouse
(LOOM_CH_HOST).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

CREDIT = re.compile("credit", re.IGNORECASE)


def _keys(value: Any) -> Iterator[str]:
    """Every object key of a JSON answer, at any depth."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner)


@dataclass
class Kb:
    """Two namespaces of a fresh org, a writer token for both and a reader of the first."""

    base: str
    org: str
    ns: str
    other: str
    token: str
    mint: Callable[..., str]

    def ok(self, op: str, body: dict[str, Any], *, token: str = "") -> dict[str, Any]:
        r = httpx.post(
            f"{self.base}/v1/{op}",
            json={"org": self.org, "namespace": self.ns, **body},
            headers={"Authorization": f"Bearer {token or self.token}"},
            timeout=60,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
        out = dict(r.json())
        assert not [k for k in _keys(out) if CREDIT.search(k)], f"{op} carries a credit"
        return out

    def add(self, nonce: str, n: int, *, namespace: str = "") -> tuple[str, str]:
        """A runbook at a fresh address and a quote of it; every runbook of a nonce reads
        alike, so a search ranks them close together."""
        uri = f"runbooks/{nonce}-{n}.md"
        text = f"Runbook for {nonce}.\n\nThe sweep keeps every pinned row of {nonce} number {n}.\n"
        body = {"source_uri": uri, "content": text, "title": "Runbook"}
        self.ok("knowledge.add", {**body, "namespace": namespace or self.ns})
        return uri, f"keeps every pinned row of {nonce} number {n}"

    def person(self, email: str, namespaces: list[str]) -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=["writer"],
            subject=email,
            is_service_account=False,
        )

    def cite(self, token: str, uri: str, quote: str, *, namespace: str = "", **fields: Any) -> None:
        """A check of `quote` in `uri` that finds it, sent under the namespace it cites, so
        a token of that namespace alone may send it; `fields` adds to the request."""
        namespace = namespace or self.ns
        ref = {"namespace": namespace, "key": uri, "version": 1}
        body = {"namespace": namespace, "citations": [{"ref": ref, "quote": quote}], **fields}
        out = self.ok("knowledge.citations.check", body, token=token)
        assert [c["verdict"] for c in out["citations"]] == ["found"]


def _org(control_plane_url: str, mint_test_token: Any, suffix: str) -> Kb:
    org = unique_org("prior")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="prior-writer")
    return Kb(control_plane_url, org, f"kb-{suffix}", f"hr-{suffix}", token, mint_test_token)


@pytest.fixture
def kb(control_plane_url: str, mint_test_token: Any) -> Kb:
    return _org(control_plane_url, mint_test_token, uuid.uuid4().hex[:8])


def _citers(ch_client: Any, org: str, namespace: str, uri: str) -> int:
    rows = ch_client.query(
        "SELECT uniqExact(actor) FROM loom.citation_credits"
        " WHERE org = {org:String} AND namespace = {ns:String} AND item_key = {uri:String}",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return int(rows[0][0])


def _checks(ch_client: Any, org: str, namespace: str, uri: str) -> tuple[int, int, int]:
    """The credits of `uri` as (rows, distinct users named, rows whose user the
    credential vouched for)."""
    rows = ch_client.query(
        "SELECT count(), uniqExact(user_id), countIf(user_bound = 1) FROM loom.citation_credits"
        " WHERE org = {org:String} AND namespace = {ns:String} AND item_key = {uri:String}",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return int(rows[0][0]), int(rows[0][1]), int(rows[0][2])


def _search(kb: Kb, op: str, query: str, token: str = "", **fields: Any) -> list[dict[str, Any]]:
    """The document hits `op` serves for `query` in the first namespace alone."""
    body = {"query": query, "namespace_scope": "this", "top_k": 10, **fields}
    out = kb.ok(op, body, token=token)
    return list((out if op == "knowledge.search" else out["knowledge"])["results"])


def _order(hits: list[dict[str, Any]]) -> list[str]:
    return [h["source_uri"] for h in hits]


OPS = ("knowledge.search", "search.query")


@pytest.mark.parametrize("op", OPS)
def test_a_prior_of_zero_serves_the_hits_unchanged_beside_credits(
    kb: Kb, ch_client: Any, op: str
) -> None:
    nonce = f"zqprior{uuid.uuid4().hex[:10]}"
    docs = [kb.add(nonce, n) for n in range(3)]
    plain = _search(kb, op, nonce)
    assert sorted(_order(plain)) == sorted(uri for uri, _ in docs)
    assert _search(kb, op, nonce, citation_prior=0) == plain
    # Over documents nobody cited, a prior above 0 moves nothing and names no reason.
    assert _search(kb, op, nonce, citation_prior=1) == plain
    uri, quote = docs[-1]
    kb.cite(kb.person(f"ada-{nonce}@example.com", [kb.ns]), uri, quote)
    assert wait_until(lambda: _citers(ch_client, kb.org, kb.ns, uri) == 1 or None)
    assert _search(kb, op, nonce, citation_prior=0) == plain
    assert _search(kb, op, nonce) == plain


@pytest.mark.parametrize("op", OPS)
def test_the_document_more_callers_cited_ranks_first(kb: Kb, ch_client: Any, op: str) -> None:
    nonce = f"zqprior{uuid.uuid4().hex[:10]}"
    docs = dict(kb.add(nonce, n) for n in range(2))
    plain = _order(_search(kb, op, nonce))
    assert len(plain) == 2
    second = plain[1]
    for email in (f"ada-{nonce}@example.com", f"bo-{nonce}@example.com"):
        kb.cite(kb.person(email, [kb.ns]), second, docs[second])
    assert wait_until(lambda: _citers(ch_client, kb.org, kb.ns, second) == 2 or None)

    hits = _search(kb, op, nonce, citation_prior=0.5)
    assert _order(hits) == [second, plain[0]]
    assert hits[0]["matched_by"][-1] == "citation_prior"
    assert "citation_prior" not in hits[1]["matched_by"]


@pytest.mark.parametrize("op", OPS)
def test_one_citer_counts_once_however_often_and_for_whomever_it_checks(
    kb: Kb, ch_client: Any, op: str
) -> None:
    """One service token checks the first hit three times, each naming a user it does not
    vouch for, and two people check the second once each. As one citer the token raises
    the first hit by half of what the two raise the second, so the second ranks first;
    counted as three, it would keep the first hit first."""
    nonce = f"zqprior{uuid.uuid4().hex[:10]}"
    docs = dict(kb.add(nonce, n) for n in range(2))
    first, second = _order(_search(kb, op, nonce))
    bot = kb.mint(org=kb.org, namespaces=[kb.ns], roles=["writer"], subject=f"bot-{nonce}")
    for name in ("ada", "bo", "cy"):
        kb.cite(bot, first, docs[first], user_id=f"{name}-{nonce}@example.com")
    for name in ("di", "ed"):
        kb.cite(kb.person(f"{name}-{nonce}@example.com", [kb.ns]), second, docs[second])
    assert wait_until(lambda: _checks(ch_client, kb.org, kb.ns, first) == (3, 3, 0) or None)
    assert wait_until(lambda: _citers(ch_client, kb.org, kb.ns, second) == 2 or None)

    hits = _search(kb, op, nonce, citation_prior=1)
    assert _order(hits) == [second, first]
    assert [h["matched_by"][-1] for h in hits] == ["citation_prior", "citation_prior"]


@pytest.mark.parametrize("op", OPS)
def test_credits_in_another_namespace_or_org_move_nothing(
    kb: Kb, ch_client: Any, control_plane_url: str, mint_test_token: Any, op: str
) -> None:
    nonce = f"zqprior{uuid.uuid4().hex[:10]}"
    numbers = {kb.add(nonce, n)[0]: n for n in range(2)}
    reader = kb.person(f"vi-{nonce}@example.com", [kb.ns])
    plain = _search(kb, op, nonce, token=reader)
    second = numbers[_order(plain)[1]]
    # The same address in a namespace the reader does not read, cited by two callers.
    uri, quote = kb.add(nonce, second, namespace=kb.other)
    for email in (f"ada-{nonce}@example.com", f"bo-{nonce}@example.com"):
        kb.cite(kb.person(email, [kb.other]), uri, quote, namespace=kb.other)
    # The same namespace and address in another org, cited there.
    elsewhere = _org(control_plane_url, mint_test_token, kb.ns.removeprefix("kb-"))
    elsewhere.add(nonce, second)
    elsewhere.cite(elsewhere.person(f"cy-{nonce}@example.com", [kb.ns]), uri, quote)
    assert wait_until(lambda: _citers(ch_client, kb.org, kb.other, uri) == 2 or None)
    assert wait_until(lambda: _citers(ch_client, elsewhere.org, kb.ns, uri) == 1 or None)

    assert _search(kb, op, nonce, token=reader, citation_prior=1) == plain


def test_loom_call_serves_the_order_http_serves(
    kb: Kb,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    nonce = f"zqprior{uuid.uuid4().hex[:10]}"
    docs = dict(kb.add(nonce, n) for n in range(2))
    second = _order(_search(kb, "search.query", nonce))[1]
    kb.cite(kb.person(f"ada-{nonce}@example.com", [kb.ns]), second, docs[second])
    assert wait_until(lambda: _citers(ch_client, kb.org, kb.ns, second) == 1 or None)

    monkeypatch.setenv("LOOM_API_KEY", kb.token)
    capsys.readouterr()
    argv = ["call", "search.query", f"query={nonce}", "namespace_scope=this", "top_k:=10"]
    scope = ["--org", kb.org, "--namespace", kb.ns, "--server", kb.base]
    assert cli.main([*argv, "citation_prior:=0.5", *scope]) == 0
    called = json.loads(capsys.readouterr().out)["knowledge"]["results"]
    served = _search(kb, "search.query", nonce, citation_prior=0.5)
    assert _order(called) == _order(served) and _order(served)[0] == second
    assert [h["matched_by"] for h in called] == [h["matched_by"] for h in served]
