"""The deployment's published configuration, and each process's drift from it.

Every Loom process of a deployment is a full replica on one ClickHouse, run
from one env. What must agree between them is checked rather than trusted: the
workers leader publishes, as one `loom.deployment_config` row named `settings`
(a JSON object), the MUST_MATCH settings and an HMAC fingerprint of its root
secret (never the secret) under `_keys`. Every process compares itself with
that snapshot at boot and on each instance heartbeat (`server.core.instances`):
a different root secret (its tokens and stored credentials do not open
elsewhere) or a different MUST_MATCH value (its vectors are in another space)
is drift, `drift()` lists it, the process is not ready and `/v1/health`
reports it.

The leader rewrites the snapshot only when it agrees with the stored one on
what must match and no other live instance still runs the stored one, so a
drifted leader never publishes itself over the deployment and builds whose
snapshots differ in shape (N-1 and N during a rollout) never flip the published
configuration back and forth. A new root secret or MUST_MATCH value is
published by the operator, with `loom deployment publish`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import TypeAdapter

from server.core import embedding_space, readiness
from server.core.errors import error_kind
from server.settings import Settings, settings

log = logging.getLogger(__name__)

ROW_NAME = "settings"

# Settings whose value fixes how stored data was made: a process that holds a
# different value reads and writes the shared rows wrongly, so it is not ready.
# The embedding space's whole identity: one label at one width can be two spaces.
MUST_MATCH = embedding_space.FIELDS
# The MUST_MATCH setting whose value names a host: the embedding endpoint's URL, with its
# path. A drift line for a reader without a platform admin's token names the setting
# alone. The provider, model, width and send_dimensions values name no host, and
# `/v1/health` shows the model and width to anyone.
_HOST_VALUED = frozenset({"embedding_base_url"})


@dataclass(frozen=True)
class Drift:
    """One way a process differs from the published snapshot: a MUST_MATCH `setting`
    with its own value and the deployment's, or, with no setting, a root-secret
    `finding` in Loom's words (it names no value)."""

    setting: str = ""
    mine: Any = None
    theirs: Any = None
    finding: str = ""

    def line(self, *, hosts: bool) -> str:
        """The drift as one line; a value in _HOST_VALUED only with `hosts`."""
        if not self.setting:
            return self.finding
        named = f"LOOM_{self.setting.upper()}"
        if hosts or self.setting not in _HOST_VALUED:
            named += f"={self.mine!r} differs from the deployment's {self.theirs!r}"
        else:
            named += " differs from the deployment's"
        return f"{named}: the shared rows were made with the deployment's value"


# The env's embedding settings once a dashboard configuration replaced the live
# ones (`set_environment_source`), else None. A committed provider transition is
# the deployment's, read from ClickHouse by every replica: what must match is the
# env each replica was started with, not the transition it applied.
def _live_is_environment() -> dict[str, Any] | None:
    return None


_environment: Callable[[], dict[str, Any] | None] = _live_is_environment


def set_environment_source(source: Callable[[], dict[str, Any] | None]) -> None:
    global _environment
    _environment = source


def _must_match(s: Settings) -> dict[str, Any]:
    """`s`'s MUST_MATCH values as its env sets them, as one public identity (an
    empty provider is the one the model implies; no credentials in the URL)."""
    values = s.model_dump(include=set(MUST_MATCH))
    env = _environment() if s is settings else None
    if env is not None:
        values.update(env)
    return _identity(values)


def _identity(values: dict[str, Any]) -> dict[str, Any]:
    return dict(zip(MUST_MATCH, embedding_space.public_identity(values), strict=True))


# The key of the snapshot entry that holds key fingerprints, not a setting.
KEYS_ENTRY = "_keys"
_FINGERPRINT_INPUT = b"loom.deployment-config.key-check"


def _fingerprint(secret: str) -> str:
    return hmac.new(secret.encode(), _FINGERPRINT_INPUT, hashlib.sha256).hexdigest()[:32]


def key_fingerprints(s: Settings) -> dict[str, Any]:
    """The fingerprint of `s`'s root secret, which signs as kid `default`."""
    return {"root": _fingerprint(str(s.jwt_secret))}


