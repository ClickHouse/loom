"""`loom call` sends a person's act only from a person's terminal: an agent's shell may
hold the person's stored session.

A defect these fail on: a protection change, a mail source's attestation or wide-credential
acknowledgement, a draft decision, a grant to public or a confirm of a protected document
or one under Agent drafts, a decision on a change an agent asked for or a change of who
may change protected memories sent from a shell without a terminal, by op name or by its
/v1 path, an ordinary call asked about, a decline that sends the call anyway, or a
decision that does not record the CLI as its channel."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from loom import _person_only, cli

from tests.unit.test_sdk_cli import _Wire


class _Agent:
    org, namespace = "acme", "docs"

    def __init__(self, protected: bool, review: str = "off") -> None:
        self.protected, self.review = protected, review
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, body))
        if op == "namespace.get":
            return {"found": True, "document_rules": {"document_review": self.review}}
        return {"found": True, "protected": self.protected}


def test_person_only_fields_name_what_the_call_does() -> None:
    reason = _person_only.person_only_reason
    assert reason("knowledge.update_metadata", {"protected": False}) == "it sets protected"
    assert reason("knowledge.update_metadata", {"hidden_visible": []}) == "it sets hidden_visible"
    assert reason("namespace.register", {"protected_prefixes": []}) == "it sets protected_prefixes"
    assert reason("namespace.register", {"document_review": "off"}) == "it sets document_review"
    assert reason("namespace.register", {"classification": "restricted"}) == (
        "it sets classification"
    )
    assert reason("namespace.register", {"memory_protection": "off"}) == (
        "it sets memory_protection"
    )
    assert reason("memory.change_request_decide", {"decision": "accept"}) == (
        "it accepts or rejects an agent's change to a memory"
    )
    assert reason("memory.suggest_change", {"action": "text", "value": "x"}) == ""
    assert reason("knowledge.draft_decide", {}) == (
        "it publishes or rejects an agent's document draft"
    )
    assert reason("collection.document_rules_set", {"document_repo": ""}) == (
        "it changes a collection's document rules"
    )
    assert reason("knowledge.update_metadata", {"title": "x", "protected": None}) == ""
    assert reason("knowledge.upsert", {"protected": True}) == ""
    attestation = {"mailbox_attestations": [{"address": "help@example.com", "withdraw": True}]}
    for op in ("knowledge.source.update", "knowledge.source.worker_assign"):
        assert reason(op, attestation) == "it sets mailbox_attestations"
        assert reason(op, {"mailbox_attestations": []}) == "it sets mailbox_attestations"
        assert reason(op, {"mailbox_credential_ack": False}) == "it sets mailbox_credential_ack"
        assert reason(op, {"mailboxes": ["help@example.com"], "description": "x"}) == ""
    # The preview writes nothing, so any admin may send either field to it.
    assert reason("knowledge.source.worker_assign_preview", attestation) == ""
    # A grant to public goes from a terminal under any spelling, its dry run too, which
    # is asked as a preview; a confirm is never asked as one.
    previews = "it previews opening a collection to anyone"
    public, hashed = {"subject": "public"}, {"subject": "public", "preview_sha256": "ab"}
    assert reason("grants.create", {**public, "dry_run": True}) == previews
    assert reason("grants.create", public) == previews
    assert reason("grants.create", {**hashed, "dry_run": True}) == previews
    opens = "it opens a collection to anyone"
    assert reason("grants.create", {"subject": " Public ", "preview_sha256": "ab"}) == opens
    assert reason("grants.create", {**hashed, "dry_run": "false"}) == opens
    assert reason("grants.create", {"subject": "everyone"}) == ""
    assert reason("grants.revoke", {"subject": "public"}) == ""


async def test_a_confirm_an_agent_would_be_refused_needs_a_terminal() -> None:
    body = {"source_uri": "a.md", "confirm": [{"section": "A"}]}
    protected = _Agent(protected=True)
    reason = await _person_only.refusal_reason(protected, "knowledge.update_metadata", body)
    assert reason == "it confirms a document an agent may not change"
    lines = {"start": 1, "end": 1}  # the text is not what the call asks for
    assert protected.calls == [
        (
            "knowledge.get",
            {"org": "acme", "namespace": "docs", "source_uri": "a.md", "lines": lines},
        )
    ]
    held = _Agent(protected=False, review="agent_drafts")
    reason = await _person_only.refusal_reason(held, "knowledge.update_metadata", body)
    assert reason == "it confirms a document an agent may not change"
    assert held.calls[-1] == ("namespace.get", {"org": "acme", "namespace": "docs"})
    free = _Agent(protected=False)
    assert await _person_only.refusal_reason(free, "knowledge.update_metadata", body) == ""
    assert await _person_only.refusal_reason(free, "knowledge.get", body) == ""


def test_loom_call_person_only_ops_and_fields_need_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        _person_only.require_terminal(
            "loom call namespace.register", "it sets protected_prefixes", tokenless=False
        )
    assert stopped.value.code == 2
    assert capsys.readouterr().err.strip() == (
        "loom call namespace.register (it sets protected_prefixes): a person must run this in "
        "their own terminal; agents: tell the user"
    )


def test_a_person_at_the_terminal_says_yes_or_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    _person_only.require_terminal(
        "loom call knowledge.update_metadata", "it sets protected", tokenless=True
    )
    err = capsys.readouterr().err
    assert _person_only.LIMIT_TEXT in err and _person_only.SINGLE_USER_TEXT in err
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    with pytest.raises(SystemExit) as declined:
        _person_only.require_terminal(
            "loom call knowledge.update_metadata", "it sets protected", tokenless=False
        )
    assert declined.value.code == 1
    assert capsys.readouterr().err.strip().endswith("nothing was changed")


def test_a_decision_sent_from_the_terminal_names_the_cli_as_its_channel() -> None:
    sent = {"source_uri": "a.md", "protected": True}
    assert _person_only.from_cli("knowledge.update_metadata", sent) == {
        **sent,
        "client_channel": "cli",
    }
    stated = {**sent, "client_channel": "dashboard"}
    assert _person_only.from_cli("knowledge.update_metadata", stated) == stated
    register = {"protected_prefixes": ["policies/"]}
    assert _person_only.from_cli("namespace.register", register) == register
    decision = {"draft_id": "d", "decision": "reject", "note": "no"}
    assert _person_only.from_cli("knowledge.draft_decide", decision)["client_channel"] == "cli"


def test_a_path_target_is_judged_as_the_op_it_posts_to() -> None:
    of = _person_only.op_of_path
    assert of("POST", "/v1/knowledge.update_metadata") == "knowledge.update_metadata"
    assert of("POST", "/v1/namespace.register?x=1") == "namespace.register"
    assert of("GET", "/v1/knowledge.update_metadata") == ""
    assert of("POST", "/health") == ""


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> _Wire:
    """What `loom call` sends, with no stored session."""
    for var in ("LOOM_API_KEY", "LOOM_BASE_URL", "LOOM_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    fake = _Wire()
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(fake)
        kw.pop("http2", None)
        return real(*args, **kw)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return fake


@pytest.mark.parametrize("target", ["knowledge.update_metadata", "/v1/knowledge.update_metadata"])
def test_loom_call_sends_a_protection_change_only_from_a_terminal(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    body = '{"org": "acme", "namespace": "docs", "source_uri": "a.md", "protected": false}'
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["call", target, "--data", body])
    assert stopped.value.code == 2 and wire.seen == []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    wire.body = {"protected": False}  # the field that proves the server applied it
    assert cli.main(["call", target, "--data", body]) == 0
    [(method, path, sent)] = wire.seen
    assert (method, path) == ("POST", "/v1/knowledge.update_metadata")
    assert (sent["protected"], sent["client_channel"]) == (False, "cli")


_ROW = {
    "found": True,
    "namespace": "docs",
    "owner_email": "ann@example.com",
    "tags": [],
    "memory_protection": "people",
}


@pytest.mark.parametrize(
    ("argv", "read"),
    [
        (["call", "memory.change_request_decide", "memory_id=m-1", "decision=accept"], []),
        (["call", "/v1/memory.change_request_decide", "decision=accept"], []),
        (["call", "namespace.register", "memory_protection=off"], []),
        (["namespace", "set", "docs", "memory_protection=off", "--apply"], ["/v1/namespace.get"]),
    ],
)
def test_an_agents_shell_decides_no_change_request_and_turns_no_protection_off(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch, argv: list[str], read: list[str]
) -> None:
    """An agent refused on a protected memory accepts its own request, or lifts the rule,
    in no shell without a terminal; asking a person for the change needs none."""
    wire.body = _ROW
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        cli.main([*argv, "--org", "acme"])
    assert stopped.value.code == 2 and [path for _, path, _ in wire.seen] == read
    wire.body = {"recorded": True}
    ask = ["call", "memory.suggest_change", "memory_id=m-1", "action=delete"]
    assert cli.main([*ask, "--org", "acme", "--namespace", "docs"]) == 0
    assert wire.seen[-1][1] == "/v1/memory.suggest_change"
