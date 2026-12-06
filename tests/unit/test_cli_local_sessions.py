"""Unit tests for local Claude Code & Codex session discovery and import."""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import main as cli_main
from server.cli._local_sessions import (
    SessionFile,
    extraction_windows,
    filter_sessions,
    find_local_sessions,
    load_session,
    window_messages,
)

# Session files the tests write are dated well before "now", so none reads as a
# session still running.
_OLD_MTIME = datetime(2026, 10, 10, tzinfo=UTC).timestamp()


def _write_jsonl(path: Path, rows: list[dict[str, Any]], *, mtime: float = _OLD_MTIME) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _find(base: Path) -> list[SessionFile]:
    return find_local_sessions(
        claude_dir=base / ".claude" / "projects", codex_dir=base / ".codex" / "sessions"
    )


def _claude_fixture(base: Path, *, secret: str = "") -> Path:
    session_file = base / ".claude" / "projects" / "-tmp-my-app" / "sess-claude-1.jsonl"
    user_text = f"Debug auth with {secret}" if secret else "How does the cache key work?"
    common = {"sessionId": "sess-claude-1", "cwd": "/tmp/my-app"}
    rows = [
        {
            **common,
            "type": "user",
            "uuid": "u-1",
            "timestamp": "2026-10-01T10:00:00Z",
            "message": {"role": "user", "content": "<system-reminder>ignore</system-reminder>"},
        },
        {
            **common,
            "type": "user",
            "uuid": "u-2",
            "timestamp": "2026-10-01T10:00:05Z",
            "message": {"role": "user", "content": user_text},
        },
        {
            **common,
            "type": "assistant",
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
            **common,
            "type": "user",
            "uuid": "u-3",
            "timestamp": "2026-10-01T10:00:15Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
            },
        },
    ]
    # Each row names the one before it, as Claude Code writes them.
    for prev, row in zip([None, *rows], rows, strict=False):
        row["parentUuid"] = prev["uuid"] if prev else None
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


def test_discover_lists_projects_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    c_file = _claude_fixture(tmp_path)
    x_file = _codex_fixture(tmp_path)
    c_before = c_file.read_bytes()
    x_before = x_file.read_bytes()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["loom", "ingest-transcript", "--discover"])
    assert cli_main() == 0

    out = capsys.readouterr().out
    assert "/tmp/my-app  [claude]  1 session(s)  2026-10-01" in out
    assert "/tmp/codex-repo  [codex]  1 session(s)  2026-10-02" in out
    assert c_file.read_bytes() == c_before
    assert x_file.read_bytes() == x_before


def test_discover_reads_the_last_timestamp_from_the_tail(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "timestamp": "2026-10-01T00:00:00Z", "payload": {"id": "s"}}
    ]
    rows += [
        {"type": "event_msg", "timestamp": "2026-10-01T00:00:01Z", "payload": {"x": "y" * 200}}
        for _ in range(600)
    ]
    rows.append({"type": "event_msg", "timestamp": "2026-10-04T08:00:00Z", "payload": {}})
    _write_jsonl(tmp_path / ".codex" / "sessions" / "s.jsonl", rows)

    [f] = _find(tmp_path)
    assert f.started_at == datetime(2026, 10, 1, tzinfo=UTC)
    assert f.ended_at == datetime(2026, 10, 4, 8, tzinfo=UTC)


def test_a_last_line_longer_than_the_tail_read_ends_at_the_file_time(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {"type": "session_meta", "timestamp": "2026-10-01T00:00:00Z", "payload": {"id": "s"}},
        {"type": "event_msg", "timestamp": "2026-10-02T00:00:00Z", "payload": {"x": "y" * 70_000}},
    ]
    _write_jsonl(tmp_path / ".codex" / "sessions" / "s.jsonl", rows)
    [f] = _find(tmp_path)
    assert f.ended_at == datetime.fromtimestamp(_OLD_MTIME, tz=UTC)


def test_discover_sanitizes_control_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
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
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["loom", "ingest-transcript", "--discover"])
    assert cli_main() == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\\x1b" in out
    assert "\\nfake" in out
    assert "--project <path>" in out


