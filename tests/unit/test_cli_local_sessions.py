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
from server.cli._transcript_exports import ExportTurn

# Session files the tests write are dated well before "now", so none reads as a
# session still running.
_OLD_MTIME = datetime(2026, 10, 10, tzinfo=UTC).timestamp()


def _write_jsonl(path: Path, rows: list[dict[str, Any]], *, mtime: float = _OLD_MTIME) -> None:
    """Write `rows`, each Claude Code row naming the main-chain row before it as
    its parent, as Claude Code writes them, unless the row names its own; a
    subagent's (sidechain) row is off that chain."""
    prev = None
    for row in rows:
        if "uuid" in row:
            row.setdefault("parentUuid", prev)
            if not row.get("isSidechain"):
                prev = row["uuid"]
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
        # What conversation.get reports; conversation.import refuses an older turn.
        self.retention_cutoff: str | None = None
        self.tombstoned: set[str] = set()  # this importer's deleted msg_ids
        self.refuse: set[str] = set()  # msg_ids the import refuses, unknown to conversation.get
        self.delete_on_import: dict[str, str] = {}  # an imported msg_id -> the one deleted then
        self.asked: list[int] = []  # how many msg_ids each deleted-turn check named
        self.imported_extraction = True  # memory_extract_declared_source_class
        self.clock = 0  # enqueued_at of the next batch, in minutes after the fixture's day

    def urlopen(self, req: Any, timeout: float = 15) -> Any:
        op = req.full_url.rsplit("/v1/", 1)[1]
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.calls.append(op)
        if op == "ops.capabilities":
            return _resp({"ops": [{"name": "conversation.import"}]})
        if op == "conversation.get":
            agent = body["agent"]
            rows = [(a, i) for a, ids in self.stored.items() if agent in ("*", a) for i in ids]
            out: dict[str, Any] = {
                "found": bool(rows),
                "msg_count": len(rows),
                "retention_cutoff": self.retention_cutoff,
                "imported_extraction": self.imported_extraction,
            }
            if body.get("msg_ids") and agent != "*":
                self.asked.append(len(body["msg_ids"]))
                out["deleted_msg_ids"] = sorted(self.tombstoned & set(body["msg_ids"]))
            if body.get("include_messages"):
                start = body.get("offset", 0)
                newest = list(reversed(rows))[start : start + body["limit"]]
                out["messages"] = [
                    {"msg_id": i, "agent": a, "metadata": self.metadata.get(i, {})}
                    for a, i in newest
                ]
            return _resp(out)
        if op == "conversation.import":
            self.imports.append(body)
            if body["msg_id"] == self.fail_import_of:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
            if self.import_reason:
                return _resp({"stored": False, "reason": self.import_reason})
            cutoff = self.retention_cutoff
            expired = cutoff and body.get("ts", "") < cutoff.replace("Z", "+00:00")
            if expired or body["msg_id"] in self.tombstoned | self.refuse:
                return _resp({"stored": False, "reason": "deleted"})
            mine = self.stored.setdefault(body["agent"], [])
            if body["msg_id"] in mine:
                return _resp({"stored": True, "reason": "duplicate"})
            mine.append(body["msg_id"])
            self.metadata[body["msg_id"]] = body.get("metadata", {})
            if body["msg_id"] in self.delete_on_import:
                self.tombstoned.add(self.delete_on_import[body["msg_id"]])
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
                self.batch(body["agent"], body["session_id"], count=len(body["messages"]))
            )
            return _resp({"deferred": True, "queue_id": "q-1"})
        raise AssertionError(f"unexpected op {op}")

    def batch(self, agent: str, session_id: str, at: str = "", *, count: int) -> dict[str, Any]:
        """A queue row as memory.extraction_status lists it, sending the newest
        `count` user and assistant turns before `at`."""
        if not at:
            self.clock += 1
            at = f"2026-10-04T00:{self.clock:02d}:00Z"
        return {
            "agent": agent,
            "session_id": session_id,
            "status": "pending",
            "enqueued_at": at,
            "message_count": count,
        }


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
            "limit": 500,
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
    assert server.metadata["a-1"] == {"import_window_end": "a-1"}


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


def _append_turns(path: Path, *turns: tuple[str, str, str, str]) -> None:
    """Append Claude Code rows `(uuid, type, timestamp, text)` to a session file."""
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows += [
        {
            "type": kind,
            "sessionId": rows[0]["sessionId"],
            "cwd": rows[0]["cwd"],
            "uuid": uuid,
            "timestamp": ts,
            "message": {"content": text},
        }
        for uuid, kind, ts, text in turns
    ]
    _write_jsonl(path, rows)


