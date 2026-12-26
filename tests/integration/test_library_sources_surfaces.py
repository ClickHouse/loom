"""The controls of a source's details in Library → Sources against a running server: each
sends the body the dashboard builds, and the answer is the one the same call gets
elsewhere.

Explain access posts `{consumer, org, namespace, item, principal}` (`explainAccess`,
frontend/src/api/knowledgeSources.ts) and shows only `reads` and `codes` of the answer, the
same as over MCP. The item is `leak_probe`'s mirrored copy, whose list names only `READER`.
Skips on a server without sign-in and runs in CI's auth-on step.

Unresolved references posts `{consumer, org, namespace, unresolved: true}`
(`listKnowledgeSources`), and `loom knowledge source list --unresolved` prints the same
counts and every sample of that answer, over the linked corpus
(tests/fixtures/linked_corpus.py) after the link target check pass ran in this process.
Skips without LOOM_BASE_URL or LOOM_CH_HOST."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from server.cli import app as cli_app
from server.knowledge.app import link_checks
from tests.fixtures import linked_corpus as corpus
from tests.integration._in_process import stores
from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration.fixtures.access import READER, Principal, Probe
from tests.integration.test_access_explain import ADMIN, _body, _http, _mcp
from tests.integration.test_access_explain import probe as probe  # the fixture
from tests.integration.test_link_target_checks import _declare, _scoped
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture
from tests.integration.test_unresolved_report import AN_HOUR_AGO_NS

# What the dashboard adds to every body it posts: the transport reads it, and no answer
# names it as ignored.
DASHBOARD = {"consumer": "loom-ui"}


def test_explain_access_answers_the_same_codes_to_the_dashboard_call_and_loom_op(
    probe: Probe,
) -> None:
    """Fails when the dashboard's body is not applied whole, when its answer and `loom_op`'s
    differ in `reads` or `codes`, when either names the item's title or text, or when a
    writer of the namespace is answered."""
    admin = probe.bearer(ADMIN)
    # A person of the namespace with a verified email whom the copy's list leaves out.
    probe.bearer(Principal("bob"))
    reads = {READER.email: True, "bob@example.com": False}
    for principal, expected in reads.items():
        body = _body(probe, probe.address, principal)
        dashboard = _http(probe.base, admin, {**DASHBOARD, **body})
        assert dashboard.status_code == 200, dashboard.text[:300]
        answer = dashboard.json()
        assert not answer.get("ignored_args"), answer
        assert answer["reads"] is expected and answer["codes"], (principal, answer)
        agent = _mcp(probe.base, admin, body)
        assert {"reads": agent["reads"], "codes": agent["codes"]} == {
            "reads": answer["reads"],
            "codes": answer["codes"],
        }, principal
        for trace in (probe.word, probe.title):
            assert trace not in dashboard.text + json.dumps(agent), (principal, trace)

    writer = probe.bearer(Principal("wes", ("writer",)))
    refused = _http(probe.base, writer, {**DASHBOARD, **_body(probe, probe.address, READER.email)})
    assert refused.status_code == 403, refused.text[:300]


@pytest.mark.usefixtures("ch_target_required", "open_fleet")
async def test_unresolved_report_reads_the_same_in_the_answer_and_the_cli(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the dashboard's list read with `unresolved` is not applied, or when
    `loom knowledge source list --unresolved` prints counts other than that answer's or
    leaves out one of its samples."""
    base, org = control_plane_url, unique_org("unresolved-surfaces")
    _scoped(monkeypatch, org)
    admin = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["admin"], subject="ada")
    async with stores():
        await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
        await _declare(org, ["legacy"])
        await link_checks.run_pass()

    body = {**DASHBOARD, "org": org, "namespace": corpus.ENG, "unresolved": True}
    listed = _post(base, admin, "knowledge.source.list", body)
    assert listed.status_code == 200, listed.text[:400]
    answer = listed.json()
    assert not answer.get("ignored_args") and answer["applied"] == [], answer
    report = {s["name"]: s.get("unresolved") for s in answer["sources"]}[corpus.TRACKER_B]
    assert (report["unresolved"], report["unresolvable"], report["complete"]) == (5, 30, True)
    samples = [sample for group in report["groups"] for sample in group["samples"]]
    assert samples, report

    argv = ["knowledge", "source", "list", "--namespace", corpus.ENG, "--org", org]
    assert cli_app.main([*argv, "--unresolved", "--server-url", base, "--token", admin]) == 0
    printed = capsys.readouterr().out.splitlines()
    head = f"{corpus.TRACKER_B}: 5 unresolved of {report['links']} links; 30 to schemes "
    assert any(line.startswith(head + "declared unresolvable, counted apart") for line in printed)
    assert set(samples) <= {line.strip() for line in printed if line.startswith("    ")}
