"""`loom ingest-transcript`: the default thread follows the file's path, each
turn's msg_id follows its content so a re-ingest adds only new turns, a dry
run prints sizes and never the text, and an HTTP error prints Loom's code and
message, never the raw body."""

from __future__ import annotations

import argparse
import io
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from server.cli import shell


class _Resp:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self._payload = payload or {}

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()


class _Server:
    """conversation.append's dedup: a (thread_id, msg_id) that landed is skipped."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.recording = True

    def urlopen(self, req: Any, timeout: float = 0) -> _Resp:
        if req.full_url.endswith("/v1/ops.capabilities"):
            return _Resp({"ops": [{"name": "conversation.import"}]})
        body = json.loads(req.data)
        if not self.recording:
            return _Resp({"stored": False, "reason": "logging_disabled"})
        key = (body["thread_id"], body["msg_id"])
        duplicate = key in self.rows
        self.rows.setdefault(key, body)
        return _Resp({"stored": True, "reason": "duplicate" if duplicate else ""})


def _args(src: Path, **kw: Any) -> argparse.Namespace:
    base = {
        "server_url": "http://x",
        "token": "t",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "thread_id": None,
        "file": str(src),
        "dry_run": False,
    }
    return argparse.Namespace(**{**base, **kw})


def _write(src: Path, turns: list[tuple[str, str]]) -> None:
    src.write_text(json.dumps([{"role": r, "content": c} for r, c in turns]))


def test_reingesting_an_edited_file_adds_only_the_new_turns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi"), ("assistant", "ok"), ("user", "bye"), ("assistant", "ok")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 4  # the two identical "ok" turns stay distinct
    assert "ingested 4 turns" in capsys.readouterr().out

    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 4
    assert "ingested 0 turns" in capsys.readouterr().out  # a rerun writes nothing new

    # Edited: a turn inserted mid-file, the mtime moved. Same thread, one new row.
    _write(
        src,
        [
            ("user", "hi"),
            ("user", "wait"),
            ("assistant", "ok"),
            ("user", "bye"),
            ("assistant", "ok"),
        ],
    )
    os.utime(src, ns=(1, 1))
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert len(server.rows) == 5
    assert len({thread for thread, _ in server.rows}) == 1
    assert {b["content"] for b in server.rows.values()} == {"hi", "wait", "ok", "bye"}


def _write_as(src: Path, turns: list[tuple[str, str]]) -> None:
    """The turns as a markdown file or a JSON array, by the file's suffix."""
    if src.suffix == ".md":
        src.write_text("\n".join(f"# {r}\n{c}\n" for r, c in turns))
    else:
        _write(src, turns)


