"""Another serving process of one deployment, for the grants-across-processes drills.

It shares the ClickHouse its parent writes to and nothing else: no in-process grant
change reaches it, only the org's grants watermark (`loom.acl_versions`) that its own poll
loop reads. It answers one command per line on stdin:

    reads  -> `reads serving` | `reads refused`: a store read of the member, as a chunk
              read asks (`content_store.chunk_source`)
    search NS MODEL WORD
           -> `search served <n>` | `search refused`: `code.search`'s own handler, the
              lexical leg, over the member
    sweep  -> `sweep withdraw=<members> ineligible=<members>`: one pass of the store sweep
    quit

usage: python -m tests.integration._store_reader_process ORG STORE MEMBER [MEMBER...]
"""

from __future__ import annotations

import asyncio
import sys


async def main(org: str, store: str, members: list[str]) -> None:
    from server.auth import authz
    from server.code.app.index import repo_registry, store_sweep
    from server.code.domain.index import repos
    from server.code.store.index import content_store
    from server.core import grant_cache
    from server.core.ch import get_client
    from server.core.errors import IndexingError
    from server.identity.app import namespace_classification, org_rule_readers
    from server.settings import settings

    await get_client().connect()

    async def readable(_org: str, _ns: str) -> bool:
        return True

    async def unrestricted(_org: str, _ns: str) -> bool:
        return False

    # The facts of the entries the parent registered only in its own process.
    authz.is_org_readable_code_namespace = readable  # type: ignore[assignment]
    namespace_classification.is_restricted = unrestricted  # type: ignore[assignment]
    repos.repo_for_namespace = lambda _o, ns: object() if ns in members else None  # type: ignore[assignment]
    settings.code_intel_enabled = True
    content_store.use_eligibility(org_rule_readers.only_org_rule_readers)
    await repo_registry.read_stores()
    await grant_cache.poll()
    grant_cache.start_poll_loop(settings.acl_watermark_poll_seconds)
    print("ready", flush=True)

    loop = asyncio.get_running_loop()
    while True:
        line = (await loop.run_in_executor(None, sys.stdin.readline)).strip()
        if not line or line == "quit":
            return
        if line.startswith("reads "):
            ns = line.split(" ", 1)[1]
            try:
                await content_store.chunk_source(org, ns)
                print("reads serving", flush=True)
            except IndexingError:
                print("reads refused", flush=True)
        elif line.startswith("search "):
            from server.code.api.models_search import CodeSearchInput
            from server.code.app.search.handler import handle_code_search

            ns, model, word = line.split(" ", 3)[1:]
            try:
                found = await handle_code_search(
                    CodeSearchInput(
                        org=org,
                        namespace=ns,
                        query=word,
                        top_k=10,
                        legs="lexical",
                        fresh=True,
                        include_lessons=False,
                        deadline_ms=0,
                        rerank="none",
                        embedding_model=model,
                    )
                )
                print(f"search served {len(found.results)}", flush=True)
            except IndexingError:
                print("search refused", flush=True)
        elif line == "sweep":
            await repo_registry.read_stores()
            done = await store_sweep.sweep_all()
            mine = [s for s in done if s.store == store]
            withdraw = sorted(ns for s in mine for ns in s.withdraw)
            ineligible = sorted(ns for s in mine for ns in s.ineligible)
            print(f"sweep withdraw={withdraw} ineligible={ineligible}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
