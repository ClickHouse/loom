"""What the document-search tests against a running server share: an op sent past a rate
limit, documents written to one namespace, a word no other document of the run holds, a
lexical `knowledge.search` and the knowledge section of a `search.query` for it, the
addresses of an answer's hits, and a live setting turned on for a block."""

from __future__ import annotations

import contextlib
import secrets
import string
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import httpx

from tests.integration._eventually import overrides_adopted
from tests.integration._resources import past_rate_limit

NS = "docs"


def document_writer(
    url: str,
    mint_test_token: Callable[..., str],
    org: str,
    namespaces: list[str],
    *,
    timeout: int = 60,
) -> httpx.AsyncClient:
    """A client scoped to the namespaces used by this document test."""
    token = mint_test_token(org=org, namespaces=namespaces, roles=["writer"])
    return httpx.AsyncClient(
        base_url=url, timeout=timeout, headers={"Authorization": f"Bearer {token}"}
    )


async def post_op(
    c: httpx.AsyncClient, op: str, body: dict[str, Any], token: str = ""
) -> dict[str, Any]:
    """The answer of `op`, sent again after a rate limit, which names no ignored field."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body, headers=headers))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    answer = dict(r.json())
    assert answer.get("ignored_args", []) == [], answer["ignored_args"]
    return answer


async def write_docs(
    c: httpx.AsyncClient,
    org: str,
    docs: Mapping[str, str],
    *,
    namespace: str = NS,
    token: str = "",
    modified: Mapping[str, str] | None = None,
) -> None:
    """Write `docs`, text by address, each dated by its source as `modified` names."""
    entries = [
        {"source_uri": uri, "content": text}
        | ({"source_modified_at": modified[uri]} if modified and uri in modified else {})
        for uri, text in docs.items()
    ]
    body = {"org": org, "namespace": namespace, "entries": entries}
    await post_op(c, "knowledge.bulk_add", body, token)


def unique_word() -> str:
    """A word of letters alone, which no other document of the run holds."""
    return "zq" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(10))


async def search_docs(c: httpx.AsyncClient, org: str, word: str, **body: Any) -> dict[str, Any]:
    """A `knowledge.search` of the test's namespace for `word`, lexical unless `body`
    says otherwise."""
    request = {
        "org": org,
        "namespace": NS,
        "query": word,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 10,
        **body,
    }
    return await post_op(c, "knowledge.search", request)


async def search_section(c: httpx.AsyncClient, org: str, word: str, **body: Any) -> dict[str, Any]:
    """The knowledge section of a `search.query` of the test's namespace for `word`, with
    no similarity floor."""
    request = {
        "org": org,
        "namespace": NS,
        "query": word,
        "namespace_scope": "this",
        "min_similarity": 0,
        "sections": ["knowledge"],
        **body,
    }
    return dict((await post_op(c, "search.query", request))["knowledge"])


def uris(answer: Mapping[str, Any]) -> list[str]:
    """The addresses of `answer`'s hits, in served order."""
    return [hit["source_uri"] for hit in answer["results"]]


@contextlib.asynccontextmanager
async def setting_on(c: httpx.AsyncClient, name: str, operator: str) -> AsyncIterator[None]:
    """The live setting `name` true on every process of the server for the block, set
    and cleared under the platform admin token `operator`."""
    headers = {"Authorization": f"Bearer {operator}"}

    async def change(body: dict[str, Any]) -> None:
        r = await past_rate_limit(
            lambda: c.post("/v1/admin/settings.set", json={"name": name, **body}, headers=headers)
        )
        assert r.status_code == 200, r.text[:300]
        await overrides_adopted()

    await change({"value": True})
    try:
        yield
    finally:
        await change({"clear": True})
