"""Provider authentication for source sync hints; no payload becomes content."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

MAX_BODY_BYTES = 65_536  # not a setting: the callback wire limit
MAX_CHANNELS = 20  # not a setting: bounded provider requests per source
SECRET_PURPOSE = "knowledge_source_push.secret"
# The scheme of a setup whose sender signs as Standard Webhooks do, such as a relay the
# operator runs, in place of the provider's own scheme: its `provider` column holds this
# value where a provider scheme's holds the source's kind.
STANDARD_WEBHOOKS: Final = "standard_webhooks"
# The migration whose build first verifies a Standard Webhooks setup's deliveries: such a
# setup is written only once every live process runs it, since an older build refuses
# every delivery to it.
STANDARD_WEBHOOKS_MIGRATION: Final = 431
PROVIDER_KINDS: Final = frozenset({"gdrive", "notion", "linear"})
HINT_KINDS: Final = frozenset({"slack", "recording", "github", "linear"})
# The neutral event types a sender uses for a change to a container (a channel, a
# repository, a folder) rather than to an item: each asks for a full turn. Any other
# verified type is a plain hint.
LIFECYCLE_TYPES: Final = frozenset(
    {"container.created", "container.deleted", "container.access_changed"}
)
# not a setting: twice the timestamp tolerance (`webhooks.TIMESTAMP_TOLERANCE_S`), so a
# replay the tolerance admits always meets the first delivery's claim
HINT_DEDUPE_TTL_S: Final = 600
# The sync-state key that holds the stamp of the request a push delivery recorded: the
# turn that serves the request of that stamp is a hint's, and a request made with any
# other stamp is not, whatever the key still holds.
HINT_REQUEST: Final = "hint_requested_at"
SECRET_MIN_BYTES: Final = 24  # not a setting: the spec's lower bound for a signing key
SECRET_MAX_BYTES: Final = 64  # not a setting: the spec's upper bound for a signing key
# Event types that cannot concern a source's documents: a `linear` source of project
# items requests projects and their documents, a `notion` source's turn pages, blocks,
# databases and data sources, and neither requests an issue or a comment. A deny-list,
# because a missing entry costs one sync request that finds nothing, where a wrong value on
# an allow-list would drop every request of a kind without an error.
IRRELEVANT_TYPES = {
    "linear": frozenset({"Issue", "Comment"}),
    "notion": frozenset({"comment.created", "comment.updated", "comment.deleted"}),
}
# The deny-listed tracker types a source of team or workspace items reads all the same.
ISSUE_TYPES = frozenset({"Issue", "Comment"})


def writer_lease_name(org: str, namespace: str) -> str:
    return "knowledge-push.writer/" + json.dumps([org, namespace], separators=(",", ":"))


@dataclass(frozen=True)
class PushRegistration:
    org: str
    namespace: str
    name: str
    source_id: str
    provider: str
    generation: str
    fingerprint: str
    provider_id: str = ""
    status: str = "pending"
    secret_enc: str = field(default="", repr=False)
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    actor: str = ""


class DeliveryRefused(ValueError):
    """Missing or unverifiable provider proof; never include the proof in errors. `status`
    is the HTTP answer: 401 for an unproven delivery to a Standard Webhooks setup, or one
    whose body is no JSON object, which its sender reads as a failed signature, and 403
    for every other."""

    def __init__(self, message: str, *, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


def serves(provider: str, kind: str) -> bool:
    """Whether a setup whose `provider` column holds `provider` may notify a source of
    `kind`: its own kind, or any kind of HINT_KINDS for a Standard Webhooks setup."""
    return provider == kind or (provider == STANDARD_WEBHOOKS and kind in HINT_KINDS)


def lifecycle_event(raw: bytes) -> bool:
    """Whether a proven Standard Webhooks delivery `raw`, read only after its proof,
    announces a lifecycle type, which asks for a full turn; any other type, or none, asks
    for a plain one. A body that is not a JSON object within MAX_BODY_BYTES is refused
    401."""
    try:
        body = payload(raw)
    except DeliveryRefused as refused:
        refused.status = 401
        raise
    kind = body.get("type")
    return isinstance(kind, str) and kind in LIFECYCLE_TYPES


def count_hint(hints: object, trigger: str, changed: int) -> dict[str, int]:
    """A source's hint counts, from those its sync state holds (`hints`), once a turn
    started by `trigger` wrote `changed` documents: they count as first seen by a hint for
    a turn a hint requested, and by the poll for a scheduled turn; a person's request or a
    full listing adds to neither."""
    counts = _counts(hints)
    if trigger == "hint":
        counts["first_by_hint"] += changed
    elif trigger == "schedule":
        counts["first_by_poll"] += changed
    return counts


def hint_share(hints: object) -> float | None:
    """The share of a source's changed documents a hint saw first, to 3 places, from its
    sync state's hint counts (`hints`); None before a counted turn wrote one."""
    counts = _counts(hints)
    total = counts["first_by_hint"] + counts["first_by_poll"]
    return round(counts["first_by_hint"] / total, 3) if total else None


