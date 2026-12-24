"""What `loom session` says of one coding session: the words for the codes of a
`session.receipt` answer, and how its dollars and tokens print."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

CLIENT_LABELS: Mapping[str, str] = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "cursor": "Cursor (Grok Build)",
    "copilot": "GitHub Copilot CLI",
    "gemini": "Gemini CLI",
    "opencode": "OpenCode",
    "mcp": "Other MCP client",
    "sdk": "SDK or HTTP",
    "dashboard": "Dashboard",
    "unknown": "Older plugin (client unknown)",
}
# What began a read (`trigger`).
TRIGGER_WORDS: Mapping[str, str] = {
    "session_start": "session start",
    "first_prompt": "first prompt",
    "prompt": "prompt",
    "topic": "topic changed",
    "error": "error",
    "file": "file",
    "subagent": "subagent",
    "compaction": "after compaction",
    "agent_search": "agent's search",
    "unknown": "not recorded",
}
# What became of a memory served: the fields of `totals`, whose first three an item has.
OUTCOME_WORDS: Mapping[str, str] = {
    "used": "used",
    "likely_used": "likely used",
    "misled": "misled",
    "no_signal": "no signal",
}
# Why a total leaves something out (`cost.partial`), in the server's order.
PARTIAL_WORDS: Mapping[str, str] = {
    "no_agent_turns": "the client reports no turns",
    "starts_before": "the session began before what was read",
    "session_open": "the session is still running",
    "subagents_not_counted": "subagents are not counted",
    "shared_connection": "some background work is shared with another session",
    "unpriced_model": "a model has no price",
}
# Why the client recalled nothing (`silent.by_reason`), read after a count.
SILENT_WORDS: Mapping[str, str] = {
    "same_topic": "on the same topic",
    "not_confident": "with no confident match",
    "limit": "past the limit",
    "asked": "after 8 lookups",
    "too_soon": "too soon after the last recall",
    "nothing_new": "already shown",
    "no_task": "with nothing to look up",
    "paused": "during a pause",
    "no_answer": "without an answer",
}
SILENT_OTHER = "for another reason"

# The one client whose MCP calls name their session. A memory search that another client's agent
# makes is filed under its connection, and in no session's receipt.
SESSION_CLIENT = "claude-code"

NOTHING_SERVED = "Loom served no memory in this session."
SESSIONLESS = "Memory calls that named no session are not listed."
RECEIPTS_OFF = "Memory reads are not recorded on this server. An operator can turn that on."
KEPT_SINCE = "Memory reads before {day} are no longer kept."
STARTS_BEFORE = "The session began before what was read; earlier steps are missing."
TRUNCATED = "The session has more than was read, so these numbers may be too low."
SILENT_RUNNING = "Silent recalls are counted when the session ends."

# The server answers dollars to 6 decimal places.
_MICROS = 1_000_000
_MICROS_PER_CENT = 10_000


def display_cents(usd: Sequence[float]) -> tuple[list[int], int]:
    """`usd` and its sum in whole cents, where the parts add up to the sum: the sum is
    rounded half up, each part down, and the cents left over go to the parts with the
    largest remainders, the first of equal ones."""
    micros = [round(part * _MICROS) for part in usd]
    total = (sum(micros) + _MICROS_PER_CENT // 2) // _MICROS_PER_CENT
    cents = [part // _MICROS_PER_CENT for part in micros]
    by_remainder = sorted(range(len(micros)), key=lambda i: -(micros[i] % _MICROS_PER_CENT))
    for i in by_remainder[: total - sum(cents)]:
        cents[i] += 1
    return cents, total


def dollars(usd: float, cents: int) -> str:
    """`cents` as dollars; an amount above 0 that shows as no cent says so."""
    return "under 0.01" if usd > 0 and not cents else f"{cents / 100:.2f}"


def compact(tokens: int) -> str:
    """A token count to read at a glance: `-` for none, `412`, `38k`, `1.2M`."""
    if tokens <= 0:
        return "-"
    if tokens < 1_000:
        return str(tokens)
    # 999,500 rounds to 1000k, which is 1.0M.
    if tokens < 999_500:
        return f"{(tokens + 500) // 1_000}k"
    return f"{(tokens + 50_000) // 100_000 / 10:.1f}M"
