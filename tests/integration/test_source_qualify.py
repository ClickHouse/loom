"""A qualification a namespace admin asks for, and the leak probe of a mirrored source,
against ClickHouse and a running server: `knowledge.source.sync_now` with `qualify`
makes the worker's next claim a qualification turn, the request shows to an admin alone
until that turn's report lands, and list, inspect and the catalogue then agree on the
words it proves. For a mirrored source the claim of a worker that puts the access probe
names one; the turn puts it, and the last commit has the server read it as three readers
and retire it. A list only its member reads proves `document_permissions`; one widened to
the member's domain fails it, and the source keeps syncing, each copy read by the readers
its own list names alone.

The probe's cases a running server cannot be made to answer are
`tests/unit/test_leak_probe.py`; that no principal reads the probe is
`tests/integration/test_cross_principal_leakage.py`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from server.knowledge.domain.source_contract import WORDS
from tests.integration.fixtures.access import READER, SOURCE, Principal, Probe, access, leak_probe
from tests.integration.test_assigned_mirror_source import _rows, _signed_in
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    POLL,
    _assigned,
    _claimed,
    _post,
)

SYNC_NOW = "knowledge.source.sync_now"
COMMIT = "knowledge.source.worker.commit"
_PROVEN = ("listing", "list_changes", "removal_evidence", "service_auth", "document_permissions")


def report() -> dict[str, Any]:
    """A live report under `DIGEST` that proves `_PROVEN`, `document_permissions` among
    them, which only the server's leak probe confirms, and claims no other word."""
    return {
        "spec_digest": DIGEST,
        "stage": "live",
        "results": [
            {"word": word, "outcome": "proven" if word in _PROVEN else "not_claimed"}
            for word in WORDS
        ],
        "ran_at": datetime.now(UTC).isoformat(),
    }


def _contract(base: str, token: str, org: str, op: str) -> dict[str, Any]:
    """The source's contract as `op`, `knowledge.source.list` or `.inspect`, answers
    `token`."""
    at = {"org": org, "namespace": HOME}
    answer = _post(base, token, op, at if op.endswith(".list") else {**at, "name": SOURCE})
    assert answer.status_code == 200, answer.text[:300]
    shown = answer.json()
    if op.endswith(".list"):
        (shown,) = shown["sources"]
    return dict(shown["contract"])


def _catalogued(base: str, token: str, org: str) -> dict[str, dict[str, Any]]:
    """The capability words of the source's card as `token` reads them."""
    body = {"org": org, "namespace": HOME, "sources": [SOURCE], "fields": ["capabilities"]}
    read = _post(base, token, "knowledge.catalog", body)
    assert read.status_code == 200, read.text[:300]
    (card,) = read.json()["sources"]
    return dict(card["capabilities"])


def _ended(base: str, worker: str, org: str, claim: str) -> dict[str, Any]:
    at = {"org": org, "namespace": HOME, "name": SOURCE, "claim": claim, "seq": 1}
    last = {**at, "done": True, "listing": "complete", "qualification": report()}
    ended = _post(base, worker, COMMIT, last)
    assert ended.status_code == 200, ended.text[:300]
    return dict(ended.json())


def qualifying(probe: Probe, admin: str) -> dict[str, str]:
    """End the probe's open turn, ask for a qualification as the namespace admin `admin`,
    and claim the turn that runs it as a worker that puts the access probe: the probe the
    claim names."""
    probe.worker.commit({"listed": 1})
    at = {"org": probe.org, "namespace": HOME, "name": SOURCE}
    asked = _post(probe.base, admin, SYNC_NOW, {**at, "qualify": True})
    assert asked.status_code == 200, asked.text[:300]
    claimed = probe.worker.call("claim", {"org": probe.org, **POLL, "features": ["qualify_canary"]})
    assert claimed["status"] == "claimed", claimed
    probe.worker.turn = {**at, "claim": claimed["claim"]}
    probe.worker.seq = 0
    qualify = claimed["source"]["qualify"]
    assert qualify["reason"] == "request" and qualify.get("canary"), qualify
    return dict(qualify["canary"])


def put_probe(probe: Probe, canary: dict[str, str], **lists: Any) -> dict[str, Any]:
    """Put the access probe `canary` names, as a worker does after its harness: a list of
    its member and its group, and `lists` beside them."""
    document_id = canary["document_id"]
    listed = access(canary["member"], groups=[canary["group"]], **lists)
    put = probe.worker.put(document_id, f"Loom access probe {document_id}", access=listed)
    assert put["status"] == "stored", put
    return put


def qualified(probe: Probe) -> dict[str, Any]:
    """The answer to the turn's last commit, which carries a passing report and says the
    access probe was put."""
    probe.worker.seq += 1
    last = {**probe.worker.turn, "seq": probe.worker.seq, "done": True, "listing": "complete"}
    last |= {"counts": {"listed": 1}, "qualification": report(), "canary_put": True}
    return probe.worker.call("commit", last)


