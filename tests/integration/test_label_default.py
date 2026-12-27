"""A namespace's default label set through `namespace.register`, and a collection's label
settings through `collection.settings_set`, on the real schema: an org admin's change
answers a dry run of who loses reach and writes nothing, and its `preview_sha256` confirms
it, filing one audit row. From then on the namespace is served only to a token that reads
every namespace the label names: a token that reads the namespace alone is answered in the
words of a namespace that does not exist. `loom namespace set` answers the same dry run,
and the apply line it prints confirms it with the namespace's tags and owner kept. Taking
the namespace out of the label counts the rows its removal entry withholds, and the
confirm files one audit row and one journal record.

A namespace or collection admin who is no org admin is refused a change of the label and
saves the settings that take no dry run; a group declassifies on a collection it holds a
grant on, never on a namespace; an org admin with no grant on a collection is answered as
for a collection nobody made; a member of a labelled collection who does not read the
label is neither listed it nor served its documents by an all_mine knowledge search; a
search for a group that reads a labelled collection and not its label counts the
collection withheld for its label; a grant added since a dry run refuses its confirm and
stores nothing; MCP refuses a label field, a dry run's included; and another org's admin
naming this org's namespace is answered as for a namespace nobody created.

A defect these fail on: a dry run that writes, a confirm the value does not match, a label
setting stored without its audit row or journal record, a labelled namespace served to a
token that lacks the label or refused to one that holds it, a labelled collection served
through a member's fan-out, a cut for the label left uncounted, a CLI confirm that drops a
tag or the owner, a narrowing that counts no withheld row, a refusal that tells a
namespace or collection exists, a label change by a namespace or collection admin, a group
declassify role on a namespace, a stale confirm that stores the change, an agent that
changes or previews the label over MCP, a validation message that confirms another org's
namespace, a copy or a move out of a labelled namespace that serves its rows unlabelled,
and a citation of a labelled memory that leaves the label off.

A copy out of a labelled namespace, by `memory.copy_to` or a copy rule, computes its own
label and carries the namespace's, so it is missed by a reader of the destination who does
not hold the label, while `knowledge.move` (as `memory.promote`, `memory.move_to_team` and
the forks) still refuses such a source; and a write that cites a memory of it carries the
namespace and its label into the target's shadow, missed by a reader who does not hold
the label.
The bot writes the label applies to are covered by the label
write tests, and a replica a release behind by the rolling-upgrade gate
(`scripts/gates/mixed_version.py`). Skips without LOOM_BASE_URL and LOOM_CH_HOST and while
a replica a release behind refuses label changes; the copy case also on a server that
requires no token, which labels no write, and the narrowing case under the Postgres memory
authority, whose removal entries the seed does not reach. A server that requires no token
still checks the token a call sends, so the other cases hold there too.
"""

from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core import governance_journal
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, unique_org

# The CLI case's owner, who is not its caller. A server that requires a token takes her
# only once she holds a grant in the org, which the case gives her. The world's namespaces
# are owned by its org admin (`_World.owner`).
OWNER = "ada@example.com"
# One grant cache TTL (`grant_cache_ttl_seconds`) and a read: a replica that did not take
# the write reads the new label state by then.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
_AUDITED = (
    "SELECT count() FROM loom.audit_log WHERE org = {org:String} AND namespace = {ns:String}"
    " AND event_type = 'namespace.label_settings'"
)


def _call(
    url: str, token: str, op: str, body: dict[str, Any], request_id: str = ""
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if request_id:
        headers["X-Request-Id"] = request_id
    return httpx.post(f"{url}/v1/{op}", json=body, headers=headers, timeout=90)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return dict(r.json())


def _detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json().get("detail") or {})


def _unnamed(r: httpx.Response, name: str) -> Any:
    """The answer's body without its request id, `name` read as `<name>`."""
    body = json.loads(r.text.replace(name, "<name>"))
    body.pop("request_id", None)
    if isinstance(body.get("detail"), dict):
        body["detail"].pop("request_id", None)
    return body


def _rollout_incomplete(r: httpx.Response) -> None:
    if r.status_code == 503 and _detail(r).get("reason") == "rollout_incomplete":
        pytest.skip("a replica a release behind refuses label changes")


