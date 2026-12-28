"""Which per-item content a read serves when the call does not say, over HTTP against a
server that requires sign-in. A pack leaves a mirrored passage out unless asked and
counts it in `applied` for the reader the copy's list admits; asked, it serves the
passage under that list and counts nothing left out. A search serves the passage
unasked."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import uuid4

from tests.integration._per_item_entry import per_item_entry
from tests.integration.fixtures.access import (
    COPY_READER,
    expected_per_item,
    release_build,
    signed_mirror,
)


async def test_a_pack_leaves_a_mirrored_passage_out_unless_asked_and_a_search_serves_it(
    mint_test_token: Callable[..., str],
) -> None:
    secret = f"the vault code {uuid4().hex} opens the east archive"
    async with signed_mirror("per-item-reads", secret, mint_test_token) as world:
        # The copy's list names X; Y reads the namespace and not the copy.
        x, y = world.person(COPY_READER), world.person("outsider")

        async def pack(token: str, **fields: Any) -> dict[str, Any]:
            return await world.http(
                token, "context.pack", query=secret, include_knowledge=True, **fields
            )

        # Unasked, the pack serves no mirrored passage and counts the one X may read.
        unasked = await pack(x)
        assert secret not in unasked["rendered"]
        assert per_item_entry(unasked) == expected_per_item(None, "none", "none", 1)
        # Y's answer reads the same, with nothing Y may read left out.
        unseen = await pack(y)
        assert secret not in unseen["rendered"]
        assert per_item_entry(unseen) == {**per_item_entry(unasked), "left_out": 0}

        # Asked, the pack serves the passage to X under the copy's list, and not to Y.
        # A recall read that asks still counts, with nothing left out.
        asked = await pack(x, include_per_item=True)
        assert secret in asked["rendered"]
        admitted = {"items": "admitted", "rows": "admitted"}
        assert per_item_entry(asked) == {
            **per_item_entry(unasked),
            "requested": True,
            "served": admitted,
            "left_out": 0,
        }
        assert secret not in (await pack(y, include_per_item=True))["rendered"]

        # A search serves it unasked. A client of this release is told nothing; an
        # earlier one is served the passage and its own rows alone, and told so.
        earlier = {"items": "admitted", "rows": "own"}
        for headers, entry in (
            ({"X-Loom-SDK": release_build("loom-py")}, None),
            (None, {**per_item_entry(unasked), "served": earlier, "left_out": 0}),
        ):
            found = await world.http(
                x, "knowledge.search", headers, query=secret, namespace_scope="this"
            )
            assert secret in [hit["content"] for hit in found["results"]]
            assert per_item_entry(found) == entry
