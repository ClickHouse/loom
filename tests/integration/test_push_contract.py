"""A push source on a running server: the owner's service holds the token of the subject
the source is assigned to and runs `PushSession`s against it. A full session stores the
documents it sends, and a later full session retires each copy it neither sends nor
keeps, unless the share guard holds the loss until the subject that assigned the source
accepts it; an incremental session adds documents and retires none. What a session
stores is searchable within the source's content lag bound, a mirrored source stores an
entry only with its access list, and a derived source refuses an entry that declares
neither `labels` nor `derived_from_run`. A claim that names a source the caller may not
take answers `none`, as for a source that does not exist, and a commit of another
caller's turn answers `CLAIM_LOST`. An owner webhook is stored only when it is a webhook
of the source's namespace that takes `source.erasure_notice`, and is shown to the
namespace's admins alone. A namespace erasure that removes the source's copies enqueues
one notice to that webhook, and its receipt lists the notice; with no owner webhook and no
address to mail, the receipt records the notice failed.

Who reads a mirrored copy is checked where the server requires sign-in, so that half of
its case runs in CI's auth-on step. A table source's load signalled with
`knowledge.source.sync_now` is `test_table_contract.py`'s, which runs the table worker."""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.push_session import PUSH_PROFILE_DIGEST, PushDocument, PushSession

from server.core.webhook_secrets import webhook_secret_org_prefix
from server.memory.domain.webhook_events import ERASURE_NOTICE
from tests.integration._eventually import until_searchable
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.fixtures.access import READER, Principal, access, session
from tests.integration.test_memory_webhooks import STARTED_WITH_ALLOWLIST
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    WORKER,
    _assign_notes,
    _post,
)

OTHER = "fleet-other"
PUSH = {
    "reader": "push",
    "profile_digest": PUSH_PROFILE_DIGEST,
    "selection": "listed",
    "items": [{"id": "*"}],
}
SOURCE = {"namespace": HOME, "name": "notes"}


def _owner(
    base: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    label: str,
    **assignment: Any,
) -> tuple[str, str]:
    """A fresh org whose home holds the push source `notes` assigned to the worker
    subject, with what `assignment` adds: the org and the subject's token, a writer of
    the home alone."""
    org = worker_source_org(unique_org(label))
    _assign_notes(base, mint_test_token, ch_client, org, WORKER, HOME, **PUSH, **assignment)
    return org, mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)


def _agent(base: str, org: str, token: str) -> Agent:
    return Agent(org=org, namespace=HOME, agent="scout", base_url=base, api_key=token)


def _page(document_id: str, revision: str = "r1", *, word: str = "tide") -> PushDocument:
    return {
        "id": document_id,
        "title": f"{word.capitalize()} rota {document_id}",
        "text": f"# Rota {document_id}\n\nThe {word} bell of {document_id} rings at noon.",
        "revision": revision,
        "mime_type": "text/markdown",
    }


def _sync(base: str, token: str, org: str) -> dict[str, Any]:
    """The source's entry of the home's list, as `token` is answered it."""
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert listed.status_code == 200, listed.text[:300]
    (entry,) = listed.json()["sources"]
    return dict(entry)


def _copies(base: str, token: str, org: str) -> int:
    """How many live copies the source holds, as a reader of the home lists them."""
    prefix = _sync(base, token, org)["uri_prefix"]
    scope = {"org": org, "namespace": HOME, "uri_prefix": [prefix], "limit": 500}
    listed = _post(base, token, "knowledge.list", scope)
    assert listed.status_code == 200, listed.text[:300]
    return len(listed.json()["rows"])