@dataclass
class _World:
    """An org with namespaces `t` (holding one memory) and `k`, both registered by its org
    admin `boss` under its own subject `owner`, and the call that changes `t`'s settings."""

    url: str
    mint: Callable[..., str]
    org: str
    t: str
    k: str
    boss: str
    owner: str

    def token(self, namespaces: list[str], *roles: str, subject: str = "") -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=list(roles),
            subject=subject or f"{roles[0]}-{uuid.uuid4().hex[:6]}@example.com",
            is_service_account=False,
        )

    def set(self, token: str, fields: dict[str, Any], request_id: str = "") -> httpx.Response:
        body = {"org": self.org, "namespace": self.t, "owner_email": self.owner, **fields}
        r = _call(self.url, token, "namespace.register", body, request_id)
        _rollout_incomplete(r)
        return r

    def group(self, *members: str) -> str:
        """A group of the org with `members`, made through SCIM by its identity provider;
        its principal."""
        name = f"g{uuid.uuid4().hex[:6]}"
        idp = self.mint(org=self.org, namespaces=["*"], roles=["org_admin"], subject=f"idp-{name}")
        r = httpx.post(
            f"{self.url}/scim/v2/Groups",
            json={"externalId": name, "members": [{"value": m} for m in members]},
            headers={"Authorization": f"Bearer {idp}"},
            timeout=30,
        )
        assert r.status_code == 201, r.text[:400]
        acl_change_adopted()
        return f"group:{name}"

    def grant(self, namespace: str, subject: str, role: str, token: str = "") -> None:
        body = {"org": self.org, "namespace": namespace, "subject": subject, "role": role}
        _post(self.url, token or self.boss, "grants.create", body)
        acl_change_adopted()

    def settings(self) -> dict[str, Any] | None:
        """`t`'s label settings as every web process reads them. One that did not take a
        change holds the settings it read until its next watermark poll, so the read waits
        that bound out: whichever process answers, it tells a stored change from none."""
        acl_change_adopted()
        got = _post(self.url, self.boss, "namespace.get", {"org": self.org, "namespace": self.t})
        # Settings that could not be read answer None too, under this note.
        notes = got.get("degraded") or []
        assert not any("label_settings_unread" in str(n) for n in notes), notes
        found = got["label_settings"]
        return dict(found) if found is not None else None

    def labelled(self, default_label: list[str], collection: str = "") -> None:
        """Set the default label of `t`, or of `collection`, through its dry run and
        confirm. Every web process reads it by the return: one that did not take the
        change holds the settings it read until its next watermark poll."""

        def change(**fields: Any) -> httpx.Response:
            sent = {"default_label": default_label, **fields}
            if not collection:
                return self.set(self.boss, sent)
            body = {"org": self.org, "namespace": collection, **sent}
            return _call(self.url, self.boss, "collection.settings_set", body)

        dry = change(dry_run=True)
        # `set` reads a namespace's two answers for a replica a release behind; a collection's
        # confirm is asserted, its dry run having answered.
        _rollout_incomplete(dry)
        assert dry.status_code == 200, dry.text[:500]
        sha = dry.json()["label_preview"]["preview_sha256"]
        done = change(preview_sha256=sha)
        assert done.status_code == 200, done.text[:500]
        acl_change_adopted()


def _world(url: str, mint: Callable[..., str], label: str) -> _World:
    org, tag = unique_org(label), uuid.uuid4().hex[:6]
    owner = f"boss-{tag}@example.com"
    boss = mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject=owner,
        is_service_account=False,
    )
    world = _World(url, mint, org, f"team-{tag}", f"hr-{tag}", boss, owner)
    for name in (world.t, world.k):
        _post(
            url, boss, "namespace.register", {"org": org, "namespace": name, "owner_email": owner}
        )
    key = {"org": org, "namespace": world.t, "agent": "a", "memory_key": "note"}
    _post(url, boss, "memory.set", {**key, "value": "the launch moved to friday"})
    return world


