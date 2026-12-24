"""A namespace of documents for the vector search integration tests, called through the
server: an admin and writer of one namespace of a fresh org, documents whose subjects
rank apart, and the whole-namespace scope of a class in a status answer.
"""

from __future__ import annotations

from typing import Any

import httpx

from server.core.vectors.index import domain as vi
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

NS = "docs"
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
# A search may trust the state it read for one cache period.
STATE_READ_S = vi.STATE_CACHE_SECONDS + 15.0


def document_text(subject: str, place: str) -> str:
    """A document's text: its subject's five documents are the nearest to it by far."""
    return f"{subject} {subject} {subject} {subject} at the {place}"


def corpus() -> list[dict[str, str]]:
    """One document for each subject at each place, as `knowledge.bulk_add` entries."""
    return [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": document_text(s, p)}
        for s in SUBJECTS
        for p in PLACES
    ]


def whole_scope(status: dict[str, Any], cls: str = "documents") -> dict[str, Any]:
    """The whole-namespace scope of a class in a status answer; {} when it lists none."""
    (block,) = [c for c in status["classes"] if c["vector_class"] == cls]
    return next((s for s in block["scopes"] if s["scope"] == ""), {})


class Namespace:
    """The namespace `NS` of a fresh org, called by an admin and writer of it."""

    def __init__(self, http: httpx.AsyncClient, label: str, mint: Any) -> None:
        self.http, self.org = http, unique_org(label)
        admin = mint(org=self.org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
        self.headers = {"Authorization": f"Bearer {admin}"}

    async def post(self, name: str, **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": NS, **body}
        return await past_rate_limit(
            lambda: self.http.post(f"/v1/{name}", json=sent, headers=self.headers)
        )

    async def op(self, name: str, **body: Any) -> dict[str, Any]:
        r = await self.post(name, **body)
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await self.op("knowledge.search", query=query, namespace_scope="this", **asked)

    async def ranked_by(self, query: str, method: str) -> dict[str, Any]:
        """The search, once the process that answers has read the namespace's state."""

        async def answered() -> dict[str, Any] | None:
            answer = await self.search(query)
            return answer if answer["vector_methods"] == [method] else None

        return await eventually(
            answered, max_wait=STATE_READ_S, interval=1.0, description=f"a search by {method}"
        )
