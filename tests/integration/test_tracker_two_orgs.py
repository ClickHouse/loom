"""Two orgs each read their own tracker source under one name: org A's from the operator's
configuration, org B's registered with `tracker.source.add`. Each reads its own database
through its own credential and lists its own source, and a namespace of the other org
answers as one nobody configured."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._resources import ch_target, unique_org
from tests.integration._tracker_contract_db import TrackerContractDb, _create, _fill, doc_id

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

# A public widgets issue only org B's database holds
ONLY_IN_B = 77


def _add_issue(ch_client: Any, database: str, number: int) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    sid = f"acme/widgets#{number}"
    ch_client.insert(
        f"{database}.github_issues",
        [
            [
                doc_id("github_issue", sid),
                sid,
                number,
                "https://example.com/issues/77",
                "B",
                "",
                0,
                now,
                now,
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "url",
            "title",
            "body",
            "is_private",
            "created_at",
            "updated_at",
        ],
    )


@pytest.fixture
async def second_org(tracker_contract_db: TrackerContractDb, ch_client: Any) -> Any:
    """Org B registers, under the name of org A's source, a database of its own that holds
    one more public issue, read through a user of its own."""
    from server.auth.context import set_current_auth
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_add

    db = tracker_contract_db
    org = unique_org("tracker-two")
    database, user = f"{db.database}_b", f"{db.user}_b"
    password = secrets.token_hex(24)
    namespace = f"{db.public}-b"
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        _create(ch_client, database)
        _fill(ch_client, database)
        _add_issue(ch_client, database, ONLY_IN_B)
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
        target = ch_target()
        set_current_auth(None)  # auth off: the dev posture
        await handle_tracker_source_add(
            TrackerSourceAddInput(
                org=org,
                name=db.source,
                host=target["host"],
                port=int(target["port"]),
                secure=bool(target["secure"]),
                database=database,
                user=user,
                password=password,
                namespaces=[
                    TrackerSourceNamespaceSpec(namespace=namespace, repos=["acme/widgets"])
                ],
            )
        )
        yield db, org, namespace, user
    finally:
        await registry_sources.deactivate_source(org, db.source)
        ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database}")


async def test_each_org_reads_its_own_database_through_its_own_credential(
    second_org: Any, ch_client: Any
) -> None:
    from server.tracker.domain import sources
    from server.tracker.store.source import TrackerSource

    db, org, namespace, user = second_org
    assert sources.key_for(org, db.source) == sources.registry_key(org, db.source)
    assert sources.key_for(db.org, db.source) == db.source
    theirs = await TrackerSource(org, namespace).items_by_number(org, namespace, [1, ONLY_IN_B])
    mine = await TrackerSource(db.org, db.public).items_by_number(db.org, db.public, [1, ONLY_IN_B])
    assert {r["number"] for r in theirs.values()} == {1, ONLY_IN_B}
    assert {r["number"] for r in mine.values()} == {1}
    # org B's reads ran under its own user and its own client name
    ch_client.command("SYSTEM FLUSH LOGS")
    agent = f"loom-tracker-live-{org}.{db.source} "
    users = ch_client.query(
        "SELECT DISTINCT user FROM system.query_log "
        "WHERE startsWith(http_user_agent, {agent:String}) AND type = 'QueryFinish'",
        parameters={"agent": agent},
    ).result_rows
    assert users == [(user,)]


async def test_each_org_lists_only_its_own_source(second_org: Any) -> None:
    from server.tracker.api.models import TrackerSourceListInput
    from server.tracker.app.sources import handle_tracker_source_list

    db, org, namespace, _ = second_org
    theirs = await handle_tracker_source_list(TrackerSourceListInput(org=org))
    mine = await handle_tracker_source_list(TrackerSourceListInput(org=db.org))
    assert [(s["name"], s["origin"], s["database"]) for s in theirs.sources] == [
        (db.source, "registry", f"{db.database}_b")
    ]
    assert [n["namespace"] for n in theirs.sources[0]["namespaces"]] == [namespace]
    assert [(s["name"], s["origin"], s["database"]) for s in mine.sources] == [
        (db.source, "config", db.database)
    ]
    assert namespace not in str(mine.model_dump())


async def test_another_orgs_namespace_answers_as_one_nobody_configured(second_org: Any) -> None:
    from server.core.errors import LoomServerError
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    db, _, namespace, _ = second_org

    async def answer(ns: str) -> tuple[str, ...]:
        try:
            out = await handlers.handle_tracker_item(
                TrackerItemInput(org=db.org, namespace=ns, numbers=[ONLY_IN_B])
            )
        except LoomServerError as e:
            detail = e.to_detail()
            return ("refused", detail["code"], detail["message"].replace(ns, "NS"))
        return ("answered", out.model_dump_json().replace(ns, "NS"))

    assert await answer(namespace) == await answer("tracker-nobody-configured")
