"""A source's readiness and features on ClickHouse: two sources whose `core_incidents`
differ only by the root-cause columns, one with zero vectors in its `embedding` columns and
one with real ones. The incident's root cause is served where the columns are and named
not provided where they are not; the vector feature is advertised only where a sampled row
holds a real vector; `tracker.contract` with a source answers the readiness
`tracker.source.check` answers."""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration._resources import ch_target, unique_org

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs(
        "creates ClickHouse users or settings profiles; chDB runs every statement as its one user"
    ),
]

INCIDENTS_REPO = "acme/incidents"
_CAUSE = {
    "root_cause_confidence": "String",
    "caused_by_prs": "Array(String)",
    "fix_prs": "Array(String)",
    "root_cause_notes": "String",
}


def _ch_type(kind: str) -> str:
    return {
        "UInt": "UInt64",
        "DateTime": "DateTime64(3)",
        "Array(Float)": "Array(Float32)",
    }.get(kind, kind)


def _create(ch_client: Any, database: str, table: str, fields: dict[str, str]) -> None:
    columns = {
        **{name: _ch_type(kind) for name, kind in fields.items()},
        "version": "UInt64 DEFAULT 1",
    }
    ddl = ", ".join(f"`{name}` {kind}" for name, kind in columns.items())
    key = "(from_id, to_id, rel_type)" if table == "edges" else "source_id"
    ch_client.command(
        f"CREATE TABLE {database}.{table} ({ddl}) ENGINE=ReplacingMergeTree(version) ORDER BY {key}"
    )


def _seed(ch_client: Any, database: str, *, cause: bool, vectors: list[float]) -> None:
    """The required tables, `embedding` on issues and PRs, and `core_incidents` with the
    root-cause columns or without them; one issue, one PR and one incident."""
    from server.tracker.domain.contract import FEATURES, OPTIONAL, REQUIRED

    vector = FEATURES["vector"]
    for table, fields in REQUIRED.items():
        _create(ch_client, database, table, {**fields, **vector.get(table, {})})
    _create(
        ch_client,
        database,
        "core_incidents",
        {**OPTIONAL["core_incidents"], **(_CAUSE if cause else {})},
    )
    now = datetime.now(UTC)
    for table, source_id, number in (
        ("github_issues", "acme/widgets#11", 11),
        ("github_prs", "acme/widgets#21", 21),
    ):
        ch_client.insert(
            f"{database}.{table}",
            [[uuid.uuid4(), source_id, number, "Reader cache crash", now, vectors]],
            column_names=["id", "source_id", "number", "title", "created_at", "embedding"],
        )
    row = {
        "id": uuid.uuid4(),
        "source_id": f"{INCIDENTS_REPO}#4711",
        "title": "Reader cache crash",
        "primary_component": "Formats",
        "created_at": now,
    }
    if cause:
        row |= {
            "root_cause_confidence": "high",
            "caused_by_prs": ["acme/widgets#19"],
            "fix_prs": ["acme/widgets#21"],
            "root_cause_notes": "A reader cache entry outlived its buffer.",
        }
    ch_client.insert(f"{database}.core_incidents", [list(row.values())], column_names=list(row))


@pytest.fixture
async def tracker_contract_db(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """Two sources on databases of their own, read by one read-only user; each source has
    a public namespace and a restricted one."""
    from server.auth.context import current_auth, set_current_auth
    from server.boot import _register_tracker_namespaces_once
    from server.core.ch import get_client, set_query_tag
    from server.settings import settings
    from server.tracker.store.source import contract_reports, qa_intel

    ch = get_client()
    await ch.connect()
    set_query_tag("test.tracker_contract_health")
    suffix = uuid.uuid4().hex[:12]
    user, password = f"tracker_health_{suffix}", secrets.token_hex(24)
    org = unique_org("tracker-health")
    sources = {
        f"cause{suffix}": {"cause": True, "vectors": [0.25, -0.5, 1.0]},
        f"plain{suffix}": {"cause": False, "vectors": [0.0, 0.0, 0.0]},
    }
    old_auth = current_auth()
    contract_reports.reset_for_tests()
    try:
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        for name, shape in sources.items():
            ch_client.command(f"CREATE DATABASE {name}")
            _seed(ch_client, name, cause=shape["cause"], vectors=shape["vectors"])
            ch_client.command(f"GRANT SELECT ON {name}.* TO {user}")
        target = ch_target()
        monkeypatch.setattr(settings, "tracker_org", org)
        monkeypatch.setattr(settings, "tracker_live_serve", True)
        monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
        monkeypatch.setattr(
            settings, "tracker_restricted_repos_json", json.dumps({"incident": INCIDENTS_REPO})
        )
        endpoint = {k: target[k] for k in ("host", "port", "secure")}
        monkeypatch.setattr(
            settings,
            "tracker_sources_json",
            json.dumps(
                {
                    "sources": {name: {**endpoint, "database": name} for name in sources},
                    "namespaces": {
                        f"tracker-{name}-{kind}": {
                            "source": name,
                            "repos": ["acme/widgets"],
                            "restricted": kind == "private",
                        }
                        for name in sources
                        for kind in ("public", "private")
                    },
                }
            ),
        )
        monkeypatch.setattr(
            settings,
            "tracker_credentials_json",
            json.dumps({name: {"user": user, "password": password} for name in sources}),
        )
        assert not await _register_tracker_namespaces_once(ch)
        yield {"org": org, "sources": list(sources)}
    finally:
        set_current_auth(old_auth)
        contract_reports.reset_for_tests()
        await qa_intel.close()
        await ch.disconnect()
        ch_client.command(f"DROP USER IF EXISTS {user}")
        for name in sources:
            ch_client.command(f"DROP DATABASE IF EXISTS {name}")


def _viewer(org: str, namespaces: list[str]) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="tracker-reader",
            org=org,
            namespaces=tuple(namespaces),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )


