"""Builders of the stores coding tools keep their sessions in, for import tests: each
writes what the tool writes, in `tmp_path`, with distinct increasing millisecond times.
No binary store is committed: SQLite stores are built with `sqlite3`."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

Turns = Sequence[tuple[str, str]]  # (role, text)

_CLIENT_ENV = (
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "GEMINI_CLI_HOME",
    "COPILOT_HOME",
    "OPENCODE_DB",
    "CURSOR_CONFIG_DIR",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "APPDATA",
    "TMPDIR",
    # what the run ledger's namespace and the token are resolved from
    "LOOM_NAMESPACE",
    "LOOM_PROJECT_SCOPE",
    "LOOM_PROJECT_NAME",
    "LOOM_CONFIG_FILE",
    "LOOM_API_KEY",
    "LOOM_API_KEY_FILE",
    "LOOM_CLIENT_ID",
    "LOOM_WORKLOAD_TOKEN",
    "LOOM_WORKLOAD_TOKEN_FILE",
)


def clean_client_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A private home and temp directory, with no client or Loom variable set."""
    for name in _CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    return home


def times(n: int, start: datetime | None = None) -> list[datetime]:
    """`n` distinct increasing times, a second apart, from `start` (a day ago)."""
    first = (start or datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0)
    return [first + timedelta(seconds=i) for i in range(n)]


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _write_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def write_claude_session(
    home: Path,
    session_id: str,
    turns: Turns,
    *,
    cwd: str = "/work/app",
    start: datetime | None = None,
    config_dir: Path | None = None,
) -> Path:
    root = (config_dir or home / ".claude") / "projects" / cwd.replace("/", "-")
    records = []
    parent = None
    for i, ((role, text), at) in enumerate(zip(turns, times(len(turns), start), strict=True)):
        uid = f"{session_id}-u{i}"
        content: Any = text if role == "user" else [{"type": "text", "text": text}]
        records.append(
            {
                "type": role,
                "uuid": uid,
                "parentUuid": parent,
                "sessionId": session_id,
                "cwd": cwd,
                "timestamp": iso(at),
                "message": {"role": role, "content": content},
            }
        )
        parent = uid
    return _write_jsonl(root / f"{session_id}.jsonl", records)


def write_codex_session(
    home: Path,
    session_id: str,
    turns: Turns,
    *,
    cwd: str = "/work/app",
    start: datetime | None = None,
    codex_home: Path | None = None,
) -> Path:
    at = times(len(turns) + 1, start)
    root = (codex_home or home / ".codex") / "sessions" / "2026" / "12" / "01"
    records: list[dict[str, Any]] = [
        {"type": "session_meta", "timestamp": iso(at[0]), "payload": {"id": session_id, "cwd": cwd}}
    ]
    for (role, text), t in zip(turns, at[1:], strict=True):
        kind = "input_text" if role == "user" else "output_text"
        records.append(
            {
                "type": "response_item",
                "timestamp": iso(t),
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"type": kind, "text": text}],
                },
            }
        )
    return _write_jsonl(root / f"rollout-{session_id}.jsonl", records)


def project_hash(project: str) -> str:
    return hashlib.sha256(project.encode()).hexdigest()


def gemini_messages(turns: Turns, start: datetime | None = None) -> list[dict[str, Any]]:
    return [
        {
            "id": f"m{i}",
            "timestamp": iso(at),
            "type": "user" if role == "user" else "gemini",
            "content": text,
        }
        for i, ((role, text), at) in enumerate(zip(turns, times(len(turns), start), strict=True))
    ]


