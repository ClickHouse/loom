"""A tracker database on the test ClickHouse that meets the record contract, read
through a read-only user by four tracker namespaces of one source:

- `widgets` (restricted): repositories `acme/widgets`, containers `acme/widgets` and
  `acme/incidents`;
- `billing` (restricted): repositories `acme/billing`, containers `acme/billing` and
  `acme/cases`, the audience value `billing`;
- `none` (restricted): no audience;
- `public` (standard): repositories `acme/widgets`.

Each repository has a public and a private issue; `core_incidents` holds an incident in
`acme/incidents`, `support_cases` (with an `audience` column) a case in `acme/cases`, the
instances table (with one too) an instance of the `billing` audience. A `caused_by` edge
runs from the private widgets issue to the billing case, and a `fixes` edge from the
public billing PR to the private billing issue. Two pairs of private rows share a number
across the repositories, each joined by an edge from its billing row: issue 8, a
`duplicate_of` edge between the two issues, and 9, a `fixes` edge from the billing PR to
the widgets issue. The private widgets issue 8 blames the private billing PR 9 with a
`caused_by` edge.

Item ids: the public widgets issue 11 moved from `acme/gadgets#4` (`item_aliases`, beside
eight older moves from `acme/archive#1` to `#8`, and a blank ref and its own listed later),
and widgets issue 1 names it by that earlier id in a `caused_by` edge and by the eighth
newest, `acme/archive#7`, in a `related_to` edge. Widgets issue 1 moved from billing issue
21, which a row holds now, and billing issue 21 names issue 11 in a `duplicate_of` edge.
Widgets issue 1 and then the private billing issue 8 moved from `acme/gadgets#5`, which no
row holds, and billing issue 8 names widgets issue 12 under its private id there in a
`caused_by` edge. The widgets issue 12 was private and is public now: a `caused_by` edge to issue 1 under its
private id, a `duplicate_of` edge to issue 11 under its public one, and a `related_to` edge
to issue 11 under each. Issue 1 also names a PR the source does not hold, so a sample of
the edges finds three dangling: that one, and the two edges under issue 12's private id."""

from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import ch_target, unique_org

INCIDENTS, CASES = "acme/incidents", "acme/cases"
MOVED, MOVED_FROM, VISIBLE = "acme/widgets#11", "acme/gadgets#4", "acme/widgets#12"
REUSED, SHARED_FROM = "acme/billing#21", "acme/gadgets#5"
_TYPES = {
    "String": "String",
    "UInt": "UInt64",
    "Float": "Float64",
    "DateTime": "DateTime64(3)",
    "UUID": "UUID",
    "Array(String)": "Array(String)",
    "Array(Float)": "Array(Float32)",
}


@dataclass
class TrackerContractDb:
    org: str
    source: str
    database: str
    user: str
    password: str
    widgets: str
    billing: str
    none: str
    public: str

    def namespaces(self) -> dict[str, dict[str, Any]]:
        """The four namespaces' entries."""
        return {
            self.widgets: {
                "repos": ["acme/widgets"],
                "restricted": True,
                "audience": {"containers": ["acme/widgets", INCIDENTS]},
            },
            self.billing: {
                "repos": ["acme/billing"],
                "restricted": True,
                "audience": {"containers": ["acme/billing", CASES], "values": ["billing"]},
            },
            self.none: {"repos": ["acme/widgets", "acme/billing"], "restricted": True},
            self.public: {"repos": ["acme/widgets"]},
        }


def doc_id(kind: str, source_id: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"{kind}:{source_id}")


def _create(ch_client: Any, database: str) -> None:
    from server.tracker.domain.columns import COLUMNS_READ, INSTANCES
    from server.tracker.domain.contract import FEATURES, OPTIONAL, REQUIRED

    tables: dict[str, dict[str, str]] = {t: dict(cols) for t, cols in REQUIRED.items()}
    for feature in FEATURES.values():
        for table, cols in feature.items():
            tables[table].update(cols)
    for table in ("core_incidents", "support_cases", "slack_incidents", INSTANCES):
        tables[table] = dict(COLUMNS_READ[table])
    tables["item_aliases"] = dict(OPTIONAL["item_aliases"])
    # the item tables also hold every column a reader reads outside the contract
    for table in ("github_issues", "github_prs"):
        tables[table] = {**COLUMNS_READ[table], **tables[table]}
    for table, cols in tables.items():
        ddl = ", ".join(f"`{name}` {_TYPES[kind]}" for name, kind in cols.items())
        # a key that tells rows apart: under one shared key, FINAL keeps one row
        key = next((k for k in ("source_id", "instance_id") if k in cols), "tuple()")
        if table == "edges":
            key = "(from_id, to_id, rel_type)"
        if table == "item_aliases":
            key = "(source_id, earlier_source_id)"
        ch_client.command(
            f"CREATE TABLE {database}.{table} ({ddl}, `version` UInt64 DEFAULT 1) "
            f"ENGINE = ReplacingMergeTree(version) ORDER BY {key}"
        )


