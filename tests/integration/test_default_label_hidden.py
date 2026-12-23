"""A namespace with a default label reads as missing to a caller who does not read the
namespace the label names, its writer's own token included, until the setting is cleared:
the gate refuses it in the words of a namespace the caller's claims do not name
(docs/architecture/labels.md#default-label).

Writes the label setting straight to ClickHouse, past the op's dry run. A server process
adopts it within one grant cache TTL. Skips without LOOM_BASE_URL and LOOM_CH_HOST, and
with auth off, where every caller reads every namespace.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, post

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0


def _label(ch_client: Any, org: str, namespace: str, default_label: list[str]) -> None:
    ch_client.insert(
        "loom.namespace_label_settings",
        [[org, namespace, default_label, "it-suite"]],
        column_names=["org", "namespace", "default_label", "set_by"],
    )


@pytest.mark.slow
def test_a_namespace_with_a_default_label_reads_as_missing_until_cleared(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("default-label"), uuid.uuid4().hex[:6]
    hidden, absent = f"hidden-{tag}", f"absent-{tag}"
    writer = mint_test_token(org=org, namespaces=[hidden], roles=["writer"])
    key = {"org": org, "namespace": hidden, "agent": "a", "memory_key": "note"}
    ok(control_plane_url, writer, "memory.set", {**key, "value": "kept"})
    assert ok(control_plane_url, writer, "memory.get", key)["found"] is True

    # With auth on, a namespace the token's claim does not name is the missing one to match.
    missing = post(control_plane_url, writer, "memory.get", {**key, "namespace": absent})
    if missing.status_code != 403:
        pytest.skip("with auth off every caller reads every namespace")
    want = missing.json()["detail"]

    def refused() -> bool:
        r = post(control_plane_url, writer, "memory.get", key)
        if r.status_code != 403:
            return False
        got = r.json()["detail"]
        assert got["code"] == "AUTH_INSUFFICIENT", r.text[:300]
        assert got["message"].replace(hidden, absent) == want["message"], r.text[:300]
        return True

    _label(ch_client, org, hidden, [f"team-{tag}"])
    wait_until(refused, max_wait=_ADOPTED_S, description="the labelled namespace refused")
    write = post(control_plane_url, writer, "memory.set", {**key, "value": "refused"})
    assert write.status_code == 403, write.text[:300]

    _label(ch_client, org, hidden, [])

    def visible() -> bool:
        r = post(control_plane_url, writer, "memory.get", key)
        return r.status_code == 200 and r.json()["found"] is True

    wait_until(visible, max_wait=_ADOPTED_S, description="the cleared namespace read again")
    assert ok(control_plane_url, writer, "memory.get", key)["value"] == "kept"
