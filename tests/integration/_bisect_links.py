"""`code.bisect_candidates` over the tracker contract database (`_tracker_contract_db.py`)
and the link tables, called in this process.

The public widgets issue 1 blames merged PR 41, which no stored document holds, with a
tracker `caused_by` edge. A code namespace is bound to the public tracker namespace, and
`caused_by` is a `strong` relation, so a person's declared `caused_by` link is strong.
`blame` writes such a link from issue 1 to PR 41, owned by a document of a namespace;
`answer` is the bisect of issue 1 as a caller who reads the code namespace, the tracker
namespace and `pub`, plus `also`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._tracker_contract_db import TrackerContractDb, doc_id

ISSUE = 1
PR = 41
ISSUE_URL = f"https://example.com/issues/{ISSUE}"
PR_URL = f"https://code.example.com/acme/widgets/pull/{PR}"
CODE_NS = "code-widgets"
PERSON = "person:ada"


def _merged_pr(ch_client: Any, db: TrackerContractDb) -> None:
    """PR 41, merged two days before issue 1 was opened, and issue 1's `caused_by` edge
    to it."""
    ref = f"acme/widgets#{PR}"
    now = datetime.now(UTC).replace(microsecond=0)
    merged = now - timedelta(days=2)
    ch_client.insert(
        f"{db.database}.github_prs",
        [
            [
                doc_id("github_pr", ref),
                ref,
                PR,
                PR,
                PR_URL,
                "Change the widget reader",
                0,
                1,
                merged,
                merged,
                merged,
            ]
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
        f"{db.database}.edges",
        [
            [
                "caused_by",
                "github_issue",
                "github_pr",
                doc_id("github_issue", f"acme/widgets#{ISSUE}"),
                doc_id("github_pr", ref),
                now,
            ]
        ],
        column_names=["rel_type", "from_type", "to_type", "from_id", "to_id", "created_at"],
    )


@pytest.fixture
def bisect_world(
    tracker_contract_db: TrackerContractDb, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> TrackerContractDb:
    """The contract database with PR 41 and its edge, the code namespace bound to the
    public tracker namespace, the link tables open and `caused_by` a strong relation."""
    from server.code.app import bisect_causes
    from server.identity.domain import relations
    from server.identity.domain.relations import RelationDef
    from server.knowledge.app import item_links_write
    from server.tracker.app import binding
    from server.tracker.store.source import reset_cache_for_tests

    db = tracker_contract_db
    _merged_pr(ch_client, db)
    reset_cache_for_tests()

    async def opened(*_: Any) -> bool:
        return True

    async def bound(org: str, code_ns: str, **_: Any) -> str:
        return db.public if (org, code_ns) == (db.org, CODE_NS) else ""

    async def registry(org: str, namespace: str) -> Any:
        return relations.index(
            [RelationDef("caused_by", inverse="causes", authority_class="strong")]
        )

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_write, "load_relations", registry)
    monkeypatch.setattr(bisect_causes, "fleet_at_cached", opened)
    monkeypatch.setattr(binding, "authorized_tracker_namespace", bound)
    return db


async def blame(db: TrackerContractDb, namespace: str) -> None:
    """A document in `namespace` that states, as a person, that PR 41 caused issue 1."""
    from server.knowledge.app.item_links_write import assert_links
    from server.knowledge.domain.addresses import canonical
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from tests.integration._mirrored_copy import document

    owner = f"notes/issue-{ISSUE}.md"
    await document(db.org, namespace, owner, "PR 41 broke the widget reader", title="Notes")
    link = LinkAssertion(
        "caused_by",
        canonical(ISSUE_URL),
        canonical(PR_URL),
        Basis.DECLARED,
        Authority.STRONG,
        PERSON,
    )
    writer = Writer(actor="ada@example.com", source_class="user", user_id="ada@example.com")
    await assert_links(
        ItemRef(db.org, namespace, owner, 1), [link], asserters=PERSON, writer=writer
    )


async def answer(db: TrackerContractDb, *also: str) -> dict[str, Any]:
    """The bisect of issue 1, as a viewer of the code namespace, the public tracker
    namespace, `pub` and `also`, without its trace id."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.code.api.models_history import CodeBisectCandidatesInput
    from server.code.app.bisect import handle_code_bisect_candidates
    from server.operations.base import Role

    caller = AuthInfo(
        subject="bo@example.com",
        org=db.org,
        namespaces=(CODE_NS, db.public, "pub", *also),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )
    token = current_auth_var.set(caller)
    try:
        out = await handle_code_bisect_candidates(
            CodeBisectCandidatesInput(org=db.org, namespace=CODE_NS, issue_number=ISSUE)
        )
    finally:
        current_auth_var.reset(token)
    return out.model_dump(mode="json", exclude={"trace_run_id"})