def check_keys(s: Settings, published: dict[str, Any]) -> None:
    """Raise ValueError unless `s` holds the deployment's root secret; a snapshot
    without its fingerprint proves nothing and is refused."""
    theirs = published.get(KEYS_ENTRY)
    if not isinstance(theirs, dict) or "root" not in theirs:
        raise ValueError(
            "the published configuration holds no root-secret fingerprint; "
            "publish it with `loom deployment publish`"
        )
    if theirs["root"] != key_fingerprints(s)["root"]:
        raise ValueError(
            "this process's LOOM_JWT_SECRET differs from the deployment's, so its "
            "tokens do not verify on the other replicas: give it the deployment's "
            "LOOM_JWT_SECRET, or publish this one with `loom deployment publish`"
        )


def snapshot(s: Settings) -> dict[str, Any]:
    """What `s` publishes: its key fingerprints under KEYS_ENTRY and its
    MUST_MATCH values."""
    return {KEYS_ENTRY: key_fingerprints(s)} | _must_match(s)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


def fingerprints(s: Settings) -> dict[str, str]:
    """What an instance row carries: hashes of `s`'s MUST_MATCH values, of its
    key fingerprints and of its whole snapshot (`config_fp`, equal to the
    published row's digest when `s` is what is published)."""
    return {
        "settings_fp": _digest(_must_match(s)),
        "keys_fp": _digest(key_fingerprints(s)),
        "config_fp": _digest(snapshot(s)),
    }


def _coerce(name: str, value: Any) -> Any:
    field = Settings.model_fields[name]
    annotation: Any = field.annotation
    if field.metadata:
        annotation = Annotated[annotation, *field.metadata]
    return TypeAdapter(annotation).validate_python(value)


def compare(s: Settings, published: dict[str, Any]) -> list[str]:
    """`differences` as the operator reads them (`loom deployment publish`): every
    value named. Empty when `s` agrees."""
    return [d.line(hosts=True) for d in differences(s, published)]


def differences(s: Settings, published: dict[str, Any]) -> list[Drift]:
    """How `s` differs from the published snapshot on what must match: the
    token keys and MUST_MATCH. Empty when it agrees."""
    problems: list[Drift] = []
    try:
        check_keys(s, published)
    except ValueError as e:
        problems.append(Drift(finding=str(e)))
    mine = _must_match(s)
    # The published row normalised as this process's own (a trailing slash, an
    # empty provider or userinfo is the same space); a field it lacks is not judged.
    given = {}
    for name in MUST_MATCH:
        if name in published:
            try:
                given[name] = _coerce(name, published[name])
            except ValueError:
                given[name] = published[name]
    try:
        theirs = _identity({**mine, **given})
    except (ValueError, TypeError):
        theirs = {**mine, **given}
    problems.extend(
        Drift(name, mine[name], theirs[name]) for name in given if theirs[name] != mine[name]
    )
    return problems


# The last comparison (`Drift` entries) and the snapshot it read, for drift() and
# /v1/health.
STATE: dict[str, Any] = {
    "drift": [],
    "checked": False,
    "published_by": "",
    "published_at": "",
    "error": "",
}


def drifted() -> bool:
    """Whether this process disagrees with the deployment's published configuration
    on what must match; never when nothing is published yet, nor outside the
    deployment (a branch server's env is not the deployment's). A process with
    drift is not ready and refuses its traffic."""
    return bool(STATE["drift"])


def drift(*, hosts: bool = False) -> list[str]:
    """How this process disagrees (`drifted`), one line each. The lines name no
    host unless `hosts` (`Drift.line`): the readiness reason, the workers lease's
    reason and an answer without a platform admin's token show them to anyone;
    `check` logs the values."""
    return [d.line(hosts=hosts) for d in STATE["drift"]]


def readiness_check() -> readiness.CheckResult:
    """Not ready on drift, nor in a deployment before the first read of the
    published snapshot succeeded (the verdict until then says nothing)."""
    if settings.deployment and not STATE["checked"]:
        why = STATE["error"] or "not read yet"
        return readiness.result(False, f"deployment configuration unchecked: {why}"[:300])
    found = drift()  # `/v1/health/ready` answers without a token
    return readiness.result(not found, "; ".join(found)[:300])


