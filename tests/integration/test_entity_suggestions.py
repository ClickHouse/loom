"""`entity.suggestions` over HTTP on a live store: a namespace admin lists the open
suggestions no decision in force holds, oldest first, with their evidence and the
namespace's open and dropped counts; a page continues after its last pair; a dropped one
lists under `dropped` with its reason; and a role below admin is refused the list. A
decision on one of five open suggestions, after its dry run, leaves four in the list, in
`namespace.worklist` and in its own audit row, and its revoke brings back five. The
out-of-reach cases are in test_cross_principal_leakage.py."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store import item_links
from server.memory.domain.entity_kinds import EntitySpec, pair_ends, record_input
from server.memory.domain.entity_suggest import PairEvidence
from server.memory.domain.worklist import ENTITY_SUGGESTION
from server.memory.store import entity_pairs, entity_records
from tests.integration._eventually import wait_until
from tests.integration._payloads import _post
from tests.integration._resources import unique_org

T0 = datetime(2026, 5, 1, 12, 0)
BILLING = "entity:service/billing"
SERVICE = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}", names=["title"])


def seed_pairs(ch_client: Any, org: str, ns: str, rows: list[dict[str, Any]]) -> None:
    columns = list(rows[0])
    ch_client.insert(
        entity_pairs.TABLE, [[r[c] for c in columns] for r in rows], column_names=columns
    )


def suggestion(
    org: str, ns: str, mention: str, minute: int, *, state: str = "open", reason: str = ""
) -> dict[str, Any]:
    left, right = pair_ends(mention, BILLING)
    return entity_pairs.pair_row(
        org,
        ns,
        PairEvidence("service", left, right, "mention_record", 0.8, ("handle",)),
        co_mentions=2,
        opened_at=T0 + timedelta(minutes=minute),
        version=1,
        actor="process:entity-resolution",
        source_class="derived",
        state=state,
        reason=reason,
    )


def decision(org: str, ns: str, mention: str) -> dict[str, Any]:
    left, right = pair_ends(mention, BILLING)
    return entity_pairs.decision_row(
        org,
        ns,
        kind="service",
        left=left,
        right=right,
        decision_id=str(uuid.uuid4()),
        pair_kind="mention_record",
        decision="same",
        keep=BILLING,
        reason="one service",
        actor="human:ana@example.com",
        source_class="asserted",
        person_keys=[],
        decided_at=T0,
        version=2,
    )


def seed_record(ch_client: Any, org: str, ns: str, *keys: str) -> None:
    """`service` as an entity kind of the namespace, and its live records `keys`
    (`billing` when none is given)."""
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, ns, "entity_type", "service", "accepted", SERVICE.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        entity_records.record_row(
            org,
            ns,
            "service",
            "catalog:inventory/services",
            record_input(org, "service", SERVICE, key=k, names=[k.title()]),
            actor="cli:entity-import",
            source_class="external",
            first_seen=now,
            now=now,
            version=time.time_ns(),
            digest="d",
        )
        for k in keys or ("billing",)
    ]
    ch_client.insert(
        entity_records.TABLE, [list(r.values()) for r in rows], column_names=list(rows[0])
    )


def mention_rows(org: str, ns: str, address: str, owners: Sequence[str]) -> list[dict[str, Any]]:
    """A live `mentions` link from each of `owners`, items of `ns`, to the entity address
    `address`, as the link writer stores it."""
    now = datetime.now(UTC).replace(tzinfo=None)
    writer = Writer(actor="human:ana@example.com", source_class="derived")
    return [
        item_links.link_row(
            ItemRef(org, ns, uri, 1),
            LinkAssertion(
                "mentions", canonical(uri), address, Basis.STATED, Authority.LEAD, STATED_ASSERTER
            ),
            writer,
            asserted_at=now,
            version=time.time_ns(),
        )
        for uri in owners
    ]


def token(mint_test_token: Any, org: str, ns: str, role: str) -> str:
    return str(
        mint_test_token(
            org=org,
            namespaces=[ns],
            roles=[role],
            subject=f"{role}-{ns}@example.com",
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )
    )


def test_an_admin_lists_the_open_suggestions_with_their_evidence(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("entity-sugg"), f"es-{uuid.uuid4().hex[:6]}"
    mentions = [f"entity:service/m{i}" for i in range(3)]
    seed_pairs(
        ch_client,
        org,
        ns,
        [
            suggestion(org, ns, mentions[0], 1),
            suggestion(org, ns, mentions[1], 2),
            suggestion(org, ns, mentions[2], 3),
            decision(org, ns, mentions[2]),
            suggestion(org, ns, "entity:service/gone", 4, state="dropped", reason="over_cap"),
        ],
    )
    admin = token(mint_test_token, org, ns, "admin")
    body = {"org": org, "namespace": ns, "limit": 1}
    first = _post(control_plane_url, admin, "entity.suggestions", body)
    assert first.status_code == 200, first.text
    page = first.json()
    assert (page["open_total"], page["dropped_total"]) == (2, 1)
    [pair] = page["pairs"]
    assert (pair["left"], pair["right"], pair["state"]) == (BILLING, mentions[0], "open")
    assert pair["evidence"] == {"shared_keys": ["handle"], "name_score": 0.8, "co_mentions": 2}
    assert page["next_cursor"]
    rest = _post(
        control_plane_url,
        admin,
        "entity.suggestions",
        {**body, "limit": 10, "cursor": page["next_cursor"]},
    )
    assert rest.status_code == 200, rest.text
    assert [p["right"] for p in rest.json()["pairs"]] == [mentions[1]]
    dropped = _post(
        control_plane_url,
        admin,
        "entity.suggestions",
        {"org": org, "namespace": ns, "state": "dropped"},
    ).json()
    assert [(p["right"], p["dropped_reason"]) for p in dropped["pairs"]] == [
        ("entity:service/gone", "over_cap")
    ]


def test_a_role_below_admin_is_refused_the_list(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("entity-sugg-role"), f"es-{uuid.uuid4().hex[:6]}"
    for role in ("viewer", "writer"):
        r = _post(
            control_plane_url,
            token(mint_test_token, org, ns, role),
            "entity.suggestions",
            {"org": org, "namespace": ns},
        )
        assert r.status_code == 403, r.text


def test_a_decision_settles_one_suggestion_in_the_list_and_the_worklist_and_its_revoke_reopens_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("entity-sugg-decide"), f"es-{uuid.uuid4().hex[:6]}"
    mentions = [f"entity:service/m{i}" for i in range(5)]
    seed_record(ch_client, org, ns)
    seed_pairs(ch_client, org, ns, [suggestion(org, ns, m, i) for i, m in enumerate(mentions)])
    admin = token(mint_test_token, org, ns, "admin")
    scope = {"org": org, "namespace": ns}

    def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = _post(control_plane_url, admin, op, {**scope, **body})
        assert r.status_code == 200, r.text
        return dict(r.json())

    def counts() -> tuple[int, int, int | None]:
        listed = call("entity.suggestions", {"limit": 1})["open_total"]
        waiting = call("namespace.worklist", {"kinds": [ENTITY_SUGGESTION]})
        [kind] = [k for k in waiting["kinds"] if k["kind"] == ENTITY_SUGGESTION]
        [entry] = [e for e in waiting["entries"] if e["kind"] == ENTITY_SUGGESTION] or [{}]
        return listed, kind["open_total"], entry.get("open_count")

    assert counts() == (5, 5, 5)
    pair = {"entity": mentions[0], "other": BILLING}
    preview = call("entity.decide", {"decision": "same", **pair})
    assert (preview["applied"], preview["re_resolved_total"]) == (False, 0), preview
    assert counts() == (5, 5, 5)
    made = call("entity.decide", {"decision": "same", **pair, "dry_run": False, "reason": "one"})
    assert made["applied"] and made["decision_id"], made
    assert made["address_decision"]["keep"] == BILLING
    assert counts() == (4, 4, 4)
    audited = wait_until(
        lambda: ch_client.query(
            "SELECT count() FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'entity.decide'",
            parameters={"org": org, "ns": ns},
        ).result_rows[0][0],
        description="the decision's audit row",
    )
    assert audited == 1
    revoked = call(
        "entity.decide",
        {
            "decision": "revoke",
            "decision_id": made["decision_id"],
            "dry_run": False,
            "reason": "two",
        },
    )
    assert revoked["applied"], revoked
    assert counts() == (5, 5, 5)
