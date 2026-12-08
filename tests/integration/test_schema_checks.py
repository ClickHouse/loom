"""Schema checks against a running server: an admin attaches a check to a shared
memory and to a document, an equal definition writes nothing, a stale hash is refused
with the live one, a detach ends the check, both erasure scopes cover the table, twenty
sets of one target at once leave one definition in force, and twenty sets of new
targets at 490 checks attach exactly ten."""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.knowledge.domain.schema_checks import MAX_CHECKS
from tests.integration._resources import unique_org

AGENT = "docs"
ZERO_UUID = str(uuid.UUID(int=0))
ORDERS = [
    {"database": "sales", "table": "orders", "column": "total", "type": "Nullable(Float64)"},
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
]
STORED_ORDERS = [
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
    {"database": "sales", "table": "orders", "column": "total", "type": "Float64"},
]
RUNS = [{"database": "ops", "table": "runs", "column": "id", "type": "UUID"}]


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=120.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _settled(send: Any) -> httpx.Response:
    """The answer to `send()` once the namespace's lease or its rate limit lets the
    call through: a 503 or a 429 waits the time the refusal names and is sent again,
    sixty sends in all. Any other answer is returned as it came."""
    for _ in range(59):
        r = send()
        if r.status_code not in (429, 503):
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return send()