def test_project_matches_a_folder_name_or_full_path_exactly(tmp_path: Path) -> None:
    _codex_fixture(tmp_path, sid="older", day="2026/10/01")
    newer = _codex_fixture(tmp_path, sid="newer", day="2026/10/05")
    _write_jsonl(
        newer,
        [
            json.loads(line)
            for line in newer.read_text().replace("2026-10-02", "2026-10-05").splitlines()
        ],
    )
    files = _find(tmp_path)
    now = datetime(2026, 12, 1, tzinfo=UTC)

    def ids(projects: list[str], newest: int = 0) -> list[str]:
        picked, _ = filter_sessions(files, projects=projects, newest=newest, now=now)
        return [f.session_id for f in picked]

    assert ids(["codex-repo"]) == ["older", "newer"]
    assert ids(["CODEX-REPO"], newest=1) == ["newer"]
    assert ids(["/tmp/codex-repo/"]) == ["older", "newer"]
    # Neither a part of the name nor a parent directory matches.
    assert ids(["repo"]) == []
    assert ids(["/tmp"]) == []
    assert ids(["tmp"]) == []


def test_a_session_written_in_the_last_minutes_is_left_out(tmp_path: Path) -> None:
    path = _codex_fixture(tmp_path)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    recent = (now - timedelta(minutes=1)).timestamp()
    os.utime(path, (recent, recent))

    picked, active = filter_sessions(_find(tmp_path), projects=["codex-repo"], now=now)
    assert (picked, active) == ([], 1)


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
    [f] = _find(tmp_path)
    sess = load_session(f)
    assert sess is not None
    ts_list = [t.ts for t in sess.turns]
    assert all(ts is not None for ts in ts_list)
    assert ts_list[0] < ts_list[1] < ts_list[2]  # type: ignore[operator]


def test_turn_text_matches_what_the_plugin_captures(tmp_path: Path) -> None:
    """The plugin's contentText and toolImageTurn: trimmed blocks, image
    placeholders, one placeholder per tool turn's images. Hook feedback, subagent
    turns and tag-opened user text are not the user's conversation; a slash
    command's body the client wrote (`isMeta`) is."""
    base = {"sessionId": "s-parity", "cwd": "/tmp/parity", "timestamp": "2026-10-01T10:00:00Z"}

    def user(uuid: str, content: Any, **extra: Any) -> dict[str, Any]:
        return {**base, **extra, "type": "user", "uuid": uuid, "message": {"content": content}}

    _write_jsonl(
        tmp_path / ".claude" / "projects" / "-tmp-parity" / "s-parity.jsonl",
        [
            user(
                "img",
                [
                    {"type": "text", "text": "  look at this  "},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png"}},
                ],
            ),
            user(
                "tool",
                [
                    {
                        "type": "tool_result",
                        "content": [{"type": "image"}, {"type": "image"}],
                    }
                ],
            ),
            user("side", "subagent prompt", isSidechain=True),
            user("meta", "Stop hook feedback: fix lint", isMeta=True),
            user("skill", "Review the diff for regressions", isMeta=True),
            user("caveat", "<local-command-caveat>Caveat: ...</local-command-caveat>"),
            user("bash", "<bash-stdout>ls output</bash-stdout>"),
            user("lt", "< 10ms p99 target"),
        ],
    )
    [f] = _find(tmp_path)
    sess = load_session(f)
    assert sess is not None
    assert [(t.msg_id, t.role, t.content) for t in sess.turns] == [
        ("img", "user", "look at this\n[image: image/png]"),
        ("tool", "tool", "[image: 2 image results returned by a tool]"),
        ("skill", "user", "Review the diff for regressions"),
        ("lt", "user", "< 10ms p99 target"),
    ]


def test_codex_agents_md_injection_is_not_a_user_turn(tmp_path: Path) -> None:
    path = _codex_fixture(tmp_path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows.insert(
        1,
        {
            "type": "response_item",
            "timestamp": "2026-10-02T12:00:01Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /tmp"}],
            },
        },
    )
    _write_jsonl(path, rows)
    [f] = _find(tmp_path)
    sess = load_session(f)
    assert sess is not None
    assert [t.msg_id for t in sess.turns] == ["cx-1", "cx-2"]


