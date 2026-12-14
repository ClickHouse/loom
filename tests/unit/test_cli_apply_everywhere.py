"""`loom memory apply-everywhere` (the Python SDK's command): a key, phrase or id names one
scoped memory, which the command applies everywhere by id with the hash it read; several
candidates are listed and nothing is written; each refusal prints its own sentence."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

MEMORY_ID = "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11"
OTHER_ID = "0b6a7c1e-1d0b-4d5e-9a57-2a1c8a3f7b22"
HASH = "ab" * 32
APPLIED = {
    "applied": True,
    "reason": "",
    "memory_id": MEMORY_ID,
    "memory_key": "test_policy_this_session",
    "namespace": "team",
    "scope_before": "session",
    "scope_after": "everywhere",
    "new_version": 2,
    "content_sha256": HASH,
}


def _row(key: str, **more: Any) -> dict[str, Any]:
    """A listed row: it carries its value and content hash, not the memory's id."""
    return {
        "memory_key": key,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "s1",
        "value": f"the text of {key}",
        "content_sha256": HASH,
        "fact_scope": "session",
        **more,
    }


def _hit(key: str, similarity: float, **more: Any) -> dict[str, Any]:
    """A search hit: an excerpt and a similarity, with no value, hash or id."""
    return {
        "memory_key": key,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "s1",
        "content_excerpt": f"the text of {key}",
        "similarity": similarity,
        "fact_scope": "session",
        **more,
    }


class _Wire:
    """Answers each op path from `replies` (a body, or a (status, body) pair) and keeps
    the bodies sent, by op."""

    def __init__(self, **replies: Any) -> None:
        self.replies = replies
        self.sent: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.setdefault(op, []).append(json.loads(request.content))
        reply = self.replies[op.replace(".", "_")]
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=body)


def _wired[Server: Callable[[httpx.Request], httpx.Response]](
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wire: Server
) -> Server:
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-admin-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = cli.main(["memory", "apply-everywhere", *args, "--org", "acme"])
    return code, capsys.readouterr().out


def test_one_match_applies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(
            memory_list={"entries": [_row("test_policy_this_session")]},
            memory_apply_everywhere=APPLIED,
        ),
    )
    code, out = _run(capsys, "skip the tests", "--namespace", "team")
    assert code == 0
    assert out == (
        "Applies everywhere now: test_policy_this_session (was session only). "
        "Undo: loom memory apply-everywhere --undo test_policy_this_session --namespace team\n"
    )
    # Applied by key and writer, with the hash the listing read; no search was needed.
    assert wire.sent["memory.apply_everywhere"] == [
        {
            "org": "acme",
            "undo": False,
            "namespace": "team",
            "memory_key": "test_policy_this_session",
            "agent": "claude-code",
            "user_id": "-",
            "session_id": "s1",
            "if_match_sha256": HASH,
        }
    ]
    assert "memory.search" not in wire.sent