# One named row; `loom doctor` sends it over HTTP too.
READ_SQL = (
    "SELECT value, published_by, toString(published_at) AS published_at "
    "FROM loom.deployment_config FINAL WHERE name = {name:String}"
)


def stored_object(row: dict[str, Any]) -> dict[str, Any] | None:
    """A row's value: the JSON object it holds, else None."""
    value = json.loads(str(row.get("value") or "{}"))
    return value if isinstance(value, dict) else None


async def read_named(ch: Any, name: str) -> dict[str, Any] | None:
    """The JSON object stored under `name`, None when there is none. A build reads only the
    names it knows: the `settings` snapshot is one, and a row it does not name is not."""
    row = await ch.query_one(READ_SQL, params={"name": name})
    return None if row is None else stored_object(row)


async def read_published(ch: Any) -> dict[str, Any] | None:
    row = await ch.query_one(READ_SQL, params={"name": ROW_NAME})
    if row is None:
        return None
    STATE["published_by"] = str(row.get("published_by") or "")
    STATE["published_at"] = str(row.get("published_at") or "")
    return stored_object(row)


async def check(ch: Any) -> None:
    """Compare this process with the published snapshot. A failed read keeps
    the last verdict. Never raises."""
    if not settings.deployment:
        STATE["drift"] = []
        return
    try:
        published = await read_published(ch)
    except Exception as e:  # noqa: BLE001 — a failed read keeps the last verdict
        # `/v1/health` shows it without a token: the error's kind; the text is logged.
        STATE["error"] = error_kind(e)
        log.warning("deployment config check failed; keeping the last verdict: %s", e)
        return
    found = differences(settings, published) if published else []
    if found and found != STATE["drift"]:
        lines = [d.line(hosts=True) for d in found]
        log.error("this process's configuration differs from the deployment's: %s", lines)
    STATE.update(drift=found, checked=True, error="")


async def publish(ch: Any, *, live: list[dict[str, Any]], published_by: str = "") -> bool:
    """Write this process's snapshot, stamped with its label, unless the stored
    one is the same or may not be replaced (`_may_replace`). The deployment's
    workers leader calls it (`loom deployment publish` calls `write`). Never
    fatal; True when it wrote."""
    if not settings.deployment:
        return False
    try:
        mine = snapshot(settings)
        stored = await read_published(ch)
        if stored == mine:
            return False
        if stored and not _may_replace(stored, live):
            return False
        await write(ch, mine, published_by=published_by)
    except Exception as e:  # noqa: BLE001 — publishing must not fail the leader
        log.warning("deployment config publish failed: %s", e)
        return False
    return True


async def write(ch: Any, snap: dict[str, Any], *, published_by: str) -> None:
    """Store `snap` as the deployment's snapshot. Raises when the write fails."""
    await write_named(ch, ROW_NAME, snap, published_by=published_by)


async def write_named(ch: Any, name: str, value: dict[str, Any], *, published_by: str) -> None:
    """Store `value` under `name`, replacing the row before it. Raises when the write fails."""
    await ch.insert(
        "loom.deployment_config",
        [
            {
                "name": name,
                "value": json.dumps(value, sort_keys=True),
                "published_by": published_by,
                "build_commit": settings.build_commit,
            }
        ],
    )


def _may_replace(stored: dict[str, Any], live: list[dict[str, Any]]) -> bool:
    """Whether the leader may replace the stored snapshot by its own. Never
    when it drifts from it (its root secret or a MUST_MATCH value differs):
    that takes `loom deployment publish`. Otherwise only once no other live
    instance (`live`, from `server.core.instances.read_live`) runs the stored
    one, so builds whose snapshots differ in shape (N-1 and N during a rollout)
    do not flip it back and forth."""
    from server.core.instances import instance_id

    if differences(settings, stored):
        return False
    theirs = _digest(stored)
    return not any(
        r.get("config_fp") == theirs and r.get("instance_id") != instance_id() for r in live
    )


__all__ = [
    "KEYS_ENTRY",
    "MUST_MATCH",
    "READ_SQL",
    "STATE",
    "Drift",
    "check",
    "check_keys",
    "compare",
    "differences",
    "drift",
    "drifted",
    "fingerprints",
    "key_fingerprints",
    "publish",
    "read_named",
    "read_published",
    "snapshot",
    "stored_object",
    "write",
    "write_named",
]