def write_gemini_json(
    root: Path,
    folder: str,
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    project: str = "/work/app",
    **header: Any,
) -> Path:
    path = root / "tmp" / folder / "chats" / f"session-{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamps = [m["timestamp"] for m in messages if "timestamp" in m]
    data = {
        "sessionId": session_id,
        "projectHash": project_hash(project),
        "startTime": stamps[0] if stamps else "",
        "lastUpdated": stamps[-1] if stamps else "",
        "messages": messages,
        **header,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_gemini_jsonl(
    root: Path, folder: str, session_id: str, lines: Sequence[dict[str, Any]]
) -> Path:
    """A chat log: `lines` after a header line naming the session."""
    header = {"sessionId": session_id, "projectHash": project_hash("/work/app")}
    path = root / "tmp" / folder / "chats" / f"session-{session_id}.jsonl"
    return _write_jsonl(path, [header, *lines])


def write_gemini_registry(
    root: Path, folder: str, project: str, *, project_root_file: bool = True
) -> None:
    """Where Gemini CLI records which project a `tmp/<folder>` belongs to: the folder's
    `.project_root` file, and `projects.json` (path -> folder name)."""
    (root / "tmp" / folder).mkdir(parents=True, exist_ok=True)
    if project_root_file:
        (root / "tmp" / folder / ".project_root").write_text(project, encoding="utf-8")
    registry = root / "projects.json"
    data = json.loads(registry.read_text()) if registry.exists() else {"projects": {}}
    data["projects"][project] = folder
    registry.write_text(json.dumps(data), encoding="utf-8")


@dataclass
class OcMessage:
    id: str
    role: str
    text: str
    at: datetime
    completed: bool = True
    summary: bool = False


@dataclass
class OcSession:
    id: str
    directory: str
    messages: list[OcMessage] = field(default_factory=list)
    parent: str = ""


def oc_session(sid: str, turns: Turns, *, directory: str = "/work/app", **kw: Any) -> OcSession:
    at = times(len(turns), kw.pop("start", None))
    msgs = [
        OcMessage(f"{sid}-m{i}", role, text, t)
        for i, ((role, text), t) in enumerate(zip(turns, at, strict=True))
    ]
    return OcSession(sid, directory, msgs, **kw)


def _times_of(s: OcSession) -> tuple[int, int]:
    stamps = [ms(m.at) for m in s.messages] or [ms(datetime.now(UTC))]
    return stamps[0], stamps[-1]


def _v2(conn: sqlite3.Connection, sessions: Sequence[OcSession], parts: bool) -> None:
    conn.execute(
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, title TEXT,"
        " parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,"
        " seq INTEGER, time_created INTEGER, data TEXT)"
    )
    if parts:
        conn.execute(
            "CREATE TABLE session_part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,"
            " type TEXT, ordinal INTEGER, data TEXT)"
        )
    for s in sessions:
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
            (s.id, s.directory, "t", s.parent or None, *_times_of(s)),
        )
        for seq, m in enumerate(s.messages):
            data: dict[str, Any] = {"time": {"created": ms(m.at)}}
            if m.role == "user":
                data["text"] = m.text
            else:
                if m.completed:
                    data["time"]["completed"] = ms(m.at) + 500
                if not parts:
                    data["content"] = [{"type": "text", "text": m.text}]
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                (m.id, s.id, m.role, seq, ms(m.at), json.dumps(data)),
            )
            if parts and m.role == "assistant":
                for ordinal, piece in enumerate(m.text.split("\n\n")):
                    conn.execute(
                        "INSERT INTO session_part VALUES (?, ?, ?, 'text', ?, ?)",
                        (f"{m.id}-p{ordinal}", m.id, s.id, ordinal, json.dumps({"text": piece})),
                    )


def _v1(conn: sqlite3.Connection, sessions: Sequence[OcSession]) -> None:
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT,"
        " parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
        " data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT)"
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
            (s.id, s.directory, "t", s.parent or None, *_times_of(s)),
        )
        for m in s.messages:
            data = {"role": m.role, "time": {"created": ms(m.at)}, "summary": m.summary}
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?)",
                (m.id, s.id, ms(m.at), json.dumps(data)),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?)",
                (f"{m.id}-p", m.id, s.id, json.dumps({"type": "text", "text": m.text})),
            )


def write_opencode_db(
    path: Path,
    *,
    v1: Sequence[OcSession] = (),
    v2: Sequence[OcSession] = (),
    parts: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if v2:
            _v2(conn, v2, parts)
        if v1:
            _v1(conn, v1)
        conn.commit()
    finally:
        conn.close()
    return path


def write_opencode_tree(data_dir: Path, sessions: Sequence[OcSession]) -> None:
    """opencode's JSON storage: session/<project>/<id>.json, message/<id>/, part/<id>/."""
    storage = data_dir / "storage"
    for s in sessions:
        first, last = _times_of(s)
        info = {
            "id": s.id,
            "directory": s.directory,
            "parentID": s.parent or None,
            "time": {"created": first, "updated": last},
        }
        _write_json(storage / "session" / "proj" / f"{s.id}.json", info)
        for m in s.messages:
            message = {"id": m.id, "sessionID": s.id, "role": m.role, "time": {"created": ms(m.at)}}
            _write_json(storage / "message" / s.id / f"{m.id}.json", message)
            part = {"id": f"{m.id}-p", "messageID": m.id, "type": "text", "text": m.text}
            _write_json(storage / "part" / m.id / f"{m.id}-p.json", part)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_session_record(
    home: Path,
    session_id: str,
    *,
    spans: Sequence[tuple[int, int | None]] = (),
    ever_off: bool | None = None,
    inherited_before_ms: int = 0,
    **extra: Any,
) -> Path:
    """The plugin's session record (lib/session-lineage.mjs), as it writes it: a private
    file in a private folder."""
    from server.cli.client_state import session_record_path

    path = session_record_path(session_id, home=home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "v": 1,
        "session": session_id,
        "lineage": session_id.lower(),
        "parent": "",
        "client": "claude-code",
        "transcript": "",
        "started_ms": 0,
        "off": bool(spans and spans[-1][1] is None),
        "ever_off": bool(spans) if ever_off is None else ever_off,
        "spans": [list(s) for s in spans],
        "inherited_before_ms": inherited_before_ms,
        "no_recall": {"turn": "", "at_ms": 0},
        "carried": "",
        "closes": [],
        **extra,
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    os.chmod(path, 0o600)
    return path