@pytest.mark.parametrize("name", ["chat.json", "chat.md"])
def test_an_edited_file_reports_its_new_turns_apart_from_the_stored_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    src = tmp_path / name
    _write_as(src, [("user", "hi"), ("assistant", "ok")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    capsys.readouterr()
    _write_as(src, [("user", "hi"), ("assistant", "ok"), ("user", "more")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    assert "ingested 1 turns" in capsys.readouterr().out
    assert len(server.rows) == 3


@pytest.mark.parametrize("name", ["chat.json", "chat.md"])
def test_a_namespace_that_records_nothing_stops_the_file_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    server = _Server()
    server.recording = False
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    src = tmp_path / name
    _write_as(src, [("user", "hi"), ("assistant", "ok")])
    assert shell._cmd_ingest_transcript(_args(src)) == 0
    out = capsys.readouterr().out
    assert "recording is disabled on n; stopped after 0 turn(s)" in out
    assert "ingested" not in out
    assert server.rows == {}


def test_the_default_thread_is_the_resolved_path_and_the_flag_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(Path("chat.json"))) == 0
    assert shell._cmd_ingest_transcript(_args(src, thread_id="mine")) == 0
    assert {thread for thread, _ in server.rows} == {
        shell._default_thread_id(src.resolve()),
        "mine",
    }


def test_dry_run_prints_counts_and_sizes_never_the_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "chat.md"
    src.write_text("# user\nsecret-plan-alpha\n# assistant\nnoted é\n")
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "secret-plan-alpha" not in out and "noted" not in out
    assert "would ingest 2 turns" in out
    assert "[0] 17 bytes" in out and "[1] 8 bytes" in out


@pytest.mark.parametrize(
    ("body", "want"),
    [
        (
            {"detail": {"code": "forbidden", "message": "no writer grant on n"}},
            "HTTP 403 forbidden: no writer grant on n",
        ),
        ({"detail": [{"msg": "Field required", "input": "hi"}]}, "HTTP 403 validation_error"),
        ({"detail": "x" * 500}, "HTTP 403 Forbidden: " + "x" * 200),
    ],
)
def test_an_http_error_prints_the_loom_code_and_message_not_the_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: dict[str, Any],
    want: str,
) -> None:
    raw = json.dumps({**body, "echo": "secret-plan-alpha"}).encode()

    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError("http://x", 403, "Forbidden", {}, io.BytesIO(raw))  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(src)) == 6
    err = capsys.readouterr().err.strip()
    assert err.startswith(f"ERROR: turn 0 failed: {want}")
    assert "secret-plan-alpha" not in err and len(err.splitlines()) == 1
    assert len(err) <= len("ERROR: turn 0 failed: HTTP 403 validation_error: ") + 200


def test_an_unparseable_error_body_prints_the_status_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.HTTPError(
            "http://x",
            502,
            "Bad Gateway",
            {},  # type: ignore[arg-type]
            io.BytesIO(b"<html>upstream secret-plan-alpha</html>"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    src = tmp_path / "chat.json"
    _write(src, [("user", "hi")])
    assert shell._cmd_ingest_transcript(_args(src)) == 6
    assert capsys.readouterr().err.strip() == "ERROR: turn 0 failed: HTTP 502 Bad Gateway"


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_claude_jsonl_parsing_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "sess.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:00Z",
                "isMeta": True,
                "message": {"role": "user", "content": "caveat"},
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:01Z",
                "message": {"role": "user", "content": "<command-name>/help</command-name>"},
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:02Z",
                "message": {"role": "user", "content": "how do we deploy?"},
            },
            {
                "type": "assistant",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:05Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                        {"type": "text", "text": "Run make deploy."},
                    ],
                },
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "cwd": "/tmp/my-app",
                "timestamp": "2026-11-01T10:00:06Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                },
            },
            {
                "type": "user",
                "sessionId": "claude-s1",
                "isSidechain": True,
                "timestamp": "2026-11-01T10:00:07Z",
                "message": {"role": "user", "content": "subagent prompt"},
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out
    assert "how do we deploy?" not in out


def test_codex_jsonl_parsing_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "rollout-1.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-02T09:00:00Z",
                "payload": {"id": "codex-s1", "cwd": "/tmp/codex-proj"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<environment_context>...</environment_context>",
                        }
                    ],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:02Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "fix the parser"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-02T09:00:04Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Patched the parser."}],
                },
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out
    assert "fix the parser" not in out


def test_discover_lists_claude_and_codex_sessions_by_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("discover must not call network")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    monkeypatch.setenv("HOME", str(tmp_path))

    claude_file = tmp_path / ".claude" / "projects" / "proj-a" / "s1.jsonl"
    _write_jsonl(
        claude_file,
        [
            {
                "type": "user",
                "sessionId": "c1",
                "cwd": "/work/alpha",
                "timestamp": "2026-10-10T12:00:00Z",
                "message": {"role": "user", "content": "hello"},
            }
        ],
    )
    codex_file = tmp_path / ".codex" / "sessions" / "2026" / "11" / "05" / "rollout.jsonl"
    _write_jsonl(
        codex_file,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-05T08:00:00Z",
                "payload": {"id": "x1", "cwd": "/work/alpha"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-05T08:01:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "world"}],
                },
            },
        ],
    )
    claude_before = claude_file.read_bytes()
    codex_before = codex_file.read_bytes()

    ns = argparse.Namespace(
        discover=True,
        namespace=None,
        file=None,
        token=None,
        server_url="http://x",
        org="",
        agent="ingest-cli",
        thread_id=None,
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(ns) == 0
    out = capsys.readouterr().out
    assert "/work/alpha" in out
    assert "claude, codex" in out
    assert "2 session(s)" in out
    assert "2026-10-10..2026-11-05" in out
    assert claude_file.read_bytes() == claude_before
    assert codex_file.read_bytes() == codex_before


def test_injected_tags_stripped_without_dropping_real_prompts_or_xml_replies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_call(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry run wrote")

    monkeypatch.setattr(urllib.request, "urlopen", _no_call)
    src = tmp_path / "mixed.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "session_meta",
                "timestamp": "2026-11-03T10:00:00Z",
                "payload": {"id": "mix-1", "cwd": "/tmp/p"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-03T10:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<environment_context>cwd=/tmp/p</environment_context>",
                        },
                        {"type": "input_text", "text": "render an HTML snippet"},
                    ],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-03T10:00:02Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "<div>hello</div>"}],
                },
            },
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "would ingest 2 turns" in out