class _FakeServer:
    """The ops a local import calls, answering from what it stored, as the server does."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.imports: list[dict[str, Any]] = []
        self.extracts: list[dict[str, Any]] = []
        self.status_requests: list[dict[str, Any]] = []
        self.stored: dict[str, list[str]] = {}  # agent -> msg_ids stored, oldest first
        self.metadata: dict[str, dict[str, Any]] = {}  # msg_id -> its metadata
        self.queued: list[dict[str, Any]] = []
        self.import_reason = ""  # "deleted" or "logging_disabled" refuses every turn
        self.fail_extract = False
        self.fail_import_of = ""  # a msg_id whose import answers 503

    def urlopen(self, req: Any, timeout: float = 15) -> Any:
        op = req.full_url.rsplit("/v1/", 1)[1]
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.calls.append(op)
        if op == "ops.capabilities":
            return _resp({"ops": [{"name": "conversation.import"}]})
        if op == "conversation.get":
            agent = body["agent"]
            ids = (
                [i for ids in self.stored.values() for i in ids]
                if agent == "*"
                else self.stored.get(agent, [])
            )
            out: dict[str, Any] = {"found": bool(ids), "msg_count": len(ids)}
            if body.get("include_messages"):
                newest = list(reversed(ids))[: body["limit"]]
                out["messages"] = [
                    {"msg_id": i, "metadata": self.metadata.get(i, {})} for i in newest
                ]
            return _resp(out)
        if op == "conversation.import":
            self.imports.append(body)
            if body["msg_id"] == self.fail_import_of:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
            if self.import_reason:
                return _resp({"stored": False, "reason": self.import_reason})
            mine = self.stored.setdefault(body["agent"], [])
            if body["msg_id"] in mine:
                return _resp({"stored": True, "reason": "duplicate"})
            mine.append(body["msg_id"])
            self.metadata[body["msg_id"]] = body.get("metadata", {})
            return _resp({"stored": True, "reason": ""})
        if op == "memory.extraction_status":
            self.status_requests.append(body)
            return _resp(
                {
                    "batches": [
                        b
                        for b in self.queued
                        if body.get("agent", "*") in ("*", b["agent"])
                        and b["session_id"] == body["session_id"]
                    ]
                }
            )
        if op == "memory.set_from_messages":
            if self.fail_extract:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
            self.extracts.append(body)
            self.queued.append(
                {"agent": body["agent"], "session_id": body["session_id"], "status": "pending"}
            )
            return _resp({"deferred": True, "queue_id": "q-1"})
        raise AssertionError(f"unexpected op {op}")


def _resp(payload: dict[str, Any]) -> Any:
    class _Resp:
        status = 200

        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

    return _Resp()


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeServer:
    fake = _FakeServer()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOOM_API_KEY", "test-tok-12345678")
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


def _run(monkeypatch: pytest.MonkeyPatch, *extra: str) -> int:
    argv = ["loom", "ingest-transcript", "--namespace", "team/app", "--project", "my-app"]
    monkeypatch.setattr(sys, "argv", [*argv, *extra])
    return cli_main()


def test_local_import_redacts_and_queues_extraction_before_the_last_turn(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "sk-ant-" + "api03-" + "a" * 24
    _claude_fixture(tmp_path, secret=secret)
    _codex_fixture(tmp_path)

    assert _run(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert "1 session(s) from 1 project(s):" in out
    assert "/tmp/my-app" in out and "/tmp/codex-repo" not in out
    assert "ingested 2 turns from 1 session(s)" in out
    assert [b["msg_id"] for b in server.imports] == ["u-2", "a-1"]
    # The last turn lands only once the session's extraction is queued.
    tail = [c for c in server.calls if c in ("conversation.import", "memory.set_from_messages")]
    assert tail == ["conversation.import", "memory.set_from_messages", "conversation.import"]
    assert all(b["source_class"] == "imported" for b in server.imports)
    assert all(b["thread_id"] == "sess-claude-1" for b in server.imports)
    assert all(b["ts"].startswith("2026-10-01T10:00") for b in server.imports)
    assert all(secret not in b["content"] for b in server.imports)
    assert "[redacted]" in server.imports[0]["content"]
    [ext] = server.extracts
    assert ext["session_id"] == "sess-claude-1"
    assert ext["defer"] is True
    assert ext["observation_date"] == "2026-10-01"
    assert ext["extra_tags"] == ["source:claude-code", "import:local-session", "project:my-app"]
    assert all(secret not in m["content"] for m in ext["messages"])
    # The queue is read across agents, so a batch the plugin queued counts too.
    assert server.status_requests == [
        {
            "org": "dev",
            "namespace": "team/app",
            "agent": "*",
            "session_id": "sess-claude-1",
            "limit": 50,
        }
    ]


def test_a_finished_session_is_not_extracted_again_after_its_batch_expired(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _claude_fixture(tmp_path)
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    server.queued = []  # the queue keeps a batch for 30 days only
    assert _run(monkeypatch, "--yes") == 0
    assert "ingested 0 turns from 0 session(s)" in capsys.readouterr().out
    assert len(server.extracts) == 1


def test_turns_a_session_gained_after_its_import_are_extracted(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _claude_fixture(tmp_path)
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1

    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for i, (kind, text) in enumerate(
        [("user", "And how is the key rotated?"), ("assistant", "A new key is minted weekly.")]
    ):
        rows.append(
            {
                "type": kind,
                "sessionId": "sess-claude-1",
                "uuid": f"later-{i}",
                "timestamp": f"2026-10-03T09:00:0{i}Z",
                "message": {"content": text},
            }
        )
    _write_jsonl(path, rows)
    assert _run(monkeypatch, "--yes") == 0
    assert [m["content"] for m in server.extracts[1]["messages"]] == [
        "And how is the key rotated?",
        "A new key is minted weekly.",
    ]
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 2


def test_a_window_whose_last_write_failed_is_queued_again(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The narrow case the window mark cannot tell apart from a failed POST."""
    _claude_fixture(tmp_path)
    server.fail_import_of = "a-1"
    assert _run(monkeypatch, "--yes") == 6
    assert len(server.extracts) == 1

    server.fail_import_of = ""
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 2
    assert server.metadata["a-1"] == {"import_window_end": True}


