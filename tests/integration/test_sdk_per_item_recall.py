"""Reads the SDK makes on its own, over HTTP against a server that requires sign-in.
`Agent.automatic_read` sends the client's `automatic_per_item` with the automatic read
mark: at `"own"`, the default, and at `False` a knowledge search serves no mirrored copy
and counts the one the reader's list admits, which a knowledge reader warns of once; at
`True` it serves the copy to that reader alone."""

from __future__ import annotations

import os
import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest

from tests.integration._resources import unique_org


@dataclass(frozen=True)
class _Copy:
    """A namespace holding one mirrored copy whose list names `owner` alone, and tokens
    of `owner` and of `outsider`, who reads the namespace and not the copy."""

    base: str
    org: str
    namespace: str
    secret: str
    owner: str
    outsider: str


def _per_item(answer: dict[str, Any]) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or [] if e["field"] == "include_per_item"]
    assert len(found) <= 1, found
    return found[0] if found else None


def _entry(requested: Any, items: str, rows: str, left_out: int) -> dict[str, Any]:
    return {
        "field": "include_per_item",
        "requested": requested,
        "served": {"items": items, "rows": rows},
        "setting": None,
        "reason": "left_out",
        "left_out": left_out,
    }


@asynccontextmanager
async def _mirrored_copy(label: str) -> AsyncIterator[_Copy]:
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.jwt import mint_token
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy as mirrored

    assert settings.auth_actually_required(), "Run signed mirror HTTP cases in the auth-on profile"
    org, namespace = unique_org(label), "team"
    secret = f"the vault code {uuid4().hex} opens the east archive"

    def person(subject: str) -> str:
        return mint_token(
            subject,
            org,
            [namespace],
            ["viewer"],
            ttl_seconds=600,
            is_service_account=False,
            session_id=str(uuid4()),
        )

    ch = get_client()
    set_query_tag("test.sdk_per_item_recall")
    try:
        await ch.connect()
        await mirrored.install(
            org, namespace, secret, AccessList(owner="source-owner"), embed=secret
        )
        yield _Copy(base, org, namespace, secret, person("source-owner"), person("outsider"))
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


class _Reader:
    """A knowledge reader of the SDK's integrations, as `per_item.warn_left_out` sees it."""


async def test_an_automatic_knowledge_search_serves_a_mirrored_copy_only_when_the_client_asks() -> (
    None
):
    from loom import Agent, LoomPerItemWarning, per_item

    async with _mirrored_copy("sdk-per-item-recall") as copy:
        answers: list[dict[str, Any]] = []

        async def search(token: str, **options: Any) -> tuple[list[str], dict[str, Any] | None]:
            async with Agent(
                org=copy.org,
                namespace=copy.namespace,
                agent="reader",
                base_url=copy.base,
                api_key=token,
                **options,
            ) as agent:
                answer = await agent.automatic_read(
                    "knowledge.search", {"query": copy.secret, "namespace_scope": "this"}
                )
            answers.append(answer)
            return [hit["content"] for hit in answer["results"]], _per_item(answer)

        # The default sends "own": no copy, and the one the owner may read counted.
        found, entry = await search(copy.owner)
        assert copy.secret not in found
        assert entry == _entry("own", "none", "own", 1)
        # The outsider's answer reads the same, with nothing the outsider may read left out.
        found, entry = await search(copy.outsider)
        assert copy.secret not in found
        assert entry == _entry("own", "none", "own", 0)
        # A reader warns of the owner's answer, once a process, and never of the outsider's.
        owners, outsiders = answers
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for answer in (outsiders, owners, owners):
                per_item.warn_left_out(_Reader(), answer)
        said = [str(w.message) for w in caught if issubclass(w.category, LoomPerItemWarning)]
        assert len(said) == 1 and said[0].startswith("_Reader left out 1 documents")
        assert "automatic_per_item=True" in said[0]

        found, entry = await search(copy.owner, automatic_per_item=False)
        assert copy.secret not in found
        assert entry == _entry(False, "none", "none", 1)

        # Asked, the read serves the copy under its list, within the recall limit, which
        # admits it here: nothing is left out, and the outsider is still served none.
        found, entry = await search(copy.owner, automatic_per_item=True)
        assert copy.secret in found
        assert entry == _entry(True, "admitted", "admitted", 0)
        found, _ = await search(copy.outsider, automatic_per_item=True)
        assert copy.secret not in found
