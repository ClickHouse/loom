"""Read-only discovery and parsing for local Claude Code and Codex sessions.

Scans `~/.claude/projects/<project>/*.jsonl` and `~/.codex/sessions/**/*.jsonl`
without modifying or deleting any source files.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from server.cli._transcript_exports import (
    ExportTurn,
    _normalize_turn_timestamps,
    _parse_epoch_ts,
    _parse_iso_ts,
    sanitize_display_title,
)

SessionSource = Literal["claude-code", "codex"]

_HARNESS_TAG_RE = re.compile(
    r"^<(?:system-reminder|command-name|command-message|command-args|"
    r"local-command-stdout|user_instructions|environment_context)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LocalSession:
    """A parsed local Claude Code or Codex session."""

    session_id: str
    source: SessionSource
    project: str
    project_key: str
    path: Path
    size_bytes: int
    started_at: datetime | None
    ended_at: datetime | None
    turns: tuple[ExportTurn, ...]


@dataclass(frozen=True)
class ProjectSummary:
    """Aggregated `--discover` summary for one project + source."""

    source: SessionSource
    project: str
    project_key: str
    session_count: int
    total_bytes: int
    earliest: datetime | None
    latest: datetime | None


def _parse_ts(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _parse_epoch_ts(raw)
    return _parse_iso_ts(raw)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block:
                parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text"):
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
    return "\n".join(parts)


def _tool_image_turn(content: list[Any]) -> str | None:
    """Match plugin `toolImageTurn`: emit one placeholder when a tool_result holds an image."""
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        inner = block.get("content")
        if not isinstance(inner, list):
            continue
        for item in inner:
            if isinstance(item, dict) and item.get("type") == "image":
                return "[image: tool output]"
    return None


def _turn_msg_id(raw_id: Any, session_id: str, idx: int, role: str, content: str) -> str:
    if isinstance(raw_id, str) and raw_id.strip():
        cleaned = raw_id.strip()
        if len(cleaned) <= 128:
            return cleaned
        digest = hashlib.sha256(cleaned.encode()).hexdigest()[:32]
        return f"{cleaned[:95]}-{digest}"
    digest = hashlib.sha256(f"{session_id}|{idx}|{role}|{content}".encode()).hexdigest()[:32]
    return f"{session_id[:24]}-{digest}"


def _iter_jsonl_lines(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def _claude_turn(obj: dict[str, Any], session_id: str, idx: int) -> ExportTurn | None:
    otype = obj.get("type")
    if otype not in ("user", "assistant"):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    raw_content = msg.get("content")
    ts = _parse_ts(obj.get("timestamp"))
    if otype == "user":
        if isinstance(raw_content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in raw_content
        ):
            img = _tool_image_turn(raw_content)
            if img:
                return ExportTurn(
                    msg_id=_turn_msg_id(obj.get("uuid"), session_id, idx, "tool", img),
                    role="tool",
                    content=img,
                    ts=ts,
                )
        text = _content_text(raw_content).strip()
        if not text or _HARNESS_TAG_RE.match(text):
            return None
        return ExportTurn(
            msg_id=_turn_msg_id(obj.get("uuid"), session_id, idx, "user", text),
            role="user",
            content=text,
            ts=ts,
        )
    text = _content_text(raw_content).strip()
    if not text:
        return None
    return ExportTurn(
        msg_id=_turn_msg_id(obj.get("uuid"), session_id, idx, "assistant", text),
        role="assistant",
        content=text,
        ts=ts,
    )


def parse_claude_code_session(path: Path, project_key: str = "") -> LocalSession | None:
    """Parse one Claude Code `~/.claude/projects/<project>/*.jsonl` file."""
    key = project_key or path.parent.name
    session_id = f"claude-code:{key}:{path.stem}"
    project = ""
    turns: list[ExportTurn] = []
    all_ts: list[datetime] = []

    for obj in _iter_jsonl_lines(path):
        if not project and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
            project = obj["cwd"].strip()
        if isinstance(obj.get("sessionId"), str) and obj["sessionId"].strip():
            session_id = obj["sessionId"].strip()
        ts = _parse_ts(obj.get("timestamp"))
        if ts is not None:
            all_ts.append(ts)
        turn = _claude_turn(obj, session_id, len(turns))
        if turn is not None:
            turns.append(turn)

    if not turns:
        return None
    try:
        stat = path.stat()
        size_bytes = stat.st_size
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    except OSError:
        size_bytes = 0
        mtime = None
    started_at = min(all_ts) if all_ts else mtime
    ended_at = max(all_ts) if all_ts else mtime
    normalized = _normalize_turn_timestamps(turns, started_at)
    return LocalSession(
        session_id=session_id,
        source="claude-code",
        project=project or key,
        project_key=key,
        path=path,
        size_bytes=size_bytes,
        started_at=started_at,
        ended_at=ended_at,
        turns=tuple(normalized),
    )


def parse_codex_session(path: Path) -> LocalSession | None:
    """Parse one Codex `~/.codex/sessions/**/*.jsonl` rollout file."""
    session_id = f"codex:{path.parent.name}:{path.stem}"
    project = ""
    turns: list[ExportTurn] = []
    all_ts: list[datetime] = []

    for obj in _iter_jsonl_lines(path):
        ts = _parse_ts(obj.get("timestamp"))
        if ts is not None:
            all_ts.append(ts)
        otype = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        if otype == "session_meta":
            if isinstance(payload.get("id"), str) and payload["id"].strip():
                session_id = payload["id"].strip()
            if not project and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                project = payload["cwd"].strip()
            meta_ts = _parse_ts(payload.get("timestamp"))
            if meta_ts is not None:
                all_ts.append(meta_ts)
        elif otype == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            if role not in ("user", "assistant"):
                continue
            text = _content_text(payload.get("content")).strip()
            if not text or _HARNESS_TAG_RE.match(text):
                continue
            turns.append(
                ExportTurn(
                    msg_id=_turn_msg_id(payload.get("id"), session_id, len(turns), role, text),
                    role=role,
                    content=text,
                    ts=ts,
                )
            )

    if not turns:
        return None
    try:
        stat = path.stat()
        size_bytes = stat.st_size
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    except OSError:
        size_bytes = 0
        mtime = None
    started_at = min(all_ts) if all_ts else mtime
    ended_at = max(all_ts) if all_ts else mtime
    normalized = _normalize_turn_timestamps(turns, started_at)
    proj = project or "codex"
    return LocalSession(
        session_id=session_id,
        source="codex",
        project=proj,
        project_key=proj,
        path=path,
        size_bytes=size_bytes,
        started_at=started_at,
        ended_at=ended_at,
        turns=tuple(normalized),
    )


def find_local_sessions(
    *,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    source_filter: SessionSource | None = None,
) -> list[LocalSession]:
    """Discover and parse all readable Claude Code and Codex sessions on disk."""
    c_root = claude_dir if claude_dir is not None else Path.home() / ".claude" / "projects"
    x_root = codex_dir if codex_dir is not None else Path.home() / ".codex" / "sessions"
    sessions: list[LocalSession] = []

    if source_filter in (None, "claude-code") and c_root.is_dir() and not c_root.is_symlink():
        try:
            proj_dirs = sorted(c_root.iterdir())
        except OSError:
            proj_dirs = []
        for proj_dir in proj_dirs:
            if proj_dir.is_symlink() or not proj_dir.is_dir():
                continue
            try:
                files = sorted(proj_dir.glob("*.jsonl"))
            except OSError:
                continue
            for jsonl in files:
                if jsonl.is_symlink() or not jsonl.is_file():
                    continue
                sess = parse_claude_code_session(jsonl, project_key=proj_dir.name)
                if sess is not None:
                    sessions.append(sess)

    if source_filter in (None, "codex") and x_root.is_dir() and not x_root.is_symlink():
        try:
            codex_files = sorted(x_root.rglob("*.jsonl"))
        except OSError:
            codex_files = []
        for jsonl in codex_files:
            if jsonl.is_symlink() or not jsonl.is_file():
                continue
            sess = parse_codex_session(jsonl)
            if sess is not None:
                sessions.append(sess)

    return sessions


def summarize_projects(sessions: list[LocalSession]) -> list[ProjectSummary]:
    """Group discovered sessions by `(source, project)` for `--discover`."""
    buckets: dict[tuple[SessionSource, str], list[LocalSession]] = {}
    for s in sessions:
        buckets.setdefault((s.source, s.project), []).append(s)

    summaries: list[ProjectSummary] = []
    for (source, project), group in sorted(
        buckets.items(),
        key=lambda kv: (
            max(s.ended_at or datetime.min.replace(tzinfo=UTC) for s in kv[1]),
            kv[0][1],
        ),
        reverse=True,
    ):
        starts = [s.started_at for s in group if s.started_at is not None]
        ends = [s.ended_at for s in group if s.ended_at is not None]
        summaries.append(
            ProjectSummary(
                source=source,
                project=project,
                project_key=group[0].project_key,
                session_count=len(group),
                total_bytes=sum(s.size_bytes for s in group),
                earliest=min(starts) if starts else None,
                latest=max(ends) if ends else None,
            )
        )
    return summaries


def format_size(num_bytes: int) -> str:
    """Human-readable byte size for `--discover` output."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def format_discovery_table(summaries: list[ProjectSummary]) -> str:
    """Format `--discover` project summaries as a terminal-safe table."""
    if not summaries:
        return "No Claude Code or Codex sessions found on this machine."
    total_sessions = sum(s.session_count for s in summaries)
    lines = [f"Discovered {total_sessions} session(s) across {len(summaries)} project(s):"]
    for idx, s in enumerate(summaries, start=1):
        earliest = s.earliest.strftime("%Y-%m-%d") if s.earliest else "unknown"
        latest = s.latest.strftime("%Y-%m-%d") if s.latest else "unknown"
        date_range = earliest if earliest == latest else f"{earliest}..{latest}"
        proj = sanitize_display_title(s.project)
        lines.append(
            f"  [{idx}] {s.source:<11}  {proj}  "
            f"({s.session_count} session(s), {date_range}, {format_size(s.total_bytes)})"
        )
    return "\n".join(lines)


