"""code.diagram over HTTP on an ingested repository: both kinds parse, a second
identical call is served from the per-commit cache, and a compiler tier landing at the
same commit draws the diagram again."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.code.app.index.ingest import ingest_file
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.mermaid import check_flowchart
from server.code.store.index import CodeRepo
from server.core.ch import get_client, query_tag
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

SHA = "c" * 40
_FILES = {
    "pkg/store/db.py": "def query(sql):\n    return sql\n",
    "pkg/api/handlers.py": (
        "from pkg.store.db import query\n\n\n"
        "def run(x):\n    return query(x) + query(x)\n\n\n"
        "def main():\n    return run(1)\n"
    ),
}


async def test_both_kinds_parse_and_a_repeat_is_served_from_the_commit_cache(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, namespace = unique_org("diagram"), "code-diagram"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    with query_tag("integration.code_diagram"):
        await get_client().connect()
        repo = CodeRepo()
        for path, source in _FILES.items():
            await ingest_file(
                repo,
                org,
                namespace,
                path=path,
                source=source.encode(),
                commit_sha=SHA,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )
        await repo.set_state(org, namespace, "git_head", SHA)
        async with httpx.AsyncClient(
            base_url=control_plane_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        ) as http:
            module_body = {"org": org, "namespace": namespace, "kind": "module"}
            module = await _diagram(http, module_body)
            assert check_flowchart(module["mermaid"]) == []
            assert module["as_of"] == SHA and not module["cached"]
            ids = {n["label"]: n["id"] for n in module["node_index"]}
            api, store = ids["pkg/api/ (1 file)"], ids["pkg/store/ (1 file)"]
            assert module["summary"].startswith("Module diagram of (root) to depth 2")
            # the two query(x) calls share a line: one call site
            assert module["edges"] == 1
            edge = rf'^{api} -\.?->\|"1 call"\| {store}$'
            assert re.search(edge, module["mermaid"], re.MULTILINE), module["mermaid"]

            repeat = await _diagram(http, module_body)
            assert repeat["cached"] and repeat["mermaid"] == module["mermaid"]

            calls = await _diagram(
                http, {"org": org, "namespace": namespace, "kind": "calls", "name": "run"}
            )
            assert check_flowchart(calls["mermaid"]) == []
            assert calls["edges"] >= 1 and not calls["cached"]
            subject = [n for n in calls["node_index"] if n["touched"]]
            assert [n["path"] for n in subject] == ["pkg/api/handlers.py"]

            # a compiler tier landing at the same commit is a new graph stamp
            await repo.set_state(org, namespace, WATERMARK_KEYS[0], SHA)
            moved = await _diagram(http, module_body)
            assert not moved["cached"] and moved["mermaid"] == module["mermaid"]
            assert (await _diagram(http, module_body))["cached"]


async def _diagram(http: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    response = await http.post("/v1/code.diagram", json=body)
    assert response.status_code == 200, response.text
    return response.json()
