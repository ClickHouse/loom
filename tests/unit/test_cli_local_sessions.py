"""Unit tests for local Claude Code & Codex session discovery and import."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from server.cli import main as cli_main
from server.cli._local_sessions import (
    filter_sessions,
    find_local_sessions,
    format_discovery_table,
    summarize_projects,
)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _claude_fixture(base: Path, *, secret: str = "") -> Path:
    proj = base / ".claude" / "projects" / "-tmp-my-app"
    session_file = proj / "sess-claude-1.jsonl"
    user_text = f"Debug auth with {secret}" if secret else "How does the cache key work?"
    rows = [
        {
            "type": "user",
            "sessionId": "sess-claude-1",
            "cwd": "/tmp/my-app",
            "uuid": "u-1",
            "timestamp": "2026-10-01T10:00:00Z",
            "message": {"role": "user", "content": "<system-reminder>ignore</system-reminder>"},
        },
        {
            "type": "user",
            "sessionId": "sess-claude-1",
            "cwd": "/tmp/my-app",
            "uuid": "u-2",
            "timestamp": "2026-10-01T10:00:05Z",
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "assistant",
            "sessionId": "sess-claude-1",
            "cwd": "/tmp/my-app",
            "uuid": "a-1",
            "timestamp": "2026-10-01T10:00:10Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal"},
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                    {"type": "text", "text": "It hashes (org, namespace, key)."},
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "sess-claude-1",
            "cwd": "/tmp/my-app",
            "uuid": "u-3",
            "timestamp": "2026-10-01T10:00:15Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
            },
        },
    ]
    _write_jsonl(session_file, rows)
    return session_file


def _codex_fixture(base: Path, sid: str = "sess-codex-1", day: str = "2026/10/02") -> Path:
    session_file = base / ".codex" / "sessions" / day / f"rollout-{sid}.jsonl"
    rows = [
        {
            "type": "session_meta",
            "timestamp": "2026-10-02T12:00:00Z",
            "payload": {"id": sid, "cwd": "/tmp/codex-repo"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-10-02T12:00:05Z",
            "payload": {
                "type": "message",
                "id": "cx-1",
                "role": "user",
                "content": [{"type": "input_text", "text": "Why did the migration fail?"}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-10-02T12:00:10Z",
            "payload": {
                "type": "message",
                "id": "cx-2",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "Because the column was already present."}
                ],
            },
        },
    ]
    _write_jsonl(session_file, rows)
    return session_file


def test_discover_parses_claude_and_codex_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    c_file = _claude_fixture(tmp_path)
    x_file = _codex_fixture(tmp_path)
    c_before = c_file.read_bytes()
    x_before = x_file.read_bytes()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["loom", "ingest-transcript", "--discover"])
    rc = cli_main()

    assert rc == 0
    out = capsys.readouterr().out
    assert "claude-code" in out
    assert "codex" in out
    assert "/tmp/my-app" in out
    assert "/tmp/codex-repo" in out
    assert "1 session(s)" in out
    assert c_file.read_bytes() == c_before
    assert x_file.read_bytes() == x_before


def test_discover_sanitizes_control_chars(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / ".codex" / "sessions" / "2026" / "10" / "03" / "s.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "s1", "cwd": "/tmp/\x1b[31mred\nfake"}},
            {
                "type": "response_item",
                "timestamp": "2026-10-03T09:00:00Z",
                "payload": {"type": "message", "role": "user", "content": "hello world"},
            },
        ],
    )
    sessions = find_local_sessions(
        claude_dir=tmp_path / ".claude" / "projects",
        codex_dir=tmp_path / ".codex" / "sessions",
    )
    table = format_discovery_table(summarize_projects(sessions))
    assert "\x1b" not in table
    assert "\\x1b" in table
    assert "\\nfake" in table


def test_filter_sessions_newest(tmp_path: Path) -> None:
    _codex_fixture(tmp_path, sid="older", day="2026/10/01")
    _codex_fixture(tmp_path, sid="newer", day="2026/10/05")
    # Make newer have a later timestamp
    p_newer = tmp_path / ".codex" / "sessions" / "2026" / "10" / "05" / "rollout-newer.jsonl"
    p_newer.write_text(
        p_newer.read_text(encoding="utf-8").replace("2026-10-02", "2026-10-05"),
        encoding="utf-8",
    )
    all_s = find_local_sessions(
        claude_dir=tmp_path / ".claude" / "projects",
        codex_dir=tmp_path / ".codex" / "sessions",
    )
    picked = filter_sessions(all_s, projects=["codex-repo"], newest=1)
    assert [s.session_id for s in picked] == ["newer"]


def test_session_turn_timestamps_are_monotonic(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "-tmp-ts" / "s-ts.jsonl",
        [
            {"type": "user", "uuid": "1", "message": {"role": "user", "content": "first"}},
            {
                "type": "assistant",
                "uuid": "2",
                "timestamp": "2026-10-01T10:00:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "second"}]},
            },
            {
                "type": "user",
                "uuid": "3",
                "timestamp": "2026-10-01T10:00:00Z",
                "message": {"role": "user", "content": "third tied"},
            },
        ],
    )
    sessions = find_local_sessions(
        claude_dir=tmp_path / ".claude" / "projects",
        codex_dir=tmp_path / ".codex" / "sessions",
    )
    assert len(sessions) == 1
    ts_list = [t.ts for t in sessions[0].turns]
    assert all(ts is not None for ts in ts_list)
    assert ts_list[0] < ts_list[1] < ts_list[2]  # type: ignore[operator]


def test_local_import_redacts_dedups_and_respects_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synthetic_secret = "sk-ant-" + "api03-" + "a" * 24
    _claude_fixture(tmp_path, secret=synthetic_secret)
    _codex_fixture(tmp_path)

    posted_appends: list[dict[str, Any]] = []
    posted_extracts: list[dict[str, Any]] = []
    mode = {"mode": "normal"}

    def fake_urlopen(req: Any, timeout: float = 15) -> Any:
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}

        class _Resp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *_: Any) -> None:
                return None

        if url.endswith("/v1/conversation.import"):
            posted_appends.append(body)
            if mode["mode"] == "duplicate":
                return _Resp({"msg_id": body["msg_id"], "stored": True, "reason": "duplicate"})
            if mode["mode"] == "retention":
                return _Resp({"msg_id": body["msg_id"], "stored": False, "reason": "deleted"})
            return _Resp({"msg_id": body["msg_id"], "stored": True, "reason": ""})
        if url.endswith("/v1/memory.set_from_messages"):
            posted_extracts.append(body)
            return _Resp({"deferred": True, "queue_id": "q-1"})
        if url.endswith("/v1/ops.capabilities"):
            return _Resp(
                {
                    "ops": [
                        {
                            "name": "conversation.import",
                            "request_fields": ["ts", "source_class"],
                        }
                    ]
                }
            )
        return _Resp({})

    import urllib.request

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOOM_API_KEY", "test-tok-12345678")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # 1. Normal import of my-app: redacts secret, sets source_class="imported", queues extraction
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "loom",
            "ingest-transcript",
            "--namespace",
            "team/app",
            "--project",
            "my-app",
            "--yes",
        ],
    )
    assert cli_main() == 0
    out = capsys.readouterr().out
    assert "1 of 1 session(s) will go to memory extraction" in out
    assert "1 new session(s)" in out
    assert len(posted_appends) == 2
    assert all(p["source_class"] == "imported" for p in posted_appends)
    assert all(p["thread_id"] == "sess-claude-1" for p in posted_appends)
    assert all(synthetic_secret not in p["content"] for p in posted_appends)
    assert "[redacted]" in posted_appends[0]["content"]
    assert len(posted_extracts) == 1
    assert all(synthetic_secret not in m["content"] for m in posted_extracts[0]["messages"])

    # 2. Second run (duplicate): 0 new sessions, no second extraction call
    posted_appends.clear()
    posted_extracts.clear()
    mode["mode"] = "duplicate"
    assert cli_main() == 0
    out2 = capsys.readouterr().out
    assert "0 new session(s)" in out2
    assert len(posted_extracts) == 0

    # 3. Past retention (deleted): skipped, no extraction call
    posted_appends.clear()
    posted_extracts.clear()
    mode["mode"] = "retention"
    assert cli_main() == 0
    out3 = capsys.readouterr().out
    assert "0 new session(s)" in out3
    assert "2 turns skipped" in out3
    assert len(posted_extracts) == 0


def test_security_and_edge_case_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli._local_sessions import build_extraction_messages
    from server.cli._transcript_exports import redact_secrets, sanitize_display_title

    # 1. Suffixed secret assignments and Bidi override chars
    suffixed = "api_key_" + "prod=" + "secret_val_12345"
    assert "secret_val_12345" not in redact_secrets(suffixed)
    assert "\u202e" not in sanitize_display_title("safe\u202eevil")

    # 2. Symlinks in ~/.claude/projects are skipped
    outside = tmp_path / "outside.jsonl"
    _write_jsonl(
        outside,
        [{"type": "user", "uuid": "1", "message": {"role": "user", "content": "secret file"}}],
    )
    proj = tmp_path / ".claude" / "projects" / "-tmp-sym"
    proj.mkdir(parents=True)
    (proj / "link.jsonl").symlink_to(outside)
    assert (
        find_local_sessions(
            claude_dir=tmp_path / ".claude" / "projects",
            codex_dir=tmp_path / ".codex" / "sessions",
        )
        == []
    )

    # 3. Legitimate '<' prompt preserved while harness tags are filtered; 120k extraction cap
    long_body = "x" * 5000
    rows: list[dict[str, Any]] = [
        {
            "type": "user",
            "uuid": "h0",
            "timestamp": "2026-10-01T10:00:00Z",
            "message": {"role": "user", "content": "<system-reminder>skip</system-reminder>"},
        },
        {
            "type": "user",
            "uuid": "u0",
            "timestamp": "2026-10-01T10:00:01Z",
            "message": {"role": "user", "content": "< 10ms p99 target"},
        },
    ]
    for i in range(30):
        rows.append(
            {
                "type": "user" if i % 2 == 0 else "assistant",
                "uuid": f"m{i}",
                "timestamp": f"2026-10-01T10:01:{i:02d}Z",
                "message": {"role": "user" if i % 2 == 0 else "assistant", "content": long_body},
            }
        )
    _write_jsonl(proj / "real.jsonl", rows)
    sessions = find_local_sessions(
        claude_dir=tmp_path / ".claude" / "projects",
        codex_dir=tmp_path / ".codex" / "sessions",
    )
    assert len(sessions) == 1
    assert sessions[0].turns[0].content == "< 10ms p99 target"
    msgs = build_extraction_messages(sessions[0])
    assert sum(len(m["content"]) for m in msgs) <= 120_000

    # 4. Reject empty --project and conflicting --project + --file
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOOM_API_KEY", "test-tok-12345678")
    monkeypatch.setattr(
        sys, "argv", ["loom", "ingest-transcript", "--namespace", "ns", "--project", ""]
    )
    assert cli_main() == 4
    monkeypatch.setattr(
        sys,
        "argv",
        ["loom", "ingest-transcript", "--namespace", "ns", "--project", "sym", "--file", "a.md"],
    )
    assert cli_main() == 4
