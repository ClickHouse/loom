"""Conversation values shared by the wire models, the handlers and the store."""

from __future__ import annotations

import json
from typing import Any, Literal

from server.core.ifc import PERSONAL

# The `role` column's Enum8 values.
ConversationRole = Literal["user", "assistant", "system", "tool"]

# Characters of a turn its embedding is built from, which the embedding row keeps.
EMBEDDED_EXCERPT_CHARS = 2048  # not a setting: stored rows are matched at this length
# Characters past the excerpt a thread or saved listing shows that it still checks for a
# high shape, so a key crossing the cut is caught.
LISTED_MARGIN_CHARS = 1024  # not a setting: security bound on the sensitivity check
# Characters of the last turn the thread list shows.
THREAD_EXCERPT_CHARS = 240  # not a setting: the thread list's wire excerpt length
# Levels of JSON values ClickHouse's JSON functions read: the outer object is the first, and
# a value inside an object or array is one level below it.
CLICKHOUSE_JSON_DEPTH = 1024  # not a setting: ClickHouse's parser limit


def metadata_object(raw: object) -> dict[str, Any]:
    """The metadata JSON object as a dict; `{}` when it is empty or not a JSON object."""
    try:
        meta = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _too_deep(value: Any) -> bool:
    """Whether `value` holds a value deeper than `CLICKHOUSE_JSON_DEPTH` levels."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > CLICKHOUSE_JSON_DEPTH:
            return True
        if isinstance(item, dict):
            item = list(item.values())
        if isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return False


def clickhouse_refuses(value: Any) -> bool:
    """Whether ClickHouse's JSON functions refuse `value`: it holds NaN, an infinity (Python
    reads a number past a double's range as one) or a lone surrogate (half of a UTF-16
    pair), or a value deeper than `CLICKHOUSE_JSON_DEPTH` levels. Python's json writes all
    of these, and ClickHouse rejects the whole document that holds one."""
    if _too_deep(value):
        return True
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except ValueError:  # UnicodeEncodeError is one
        return True
    return False


def readable_metadata(raw: object) -> dict[str, Any] | None:
    """Stored thread metadata as a dict when ClickHouse reads it as a JSON object too
    (`READABLE_METADATA`), else None. A write refuses metadata ClickHouse cannot read, and
    the titler leaves such stored metadata as it is."""
    if not isinstance(raw, str):
        return None
    try:
        meta = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(meta, dict) or clickhouse_refuses(meta):
        return None
    return meta


def repo_of_metadata(raw: object) -> str:
    """The turn metadata's `repo` string, matching ClickHouse's
    `JSONExtractString(metadata, 'repo')`; '' when absent, unreadable, or not a string."""
    value = (readable_metadata(raw) or {}).get("repo")
    return value if isinstance(value, str) else ""


# The thread-metadata key the titler sets when a thread's title or opening turns read
# as high, so no later pass asks the model again.
TITLE_REFUSED = "title_refused"


def title_refused(raw_metadata: object) -> bool:
    """Whether the thread's metadata holds the `TITLE_REFUSED` mark, read as ClickHouse's
    JSONExtractBool reads it in `TITLED_ROW`: JSON true, or a nonzero integer that fits 64
    bits, in metadata ClickHouse reads (`readable_metadata`). The titler writes true; a
    caller's metadata may hold either."""
    mark = (readable_metadata(raw_metadata) or {}).get(TITLE_REFUSED)
    if isinstance(mark, bool):
        return mark
    return isinstance(mark, int) and mark != 0 and -(2**63) <= mark < 2**64


def with_title_refused(meta: dict[str, Any]) -> str:
    """The thread metadata as JSON with the `TITLE_REFUSED` mark set."""
    return json.dumps({**meta, TITLE_REFUSED: True}, sort_keys=True)


def shows_titler_work(title: str, raw_metadata: object) -> bool:
    """Whether a thread's metadata shows the titler's work: a title, or its refusal mark.
    `TITLED_ROW` is the same check in ClickHouse."""
    return title != "" or title_refused(raw_metadata)


# The jobs kind that publishes a conversation thread's Postgres head to its ClickHouse
# projection. Each job names the thread's namespace and, under `users`, the head's user.
THREAD_PUBLISH_KIND = "conversation_threads.publish"

# The jobs kind that publishes conversation message heads to their ClickHouse projection.
# Each job names one thread of one namespace at the payload's top level, its keys, and
# under `users` the one saver its writes left on them ('-' none).
STATE_PUBLISH_KIND = "conversation_states.publish"

# The advisory lock of the conversation message heads one namespace stores ($1 the org, $2
# the namespace as stored, its derived shadow apart): a save holds it shared from before
# its upsert until it commits, and an erasure's page of the namespace's heads holds it
# exclusively. A page cannot see a head inserted by a transaction still open, so it waits
# for every save under way, and a save that takes the lock after the page reads the
# erasure's ledger row, recorded before any step.
HEADS_LOCK_KEY = "hashtextextended('loom.conversation_heads/' || $1::text || '/' || $2::text, 0)"

# Now on the Postgres clock, in whole seconds as a thread head's projection keeps them:
# computed from the epoch, so the session's time zone does not enter it.
HEAD_NOW_S = "to_timestamp(floor(extract(epoch FROM now())))"
# A changed thread head's `updated_at`, the head aliased `t`: now, or a second past its
# last write, so two writes of one head within a second never tie.
HEAD_NEXT_S = f"GREATEST({HEAD_NOW_S}, t.updated_at + interval '1 second')"


def thread_job_key(namespace: str, thread_id: str, user_id: str) -> str:
    """The key a thread head's publications fold by: ASCII JSON, so its length is its
    bytes."""
    return json.dumps([namespace, thread_id, user_id])


def thread_job_users(user_id: str) -> dict[str, dict[str, Any]]:
    """A thread publication's `users`, which a user's erasure finds it by: none for '-'."""
    return {} if user_id == "-" else {user_id: {}}


def without_title_refused(raw_metadata: str) -> str:
    """The thread metadata as JSON without the `TITLE_REFUSED` mark; as stored when it has
    none, or when ClickHouse cannot read it."""
    meta = readable_metadata(raw_metadata)
    if meta is None or TITLE_REFUSED not in meta:
        return raw_metadata
    del meta[TITLE_REFUSED]
    return json.dumps(meta, sort_keys=True)


def title_user(turns: list[dict[str, Any]]) -> str:
    """The user a title of a thread with no head is written for: the user of the first of
    `turns` (its plain opening turns, oldest first) that names one; '-' when none does."""
    return next((str(t["user_id"]) for t in turns if str(t["user_id"]) != "-"), "-")


def storable_title(title: str) -> str:
    """A model's title without the characters Postgres cannot store: NUL and lone
    surrogates."""
    return "".join(c for c in title if c != "\x00" and not 0xD800 <= ord(c) <= 0xDFFF)


def label_turn(turn: dict[str, Any], recorded: bool) -> None:
    """Label `turn`, a turn as served, `personal` when its namespace records no
    conversations (`recorded` false): only its session's writers may read it. A turn of a
    namespace that records them is left as it is, to read that namespace's label."""
    if not recorded:
        turn["audience_label"] = PERSONAL