def test_empty_jsonl_reports_jsonl_specific_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "empty.jsonl"
    src.write_text('{"type": "unknown"}\n', encoding="utf-8")
    assert shell._cmd_ingest_transcript(_args(src)) == 5
    err = capsys.readouterr().err
    assert "Claude Code or Codex JSONL session file" in err


def test_jsonl_file_ingest_redacts_secrets_in_outgoing_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    srv = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    src = tmp_path / "secret.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "s-sec",
                "cwd": "/tmp/p",
                "timestamp": "2026-11-03T10:00:00Z",
                "message": {
                    "role": "user",
                    "content": (
                        "use éghp_12345678901234567890123456é, éBearer supersecret, "
                        "Bearer\u00a0nbspsecret, Authorization: Basic\u00a0dXNlcjpwYXNz, "
                        'token=\u00a0assignsecret, password="abc\\"tail_secret", '
                        "secret='xyz\\'tail_single', and passwd=abc\\tail_backslash"
                    ),
                },
            }
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    assert len(srv.rows) == 1
    sent = next(iter(srv.rows.values()))["content"]
    assert "[redacted]" in sent
    assert "ghp_12345678901234567890123456" not in sent
    assert "supersecret" not in sent
    assert "nbspsecret" not in sent
    assert "dXNlcjpwYXNz" not in sent
    assert "assignsecret" not in sent
    assert "tail_secret" not in sent
    assert "tail_single" not in sent
    assert "tail_backslash" not in sent


def test_jsonl_file_ingest_is_an_import_that_counts_only_stored_turns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A session `.jsonl` goes through conversation.import with the `imported` class and
    each turn's own time; a re-run stores nothing and says so."""
    ops: list[str] = []
    bodies: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    class _Answer:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> _Answer:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode()

    def urlopen(req: Any, timeout: float = 0) -> _Answer:
        op = req.full_url.rsplit("/v1/", 1)[1]
        if op == "ops.capabilities":
            return _Answer({"ops": [{"name": "conversation.import"}]})
        ops.append(op)
        body = json.loads(req.data)
        bodies.append(body)
        key = (body["thread_id"], body["msg_id"])
        duplicate = key in seen
        seen.add(key)
        return _Answer({"stored": True, "reason": "duplicate" if duplicate else ""})

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    src = tmp_path / "sess.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": role,
                "sessionId": "s-imp",
                "cwd": "/tmp/p",
                "timestamp": f"2026-11-03T10:00:0{i}Z",
                "message": {"role": role, "content": f"turn {i} says something useful"},
            }
            for i, role in enumerate(("user", "assistant"))
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    assert "ingested 2 turns" in capsys.readouterr().out
    assert set(ops) == {"conversation.import"}
    assert [b["source_class"] for b in bodies] == ["imported", "imported"]
    assert [b["ts"][:19] for b in bodies] == ["2026-11-03T10:00:00", "2026-11-03T10:00:01"]

    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    assert "ingested 0 turns" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    [
        '{\n  "password":\n    "json_next_line_secret",\n  "ok": 1\n}',
        '{\n  "password":\n\n    "json_blank_line_secret",\n  "ok": 1\n}',
        '{\r  "password":\r    "json_lone_cr_secret",\r  "ok": 1\r}',
        'password="lone_backslash_eol_secret\\\nnext line',
        'password="lone_backslash_eof_secret\\',
    ],
    ids=[
        "value-on-next-line",
        "value-after-blank-line",
        "value-after-lone-cr",
        "backslash-at-eol",
        "backslash-at-eof",
    ],
)
def test_jsonl_upload_omits_values_split_from_their_key_or_cut_at_a_backslash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
) -> None:
    srv = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", srv.urlopen)
    src = tmp_path / "secret.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "sessionId": "s-sec2",
                "cwd": "/tmp/p",
                "timestamp": "2026-11-03T10:00:00Z",
                "message": {"role": "user", "content": content},
            }
        ],
    )
    assert shell._cmd_ingest_transcript(_args(src, token="tok-12345678")) == 0
    sent = next(iter(srv.rows.values()))["content"]
    assert "_secret" not in sent
    assert "[redacted]" in sent