class _Team:
    """A registered namespace with an admin, a registration row per source asked for,
    and a shared memory per key asked for."""

    def __init__(
        self, url: str, mint: Any, ch_client: Any, label: str, *, org: str | None = None
    ) -> None:
        self.url, self.mint, self.ch = url, mint, ch_client
        self.org, self.ns = org or unique_org(label), f"team-{uuid.uuid4().hex[:8]}"
        self.base = {"org": self.org, "namespace": self.ns}
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject="lead")
        self.call("namespace.register", owner_email="lead")

    def call(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        r = _settled(lambda: self.refused(op, token, **body))
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    def refused(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        return _post(self.url, token or self.admin, op, {**self.base, **body})

    def register(self, name: str, databases: list[str], *, query_log: bool = True) -> None:
        """A live registration row, written as the registration's store writes it. No
        host is contacted: a set reads the row's name, databases and tombstone."""
        from server.knowledge.store.query_history import _COLUMNS, TABLE

        row = {
            **self.base,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "name": name,
            "source_id": str(uuid.uuid4()),
            "host": "db.example",
            "port": 8443,
            "secure": True,
            "user": "reader",
            "password_enc": "",
            "cluster": "",
            "databases": databases,
            "actor": "process:lead",
            "source_class": "asserted",
            "created_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
            "tombstoned_at": None,
            "version": time.time_ns(),
            "query_log": query_log,
        }
        columns = _COLUMNS.split(", ")
        self.ch.insert(TABLE, [[row[c] for c in columns]], column_names=columns)

    def remember(self, key: str) -> str:
        """A shared memory whose text no other row shares, and the hash memory.get
        serves with it."""
        value = f"{key} reads sales.orders; note {uuid.uuid4().hex}."
        self.call("memory.set", agent=AGENT, memory_key=key, value=value)
        return str(self.call("memory.get", agent=AGENT, memory_key=key)["content_sha256"])

    def target(self, key: str) -> dict[str, str]:
        return {"target_kind": "memory", "target_key": key, "agent": AGENT}

    def set(self, key: str, sha: str | None, token: str | None = None, **fields: Any) -> Any:
        body = {"source": "warehouse", "objects": ORDERS, **self.target(key), **fields}
        if sha is not None:
            body["if_match_sha256"] = sha
        return self.refused("knowledge.schema_checks.set", token, **body)

    def detach(self, key: str, **fields: Any) -> httpx.Response:
        return self.refused(
            "knowledge.schema_checks.set", **{**self.target(key), **fields}, objects=[]
        )

    def person(self, subject: str, role: str = "admin") -> str:
        from server.auth.jwt import mint_token

        return mint_token(
            subject=subject,
            org=self.org,
            namespaces=[self.ns],
            roles=[role],
            ttl_seconds=600,
            is_service_account=False,
        )


_COLUMNS = (
    "namespace, agent, user_id, session_id, target_kind, target_key, event, "
    "toString(event_id) AS event_id, toString(definition_id) AS definition_id, target_sha256, "
    "target_version, source_name, toString(source_id) AS source_id, objects, outcome, reason, "
    "ok_count, evidence, actor, source_class, at"
)


def _rows(ch_client: Any, org: str) -> list[dict[str, Any]]:
    """Every row of the org, in the order one target's rows are read."""
    result = ch_client.query(
        f"SELECT {_COLUMNS} FROM loom.knowledge_schema_checks WHERE org = {{org:String}} "
        "ORDER BY namespace, target_kind, target_key, agent, at, event_id",
        parameters={"org": org},
    )
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def test_set_then_set_again_then_detach_round_trips(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """An admin attaches a check, an equal definition in another order writes nothing,
    a change appends a definition, a stale hash answers the live one, and a detach ends
    the check; every stored column is read back. Only an admin sets a check."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-round-trip")
    team.register("warehouse", ["sales", "ops"])
    team.register("checks-only", ["sales"], query_log=False)
    sha = team.remember("recipes/orders")
    version = team.call("memory.get", agent=AGENT, memory_key="recipes/orders")["version"]

    for role in ("viewer", "writer"):
        token = mint_test_token(org=team.org, namespaces=[team.ns], roles=[role], subject=role)
        assert team.set("recipes/orders", sha, token).status_code == 403
    narrowed = mint_test_token(
        org=team.org,
        namespaces=[team.ns],
        roles=["admin"],
        subject="narrow",
        read_user_id="u1",
        read_scope="own_user",
    )
    assert team.set("recipes/orders", sha, narrowed).status_code == 403
    assert _rows(ch_client, team.org) == []

    first = team.set("recipes/orders", sha)
    assert first.status_code == 200, first.text
    item = first.json()["item"]
    assert first.json()["changed"] is True
    assert item == {
        "target_kind": "memory",
        "target_key": "recipes/orders",
        "agent": AGENT,
        "source": "warehouse",
        "objects": STORED_ORDERS,
        "definition_id": item["definition_id"],
        "defined_by": "process:lead",
        "defined_at": item["defined_at"],
        "of_current_content": True,
    }
    assert sha not in first.text
    [row] = _rows(ch_client, team.org)
    assert row == {
        "namespace": team.ns,
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": "recipes/orders",
        "event": "define",
        "event_id": item["definition_id"],
        "definition_id": item["definition_id"],
        "target_sha256": sha,
        "target_version": version,
        "source_name": "warehouse",
        "source_id": ZERO_UUID,
        "objects": json.dumps(STORED_ORDERS, separators=(",", ":")),
        "outcome": "",
        "reason": "",
        "ok_count": 0,
        "evidence": "[]",
        "actor": "process:lead",
        "source_class": "asserted",
        "at": row["at"],
    }
    assert row["at"].replace(tzinfo=UTC) == datetime.fromisoformat(item["defined_at"])

    # The same objects in another order.
    again = team.set("recipes/orders", sha, objects=list(reversed(ORDERS)))
    assert again.status_code == 200, again.text
    assert again.json() == {"changed": False, "item": item}
    assert len(_rows(ch_client, team.org)) == 1

    # A source of the other form and other objects: a new definition of the target.
    changed = team.set("recipes/orders", sha, source="checks-only", objects=ORDERS[:1])
    assert changed.status_code == 200, changed.text
    second = changed.json()["item"]
    assert changed.json()["changed"] and second["definition_id"] != item["definition_id"]
    assert (second["source"], second["objects"]) == ("checks-only", STORED_ORDERS[1:])

    # Refusals write nothing: a database the source does not list, an unknown source,
    # a missing target, and a hash of other content, which answers the live one.
    outside = team.set("recipes/orders", sha, source="checks-only", objects=RUNS)
    assert outside.status_code == 422, outside.text
    assert outside.json()["detail"]["message"] == (
        "objects[0].database: ops is not a database of the source"
    )
    unknown = team.set("recipes/orders", sha, source="nowhere")
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["detail"]["message"] == (
        f"source: nowhere is not a registered source of {team.ns}"
    )
    missing = team.set("recipes/absent", sha)
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["code"] == "RESOURCE_NOT_FOUND"
    stale = team.set("recipes/orders", "f" * 64)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert stale.json()["detail"]["current_sha256"] == sha
    assert [r["event"] for r in _rows(ch_client, team.org)] == ["define", "define"]

    # The content changes: the hash that was read attaches nothing, the new one does.
    edited = team.remember("recipes/orders")
    assert edited != sha and team.set("recipes/orders", sha).status_code == 409
    rebound = team.set("recipes/orders", edited, source="checks-only", objects=ORDERS[:1])
    assert rebound.status_code == 200 and rebound.json()["changed"], rebound.text

    # A detach names the definition it ends and needs no hash; a second finds nothing.
    detached = team.detach("recipes/orders")
    assert detached.status_code == 200, detached.text
    assert detached.json() == {"changed": True, "item": None}
    assert team.detach("recipes/orders").json() == {"changed": False, "item": None}
    rows = _rows(ch_client, team.org)
    assert [r["event"] for r in rows] == ["define", "define", "define", "remove"]
    assert [r["at"] for r in rows] == sorted({r["at"] for r in rows})
    remove = rows[-1]
    assert remove["definition_id"] == rebound.json()["item"]["definition_id"]
    assert remove["event_id"] != remove["definition_id"]
    assert (remove["target_sha256"], remove["target_version"]) == ("", 0)
    assert (remove["source_name"], remove["objects"]) == ("", "[]")
    assert (remove["actor"], remove["source_class"]) == ("process:lead", "asserted")
    assert (remove["user_id"], remove["session_id"]) == ("-", "-")

    # The audit row of a set holds the target's address and no declared object.
    audit = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'knowledge.schema_checks.set'",
        parameters={"org": team.org},
    ).result_rows
    assert audit and all("recipes/orders" in subject for (subject,) in audit)
    assert not [subject for (subject,) in audit if "total" in subject or "Float64" in subject]


def test_a_document_takes_a_check_and_one_users_document_does_not(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A document of the namespace is a target by the hash knowledge.get serves, stored
    with agent '-' whatever the call carries; a detach after the document is deleted
    still ends the check."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-document")
    team.register("warehouse", ["sales"])
    uri = "handbook/orders.md"
    text = f"Orders are read from sales.orders. Note {uuid.uuid4().hex}."
    team.call("knowledge.add", source_uri=uri, title="Orders", content=text)
    read = team.call("knowledge.get", source_uri=uri)
    target = {"target_kind": "document", "target_key": uri, "agent": AGENT}
    attached = team.set("", read["content_sha256"], **target)
    assert attached.status_code == 200, attached.text
    assert attached.json()["item"]["agent"] == "-"
    [row] = _rows(ch_client, team.org)
    assert (row["target_kind"], row["target_key"], row["agent"]) == ("document", uri, "-")
    assert row["target_sha256"] == read["content_sha256"]

    absent = team.set("", read["content_sha256"], **{**target, "target_key": "handbook/none.md"})
    assert absent.status_code == 404, absent.text

    team.call("knowledge.delete", source_uri=uri)
    gone = team.set("", read["content_sha256"], **target, objects=ORDERS[:1])
    assert gone.status_code == 404, gone.text
    detached = team.refused("knowledge.schema_checks.set", **target, objects=[])
    assert detached.status_code == 200, detached.text
    assert detached.json() == {"changed": True, "item": None}
    assert [r["event"] for r in _rows(ch_client, team.org)] == ["define", "remove"]


@pytest.mark.slow
def test_namespace_erasure_removes_the_rows_and_user_erasure_blanks_the_actor(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A user erasure replaces the user as the principal of the rows they wrote, with
    a subject that has upper-case letters, and leaves the rows and another person's
    name; a namespace erasure deletes the namespace's rows and leaves another
    namespace's."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-erase")
    team.register("warehouse", ["sales"])
    user = f"Ana-{uuid.uuid4().hex[:8]}@Example.com"
    as_user = team.person(user)
    org_admin = mint_test_token(
        org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    kept = _Team(control_plane_url, mint_test_token, ch_client, "", org=team.org)
    kept.register("warehouse", ["sales"])
    assert kept.set("recipes/kept", kept.remember("recipes/kept")).status_code == 200

    mine, theirs = team.remember("recipes/mine"), team.remember("recipes/theirs")
    assert team.set("recipes/mine", mine, as_user).status_code == 200
    assert team.set("recipes/theirs", theirs).status_code == 200
    written = {r["target_key"]: r["actor"] for r in _rows(ch_client, team.org)}
    assert written == {
        "recipes/kept": "process:lead",
        "recipes/mine": f"human:{user.lower()}",
        "recipes/theirs": "process:lead",
    }

    erased = _settled(
        lambda: _post(
            control_plane_url,
            org_admin,
            "erasure.request",
            {
                "org": team.org,
                "scope_type": "user_id",
                "scope_value": user,
                "requester": "ops@example.com",
            },
        )
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    assert {r["target_key"]: r["actor"] for r in _rows(ch_client, team.org)} == {
        **written,
        "recipes/mine": "<erased>",
    }
    # The definition stays in force, and reads as written by an erased principal.
    again = team.set("recipes/mine", mine)
    assert again.status_code == 200, again.text
    assert (again.json()["changed"], again.json()["item"]["defined_by"]) == (False, "<erased>")

    erased = _settled(
        lambda: _post(
            control_plane_url,
            org_admin,
            "erasure.request",
            {
                "org": team.org,
                "scope_type": "namespace",
                "scope_value": team.ns,
                "requester": "ops@example.com",
            },
        )
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    assert [(r["namespace"], r["target_key"]) for r in _rows(ch_client, team.org)] == [
        (kept.ns, "recipes/kept")
    ]


def test_twenty_concurrent_sets_of_one_target_leave_one_definition_in_force(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Twenty sets of one target sent together, ten of each of two declarations: every
    call is answered, the rows are stamped in strictly rising time, no two successive
    rows hold an equal definition, and the newest row is the definition the last
    answer that changed something names. Fails when the namespace's lease does not
    cover the read of the newest row and the write."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-race")
    team.register("warehouse", ["sales", "ops"])
    sha = team.remember("recipes/orders")
    declarations = [ORDERS, RUNS] * 10

    def one(objects: list[dict[str, str]]) -> httpx.Response:
        return _settled(lambda: team.set("recipes/orders", sha, objects=objects))

    with ThreadPoolExecutor(max_workers=20) as pool:
        answers = list(pool.map(one, declarations))
    assert [a.status_code for a in answers] == [200] * 20, [a.text[:200] for a in answers]
    rows = _rows(ch_client, team.org)
    assert rows and {r["event"] for r in rows} == {"define"}
    stamps = [r["at"] for r in rows]
    assert stamps == sorted(set(stamps))
    assert all(a["objects"] != b["objects"] for a, b in zip(rows, rows[1:], strict=False))
    changed = [a.json()["item"] for a in answers if a.json()["changed"]]
    assert sorted(i["definition_id"] for i in changed) == sorted(r["event_id"] for r in rows)
    last = max(changed, key=lambda i: datetime.fromisoformat(i["defined_at"]))
    assert rows[-1]["event_id"] == last["definition_id"]
    # Every answer that changed nothing names a definition that was stored.
    stored = {r["event_id"] for r in rows}
    assert {a.json()["item"]["definition_id"] for a in answers} <= stored


def test_twenty_sets_of_new_targets_at_490_checks_attach_exactly_ten(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Twenty sets of twenty new targets sent together in a namespace that holds 490
    checks: ten attach, ten are refused by the ceiling, and the namespace holds 500.
    Fails when the ceiling is read outside the namespace's lease."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-ceiling")
    team.register("warehouse", ["sales"])
    columns = [
        "org",
        "namespace",
        "target_kind",
        "target_key",
        "at",
        "event",
        "event_id",
        "definition_id",
        "target_sha256",
        "source_name",
        "objects",
        "actor",
        "source_class",
    ]
    seeded = []
    for i in range(MAX_CHECKS - 10):
        event_id = str(uuid.uuid4())
        seeded.append(
            [
                team.org,
                team.ns,
                "memory",
                f"seeded/{i}",
                datetime(2026, 1, 1),
                "define",
                event_id,
                event_id,
                "a" * 64,
                "warehouse",
                "[]",
                "process:lead",
                "asserted",
            ]
        )
    ch_client.insert("loom.knowledge_schema_checks", seeded, column_names=columns)
    hashes = {f"recipes/new-{i}": team.remember(f"recipes/new-{i}") for i in range(20)}

    def one(key: str) -> httpx.Response:
        return _settled(lambda: team.set(key, hashes[key]))

    with ThreadPoolExecutor(max_workers=20) as pool:
        answers = list(pool.map(one, hashes))
    statuses = sorted(a.status_code for a in answers)
    assert statuses == [200] * 10 + [422] * 10, [a.text[:200] for a in answers]
    refusals = {a.json()["detail"]["message"] for a in answers if a.status_code == 422}
    assert refusals == {f"{team.ns} has 500 schema checks; detach one first"}
    attached = ch_client.query(
        "SELECT count() FROM (SELECT argMax(event, (at, event_id)) AS e "
        "FROM loom.knowledge_schema_checks WHERE org = {org:String} "
        "GROUP BY namespace, target_kind, target_key, agent HAVING e = 'define')",
        parameters={"org": team.org},
    ).result_rows[0][0]
    assert attached == MAX_CHECKS
    # Changing an attached check at the ceiling is not counted, and a detach frees a place.
    held = next(a for a in answers if a.status_code == 200).json()["item"]["target_key"]
    changed = _settled(lambda: team.set(held, hashes[held], objects=ORDERS[:1]))
    assert changed.status_code == 200 and changed.json()["changed"], changed.text
    waiting = next(k for k, a in zip(hashes, answers, strict=True) if a.status_code == 422)
    assert _settled(lambda: team.set(waiting, hashes[waiting])).status_code == 422
    assert _settled(lambda: team.detach(held)).status_code == 200
    assert _settled(lambda: team.set(waiting, hashes[waiting])).status_code == 200
