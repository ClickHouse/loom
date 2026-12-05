"""A worker subject's turn on an assigned document source, against a real ClickHouse,
its Keeper lease table and a running server: what a commit writes is what a reader of
the namespace is shown, one source has one turn however many claims race for it, and a
caller the source is not assigned to is answered as for a source that does not exist."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32
POLL = {"readers": ["pages"], "profile_digests": [DIGEST]}


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def _assigned(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str]:
    """A fresh org whose agent `scout` has its home and one source assigned to it: the
    org and the worker subject's token. The org is named to `worker_source_org`, which
    removes the assignment's registry row when the test ends."""
    org = worker_source_org(unique_org(label))
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    made = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert made.status_code == 200, made.text[:300]
    return org, mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)


def _shown(base: str, token: str, org: str) -> dict[str, Any]:
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert listed.status_code == 200, listed.text[:300]
    (source,) = listed.json()["sources"]
    return dict(source["sync"])


def test_claim_commit_and_list_agree(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the status a commit wrote is not the one `knowledge.source.list` shows
    a viewer, a commit lands without its claim, or a request does not start a turn."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-turn"
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    assert _shown(control_plane_url, viewer, org)["status"] == ""

    claimed = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    )
    assert claimed.status_code == 200, claimed.text[:300]
    turn = claimed.json()
    assert (turn["status"], turn["turn_ends_in_s"]) == ("claimed", 600)
    source = turn["source"]
    assert (source["namespace"], source["name"], source["reader"], source["ref"]) == (
        HOME,
        "notes",
        "pages",
        "notes-1",
    )
    assert source["items"] == [{"id": "page-1"}, {"id": "page-2"}]
    assert (source["full"], source["checkpoint"], source["remaining_documents"]) == (True, "", 2000)

    commit = "knowledge.source.worker.commit"
    step = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": turn["claim"], "seq": 1, "checkpoint": "cursor-1", "counts": {"listed": 2}},
    )
    assert step.status_code == 200 and step.json()["status"] == "ok", step.text[:300]
    forged = _post(control_plane_url, worker, commit, {**at, "claim": "w1.1.forged", "seq": 2})
    assert forged.status_code == 409 and forged.json()["detail"]["code"] == "CLAIM_LOST"
    ended = _post(
        control_plane_url,
        worker,
        commit,
        {
            **at,
            "claim": turn["claim"],
            "seq": 2,
            "done": True,
            "listing": "partial",
            "error": "server_off",
            "counts": {"listed": 2, "uploaded": 1, "over_cap": 1},
        },
    )
    assert ended.status_code == 200, ended.text[:300]
    sync = _shown(control_plane_url, viewer, org)
    assert (sync["status"], sync["reason"], sync["next_due_at"]) == ("blocked", "server_off", "")
    assert (sync["documents_seen"], sync["changed"], sync["unconverted_reasons"]) == (
        2,
        1,
        {"over_cap": 1},
    )
    assert sync["last_synced_at"] and not sync["verified_at"]
    # The retried last commit is answered although its lease is released.
    again = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": turn["claim"], "seq": 2, "done": True, "error": "server_off"},
    )
    assert again.status_code == 200 and again.json()["status"] == "ok", again.text[:300]

    # Blocked: no turn until a writer of the namespace asks for one.
    waiting = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    )
    assert waiting.json()["status"] == "none"
    assert waiting.json()["attention"] == [
        {"namespace": HOME, "name": "notes", "status": "blocked", "reason": "server_off"}
    ]
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    asked = _post(control_plane_url, writer, "knowledge.source.sync_now", at)
    assert asked.status_code == 200 and asked.json() == {
        "name": "notes",
        "enabled": True,
        "starts_after": "",
    }
    assert _shown(control_plane_url, viewer, org)["requested_at"]
    second = _post(
        control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
    ).json()
    assert second["status"] == "claimed" and second["source"]["checkpoint"] == ""
    done = _post(
        control_plane_url,
        worker,
        commit,
        {**at, "claim": second["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200 and done.json()["next_due_s"] > 0, done.text[:300]
    sync = _shown(control_plane_url, viewer, org)
    assert (sync["status"], sync["reason"], sync["requested_at"]) == ("ok", "", "")
    assert sync["verified_at"] and sync["next_due_at"]
    # The audit row names the source and the outcome, never the claim or the cursor.
    rows = ch_client.query(
        "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'knowledge.source.worker.commit' ORDER BY ts",
        parameters={"org": org},
    ).result_rows
    assert rows and {row[0] for row in rows} == {WORKER}
    text = " ".join(str(row[1]) for row in rows)
    assert '"error": "server_off"' in text
    for secret in (turn["claim"], second["claim"], "cursor-1"):
        assert secret not in text


def test_two_concurrent_claims_give_one_turn(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when claims of one source that race on the real lease table both answer a
    turn."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-race"
    )

    def claim(_: int) -> dict[str, Any]:
        answer = _post(
            control_plane_url, worker, "knowledge.source.worker.claim", {"org": org, **POLL}
        )
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(claim, range(8)))
    won = [a for a in answers if a["status"] == "claimed"]
    assert len(won) == 1, [a["status"] for a in answers]
    assert all(a["claim"] == "" and a["source"] is None for a in answers if a is not won[0])
    # The one turn is the winner's: its commit lands.
    landed = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {"org": org, "namespace": HOME, "name": "notes", "claim": won[0]["claim"], "seq": 1},
    )
    assert landed.status_code == 200, landed.text[:300]


def test_a_claim_by_another_subject_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when another subject of the org, the same subject string in another org, or
    a writer of the namespace who is not the worker subject gets another answer than a
    subject with no source does."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-stranger"
    )
    other_org = unique_org("worker-elsewhere")
    op = "knowledge.source.worker.claim"
    unknown = _post(
        control_plane_url,
        mint_test_token(
            org=org, namespaces=["fleet-nobody"], roles=["writer"], subject="sa:fleet:nobody"
        ),
        op,
        {"org": org, **POLL},
    )
    assert unknown.status_code == 200, unknown.text[:300]
    assert unknown.json()["status"] == "none" and unknown.json()["claim"] == ""
    strangers = [
        (
            mint_test_token(
                org=org, namespaces=["fleet-other"], roles=["writer"], subject="sa:fleet:other"
            ),
            org,
        ),
        (
            mint_test_token(org=other_org, namespaces=[HOME], roles=["writer"], subject=WORKER),
            other_org,
        ),
        (mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes"), org),
    ]
    for token, token_org in strangers:
        answer = _post(control_plane_url, token, op, {"org": token_org, **POLL})
        assert (answer.status_code, answer.json()) == (unknown.status_code, unknown.json())
    # The source is still there for its worker subject.
    assert _post(control_plane_url, worker, op, {"org": org, **POLL}).json()["status"] == "claimed"


@pytest.mark.asyncio
async def test_a_claim_reads_only_the_callers_home(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim's read of the registry or of the sync states is not bounded to
    the caller's own `(org, namespace)` key range."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core.ch import get_client, query_tag
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
    from server.knowledge.app import source_worker_turns as turns
    from server.operations.base import Role

    org, _worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-reads"
    )
    tag = f"worker-claim-{uuid.uuid4().hex}"
    auth = AuthInfo(
        subject=WORKER, org=org, namespaces=(HOME,), roles=(Role.WRITER,), is_service_account=True
    )
    ch = get_client()
    await ch.connect()
    token = current_auth_var.set(auth)
    try:
        with query_tag(tag):
            answer = await turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(org=org, **POLL)
            )
        assert answer.status == "claimed"
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        reads = await ch.query_all(
            "SELECT query, tables FROM system.query_log WHERE type = 'QueryFinish' "
            "AND log_comment = {tag:String} AND query_kind = 'Select' "
            "ORDER BY event_time_microseconds",
            {"tag": tag},
        )
    finally:
        current_auth_var.reset(token)
        await ch.disconnect()
    scoped = [
        r["query"]
        for r in reads
        if {"loom.knowledge_sources", "loom.code_index_state"} & set(r["tables"])
    ]
    # The registry rows, their states, the retirement entry of the one due source, and
    # that source's state once more under its turn lease.
    assert len(scoped) == 4, scoped
    for query in scoped:
        assert f"(org = '{org}') AND (namespace = '{HOME}')" in query, query
