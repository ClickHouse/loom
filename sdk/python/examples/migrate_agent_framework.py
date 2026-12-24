"""Publish an agent framework's generated report to Loom and read it back whole, as the
worked example of docs/guides/migrate-agent-framework.md does.

    LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme \\
        python migrate_agent_framework.py

`publish_report` stores a report the framework wrote outside Loom with an empty label and
an idempotency key drawn from its address, so a retried run stores it once. `main`
registers a throwaway namespace (`py-example-*`) unless `LOOM_NAMESPACE` names one,
publishes one report twice there, checks that the second call stored nothing new and that
the report reads back whole, then deletes it. It exits 1 when a check fails.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from typing import Any

from loom import Agent

TITLE = "Nightly export failures"
BODY = "\n\n".join(f"{n}. The upload of shard {n} failed once and was retried." for n in range(20))


async def publish_report(agent: Agent, source_uri: str, title: str, body: str) -> dict[str, Any]:
    # The report was written outside Loom, so its label is empty.
    return await agent.client.knowledge.upsert(
        {"source_uri": source_uri, "title": title, "content": body, "labels": []},
        idempotency_key=f"report:{source_uri}",
    )


async def run(agent: Agent, source_uri: str) -> list[str]:
    failures: list[str] = []
    first = await publish_report(agent, source_uri, TITLE, BODY)
    if await publish_report(agent, source_uri, TITLE, BODY) != first:
        failures.append("the second publish answered other than the first")
    if first.get("label_checked") is not True or first.get("input_namespaces"):
        failures.append("the report was not stored with an empty label")
    doc = await agent.knowledge.get(source_uri)
    if doc is None or not doc.get("found"):
        return [*failures, "the report does not read back"]
    print(f"{source_uri}: revision {doc['revision']}, {len(doc['content'])} characters")
    if doc["revision"] != 1:
        failures.append(f"the report was stored {doc['revision']} times")
    if not doc.get("complete") or doc["content"] != BODY:
        failures.append("the report does not read back whole")
    return failures


async def main() -> int:
    org = os.environ.get("LOOM_ORG", "dev")
    named = os.environ.get("LOOM_NAMESPACE")
    namespace = named or f"py-example-{secrets.token_hex(3)}"
    source_uri = f"reports/nightly-export-{secrets.token_hex(3)}.md"
    async with Agent(org, namespace, "framework") as agent:
        # Register the example's new namespace. One LOOM_NAMESPACE names is not
        # registered again, which would write over its owner. The example does not know
        # its token's subject, and a server that requires a token refuses an owner who
        # is nobody in the org; "" registers no owner.
        if not named:
            await agent.call("namespace.register", {"owner_email": "", "kind": "bench"})
        try:
            failures = await run(agent, source_uri)
        finally:
            await agent.knowledge.bulk_delete([source_uri])

    for failure in failures:
        print(f"FAIL: {failure}")
    print("all checks passed" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
