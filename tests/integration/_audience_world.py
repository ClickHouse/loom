"""One org whose collections an audience reads apart, for the audience read and leakage
cases (`test_audience_reads.py`, `test_audience_leakage.py`), against a live server
that requires a bearer.

The person `ana` (a session, pinned to no user) made the collections K, S, P and J. She
granted K to the group `g`, P to everyone and J to the group `h`, whose one member is
`g`'s too, and S to no one. Each holds a document and a shared memory with a word of its
own, and K holds a memory of one user too.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from tests.integration._eventually import ACL_OPS, acl_change_adopted
from tests.integration._resources import past_rate_limit_sync, seed_namespaces, unique_org

READER = "ana"
# The user of K's memory of one user.
USER_ID = f"{READER}-user"
# The words every document and memory holds beside its own.
PHRASE = "quarterly renewal plan"


@dataclass
class World:
    base: str
    org: str
    tag: str
    token: str
    idp: str
    k: str
    s: str
    p: str
    j: str
    group: str
    other_group: str
    # A word of each collection's document and shared memory, by collection.
    words: dict[str, str] = field(default_factory=dict)
    # The word of K's memory of one user.
    user_word: str = ""
    # The shared memory of each collection, by collection.
    memory_ids: dict[str, str] = field(default_factory=dict)

    def post(
        self,
        op: str,
        body: dict[str, Any],
        *,
        audience: str | None = None,
        header: str | None = None,
        token: str | None = None,
    ) -> httpx.Response:
        """`op` as `ana` (or `token`) in the org, with `audience` in the body and
        `header` as `X-Loom-Audience` when given."""
        sent = {"org": self.org, **body}
        if audience is not None:
            sent["audience"] = audience
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if header is not None:
            headers["X-Loom-Audience"] = header
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=sent, headers=headers, timeout=60)
        )

    def ok(self, op: str, body: dict[str, Any], **kw: Any) -> dict[str, Any]:
        r = self.post(op, body, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        if op in ACL_OPS:
            acl_change_adopted()
        return dict(r.json())

    def scim_group(self, group: str, *members: str, idp: str | None = None) -> None:
        """The group `group` of the org `idp` administers, with `members`."""
        r = httpx.post(
            f"{self.base}/scim/v2/Groups",
            json={"externalId": group, "members": [{"value": m} for m in members]},
            headers={"Authorization": f"Bearer {idp or self.idp}"},
            timeout=30,
        )
        assert r.status_code == 201, r.text[:400]
        acl_change_adopted()


_WORLDS: dict[str, World] = {}


def person_token(
    mint: Callable[..., str], org: str, subject: str = READER, *, aud_principal: str = ""
) -> str:
    """A signed-in session of the person `subject`: pinned to no user, so an audience
    may narrow its reads; with `aud_principal`, bound to that audience."""
    return mint(
        org=org,
        namespaces=["*"],
        roles=["writer"],
        subject=subject,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        ttl_seconds=1800,
        aud_principal=aud_principal,
    )


def audience_world(base: str, mint: Callable[..., str], ch_client: Any) -> World:
    """The org of this module's cases, made once per server."""
    if base in _WORLDS:
        return _WORLDS[base]
    org, tag = unique_org("audience"), uuid.uuid4().hex[:6]
    # Ana's account, so `user:ana` names a person of the org.
    seed_namespaces(
        ch_client,
        [
            {
                "org": org,
                "namespace": f"person-{READER}",
                "owner_email": READER,
                "contact_email": f"{READER}@example.com",
                "password_hash": "",
            }
        ],
    )
    world = World(
        base=base,
        org=org,
        tag=tag,
        token=person_token(mint, org),
        idp=mint(org=org, namespaces=["*"], roles=["org_admin"], subject="audience-idp"),
        k=f"col-k-{tag}",
        s=f"col-s-{tag}",
        p=f"col-p-{tag}",
        j=f"col-j-{tag}",
        group=f"g{tag}",
        other_group=f"h{tag}",
    )
    for namespace in (world.k, world.s, world.p, world.j):
        world.ok("collection.create", {"namespace": namespace})
    world.scim_group(world.group, "bob")
    world.scim_group(world.other_group, "bob")
    for namespace, subject in (
        (world.k, f"group:{world.group}"),
        (world.p, "everyone"),
        (world.j, f"group:{world.other_group}"),
    ):
        world.ok("grants.create", {"namespace": namespace, "subject": subject, "role": "viewer"})
    for namespace in (world.k, world.s, world.p, world.j):
        word = f"zqaud{uuid.uuid4().hex[:10]}"
        world.words[namespace] = word
        text = f"{word} {PHRASE}"
        world.ok(
            "knowledge.upsert",
            {"namespace": namespace, "source_uri": f"doc/{tag}", "content": text},
        )
        stored = world.ok(
            "memory.set",
            {"namespace": namespace, "agent": "a", "memory_key": f"note-{tag}", "value": text},
        )
        world.memory_ids[namespace] = str(stored["memory_id"])
    world.user_word = f"zqaud{uuid.uuid4().hex[:10]}"
    world.ok(
        "memory.set",
        {
            "namespace": world.k,
            "agent": "a",
            "user_id": USER_ID,
            "memory_key": f"mine-{tag}",
            "value": f"{world.user_word} {PHRASE}",
        },
    )
    _WORLDS[base] = world
    return world


def without_request_id(answer: httpx.Response) -> Any:
    """The answer's body without the request id it carries, at the top or in `detail`."""
    body = answer.json()
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "request_id"}
        if isinstance(body.get("detail"), dict):
            body["detail"] = {k: v for k, v in body["detail"].items() if k != "request_id"}
    return body