def filter_sessions(
    sessions: list[LocalSession],
    *,
    projects: list[str] | None = None,
    newest: int = 0,
) -> list[LocalSession]:
    """Filter sessions by project name/key substring and optionally keep the newest N."""
    matched = sessions
    if projects:
        needles = [p.strip().lower() for p in projects if p.strip()]
        if needles:
            matched = [
                s
                for s in matched
                if any(n in s.project.lower() or n in s.project_key.lower() for n in needles)
            ]
    # Sort oldest-to-newest for chronological ingestion, but slice newest N from the end.
    ordered = sorted(
        matched,
        key=lambda s: (s.ended_at or datetime.min.replace(tzinfo=UTC), s.session_id),
    )
    if newest > 0:
        ordered = ordered[-newest:]
    return ordered


def build_extraction_messages(
    session: LocalSession,
    redact_fn: Any = None,
) -> list[dict[str, str]]:
    """Build bounded `memory.set_from_messages` payload matching plugin `sessionMemoryBody`."""
    said = [t for t in session.turns if t.role in ("user", "assistant")][-200:]
    if len(said) < 2:
        return []
    msgs: list[dict[str, str]] = []
    for t in said:
        text = redact_fn(t.content, 6000) if redact_fn is not None else t.content[:6000]
        entry: dict[str, str] = {"role": t.role, "content": text}
        if t.ts is not None:
            entry["timestamp"] = t.ts.isoformat()
        msgs.append(entry)
    total_chars = sum(len(m["content"]) for m in msgs)
    start = 0
    while total_chars > 120_000 and len(msgs) - start > 2:
        total_chars -= len(msgs[start]["content"])
        start += 1
    msgs = msgs[start:]
    if len(msgs) < 2 or not any(m["role"] == "user" for m in msgs):
        return []
    if sum(len(m["content"].encode("utf-8")) for m in msgs) < 40:
        return []
    return msgs


def session_qualifies_for_extraction(session: LocalSession) -> bool:
    """Whether `session` meets plugin `sessionMemoryBody` extraction thresholds."""
    return bool(build_extraction_messages(session))