def test_claude_jsonl_follows_active_branch_and_dedups_replayed_uuids(tmp_path: Path) -> None:
    from server.cli._transcripts import parse_claude_jsonl

    src = tmp_path / "rewound.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-rew",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "uuid": "a1-rewound",
                "parentUuid": "u1",
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "abandoned"}],
                },
            },
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "uuid": "a2-live",
                "parentUuid": "u1",
                "sessionId": "s-rew",
                "timestamp": "2026-12-01T10:00:02Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "kept"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess.turns] == ["start", "kept"]


def test_discover_sorts_undated_projects_after_dated_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.cli._local_sessions import discover_projects

    monkeypatch.setenv("HOME", str(tmp_path))
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "undated" / "s1.jsonl",
        [{"type": "user", "cwd": "/work/undated", "message": {"role": "user", "content": "hi"}}],
    )
    _write_jsonl(
        tmp_path / ".claude" / "projects" / "dated" / "s2.jsonl",
        [
            {
                "type": "user",
                "cwd": "/work/dated",
                "timestamp": "2026-11-01T10:00:00Z",
                "message": {"role": "user", "content": "hello"},
            }
        ],
    )
    summaries = discover_projects()
    assert [s.project for s in summaries] == ["/work/dated", "/work/undated"]


def test_claude_jsonl_follows_logical_parent_uuid_across_compaction(tmp_path: Path) -> None:
    from server.cli._transcripts import parse_claude_jsonl

    src = tmp_path / "compacted.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-cmp",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "before compaction"},
            },
            {
                "type": "system",
                "uuid": "compact-1",
                "parentUuid": None,
                "logicalParentUuid": "u1",
                "sessionId": "s-cmp",
                "timestamp": "2026-12-01T10:01:00Z",
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "compact-1",
                "sessionId": "s-cmp",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "after"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess.turns] == ["before compaction", "after"]


def test_claude_jsonl_follows_leaf_uuid_after_rewind(tmp_path: Path) -> None:
    from server.cli._transcripts import parse_claude_jsonl

    src = tmp_path / "rewound-tip.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-leaf",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "s-leaf",
                "timestamp": "2026-12-01T10:00:05Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "discarded"}],
                },
            },
            {
                "type": "last-prompt",
                "leafUuid": "u1",
                "sessionId": "s-leaf",
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess.turns] == ["first"]


def test_claude_jsonl_does_not_truncate_turns_appended_after_leaf_uuid(tmp_path: Path) -> None:
    from server.cli._transcripts import parse_claude_jsonl

    src = tmp_path / "post-summary.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-post",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "first"},
            },
            {"type": "summary", "leafUuid": "u1", "sessionId": "s-post"},
            {
                "type": "user",
                "uuid": "u2",
                "parentUuid": "u1",
                "sessionId": "s-post",
                "timestamp": "2026-12-01T10:01:00Z",
                "message": {"role": "user", "content": "second"},
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "u2",
                "sessionId": "s-post",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess.turns] == ["first", "second", "reply"]


def test_claude_jsonl_falls_back_to_logical_parent_when_physical_parent_missing(
    tmp_path: Path,
) -> None:
    from server.cli._transcripts import parse_claude_jsonl

    src = tmp_path / "missing-phys-parent.jsonl"
    _write_jsonl(
        src,
        [
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": None,
                "sessionId": "s-mp",
                "cwd": "/tmp/p",
                "timestamp": "2026-12-01T10:00:00Z",
                "message": {"role": "user", "content": "recovered"},
            },
            {
                "type": "assistant",
                "uuid": "a2",
                "parentUuid": "missing-uuid",
                "logicalParentUuid": "u1",
                "sessionId": "s-mp",
                "timestamp": "2026-12-01T10:02:00Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "after"}]},
            },
        ],
    )
    sess = parse_claude_jsonl(src)
    assert sess is not None
    assert [t.content for t in sess.turns] == ["recovered", "after"]
