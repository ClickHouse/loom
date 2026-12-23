"""The documents leg of a `knowledge.search` answer names how its vector reads were
served, against a running server and its ClickHouse: `cold` once a statement of the
vector leg took `vector_cold_read_ms`, `warm` when none did, and no tier for a search
that ran no vector leg. The tier is measured from the request's own statements, so
another organization's searches running beside it change nothing in its answer.

A change of the threshold through the route is adopted by every process of the server
within `overrides_adopted`, and the case removes its override when it ends."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import past_rate_limit_sync, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

SETTING = "vector_cold_read_ms"
NS = "docs"
QUERY = "kiln firing schedule"
DOCS = {
    "kiln": "The kiln firing schedule starts at dawn and ends before the glaze cools.",
    "clay": "Clay is wedged before it is thrown, so no air stays in the body.",
}
OTHER_DOCS = {"glaze": "The glaze firing schedule runs a day after the first firing."}


class _Org:
    def __init__(self, base: str, mint_test_token: Any, label: str) -> None:
        self.base = base
        self.org = unique_org(label)
        self.token = mint_test_token(
            org=self.org, namespaces=[NS], roles=["writer"], subject="tier-writer"
        )

    def post(self, op: str, **body: Any) -> dict[str, Any]:
        def send() -> httpx.Response:
            return httpx.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, "namespace": NS, **body},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60.0,
            )

        r = past_rate_limit_sync(send)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    def written(self, docs: dict[str, str]) -> _Org:
        entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in docs.items()]
        self.post("knowledge.bulk_add", entries=entries, replace=True)
        return self

    def searched(self, **body: Any) -> tuple[dict[str, Any], set[str]]:
        """The documents leg of the org's search, and the documents it served."""
        answer = self.post("knowledge.search", query=QUERY, top_k=5, **body)
        (leg,) = [leg for leg in answer["coverage"]["legs"] if leg["leg"] == "knowledge"]
        return dict(leg), {hit["source_uri"] for hit in answer["results"]}

    def leg(self, **body: Any) -> dict[str, Any]:
        return self.searched(**body)[0]


@pytest.fixture
def threshold(control_plane_url: str, mint_test_token: Any) -> Iterator[Any]:
    """Sets `vector_cold_read_ms` on every process of the server; cleared at the end."""
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="tier-operator")

    def change(**body: Any) -> None:
        r = httpx.post(
            f"{control_plane_url}/v1/admin/settings.set",
            json={"name": SETTING, **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text[:300]
        overrides_adopted_sync()

    yield lambda ms: change(value=ms)
    change(clear=True)


def test_the_documents_leg_names_a_cold_and_a_warm_vector_read(
    control_plane_url: str, mint_test_token: Any, threshold: Any
) -> None:
    """Fails when a vector read past the threshold is not named cold, one under it not
    named warm, or a keyword-only search carries a tier."""
    docs = _Org(control_plane_url, mint_test_token, "tier").written(DOCS)

    threshold(1)
    assert docs.leg()["tier"] == "cold"
    assert "tier" not in docs.leg(search_mode="lexical")

    threshold(60_000)
    assert docs.leg()["tier"] == "warm"


def test_another_orgs_searches_leave_an_answer_alone(
    control_plane_url: str, mint_test_token: Any, threshold: Any
) -> None:
    """Fails when an answer's tier is missing while another organization searches beside
    it, or when that organization's documents reach its hits."""
    theirs = _Org(control_plane_url, mint_test_token, "tier-a").written(DOCS)
    ours = _Org(control_plane_url, mint_test_token, "tier-b").written(OTHER_DOCS)

    threshold(60_000)
    for _ in range(3):
        assert theirs.searched()[1] <= set(DOCS)
        leg, served = ours.searched()
        assert leg["tier"] == "warm" and served <= set(OTHER_DOCS)