def _long_session(base: Path, turns: int) -> Path:
    path = base / ".claude" / "projects" / "-tmp-my-app" / "sess-long.jsonl"
    start = datetime(2026, 10, 1, tzinfo=UTC)
    _write_jsonl(
        path,
        [
            {
                "type": "user" if i % 2 == 0 else "assistant",
                "sessionId": "sess-long",
                "cwd": "/tmp/my-app",
                "uuid": f"t{i:03d}",
                "timestamp": (start + timedelta(seconds=i)).isoformat(),
                "message": {"content": f"turn {i} of the long session about caching"},
            }
            for i in range(turns)
        ],
    )
    return path


def test_a_long_session_is_extracted_in_windows(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_session(tmp_path, 450)
    server.fail_extract = False
    calls = {"n": 0}
    real = server.urlopen

    def fail_second_window(req: Any, timeout: float = 15) -> Any:
        if req.full_url.endswith("/memory.set_from_messages"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
        return real(req, timeout)

    monkeypatch.setattr(urllib.request, "urlopen", fail_second_window)
    assert _run(monkeypatch, "--yes") == 6
    assert [len(e["messages"]) for e in server.extracts] == [200]

    # The rerun resumes at the window whose queueing failed.
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    assert _run(monkeypatch, "--yes") == 0
    sent = [m["content"] for e in server.extracts for m in e["messages"]]
    assert [len(e["messages"]) for e in server.extracts] == [200, 200, 50]
    assert sent == [f"turn {i} of the long session about caching" for i in range(450)]
    assert server.stored["ingest-cli"] == [f"t{i:03d}" for i in range(450)]


def test_a_grown_session_the_plugin_extracts_is_not_extracted(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With recording off the plugin logs no turns but queues every window of the
    session, the turns it gained later included."""
    path = _claude_fixture(tmp_path)
    server.queued = [{"agent": "claude-code", "session_id": "sess-claude-1", "status": "done"}]
    assert _run(monkeypatch, "--yes") == 0
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows += [
        {
            "type": kind,
            "sessionId": "sess-claude-1",
            "uuid": f"later-{i}",
            "timestamp": f"2026-10-03T09:00:0{i}Z",
            "message": {"content": f"a later {kind} turn about rotation"},
        }
        for i, kind in enumerate(("user", "assistant"))
    ]
    _write_jsonl(path, rows)
    assert _run(monkeypatch, "--yes") == 0
    assert server.extracts == []
    assert server.stored["ingest-cli"] == ["u-2", "a-1", "later-0", "later-1"]


def test_thread_id_is_refused_with_project(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claude_fixture(tmp_path)
    assert _run(monkeypatch, "--yes", "--thread-id", "mine") == 4
    assert server.calls == []


def test_a_rerun_after_a_failed_extraction_queues_it(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _claude_fixture(tmp_path)
    server.fail_extract = True
    assert _run(monkeypatch, "--yes") == 6
    assert server.stored == {"ingest-cli": ["u-2"]}  # the window's last turn waits

    server.fail_extract = False
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    assert server.stored == {"ingest-cli": ["u-2", "a-1"]}
    assert "1 queued for extraction" in capsys.readouterr().out


def test_a_session_another_agent_logged_is_skipped(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The plugin logged the session under its own agent and extracted it at its
    end: the import writes no second copy and pays for no second extraction."""
    _claude_fixture(tmp_path)
    server.stored = {"claude-code": ["u-2", "a-1"]}
    assert _run(monkeypatch, "--yes") == 0
    assert "1 already captured by another agent" in capsys.readouterr().out
    assert server.imports == []
    assert server.extracts == []


def test_a_session_the_plugin_extracted_without_recording_is_not_extracted_again(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With recording off the plugin logs no turns but still queues the session's
    extraction under its own agent."""
    _claude_fixture(tmp_path)
    server.queued = [{"agent": "claude-code", "session_id": "sess-claude-1", "status": "done"}]
    assert _run(monkeypatch, "--yes") == 0
    assert server.stored == {"ingest-cli": ["u-2", "a-1"]}
    assert server.extracts == []


def test_a_session_past_retention_is_not_extracted(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _claude_fixture(tmp_path)
    server.import_reason = "deleted"
    assert _run(monkeypatch, "--yes") == 0
    assert "2 turns skipped" in capsys.readouterr().out
    assert server.extracts == []


def test_recording_off_stops_the_import(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _claude_fixture(tmp_path)
    server.import_reason = "logging_disabled"
    assert _run(monkeypatch, "--yes") == 0
    assert "recording is disabled on team/app" in capsys.readouterr().out
    assert len(server.imports) == 1
    assert server.extracts == []


def test_the_import_asks_before_sending(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _claude_fixture(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert _run(monkeypatch) == 4
    assert "requires --yes" in capsys.readouterr().err

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert _run(monkeypatch) == 0
    assert "cancelled; nothing was sent" in capsys.readouterr().out
    assert server.imports == [] and server.extracts == []


def test_dry_run_needs_no_namespace_or_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _claude_fixture(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["loom", "ingest-transcript", "--project", "my-app", "--dry-run"]
    )
    assert cli_main() == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns across 1 session(s) (up to 1 extraction call(s))" in out


def test_security_and_edge_case_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli._transcript_exports import redact_secrets, sanitize_display_title

    # Suffixed secret assignments and Bidi override chars.
    suffixed = "api_key_" + "prod=" + "secret_val_12345"
    assert "secret_val_12345" not in redact_secrets(suffixed)
    assert "‮" not in sanitize_display_title("safe‮evil")

    # Symlinked files and directories are never followed.
    outside = tmp_path / "outside" / "s.jsonl"
    _write_jsonl(outside, [{"type": "user", "uuid": "1", "message": {"content": "secret"}}])
    proj = tmp_path / ".claude" / "projects" / "-tmp-sym"
    proj.mkdir(parents=True)
    (proj / "link.jsonl").symlink_to(outside)
    codex = tmp_path / ".codex" / "sessions"
    codex.mkdir(parents=True)
    (codex / "2026").symlink_to(outside.parent, target_is_directory=True)
    files = _find(tmp_path)
    assert files == []

    # The extraction payload stays under its 120k character cap.
    rows: list[dict[str, Any]] = [
        {
            "type": "user" if i % 2 == 0 else "assistant",
            "uuid": f"m{i}",
            "timestamp": f"2026-10-01T10:01:{i:02d}Z",
            "message": {"content": "x" * 5000},
        }
        for i in range(30)
    ]
    _write_jsonl(proj / "real.jsonl", rows)
    [f] = _find(tmp_path)
    sess = load_session(f)
    assert sess is not None
    for window in extraction_windows(sess.turns):
        assert sum(len(m["content"]) for m in window_messages(window)) <= 120_000

    # An empty --project, and --project with --file, are refused.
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