async def test_full_sessions_replace_the_set_and_an_incremental_one_retires_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a full session does not store what it sends, when a later full session
    does not retire the copy it left out or sends again a document stored at its
    revision, or when an incremental session retires a copy."""
    org, token = _owner(control_plane_url, mint_test_token, ch_client, worker_source_org, "push")
    async with _agent(control_plane_url, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            for document_id in ("page-a", "page-b", "page-c"):
                await push.put(_page(document_id))
            first = await push.finish()
        assert (first.status, first.written, first.retired, first.refused) == ("ok", 3, 0, {})

        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            await push.put(_page("page-a"))
            await push.keep(["page-b"])
            second = await push.finish()
        assert (second.status, second.written, second.unchanged, second.retired) == (
            "ok",
            0,
            2,
            1,
        )

        async with PushSession(agent, namespace=HOME, source="notes") as push:
            await push.put(_page("page-d"))
            third = await push.finish()
        assert (third.status, third.written, third.retired) == ("ok", 1, 0)


async def test_the_share_guard_holds_a_full_sessions_loss_until_it_is_accepted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a full session that leaves out more than the share of a source's copies
    one turn may retire retires any of them, or is not answered `held`; when the held
    copies are not kept; or when the next full session after the registrant accepts the
    loss does not retire exactly those copies."""
    base = control_plane_url
    org, token = _owner(base, mint_test_token, ch_client, worker_source_org, "push-held")
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    pages = [f"page-{n:02d}" for n in range(30)]
    kept = pages[:20]
    async with _agent(base, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            for document_id in pages:
                await push.put(_page(document_id))
            first = await push.finish()
        assert (first.status, first.written) == ("ok", 30)

        # A third of the copies is left out, more than a tenth: none of them retires.
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            await push.keep(kept)
            held = await push.finish()
        assert (held.status, held.absent_held, held.retired) == ("held", 10, 0)
        assert _sync(base, viewer, org)["sync"]["absent_held"] == 10
        assert _copies(base, viewer, org) == 30

        accepted = _post(
            base, host, "knowledge.source.sync_now", {"org": org, **SOURCE, "accept_absent": True}
        )
        assert accepted.status_code == 200, accepted.text[:300]
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            await push.keep(kept)
            retired = await push.finish()
        assert (retired.status, retired.absent_held, retired.retired) == ("ok", 0, 10)
    assert _copies(base, viewer, org) == 20


async def test_a_pushed_document_is_searchable_within_the_content_bound(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document a session stored is not found by a reader of the namespace
    within the source's content lag bound of the session's end."""
    base = control_plane_url
    org, token = _owner(base, mint_test_token, ch_client, worker_source_org, "push-found")
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    word = f"kelp{secrets.token_hex(5)}"
    bound = _sync(base, viewer, org)["contract"]["lag_bounds"]["content_s"]
    async with _agent(base, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes") as push:
            await push.put(_page("page-a", word=word))
            result = await push.finish()
    finished = time.monotonic()
    assert (result.status, result.written) == ("ok", 1)
    query = {"org": org, "namespace": HOME, "query": f"{word} bell noon", "top_k": 5}

    def found() -> bool:
        answer = _post(base, viewer, "knowledge.search", query)
        assert answer.status_code == 200, answer.text[:300]
        return word in json.dumps(answer.json()["results"])

    await until_searchable(found, finished, bound)


async def test_a_mirrored_push_source_stores_an_entry_with_its_list_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mirrored push source stores an entry that carries no access list or
    refuses one that carries it; and, where sign-in is required, when anyone but the one
    person the list names finds the stored entry, or that person does not."""
    base = control_plane_url
    org, token = _owner(
        base, mint_test_token, ch_client, worker_source_org, "push-mirror", access="mirrored"
    )
    word = f"kelp{secrets.token_hex(5)}"
    async with _agent(base, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes") as push:
            await push.put({**_page("listed", word=word), "access": access(READER.email)})
            await push.put(_page("unlisted"))
            result = await push.finish()
    assert (result.status, result.written, result.refused) == ("ok", 1, {"access_missing": 1})
    if not auth_on_sync(base):
        return  # a namespace read never reads a mirror without sign-in

    def finds(principal: Principal) -> bool:
        bearer = session(mint_test_token, ch_client, principal, org=org, namespace=HOME)
        answer = httpx.post(
            f"{base}/v1/knowledge.search",
            json={"org": org, "namespace": HOME, "query": f"{word} bell noon", "top_k": 5},
            headers={"Authorization": f"Bearer {bearer}", "X-Loom-Session-Protection": "v1"},
            timeout=60,
        )
        assert answer.status_code == 200, answer.text[:300]
        return word in json.dumps(answer.json()["results"])

    assert finds(READER)
    assert not finds(Principal("ben", ("writer",)))


async def test_a_derived_push_source_refuses_an_entry_that_declares_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a push source assigned as `derived` stores an entry that declares
    neither `labels` nor `derived_from_run`, when that refusal stops the session, or when
    an entry that declares `labels: []` is refused."""
    base = control_plane_url
    org, token = _owner(
        base, mint_test_token, ch_client, worker_source_org, "push-derived", derived=True
    )
    async with _agent(base, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes") as push:
            await push.put(_page("page-a"))
            await push.put({**_page("page-b"), "labels": []})
            result = await push.finish()
    assert (result.status, result.written, result.refused) == (
        "ok",
        1,
        {"derivation_required": 1},
    )


def test_a_claim_naming_a_source_not_the_callers_answers_none(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim that names a source is answered with its turn, or refused in a
    way that tells the source exists, for the agent of another namespace, which holds a
    source of the same name, or for a writer of the namespace who is not the source's
    worker subject; when a claim naming the source of its home, in another case, takes
    another; or when such a writer's commit of the worker's turn lands."""
    base = control_plane_url
    org, token = _owner(base, mint_test_token, ch_client, worker_source_org, "push-claim")
    _assign_notes(base, mint_test_token, ch_client, org, "sa:fleet:other", OTHER, **PUSH)
    poll = {"org": org, "readers": ["push"], "profile_digests": [PUSH_PROFILE_DIGEST]}
    claim = "knowledge.source.worker.claim"
    agent = mint_test_token(org=org, namespaces=[OTHER], roles=["writer"], subject="sa:fleet:other")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    for caller, named in (
        (agent, SOURCE),
        (writer, SOURCE),
        (token, {"namespace": HOME, "name": "absent"}),
    ):
        answer = _post(base, caller, claim, poll | named)
        assert answer.status_code == 200, answer.text[:300]
        assert answer.json()["status"] == "none", answer.text[:300]
    answer = _post(base, token, claim, poll | {"namespace": HOME, "name": "Notes"})
    assert answer.status_code == 200, answer.text[:300]
    turn = answer.json()
    assert turn["status"] == "claimed", answer.text[:300]
    assert (turn["source"]["namespace"], turn["source"]["name"]) == (HOME, "notes")
    assert "push_contract" in turn["server_features"]
    ended = {"org": org, **SOURCE, "claim": turn["claim"], "seq": 1, "done": True}
    refused = _post(base, writer, "knowledge.source.worker.commit", ended)
    assert refused.status_code == 409, refused.text[:300]
    assert refused.json()["detail"]["code"] == "CLAIM_LOST"


def test_an_owner_webhook_is_the_namespaces_and_shown_to_its_admins_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a push assignment naming a webhook of its namespace that takes
    `source.erasure_notice` is not stored on the source's card, when an admin is not
    shown it or a viewer is, or when a webhook of another namespace, or an id the
    namespace does not hold, is stored, or refused without naming the field."""
    base = control_plane_url
    org, _ = _owner(base, mint_test_token, ch_client, worker_source_org, "push-hook")
    _assign_notes(base, mint_test_token, ch_client, org, "sa:fleet:other", OTHER, **PUSH)
    host = mint_test_token(org=org, namespaces=[HOME, OTHER], roles=["admin"], subject=HOST)
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")

    def register(namespace: str) -> str:
        made = _post(
            base,
            host,
            "webhook.register",
            {
                "org": org,
                "namespace": namespace,
                "url": "http://127.0.0.1:9/hooks/loom",
                "secret_ref": webhook_secret_org_prefix(org) + "OWNER",
                "events": [ERASURE_NOTICE],
            },
        )
        # A run with the allowlist, as CI's, fails on a refusal: it can only be a regression.
        if made.status_code == 422 and "url refused" in made.text and not STARTED_WITH_ALLOWLIST:
            pytest.skip("the server refuses http to 127.0.0.1 (LOOM_MEMORY_WEBHOOK_ALLOW_HTTP)")
        assert made.status_code == 200, made.text[:300]
        return str(made.json()["webhook"]["webhook_id"])

    mine, theirs = register(HOME), register(OTHER)
    assignment = {
        "org": org,
        **SOURCE,
        "worker_subject": WORKER,
        "ref": "notes-1",
        "generation": 1,
        **PUSH,
    }
    for refused_id in (theirs, "wh-0000"):
        refused = _post(
            base,
            host,
            "knowledge.source.worker_assign",
            {**assignment, "owner_webhook": refused_id},
        )
        detail = refused.json()["detail"]
        assert (refused.status_code, detail["code"], detail["reason"]) == (
            422,
            "VALIDATION_FAILED",
            "owner_webhook_unknown",
        ), refused.text[:300]
        assert detail["field"] == "owner_webhook"
    assert _sync(base, host, org)["card"]["owner_webhook"] == ""

    named = _post(
        base, host, "knowledge.source.worker_assign", {**assignment, "owner_webhook": mine}
    )
    assert named.status_code == 200, named.text[:300]
    assert (named.json()["created"], named.json()["changed"]) == (False, True)
    assert _sync(base, host, org)["card"]["owner_webhook"] == mine
    shown = _sync(base, viewer, org)["card"]
    assert (shown.get("owner_webhook"), shown["derived"]) == (None, False)
    assert mine not in json.dumps(shown)


def _register_owner_hook(base: str, token: str, org: str) -> str:
    """A webhook of the home taking `source.erasure_notice`, at a port nothing answers."""
    made = _post(
        base,
        token,
        "webhook.register",
        {
            "org": org,
            "namespace": HOME,
            "url": "http://127.0.0.1:9/hooks/loom",
            "secret_ref": webhook_secret_org_prefix(org) + "OWNER",
            "events": [ERASURE_NOTICE],
        },
    )
    if made.status_code == 422 and "url refused" in made.text:
        pytest.skip("the server refuses http to 127.0.0.1 (LOOM_MEMORY_WEBHOOK_ALLOW_HTTP)")
    assert made.status_code == 200, made.text[:300]
    return str(made.json()["webhook"]["webhook_id"])


async def _push_pages(base: str, org: str, token: str, *pages: str) -> None:
    async with _agent(base, org, token) as agent:
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            for document_id in pages:
                await push.put(_page(document_id))
            stored = await push.finish()
    assert (stored.status, stored.written) == ("ok", len(pages))


def _erase_home(base: str, token: str, org: str) -> dict[str, Any]:
    """The home erased, then the receipt `erasure.status` answers."""
    erased = httpx.post(
        f"{base}/v1/erasure.request",
        json={
            "org": org,
            "scope_type": "namespace",
            "scope_value": HOME,
            "requester": "ops@example.com",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=180,
    )
    assert erased.status_code == 200, erased.text[:300]
    assert erased.json()["status"] == "completed", erased.text[:500]
    status = _post(base, token, "erasure.status", {"erasure_id": erased.json()["erasure_id"]})
    assert status.status_code == 200, status.text[:300]
    return dict(status.json())


async def test_a_namespace_erasure_tells_the_push_sources_owner_webhook(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an erasure that removes a push source's copies does not enqueue one
    notice to the source's owner webhook naming the source and the copies it reached,
    when the receipt does not list the notice as enqueued on that webhook, or when the
    notice is counted as residue of the erased namespace."""
    base = control_plane_url
    org, token = _owner(base, mint_test_token, ch_client, worker_source_org, "push-notice")
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    hook = _register_owner_hook(base, host, org)
    assignment = {"org": org, **SOURCE, "worker_subject": WORKER, "ref": "notes-1"}
    named = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {**assignment, "generation": 1, **PUSH, "owner_webhook": hook},
    )
    assert named.status_code == 200, named.text[:300]
    await _push_pages(base, org, token, "page-a", "page-b")

    receipt = _erase_home(base, host, org)
    assert (receipt["residue"], receipt["residue_count"]) == ({}, 0)
    (notice,) = receipt["owner_notices"]
    assert (notice["source"], notice["namespace"], notice["documents"]) == ("notes", HOME, 2)
    # Nothing answers the webhook's port: the delivery is still trying.
    assert (notice["channel"], notice["state"], notice["raw_copy"]) == (
        "webhook",
        "enqueued",
        "owner_managed",
    )
    listed = _post(base, host, "webhook.deliveries", {"org": org, "namespace": HOME})
    assert listed.status_code == 200, listed.text[:300]
    (sent,) = [d for d in listed.json()["deliveries"] if d["event_type"] == ERASURE_NOTICE]
    assert (sent["webhook_id"], sent["memory_key"], sent["version"]) == (hook, "notes", 2)


async def test_a_notice_with_no_way_to_its_owner_is_recorded_failed(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an erasure of a push source with no owner webhook, assigned by a subject
    with no verified address, fails or lists no notice, or lists one not failed for
    `no_channel`."""
    base = control_plane_url
    org, token = _owner(base, mint_test_token, ch_client, worker_source_org, "push-unheard")
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    await _push_pages(base, org, token, "page-a")

    (notice,) = _erase_home(base, host, org)["owner_notices"]
    assert (notice["source"], notice["documents"], notice["channel"]) == ("notes", 1, "none")
    assert (notice["state"], notice["reason"]) == ("failed", "no_channel")
