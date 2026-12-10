"""One memory revision has the same guidance in search and file recall."""

from __future__ import annotations

import asyncio

import pytest

from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_search_and_file_follow_reviewed_content(control_plane_url, mint_test_token):
    from loom import Agent

    org = unique_org("retrieved-guidance")
    ns = "decisions"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer", "admin"])
    key = "refresh_catalog_index"
    path = "catalog/refresh.py"
    async with Agent(
        org=org, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        written = await agent.memory.set(
            key, "Refresh the catalog index after imports.", files=[path]
        )

        async def check(review: str, step: str) -> None:
            for _ in range(25):
                file = await agent.call("memory.for_file", {"path": path})
                search = await agent.memory.search(
                    key, recipe="fast", auto_touch=False, namespace_scope="this"
                )
                file_hits = [hit for hit in file["hits"] if hit["memory_key"] == key]
                found = [hit for hit in search if hit.memory_key == key]
                if file_hits and found and found[0].use_guidance:
                    guidance = found[0].use_guidance
                    if guidance["review"] == review:
                        assert guidance["next_step"] == step
                        assert guidance == file_hits[0]["use_guidance"]
                        return
                await asyncio.sleep(0.2)
            pytest.fail(f"{key} did not reach {review} on both read paths")

        await check("none", "validate_lead")
        await agent.memory.verify(memory_id=written["memory_id"])
        await check("process", "validate_lead")
        await agent.memory.touch(key, ttl_seconds=3600)
        await check("process", "validate_lead")
        assert (await agent.memory.lock(key, reason="Review parity", mode="read_only"))["locked"]
        await check("process", "validate_lead")
        assert (await agent.memory.unlock(key))["unlocked"]
        await check("process", "validate_lead")
        await agent.memory.update_by_id(written["memory_id"], "Refresh the catalog before imports.")
        await check("stale", "obtain_review")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"quarantined": {"reason": "failed runs"}}, "quarantined"),
        ({"tags": ["irrelevant" * 300, "mined"]}, "candidate"),
        ({"template": {"details": "x" * 3000}}, "template"),
        ({"run_stats": ["x" * 3000]}, "unknown"),
        ({"run_stats": {"total": "\u3000\t+" + "\uff11_" * 128 + "\u0661\n"}}, "exercised"),
    ],
)
async def test_file_recall_classifies_procedure_beyond_the_preview(
    control_plane_url, mint_test_token, fields, status
):
    from loom import Agent

    org = unique_org("procedure-guidance")
    ns = "procedures"
    path = "catalog/refresh.py"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    async with Agent(
        org=org, namespace=ns, agent="writer", base_url=control_plane_url, api_key=token
    ) as agent:
        await agent.memory.set(
            "catalog_refresh",
            {
                "situation": "catalog " * 200,
                "steps": ["Import rows", "Refresh the index"],
                **fields,
            },
            memory_type="procedural",
            files=[path],
        )
        file = await agent.call("memory.for_file", {"path": path})
        hit = next(hit for hit in file["hits"] if hit["memory_key"] == "catalog_refresh")
        assert hit["use_guidance"]["lifecycle"]["procedure_status"] == status
        assert "failed runs" not in file["rendered"]


@pytest.mark.asyncio
async def test_a_worker_copy_reads_unchanged_then_not_syncing_when_its_source_needs_a_person(
    control_plane_url, mint_test_token, ch_client, worker_source_org, tmp_path
):
    """Fails when the hit of a copy a source's worker uploaded says nothing of its
    source's sync: `unchanged` after a turn that ended with no error, then `not_syncing`
    with the step `recheck_source` once a turn ended asking for a reconnect."""
    from loom_source_worker.sync_types import ReaderError

    from tests.integration.test_assigned_source_turn import _assigned, _copy, _hits, _sync_now
    from tests.integration.test_source_worker_turn_ch import HOME, _shown

    base = control_plane_url
    org, _, source_id, host = _assigned(
        base, mint_test_token, ch_client, worker_source_org, tmp_path, "copy-freshness"
    )
    member = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    uri = _copy(source_id, "doc-0001")

    (turn,) = (await host.run()).turns
    assert (turn.outcome, turn.error) == ("done", "") and host.puts() == 1
    guidance = _hits(base, member, org)[uri]["use_guidance"]
    assert guidance["freshness"] == {"source": "unchanged", "code": "not_applicable"}
    assert guidance["next_step"] == "validate_lead"
    assert "source_unchanged" in guidance["reasons"]

    async def signed_out(ref: str) -> list:
        raise ReaderError("reconnect_required")

    host.list_tools = signed_out
    _sync_now(base, mint_test_token, org)
    (off,) = (await host.run()).turns
    assert off.error == "reconnect_required"
    assert _shown(base, member, org)["status"] == "needs_reconnect"
    hit = _hits(base, member, org)[uri]
    assert hit["synced_from"]["document_id"] == "doc-0001"
    guidance = hit["use_guidance"]
    assert guidance["freshness"]["source"] == "not_syncing"
    assert guidance["next_step"] == "recheck_source"
    assert guidance["reasons"][0] == "source_recheck_needed"
