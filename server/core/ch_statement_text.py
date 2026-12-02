"""A statement's text as telemetry: its shape digest (appended to
`log_comment` when `ch_log_comment_statement_digest` is on) and the opt-in
capture of every executed statement for the analyzer corpus."""

from __future__ import annotations

import hashlib
import json
import logging
import re

log = logging.getLogger(__name__)


_DIGEST_HEAD_CHARS = 200
_DIGEST_WS = re.compile(r"\s+")
# Single pass over the raw text before whitespace collapses so SQL comments
# stay intact and apostrophes or digits inside them do not disturb quoting.
_DIGEST_TOKENS = re.compile(
    r"(?P<comment>--[^\n]*|/\*[\s\S]*?(?:\*/|\Z))"
    r"|'(?:[^'\\]|\\.|'')*'"
    r"|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b"
)


def _flat(sql: str) -> str:
    return _DIGEST_WS.sub(" ", str(sql or "")).strip()


def mask_literals(sql: str) -> str:
    """Mask string and numeric literals outside SQL comments, then collapse whitespace."""
    raw = str(sql or "")
    masked = _DIGEST_TOKENS.sub(
        lambda m: m.group(0) if m.group("comment") is not None else "?",
        raw,
    )
    return _flat(masked)


def statement_shape(sql: str) -> str:
    """`sql:<shape12>`: a 12-hex sha1 of the statement with string and
    numeric literals masked, so it holds none of them. Two searches with
    different query vectors share a shape; two statements that differ in
    their SELECT list or joins do not."""
    return "sql:" + hashlib.sha1(mask_literals(sql).encode("utf-8")).hexdigest()[:12]


def statement_digest(sql: str) -> str:
    """`statement_shape(sql)` then the first 200 characters, whitespace collapsed."""
    return f"{statement_shape(sql)} {_flat(sql)[:_DIGEST_HEAD_CHARS]}"


def capture_statement(sql: str, path: str) -> None:
    """Append one JSON line per executed statement to `path`
    (`LOOM_CH_CAPTURE_STATEMENTS`) — `digest` and the text — so an acceptance run
    feeds the analyzer corpus the shapes production actually executes. A write
    failure never fails the statement."""
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"digest": statement_digest(sql), "sql": sql}) + "\n")
    except OSError as exc:  # pragma: no cover - a full disk is not a query failure
        log.debug("statement capture skipped: %s", exc)


__all__ = ["capture_statement", "mask_literals", "statement_digest", "statement_shape"]
