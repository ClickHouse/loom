"""Each org's controls over the embedding of its content namespaces' chunks
(docs/architecture/content-shards.md#the-embedding-drain), one `content.embedding` runtime
override per org (/v1/admin/content_embedding.set), which every process adopts with the
other overrides:

- `weight`: the org's share of each shard's embedding drain against the other orgs with
  queued chunks there, 1 by default, from 0.01 to 1,000;
- `daily_tokens`: the tokens the drain may send to the embedder for the org in a UTC day;
  unset, no budget. Past it the org's queued chunks wait for the next day, searched by
  their words alone;
- `window_days` and `sources`: the org's embedding cap. A writer queues a chunk only of a
  document changed within the last `window_days` days and, with `sources`, of one of those
  sources (the zero id for direct writes and uploads); every other chunk stays lexical and
  is never sent to the embedder.

Under the Postgres authority only: ClickHouse-only and Lite have no content namespace.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import Field

from server.core import runtime_overrides as ro
from server.core.input_bounds import ClosedModel

log = logging.getLogger("loom.embed_controls")


@dataclass(frozen=True)
class Controls:
    """One org's embedding controls; the defaults are an org with no override."""

    weight: float = 1.0
    daily_tokens: int | None = None
    window_days: int | None = None
    sources: frozenset[UUID] | None = None

    def embeds(self, changed_at: datetime, source_id: UUID, now: datetime) -> bool:
        """Whether a chunk of a document of `source_id` changed at `changed_at` is within the
        org's cap at `now`, so its writer queues it for a vector."""
        if self.window_days is not None and changed_at < now - timedelta(days=self.window_days):
            return False
        return self.sources is None or source_id in self.sources

    def as_value(self) -> dict[str, Any]:
        """The override's stored value: the controls set, the defaults left out."""
        value: dict[str, Any] = {}
        if self.weight != 1.0:
            value["weight"] = self.weight
        if self.daily_tokens is not None:
            value["daily_tokens"] = self.daily_tokens
        if self.window_days is not None:
            value["window_days"] = self.window_days
        if self.sources is not None:
            value["sources"] = sorted(str(s) for s in self.sources)
        return value


DEFAULT = Controls()

# org -> its controls, from loom.runtime_overrides.
_controls: dict[str, Controls] = {}
# Override keys already reported as unusable: said once each.
_unusable: set[tuple[str, ...]] = set()


class ControlsInput(ClosedModel):
    """An org's controls as `/v1/admin/content_embedding.set` takes them and its override
    stores them, each left out at its default: the one check of both. It takes no unknown
    key and names a bounded number of them in its refusal (`ClosedModel`)."""

    # The org's share of each shard's embedding drain against the other orgs there.
    weight: float = Field(1.0, ge=0.01, le=1000, strict=True)
    # Tokens the drain may send for the org in a UTC day; unset, no budget.
    daily_tokens: int | None = Field(None, ge=1, strict=True)
    # Only chunks of documents changed within this many days are embedded; unset, any.
    window_days: int | None = Field(None, ge=1, le=36500, strict=True)
    # Only chunks of these sources (their ids; the zero id for direct writes and uploads)
    # are embedded; unset, every source's.
    sources: list[UUID] | None = Field(None, max_length=1000)

    def controls(self) -> Controls:
        return Controls(
            weight=self.weight,
            daily_tokens=self.daily_tokens,
            window_days=self.window_days,
            sources=None if self.sources is None else frozenset(self.sources),
        )


def parsed(value: Mapping[str, Any]) -> Controls:
    """The controls a stored value sets (`ControlsInput`); ValueError for one that is not
    usable."""
    return ControlsInput.model_validate(value).controls()


def adopt(snapshot: ro.Snapshot) -> None:
    """Take the orgs' controls of a `runtime_overrides.load()` snapshot; a row that is not
    usable (`parsed`) is skipped with one warning, and its org keeps the defaults."""
    global _controls
    found: dict[str, Controls] = {}
    for key, value in snapshot.get(ro.CONTENT_EMBEDDING, {}).items():
        try:
            (org,) = key
            found[org] = parsed(value)
        except (TypeError, ValueError, AttributeError) as e:
            if key not in _unusable:
                _unusable.add(key)
                log.warning("content.embedding override %r is not usable (%s); skipped", key, e)
    _controls = found


def set_controls(org: str, controls: Controls) -> None:
    _controls[org] = controls


def clear_controls(org: str) -> None:
    _controls.pop(org, None)


def of(org: str) -> Controls:
    """`org`'s controls: its override's, or the defaults."""
    return _controls.get(org, DEFAULT)


def budgeted() -> list[str]:
    """The orgs with a daily token budget."""
    return sorted(org for org, c in _controls.items() if c.daily_tokens is not None)
