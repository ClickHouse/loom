"""The assistant reads links through its fetch tool, against a live server whose
assistant answers with a real model, and its ClickHouse. A bot whose roles name `pub` and
`restricted`, acting for a person granted `pub` alone, asks which changes reference an
issue, directly or through another change. The answer cites the change and its two
backports in `pub`. Neither the answer, its citations, its completion nor the read
receipts of its run name the backport in `restricted`, which a reader of both namespaces
reads in the same graph, or the item the issue links to by a lead.

Skips without LOOM_BASE_URL and LOOM_CH_HOST, where the server does not trust `gateway`
to act for a person (LOOM_TRUSTED_CALLERS), and where its assistant is not configured or
answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.knowledge.domain.item_links import Authority
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._links import LinkOrg, hops
from tests.integration._resources import past_rate_limit_sync

pytestmark = [pytest.mark.provider, pytest.mark.usefixtures("ch_target_required")]

ISSUE, FIX = "kb://issues/101.md", "kb://changes/7.md"
BACKPORTS = ("kb://changes/8.md", "kb://changes/9.md")
# A backport in the namespace the person does not read, and an item linked by a lead.
ELSEWHERE, LEAD = "kb://changes/10.md", "kb://notes/maybe-related.md"
# The model the offline provider answers as (server/assistant/app/service.py).
OFFLINE_MODEL = "fake-echo-1"
# Longer than the longest an answer may run (`assistant_answer_ttl_s`, at most 3600 s):
# the assistant refuses a token that would expire before its answer could.
TOKEN_TTL_S = 2 * 3600
QUESTION = (
    f"Which changes reference the issue {ISSUE}, directly or through another change? "
    "Read the issue with its links two hops deep, read each change the links reach, and "
    "cite every one."
)


def _receipts(ch: Any, org: str, run_id: str) -> list[tuple[str, str]]:
    """The (namespace, item key) of each read receipt of the answer's run, in either
    receipt table."""
    rows = ch.query(
        " UNION ALL ".join(
            f"SELECT namespace, item_key FROM {table} WHERE org = {{org:String}}"
            " AND run_id = {run:String}"
            for table in ("loom.read_receipts", "loom.read_receipts_private")
        ),
        parameters={"org": org, "run": run_id},
    ).result_rows
    return [(str(r[0]), str(r[1])) for r in rows]


def test_an_answer_acting_for_a_person_reads_links_and_names_nothing_they_cannot_read(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    o = LinkOrg(control_plane_url, mint_test_token, ch_client, "asst-links")
    o.docs(o.pub, [ISSUE, FIX, *BACKPORTS, LEAD])
    o.docs(o.restricted, [ELSEWHERE])
    o.links(o.pub, [(FIX, ISSUE), *((b, FIX) for b in BACKPORTS)])
    o.link(o.restricted, ELSEWHERE, FIX)
    o.link(o.pub, ISSUE, LEAD, authority=Authority.LEAD)

    person = f"p-{uuid.uuid4().hex[:6]}@example.com"
    bot = mint_token(
        subject="gateway",
        org=o.org,
        namespaces=[o.pub, o.restricted],
        roles=[],
        ns_roles={o.pub: "viewer", o.restricted: "viewer"},
        ttl_seconds=TOKEN_TTL_S,
        bot_flags={"acting_for": "strict"},
    )
    acting = {"Authorization": f"Bearer {bot}", "X-Loom-On-Behalf-Of": person}
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        if c.get("/v1/whoami", headers=acting).json().get("effective_subject") != person:
            pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    admin = o.mint(org=o.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    granted = o.post(admin, "grants.create", namespace=o.pub, subject=person, role="viewer")
    assert granted.status_code == 200, granted.text[:400]
    acl_change_adopted()

    # The control: a reader of both namespaces reads the backport in `restricted` in the
    # same graph.
    assert ELSEWHERE in hops(o.get(o.reader(o.pub, o.restricted), ISSUE, depth=2)["graph"])

    asked = past_rate_limit_sync(
        lambda: httpx.post(
            f"{control_plane_url}/v1/assistant.ask",
            json={"org": o.org, "namespace": o.pub, "question": QUESTION},
            headers=acting,
            timeout=600.0,
        )
    )
    if asked.status_code == 503 and asked.json()["detail"]["code"] == "ASSISTANT_UNAVAILABLE":
        pytest.skip("the server's assistant is not configured")
    assert asked.status_code == 200, asked.text[:400]
    answer = asked.json()
    if answer["model"] == OFFLINE_MODEL:
        pytest.skip("the server's assistant answers with its offline provider")

    for unread in (ELSEWHERE, o.restricted, LEAD):
        assert unread not in asked.text, unread
    cited = {c["ref"] for c in answer["citations"] if c["kind"] == "doc"}
    assert {FIX, *BACKPORTS} <= cited, answer["citations"]

    receipts = wait_until(
        lambda: _receipts(ch_client, o.org, answer["run_id"]),
        max_wait=30,
        description="the read receipts of the answer's run",
    )
    assert (o.pub, ISSUE) in receipts, receipts
    assert [r for r in receipts if r[0] == o.restricted or r[1] in (ELSEWHERE, LEAD)] == []