@pytest.mark.slow
def test_a_default_label_is_set_after_its_dry_run_and_served_to_its_holders(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-default")
    audited = {"org": w.org, "ns": w.t}

    dry = w.set(w.boss, {"default_label": [w.k], "dry_run": True})
    assert dry.status_code == 200, dry.text[:500]
    preview = dry.json()["label_preview"]
    assert len(preview["preview_sha256"]) == 64 and preview["caller_keeps"] is True
    assert not dry.json()["registered"] and w.settings() is None, "a dry run writes nothing"
    assert ch_client.query(_AUDITED, parameters=audited).result_rows == [(0,)]

    done = w.set(w.boss, {"default_label": [w.k], "preview_sha256": preview["preview_sha256"]})
    assert done.status_code == 200, done.text[:500]
    assert done.json()["label_preview"]["preview_sha256"] == ""
    settings = w.settings()
    assert settings is not None and settings["default_label"] == [w.k]
    assert settings["default_label_hidden"] == 0
    wait_until(
        lambda: ch_client.query(_AUDITED, parameters=audited).result_rows == [(1,)],
        max_wait=30,
        description="one audit row of the confirmed change",
    )

    key = {"org": w.org, "namespace": w.t, "agent": "a", "memory_key": "note"}
    holder = w.token([w.t, w.k], "viewer")
    lacking = w.token([w.t], "viewer")
    absent = f"absent-{uuid.uuid4().hex[:6]}"
    want = _detail(_call(w.url, lacking, "memory.get", {**key, "namespace": absent}))

    def refused() -> bool:
        r = _call(w.url, lacking, "memory.get", key)
        if r.status_code != 403:
            return False
        got = _detail(r)
        assert got["code"] == want["code"], r.text[:300]
        assert got["message"].replace(w.t, absent) == want["message"], r.text[:300]
        return True

    wait_until(refused, max_wait=_ADOPTED_S, description="the labelled namespace refused")
    assert _post(w.url, holder, "memory.get", key)["found"] is True


@pytest.mark.slow
def test_a_namespace_admin_saves_only_the_settings_that_take_no_dry_run(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-admin")
    w.labelled([w.k])
    subject = f"nadia-{uuid.uuid4().hex[:6]}@example.com"
    grant = {"org": w.org, "namespace": w.t, "subject": subject, "role": "admin"}
    _post(w.url, w.boss, "grants.create", grant)
    admin = w.token([w.t, w.k], "admin", subject=subject)

    org_admins: list[dict[str, Any]] = [{"default_label": []}, {"working_for": ["triage-bot"]}]
    for fields in org_admins:
        r = w.set(admin, {**fields, "dry_run": True})
        assert r.status_code == 403, r.text[:300]
        assert "set by an org admin" in _detail(r)["message"], r.text[:300]

    r = w.set(admin, {"declassify_review": True})
    assert r.status_code == 200, r.text[:500]
    settings = w.settings()
    assert settings is not None and settings["declassify_review"] is True
    assert settings["default_label"] == [w.k]


@pytest.mark.slow
def test_a_grant_added_since_the_dry_run_refuses_its_confirm(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-stale")
    w.labelled([w.k])
    dry = w.set(w.boss, {"default_label": [], "dry_run": True})
    assert dry.status_code == 200, dry.text[:500]
    sha = dry.json()["label_preview"]["preview_sha256"]

    grant = {"org": w.org, "namespace": w.t, "subject": "fay@example.com", "role": "viewer"}
    _post(w.url, w.boss, "grants.create", grant)
    stale = w.set(w.boss, {"default_label": [], "preview_sha256": sha})
    assert stale.status_code == 409, stale.text[:300]
    assert (_detail(stale)["code"], _detail(stale)["reason"]) == (
        "PRECONDITION_FAILED",
        "preview_changed",
    )
    settings = w.settings()
    assert settings is not None and settings["default_label"] == [w.k], "nothing was stored"


@pytest.mark.slow
def test_mcp_refuses_a_label_change_and_its_dry_run(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-mcp")
    for arguments in (
        {"default_label": [w.k], "dry_run": True},
        {"default_label": [w.k]},
        {"declassify_review": True},
    ):
        call = {
            "name": "loom_op",
            "arguments": {
                "op": "namespace.register",
                "arguments": {
                    "org": w.org,
                    "namespace": w.t,
                    "owner_email": w.owner,
                    **arguments,
                },
            },
        }
        r = httpx.post(
            f"{w.url}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {w.boss}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
            timeout=60,
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is True, result
        body = result["structuredContent"]
        assert body["code"] == "OP_NOT_ON_MCP", body
        assert "Namespace settings" in body["instead"] and "loom namespace set" in body["instead"]
    assert w.settings() is None, "nothing was changed"


@pytest.mark.slow
def test_another_orgs_admin_naming_this_orgs_namespace_reads_it_as_absent(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-tenant")
    other, subject = unique_org("label-tenant-other"), "stranger@example.com"
    stranger = mint_test_token(
        org=other,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject=subject,
        is_service_account=False,
    )
    own = f"ops-{uuid.uuid4().hex[:6]}"
    body = {"org": other, "namespace": own, "owner_email": subject}
    _post(w.url, stranger, "namespace.register", body)
    absent = f"absent-{uuid.uuid4().hex[:6]}"
    answers = {}
    for name in (w.k, absent):
        r = _call(
            w.url,
            stranger,
            "namespace.register",
            {**body, "default_label": [name], "dry_run": True},
        )
        _rollout_incomplete(r)
        detail = _detail(r) if r.status_code != 200 else {}
        preview = dict(r.json().get("label_preview") or {}) if r.status_code == 200 else {}
        preview.pop("preview_sha256", None)  # the value covers the name sent
        message = str(detail.get("message", "")).replace(name, "<name>")
        answers[name] = (r.status_code, detail.get("reason"), message, preview)
    # The other org's namespace and one nobody created answer alike, whatever the answer.
    assert answers[w.k] == answers[absent]


@pytest.mark.slow
def test_a_collections_label_settings_take_the_collection_gate_and_an_org_admin(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-col")
    tag = uuid.uuid4().hex[:6]
    col, absent = f"col-p-{tag}", f"col-gone-{tag}"
    ada = w.token([col], "admin", subject=f"ada-{tag}@example.com")
    _post(w.url, ada, "collection.create", {"org": w.org, "namespace": col})
    acl_change_adopted()

    def settings_set(token: str, namespace: str, fields: dict[str, Any]) -> httpx.Response:
        body = {"org": w.org, "namespace": namespace, **fields}
        r = _call(w.url, token, "collection.settings_set", body)
        _rollout_incomplete(r)
        return r

    # The org admin holds no grant on the collection: the gate's words, as for one nobody
    # made.
    change = {"default_label": [w.k], "dry_run": True}
    theirs, none = settings_set(w.boss, col, change), settings_set(w.boss, absent, change)
    assert theirs.status_code == 403, theirs.text[:300]
    assert (theirs.status_code, _unnamed(theirs, col)) == (none.status_code, _unnamed(none, absent))

    # The collection's admin, who is no org admin, changes neither the label nor its bots.
    for fields in ({"default_label": [w.k]}, {"working_for": ["triage-bot"]}):
        r = settings_set(ada, col, {**fields, "dry_run": True})
        assert r.status_code == 403, r.text[:300]
        assert "set by an org admin" in _detail(r)["message"], r.text[:300]

    # A group with a grant on the collection declassifies there, saved with no dry run.
    group = w.group("bob@example.com")
    w.grant(col, group, "viewer", token=ada)
    saved = settings_set(ada, col, {"declassify_role": group, "declassify_review": True})
    assert saved.status_code == 200, saved.text[:500]
    assert saved.json()["changed"] is True and saved.json()["label_preview"] is None
    settings = saved.json()["label_settings"]
    assert (settings["declassify_role"], settings["declassify_review"]) == (group, True)

    # A group holds no grant on a namespace that is not a collection.
    refused = w.set(w.boss, {"declassify_role": group})
    assert refused.status_code == 422, refused.text[:300]
    assert _detail(refused)["reason"] == "declassify_group_collection_only"
    assert w.settings() is None, "nothing was stored"


@pytest.mark.slow
def test_a_collection_member_without_the_label_is_not_served_it_by_an_all_mine_search(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Two viewers of a collection labelled `k`: an all_mine knowledge search serves its
    document only to the one who reads `k`, and only that one lists the collection. The
    other's fan-out leaves the collection out, as a read of it alone does."""
    w = _world(control_plane_url, mint_test_token, "label-col-search")
    tag = uuid.uuid4().hex[:6]
    col, nonce = f"col-p-{tag}", f"zqlabel{uuid.uuid4().hex[:10]}"
    _post(w.url, w.boss, "collection.create", {"org": w.org, "namespace": col})
    acl_change_adopted()
    doc = {"org": w.org, "namespace": col, "source_uri": f"doc/{tag}"}
    _post(w.url, w.boss, "knowledge.add", {**doc, "content": f"The {nonce} plan is final."})
    holder_subject, lacking_subject = f"hana-{tag}@example.com", f"lev-{tag}@example.com"
    for subject in (holder_subject, lacking_subject):
        w.grant(col, subject, "viewer")
    holder = w.token([w.t, w.k], "viewer", subject=holder_subject)
    lacking = w.token([w.t], "viewer", subject=lacking_subject)

    w.labelled([w.k], collection=col)
    confirmed_at = time.monotonic()

    search = {
        "org": w.org,
        "namespace": w.t,
        "namespace_scope": "all_mine",
        "query": nonce,
        "top_k": 20,
    }

    def served(token: str) -> bool:
        r = _call(w.url, token, "knowledge.search", search)
        assert r.status_code == 200, r.text[:400]
        return any(nonce in hit.get("content", "") for hit in r.json().get("results", []))

    def listed(token: str) -> list[str]:
        out = _post(w.url, token, "collection.list", {"org": w.org})
        return [c["namespace"] for c in out["collections"]]

    wait_until(lambda: served(holder), max_wait=60, interval=1, description="the holder served")
    assert col in listed(holder)
    # Every replica reads the label by now.
    time.sleep(max(0.0, confirmed_at + _ADOPTED_S - time.monotonic()))
    assert not served(lacking), "a member without the label is served the collection"
    assert col not in listed(lacking)


def _skip_under_postgres(url: str) -> None:
    health = httpx.get(f"{url}/v1/health", timeout=30)
    assert health.status_code == 200, health.text
    if health.json()["storage_authority"] == "postgres":
        pytest.skip("the seed writes the removal entry to ClickHouse alone")


@pytest.mark.slow
def test_taking_a_namespace_out_of_the_label_counts_the_rows_it_withholds(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    w = _world(control_plane_url, mint_test_token, "label-narrow")
    w.labelled([w.k])
    # The entry a write into `t` from a read of `k` leaves while the label names `k`,
    # seeded to the store as the lapse tests seed one: one row carries it.
    ch_client.insert(
        "loom.label_removals",
        [[w.org, w.t, w.k, 0, "default_label", 1]],
        column_names=["org", "namespace", "removed_namespace", "incarnation", "rule", "est_rows"],
    )

    def counted() -> dict[str, Any] | None:
        dry = w.set(w.boss, {"default_label": [], "dry_run": True})
        assert dry.status_code == 200, dry.text[:500]
        preview = dict(dry.json()["label_preview"])
        return preview if preview["rows_withheld"] == 1 else None

    preview = wait_until(counted, max_wait=30, interval=1, description="the withheld row counted")
    assert preview["persons_losing"] == 0 and preview["caller_keeps"] is True
    settings = w.settings()
    assert settings is not None and settings["default_label"] == [w.k], "a dry run writes nothing"

    rid = uuid.uuid4().hex
    done = w.set(w.boss, {"default_label": [], "preview_sha256": preview["preview_sha256"]}, rid)
    assert done.status_code == 200, done.text[:500]
    assert done.json()["label_preview"]["rows_withheld"] == 1
    # Another web process serves the settings it holds until its next watermark poll.
    acl_change_adopted()
    assert w.settings() is None, "the label is cleared"
    audited = {"org": w.org, "ns": w.t}
    wait_until(
        lambda: ch_client.query(_AUDITED, parameters=audited).result_rows == [(2,)],
        max_wait=30,
        description="one audit row for each confirmed change",
    )
    # A namespace taken out of the label widens who reads it: one widening record, where
    # the deployment has a journal store.
    want = ["widening"] if governance_journal.outbox_store() is not None else []

    def journalled() -> bool:
        rows = ch_client.query(
            "SELECT effect FROM loom.governance_outbox WHERE change_id = {rid:String}",
            parameters={"rid": rid},
        ).result_rows
        return [r[0] for r in rows] == want

    wait_until(journalled, max_wait=30, description="the change's one journal record")


@pytest.mark.slow
def test_a_copy_out_of_a_labelled_namespace_carries_its_label_and_a_move_is_refused(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A copy computes its own label, so a copy out of `t` carries `t`'s default label `k`:
    a copy rule from `t` previews `t`'s memory while `u` holds no copy of it, and
    `memory.copy_to` into `u` stores a copy that a reader of `u` alone misses and one of
    `t`, `k` and `u` is served. A moved document keeps its own label, which never names
    `t`, so `knowledge.move` out of `t` refuses a writer that holds `t`, `k` and `u` and
    moves nothing. A write into `u` that cites `t`'s memory is labelled with `t` and `k`
    and stored in `u`'s shadow: a reader of `t` and `u` without `k` misses it, and one with
    `k` is served it.

    A server that requires no token labels no write and refuses no move
    (`labels.label_for_copy`, `namespace_labels.refuse_labelled_source`), so the case
    needs one that requires a token."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server with LOOM_AUTH_REQUIRED=true, which labels a write")
    w = _world(control_plane_url, mint_test_token, "label-copies")
    u = f"dest-{uuid.uuid4().hex[:6]}"
    _post(
        w.url, w.boss, "namespace.register", {"org": w.org, "namespace": u, "owner_email": w.owner}
    )
    doc = {"org": w.org, "namespace": w.t, "source_uri": f"doc/{uuid.uuid4().hex[:6]}"}
    _post(w.url, w.boss, "knowledge.add", {**doc, "content": "The launch plan is final."})
    w.labelled([w.k])
    note = {"org": w.org, "namespace": w.t, "agent": "a", "memory_key": "note"}
    lacking = w.token([w.t], "viewer")
    wait_until(
        lambda: _call(w.url, lacking, "memory.get", note).status_code == 403,
        max_wait=_ADOPTED_S,
        description="the labelled namespace refused",
    )
    writer = w.token([w.t, w.k, u], "writer")

    # Before the copy by hand: a preview lists no row for a memory whose unchanged copy the
    # destination holds, which it counts in `already_copied`.
    rule = {
        "org": w.org,
        "namespace": u,
        "rule_id": "notes",
        "from_namespace": w.t,
        "conditions": {"key_prefix": "note"},
        "enabled": True,
    }
    _post(w.url, writer, "memory.copy_rule.set", rule)
    preview = {"org": w.org, "namespace": u, "rule_id": "notes", "dry_run": True}
    rows = _post(w.url, writer, "memory.copy_rule.run", preview)["rows"]
    assert [r["memory_key"] for r in rows] == ["note"], rows

    copy = {"from_org": w.org, "from_namespace": w.t, "memory_key": "note", "to_namespace": u}
    _post(w.url, writer, "memory.copy_to", copy)
    copied = {"org": w.org, "namespace": u, "agent": "-", "memory_key": "note"}
    assert _post(w.url, w.token([u], "viewer"), "memory.get", copied)["found"] is False
    assert _post(w.url, w.token([w.t, w.k, u], "viewer"), "memory.get", copied)["found"] is True

    move = {"org": w.org, "namespace": w.t, "to_namespace": u, "source_uris": [doc["source_uri"]]}
    r = _call(w.url, writer, "knowledge.move", move)
    assert r.status_code == 422 and _detail(r)["reason"] == "source_labelled", r.text[:300]
    for namespace, found in ((w.t, True), (u, False)):
        got = {**doc, "namespace": namespace}
        assert _post(w.url, writer, "knowledge.get", got)["found"] is found

    cites = {
        "org": w.org,
        "namespace": u,
        "agent": "a",
        "memory_key": "cited",
        "value": "the launch moved: plan for friday",
        "derived_from": [f"memory:{w.t}/note"],
    }
    wrote = _post(w.url, writer, "memory.set", cites)
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, sorted([w.k, w.t]))
    cited = {"org": w.org, "namespace": u, "agent": "a", "memory_key": "cited"}
    assert _post(w.url, w.token([w.t, u], "viewer"), "memory.get", cited)["found"] is False
    assert _post(w.url, w.token([w.t, w.k, u], "viewer"), "memory.get", cited)["found"] is True


@pytest.mark.slow
def test_a_search_for_an_audience_that_does_not_read_the_label_counts_it_withheld(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A group holds grants on collections only, so the labelled place is a collection:
    `col`, whose default label is `k`. The reader reads `col` and the collection it searches
    by grants and `k` by its token; the group it reads for holds the same two grants and
    reads no namespace, so not `k`: the search leaves `col` out and counts it withheld for
    its label. Searched for the reader alone, `col` is read and nothing is withheld for a
    label."""
    w = _world(control_plane_url, mint_test_token, "label-audience")
    tag = uuid.uuid4().hex[:6]
    col, searched = f"col-team-{tag}", f"col-ops-{tag}"
    subject = f"ana-{tag}@example.com"
    group = w.group("bob@example.com")
    for collection in (col, searched):
        _post(w.url, w.boss, "collection.create", {"org": w.org, "namespace": collection})
        acl_change_adopted()
        for holder in (group, subject):
            w.grant(collection, holder, "viewer")
    w.labelled([w.k], collection=col)
    reader = w.mint(
        org=w.org,
        namespaces=[w.k],
        roles=["viewer"],
        subject=subject,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
    )
    search = {
        "org": w.org,
        "namespace": searched,
        "namespace_scope": "all_mine",
        "query": "when does the launch happen",
        "top_k": 5,
        "coverage": "full",
    }

    def withheld(**audience: str) -> dict[str, Any]:
        r = _call(w.url, reader, "memory.search", {**search, **audience})
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["coverage"].get("withheld") or {})

    wait_until(
        lambda: withheld(audience=group).get("labelled_namespace") == 1,
        max_wait=_ADOPTED_S,
        interval=1,
        description="the labelled namespace counted withheld for the audience",
    )
    assert "labelled_namespace" not in withheld(), "the reader alone holds the label"


def _loom(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """`loom` run in this process, as a person types it; its exit code and output."""
    from loom import cli

    capsys.readouterr()
    code = cli.main(list(argv))
    printed = capsys.readouterr()
    return code, printed.out, printed.err


@pytest.mark.slow
def test_loom_namespace_set_previews_the_label_and_its_apply_line_keeps_the_tags(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-cli")
    tags = ["team-a", "traffic_class:interactive"]
    # `OWNER` holds a grant in the org, which a server that requires a token asks of an
    # owner who is not the caller, and reads `k`, so the label takes no reach from her.
    for namespace in (w.t, w.k):
        w.grant(namespace, OWNER, "viewer")
    _post(
        w.url,
        w.boss,
        "namespace.register",
        {"org": w.org, "namespace": w.t, "owner_email": OWNER, "tags": tags},
    )
    http = w.set(w.boss, {"default_label": [w.k], "dry_run": True})
    assert http.status_code == 200, http.text[:500]
    sha = http.json()["label_preview"]["preview_sha256"]
    monkeypatch.setenv("LOOM_API_KEY", w.boss)

    code, out, err = _loom(
        capsys, "namespace", "set", w.t, f"default_label={w.k}", "--org", w.org, "--server", w.url
    )

    assert code == 0, err
    assert f"dry run of namespace.register for {w.t}:" in out
    assert "Nobody loses reach" in out and "You keep reach." in out
    [apply] = [
        line.removeprefix("apply: ") for line in out.splitlines() if line.startswith("apply: ")
    ]
    assert f"preview_sha256={sha}" in apply, "the dry run over HTTP and the CLI's agree"
    assert w.settings() is None, "a dry run writes nothing"

    argv = shlex.split(apply)
    assert argv[:4] == ["loom", "namespace", "set", w.t] and "--apply" in argv
    code, out, err = _loom(capsys, *argv[1:], "--server", w.url)

    assert code == 0, err
    # Another web process serves the settings it holds until its next watermark poll.
    acl_change_adopted()
    got = _post(w.url, w.boss, "namespace.get", {"org": w.org, "namespace": w.t})
    assert got["label_settings"]["default_label"] == [w.k]
    assert sorted(got["tags"]) == sorted(tags) and got["owner_email"] == OWNER
