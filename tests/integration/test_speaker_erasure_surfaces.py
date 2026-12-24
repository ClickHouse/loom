"""Where a person erasure is decided, against a running server. MCP serves neither the
preview of a person's words and items nor their export: `loom_op` refuses both with
`OP_NOT_ON_MCP`, naming the dashboard's Erasures tab and the `loom erasure speaker`
commands, and leaves no preview record, export or saga behind, while it still exports a
namespace and lists erasures with the user-erasure sentence. HTTP, `loom call` and
`loom erasure speaker preview` give one preview, HTTP, `loom call` and
`loom erasure speaker export` one export of it, and HTTP and `loom call` one receipt,
which carries that sentence, as `loom erasure status` prints it. A viewer who commented
on an issue asks to remove their words there, the server reads the issue as a chat
thread, and the erasure that names the request resolves it, `loom reports show` ending
the requester's line with what happens to the copies a legal hold keeps.

A defect these fail on: an MCP preview or person export that reaches its handler, a
refusal that reads as a refusal of the whole export, an MCP export of a namespace or list
of erasures refused with it, a preview, export or receipt that differs by surface, a
receipt or list without the sentence, an issue not filed or not named as a thread, and a
resolved line without the clause. What the dashboard shows of the same calls, its started
message offering no user erasure included, is `frontend/src/views/admin/Erasures.test.tsx`
and `SpeakerErasure.test.tsx`.

The documents are written in-process, as their sources' sync passes write them; the
calls go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import HOLD_COPIES_CLAUSE, USER_ERASURE_SENTENCE
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
OLGA = "olga@acme.test"
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
_RECORDS = "SELECT count() FROM loom.speaker_erasure_items WHERE org = {org:String}"
# What two reads of one export differ by: when each was read, and the read receipts, which
# the read batch writes a moment after the reads they record.
_EXPORT_MOMENT = ("exported_at", "as_of", "read_receipts", "counts")


class _Surfaces:
    """One org's namespace as Olga, its admin, and Ana, a reader, reach it over HTTP, MCP
    and the command line."""

    def __init__(
        self,
        url: str,
        org: str,
        ns: str,
        mint: Callable[..., str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self.url, self.org, self.ns = url, org, ns
        self.monkeypatch, self.capsys = monkeypatch, capsys
        self.admin = mint(
            org=org, namespaces=[ns], roles=["admin"], subject=OLGA, is_service_account=False
        )
        self.reader = mint(
            org=org, namespaces=[ns], roles=["viewer"], subject=EMAIL, is_service_account=False
        )

    def http(self, op: str, body: dict[str, Any], token: str = "") -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token or self.admin}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    def loom_op(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """`loom_op` of `op` over MCP as Olga: the result, `isError` beside what it holds."""
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": op, "arguments": body}},
        }
        r = httpx.post(
            f"{self.url}/mcp?toolset=all",
            json=rpc,
            headers={"Authorization": f"Bearer {self.admin}", "Accept": "application/json"},
            timeout=120,
        )
        assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
        result = r.json()["result"]
        return {"isError": result["isError"], **result["structuredContent"]}

    def cli(self, *words: str, token: str = "") -> str:
        """`loom WORDS` as Olga (or `token`'s holder) against the server: what it printed."""
        from loom import cli

        self.monkeypatch.setenv("LOOM_API_KEY", token or self.admin)
        self.capsys.readouterr()
        code = cli.main([*words, "--server", self.url], "loom")
        out, err = self.capsys.readouterr()
        assert code == 0, err
        return out


@pytest.fixture
def surfaces(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> _Surfaces:
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    org, ns = unique_org("speaker-surfaces"), f"eng-{uuid.uuid4().hex[:8]}"
    return _Surfaces(control_plane_url, org, ns, mint_test_token, monkeypatch, capsys)


def _meeting(org: str, ns: str) -> str:
    """A transcript in which Ana and Ben speak; its address."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> str:
        await sources_store.insert_source(weekly)
        return await _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-03",
            [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)],
            [ANA, BEN],
        )

    return run(seed)


def _issue(org: str, ns: str) -> str:
    """An issue Ben opened and Ana commented on; its address."""
    tracker = _speakers.source(org, ns, "Tracker", "linear")

    async def seed() -> str:
        return await _speakers.issue(
            tracker,
            "Export drops rows",
            [("Ben Ortiz", "The nightly export drops rows."), ("Ana Ruiz", SHIP)],
            [BEN, ANA],
        )

    return run(seed)


def _written(export: dict[str, Any]) -> dict[str, Any]:
    """An export as `loom erasure speaker export` writes it, each section's rows in one
    array, without what two reads of it differ by (`_EXPORT_MOMENT`)."""
    out: dict[str, Any] = {}
    for key, value in export.items():
        if key in _EXPORT_MOMENT:
            continue
        if isinstance(value, dict) and isinstance(value.get("rows"), list):
            assert value.get("next") is None, key  # one page: the file holds no other rows
            value = value["rows"]
        out[key] = value
    return out


def test_mcp_serves_no_person_preview_or_export_and_keeps_the_other_scopes(
    surfaces: _Surfaces, ch_client: Any
) -> None:
    s = surfaces
    meeting = _meeting(s.org, s.ns)
    person = {"namespaces": [s.ns], "identifiers": {"emails": [EMAIL]}}

    preview = s.loom_op("erasure.speaker_preview", {"org": s.org, **person})
    assert (preview["isError"], preview["code"]) == (True, "OP_NOT_ON_MCP")
    assert "Erasures tab" in preview["instead"]
    assert "`loom erasure speaker preview`" in preview["instead"]
    scope = json.dumps({"preview_id": str(uuid.uuid4()), **person})
    export = s.loom_op(
        "erasure.export",
        {"org": s.org, "scope_type": "speaker", "scope_value": scope, "requester": OLGA},
    )
    assert (export["isError"], export["code"], export["fields"]) == (
        True,
        "OP_NOT_ON_MCP",
        ["scope_type"],
    )
    assert export["instead"].startswith("Only the speaker scope is refused here")
    assert "`loom erasure speaker export" in export["instead"]
    assert "counts" not in export

    # Neither reached its handler: no preview record, no saga, and the meeting keeps Ana.
    assert ch_client.query(_RECORDS, parameters={"org": s.org}).result_rows[0][0] == 0
    listed = s.http("erasure.list", {})
    assert (listed["rows"], listed["user_erasure_sentence"]) == ([], USER_ERASURE_SENTENCE)
    kept = s.http("knowledge.get", {"namespace": s.ns, "source_uri": meeting})
    assert SHIP in str(kept["content"])

    # The export's other scopes and the list stay on `loom_op`.
    namespace = s.loom_op(
        "erasure.export",
        {"org": s.org, "scope_type": "namespace", "scope_value": s.ns, "requester": OLGA},
    )
    assert namespace["isError"] is False and namespace["scope_type"] == "namespace"
    assert "counts" in namespace
    over_mcp = s.loom_op("erasure.list", {"org": s.org})
    assert over_mcp["isError"] is False
    assert over_mcp["user_erasure_sentence"] == USER_ERASURE_SENTENCE


def test_an_issue_request_is_resolved_by_an_erasure_read_alike_on_every_surface(
    surfaces: _Surfaces, tmp_path: Path
) -> None:
    s = surfaces
    _meeting(s.org, s.ns)
    issue = _issue(s.org, s.ns)

    asked = s.http(
        "knowledge.reports.request_removal",
        {"namespace": s.ns, "target": {"source_uri": issue}, "remove_what": "my_words"},
        token=s.reader,
    )
    report_id = str(asked["report_id"])
    filed = s.http("knowledge.reports.get", {"namespace": s.ns, "report_id": report_id}, s.reader)
    assert (filed["report"]["target_key"], filed["report"]["target_discussion"]) == (
        issue,
        "chat",
    )

    # One preview over HTTP, `loom call` and `loom erasure speaker preview`.
    request = {"org": s.org, "namespaces": [s.ns], "identifiers": {"emails": [EMAIL]}}
    answer = s.http("erasure.speaker_preview", request)
    called = json.loads(s.cli("call", "erasure.speaker_preview", "--data", json.dumps(request)))
    saved = tmp_path / "ana.json"
    words = ["--namespace", s.ns, "--email", EMAIL, "--save", str(saved), "--org", s.org]
    s.cli("erasure", "speaker", "preview", *words)
    previewed = json.loads(saved.read_text())["answer"]
    for found in (called, previewed):
        assert found["namespaces"] == answer["namespaces"]
        assert found["unchecked_namespaces"] == answer["unchecked_namespaces"]
    assert {d["source_uri"] for b in answer["namespaces"] for d in b["documents"]} >= {issue}

    # One export of the saved preview over HTTP, `loom call` and `loom erasure speaker export`.
    built = speaker_request_from_preview(json.loads(saved.read_text()), requester=OLGA)
    asked_export = {k: built[k] for k in ("scope_type", "scope_value", "requester")}
    exported = s.http("erasure.export", asked_export)
    export_call = {"org": s.org, **asked_export}
    called_export = json.loads(s.cli("call", "erasure.export", "--data", json.dumps(export_call)))
    out = tmp_path / "ana-export.json"
    export_words = ["--preview-file", str(saved), "--requester", OLGA, "--out", str(out)]
    s.cli("erasure", "speaker", "export", *export_words, "--org", s.org)
    written = json.loads(out.read_text())
    assert _written(exported) == _written(called_export) == _written(written)
    assert issue in {item["source_uri"] for item in written["items"]}
    assert exported["user_erasure_sentence"] == USER_ERASURE_SENTENCE

    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester=OLGA, report_id=report_id
    )
    erasure_id = str(s.http("erasure.request", body)["erasure_id"])
    status: dict[str, Any] = {}

    def ended() -> bool:
        status.update(s.http("erasure.status", {"erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(ended, max_wait=420, interval=2, description="the person erasure's end")
    assert status["status"] == "completed", status

    # One receipt over HTTP and `loom call`, which the person reads ending with the sentence.
    receipt = s.http("erasure.status", {"erasure_id": erasure_id})
    assert receipt["user_erasure_sentence"] == USER_ERASURE_SENTENCE
    by_call = {"org": s.org, "erasure_id": erasure_id}
    assert json.loads(s.cli("call", "erasure.status", "--data", json.dumps(by_call))) == receipt
    printed = s.cli("erasure", "status", erasure_id, "--org", s.org)
    assert USER_ERASURE_SENTENCE in printed.splitlines()

    def resolved() -> bool:
        got = s.http("knowledge.reports.get", {"namespace": s.ns, "report_id": report_id}, s.reader)
        return got["report"]["state"] == "resolved"

    wait_until(resolved, max_wait=60, interval=0.5, description="the request resolved")
    shown = s.cli("reports", "show", report_id, "--namespace", s.ns, "--org", s.org, token=s.reader)
    action = next(line for line in shown.splitlines() if line.lstrip().startswith("action"))
    assert action.endswith(f"Done: removed by erasure {erasure_id}. {HOLD_COPIES_CLAUSE}")
