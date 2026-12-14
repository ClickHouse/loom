"""Claude Code session transcripts: `$CLAUDE_CONFIG_DIR/projects/*/*.jsonl`, read only."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    TranscriptClient,
    _read_jsonl_records,
    _strip_injected_tags,
    guarded,
    ts_bounds,
)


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


def _has_tool_result(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _active_claude_branch(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Follow parentUuid from the most recent message or leafUuid marker."""
    by_uuid: dict[str, dict[str, Any]] = {}
    tip = ""
    for rec in records:
        if rec.get("isSidechain"):
            continue
        uid = rec.get("uuid")
        if isinstance(uid, str) and uid.strip():
            uid = uid.strip()
            by_uuid[uid] = rec
            tip = uid
        leaf = rec.get("leafUuid")
        if isinstance(leaf, str) and leaf.strip() and leaf.strip() in by_uuid:
            tip = leaf.strip()
    if not by_uuid or not tip:
        return records

    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur: str | None = tip
    while cur and cur not in seen and cur in by_uuid:
        seen.add(cur)
        rec = by_uuid[cur]
        chain.append(rec)
        phys = rec.get("parentUuid")
        phys_id = phys.strip() if isinstance(phys, str) and phys.strip() else None
        if phys_id and phys_id in by_uuid:
            cur = phys_id
        else:
            log_p = rec.get("logicalParentUuid")
            log_id = log_p.strip() if isinstance(log_p, str) and log_p.strip() else None
            cur = log_id if log_id and log_id in by_uuid else None
    chain.reverse()
    return chain


def _turn(rec: dict[str, Any]) -> SessionTurn | None:
    if rec.get("isSidechain") or rec.get("isMeta") or rec.get("isCompactSummary"):
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    rec_type = rec.get("type")
    content = msg.get("content")
    if rec_type == "user":
        if _has_tool_result(content):
            return None
        text = _strip_injected_tags(_extract_claude_text(content))
    elif rec_type == "assistant":
        text = _extract_claude_text(content)
    else:
        return None
    if not text:
        return None
    ts = str(rec.get("timestamp") or "").strip()
    uid = rec.get("uuid")
    return SessionTurn(str(rec_type), text, ts, uid.strip() if isinstance(uid, str) else "")


def parse_claude_jsonl(path: Path) -> tuple[SessionInfo, list[SessionTurn]] | None:
    """Parse a Claude Code session ``.jsonl`` file without modifying it."""
    records = _read_jsonl_records(path)
    session_id = ""
    project = ""
    for rec in records:
        if not session_id and isinstance(rec.get("sessionId"), str):
            session_id = rec["sessionId"].strip()
        if not project and isinstance(rec.get("cwd"), str):
            project = rec["cwd"].strip()
    turns = [t for rec in _active_claude_branch(records) if (t := _turn(rec)) is not None]
    if not turns:
        return None
    first_ts, last_ts = ts_bounds(turns)
    info = SessionInfo(
        client=CLIENT_ID,
        session_id=session_id or path.stem,
        project=project,
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
    )
    return info, turns


def _root(ctx: ScanContext) -> Path:
    base = ctx.env.get("CLAUDE_CONFIG_DIR", "").strip()
    return (Path(base).expanduser() if base else ctx.home / ".claude") / "projects"


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    root = _root(ctx)
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/*.jsonl")):
        parsed = guarded(ctx, path, LABEL, partial(parse_claude_jsonl, path))
        if parsed is not None:
            yield parsed[0]


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    parsed = parse_claude_jsonl(info.path)
    return parsed[1] if parsed else []


CLIENT_ID = "claude-code"
LABEL = "Claude Code"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=True, scan=scan, turns=turns)