def _fill(ch_client: Any, database: str) -> None:
    from server.tracker.domain.columns import INSTANCES

    now = datetime.now(UTC)
    issues = [
        ("acme/widgets#1", 1, "Widget crash", 0),
        ("acme/widgets#2", 2, "Widget private canary", 1),
        ("acme/billing#21", 21, "Billing crash", 0),
        ("acme/billing#22", 22, "Billing private canary", 1),
        ("acme/widgets#8", 8, "Widget private duplicate", 1),
        ("acme/billing#8", 8, "Billing private duplicate", 1),
        ("acme/widgets#9", 9, "Widget private fix target", 1),
        (MOVED, 11, "Widget moved issue", 0),
        (VISIBLE, 12, "Widget issue made public", 0),
    ]
    ch_client.insert(
        f"{database}.github_issues",
        [
            [
                doc_id("github_issue_private" if private else "github_issue", sid),
                sid,
                number,
                f"https://example.com/issues/{number}",
                title,
                "outage in the widget reader",
                private,
                now,
                now,
            ]
            for sid, number, title, private in issues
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
    prs = [("github_pr", "acme/billing#31", 31, 0), ("github_pr_private", "acme/billing#9", 9, 1)]
    ch_client.insert(
        f"{database}.github_prs",
        [
            [
                doc_id(kind, sid),
                sid,
                number,
                number,
                f"https://example.com/pulls/{number}",
                f"Fix pull request {number}",
                private,
                1,
                now,
                now,
                now,
            ]
            for kind, sid, number, private in prs
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "pr_number",
            "url",
            "title",
            "is_private",
            "is_merged",
            "created_at",
            "updated_at",
            "closed_at",
        ],
    )
    ch_client.insert(
        f"{database}.core_incidents",
        [
            [
                doc_id("core_incident", f"{INCIDENTS}#7"),
                f"{INCIDENTS}#7",
                "Reader outage",
                "Widgets",
                now,
            ]
        ],
        column_names=["id", "source_id", "title", "primary_component", "created_at"],
    )
    ch_client.insert(
        f"{database}.support_cases",
        [
            [
                doc_id("support_case", f"{CASES}#5"),
                f"{CASES}#5",
                "Billing outage",
                "Billing",
                "Example Corp",
                "billing",
                now,
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "title",
            "primary_component",
            "org_name",
            "audience",
            "created_at",
        ],
    )
    ch_client.insert(
        f"{database}.{INSTANCES}",
        [[1, "26.3", "Example Corp", "billing"]],
        column_names=["instance_id", "clickhouse_version", "org_name", "audience"],
    )
    # the older moves sort first by key: a read that kept any eight would miss the last; the
    # blank ref and the item's own, listed last, are left out before the eight are kept
    older = [[MOVED, f"acme/archive#{n}", now - timedelta(days=n)] for n in range(1, 9)]
    later = now + timedelta(minutes=1)
    ch_client.insert(
        f"{database}.item_aliases",
        [
            *older,
            [MOVED, MOVED_FROM, now],
            [MOVED, "", later],
            [MOVED, MOVED, later],
            ["acme/widgets#1", REUSED, now],
            # two items moved from one ref, the later is its mover
            ["acme/widgets#1", SHARED_FROM, now - timedelta(days=2)],
            ["acme/billing#8", SHARED_FROM, now - timedelta(days=1)],
        ],
        column_names=["source_id", "earlier_source_id", "moved_at"],
    )
    ch_client.insert(
        f"{database}.edges",
        [
            [
                "caused_by",
                "github_issue_private",
                "support_case",
                doc_id("github_issue_private", "acme/widgets#2"),
                doc_id("support_case", f"{CASES}#5"),
                now,
            ],
            [
                "fixes",
                "github_pr",
                "github_issue_private",
                doc_id("github_pr", "acme/billing#31"),
                doc_id("github_issue_private", "acme/billing#22"),
                now,
            ],
            [
                "duplicate_of",
                "github_issue_private",
                "github_issue_private",
                doc_id("github_issue_private", "acme/billing#8"),
                doc_id("github_issue_private", "acme/widgets#8"),
                now,
            ],
            [
                "fixes",
                "github_pr_private",
                "github_issue_private",
                doc_id("github_pr_private", "acme/billing#9"),
                doc_id("github_issue_private", "acme/widgets#9"),
                now,
            ],
            [
                "caused_by",
                "github_issue_private",
                "github_pr_private",
                doc_id("github_issue_private", "acme/widgets#8"),
                doc_id("github_pr_private", "acme/billing#9"),
                now,
            ],
            [
                "caused_by",
                "github_issue",
                "github_issue",
                doc_id("github_issue", "acme/widgets#1"),
                doc_id("github_issue", MOVED_FROM),
                now,
            ],
            [
                "caused_by",
                "github_issue_private",
                "github_issue",
                doc_id("github_issue_private", VISIBLE),
                doc_id("github_issue", "acme/widgets#1"),
                now,
            ],
            [
                "duplicate_of",
                "github_issue",
                "github_issue",
                doc_id("github_issue", VISIBLE),
                doc_id("github_issue", MOVED),
                now,
            ],
            *(
                [
                    "related_to",
                    kind,
                    "github_issue",
                    doc_id(kind, VISIBLE),
                    doc_id("github_issue", MOVED),
                    now,
                ]
                for kind in ("github_issue_private", "github_issue")
            ),
            [
                "caused_by",
                "github_issue",
                "github_pr",
                doc_id("github_issue", "acme/widgets#1"),
                doc_id("github_pr", "acme/widgets#404"),
                now,
            ],
            [
                "related_to",
                "github_issue",
                "github_issue",
                doc_id("github_issue", "acme/widgets#1"),
                doc_id("github_issue", "acme/archive#7"),
                now,
            ],
            [
                "duplicate_of",
                "github_issue",
                "github_issue",
                doc_id("github_issue", REUSED),
                doc_id("github_issue", MOVED),
                now,
            ],
            [
                "caused_by",
                "github_issue_private",
                "github_issue",
                doc_id("github_issue_private", SHARED_FROM),
                doc_id("github_issue", VISIBLE),
                now,
            ],
        ],
        column_names=["rel_type", "from_type", "to_type", "from_id", "to_id", "created_at"],
    )


@pytest.fixture
async def tracker_contract_db(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.auth.context import current_auth, set_current_auth
    from server.boot import _register_tracker_namespaces_once
    from server.core.ch import get_client, set_query_tag
    from server.settings import settings
    from server.tracker.domain import sources as tracker_sources
    from server.tracker.store.source import contract_reports, qa_intel, reset_cache_for_tests

    ch = get_client()
    await ch.connect()
    set_query_tag("test.tracker_contract_db")
    suffix = uuid.uuid4().hex[:12]
    database, user = f"tracker_audience_{suffix}", f"tracker_audience_{suffix}"
    password = secrets.token_hex(24)
    db = TrackerContractDb(
        org=unique_org("tracker-audience"),
        source=f"aud{suffix}",
        database=database,
        user=user,
        password=password,
        widgets=f"tracker-{suffix}-widgets",
        billing=f"tracker-{suffix}-billing",
        none=f"tracker-{suffix}-none",
        public=f"tracker-{suffix}-public",
    )
    old_auth = current_auth()
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        _create(ch_client, database)
        _fill(ch_client, database)
        ch_client.command(
            f"CREATE USER {user} IDENTIFIED BY {{password:String}} SETTINGS readonly=2",
            parameters={"password": password},
        )
        ch_client.command(f"GRANT SELECT ON {database}.* TO {user}")
        target = ch_target()
        monkeypatch.setattr(settings, "tracker_org", db.org)
        monkeypatch.setattr(settings, "tracker_live_serve", True)
        monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
        monkeypatch.setattr(settings, "tracker_self_service_allow_private_hosts", True)
        monkeypatch.setattr(
            settings,
            "tracker_restricted_repos_json",
            json.dumps({"incident": INCIDENTS, "escalation": CASES}),
        )
        endpoint = {
            "host": target["host"],
            "port": target["port"],
            "secure": target["secure"],
            "database": database,
        }
        monkeypatch.setattr(
            settings,
            "tracker_sources_json",
            json.dumps(
                {
                    "sources": {db.source: endpoint},
                    "namespaces": {
                        ns: {"source": db.source, **spec} for ns, spec in db.namespaces().items()
                    },
                }
            ),
        )
        monkeypatch.setattr(
            settings,
            "tracker_credentials_json",
            json.dumps({db.source: {"user": user, "password": password}}),
        )
        tracker_sources.reset_warnings_for_tests()
        reset_cache_for_tests()
        assert not await _register_tracker_namespaces_once(ch)
        yield db
    finally:
        set_current_auth(old_auth)
        reset_cache_for_tests()
        contract_reports.reset_for_tests()
        await qa_intel.close()
        await ch.disconnect()
        ch_client.command(f"DROP USER IF EXISTS {user}")
        ch_client.command(f"DROP DATABASE IF EXISTS {database}")