def test_a_requested_qualification_runs_at_the_next_turn_and_waits_on_the_view(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a writer may ask for a qualification, when `qualify` is taken beside
    `full`, when the next claim does not run the request, when list or inspect does not
    show it pending to a namespace admin alone until the turn's report lands, when list,
    inspect and the catalogue disagree on the words that report proves, or when the turn
    after it qualifies again."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "qualify-ask")
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": SOURCE}
    first = _claimed(base, worker, org)
    assert first["source"]["qualify"] == {"stage": "live", "reason": "first"}
    assert _ended(base, worker, org, first["claim"])["qualification"] == "stored"

    refused = _post(base, writer, SYNC_NOW, {**at, "qualify": True})
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    alone = _post(base, admin, SYNC_NOW, {**at, "qualify": True, "full": True})
    assert alone.status_code == 422, alone.text[:300]
    assert alone.json()["detail"]["reason"] == "qualify_alone"
    asked = _post(base, admin, SYNC_NOW, {**at, "qualify": True})
    assert asked.status_code == 200, asked.text[:300]
    for op in ("knowledge.source.list", "knowledge.source.inspect"):
        assert _contract(base, admin, org, op)["qualify_requested_at"], op
        shown = _contract(base, viewer, org, op)
        assert (shown["qualify_requested_at"], shown["qualification"]) == (None, None), op

    turn = _claimed(base, worker, org)
    assert turn["source"]["qualify"] == {"stage": "live", "reason": "request"}
    assert _ended(base, worker, org, turn["claim"])["qualification"] == "stored"
    catalogued = _catalogued(base, admin, org)
    for op in ("knowledge.source.list", "knowledge.source.inspect"):
        contract = _contract(base, admin, org, op)
        assert contract["qualify_requested_at"] is None, op
        ran = contract["qualification"]
        assert (ran["stage"], ran["requalify"]) == ("live", False), op
        words = contract["words"]
        assert {w for w, s in words.items() if s["proven"]} == set(_PROVEN) - {
            "document_permissions"
        }, op
        # A namespace source holds no probe: the worker alone never proves the word.
        assert words["document_permissions"]["reason"] == "failed:leak_probe_pending", op
        assert {w: s["proven"] for w, s in catalogued.items()} == {
            w: s["proven"] for w, s in words.items()
        }, op

    assert _post(base, writer, SYNC_NOW, at).status_code == 200
    assert "qualify" not in _claimed(base, worker, org)["source"]


def test_a_list_only_its_member_reads_proves_document_permissions(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored qualification turn of a worker that puts the access probe
    names none, when a probe whose list admits its member alone does not prove
    `document_permissions` on list, inspect and the catalogue, or when the probe's copy
    outlives the turn's last commit."""
    _signed_in(control_plane_url)
    probe = leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    admin = mint_test_token(org=probe.org, namespaces=[HOME], roles=["admin"], subject=HOST)
    put = put_probe(probe, qualifying(probe, admin))
    assert _rows(ch_client, probe.org, uri=put["source_uri"])
    assert qualified(probe)["qualification"] == "stored"
    for op in ("knowledge.source.list", "knowledge.source.inspect"):
        held = _contract(control_plane_url, admin, probe.org, op)["words"]["document_permissions"]
        assert (held["proven"], held["reason"]) == (True, ""), (op, held)
    assert _catalogued(control_plane_url, admin, probe.org)["document_permissions"]["proven"]
    assert _rows(ch_client, probe.org, uri=put["source_uri"]) == []


def test_a_list_widened_to_the_members_domain_fails_and_the_source_keeps_syncing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a probe whose list also admits the member's whole domain proves
    `document_permissions` or names another case, when its copy outlives the turn, when
    the source's next turn is not an ordinary one that stores a copy, or when anyone but
    the reader that copy's list names finds it, the namespace's own viewers and admin
    included: a failed probe turns no copy namespace-wide."""
    base = control_plane_url
    _signed_in(base)
    probe = leak_probe(base, mint_test_token, ch_client, worker_source_org)
    admin = mint_test_token(org=probe.org, namespaces=[HOME], roles=["admin"], subject=HOST)
    put = put_probe(probe, qualifying(probe, admin), domains=["probe.invalid"])
    assert qualified(probe)["qualification"] == "stored"
    held = _contract(base, admin, probe.org, "knowledge.source.inspect")["words"]
    assert (held["document_permissions"]["proven"], held["document_permissions"]["reason"]) == (
        False,
        "failed:leak_probe:non_member",
    )
    assert _rows(ch_client, probe.org, uri=put["source_uri"]) == []

    writer = mint_test_token(org=probe.org, namespaces=[HOME], roles=["writer"], subject="wes")
    asked = _post(base, writer, SYNC_NOW, {"org": probe.org, "namespace": HOME, "name": SOURCE})
    assert asked.status_code == 200, asked.text[:300]
    turn = probe.worker.claim()
    assert "qualify" not in turn["source"], turn["source"]
    probe.worker.seq = 0
    word = probe.word + "tide"
    text = f"The {word} gauge reads the flood at the outer mole."
    stored = probe.worker.put("page-after", text, access=access(READER.email))
    assert stored["status"] == "stored", stored
    probe.worker.commit({"listed": 1})

    def finds(principal: Principal) -> bool:
        found = probe.read(principal, "knowledge.search", {"query": f"{word} gauge flood"})
        assert found.status_code == 200, found.text[:300]
        return word in json.dumps(found.json()["results"])

    assert finds(READER)
    for principal in (Principal("cy"), Principal("ben", ("writer",)), Principal("dee", ("admin",))):
        assert not finds(principal), principal