def _counts(hints: object) -> dict[str, int]:
    """The hint counts a sync state holds (`hints`): a count it does not hold as a
    positive number reads 0."""
    held = hints if isinstance(hints, Mapping) else {}
    return {key: _count(held.get(key)) for key in ("first_by_hint", "first_by_poll")}


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def payload(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_BODY_BYTES:
        raise DeliveryRefused("delivery too large")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise DeliveryRefused("invalid delivery") from None
    if not isinstance(data, dict):
        raise DeliveryRefused("invalid delivery")
    return data


def fingerprint(*, credential: str, items: list[dict[str, Any]], config: dict[str, Any]) -> str:
    """Bind setup to credential bytes, unaffected by at-rest key rotation."""
    raw = json.dumps([credential, items, config], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def challenge_fingerprint(challenge: str) -> str:
    return hashlib.sha256(challenge.encode()).hexdigest()


def _signature(raw: bytes, signature: str, secret: str, *, prefix: str = "") -> None:
    if not secret or len(raw) > MAX_BODY_BYTES:
        raise DeliveryRefused("unverifiable delivery")
    expected = prefix + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        raise DeliveryRefused("unverifiable delivery")


def _requests_sync(provider: str, body: dict[str, Any]) -> bool:
    """Whether a proven delivery can concern its source's documents: any type that is
    not on the provider's deny-list, and a delivery that names none."""
    kind = body.get("type")
    return not (isinstance(kind, str) and kind in IRRELEVANT_TYPES[provider])


def about_issues(raw: bytes) -> bool:
    """Whether a tracker delivery is about an issue or a comment (`ISSUE_TYPES`); read
    only once its proof holds."""
    kind = payload(raw).get("type")
    return isinstance(kind, str) and kind in ISSUE_TYPES


def verify_linear(
    raw: bytes, signature: str, secret: str, organization_id: str, *, now: float
) -> bool:
    """Whether a proven delivery requests a sync; a failed proof raises."""
    _signature(raw, signature, secret)
    body = payload(raw)
    stamp = body.get("webhookTimestamp")
    try:
        seconds = float(stamp) / 1000 if isinstance(stamp, (int, float)) else math.nan
    except OverflowError:
        seconds = math.nan
    if (
        isinstance(stamp, bool)
        or not isinstance(stamp, (int, float))
        or not math.isfinite(seconds)
        or abs(now - seconds) > 60
        or not organization_id
        or body.get("organizationId") != organization_id
    ):
        raise DeliveryRefused("unverifiable delivery")
    return _requests_sync("linear", body)


def verify_notion(raw: bytes, signature: str, secret: str, workspace_id: str) -> bool:
    """Whether a proven delivery requests a sync; a failed proof raises."""
    _signature(raw, signature, secret, prefix="sha256=")
    body = payload(raw)
    if not workspace_id or body.get("workspace_id") != workspace_id:
        raise DeliveryRefused("unverifiable delivery")
    return _requests_sync("notion", body)


def verify_drive(headers: dict[str, str], channels: list[dict[str, Any]], *, now: float) -> bool:
    """Whether a verified channel requests work; early sync needs no active channel."""
    for channel in channels:
        token = channel.get("token")
        if (
            isinstance(token, str)
            and token
            and headers.get("x-goog-channel-id") == channel.get("id")
            and headers.get("x-goog-resource-id") == channel.get("resource_id")
            and hmac.compare_digest(
                headers.get("x-goog-channel-token", "").encode(), token.encode()
            )
            and float(channel.get("expiration", 0)) > now
        ):
            state = headers.get("x-goog-resource-state")
            if state not in {"sync", "change"}:
                raise DeliveryRefused("unverifiable delivery")
            return state == "change"
    raise DeliveryRefused("unverifiable delivery")
