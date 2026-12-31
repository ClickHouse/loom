"""A row made active again is active for `memory.search` too: a duplicate that
`memory.resolve_orphan_duplicates` re-activates, and two rows whose conflict is allowed.

Runs under either storage authority."""

from __future__ import annotations

import uuid
from typing import Any

import server.memory.store as memory_repo
from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._op_calls import ok, post
from tests.integration._resources import unique_org

FACT = "A ticket is needed before a change to the billing service is merged"
SAID_AGAIN = "A ticket is needed before any change to the billing service is merged"


def test_a_duplicate_the_repair_reactivates_is_found_by_search(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("orphan-repair")
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    ns = f"orphan-repair-{uuid.uuid4().hex[:6]}"

    def call(op: str, **fields: Any) -> dict[str, Any]:
        return ok(post(control_plane_url, token, op, {"org": org, "namespace": ns} | fields))

    def hits() -> list[str]:
        out = call("memory.search", query=FACT, top_k=10)
        return [h["memory_key"] for h in out["results"]]

    def save(key: str, value: str) -> str:
        out = call("memory.set", memory_key=key, value=value, memory_type="semantic", agent="a")
        wait_until(lambda: key in hits(), max_wait=20, description=f"a search to serve {key}")
        return str(out["memory_id"])

    # No save is judged against another: the test marks the duplicate itself.
    call(
        "namespace.register",
        owner_email="itest@loom",
        default_conflict_policy="append_only",
    )
    original = save("first", FACT)
    second = save("second", SAID_AGAIN)
    marked = _in_process.run(
        lambda: memory_repo.write_versions_by_ids(
            org,
            [second],
            lambda _row: {"status": "duplicate", "duplicate_of": original},
            namespace=ns,
            strong=True,
        )
    )
    assert marked == 1
    wait_until(lambda: "second" not in hits(), max_wait=20, description="the duplicate to hide")
    version = call("memory.get", memory_key="first", agent="a")["version"]
    call("memory.delete_version", memory_key="first", version=version, agent="a")

    assert call("memory.resolve_orphan_duplicates")["reactivated"] == 1

    assert call("memory.get", memory_key="second", agent="a")["status"] == "active"
    wait_until(lambda: "second" in hits(), max_wait=20, description="a search to serve second")


def test_search_reads_an_allowed_pair_as_active_again(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("allowed-pair")
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    ns = f"allowed-pair-{uuid.uuid4().hex[:6]}"

    def call(op: str, **fields: Any) -> dict[str, Any]:
        return ok(post(control_plane_url, token, op, {"org": org, "namespace": ns} | fields))

    def statuses() -> dict[str, str]:
        out = call("memory.search", query="nightly export", top_k=10)
        return {h["memory_key"]: h["status"] for h in out["results"]}

    def flag(memory_id: str, peer: str) -> None:
        wrote = _in_process.run(
            lambda: memory_repo.write_versions_by_ids(
                org,
                [memory_id],
                lambda _row: {"status": "conflicted", "conflict_with": [peer]},
                namespace=ns,
                strong=True,
            )
        )
        assert wrote == 1

    call("namespace.register", owner_email="itest@loom", default_conflict_policy="append_only")
    two, four = (
        str(
            call(
                "memory.set",
                memory_key=key,
                value=f"The nightly export runs at {hour} in the morning",
                memory_type="semantic",
                agent="a",
            )["memory_id"]
        )
        for key, hour in (("two", "two"), ("four", "four"))
    )
    flag(two, four)
    flag(four, two)
    both = {"two": "conflicted", "four": "conflicted"}
    wait_until(lambda: statuses() == both, max_wait=20, description="a search to flag both")

    assert call("conflicts.resolve", memory_id=two, decision="allow")["resolved"] is True

    both = {"two": "active", "four": "active"}
    wait_until(lambda: statuses() == both, max_wait=20, description="a search to clear both")
