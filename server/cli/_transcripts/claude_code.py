"""Claude Code session transcripts: `$CLAUDE_CONFIG_DIR/projects/*/*.jsonl`, read only."""

from __future__ import annotations

import re
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard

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
from server.cli.client_state import switch_word

# The feedback of a hook, which the person did not say, in a row the client wrote (`isMeta`).
_HOOK_FEEDBACK_RE = re.compile(r"^[\w:]+ hook feedback:")


def _client_row_left_out(text: str) -> bool:
    """Whether a row the client wrote itself (`isMeta`) is left out: hook feedback, or text
    that reads as a `loom:` switch. Only the person's own prompt sets a switch, so the
    plugin's `keptObjs` drops such a row whole, and the off-the-record filter never sees
    it. Another `isMeta` row stays: the body of a slash command or a skill the person ran
    is one, and can be the session's only prompt."""
    return bool(_HOOK_FEEDBACK_RE.match(text)) or switch_word(text) is not None


def _block_text(block: Any) -> str:
    """A content block's text, or an `[image: <media type>]` line for a pasted image, as
    the plugin's `blockText` reads it."""
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    if block.get("type") == "text":
        text = block.get("text")
        return text if isinstance(text, str) else ""
    if block.get("type") == "image":
        raw = block.get("source")
        src: dict[str, Any] = raw if isinstance(raw, dict) else {}
        media = src.get("media_type")
        url = src.get("url")
        where = f" {url}" if src.get("type") == "url" and isinstance(url, str) else ""
        return f"[image: {media if isinstance(media, str) and media else 'image'}{where}]"
    return ""


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(text for block in content if (text := _block_text(block).strip()))
    return ""


def _tool_image_turn(content: list[Any]) -> str:
    """One line for the images a row's tool results hold, "" for none (the plugin's
    `toolImageTurn`)."""
    n = sum(
        1
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and isinstance(block.get("content"), list)
        for item in block["content"]
        if isinstance(item, dict) and item.get("type") == "image"
    )
    return f"[image: {n} image result{'' if n == 1 else 's'} returned by a tool]" if n else ""


def _has_tool_result(content: Any) -> TypeGuard[list[Any]]:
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
    if rec.get("isSidechain") or rec.get("isCompactSummary"):
        return None
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    rec_type = rec.get("type")
    content = msg.get("content")
    if rec_type == "user" and _has_tool_result(content):
        role, text = "tool", _tool_image_turn(content)
    elif rec_type == "user":
        role, text = "user", _strip_injected_tags(_extract_claude_text(content))
        if rec.get("isMeta") and _client_row_left_out(text):
            return None
    elif rec_type == "assistant":
        role, text = "assistant", _extract_claude_text(content)
    else:
        return None
    if not text:
        return None
    ts = str(rec.get("timestamp") or "").strip()
    uid = rec.get("uuid")
    return SessionTurn(role, text, ts, uid.strip() if isinstance(uid, str) else "")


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