def test_one_search_hit_applies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A search hit carries no hash: the op holds the head it read. The branch the answer
    names is printed."""
    answer = {**APPLIED, "memory_key": "port_branch", "scope_before": "branch"}
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(
            memory_list={"entries": []},
            memory_search={"results": [_hit("port_branch", 0.8, fact_scope="branch")]},
            memory_apply_everywhere={**answer, "fact_branch": "feat/x"},
        ),
    )
    code, out = _run(capsys, "the port", "--namespace", "team")
    assert code == 0
    assert out.startswith("Applies everywhere now: port_branch (was branch feat/x only).")
    assert wire.sent["memory.apply_everywhere"][0]["if_match_sha256"] == ""


def test_exact_key_wins_over_other_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("port_note_2"), _row("port_note")]
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(memory_list={"entries": rows}, memory_apply_everywhere=APPLIED),
    )
    code, _ = _run(capsys, "port_note", "--namespace", "team")
    assert code == 0
    assert wire.sent["memory.apply_everywhere"][0]["memory_key"] == "port_note"


def test_one_key_of_several_writers_is_refused_with_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("port_note"), _row("port_note", session_id="s2")]
    candidates = [
        {"memory_id": MEMORY_ID, "agent": "claude-code", "user_id": "-", "session_id": "s1"},
        {"memory_id": OTHER_ID, "agent": "claude-code", "user_id": "-", "session_id": "s2"},
    ]
    refusal = {"detail": {"code": "AMBIGUOUS_KEY", "message": "", "candidates": candidates}}
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(memory_list={"entries": rows}, memory_apply_everywhere=(409, refusal)),
    )
    code, out = _run(capsys, "port_note", "--namespace", "team")
    assert code == 2
    assert out.startswith("2 memories are live under port_note; nothing was changed.")
    # Any writer: the server names them, by id.
    assert wire.sent["memory.apply_everywhere"] == [
        {
            "org": "acme",
            "undo": False,
            "namespace": "team",
            "memory_key": "port_note",
            "agent": "",
            "user_id": "",
            "session_id": "",
        }
    ]


def test_several_list_exit_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hits = [
        _hit("port_now", 0.8),
        _hit("port_branch", 0.7, fact_scope="branch", fact_branch="feat/x"),
        # Neither an everywhere hit nor a distant one is a candidate.
        _hit("port_rule", 0.9, fact_scope="everywhere"),
        _hit("far", 0.2),
    ]
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(memory_list={"entries": []}, memory_search={"results": hits}),
    )
    code, out = _run(capsys, "the port", "--namespace", "team")
    assert code == 2
    assert out.split("\n") == [
        '2 memories match "the port"; nothing was changed. Name one by key:',
        "  port_now  session only  the text of port_now",
        "  port_branch  branch feat/x only  the text of port_branch",
        "",
    ]
    assert "memory.apply_everywhere" not in wire.sent
    searched = wire.sent["memory.search"][0]
    # Only the named namespace: a hit of another would apply a same-key row of this one.
    assert (searched["top_k"], searched["namespace_scope"]) == (5, "this")


def test_no_match_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(
        monkeypatch,
        tmp_path,
        _Wire(memory_list={"entries": []}, memory_search={"results": []}),
    )
    assert _run(capsys, "nothing", "--namespace", "team") == (
        1,
        'No memory matches "nothing" in team.\n',
    )


def test_404_needs_newer_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(memory_apply_everywhere=(404, {"detail": "Not Found"})))
    assert _run(capsys, MEMORY_ID) == (
        1,
        "This server does not have memory.apply_everywhere; it needs a newer server.\n",
    )


def test_list_sends_identity_wildcards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(memory_list={"entries": []}, memory_search={"results": []}),
    )
    _run(capsys, "the port", "--namespace", "team")
    listed = wire.sent["memory.list"][0]
    assert {k: listed[k] for k in ("agent", "user_id", "session_id")} == dict.fromkeys(
        ("agent", "user_id", "session_id"), "*"
    )
    assert listed["tags"] == ["scope:session", "scope:branch", "scope:person"]
    assert (listed["contains"], listed["limit"], listed["namespace"]) == ("the port", 20, "team")
    # A search reads an identity field left out as any writer.
    assert {"agent", "user_id", "session_id"}.isdisjoint(wire.sent["memory.search"][0])


def test_identity_option_replaces_wildcard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(
        monkeypatch,
        tmp_path,
        _Wire(
            memory_list={"entries": []},
            memory_search={"results": []},
            memory_apply_everywhere={**APPLIED, "applied": True, "scope_after": "session"},
        ),
    )
    _run(capsys, "the port", "--namespace", "team", "--agent", "claude-code")
    listed = wire.sent["memory.list"][0]
    assert (listed["agent"], listed["user_id"], listed["session_id"]) == ("claude-code", "*", "*")
    searched = wire.sent["memory.search"][0]
    assert searched["agent"] == "claude-code" and "session_id" not in searched
    # An undo by key sends what is not given as empty: any writer.
    _run(capsys, "--undo", "port_note", "--namespace", "team", "--session-id", "s1")
    assert wire.sent["memory.apply_everywhere"][0] == {
        "org": "acme",
        "undo": True,
        "namespace": "team",
        "memory_key": "port_note",
        "agent": "",
        "user_id": "",
        "session_id": "s1",
    }


@pytest.mark.parametrize(
    ("http_status", "code", "detail", "said"),
    [
        (
            409,
            "PRECONDITION_FAILED",
            {},
            "test_policy_this_session changed since it was read; run the command again.",
        ),
        (
            409,
            "PINNED_CONFLICT",
            {"pinned_blocker_id": OTHER_ID},
            f"test_policy_this_session was not changed: it contradicts pinned memory {OTHER_ID}."
            " Edit or unpin that memory first.",
        ),
        (409, "EXPIRED", {}, "test_policy_this_session has expired; nothing was changed."),
        # A locked memory answers 423, which the SDK raises as `Locked`, not as a 409's class.
        (
            423,
            "LOCKED",
            {"message": "the memory is locked"},
            "test_policy_this_session was not changed: the memory is locked",
        ),
        # The message quotes the lock's reason, its writer's text: a line break or a
        # control character in it is shown escaped, as one in the key is.
        (
            423,
            "LOCKED",
            {"message": "locked (rotate\nfirst\x1b[2J)"},
            "test_policy_this_session was not changed: locked (rotate\\nfirst\\x1b[2J)",
        ),
    ],
)
def test_refusal_texts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    http_status: int,
    code: str,
    detail: dict[str, Any],
    said: str,
) -> None:
    refusal = {"detail": {"code": code, "message": "refused", **detail}}
    _wired(
        monkeypatch,
        tmp_path,
        _Wire(
            memory_list={"entries": [_row("test_policy_this_session")]},
            memory_apply_everywhere=(http_status, refusal),
        ),
    )
    status, out = _run(capsys, "test_policy_this_session", "--namespace", "team")
    assert (status, out) == (1, said + "\n")
    assert ("run the command again" in out) == (code == "PRECONDITION_FAILED")


def test_ambiguous_key_lists_exit_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    candidates = [
        {"memory_id": MEMORY_ID, "agent": "claude-code", "user_id": "dana", "session_id": "s1"},
        {"memory_id": OTHER_ID, "agent": "codex", "user_id": "-", "session_id": "s2"},
    ]
    refusal = {"detail": {"code": "AMBIGUOUS_KEY", "message": "", "candidates": candidates}}
    _wired(monkeypatch, tmp_path, _Wire(memory_apply_everywhere=(409, refusal)))
    status, out = _run(capsys, "--undo", "port_note", "--namespace", "team")
    assert status == 2
    assert out.split("\n") == [
        "2 memories are live under port_note; nothing was changed. Name one by id:",
        f"  {MEMORY_ID}  agent claude-code  user dana  session s1",
        f"  {OTHER_ID}  agent codex  user -  session s2",
        "",
    ]


@pytest.mark.parametrize(
    ("answer", "status", "said"),
    [
        (
            {**APPLIED, "scope_after": "branch", "scope_before": "everywhere"},
            0,
            "Back to one branch only: test_policy_this_session.",
        ),
        (
            {
                **APPLIED,
                "scope_after": "branch",
                "scope_before": "everywhere",
                "fact_branch": "feat/x",
            },
            0,
            "Back to branch feat/x only: test_policy_this_session.",
        ),
        (
            {"applied": False, "reason": "nothing_to_undo", "memory_key": "k"},
            1,
            "Nothing to undo for k: its last change was not an apply-everywhere.",
        ),
        (
            {"applied": False, "reason": "history_behind", "memory_key": "k"},
            1,
            "The history of k is not caught up yet; try again in a few seconds.",
        ),
        ({"applied": False, "reason": "not_found"}, 1, f'No memory matches "{MEMORY_ID}".'),
    ],
)
def test_undo_answers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answer: dict[str, Any],
    status: int,
    said: str,
) -> None:
    _wired(monkeypatch, tmp_path, _Wire(memory_apply_everywhere=answer))
    assert _run(capsys, "--undo", MEMORY_ID) == (status, said + "\n")


def test_not_scoped_exit_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = {"applied": False, "reason": "not_scoped", "memory_key": "port_rule"}
    _wired(monkeypatch, tmp_path, _Wire(memory_apply_everywhere=answer))
    assert _run(capsys, MEMORY_ID) == (0, "port_rule already applies everywhere.\n")


def test_key_needs_namespace(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["memory", "apply-everywhere", "port_note"]) == 1
    assert "needs --namespace" in capsys.readouterr().err