async def _incident(org: str, namespace: str) -> dict[str, Any]:
    from server.tracker.api.models import TrackerAnswerInput
    from server.tracker.app.handlers import handle_tracker_answer

    out = await handle_tracker_answer(
        TrackerAnswerInput(org=org, namespace=namespace, question="what caused incident #4711")
    )
    return {
        "section": next(s for s in out.sections if s["template"] == "incident_context"),
        "lines": out.lines,
    }


async def test_the_root_cause_is_served_where_the_source_has_its_columns(
    tracker_contract_db: dict[str, Any],
) -> None:
    """The cause columns under the source's own names are served through the built-in
    aliases; without them the incident is served and its root cause named not provided."""
    org, (cause, plain) = tracker_contract_db["org"], tracker_contract_db["sources"]
    _viewer(org, [f"tracker-{name}-private" for name in (cause, plain)])

    served = await _incident(org, f"tracker-{cause}-private")
    assert served["section"]["status"] == "served"
    assert served["section"]["rows"]["rca"]["confidence"] == "high"
    assert served["section"]["rows"]["rca"]["fix_prs"] == ["acme/widgets#21"]
    assert "rca" not in served["section"].get("parts_not_provided", {})

    partial = await _incident(org, f"tracker-{plain}-private")
    assert partial["section"]["status"] == "served"
    assert partial["section"]["rows"]["doc"]["source_id"] == f"{INCIDENTS_REPO}#4711"
    assert "rca" not in partial["section"]["rows"]
    assert partial["section"]["parts_not_provided"]["rca"] == [
        "core_incidents.rca_confidence",
        "core_incidents.rca_caused_by_prs",
        "core_incidents.rca_fix_prs",
    ]
    assert any("rca not provided" in line for line in partial["lines"])


async def test_readiness_and_features_follow_the_sampled_data(
    tracker_contract_db: dict[str, Any],
) -> None:
    """`tracker.source.check` advertises the vector feature only where a sampled row
    holds a real vector, and `tracker.contract` with the source answers its readiness."""
    from server.tracker.api.models import TrackerContractInput, TrackerSourceCheckInput
    from server.tracker.app.sources import handle_tracker_contract, handle_tracker_source_check

    org, (cause, plain) = tracker_contract_db["org"], tracker_contract_db["sources"]
    _viewer(org, [f"tracker-{name}-public" for name in (cause, plain)])
    expected = {
        cause: ("real", True),
        plain: ("zero", False),
    }
    for name, (sample, advertised) in expected.items():
        check = await handle_tracker_source_check(TrackerSourceCheckInput(org=org, name=name))
        assert check.reachable, check.contract
        assert check.contract["features"]["vector"] is advertised
        assert check.contract["feature_samples"]["vector"] == {
            "github_issues": sample,
            "github_prs": sample,
        }
        readiness = {r.template: r for r in check.readiness}
        assert readiness["incident_context"].status == "ready"
        assert all(r.status != "unchecked" for r in check.readiness)

        contract = await handle_tracker_contract(TrackerContractInput(org=org, source=name))
        assert [r.model_dump() for r in contract.readiness] == [
            r.model_dump() for r in check.readiness
        ]