_LATER = (
    ("later-0", "user", "2026-10-03T09:00:00Z", "And how is the signing key rotated?"),
    ("later-1", "assistant", "2026-10-03T09:00:01Z", "A new signing key is minted weekly."),
)


def test_a_session_the_plugin_extracted_without_recording_is_not_extracted_again(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With recording off the plugin logs no turns but still queues the session's
    extraction under its own agent; a later batch covers the turns gained later."""
    path = _claude_fixture(tmp_path)
    server.queued = [server.batch("claude-code", "sess-claude-1", "2026-10-02T00:00:00Z", count=2)]
    assert _run(monkeypatch, "--yes") == 0
    assert server.stored == {"ingest-cli": ["u-2", "a-1"]}
    assert server.extracts == []

    _append_turns(path, *_LATER)
    server.queued.append(
        server.batch("claude-code", "sess-claude-1", "2026-10-03T10:00:00Z", count=2)
    )
    assert _run(monkeypatch, "--yes") == 0
    assert server.extracts == []
    assert server.stored["ingest-cli"] == ["u-2", "a-1", "later-0", "later-1"]


def test_turns_after_another_agents_last_batch_are_extracted_here(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch the plugin queued at an early Stop covers the turns before it only."""
    path = _claude_fixture(tmp_path)
    _append_turns(path, *_LATER)
    server.queued = [server.batch("claude-code", "sess-claude-1", "2026-10-02T00:00:00Z", count=2)]
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    assert [m["content"] for m in batch["messages"]] == [t[3] for t in _LATER]


def test_turns_the_plugin_did_not_store_are_imported(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin stores a session's turns by their uuid and flushes at most 50 at a
    time, so a session it stored in part has turns only the import can store."""
    _claude_fixture(tmp_path)
    server.stored = {"claude-code": ["u-2"]}
    assert _run(monkeypatch, "--yes") == 0
    assert server.stored["ingest-cli"] == ["a-1"]
    [batch] = server.extracts
    assert [m["role"] for m in batch["messages"]] == ["user", "assistant"]


def test_a_session_the_plugin_logged_under_its_own_ids_is_left_to_it(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client with no readable transcript is logged from hook events, under ids
    no local turn has: the session is the plugin's."""
    _claude_fixture(tmp_path)
    server.stored = {"claude-code": ["sess-claude-1-j0", "sess-claude-1-j1"]}
    assert _run(monkeypatch, "--yes") == 0
    assert "ingest-cli" not in server.stored
    assert server.extracts == []


def test_turns_past_retention_are_not_sent_to_extraction(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_session(tmp_path, 12)
    # A turn within an hour of the cutoff counts as past it: t000 to t005.
    server.retention_cutoff = "2026-09-30T23:00:06Z"
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    sent = [m["content"] for m in batch["messages"]]
    assert sent == [f"turn {i} of the long session about caching" for i in range(6, 12)]


def test_a_rewound_session_imports_its_active_branch_once(tmp_path: Path) -> None:
    """A rewind leaves the abandoned turns in the file and Claude Code can write a
    row twice; the active branch, each turn once, is the conversation."""
    common = {"sessionId": "s-fork", "cwd": "/tmp/fork"}

    def row(uuid: str, parent: str | None, kind: str, text: str, **extra: Any) -> dict[str, Any]:
        return {
            **common,
            **extra,
            "type": kind,
            "uuid": uuid,
            "parentUuid": parent,
            "timestamp": "2026-10-01T10:00:00Z",
            "message": {"content": text},
        }

    _write_jsonl(
        tmp_path / ".claude" / "projects" / "-tmp-fork" / "s-fork.jsonl",
        [
            row("u1", None, "user", "first question"),
            row("a1", "u1", "assistant", "first answer"),
            row("u2", "a1", "user", "abandoned question"),
            row("a2", "u2", "assistant", "abandoned answer"),
            row("u2b", "a1", "user", "edited question"),
            row("a1", "u1", "assistant", "first answer"),
            row("s1", "u2b", "user", "summary of the session", isCompactSummary=True),
            row("a2b", "s1", "assistant", "edited answer"),
        ],
    )
    [f] = _find(tmp_path)
    sess = load_session(f)
    assert sess is not None
    assert [t.msg_id for t in sess.turns] == ["u1", "a1", "u2b", "a2b"]


def test_project_matches_the_escaped_path_discover_prints(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / ".codex" / "sessions" / "2026" / "10" / "03" / "s.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "s1", "cwd": "/tmp/tab\there"}},
            {
                "type": "response_item",
                "timestamp": "2026-10-03T09:00:00Z",
                "payload": {"type": "message", "role": "user", "content": "hello world"},
            },
        ],
    )
    files = _find(tmp_path)
    for needle in ("/tmp/tab\there", "/tmp/tab\\there"):
        matched, _ = filter_sessions(files, projects=[needle], now=datetime.now(UTC))
        assert len(matched) == 1, needle


def test_windows_are_sized_on_the_redacted_text() -> None:
    """Redaction can lengthen a turn (`token=a` becomes `token=[redacted]`)."""
    from server.cli._transcript_exports import redact_head

    def redact(text: str, n: int) -> str:
        return redact_head(text, n)

    turns = [
        ExportTurn(
            msg_id=f"m{i}",
            role="user" if i % 2 == 0 else "assistant",
            content="token=a " * 80,
            ts=None,
        )
        for i in range(400)
    ]
    windows = extraction_windows(turns, redact)
    assert len(windows) > 2
    for w in windows:
        assert sum(len(m["content"]) for m in window_messages(w, redact)) <= 120_000


def test_a_prompt_waiting_for_its_reply_is_extracted_with_it(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _claude_fixture(tmp_path)
    _append_turns(path, _LATER[0])
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    assert "later-0" not in server.stored["ingest-cli"]

    _append_turns(path, _LATER[1])
    assert _run(monkeypatch, "--yes") == 0
    assert [m["content"] for m in server.extracts[1]["messages"]] == [t[3] for t in _LATER]


def test_local_turns_are_stored_whole_and_extracted_as_imported(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 8,000-character cut is an export archive's; a local turn keeps its text."""
    path = _claude_fixture(tmp_path)
    long_answer = "The cache key hashes org, namespace and key. " * 400
    _append_turns(
        path,
        ("long-q", "user", "2026-10-03T09:00:00Z", "Explain the cache key in full."),
        ("long-a", "assistant", "2026-10-03T09:00:01Z", long_answer),
    )
    assert _run(monkeypatch, "--yes") == 0
    sent = {b["msg_id"]: b["content"] for b in server.imports}
    assert sent["long-a"] == long_answer.strip()
    assert all(e["source_class"] == "imported" for e in server.extracts)


def test_window_bounds_stay_within_the_ops_message_limit() -> None:
    from server.cli import _local_sessions
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    [limit] = [
        m.max_length
        for m in MemorySetFromMessagesInput.model_fields["messages"].metadata
        if hasattr(m, "max_length")
    ]
    assert _local_sessions._WINDOW_TURNS <= limit


def test_discover_skips_symlinked_session_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discovery lists the files `--project` imports, so a symlink is in neither."""
    real = _codex_fixture(tmp_path / "elsewhere")
    link = tmp_path / ".codex" / "sessions" / "2026" / "10" / "02" / "linked.jsonl"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["loom", "ingest-transcript", "--discover"])
    assert cli_main() == 0
    assert "No Claude Code or Codex sessions found." in capsys.readouterr().out


def test_prompts_left_after_the_last_mark_wait_for_their_reply(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two prompts after an extracted window, still unanswered, are not a window of
    their own: they are extracted with the reply that follows them."""
    path = _claude_fixture(tmp_path)
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    prompts = (
        ("p-0", "user", "2026-10-03T09:00:00Z", "How is the signing key stored at rest?"),
        ("p-1", "user", "2026-10-03T09:00:01Z", "And who can read it from the vault?"),
    )
    _append_turns(path, *prompts)
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    assert server.stored["ingest-cli"][-1] == "a-1"

    reply = ("r-0", "assistant", "2026-10-03T09:00:02Z", "Encrypted under the KMS key.")
    _append_turns(path, reply)
    assert _run(monkeypatch, "--yes") == 0
    assert [m["content"] for m in server.extracts[1]["messages"]] == [
        *(t[3] for t in prompts),
        reply[3],
    ]


def test_a_reply_the_plugin_stored_marks_the_window_of_the_waiting_prompt(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin stored the reply without queueing it: the prompt, unwritten until
    then, carries the window's mark, so a third run queues nothing."""
    path = _claude_fixture(tmp_path)
    _append_turns(path, _LATER[0])
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1

    _append_turns(path, _LATER[1])
    server.stored["claude-code"] = ["later-1"]
    assert _run(monkeypatch, "--yes") == 0
    assert [m["content"] for m in server.extracts[1]["messages"]] == [t[3] for t in _LATER]
    assert server.metadata["later-0"] == {"import_window_end": "later-1"}

    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 2


def test_a_closing_turn_past_retention_is_never_queued(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin stored the opening turn and the closing one is past the cutoff
    conversation.get reports: nothing is written or queued, on any run."""
    _claude_fixture(tmp_path)
    server.stored = {"claude-code": ["u-2"]}
    server.retention_cutoff = "2026-10-01T09:30:00Z"
    for _ in range(2):
        assert _run(monkeypatch, "--yes") == 0
        assert server.imports == []
        assert server.extracts == []


def test_a_window_whose_own_turns_are_past_retention_is_not_queued_on_any_run(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the plugin's newer turn is inside retention: the window has no turn
    this import may write, so no run queues it and no run leaves it unmarked."""
    path = _claude_fixture(tmp_path)
    _append_turns(path, *_LATER)
    server.stored = {"claude-code": ["later-0", "later-1"]}
    server.retention_cutoff = "2026-10-03T07:00:00Z"
    for _ in range(2):
        assert _run(monkeypatch, "--yes") == 0
        assert server.extracts == []
        assert "ingest-cli" not in server.stored


def test_a_window_whose_queueing_failed_is_queued_by_the_next_run(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark is written only after the window is queued, also when the plugin
    stored every turn but the closing one."""
    _claude_fixture(tmp_path)
    server.stored = {"claude-code": ["u-2"]}
    server.fail_extract = True
    assert _run(monkeypatch, "--yes") != 0
    assert "ingest-cli" not in server.stored
    server.fail_extract = False
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    assert server.metadata["a-1"] == {"import_window_end": "a-1"}
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1


def test_turns_older_than_another_agents_trimmed_batch_are_extracted_here(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin's batch at session end sent the newest 200 turns of 202: the first
    two precede it but were never extracted."""
    _long_session(tmp_path, 202)
    server.queued = [server.batch("claude-code", "sess-long", "2026-10-02T00:00:00Z", count=200)]
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    assert [m["content"] for m in batch["messages"]] == [
        f"turn {i} of the long session about caching" for i in range(2)
    ]
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1


def test_a_tombstoned_turn_alone_is_left_out_of_extraction(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted turn in the middle of a live window is refused; its neighbours,
    the plugin's and this run's, are still extracted."""
    _long_session(tmp_path, 12)
    server.stored = {"claude-code": ["t000", "t001", "t002"]}
    server.tombstoned = {"t005"}
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    sent = [m["content"] for m in batch["messages"]]
    assert sent == [f"turn {i} of the long session about caching" for i in range(12) if i != 5]


def test_deleted_turns_of_a_long_thread_are_all_found(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server answers for the ids it is asked about, in as many requests as the
    session needs, so a deleted turn far into a long thread is not extracted."""
    _long_session(tmp_path, 2100)
    server.tombstoned = {"t001", "t1500", "t2098"}
    assert _run(monkeypatch, "--yes") == 0
    # The first check names every turn in chunks; each of the eleven windows is then
    # asked once for the turns it would extract, a deleted turn left out.
    assert server.asked == [1000, 1000, 100, 199, *[200] * 6, 199, 200, 200, 99]
    sent = [m["content"] for b in server.extracts for m in b["messages"]]
    assert len(sent) == 2097
    for gone in (1, 1500, 2098):
        assert f"turn {gone} of the long session about caching" not in sent


def test_a_short_tail_padded_by_turns_another_agent_extracted_waits(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three of four turns went to the plugin's batch: the one left is too little to
    extract, so the window is neither queued nor marked, and a later run can join it
    with the turns that follow."""
    _long_session(tmp_path, 4)
    server.queued.append(server.batch("claude-code", "sess-long", count=3))
    assert _run(monkeypatch, "--yes") == 0
    assert server.extracts == []
    assert server.imports == []


def test_a_window_left_too_little_by_another_agents_batch_joins_the_next(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin's batch sent all of the first window but its first turn: the turn is
    too little to extract alone, so the window is not marked past it, and it is
    extracted with the next window's turns."""
    _long_session(tmp_path, 400)
    # t000..t199 are at or before 00:03:19; the batch holds the newest 199 of them.
    server.queued.append(
        server.batch("claude-code", "sess-long", "2026-10-01T00:03:19Z", count=199)
    )
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    sent = [m["content"] for m in batch["messages"]]
    assert sent[0] == "turn 0 of the long session about caching"
    assert len(sent) == 201
    assert sent[-1] == "turn 399 of the long session about caching"
    assert len(server.stored["ingest-cli"]) == 400

    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1


def test_windows_too_big_to_carry_are_marked_not_chained(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three windows of assistant turns only have no prompt to extract from and are too
    big to join one another (a request holds 400 messages): the first two are stored and
    marked, the closing one waits as any too-little closing window does, nothing is
    queued, and a rerun writes nothing."""
    start = datetime(2026, 10, 1, tzinfo=UTC)
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "-tmp-my-app" / "sess-long.jsonl",
        [
            {
                "type": "assistant",
                "sessionId": "sess-long",
                "cwd": "/tmp/my-app",
                "uuid": f"t{i:03d}",
                "timestamp": (start + timedelta(seconds=i)).isoformat(),
                "message": {"content": f"step {i} of the run, working through the cache code"},
            }
            for i in range(600)
        ],
    )
    assert _run(monkeypatch, "--yes") == 0
    assert server.extracts == []
    assert len(server.stored["ingest-cli"]) == 400
    imports = len(server.imports)

    assert _run(monkeypatch, "--yes") == 0
    assert len(server.imports) == imports
    assert server.extracts == []


def test_a_closing_reply_is_stored_when_the_server_refuses_an_earlier_turn(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server refuses the prompt while the closing reply is fine: what is left is
    too little to extract, but the reply is stored, unmarked, and nothing is queued."""
    _long_session(tmp_path, 2)
    server.refuse = {"t000"}
    assert _run(monkeypatch, "--yes") == 0
    assert server.stored["ingest-cli"] == ["t001"]
    assert server.metadata["t001"] == {}
    assert server.extracts == []


def test_a_turn_deleted_while_the_earlier_turns_are_stored_is_not_extracted(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner deletes the closing reply after the first deleted-turn lookup, while
    the opening turns are stored: the window is queued without it, and its import,
    which the server refuses, leaves the window unmarked."""
    _long_session(tmp_path, 6)
    server.delete_on_import = {"t000": "t005"}
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    sent = [m["content"] for m in batch["messages"]]
    assert len(sent) == 5
    assert "turn 5 of the long session about caching" not in sent
    assert "t005" not in server.stored["ingest-cli"]
    assert all(not m.get("import_window_end") for m in server.metadata.values())


def test_a_wildcard_agent_is_refused(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`-` and `*` read every agent's turns, so the import could not find its own
    deleted turns: it asks for one concrete agent and calls nothing."""
    _claude_fixture(tmp_path)
    for agent in ("-", "*"):
        assert _run(monkeypatch, "--yes", "--agent", agent) == 4
        assert "--agent must name one agent" in capsys.readouterr().err
    assert server.calls == []


def test_a_captured_session_asks_for_no_deleted_turns(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session the plugin logged is left to it before any deleted-turn lookup."""
    _long_session(tmp_path, 4)
    server.stored = {"claude-code": ["t000", "t001", "t002", "t003"]}
    assert _run(monkeypatch, "--yes") == 0
    assert server.asked == []
    assert server.imports == []


def test_a_closing_window_large_enough_only_with_expired_turns_waits(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the cutoff, the opening prompt leaves the reply too little to extract:
    nothing is written or marked, and the reply is extracted with later turns."""
    path = _claude_fixture(tmp_path)
    server.retention_cutoff = "2026-10-01T09:00:08Z"
    assert _run(monkeypatch, "--yes") == 0
    assert server.imports == []
    assert server.extracts == []

    _append_turns(path, *_LATER)
    assert _run(monkeypatch, "--yes") == 0
    [batch] = server.extracts
    assert [m["content"] for m in batch["messages"]] == [
        "It hashes (org, namespace, key).",
        *(t[3] for t in _LATER),
    ]


def test_nothing_is_imported_until_the_server_keeps_the_imported_class(
    tmp_path: Path,
    server: _FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Off, a replica of any build may extract the windows as `extracted`."""
    _claude_fixture(tmp_path)
    server.imported_extraction = False
    assert _run(monkeypatch, "--yes") == 4
    assert server.imports == []
    assert server.extracts == []
    assert "memory_extract_declared_source_class" in capsys.readouterr().err


def test_a_deleted_closing_reply_is_not_extracted_again(
    tmp_path: Path, server: _FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply that carried the window's mark is deleted: a rerun neither queues
    the window again nor writes the reply."""
    _claude_fixture(tmp_path)
    assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    server.stored["ingest-cli"].remove("a-1")
    server.tombstoned.add("a-1")
    imports = len(server.imports)

    for _ in range(2):
        assert _run(monkeypatch, "--yes") == 0
    assert len(server.extracts) == 1
    assert server.imports[imports:] == []
