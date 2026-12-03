"""Read-only discovery and parsing of local Claude Code and Codex session transcripts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Injected client wrapper blocks that may precede or wrap user prompts.
_INJECTED_TAG_NAMES = (
    "system-reminder|environment_context|command-name|command-message|"
    "command-args|local-command-stdout|local-command-caveat|user_instructions|"
    "turn_aborted|ide_opened_file|ide_selection|ide_context|task-notification|"
    "user_shell_command|subagent_notification"
)
_INJECTED_TAG_RE = re.compile(
    rf"<({_INJECTED_TAG_NAMES})\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)


def _strip_injected_tags(text: str) -> str:
    return _INJECTED_TAG_RE.sub("", text).strip()


@dataclass(frozen=True)
class SessionTurn:
    role: str
    content: str
    timestamp: str = ""


@dataclass(frozen=True)
class SessionInfo:
    source: str  # "claude" or "codex"
    session_id: str
    project: str
    path: Path
    size_bytes: int
    first_ts: str
    last_ts: str
    turns: list[SessionTurn]


@dataclass(frozen=True)
class ProjectSummary:
    project: str
    sources: tuple[str, ...]
    session_count: int
    earliest_date: str
    latest_date: str
    total_bytes: int


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts).strip()
    return ""


def _extract_codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return ""


def _has_tool_result(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _update_ts_bounds(first_ts: str, last_ts: str, ts: str) -> tuple[str, str]:
    if not ts:
        return first_ts, last_ts
    if not first_ts or ts < first_ts:
        first_ts = ts
    if not last_ts or ts > last_ts:
        last_ts = ts
    return first_ts, last_ts


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def parse_claude_jsonl(path: Path) -> SessionInfo | None:
    """Parse a Claude Code session ``.jsonl`` file without modifying it."""
    records = _read_jsonl_records(path)
    turns: list[SessionTurn] = []
    session_id = ""
    project = ""
    first_ts = ""
    last_ts = ""

    for rec in records:
        if not session_id and isinstance(rec.get("sessionId"), str):
            session_id = rec["sessionId"].strip()
        if not project and isinstance(rec.get("cwd"), str):
            project = rec["cwd"].strip()
        ts = str(rec.get("timestamp") or "").strip()

        if rec.get("isSidechain") or rec.get("isMeta") or rec.get("isCompactSummary"):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue

        rec_type = rec.get("type")
        content = msg.get("content")
        if rec_type == "user":
            if _has_tool_result(content):
                continue
            text = _strip_injected_tags(_extract_claude_text(content))
            if not text:
                continue
            turns.append(SessionTurn(role="user", content=text, timestamp=ts))
            first_ts, last_ts = _update_ts_bounds(first_ts, last_ts, ts)
        elif rec_type == "assistant":
            text = _extract_claude_text(content)
            if not text:
                continue
            turns.append(SessionTurn(role="assistant", content=text, timestamp=ts))
            first_ts, last_ts = _update_ts_bounds(first_ts, last_ts, ts)

    if not turns:
        return None
    return SessionInfo(
        source="claude",
        session_id=session_id or path.stem,
        project=project or path.parent.name,
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
        turns=turns,
    )


def parse_codex_jsonl(path: Path) -> SessionInfo | None:
    """Parse a Codex rollout ``.jsonl`` file without modifying it."""
    records = _read_jsonl_records(path)
    turns: list[SessionTurn] = []
    session_id = ""
    project = ""
    first_ts = ""
    last_ts = ""

    for rec in records:
        ts = str(rec.get("timestamp") or "").strip()
        rec_type = rec.get("type")
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue

        if rec_type == "session_meta":
            if not session_id and isinstance(payload.get("id"), str):
                session_id = payload["id"].strip()
            if not project and isinstance(payload.get("cwd"), str):
                project = payload["cwd"].strip()
            meta_ts = str(payload.get("timestamp") or ts).strip()
            first_ts, last_ts = _update_ts_bounds(first_ts, last_ts, meta_ts)
            continue

        if rec_type == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            text = _extract_codex_text(payload.get("content"))
            if role == "user":
                text = _strip_injected_tags(text)
            if not text:
                continue
            turns.append(SessionTurn(role=role, content=text, timestamp=ts))
            first_ts, last_ts = _update_ts_bounds(first_ts, last_ts, ts)

    if not turns:
        return None
    return SessionInfo(
        source="codex",
        session_id=session_id or path.stem,
        project=project or "codex",
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
        turns=turns,
    )


def parse_jsonl_session(path: Path) -> SessionInfo | None:
    """Auto-detect Claude Code vs Codex JSONL format and parse the session."""
    for rec in _read_jsonl_records(path)[:20]:
        rec_type = rec.get("type")
        if rec_type in {"session_meta", "response_item"} and isinstance(rec.get("payload"), dict):
            return parse_codex_jsonl(path)
        if rec_type in {"user", "assistant"} and isinstance(rec.get("message"), dict):
            return parse_claude_jsonl(path)
    return parse_claude_jsonl(path) or parse_codex_jsonl(path)


def discover_sessions(
    claude_dir: Path | None = None, codex_dir: Path | None = None
) -> list[ProjectSummary]:
    """Scan local Claude Code and Codex directories and group sessions by project."""
    c_dir = claude_dir if claude_dir is not None else Path.home() / ".claude" / "projects"
    x_dir = codex_dir if codex_dir is not None else Path.home() / ".codex" / "sessions"

    sessions: list[SessionInfo] = []
    if c_dir.is_dir():
        for path in sorted(c_dir.glob("*/*.jsonl")):
            try:
                parsed = parse_claude_jsonl(path)
            except OSError:
                continue
            if parsed is not None:
                sessions.append(parsed)

    if x_dir.is_dir():
        for path in sorted(x_dir.rglob("*.jsonl")):
            try:
                parsed = parse_codex_jsonl(path)
            except OSError:
                continue
            if parsed is not None:
                sessions.append(parsed)

    grouped: dict[str, list[SessionInfo]] = {}
    for sess in sessions:
        grouped.setdefault(sess.project, []).append(sess)

    summaries: list[ProjectSummary] = []
    for project, items in grouped.items():
        sources = tuple(sorted({s.source for s in items}))
        dates = [d[:10] for s in items for d in (s.first_ts, s.last_ts) if len(d) >= 10]
        earliest = min(dates) if dates else "unknown"
        latest = max(dates) if dates else "unknown"
        summaries.append(
            ProjectSummary(
                project=project,
                sources=sources,
                session_count=len(items),
                earliest_date=earliest,
                latest_date=latest,
                total_bytes=sum(s.size_bytes for s in items),
            )
        )

    summaries.sort(key=lambda s: (s.latest_date, s.session_count, s.project), reverse=True)
    return summaries


def format_bytes(num_bytes: int) -> str:
    """Format a byte count concisely for CLI output."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"
